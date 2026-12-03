@echo off
setlocal
title TactOS ISO builder
color 0F

echo.
echo  ============================================
echo    TactOS 1.0 - ISO build
echo  ============================================
echo.
echo  Two ways to get TactOS-2.0-beta-amd64.iso:
echo.
echo    [A] Cloud build on GitHub  - RECOMMENDED
echo        No installs on this PC. No WSL. No Docker.
echo        Free. Takes about 30-40 minutes.
echo        Guide: see BUILD-QUICKSTART.md
echo.
echo    [B] Local build with Docker Desktop
echo        Needs WSL2 or Hyper-V installed.
echo        This script does that.
echo.
echo  If Docker is not installed, this script will show
echo  the instructions for route A and exit safely.
echo.

where docker >nul 2>nul
if errorlevel 1 goto nodocker

docker info >nul 2>nul
if errorlevel 1 goto nodaemon

if not exist "%~dp0out" mkdir "%~dp0out" >nul 2>nul
if not exist "%~dp0out" goto nodir

echo  NOTE: if the build fails with a path or volume error,
echo  copy this folder to C:\tactos and run again from there
echo  (Cyrillic folder names sometimes upset Docker Desktop).
echo.

echo  [1/3] Building the builder image  (~2-5 min first time)...
docker build -t tactos-builder -f "%~dp0docker\Dockerfile" "%~dp0."
if errorlevel 1 goto failed

echo.
echo  [2/3] Compiling the ISO  (15-40 min, output below)...
docker run --rm --privileged -v "%~dp0out:/build/out" tactos-builder
if errorlevel 1 goto failed

echo.
echo  [3/3] Done. ISO files in:
echo    %~dp0out
echo.
dir /b "%~dp0out\*.iso" 2>nul
echo.
echo  Write the ISO to a USB stick with balenaEtcher or
echo  Rufus (DD mode), then boot from the stick.
echo.
pause
exit /b 0

:nodocker
echo  ------------------------------------------------
echo   Docker was not found. Use route A - cloud build.
echo  ------------------------------------------------
echo.
echo    1. Create a free account at github.com
echo    2. Create a new empty repository.
echo    3. Upload the contents of this folder to it
echo       (drag and drop works right in the browser).
echo    4. Open the "Actions" tab.
echo    5. Click "Build TactOS ISO" on the left, then
echo       "Run workflow" on the right, then the green button.
echo    6. Wait ~35 minutes. The ISO appears under
echo       "Artifacts" at the bottom of the run page.
echo.
echo  Nothing is installed on this PC. No WSL. No Docker.
echo.
pause
exit /b 1

:nodaemon
echo  ERROR: Docker is installed, but its engine is not running.
echo.
echo  Open Docker Desktop and wait until it says
echo  "Engine running", then run this script again.
echo.
echo  If Docker Desktop asks to enable WSL2 and you do not
echo  want that, use the cloud build instead (route A, above).
echo.
pause
exit /b 1

:nodir
echo  ERROR: cannot create the "out" folder next to this script.
echo.
echo  Check write permissions, or move the whole project
echo  to C:\tactos and try again.
echo.
pause
exit /b 1

:failed
echo.
echo  ERROR: the build failed. Read the messages above.
echo.
echo  Common causes:
echo   - not enough free disk space (needs ~10 GB)
echo   - the project path contains Cyrillic characters
echo   - Docker Desktop has less than 8 GB RAM allocated
echo.
echo  Fallback that always works: route A, cloud build
echo  on GitHub (see BUILD-QUICKSTART.md).
echo.
pause
exit /b 1
