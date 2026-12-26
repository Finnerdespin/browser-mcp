# browser-mcp

A Python MCP server (FastMCP + Playwright) that controls your real browser —
Brave/Chrome/Chromium/Firefox — and can fill login forms using the **browser's
own saved passwords**, without the password ever passing through the AI model.

## Quick start (ChatGPT)

Linux/macOS:

```sh
./install.sh       # venv + dependencies + cloudflared + `chatgpt-connect` command
chatgpt-connect    # run from anywhere: starts MCP + tunnel, prints the URL
```

Windows: run `install.bat`, open a new terminal, run `chatgpt-connect`.

`chatgpt-connect` starts the server on 127.0.0.1:8000 behind a Cloudflare
quick tunnel at a random secret path and prints the full connector URL
(`https://<host>/<random>/mcp`) to paste into ChatGPT (Settings → Apps &
Connectors → Advanced → Developer mode → Create → No authentication).
Ctrl-C stops both. Treat the URL like a password, and see the auth warning
under "Whole-PC control" before leaving it running.

## Security model (by design)

- `browser_autofill_login` opens the browser's native autofill popup with
  trusted keyboard events and picks a saved credential. The browser fills the
  fields itself; the server and the model only ever see
  `password_filled: bool` and `password_length: int`.
- There is deliberately **no generic JavaScript-evaluate tool** — arbitrary JS
  could read a password field into the model context.
- `browser_snapshot` masks password values unconditionally.
- `password_manager_list_sites` returns metadata only (origin + username).
  The encrypted password column is never read or decrypted by this server.
- Autofill and submit are separate tools. Filling never submits.
- `pc_run_command` intentionally executes arbitrary shell commands on this PC.
  That is the point of the PC-control tools, but it means anyone who can call
  this MCP server owns the machine — protect the endpoint accordingly.
- OS-level X11 input (for the autofill popup) is only ever sent to the
  browser window this server launched headed — never in headless or
  CDP-attach mode.

## Install

```sh
cd ~/browser-mcp
python3 -m venv .venv            # on Debian/Ubuntu you may need: sudo apt install python3.12-venv
.venv/bin/pip install -r requirements.txt
```

No browser download needed: the server drives your installed
Brave/Chrome/Chromium/Firefox via its real profile. (For a bundled Chromium
instead: `.venv/bin/playwright install chromium` and set
`BROWSER_MCP_BROWSER=chromium`.)

## Windows (PowerShell)

Prerequisites: Python 3.11+ from python.org ("Add to PATH" ticked), Brave or
Chrome installed, and for ChatGPT access `winget install Cloudflare.cloudflared`.

One-time setup:

```powershell
cd X:\browser-mcp   # your copy of this folder, e.g. on a USB stick
python -m venv .venv
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

(`python-xlib` is in requirements but is only used on Linux/X11; on Windows
the autofill simply uses the CDP strategies.)

Local use (stdio, for Claude Code/Desktop, Cursor, VS Code, Codex, OpenCode):

```powershell
.\.venv\Scripts\python.exe server.py
```

with client config e.g. `"command": "C:\\path\\to\\browser-mcp\\.venv\\Scripts\\python.exe"`,
`"args": ["C:\\path\\to\\browser-mcp\\server.py"]`.

For ChatGPT (HTTP + tunnel), terminal 1 starts the tunnel; note the
`https://xxxx.trycloudflare.com` hostname it prints:

```powershell
cloudflared tunnel --url http://localhost:8000
```

Terminal 2 starts the server (replace `YOUR-TUNNEL-HOST`, and swap the
Brave paths for Chrome if you use Chrome instead):

```powershell
$env:BROWSER_MCP_TRANSPORT="http"
$env:BROWSER_MCP_PORT="8000"
$env:BROWSER_MCP_AUTH="none"
$env:BROWSER_MCP_PATH="/" + (-join (1..32 | ForEach-Object { "0123456789abcdef"[(Get-Random -Minimum 0 -Maximum 16)] })) + "/mcp"
$env:FASTMCP_HTTP_ALLOWED_HOSTS='["YOUR-TUNNEL-HOST","127.0.0.1","localhost"]'
$env:BROWSER_MCP_EXECUTABLE="C:\Program Files\BraveSoftware\Brave\Application\brave.exe"
$env:BROWSER_MCP_PROFILE_DIR="$env:LOCALAPPDATA\BraveSoftware\Brave-Browser\User Data"
.\.venv\Scripts\python.exe server.py
```

