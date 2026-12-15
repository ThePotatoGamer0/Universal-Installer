@echo off
REM ============================================================================
REM  Universal-Installer - one-click launcher
REM
REM  Double-click this file to download the latest setup_apps.py and run it.
REM  Nothing here needs admin rights. All files are kept inside the Apps folder.
REM ============================================================================
setlocal EnableExtensions EnableDelayedExpansion
title Universal-Installer

REM --- Where everything lives: %USERPROFILE%\Documents\Apps ------------------
REM  The launcher keeps its own files in an ".installer" subfolder here, so the
REM  launcher itself writes nothing to AppData. Start-menu/desktop/startup
REM  shortcuts are the only exception and are recorded in install_log.json.
REM  To use a different Apps location, set UI_APPS_DIR to match the manifest's
REM  "install_dir".
set "UI_APPS_DIR=%USERPROFILE%\Documents\Apps"
set "UI_HOME=%UI_APPS_DIR%\.installer"
set "UI_SCRIPT=%UI_HOME%\setup_apps.py"

REM --- Portable Python (only used when no system Python is found) ------------
set "UI_PY_DIR=%UI_APPS_DIR%\python"
set "UI_PY_EMBED_VER=3.12.7"
set "UI_PY_EMBED_URL=https://www.python.org/ftp/python/%UI_PY_EMBED_VER%/python-%UI_PY_EMBED_VER%-embed-amd64.zip"

REM --- Raw URLs (update the branch here if you ever move off 'main') ---------
set "UI_BASE=https://raw.githubusercontent.com/ThePotatoGamer0/Universal-Installer/main"
set "UI_SCRIPT_URL=%UI_BASE%/setup_apps.py"
set "UI_MANIFEST_URL=%UI_BASE%/apps.json"

echo.
echo   ==========================================================
echo     Universal-Installer
echo     Installing portable apps without admin rights
echo   ==========================================================
echo.

REM --- 1. Make sure we have a working directory -----------------------------
if not exist "%UI_HOME%" (
    mkdir "%UI_HOME%" >nul 2>nul
)
if not exist "%UI_HOME%" (
    echo   [!] Could not create "%UI_HOME%".
    echo       Try running this launcher again, or choose a different account.
    goto :fail
)

REM --- 2. Download the latest script and manifest ---------------------------
echo   [i] Downloading the latest installer from GitHub...
echo.
call :download "%UI_SCRIPT_URL%" "%UI_SCRIPT%"
if errorlevel 1 goto :download_failed
call :download "%UI_MANIFEST_URL%" "%UI_HOME%\apps.json"
if errorlevel 1 goto :download_failed

REM --- 3. Sanity check the download -----------------------------------------
if not exist "%UI_SCRIPT%" (
    echo   [!] The downloaded script is missing. Aborting.
    goto :fail
)
for %%F in ("%UI_SCRIPT%") do set "UI_SIZE=%%~zF"
if "!UI_SIZE!"=="" set "UI_SIZE=0"
if !UI_SIZE! LSS 1024 (
    echo   [!] The downloaded script looks corrupt (too small). Aborting.
    echo       If GitHub was unreachable, check your connection and retry.
    goto :fail
)

REM --- 4. Find a usable Python (system first, then portable) ----------------
set "UI_PY="
set "UI_PY_ARGS="
set "UI_PY_RAW="

REM Check that Python 3 actually executes (avoids the Windows Store alias stub).
python -c "import sys; sys.exit(0 if sys.version_info[0] == 3 else 1)" >nul 2>nul
if not errorlevel 1 (
    set "UI_PY=python"
    set "UI_PY_RAW=1"
    echo   [i] Using system Python.
    goto :have_python
)

py -3 -c "import sys; sys.exit(0 if sys.version_info[0] == 3 else 1)" >nul 2>nul
if not errorlevel 1 (
    set "UI_PY=py"
    set "UI_PY_ARGS=-3"
    set "UI_PY_RAW=1"
    echo   [i] Using system Python (py launcher).
    goto :have_python
)

REM No system Python. Reuse a previously unpacked portable Python if present.
if exist "%UI_PY_DIR%\python.exe" (
    set "UI_PY=%UI_PY_DIR%\python.exe"
    echo   [i] Using portable Python from "%UI_PY_DIR%".
    goto :have_python
)

