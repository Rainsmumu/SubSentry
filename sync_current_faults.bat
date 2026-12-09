@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "SUBSENTRY_ROOT=E:\SubSentry"
if exist "current_version.txt" (
  for %%I in ("%~dp0.") do set "SUBSENTRY_ROOT=%%~fI"
)
if not "%~1"=="" set "SUBSENTRY_ROOT=%~f1"

if not exist "%SUBSENTRY_ROOT%\current_version.txt" (
  echo [ERROR] SubSentry installation was not found at:
  echo %SUBSENTRY_ROOT%
  echo Please run install_update.bat first.
  pause
  exit /b 1
)

set /p "ACTIVE_VERSION="<"%SUBSENTRY_ROOT%\current_version.txt"
set "APP_DIR=%SUBSENTRY_ROOT%\versions\%ACTIVE_VERSION%"
set "VENV_PYTHON=%APP_DIR%\.venv\Scripts\python.exe"

if not exist "%APP_DIR%\sync_current_faults.py" (
  echo [ERROR] Current active version %ACTIVE_VERSION% does not contain sync_current_faults.py.
  echo Please run install_update.bat first to upgrade SubSentry, then run this script.
  pause
  exit /b 1
)

call "%SUBSENTRY_ROOT%\set_env.bat"
call "%SUBSENTRY_ROOT%\resolve_python.bat"

if not exist "%VENV_PYTHON%" (
  if not defined SUBSENTRY_PYTHON_CMD (
    echo [ERROR] Python 3.12 environment was not found.
    pause
    exit /b 1
  )
  set "VENV_PYTHON=%SUBSENTRY_PYTHON_CMD%"
)

"%VENV_PYTHON%" "%SUBSENTRY_ROOT%\windows_manage.py" backup --root "%SUBSENTRY_ROOT%" --reason before-sync-current-faults
if errorlevel 1 goto :failed

pushd "%APP_DIR%"
"%VENV_PYTHON%" sync_current_faults.py
if errorlevel 1 (
  popd
  goto :failed
)
popd

echo Refresh the browser page ^(http://localhost:18765^) to view the updated status.
pause
exit /b 0

:failed
echo.
echo [ERROR] Failed to sync current fault records. Existing data backup was preserved.
pause
exit /b 1
