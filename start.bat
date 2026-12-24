@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul 2>&1

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

echo [INFO] Starting AudioTranscriber...

set "SCRIPT_DIR=%~dp0"
ver >nul
pushd "%SCRIPT_DIR%" >nul 2>&1
if errorlevel 1 goto ERR_CHDIR

set "VENV_DIR=%SCRIPT_DIR%.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "REQ_FILE=%SCRIPT_DIR%requirements.txt"
set "HASH_FILE=%VENV_DIR%\.deps_hash"
if not exist "%REQ_FILE%" goto ERR_NO_REQ

set "CACHE_DIR=%SCRIPT_DIR%.cache"
set "HF_CACHE_DIR=%CACHE_DIR%\huggingface"
set "HF_HUB_CACHE_DIR=%HF_CACHE_DIR%\hub"
set "PIP_CACHE_LOCAL=%CACHE_DIR%\pip"
set "TMP_LOCAL=%CACHE_DIR%\tmp"
if not exist "%CACHE_DIR%" mkdir "%CACHE_DIR%" >nul 2>&1
if not exist "%HF_CACHE_DIR%" mkdir "%HF_CACHE_DIR%" >nul 2>&1
if not exist "%HF_HUB_CACHE_DIR%" mkdir "%HF_HUB_CACHE_DIR%" >nul 2>&1
if not exist "%PIP_CACHE_LOCAL%" mkdir "%PIP_CACHE_LOCAL%" >nul 2>&1
if not exist "%TMP_LOCAL%" mkdir "%TMP_LOCAL%" >nul 2>&1
ver >nul
if not defined HF_HOME set "HF_HOME=%HF_CACHE_DIR%"
if not defined HF_HUB_CACHE set "HF_HUB_CACHE=%HF_HUB_CACHE_DIR%"
if not defined XDG_CACHE_HOME set "XDG_CACHE_HOME=%CACHE_DIR%"
if not defined PIP_CACHE_DIR set "PIP_CACHE_DIR=%PIP_CACHE_LOCAL%"
if not defined HF_HUB_DISABLE_SYMLINKS_WARNING set "HF_HUB_DISABLE_SYMLINKS_WARNING=1"
if exist "%TMP_LOCAL%" set "TEMP=%TMP_LOCAL%"
if exist "%TMP_LOCAL%" set "TMP=%TMP_LOCAL%"

set "PY_EXE="
call :TRY_PY py -3.12
if defined PY_EXE goto PYTHON_FOUND
call :TRY_PY py -3.11
if defined PY_EXE goto PYTHON_FOUND
call :TRY_PY py -3.10
if defined PY_EXE goto PYTHON_FOUND
call :TRY_PY py -3.13
if defined PY_EXE goto PYTHON_FOUND
call :TRY_PY py -3.14
if defined PY_EXE goto PYTHON_FOUND
call :TRY_PY py -3
if defined PY_EXE goto PYTHON_FOUND
call :TRY_PY python
if defined PY_EXE goto PYTHON_FOUND
call :TRY_PY python3
if defined PY_EXE goto PYTHON_FOUND
goto ERR_NO_PYTHON

:PYTHON_FOUND
echo [INFO] Using Python: "%PY_EXE%"
"%PY_EXE%" --version
"%PY_EXE%" -c "import sys; raise SystemExit(0 if (sys.version_info.major == 3 and sys.version_info.minor in (10, 11, 12)) else 1)" >nul 2>&1
if not errorlevel 1 goto CHECK_VENV
echo [WARN] Recommended Python version is 3.10 - 3.12.
echo [WARN] Continuing with this Python. If installation fails, install Python 3.12 (e.g. "py install 3.12") and retry.

:CHECK_VENV
ver >nul
if not exist "%VENV_DIR%" goto CREATE_VENV
if not exist "%VENV_PY%" goto RECREATE_VENV
if not exist "%HASH_FILE%" goto RECREATE_VENV
"%VENV_PY%" -c "import sys" >nul 2>&1
if errorlevel 1 goto RECREATE_VENV
"%VENV_PY%" -m pip --version >nul 2>&1
if errorlevel 1 goto RECREATE_VENV
goto CHECK_REQ

:RECREATE_VENV
echo [WARN] Existing virtual environment (.venv) is incomplete or broken. Recreating...
rmdir /s /q "%VENV_DIR%"
if exist "%VENV_DIR%" goto ERR_VENV

:CREATE_VENV
echo [INFO] Creating virtual environment (.venv)...
"%PY_EXE%" -m venv "%VENV_DIR%"
if errorlevel 1 goto ERR_VENV

