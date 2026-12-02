@echo off
rem Builds app\vcam\ipcam_vcam.dll (the Windows 11 virtual camera) with llvm-mingw:
rem   https://github.com/mstorsjo/llvm-mingw  (unzip it, then set LLVM_MINGW to that folder)
if "%LLVM_MINGW%"=="" (echo Set LLVM_MINGW to the llvm-mingw folder. & exit /b 1)
if not exist "%~dp0..\app\vcam" mkdir "%~dp0..\app\vcam"
"%LLVM_MINGW%\bin\x86_64-w64-mingw32-clang++.exe" -O2 -std=c++17 -shared -static ^
  -o "%~dp0..\app\vcam\ipcam_vcam.dll" "%~dp0ipcam_vcam.cpp" "%~dp0ipcam_vcam.def" ^
  -lmfplat -lmfuuid -lole32 -loleaut32 -luuid -ladvapi32 || exit /b 1
echo Built app\vcam\ipcam_vcam.dll
