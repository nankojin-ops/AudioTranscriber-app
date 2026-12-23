@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul

set "SCRIPT_DIR=%~dp0"
set "VENV_DIR=%SCRIPT_DIR%.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "REQ_FILE=%SCRIPT_DIR%requirements.txt"
set "HASH_FILE=%VENV_DIR%\.deps_hash"

set "PY_CMD="
py -3.12 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if not errorlevel 1 goto USE_PY_312
py -3.11 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if not errorlevel 1 goto USE_PY_311
py -3.10 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if not errorlevel 1 goto USE_PY_310
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if not errorlevel 1 goto USE_PY_3
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if not errorlevel 1 goto USE_PYTHON
goto ERR_NO_PYTHON

:USE_PY_312
set "PY_CMD=py -3.12"
goto CHECK_VENV

:USE_PY_311
set "PY_CMD=py -3.11"
goto CHECK_VENV

:USE_PY_310
set "PY_CMD=py -3.10"
goto CHECK_VENV

:USE_PY_3
set "PY_CMD=py -3"
goto CHECK_VENV

:USE_PYTHON
set "PY_CMD=python"
goto CHECK_VENV

:CHECK_VENV
if not exist "%VENV_DIR%" goto CREATE_VENV
if not exist "%VENV_PY%" goto RECREATE_VENV
"%VENV_PY%" -c "import sys" >nul 2>&1
if errorlevel 1 goto RECREATE_VENV
goto CHECK_REQ

:RECREATE_VENV
echo 警告: 既存の仮想環境 (.venv) が破損しているため作り直します。
rmdir /s /q "%VENV_DIR%"
if errorlevel 1 goto ERR_VENV

:CREATE_VENV
echo 仮想環境 (.venv) を作成しています...
%PY_CMD% -m venv "%VENV_DIR%"
if errorlevel 1 goto ERR_VENV

:CHECK_REQ
if not exist "%REQ_FILE%" goto ERR_NO_REQ
set "CUR_HASH="
for /f "usebackq delims=" %%H in (`""%VENV_PY%" -c "import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())" "%REQ_FILE%""`) do set "CUR_HASH=%%H"
if not defined CUR_HASH goto ERR_DEPS

set "OLD_HASH="
if not exist "%HASH_FILE%" goto INSTALL_DEPS
set /p OLD_HASH=<"%HASH_FILE%"
if "%CUR_HASH%"=="%OLD_HASH%" goto RUN_APP

:INSTALL_DEPS
echo 依存パッケージをインストールしています（初回は数分かかる場合があります）...
"%VENV_PY%" -m pip install -r "%REQ_FILE%"
if errorlevel 1 goto ERR_DEPS
"%VENV_PY%" -c "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='ascii')" "%HASH_FILE%" "%CUR_HASH%"
if errorlevel 1 goto ERR_DEPS

:RUN_APP
echo 音声文字起こしアプリを起動しています...
"%VENV_PY%" "%SCRIPT_DIR%run.py" %*
if errorlevel 1 goto ERR_APP
exit /b 0

:ERR_NO_PYTHON
echo エラー: Python 3.10 以上が見つかりません。
echo Python 公式サイトから Python 3.10〜3.12 をインストールしてください。
echo インストールの最初に「Add python.exe to PATH」にチェックを入れてください。
pause
exit /b 1

:ERR_VENV
echo エラー: 仮想環境 (.venv) の作成または再作成に失敗しました。
pause
exit /b 1

:ERR_NO_REQ
echo エラー: requirements.txt が見つかりません。
pause
exit /b 1

:ERR_DEPS
echo エラー: 依存パッケージのインストールに失敗しました。
echo インターネット接続を確認してから、もう一度 start.bat を実行してください。
pause
exit /b 1

:ERR_APP
echo エラー: アプリケーションの起動または実行中にエラーが発生しました。
pause
exit /b 1
