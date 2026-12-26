#!/usr/bin/env python3
"""Browser MCP server: control a real Chromium-family browser (Brave/Chrome)
or Firefox through Playwright, and let the *browser's own password manager*
autofill login forms.

Security model (read this before exposing the HTTP transport):
  * Passwords are NEVER read, decrypted, logged, or returned to the MCP
    client by this server. `browser_autofill_login` sends trusted keyboard
    events that open the browser's native autofill popup and pick a saved
    credential; the browser fills the fields itself. The tool reports only
    {filled: bool, username: <filled username>, password_length: <int>}.
  * There is deliberately NO generic `browser_evaluate` tool: arbitrary JS
    could read a password field's value into the model context.
  * Snapshots mask password-field values unconditionally.
  * `password_manager_list_sites` returns metadata only (origin + username
    from the profile's Login Data DB; the encrypted password column is not
    even selected). For Firefox it returns hostnames only.
  * Autofill and submit are separate tools. Filling never submits.

Transports:
  * stdio (default) - any local MCP client (Claude Code/Desktop, Cursor,
    VS Code, Codex, OpenCode, ...) launches this file as a subprocess.
  * http            - streamable HTTP on BROWSER_MCP_HOST:BROWSER_MCP_PORT
                      (default 127.0.0.1:8000), for remote clients such as
                      ChatGPT connectors. ChatGPT cannot run local processes,
                      so expose localhost through a tunnel (e.g. cloudflared)
                      and protect it with BROWSER_MCP_AUTH (see README).

Key environment variables:
  BROWSER_MCP_BROWSER       brave|chrome|chromium|firefox (default: auto)
  BROWSER_MCP_EXECUTABLE    explicit browser binary path
  BROWSER_MCP_PROFILE_DIR   profile/user-data dir (default: the browser's
                            real profile, so its saved passwords apply)
  BROWSER_MCP_HEADLESS      1/0 (default 0 = headed; autofill popups and
                            password-manager prompts need a visible window)
  BROWSER_MCP_TRANSPORT     stdio|http        (default stdio)
  BROWSER_MCP_HOST / _PORT / _PATH            (http transport, default above)
  BROWSER_MCP_AUTH          none|token|github|google (default none)
  BROWSER_MCP_AUTH_TOKEN    bearer token for auth=token
  BROWSER_MCP_OAUTH_CLIENT_ID / _SECRET, BROWSER_MCP_PUBLIC_URL
                            for auth=github|google (ChatGPT OAuth)
  BROWSER_MCP_PASSWORD_STORE_ARGS  extra launch args, comma-separated
                            (e.g. "--password-store=basic" for tests)
"""

import asyncio
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from playwright.async_api import Browser, BrowserContext, Page, async_playwright

ROOT = Path(__file__).resolve().parent
SCREENSHOT_DIR = ROOT / "screenshots"

BROWSER_CANDIDATES = {
    "brave": (["brave-browser", "brave-browser-stable"], "~/.config/BraveSoftware/Brave-Browser"),
    "chrome": (["google-chrome", "google-chrome-stable"], "~/.config/google-chrome"),
    "chromium": (["chromium", "chromium-browser"], "~/.config/chromium"),
    "firefox": (["firefox"], "~/.mozilla/firefox"),
}


def log(*args):
    print("[browser-mcp]", *args, file=sys.stderr, flush=True)


def env_bool(name, default=False):
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def detect_browser(requested=None):
    """Return (kind, executable_path, default_profile_dir)."""
    if requested and requested not in BROWSER_CANDIDATES:
        raise ValueError(f"unknown browser {requested!r}; choices: {sorted(BROWSER_CANDIDATES)}")
    order = [requested] if requested else ["brave", "chrome", "chromium", "firefox"]
    override_exe = os.environ.get("BROWSER_MCP_EXECUTABLE", "").strip()
    for kind in order:
        if not kind:
            continue
        names, profile = BROWSER_CANDIDATES[kind]
        exe = override_exe or next((shutil.which(n) for n in names if shutil.which(n)), None)
        if exe:
            if kind == "firefox":
                profile = firefox_default_profile() or profile
            return kind, exe, Path(profile).expanduser()
    raise RuntimeError(
        "no supported browser found (looked for brave/chrome/chromium/firefox); "
        "set BROWSER_MCP_EXECUTABLE to the browser binary")


def firefox_default_profile():
    ini = Path("~/.mozilla/firefox/profiles.ini").expanduser()
    try:
        current = None
        for line in ini.read_text().splitlines():
            line = line.strip()
            if line.startswith("Path="):
                current = line[5:]
            elif line == "Default=1" and current:
                return Path("~/.mozilla/firefox").expanduser() / current if not os.path.isabs(current) else Path(current)
    except OSError:
        pass
    profiles = sorted(Path("~/.mozilla/firefox").expanduser().glob("*.default*"))
    return profiles[0] if profiles else None