:CHECK_REQ
if not exist "%REQ_FILE%" goto ERR_NO_REQ
set "HASH_TMP=%VENV_DIR%\.deps_hash.tmp"
if exist "%HASH_TMP%" del /f /q "%HASH_TMP%" >nul 2>&1
set "AT_REQ_PATH=%REQ_FILE%"
set "AT_HASH_OUT=%HASH_TMP%"
"%VENV_PY%" -c "import hashlib, os, pathlib; h = hashlib.sha256(pathlib.Path(os.environ['AT_REQ_PATH']).read_bytes()).hexdigest(); pathlib.Path(os.environ['AT_HASH_OUT']).write_text(h, encoding='ascii')"
if errorlevel 1 goto ERR_DEPS
if not exist "%HASH_TMP%" goto ERR_DEPS
set "CUR_HASH="
set /p CUR_HASH=<"%HASH_TMP%"
del /f /q "%HASH_TMP%" >nul 2>&1
if not defined CUR_HASH goto ERR_DEPS

set "OLD_HASH="
if not exist "%HASH_FILE%" goto INSTALL_DEPS
set /p OLD_HASH=<"%HASH_FILE%"
if "%CUR_HASH%"=="%OLD_HASH%" goto RUN_APP

:INSTALL_DEPS
echo [INFO] Installing dependencies (first run may take a few minutes)...
"%VENV_PY%" -m pip install -r "%REQ_FILE%"
if errorlevel 1 goto ERR_DEPS
set "AT_HASH_FILE=%HASH_FILE%"
set "AT_HASH_VAL=%CUR_HASH%"
"%VENV_PY%" -c "import os, pathlib; pathlib.Path(os.environ['AT_HASH_FILE']).write_text(os.environ['AT_HASH_VAL'], encoding='ascii')"
if errorlevel 1 goto ERR_DEPS

:RUN_APP
echo [INFO] Launching AudioTranscriber...
"%VENV_PY%" "%SCRIPT_DIR%run.py" %*
if errorlevel 1 goto ERR_APP
popd >nul 2>&1
exit /b 0

:TRY_PY
set "CAND_EXE="
set "PROBE_BASE=%TEMP%"
if not defined PROBE_BASE set "PROBE_BASE=%SCRIPT_DIR%"
set "PROBE_FILE=%PROBE_BASE%\at_py_probe_%RANDOM%_%RANDOM%.txt"
if exist "%PROBE_FILE%" del /f /q "%PROBE_FILE%" >nul 2>&1
set "AT_PROBE_OUT=%PROBE_FILE%"
if "%~2"=="" goto TRY_PY_ONE
call %~1 %~2 -c "import os, pathlib, sys; ok = (sys.version_info.major == 3 and sys.version_info.minor in range(10, 100)) or (sys.version_info.major in range(4, 100)); pathlib.Path(os.environ['AT_PROBE_OUT']).write_text(sys.executable, encoding='utf-8') if ok else None; raise SystemExit(0 if ok else 1)" >nul 2>&1
goto TRY_PY_CHECK
:TRY_PY_ONE
call %~1 -c "import os, pathlib, sys; ok = (sys.version_info.major == 3 and sys.version_info.minor in range(10, 100)) or (sys.version_info.major in range(4, 100)); pathlib.Path(os.environ['AT_PROBE_OUT']).write_text(sys.executable, encoding='utf-8') if ok else None; raise SystemExit(0 if ok else 1)" >nul 2>&1
:TRY_PY_CHECK
if errorlevel 1 goto TRY_PY_FAIL
if not exist "%PROBE_FILE%" goto TRY_PY_FAIL
set /p CAND_EXE=<"%PROBE_FILE%"
del /f /q "%PROBE_FILE%" >nul 2>&1
if not defined CAND_EXE goto TRY_PY_FAIL
if not exist "%CAND_EXE%" goto TRY_PY_FAIL
set "PY_EXE=%CAND_EXE%"
exit /b 0
:TRY_PY_FAIL
if exist "%PROBE_FILE%" del /f /q "%PROBE_FILE%" >nul 2>&1
exit /b 1

:ERR_CHDIR
echo [ERROR] Failed to access the application folder: "%SCRIPT_DIR%"
goto FAIL

:ERR_NO_PYTHON
echo [ERROR] Python 3.10 or later was not found.
echo         Please install Python 3.12 (64-bit) from:
echo         https://www.python.org/downloads/windows/
echo         Check "Add python.exe to PATH" or run "py install 3.12" with Python Install Manager.
goto FAIL

:ERR_VENV
echo [ERROR] Failed to create or recreate the virtual environment (.venv).
echo         Please check folder permissions, or delete the ".venv" folder and retry.
echo         If you are using Python 3.13 or 3.14, installing Python 3.12 is recommended.
goto FAIL

:ERR_NO_REQ
echo [ERROR] requirements.txt was not found in: "%SCRIPT_DIR%"
echo         If you opened start.bat directly inside a ZIP archive, extract all files first.
goto FAIL

:ERR_DEPS
echo [ERROR] Failed to install required Python packages.
echo         1. Check your internet connection and retry start.bat.
echo         2. If you are using Python 3.13 or 3.14, install Python 3.12
echo            (run "py install 3.12" or download from https://www.python.org/downloads/windows/),
echo            then retry start.bat.
goto FAIL

:ERR_APP
echo [ERROR] AudioTranscriber exited with an error.
goto FAIL

:FAIL
popd >nul 2>&1
if not defined NO_PAUSE pause
exit /b 1
