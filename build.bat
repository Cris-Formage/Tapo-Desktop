@echo off
setlocal
cd /d "%~dp0"
rem ====================================================================
rem  Builds Output\TapoDesktop-Setup-VERSION.exe  (run this ONCE, on a Windows PC)
rem  Needs: Python 3.11+ , Inno Setup 6 , internet.
rem  The resulting installer needs NOTHING on the PCs it is installed on.
rem ====================================================================

set "PY="
rem Prefer well-supported Python versions over the newest one
for %%v in (3.13 3.12 3.11) do if not defined PY (py -%%v -c "import sys" >nul 2>&1 && set "PY=py -%%v")
if not defined PY py -3 -c "import sys; sys.exit(0 if sys.version_info>=(3,11) else 1)" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info>=(3,11) else 1)" >nul 2>&1 && set "PY=python"
if not defined PY (
    echo Python 3.11+ is required to BUILD the installer. Get it from https://www.python.org/downloads/
    pause & exit /b 1
)

echo Building Tapo Desktop with:
%PY% --version
echo [1/4] Creating build environment...
if exist build-venv rmdir /s /q build-venv
%PY% -m venv build-venv || ( echo venv failed & pause & exit /b 1 )
set "VPY=%CD%\build-venv\Scripts\python.exe"
"%VPY%" -m pip install --upgrade pip

echo [2/4] Installing dependencies...
"%VPY%" -m pip install --upgrade pyinstaller pyinstaller-hooks-contrib keyring pystray pillow ifaddr || ( echo pip failed & pause & exit /b 1 )
"%VPY%" -m pip install --upgrade "https://github.com/ZeliardM/python-kasa/archive/refs/heads/feature/tpap.zip"
if errorlevel 1 (
    echo.
    echo *** WARNING: TPAP-enabled python-kasa could not be downloaded.
    echo *** Falling back to the official release; TPAP devices will NOT work.
    echo.
    "%VPY%" -m pip install --upgrade python-kasa || ( echo pip failed & pause & exit /b 1 )
)

echo Checking that the crypto library loads on this PC...
"%VPY%" -c "import cryptography.hazmat.primitives.hashes" >nul 2>&1
if errorlevel 1 (
    echo.
    echo *** The "cryptography" library cannot load even outside PyInstaller.
    echo *** Install the Microsoft Visual C++ Redistributable ^(x64^):
    echo ***     https://aka.ms/vs/17/release/vc_redist.x64.exe
    echo *** then run build.bat again.
    pause & exit /b 1
)

echo [3/4] Bundling Python + libraries into TapoDesktop.exe ...
set "PYBASE="
"%VPY%" -c "import sys; print(sys.base_prefix)" > pybase.txt
set /p PYBASE=<pybase.txt
del pybase.txt
set "RT="
if exist "%PYBASE%\vcruntime140.dll"   set RT=%RT% --add-binary "%PYBASE%\vcruntime140.dll;."
if exist "%PYBASE%\vcruntime140_1.dll" set RT=%RT% --add-binary "%PYBASE%\vcruntime140_1.dll;."
if exist "%PYBASE%\msvcp140.dll"       set RT=%RT% --add-binary "%PYBASE%\msvcp140.dll;."
echo Bundling C++ runtime from "%PYBASE%": %RT%
set "ICON="
if exist app.ico set "ICON=--icon app.ico"
"%VPY%" -m PyInstaller --noconfirm --clean --windowed --name TapoDesktop %ICON% ^
    %RT% ^
    --collect-all cryptography ^
    --collect-submodules kasa ^
    --copy-metadata python-kasa ^
    --collect-submodules keyring --copy-metadata keyring ^
    --hidden-import keyring.backends.Windows ^
    --hidden-import pystray._win32 ^
    --hidden-import ifaddr ^
    tapo_desktop.py
if errorlevel 1 ( echo PyInstaller failed & pause & exit /b 1 )

echo [4/4] Building the installer...
set "ISCC="
if exist "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if exist "%ProgramFiles%\Inno Setup 6\ISCC.exe" set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if exist "G:\Program Files\Inno Setup 6\ISCC.exe" set "ISCC=G:\Program Files\Inno Setup 6\ISCC.exe"
if not defined ISCC (
    echo Inno Setup 6 not found. Install it from https://jrsoftware.org/isdl.php
    echo then re-run this script, or open installer.iss and press F9.
    pause & exit /b 1
)
set "VER="
"%VPY%" write_version.py > version.txt
if errorlevel 1 (
    del version.txt >nul 2>&1
    echo Could not read __version__ from tapo_desktop.py ^(see the message above^).
    pause & exit /b 1
)
set /p VER=<version.txt
del version.txt >nul 2>&1
if not defined VER (
    echo write_version.py printed no version.
    pause & exit /b 1
)
echo Version %VER%
"%ISCC%" installer.iss || ( echo Inno Setup failed & pause & exit /b 1 )

echo.
echo Done:  %CD%\Output\TapoDesktop-Setup-%VER%.exe
pause
