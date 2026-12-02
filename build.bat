@echo off
rem Builds dist\IPCamWebcam\IPCamWebcam.exe
rem Needs Python 3.10+ with:  pip install -r requirements.txt pyinstaller
rem Set PYTHON=path\to\python.exe to use a specific interpreter (for example a venv).
setlocal
cd /d "%~dp0"
if "%PYTHON%"=="" set PYTHON=python
if not exist "app\vcam\obs-virtualcam-module64.dll" (
  "%PYTHON%" fetch_vcam.py || exit /b 1
)
if not exist "app\vcam\ipcam_vcam.dll" (
  call vcam\build.bat || exit /b 1
)
"%PYTHON%" -m PyInstaller --noconfirm --windowed --name IPCamWebcam ^
  --distpath dist --workpath build --specpath build ^
  --add-binary "%~dp0app\vcam\obs-virtualcam-module64.dll;vcam" ^
  --add-binary "%~dp0app\vcam\obs-virtualcam-module32.dll;vcam" ^
  --add-data "%~dp0app\vcam\placeholder.png;vcam" ^
  --add-binary "%~dp0app\vcam\ipcam_vcam.dll;vcam" ^
  --exclude-module pygame --exclude-module av ^
  app\app.py || exit /b 1
copy /y LICENSE dist\IPCamWebcam\ >nul
copy /y THIRD_PARTY.txt dist\IPCamWebcam\ >nul
echo Built dist\IPCamWebcam\IPCamWebcam.exe
