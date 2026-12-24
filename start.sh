#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${SCRIPT_DIR}"

PYTHON_CMD=""
for candidate in python3.12 python3.11 python3.10 python3; do
  if command -v "${candidate}" >/dev/null 2>&1; then
    if "${candidate}" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
      PYTHON_CMD="${candidate}"
      break
    fi
  fi
done

if [ -z "${PYTHON_CMD}" ]; then
  echo "エラー: Python 3.10 以上が見つかりません。Python 3.10〜3.12 をインストールしてください。" >&2
  exit 1
fi

if ! "${PYTHON_CMD}" -c "import sys, venv, ensurepip" >/dev/null 2>&1; then
  echo "エラー: Python の venv または ensurepip モジュールが利用できません。" >&2
  echo "Debian / Ubuntu 系では 'sudo apt install python3-venv' を実行してから再試行してください。" >&2
  exit 1
fi

VENV_DIR="${SCRIPT_DIR}/.venv"
VENV_PYTHON="${VENV_DIR}/bin/python"
REQ_FILE="${SCRIPT_DIR}/requirements.txt"
HASH_FILE="${VENV_DIR}/.deps_hash"

CACHE_DIR="${SCRIPT_DIR}/.cache"
mkdir -p "${CACHE_DIR}/huggingface/hub" "${CACHE_DIR}/pip" "${CACHE_DIR}/tmp"
export HF_HOME="${HF_HOME:-${CACHE_DIR}/huggingface}"
export HF_HUB_CACHE="${HF_HUB_CACHE:-${CACHE_DIR}/huggingface/hub}"
export XDG_CACHE_HOME="${XDG_CACHE_HOME:-${CACHE_DIR}}"
export PIP_CACHE_DIR="${PIP_CACHE_DIR:-${CACHE_DIR}/pip}"
export HF_HUB_DISABLE_SYMLINKS_WARNING="${HF_HUB_DISABLE_SYMLINKS_WARNING:-1}"
export TMPDIR="${CACHE_DIR}/tmp"

if [ -d "${VENV_DIR}" ]; then
  if [ ! -x "${VENV_PYTHON}" ] || ! "${VENV_PYTHON}" -c "import sys" >/dev/null 2>&1; then
    echo "警告: 既存の .venv が破損しているため作り直します。" >&2
    rm -rf "${VENV_DIR}"
  fi
fi

if [ ! -x "${VENV_PYTHON}" ]; then
  echo "仮想環境 (.venv) を作成しています..."
  "${PYTHON_CMD}" -m venv "${VENV_DIR}"
fi

if [ ! -f "${REQ_FILE}" ]; then
  echo "エラー: requirements.txt が見つかりません。" >&2
  exit 1
fi

CURRENT_HASH="$("${VENV_PYTHON}" -c "import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())" "${REQ_FILE}")"
SAVED_HASH=""
if [ -f "${HASH_FILE}" ]; then
  SAVED_HASH="$(cat "${HASH_FILE}")"
fi

if [ "${CURRENT_HASH}" != "${SAVED_HASH}" ]; then
  echo "依存パッケージをインストールしています（初回は数分かかる場合があります）..."
  "${VENV_PYTHON}" -m pip install -r "${REQ_FILE}"
  printf '%s' "${CURRENT_HASH}" > "${HASH_FILE}"
fi

exec "${VENV_PYTHON}" "${SCRIPT_DIR}/run.py" "$@"
