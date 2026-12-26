#!/usr/bin/env bash
# install.sh - set up browser-mcp and the `chatgpt-connect` command (Linux/macOS).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_DIR"

command -v python3 >/dev/null 2>&1 || { echo "python3 not found - install Python 3.11+ first."; exit 1; }

if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv || {
        echo "venv creation failed. On Debian/Ubuntu you may need:"
        echo "  sudo apt install python3.12-venv   (matching your python3 version)"
        exit 1
    }
fi
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt

mkdir -p "$HOME/.local/bin"
if ! command -v cloudflared >/dev/null 2>&1; then
    case "$(uname -m)" in
        x86_64) CF_ARCH=amd64 ;;
        aarch64|arm64) CF_ARCH=arm64 ;;
        *) CF_ARCH=amd64 ;;
    esac
    case "$(uname -s)" in
        Linux) CF_OS=linux ;;
        Darwin) CF_OS=darwin ;;
        *) CF_OS=linux ;;
    esac
    echo "Fetching cloudflared ($CF_OS/$CF_ARCH)..."
    curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-$CF_OS-$CF_ARCH" \
        -o "$HOME/.local/bin/cloudflared"
    chmod +x "$HOME/.local/bin/cloudflared"
    export PATH="$HOME/.local/bin:$PATH"
fi

cat > "$HOME/.local/bin/chatgpt-connect" <<EOF
#!/usr/bin/env bash
exec "$REPO_DIR/chatgpt-connect.sh" "\$@"
EOF
chmod +x "$HOME/.local/bin/chatgpt-connect" "$REPO_DIR/chatgpt-connect.sh"

echo
echo "Installed. Now run anywhere:"
echo "  chatgpt-connect"
echo "(~/.local/bin must be on your PATH - it is by default on most distros.)"