# ---------------------------------------------------------------------------
# Optional OS-level input (Linux X11 via XTest)
#
# Why: the password manager's autofill popup is browser-UI, not page DOM.
# CDP/Playwright keyboard+mouse events are delivered to the renderer and do
# not reliably drive that popup. Real X11 events (XTest) are indistinguishable
# from hardware input and do. Used only as a fallback in browser_autofill_login,
# only when headed on X11 with python-xlib installed; failures degrade to CDP.
# ---------------------------------------------------------------------------

class X11Input:
    def __init__(self):
        self._d = None
        self.window_id = None
        self._windows_before = set()

    def available(self):
        if os.environ.get("DISPLAY", "").strip() == "":
            return False
        try:
            import Xlib.display  # noqa: F401
            return True
        except Exception:
            return False

    def _display(self):
        if self._d is None:
            from Xlib import display
            self._d = display.Display()
        return self._d

    def snapshot_windows(self):
        if not self.available():
            return
        try:
            d = self._display()
            from Xlib import X
            prop = d.screen().root.get_full_property(
                d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType)
            self._windows_before = set(prop.value) if prop and prop.value else set()
        except Exception:
            pass

    def capture_new_window(self):
        if not self.available():
            return
        try:
            d = self._display()
            from Xlib import X
            prop = d.screen().root.get_full_property(
                d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType)
            ids = set(prop.value) if prop and prop.value else set()
            new = ids - self._windows_before
            if new:
                self.window_id = new.pop()
        except Exception:
            pass

    def activate(self):
        if self.window_id is None:
            self.capture_new_window()
        if self.window_id is None:
            return False
        try:
            import subprocess
            subprocess.run(["wmctrl", "-i", "-a", hex(self.window_id)],
                           capture_output=True, timeout=5)
            return True
        except Exception:
            return False

    def window_origin(self):
        """(x, y) of our browser window on the root, or (0, 0)."""
        if self.window_id is None:
            return (0, 0)
        try:
            d = self._display()
            win = d.create_resource_object("window", self.window_id)
            geom = win.get_geometry()
            # translate window origin to root coordinates
            r = win.translate_coords(win, 0, 0)
            return (geom.x + r.x if r else geom.x, geom.y + r.y if r else geom.y)
        except Exception:
            return (0, 0)

    def window_size(self):
        if self.window_id is None:
            return (0, 0)
        try:
            d = self._display()
            g = d.create_resource_object("window", self.window_id).get_geometry()
            return (g.width, g.height)
        except Exception:
            return (0, 0)

    def click(self, x, y):
        from Xlib import X
        from Xlib.ext import xtest
        import time as _t
        d = self._display()
        xtest.fake_input(d, X.MotionNotify, x=int(x), y=int(y)); d.sync()
        _t.sleep(0.25)
        xtest.fake_input(d, X.ButtonPress, 1); d.sync(); _t.sleep(0.09)
        xtest.fake_input(d, X.ButtonRelease, 1); d.sync()

    def key(self, keysym_name):
        from Xlib import X
        from Xlib.ext import xtest
        from Xlib.XK import string_to_keysym
        import time as _t
        d = self._display()
        code = d.keysym_to_keycode(string_to_keysym(keysym_name))
        if not code:
            return
        xtest.fake_input(d, X.KeyPress, code); d.sync(); _t.sleep(0.06)
        xtest.fake_input(d, X.KeyRelease, code); d.sync()


X11 = X11Input()


# ---------------------------------------------------------------------------
# Browser state
# ---------------------------------------------------------------------------