The ChatGPT connector URL is `https://YOUR-TUNNEL-HOST` + `$env:BROWSER_MCP_PATH`
(show it with `echo $env:BROWSER_MCP_PATH`); authentication: **No authentication**.
The random path segment is the access secret — treat the URL like a password.
Chrome equivalents: `C:\Program Files\Google\Chrome\Application\chrome.exe` and
`$env:LOCALAPPDATA\Google\Chrome\User Data`. Close the browser before first
launch (a profile can only be open in one instance). For OAuth instead of the
secret path, see the ChatGPT section below.

## Local clients (stdio) — Claude Code/Desktop, Cursor, VS Code, Codex, OpenCode, ...

Standard `mcpServers` JSON (adjust paths):

```json
{
  "mcpServers": {
    "browser": {
      "command": "/home/finn/browser-mcp/.venv/bin/python",
      "args": ["/home/finn/browser-mcp/server.py"],
      "env": {}
    }
  }
}
```

Then ask the assistant to call `browser_launch`, `browser_navigate`, …

## ChatGPT (HTTP + tunnel + OAuth)

ChatGPT connectors cannot run local processes; they need a public HTTPS MCP
endpoint. Run the server in HTTP mode on localhost, expose it with a tunnel,
and protect it with OAuth.

1. **Start the server** (pick an auth mode, see below):

   ```sh
   cd ~/browser-mcp
   BROWSER_MCP_TRANSPORT=http \
   BROWSER_MCP_AUTH=github \
   BROWSER_MCP_OAUTH_CLIENT_ID=<github-oauth-app-client-id> \
   BROWSER_MCP_OAUTH_CLIENT_SECRET=<github-oauth-app-client-secret> \
   BROWSER_MCP_PUBLIC_URL=https://<your-tunnel-host> \
   .venv/bin/python server.py
   ```

2. **Expose localhost** in a second terminal:

   ```sh
   cloudflared tunnel --url http://127.0.0.1:8000
   # prints a https://*.trycloudflare.com URL — use it as <your-tunnel-host> above
   ```

   (For a stable hostname, use a named Cloudflare Tunnel instead of a quick tunnel.)

   FastMCP rejects unknown `Host` headers (HTTP 421) behind tunnels. Allow
   your tunnel hostname explicitly, e.g.
   `FASTMCP_HTTP_ALLOWED_HOSTS='["<your-tunnel-host>","127.0.0.1"]'`
   (JSON list syntax). For a quick no-auth session you can also put a random
   secret in the path, e.g. `BROWSER_MCP_PATH=/<random-hex>/mcp`, and give
   ChatGPT the full URL including that path — treat it as a password.

3. **Create a GitHub OAuth App** (github.com → Settings → Developer settings →
   OAuth Apps): homepage URL = your tunnel URL, authorization callback URL =
   `https://<your-tunnel-host>/auth/callback`. Put its client ID/secret in the
   env above and restart the server.

4. **Add the connector in ChatGPT**: Settings → Apps & Connectors → Advanced →
   enable *Developer mode* → Create → name `Browser`, URL
   `https://<your-tunnel-host>/mcp`, authentication **OAuth** → sign in with
   GitHub when prompted.

Auth alternatives (`BROWSER_MCP_AUTH`):

| Mode | Value | Notes |
|---|---|---|
| `github` / `google` | OAuth proxy | **Recommended for ChatGPT.** Needs `BROWSER_MCP_OAUTH_CLIENT_ID`, `BROWSER_MCP_OAUTH_CLIENT_SECRET`, `BROWSER_MCP_PUBLIC_URL`. |
| `token` | static bearer token (`BROWSER_MCP_AUTH_TOKEN`) | Good for curl/other MCP clients that can send an `Authorization: Bearer …` header. ChatGPT's connector UI does not offer static bearer tokens. |
| `none` | no auth | Local testing only. **Never expose unauthenticated**: anyone reaching the endpoint could drive your browser. |

## Browser behaviour notes

