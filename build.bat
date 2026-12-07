@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "VENV_DIR=.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "PYTHON="
set "BASE_PY="

rem --- 1) Use an existing working virtual environment if possible ---
if exist "%VENV_PY%" (
    "%VENV_PY%" -c "import sys" >nul 2>nul
    if not errorlevel 1 set "PYTHON=%VENV_PY%"
)

rem Reject venvs that inherit system packages: PyInstaller's numpy hook can
rem fail with conda-provided numpy in such an environment.
if defined PYTHON (
    if exist "%VENV_DIR%\pyvenv.cfg" (
        findstr /I /C:"include-system-site-packages = true" "%VENV_DIR%\pyvenv.cfg" >nul 2>nul
        if not errorlevel 1 set "PYTHON="
    )
)

rem --- 2) If the venv is missing/broken, recreate it from a system Python ---
if not defined PYTHON (
    call :find_base_python
    if not defined BASE_PY (
        echo ==================================================
        echo ERROR: No usable Python found.
        echo Install Python 3.11+ and add it to PATH, or create .venv manually.
        echo ==================================================
        goto error
    )

    echo ==================================================
    echo Recreating virtual environment
    echo Base Python: %BASE_PY%
    echo ==================================================

    if exist "%VENV_DIR%" rmdir /s /q "%VENV_DIR%"
    "%BASE_PY%" -m venv "%VENV_DIR%"
    if errorlevel 1 goto error

    set "PYTHON=%VENV_PY%"
    "%PYTHON%" -c "import sys" >nul 2>nul
    if errorlevel 1 goto error
)

echo ==================================================
echo Building AFR interrogator
echo Python: %PYTHON%
echo ==================================================

"%PYTHON%" -m pip install -r requirements.txt
if errorlevel 1 goto error

tasklist /FI "IMAGENAME eq AFR_interrogator.exe" 2>nul | find /I "AFR_interrogator.exe" >nul
if not errorlevel 1 (
    echo ==================================================
    echo ERROR: AFR_interrogator.exe is running.
    echo Close the application before building.
    echo ==================================================
    goto error
)

"%PYTHON%" -m PyInstaller --noconfirm --clean AFR_interrogator.spec
if errorlevel 1 goto error

if exist "dist\AFR_interrogator" (
    copy /Y "Params.txt" "dist\AFR_interrogator\Params.txt" >nul
    copy /Y "FBG_thermometry_settings.txt" "dist\AFR_interrogator\FBG_thermometry_settings.txt" >nul
    if not exist "dist\AFR_interrogator\data" mkdir "dist\AFR_interrogator\data"
)

echo ==================================================
echo Build finished: dist\AFR_interrogator
echo ==================================================
goto end


:find_base_python
if exist "C:\ProgramData\miniconda3\python.exe" (
    "C:\ProgramData\miniconda3\python.exe" -c "import sys" >nul 2>nul
    if not errorlevel 1 (
        set "BASE_PY=C:\ProgramData\miniconda3\python.exe"
        goto :eof
    )
)

where py >nul 2>nul
if not errorlevel 1 (
    for %%V in (3.13 3.12 3.11 3) do (
        if not defined BASE_PY (
            for /f "delims=" %%E in ('py -%%V -c "import sys; print(sys.executable)" 2^>nul') do set "BASE_PY=%%E"
        )
    )
)
if defined BASE_PY goto :eof

for /f "delims=" %%E in ('python -c "import sys; print(sys.executable)" 2^>nul') do set "BASE_PY=%%E"
goto :eof


:error
echo ==================================================
echo Build failed
echo ==================================================
endlocal & exit /b 1

:end
if /I not "%~1"=="--no-pause" pause
endlocal & exit /b 0