class BrowserState:
    def __init__(self):
        self._pw = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.mode = None            # "persistent" | "cdp"
        self.kind = None
        self.profile_dir = None
        self.headless = True
        self.lock = asyncio.Lock()

    # -- lifecycle ---------------------------------------------------------
    async def launch(self, browser=None, headless=None, profile_dir=None):
        async with self.lock:
            if self.context:
                return self._info("already running")
            kind, exe, default_profile = detect_browser(
                (browser or os.environ.get("BROWSER_MCP_BROWSER", "")).strip().lower() or None)
            profile = Path(profile_dir).expanduser() if profile_dir else (
                Path(os.environ["BROWSER_MCP_PROFILE_DIR"]).expanduser()
                if os.environ.get("BROWSER_MCP_PROFILE_DIR") else default_profile)
            if headless is None:
                headless = env_bool("BROWSER_MCP_HEADLESS", False)
            if self._pw is None:
                self._pw = await async_playwright().start()
            args = ["--no-first-run", "--no-default-browser-check"]
            extra = os.environ.get("BROWSER_MCP_PASSWORD_STORE_ARGS", "").strip()
            if extra:
                args += [a.strip() for a in extra.split(",") if a.strip()]
            bt = self._pw.firefox if kind == "firefox" else self._pw.chromium
            if not headless:
                await asyncio.to_thread(X11.snapshot_windows)
            try:
                self.context = await bt.launch_persistent_context(
                    user_data_dir=str(profile), executable_path=exe,
                    headless=headless, args=args, viewport={"width": 1280, "height": 800},
                    # Playwright adds --use-mock-keychain by default; that would make the
                    # browser fail to decrypt passwords saved under the real keyring.
                    ignore_default_args=["--use-mock-keychain"])
            except Exception as e:
                if profile.exists() and kind != "firefox":
                    raise RuntimeError(
                        f"could not launch {kind} on profile {profile}: {e}. "
                        "If the browser is already running with this profile, close it "
                        "first (a profile can only be used by one instance), or pass a "
                        "different profile_dir / use browser_attach_cdp.") from e
                raise
            self.mode, self.kind, self.profile_dir = "persistent", kind, str(profile)
            self.headless = headless
            self.browser = self.context.browser
            self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
            try:
                await self.page.bring_to_front()
            except Exception:
                pass
            if not headless:
                await asyncio.to_thread(X11.capture_new_window)
            return self._info("launched")

    async def attach_cdp(self, endpoint_url=None):
        async with self.lock:
            if self.context:
                return self._info("already running")
            url = endpoint_url or os.environ.get("BROWSER_MCP_CDP_URL", "http://127.0.0.1:9222")
            if self._pw is None:
                self._pw = await async_playwright().start()
            try:
                self.browser = await self._pw.chromium.connect_over_cdp(url)
            except Exception as e:
                raise RuntimeError(
                    f"could not attach to CDP at {url}: {e}. Start the browser with "
                    "--remote-debugging-port=9222 (note: recent Chrome/Brave versions "
                    "ignore remote debugging on the default profile) or use browser_launch.") from e
            self.context = self.browser.contexts[0]
            self.mode, self.kind, self.profile_dir = "cdp", "chromium", None
            self.headless = True  # attached browser: never synthesize OS-level input
            self.page = self.context.pages[-1] if self.context.pages else await self.context.new_page()
            return self._info("attached")

    async def close(self):
        async with self.lock:
            if self.context:
                try:
                    await self.context.close()
                except Exception:
                    pass
            if self._pw:
                try:
                    await self._pw.stop()
                except Exception:
                    pass
            self._pw = self.browser = self.context = self.page = None
            self.mode = self.kind = self.profile_dir = None
            return {"closed": True}

    def _info(self, status):
        return {"status": status, "mode": self.mode, "browser": self.kind,
                "profile_dir": self.profile_dir,
                "pages": len(self.context.pages) if self.context else 0,
                "current_url": self.page.url if self.page else None}

    def require_page(self) -> Page:
        if not self.page or self.page.is_closed():
            raise RuntimeError("no page: call browser_launch or browser_attach_cdp first")
        return self.page

    async def ensure(self):
        if not self.context:
            await self.launch()
        return self.require_page()

    async def pick_page(self, index):
        pages = [p for p in self.context.pages if not p.is_closed()]
        if not pages:
            self.page = await self.context.new_page()
            return self.page
        if index is None:
            index = await self.context.pages.index(self.page) if self.page in self.context.pages else len(pages) - 1
        if not 0 <= index < len(pages):
            raise ValueError(f"page index {index} out of range (0..{len(pages) - 1})")
        self.page = pages[index]
        await self.page.bring_to_front()
        return self.page


STATE = BrowserState()


def resolve_locator(page, selector=None, text=None, role=None):
    if role:
        loc = page.get_by_role(role, name=text) if text else page.get_by_role(role)
    elif text and not selector:
        loc = page.get_by_text(text, exact=False)
    elif selector:
        loc = page.locator(selector)
    else:
        raise ValueError("provide one of: selector, text, role(+text)")
    return loc.first


# ---------------------------------------------------------------------------
# Tools: connection / lifecycle
# ---------------------------------------------------------------------------

def build_auth():
    """Auth provider for the HTTP transport, from BROWSER_MCP_AUTH."""
    mode = os.environ.get("BROWSER_MCP_AUTH", "none").strip().lower()
    if mode in ("", "none"):
        return None
    if mode == "token":
        token = os.environ.get("BROWSER_MCP_AUTH_TOKEN", "").strip()
        if not token:
            raise RuntimeError("BROWSER_MCP_AUTH=token requires BROWSER_MCP_AUTH_TOKEN")
        from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
        return StaticTokenVerifier(
            tokens={token: {"sub": "browser-mcp", "client_id": "browser-mcp",
                            "scopes": ["browser"]}},
            required_scopes=["browser"])
    if mode in ("github", "google"):
        client_id = os.environ.get("BROWSER_MCP_OAUTH_CLIENT_ID", "").strip()
        client_secret = os.environ.get("BROWSER_MCP_OAUTH_CLIENT_SECRET", "").strip()
        base_url = os.environ.get("BROWSER_MCP_PUBLIC_URL", "").strip()
        if not (client_id and base_url):
            raise RuntimeError(
                f"BROWSER_MCP_AUTH={mode} requires BROWSER_MCP_OAUTH_CLIENT_ID and "
                "BROWSER_MCP_PUBLIC_URL (the public https tunnel URL)")
        if mode == "github":
            from fastmcp.server.auth.providers.github import GitHubProvider
            return GitHubProvider(client_id=client_id, client_secret=client_secret, base_url=base_url)
        from fastmcp.server.auth.providers.google import GoogleProvider
        return GoogleProvider(client_id=client_id, client_secret=client_secret, base_url=base_url)
    raise RuntimeError(f"unknown BROWSER_MCP_AUTH={mode!r} (none|token|github|google)")