- Headed by default (`BROWSER_MCP_HEADLESS=1` for headless). Autofill popups
  and password-manager prompts need a visible window.
- Persistent mode uses the browser's **real profile**, so its saved passwords
  and cookies apply. A profile can only be open in one instance: if launch
  fails with "profile already in use", close your normally-running browser
  first (your running Brave session keeps using the profile while open), or
  pass `profile_dir` to `browser_launch` for a separate profile.
- `browser_attach_cdp` can instead attach to a browser you started yourself
  with `--remote-debugging-port=9222` (recent Chrome/Brave builds ignore
  remote debugging on the default profile).
- Autofill tries, in order: CDP click + ArrowDown/Enter, OS-level (X11)
  click + Down/Return, then the same on the password field — verifying by
  field length after each attempt. `browser_submit_login` is a separate step.
- Works on Linux/X11 for the OS-level fallback; on other platforms only the
  CDP strategies run. Firefox: autofill relies on the profile's saved
  logins; password-manager listing shows hostnames only (usernames are
  encrypted by Firefox and are not decrypted here).

## Tools (20)

`browser_connection_info`, `browser_launch`, `browser_attach_cdp`,
`browser_close`, `browser_navigate`, `browser_new_page`, `browser_list_pages`,
`browser_switch_page`, `browser_snapshot`, `browser_screenshot`,
`browser_click`, `browser_type`, `browser_press`, `browser_wait_for`,
`browser_autofill_login`, `browser_submit_login`,
`password_manager_list_sites`, `pc_run_command`, `pc_open`, `pc_screenshot`

### Screenshots

- `browser_screenshot` returns the PNG **as an image the assistant can see**
  (and also saves it to disk: given `path`, else `screenshots/<timestamp>.png`).
  `full_page=True` captures the whole scrollable page.

### Whole-PC control

- `pc_run_command(command, timeout_seconds=60, cwd=None)` runs a shell command
  on this machine (bash on Linux/macOS, PowerShell/cmd on Windows) and returns
  stdout/stderr/exit code (truncated, timeouts kill the process). This is full
  shell access — treat the endpoint like a root shell: only expose it to
  clients you trust, preferably with `token`/OAuth auth, never unauthenticated
  on a public tunnel.
- `pc_open(target)` opens a URL, file, folder or app with the OS default handler.
- `pc_screenshot()` captures the whole desktop as an image. On Linux it needs
  `DISPLAY` in the server's environment (normally inherited from the client)
  and `gnome-screenshot` or `scrot` installed.

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `BROWSER_MCP_BROWSER` | auto (brave→chrome→chromium→firefox) | which browser to launch |
| `BROWSER_MCP_EXECUTABLE` | auto-detected | explicit browser binary path |
| `BROWSER_MCP_PROFILE_DIR` | browser's real profile | profile/user-data dir |
| `BROWSER_MCP_HEADLESS` | `0` | `1` = headless |
| `BROWSER_MCP_TRANSPORT` | `stdio` | `http` for remote clients |
| `BROWSER_MCP_HOST` / `BROWSER_MCP_PORT` / `BROWSER_MCP_PATH` | `127.0.0.1` / `8000` / `/mcp` | HTTP endpoint |
| `BROWSER_MCP_AUTH` | `none` | `token` \| `github` \| `google` |
| `BROWSER_MCP_AUTH_TOKEN` | — | bearer token for `token` auth |
| `BROWSER_MCP_OAUTH_CLIENT_ID` / `_SECRET` | — | OAuth app credentials |
| `BROWSER_MCP_PUBLIC_URL` | — | public tunnel URL (OAuth callbacks) |
| `BROWSER_MCP_CDP_URL` | `http://127.0.0.1:9222` | CDP endpoint for attach |

## Verified behaviour

- All 17 tools over stdio and over authenticated HTTP; 401 without token.
- Autofill end-to-end on Brave with a credential Brave saved itself:
  popup opened, suggestion selected, username + password (length 19) filled
  inside the browser; the model-visible result contained no secret.
- Hand-seeded `Login Data` rows are excluded by Brave from autofill
  suggestions (decryption/matching) — test with credentials the browser
  saved itself, on a real site, after closing your running browser so the
  profile is free for `browser_launch`.
