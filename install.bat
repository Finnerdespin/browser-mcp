@echo off
setlocal
cd /d "%~dp0"
where python >nul 2>&1 || (echo Python not found - install Python 3.11+ from https://www.python.org with "Add to PATH" ticked. & exit /b 1)
if not exist .venv\Scripts\python.exe python -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
where cloudflared >nul 2>&1 || winget install --id Cloudflare.cloudflared -e --accept-source-agreements --accept-package-agreements
if not exist "%USERPROFILE%\bin" mkdir "%USERPROFILE%\bin"
> "%USERPROFILE%\bin\chatgpt-connect.bat" echo @echo off
>> "%USERPROFILE%\bin\chatgpt-connect.bat" echo call "%~dp0chatgpt-connect.bat" %%*
powershell -NoProfile -Command "$p=[Environment]::GetEnvironmentVariable('PATH','User'); $d=$env:USERPROFILE+'\bin'; if(($p -split ';') -notcontains $d){[Environment]::SetEnvironmentVariable('PATH',$p+';'+$d,'User'); Write-Host 'Added bin folder to your user PATH.'}"
echo.
echo Installed. Open a NEW terminal and run:
echo   chatgpt-connect
endlocal