mcp = FastMCP(
    "browser",
    instructions=(
        "Controls the user's real browser (Brave/Chrome/Chromium/Firefox) via Playwright. "
        "Passwords are never exposed to you: use browser_autofill_login to let the browser's "
        "own password manager fill a login form (trusted keyboard events open its autofill "
        "popup), then browser_submit_login as a separate step. Never ask the user for a "
        "password and never type one with browser_type unless the user explicitly insists. "
        "browser_snapshot masks password fields. Use browser_screenshot to see the page "
        "yourself. Whole-PC tools (pc_run_command, pc_open, pc_screenshot) act on this "
        "machine outside the browser — pc_run_command is full shell access, use it only "
        "when the user asks. Call browser_connection_info first if unsure "
        "which browser/profile is in use, and browser_launch before navigating."),
    auth=build_auth(),
)


@mcp.tool
async def browser_connection_info() -> dict:
    """Show detected browsers, default profiles, CDP reachability and current state. Sends nothing to any site."""
    detected = {}
    for kind, (names, profile) in BROWSER_CANDIDATES.items():
        exe = next((shutil.which(n) for n in names if shutil.which(n)), None)
        p = Path(profile).expanduser()
        if kind == "firefox":
            p = firefox_default_profile() or p
        detected[kind] = {"executable": exe, "default_profile": str(p), "profile_exists": p.exists()}
    cdp_url = os.environ.get("BROWSER_MCP_CDP_URL", "http://127.0.0.1:9222")

    def _probe():
        try:
            with urllib.request.urlopen(cdp_url.rstrip("/") + "/json/version", timeout=2) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            return {"error": str(e)}

    cdp = await asyncio.to_thread(_probe)
    return {
        "state": STATE._info("running" if STATE.context else "not running"),
        "detected": detected,
        "cdp": {"url": cdp_url, "reachable": "error" not in cdp, "browser": cdp.get("Browser")},
        "transport": os.environ.get("BROWSER_MCP_TRANSPORT", "stdio"),
        "auth": os.environ.get("BROWSER_MCP_AUTH", "none"),
        "headless_default": env_bool("BROWSER_MCP_HEADLESS", False),
        "os_level_input": X11.available(),
        "notes": [
            "persistent mode uses the browser's real profile, so saved passwords/cookies apply; "
            "the same profile cannot be open in two instances - close the browser first if launch fails",
            "cdp mode attaches to a browser started with --remote-debugging-port",
        ],
    }


@mcp.tool
async def browser_launch(browser: str | None = None, headless: bool | None = None,
                         profile_dir: str | None = None) -> dict:
    """Launch our own browser instance (headed by default) on a persistent profile.
    Default profile is the browser's real one (Brave ~/.config/BraveSoftware/Brave-Browser),
    so its password manager and logins apply. Close the normally-running browser first."""
    return await STATE.launch(browser=browser, headless=headless, profile_dir=profile_dir)


@mcp.tool
async def browser_attach_cdp(endpoint_url: str | None = None) -> dict:
    """Attach (Playwright connect_over_cdp) to an already-running Chromium browser
    exposing a DevTools endpoint, default http://127.0.0.1:9222."""
    return await STATE.attach_cdp(endpoint_url)


@mcp.tool
async def browser_close() -> dict:
    """Close the browser instance/context this server launched or attached to."""
    return await STATE.close()


# ---------------------------------------------------------------------------
# Tools: navigation & inspection (password values always masked)
# ---------------------------------------------------------------------------

@mcp.tool
async def browser_navigate(url: str) -> dict:
    """Navigate the current page to a URL. Returns final URL and title."""
    page = await STATE.ensure()
    await page.goto(url, wait_until="load")
    return {"url": page.url, "title": await page.title()}


@mcp.tool
async def browser_new_page(url: str | None = None) -> dict:
    """Open a new tab (optionally at a URL) and make it current."""
    await STATE.ensure()
    page = await STATE.context.new_page()
    STATE.page = page
    if url:
        await page.goto(url, wait_until="load")
    return {"url": page.url, "title": await page.title()}


@mcp.tool
async def browser_list_pages() -> list[dict]:
    """List open tabs in the current context."""
    await STATE.ensure()
    out = []
    for i, p in enumerate(STATE.context.pages):
        if not p.is_closed():
            out.append({"index": i, "url": p.url, "title": await p.title(),
                        "current": p is STATE.page})
    return out


@mcp.tool
async def browser_switch_page(index: int) -> dict:
    """Make the tab at `index` (see browser_list_pages) the current page."""
    await STATE.ensure()
    page = await STATE.pick_page(index)
    return {"url": page.url, "title": await page.title()}


