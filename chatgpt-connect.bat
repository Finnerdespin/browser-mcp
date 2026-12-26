@echo off
setlocal
set "REPO=%~dp0"
set "PY=%REPO%.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
where cloudflared >nul 2>&1 || (echo cloudflared not found - run install.bat first & exit /b 1)

for /f %%i in ('"%PY%" -c "import secrets;print(secrets.token_hex(16))"') do set "SECRET=%%i"

set "BROWSER_MCP_TRANSPORT=http"
set "BROWSER_MCP_AUTH=none"
if not defined BROWSER_MCP_PORT set "BROWSER_MCP_PORT=8000"
set "BROWSER_MCP_PATH=/%SECRET%/mcp"
if not defined BROWSER_MCP_EXECUTABLE if exist "C:\Program Files\BraveSoftware\Brave\Application\brave.exe" set "BROWSER_MCP_EXECUTABLE=C:\Program Files\BraveSoftware\Brave\Application\brave.exe"
if not defined BROWSER_MCP_PROFILE_DIR if exist "%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data" set "BROWSER_MCP_PROFILE_DIR=%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data"

set "TLOG=%TEMP%\browser-mcp-tunnel.log"
if exist "%TLOG%" del "%TLOG%"
start "cloudflared" /b cloudflared tunnel --url http://127.0.0.1:%BROWSER_MCP_PORT% > "%TLOG%" 2>&1

rem tiny URL extractor (avoids quoting hell in a for-loop)
>"%TEMP%\bm-url.py" echo import re
>>"%TEMP%\bm-url.py" echo t=open(r'%TLOG%').read()
>>"%TEMP%\bm-url.py" echo m=re.search(r'https://[a-z0-9-]+\.trycloudflare\.com', t)
>>"%TEMP%\bm-url.py" echo print(m.group(0) if m else '')

set "TUNNEL_URL="
for /L %%n in (1,1,30) do (
  if not defined TUNNEL_URL (
    for /f "delims=" %%u in ('"%PY%" "%TEMP%\bm-url.py" 2^>nul') do if not defined TUNNEL_URL set "TUNNEL_URL=%%u"
    if not defined TUNNEL_URL timeout /t 2 /nobreak >nul
  )
)
if not defined TUNNEL_URL (echo Tunnel failed. Log: & type "%TLOG%" & exit /b 1)

set "TUNNEL_HOST=%TUNNEL_URL:https://=%"
if "%TUNNEL_HOST:~-1%"=="/" set "TUNNEL_HOST=%TUNNEL_HOST:~0,-1%"
set "FASTMCP_HTTP_ALLOWED_HOSTS=["%TUNNEL_HOST%","127.0.0.1","localhost"]"

start "browser-mcp server" /D "%REPO%" cmd /k ""%PY%" server.py"

echo ================================================================
echo  ChatGPT connector URL (Settings -^> Apps ^& Connectors
echo  -^> Advanced -^> Developer mode -^> Create,
echo  authentication: No authentication):
echo.
echo  %TUNNEL_URL%/%SECRET%/mcp
echo.
echo  The random path is the access secret - treat it like a password.
echo  Close the "browser-mcp server" window to stop the server.
echo ================================================================
echo Press any key to stop the tunnel...
pause >nul
taskkill /IM cloudflared.exe /F >nul 2>&1
echo Tunnel stopped. Close the "browser-mcp server" window to stop the server.
endlocal
