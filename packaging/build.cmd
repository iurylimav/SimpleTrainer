@echo off
rem Builds dist\SimpleTrainer\SimpleTrainer.exe (folder build: starts fast, nothing unpacked to temp)
rem Riders, settings and recordings in dist\SimpleTrainer\data are kept across rebuilds.
cd /d "%~dp0.."
if exist dist\SimpleTrainer\data (
  if exist build\keep-data rmdir /s /q build\keep-data
  if not exist build mkdir build
  move dist\SimpleTrainer\data build\keep-data >nul || (echo Close SimpleTrainer.exe first & exit /b 1)
)
".venv\Scripts\pyinstaller.exe" --noconfirm --clean --windowed --name SimpleTrainer ^
  --distpath dist --workpath build\pyi --paths . ^
  --collect-submodules bleak --collect-submodules winrt --collect-all libusb_package ^
  --collect-submodules openant --collect-submodules simpletrainer --collect-submodules trainercal ^
  --hidden-import qasync --exclude-module tkinter --exclude-module matplotlib ^
  packaging\simpletrainer_app.py
set BUILD_ERR=%errorlevel%
if exist build\keep-data move build\keep-data dist\SimpleTrainer\data >nul
if not "%BUILD_ERR%"=="0" exit /b %BUILD_ERR%
if not exist dist\SimpleTrainer\data\workouts mkdir dist\SimpleTrainer\data\workouts
copy /y data\workouts\*.fit dist\SimpleTrainer\data\workouts\ >nul
echo Built dist\SimpleTrainer\SimpleTrainer.exe