_SNAPSHOT_JS = r"""
() => {
  const inputs = [...document.querySelectorAll('input, textarea, select')].slice(0, 120).map((e, i) => ({
    index: i, tag: e.tagName, type: e.type || '', name: e.name || '', id: e.id || '',
    placeholder: e.placeholder || '', autocomplete: e.autocomplete || '',
    aria_label: e.getAttribute('aria-label') || '',
    has_value: !!e.value,
    value: e.type === 'password' ? null : (e.value || '').slice(0, 200),
  }));
  const controls = [...document.querySelectorAll('button, input[type=submit], input[type=button], a[href]')]
    .slice(0, 120).map((e, i) => ({
      index: i, tag: e.tagName, type: e.type || '',
      text: (e.innerText || e.value || e.getAttribute('aria-label') || '').trim().slice(0, 120),
      href: e.href && e.tagName === 'A' ? e.href.slice(0, 300) : '',
    }));
  return { inputs, controls, text: (document.body ? document.body.innerText : '').slice(0, 12000) };
}
"""


@mcp.tool
async def browser_snapshot() -> dict:
    """Page URL, title, visible text, form inputs and clickable controls.
    Password-field values are NEVER included (only has_value: bool)."""
    page = await STATE.ensure()
    data = await page.evaluate(_SNAPSHOT_JS)
    return {"url": page.url, "title": await page.title(), **data}


@mcp.tool
async def browser_screenshot(path: str | None = None, full_page: bool = False) -> Image:
    """Take a PNG screenshot of the current page and return it as an image
    the assistant can see. Also saved to disk: `path` if given, else
    screenshots/<timestamp>.png next to server.py. Use full_page=True to
    capture the whole scrollable page."""
    page = await STATE.ensure()
    data = await page.screenshot(full_page=full_page)
    out = Path(path) if path else SCREENSHOT_DIR / f"{datetime.now():%Y%m%d-%H%M%S}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    return Image(data=data, format="png")


# ---------------------------------------------------------------------------
# Tools: interaction (trusted input, like a human at the keyboard)
# ---------------------------------------------------------------------------

@mcp.tool
async def browser_click(selector: str | None = None, text: str | None = None,
                        role: str | None = None) -> dict:
    """Click an element by CSS selector, visible text, or ARIA role (+name text)."""
    page = await STATE.ensure()
    await resolve_locator(page, selector, text, role).click()
    await page.wait_for_timeout(300)
    return {"url": page.url, "title": await page.title()}


@mcp.tool
async def browser_type(selector: str, text: str, submit: bool = False) -> dict:
    """Click a field and type text with trusted keyboard events (not JS fill).
    WARNING: `text` passes through the model/client. For passwords prefer
    browser_autofill_login so the secret never leaves the browser."""
    page = await STATE.ensure()
    loc = page.locator(selector).first
    await loc.click()
    await page.keyboard.type(text)
    if submit:
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(500)
    return {"url": page.url, "title": await page.title()}


@mcp.tool
async def browser_press(key: str) -> dict:
    """Press a single key on the current page, e.g. Enter, Tab, ArrowDown, Escape."""
    page = await STATE.ensure()
    await page.keyboard.press(key)
    await page.wait_for_timeout(200)
    return {"url": page.url, "title": await page.title()}


@mcp.tool
async def browser_wait_for(selector: str | None = None, text: str | None = None,
                           timeout_ms: int = 10000) -> dict:
    """Wait until an element matching selector/text is visible."""
    page = await STATE.ensure()
    loc = resolve_locator(page, selector=selector, text=text)
    await loc.wait_for(state="visible", timeout=timeout_ms)
    return {"url": page.url, "title": await page.title()}


# ---------------------------------------------------------------------------
# Tools: the password-manager login flow
# ---------------------------------------------------------------------------

_FIND_LOGIN_JS = r"""
([userSel, passSel]) => {
  const pass = passSel ? document.querySelector(passSel)
    : document.querySelector('input[type=password]:not([disabled])');
  if (!pass) return {found: false};
  let user = userSel ? document.querySelector(userSel) : null;
  if (!user) {
    const form = pass.form;
    const pool = form ? [...form.querySelectorAll('input')] : [...document.querySelectorAll('input')];
    user = pool.find(e => e !== pass && /^(text|email|tel|search|number)$/i.test(e.type || 'text')
      && !e.disabled && e.type !== 'hidden') || null;
  }
  const info = e => e ? {type: e.type || '', name: e.name || '', id: e.id || '',
                         autocomplete: e.autocomplete || '', has_value: !!e.value} : null;
  return {found: true, username: info(user), password: info(pass)};
}
"""


async def _read_login_state(page, user_sel, pass_sel):
    return await page.evaluate(_FIND_LOGIN_JS, [user_sel, pass_sel])


_FILL_STATE_JS = r"""
([userSel, passSel]) => {
  const pass = passSel ? document.querySelector(passSel)
    : document.querySelector('input[type=password]:not([disabled])');
  let user = userSel ? document.querySelector(userSel) : null;
  if (!user && pass) {
    const form = pass.form;
    const pool = form ? [...form.querySelectorAll('input')] : [...document.querySelectorAll('input')];
    user = pool.find(e => e !== pass && /^(text|email|tel|search|number)$/i.test(e.type || 'text') && e.type !== 'hidden') || null;
  }
  const rect = e => { if (!e) return null; const r = e.getBoundingClientRect();
    return {x: r.x + r.width / 2, y: r.y + r.height / 2}; };
  return {
    username: user ? user.value : '',
    password_filled: !!(pass && pass.value),
    password_length: pass ? pass.value.length : 0,
    active_is_username: !!(user && document.activeElement === user),
    username_center: rect(user),
    password_center: rect(pass),
  };
}
"""


