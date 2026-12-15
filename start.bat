@echo off
rem 103 Phone-Chief Service - background start + print health
cd /d "%~dp0"

set PORT=8765
set HEALTH=http://127.0.0.1:%PORT%/v1/health

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] python not found in PATH
    exit /b 1
)

rem Start service in background (log: service.log)
start "phone-chief-service" /min cmd /c "python server.py > service.log 2>&1"

rem Wait for health endpoint to come up
set /a tries=0
:wait_health
python -c "import urllib.request,sys; urllib.request.urlopen('%HEALTH%', timeout=2)" >nul 2>nul
if not errorlevel 1 goto show_health
set /a tries+=1
if %tries% geq 20 (
    echo [ERROR] service did not become healthy, see service.log
    exit /b 1
)
timeout /t 1 /nobreak >nul
goto wait_health

:show_health
echo [OK] service is up. health:
python -c "import urllib.request,json; d=json.load(urllib.request.urlopen('%HEALTH%')); print(json.dumps(d, ensure_ascii=False, indent=2))"

rem Open Web dashboard in browser (start "" avoids Chinese-path issues)
start "" http://127.0.0.1:%PORT%/