REM Otherwise fetch the official embeddable Python into the Apps folder.
echo   [i] No system Python found. Setting up a portable Python in "%UI_PY_DIR%"...
echo.
if not exist "%UI_PY_DIR%" (
    mkdir "%UI_PY_DIR%" >nul 2>nul
)
set "UI_PY_ZIP=%UI_HOME%\python-embed.zip"
call :download "%UI_PY_EMBED_URL%" "%UI_PY_ZIP%"
if errorlevel 1 goto :python_failed

echo   [i] Unpacking portable Python...
call :unzip "%UI_PY_ZIP%" "%UI_PY_DIR%"
if errorlevel 1 goto :python_failed
del "%UI_PY_ZIP%" >nul 2>nul

if not exist "%UI_PY_DIR%\python.exe" goto :python_failed
set "UI_PY=%UI_PY_DIR%\python.exe"
echo   [i] Portable Python ready.

:have_python
echo.

REM --- 5. Offer Web mode (a one-off local control server) ---------------
REM  Web mode opens the app list with working Install buttons. It starts a
REM  small server on 127.0.0.1 for that tab only, and it stops when the tab
REM  closes. Nothing starts on login and no protocol is registered.
if /i "%~1"=="--web" goto :webmode
echo.
echo   [i] Open the app list with working Install buttons? (y/N)
set "UI_WEB="
set /p "UI_WEB=      This starts a local server for this session only. "
if /i "%UI_WEB%"=="y" goto :webmode

:run
REM --- 6. Run the installer -------------------------------------------------
echo   [i] Starting Universal-Installer...
echo.
pushd "%UI_APPS_DIR%"
if defined UI_PY_RAW (
    %UI_PY% %UI_PY_ARGS% "%UI_SCRIPT%" --skip-self-update %*
) else (
    "%UI_PY%" "%UI_SCRIPT%" --skip-self-update %*
)
set "UI_EXIT=%ERRORLEVEL%"
popd
goto :after_run

:webmode
echo   [i] Starting Web mode...
echo.
pushd "%UI_APPS_DIR%"
if defined UI_PY_RAW (
    %UI_PY% %UI_PY_ARGS% "%UI_SCRIPT%" --serve --skip-self-update
) else (
    "%UI_PY%" "%UI_SCRIPT%" --serve --skip-self-update
)
set "UI_EXIT=%ERRORLEVEL%"
popd

:after_run

echo.
if not "%UI_EXIT%"=="0" (
    echo   [!] The installer exited with code %UI_EXIT%.
    echo       Review any messages above, then double-click this file to retry.
    pause
    exit /b %UI_EXIT%
)
exit /b 0

REM ============================================================================
REM  Helpers
REM ============================================================================

REM :download <url> <dest>  -> errorlevel 1 on failure
:download
set "DL_URL=%~1"
set "DL_OUT=%~2"
where powershell >nul 2>nul
if errorlevel 1 goto :download_certutil
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; $ErrorActionPreference='Stop'; try { Invoke-WebRequest -UseBasicParsing -Uri '%DL_URL%' -OutFile '%DL_OUT%' } catch { exit 1 }"
set "DL_RC=!ERRORLEVEL!"
if not "!DL_RC!"=="0" exit /b 1
exit /b 0

:download_certutil
certutil -urlcache -split -f "%DL_URL%" "%DL_OUT%" >nul 2>nul
if errorlevel 1 exit /b 1
exit /b 0

REM :unzip <zipfile> <targetdir>  -> errorlevel 1 on failure
:unzip
set "Z_FILE=%~1"
set "Z_DIR=%~2"
where powershell >nul 2>nul
if errorlevel 1 goto :unzip_certutil
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; try { Expand-Archive -LiteralPath '%Z_FILE%' -DestinationPath '%Z_DIR%' -Force } catch { exit 1 }"
set "Z_RC=!ERRORLEVEL!"
if not "!Z_RC!"=="0" exit /b 1
exit /b 0

:unzip_certutil
REM certutil can decode base64 but not zip; fall back to tar (Windows 10 1803+).
where tar >nul 2>nul
if errorlevel 1 exit /b 1
tar -xf "%Z_FILE%" -C "%Z_DIR%"
if errorlevel 1 exit /b 1
exit /b 0

REM ============================================================================

:download_failed
echo   [!] Could not download the installer.
echo       Check your internet connection and try again.
echo.
pause
exit /b 1

:python_failed
echo   [!] Could not set up a portable Python automatically.
echo.
echo       You can install Python 3 manually from:
echo         https://www.python.org/downloads/windows/
echo       On the first screen, tick "Add python.exe to PATH".
echo       Then double-click this file again.
echo.
start "" "https://www.python.org/downloads/windows/"
pause
exit /b 1

:fail
echo.
pause
exit /b 1