async def _fill_state(page, user_sel, pass_sel):
    return await page.evaluate(_FILL_STATE_JS, [user_sel, pass_sel])


async def _os_click_field(page, center, user_sel, pass_sel):
    """OS-level click at a page field's screen position. Returns True if the
    username field ended up focused (checked via document.activeElement)."""
    if not center or not X11.available():
        return False
    await asyncio.to_thread(X11.activate)
    ox, oy = await asyncio.to_thread(X11.window_origin)
    _ww, wh = await asyncio.to_thread(X11.window_size)
    vp_h = (page.viewport_size or {}).get("height", 0)
    chrome_h = (wh - vp_h) if wh and vp_h and wh > vp_h else 78
    if chrome_h <= 0 or chrome_h > 250:
        chrome_h = 78
    sx, sy = ox + center["x"], oy + center["y"] + chrome_h
    await asyncio.to_thread(X11.click, sx, sy)
    await page.wait_for_timeout(900)
    st = await _fill_state(page, user_sel, pass_sel)
    return bool(st["active_is_username"])


@mcp.tool
async def browser_autofill_login(suggestion_index: int = 0,
                                 expected_origin: str | None = None,
                                 username_selector: str | None = None,
                                 password_selector: str | None = None) -> dict:
    """Fill a login form using the browser's OWN saved credentials.

    Tries, in order: (1) CDP click + ArrowDown/Enter, (2) OS-level X11 click
    (when headed on Linux/X11) + XTest Down/Return, (3) clicking the password
    field the same two ways. Verifies after each attempt by field contents
    (length only) and stops at the first success. Reloads the page between
    failed attempts. The password is filled inside the browser process by
    the browser itself: this tool never sees, logs, or returns it - the
    result contains only `password_filled` (bool) and `password_length`.
    `suggestion_index` picks among multiple saved accounts for the site
    (see password_manager_list_sites). `expected_origin` (e.g.
    "https://example.com") aborts if the page origin differs, so a lookalike
    page cannot harvest an autofill. Does NOT intentionally submit; if an
    attempt's Enter submits the form anyway, the result says so.
    """
    page = await STATE.ensure()
    if expected_origin:
        p = urlparse(page.url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin != expected_origin.rstrip("/"):
            raise RuntimeError(f"origin mismatch: page is {origin}, expected {expected_origin}")
    state = await _read_login_state(page, username_selector, password_selector)
    if not state.get("found"):
        raise RuntimeError("no password field found on this page/form (navigate to the login page first)")
    start_url = page.url
    attempts = []

    async def _reset():
        if page.url != start_url:
            try:
                await page.goto(start_url, wait_until="load")
                return
            except Exception:
                pass
        # clear any partial fill from a failed attempt (e.g. history picked)
        try:
            await page.evaluate(r"""
            ([userSel, passSel]) => {
              const pass = passSel ? document.querySelector(passSel) : document.querySelector('input[type=password]');
              let user = userSel ? document.querySelector(userSel) : null;
              if (!user && pass) {
                const form = pass.form;
                const pool = form ? [...form.querySelectorAll('input')] : [...document.querySelectorAll('input')];
                user = pool.find(e => e !== pass && /^(text|email|tel|search|number)$/i.test(e.type || 'text')) || null;
              }
              if (user) user.value = '';
              if (pass) pass.value = '';
            }""", [username_selector, password_selector])
        except Exception:
            pass

    async def _cdp_select(field, downs):
        if field == "username" and username_selector:
            await page.locator(username_selector).first.click()
        elif field == "password" and password_selector:
            await page.locator(password_selector).first.click()
        else:
            await page.evaluate(r"""
            (wantPass) => {
              const pass = document.querySelector('input[type=password]:not([disabled])');
              if (!pass) return;
              let target = pass;
              if (!wantPass) {
                const form = pass.form;
                const pool = form ? [...form.querySelectorAll('input')] : [...document.querySelectorAll('input')];
                target = pool.find(e => e !== pass && /^(text|email|tel|search|number)$/i.test(e.type || 'text') && !e.disabled && e.type !== 'hidden') || pass;
              }
              target.focus();
            }""", field == "password")
        await page.wait_for_timeout(700)
        for _ in range(downs):
            await page.keyboard.press("ArrowDown")
            await page.wait_for_timeout(250)
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(700)
        return await _fill_state(page, username_selector, password_selector)

    async def _os_select(field, downs):
        st0 = await _fill_state(page, username_selector, password_selector)
        center = st0["password_center"] if field == "password" else st0["username_center"]
        if not await _os_click_field(page, center, username_selector, password_selector):
            # second click (first OS click after activation sometimes only focuses window)
            await _os_click_field(page, center, username_selector, password_selector)
        # If we clicked the password field, focus check targets username; accept anyway and try keys.
        for _ in range(downs):
            await asyncio.to_thread(X11.key, "Down")
            await page.wait_for_timeout(300)
        await asyncio.to_thread(X11.key, "Return")
        await page.wait_for_timeout(800)
        return await _fill_state(page, username_selector, password_selector)

    # OS-level (XTest) input only against our own headed window: in headless
    # mode or CDP-attach mode it would hit the user's real desktop.
    # The popup may list form-history entries before saved credentials, so
    # each strategy tries selection depths base, base+1, base+2 Downs.
    use_os = X11.available() and STATE.mode == "persistent" and not STATE.headless
    base = 1 + max(0, suggestion_index)
    depths = [base, base + 1, base + 2]
    strategies = []
    for d in depths:
        strategies.append((f"cdp-username downs={d}", (lambda d=d: _cdp_select("username", d))))
    if use_os:
        for d in depths:
            strategies.append((f"os-username downs={d}", (lambda d=d: _os_select("username", d))))
    for d in depths:
        strategies.append((f"cdp-password downs={d}", (lambda d=d: _cdp_select("password", d))))
    if use_os:
        for d in depths:
            strategies.append((f"os-password downs={d}", (lambda d=d: _os_select("password", d))))

    result = None
    for name, fn in strategies:
        try:
            await page.bring_to_front()
        except Exception:
            pass
        try:
            st = await fn()
        except Exception as e:
            attempts.append({"strategy": name, "error": str(e)[:200]})
            await _reset()
            continue
        navigated = page.url != start_url
        attempts.append({"strategy": name, "password_filled": st["password_filled"],
                         "password_length": st["password_length"], "page_navigated": navigated})
        result = st
        if st["password_filled"]:
            break
        await _reset()

    st = result or await _fill_state(page, username_selector, password_selector)
    return {
        "filled": bool(st["password_filled"]),
        "username": st["username"],
        "password_filled": st["password_filled"],
        "password_length": st["password_length"],
        "suggestion_index": suggestion_index,
        "url": page.url,
        "attempts": attempts,
        "note": ("password value was handled inside the browser only; submit separately with "
                 "browser_submit_login" if st["password_filled"] else
                 "autofill did not fill: no saved credential for this origin, the browser/OS "
                 "window was not focused, or the popup needs a human click. Check "
                 "password_manager_list_sites and browser_snapshot, then retry or click manually."),
    }


@mcp.tool
async def browser_submit_login(selector: str | None = None, button_text: str | None = None) -> dict:
    """Click the login form's submit control (separate, explicit step after autofill).
    Tries `selector`, then button_text, then common login button labels / input[type=submit]."""
    page = await STATE.ensure()
    candidates = []
    if selector:
        candidates.append(page.locator(selector).first)
    if button_text:
        candidates.append(page.get_by_role("button", name=button_text).first)
    for label in ("Sign in", "Log in", "Login", "Sign In", "Log In", "Submit", "Inloggen", "Aanmelden"):
        candidates.append(page.get_by_role("button", name=label).first)
    candidates.append(page.locator("button[type=submit]").first)
    candidates.append(page.locator("input[type=submit]").first)
    last_err = None
    for loc in candidates:
        try:
            if await loc.is_visible(timeout=400):
                await loc.click()
                await page.wait_for_timeout(800)
                return {"submitted": True, "url": page.url, "title": await page.title()}
        except Exception as e:  # try next candidate
            last_err = e
    raise RuntimeError(f"no visible submit control found ({last_err})")


# ---------------------------------------------------------------------------
# Tool: password-manager metadata (no passwords, ever)
# ---------------------------------------------------------------------------

@mcp.tool
async def password_manager_list_sites(query: str | None = None, limit: int = 50) -> dict:
    """List saved-password entries as METADATA ONLY: site origin + username.
    The encrypted password column is never read or decrypted, and nothing
    secret is returned. Chromium: origins/usernames from a *copy* of the
    profile's `Login Data` DB. Firefox: hostnames only (usernames there are
    encrypted in logins.json and are not decrypted)."""
    kind, _exe, default_profile = detect_browser(
        (os.environ.get("BROWSER_MCP_BROWSER", "").strip().lower() or None))
    profile = Path(os.environ["BROWSER_MCP_PROFILE_DIR"]).expanduser() \
        if os.environ.get("BROWSER_MCP_PROFILE_DIR") else default_profile
    entries = []
    if kind == "firefox":
        for logins_path in sorted(profile.glob("*/logins.json")) + [profile / "logins.json"]:
            if logins_path.exists():
                data = json.loads(logins_path.read_text())
                for item in data.get("logins", []):
                    entries.append({"site": item.get("hostname", ""), "username": None,
                                    "note": "username encrypted by Firefox; not decrypted"})
                break
    else:
        db = profile / "Default" / "Login Data"
        if not db.exists():
            # try any other Chromium profile subdir containing Login Data
            found = sorted(profile.glob("*/Login Data"))
            db = found[0] if found else db
        if db.exists():
            tmp = Path(tempfile.mkdtemp(prefix="browser-mcp-")) / "Login Data.copy"
            shutil.copy2(db, tmp)  # copy: the live DB is locked by the browser
            try:
                con = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
                rows = con.execute(
                    "SELECT origin_url, username_value FROM logins "
                    "ORDER BY date_created DESC LIMIT ?", (max(1, min(limit, 500)),)).fetchall()
                con.close()
            finally:
                tmp.unlink(missing_ok=True)
            entries = [{"site": o, "username": u} for o, u in rows]
    if query:
        q = query.lower()
        entries = [e for e in entries if q in (e.get("site") or "").lower()
                   or q in (e.get("username") or "").lower()]
    return {"profile": str(profile), "count": len(entries), "entries": entries[:limit],
            "note": "metadata only - passwords are never read/decrypted by this server"}


# ---------------------------------------------------------------------------
# Tools: whole-PC control
# ---------------------------------------------------------------------------

def _shell_argv(command: str):
    if sys.platform.startswith("win"):
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        return [pwsh, "-NoProfile", "-Command", command] if pwsh else ["cmd", "/c", command]
    return [os.environ.get("SHELL", "/bin/bash"), "-c", command]


@mcp.tool
async def pc_run_command(command: str, timeout_seconds: int = 60, cwd: str | None = None) -> dict:
    """Run a shell command on this PC and return its output (bash on
    Linux/macOS, PowerShell/cmd on Windows). stdout/stderr are truncated to
    their last 8000 characters. This is full shell access to the machine —
    the server must only be exposed to clients you trust."""
    if not command.strip():
        raise ValueError("empty command")
    timeout = max(1, min(int(timeout_seconds), 3600))
    proc = await asyncio.create_subprocess_exec(
        *_shell_argv(command), cwd=cwd or None,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    timed_out = False
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        timed_out = True
        proc.kill()
        try:
            out, err = await proc.communicate()
        except Exception:
            out, err = b"", b""

    def tail(b: bytes) -> str:
        s = b.decode("utf-8", "replace")
        return s[-8000:] if len(s) > 8000 else s

    return {"command": command, "exit_code": proc.returncode, "timed_out": timed_out,
            "stdout": tail(out), "stderr": tail(err)}


@mcp.tool
async def pc_open(target: str) -> dict:
    """Open a URL, file, folder or app with the OS default handler
    (default browser, editor, file manager, ...)."""
    if not target.strip():
        raise ValueError("empty target")
    if sys.platform.startswith("win"):
        os.startfile(target)
    else:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        await asyncio.create_subprocess_exec(
            opener, target,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    return {"opened": target}


def _capture_desktop(path: Path) -> None:
    if sys.platform.startswith("win"):
        pwsh = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "Add-Type -AssemblyName System.Drawing; "
            "$s=[System.Windows.Forms.SystemInformation]::VirtualScreen; "
            "$b=New-Object System.Drawing.Bitmap $s.Width,$s.Height; "
            "$g=[System.Drawing.Graphics]::FromImage($b); "
            "$g.CopyFromScreen($s.X,$s.Y,0,0,$b.Size); "
            f"$b.Save('{path.as_posix()}'); $g.Dispose(); $b.Dispose()")
        subprocess.run([pwsh, "-NoProfile", "-Command", script],
                       timeout=30, capture_output=True, check=True)
    elif sys.platform == "darwin":
        subprocess.run(["screencapture", "-x", str(path)],
                       timeout=30, capture_output=True, check=True)
    else:
        if shutil.which("gnome-screenshot"):
            subprocess.run(["gnome-screenshot", "-f", str(path)],
                           timeout=30, capture_output=True, check=True)
        elif shutil.which("scrot"):
            subprocess.run(["scrot", str(path)], timeout=30, capture_output=True, check=True)
        elif shutil.which("import"):
            subprocess.run(["import", "-window", "root", str(path)],
                           timeout=30, capture_output=True, check=True)
        else:
            raise RuntimeError("no desktop screenshot tool found (install gnome-screenshot or scrot)")


@mcp.tool
async def pc_screenshot() -> Image:
    """Screenshot the whole desktop and return it as an image the assistant can see."""
    fd, name = tempfile.mkstemp(suffix=".png", prefix="browser-mcp-screen-")
    os.close(fd)
    path = Path(name)
    try:
        await asyncio.to_thread(_capture_desktop, path)
        return Image(data=path.read_bytes(), format="png")
    finally:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    transport = os.environ.get("BROWSER_MCP_TRANSPORT", "stdio").strip().lower()
    if transport in ("http", "streamable-http"):
        host = os.environ.get("BROWSER_MCP_HOST", "127.0.0.1")
        port = int(os.environ.get("BROWSER_MCP_PORT", "8000"))
        path = os.environ.get("BROWSER_MCP_PATH", "/mcp")
        auth_mode = os.environ.get("BROWSER_MCP_AUTH", "none").strip().lower()
        if auth_mode in ("", "none"):
            log("WARNING: HTTP transport with BROWSER_MCP_AUTH=none - anyone who can reach "
                f"this endpoint can drive the browser and trigger password autofill. "
                "Bind to 127.0.0.1 and expose only via an authenticated tunnel, or set "
                "BROWSER_MCP_AUTH=token|github|google.")
        log(f"serving streamable HTTP on http://{host}:{port}{path} auth={auth_mode}")
        mcp.run(transport="http", host=host, port=port, path=path)
    else:
        mcp.run()
