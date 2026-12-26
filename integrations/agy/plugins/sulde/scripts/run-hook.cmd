@echo off
setlocal EnableExtensions
set "SCRIPT_DIR=%~dp0"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "SULDE_HOST_PROVIDER=agy"
set "PY_EXE="
if defined SULDE_KB_HOME if exist "%SULDE_KB_HOME%\venv\Scripts\python.exe" set "PY_EXE=%SULDE_KB_HOME%\venv\Scripts\python.exe"
if not defined PY_EXE if defined SULDE_HOME if exist "%SULDE_HOME%\data\kb\venv\Scripts\python.exe" set "PY_EXE=%SULDE_HOME%\data\kb\venv\Scripts\python.exe"
if not defined PY_EXE if defined USERPROFILE if exist "%USERPROFILE%\.sulde\data\kb\venv\Scripts\python.exe" set "PY_EXE=%USERPROFILE%\.sulde\data\kb\venv\Scripts\python.exe"
if not defined PY_EXE (
  for /f "delims=" %%P in ('where python.exe 2^>nul') do (
    echo %%P | findstr /I /C:"WindowsApps" >nul
    if errorlevel 1 if not defined PY_EXE set "PY_EXE=%%P"
  )
)
if not defined PY_EXE (
  echo {}
  exit /b 0
)
"%PY_EXE%" -B "%SCRIPT_DIR%run-hook.py" %*
exit /b %ERRORLEVEL%
