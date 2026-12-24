"""ポータブル llama.cpp 実行バイナリおよび GGUF モデルの自動取得・検証・展開モジュール。"""

from __future__ import annotations

import hashlib
import logging
import os
import platform
import shutil
import stat
import sys
import tarfile
import threading
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from app.config import LLAMA_CPP_RELEASE_TAG, LLM_MODEL_SPECS
from app.models import LlmModelDownloadError, LlmRuntimeError, ProofreadCancelledError

logger = logging.getLogger(__name__)

_DOWNLOAD_CHUNK_BYTES = 1_048_576  # 1 MiB


@dataclass(frozen=True, slots=True)
class LlamaRuntimeAsset:
    """llama.cpp 公式リリースアーカイブの定義。"""

    url: str
    sha256: str
    archive_type: str
    binary_name: str


LLAMA_RUNTIME_ASSETS: dict[tuple[str, str], LlamaRuntimeAsset] = {
    ("win32", "amd64"): LlamaRuntimeAsset(
        url=(
            f"https://github.com/ggml-org/llama.cpp/releases/download/"
            f"{LLAMA_CPP_RELEASE_TAG}/llama-{LLAMA_CPP_RELEASE_TAG}-bin-win-cpu-x64.zip"
        ),
        sha256="54a63d12104ac940440d5c662f6a0f10ff42fa2b06ec927a46fa49b5372669aa",
        archive_type="zip",
        binary_name="llama-server.exe",
    ),
    ("win32", "arm64"): LlamaRuntimeAsset(
        url=(
            f"https://github.com/ggml-org/llama.cpp/releases/download/"
            f"{LLAMA_CPP_RELEASE_TAG}/llama-{LLAMA_CPP_RELEASE_TAG}-bin-win-cpu-arm64.zip"
        ),
        sha256="f4f48fa26001342ee042a6e33056b1df8b255345d03331dfbe7f5cb29ecc2c24",
        archive_type="zip",
        binary_name="llama-server.exe",
    ),
    ("linux", "amd64"): LlamaRuntimeAsset(
        url=(
            f"https://github.com/ggml-org/llama.cpp/releases/download/"
            f"{LLAMA_CPP_RELEASE_TAG}/llama-{LLAMA_CPP_RELEASE_TAG}-bin-ubuntu-x64.tar.gz"
        ),
        sha256="8b2d4ac1c4d03bf7b31e847bc091919c155cc63f5ec5f1d0d744651b6c680316",
        archive_type="tar.gz",
        binary_name="llama-server",
    ),
    ("darwin", "arm64"): LlamaRuntimeAsset(
        url=(
            f"https://github.com/ggml-org/llama.cpp/releases/download/"
            f"{LLAMA_CPP_RELEASE_TAG}/llama-{LLAMA_CPP_RELEASE_TAG}-bin-macos-arm64.tar.gz"
        ),
        sha256="5c14ab308d839fd1ae14aa9a81704d376faac7eb34a2a1b7e2a4e79b928332c0",
        archive_type="tar.gz",
        binary_name="llama-server",
    ),
}


def _normalize_platform(
    platform_name: str | None = None,
    machine_name: str | None = None,
) -> tuple[str, str]:
    """OS と CPU アーキテクチャをアセットキー形式へ正規化する。"""
    raw_plat = (platform_name if platform_name is not None else sys.platform).lower()
    if raw_plat.startswith("win"):
        plat = "win32"
    elif raw_plat.startswith("linux"):
        plat = "linux"
    elif raw_plat.startswith("darwin"):
        plat = "darwin"
    else:
        plat = raw_plat

    raw_arch = (machine_name if machine_name is not None else platform.machine()).lower()
    if raw_arch in ("x86_64", "amd64"):
        arch = "amd64"
    elif raw_arch in ("aarch64", "arm64"):
        arch = "arm64"
    else:
        arch = raw_arch
    return plat, arch


def resolve_runtime_asset(
    platform_name: str | None = None,
    machine_name: str | None = None,
) -> LlamaRuntimeAsset:
    """実行環境に対応する llama.cpp 配布アセット定義を返す。"""
    key = _normalize_platform(platform_name, machine_name)
    asset = LLAMA_RUNTIME_ASSETS.get(key)
    if asset is None:
        raise LlmRuntimeError(
            f"現在の環境（{key[0]} / {key[1]}）向けの自動ダウンロードは未対応です。"
            "AUDIOTRANSCRIBER_LLAMA_SERVER_BIN 環境変数で llama-server を指定してください。"
        )
    return asset


def _is_within_directory(base_dir: Path, target_path: Path) -> bool:
    """target_path が base_dir 配下に収まるかを検証する。"""
    try:
        target_path.resolve().relative_to(base_dir.resolve())
        return True
    except ValueError:
        return False


def _validate_archive_member_path(member_name: str, dest_root: Path) -> Path:
    """アーカイブメンバーのパスを検証し、安全な展開先 Path を返す。"""
    if not member_name or "\x00" in member_name:
        raise LlmRuntimeError("不正なアーカイブエントリが含まれています。")
    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise LlmRuntimeError("絶対パスを含むアーカイブは展開できません。")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise LlmRuntimeError("パストラバーサルを含むアーカイブは展開できません。")
    target = (dest_root / Path(*parts)) if parts else dest_root
    if not _is_within_directory(dest_root, target):
        raise LlmRuntimeError("展開先ディレクトリ外へのパスが検出されました。")
    return target


def safe_extract_zip(archive_path: Path, dest_dir: Path) -> None:
    """Zip Slip とシンボリックリンク展開を防ぎながら zip を安全に展開する。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_root = dest_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise LlmRuntimeError("シンボリックリンクを含む zip は展開できません。")
            target = _validate_archive_member_path(info.filename, dest_root)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


def safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    """Tar Slip・危険リンク・デバイスファイルを防ぎながら tar.gz を安全に展開する。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_root = dest_dir.resolve()
    with tarfile.open(archive_path, "r:*") as tf:
        members = tf.getmembers()
        for member in members:
            target = _validate_archive_member_path(member.name, dest_root)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                try:
                    # 実行ビットのみ保持しつつ過剰な権限を付与しない
                    exec_bits = member.mode & 0o111
                    os.chmod(target, 0o644 | exec_bits)
                except OSError:
                    pass
            elif member.issym():
                link_name = member.linkname.replace("\\", "/")
                if (
                    not link_name
                    or "\x00" in link_name
                    or link_name.startswith("/")
                    or (len(link_name) >= 2 and link_name[1] == ":")
                ):
                    raise LlmRuntimeError("不正なシンボリックリンクを含むアーカイブです。")
                # 展開先ディレクトリ内に収まる相対リンク（.so/.dylib 等）のみ許可
                resolved_link = (target.parent / link_name).resolve()
                if not _is_within_directory(dest_root, resolved_link):
                    raise LlmRuntimeError("展開先ディレクトリ外を指すリンクが含まれています。")
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() or target.is_symlink():
                    target.unlink()
                os.symlink(member.linkname, target)
            elif member.islnk():
                raise LlmRuntimeError("ハードリンクを含むアーカイブは展開できません。")
            else:
                raise LlmRuntimeError("特殊ファイルを含むアーカイブは展開できません。")


def _find_binary(root_dir: Path, binary_name: str) -> Path | None:
    """展開済みディレクトリ配下から llama-server 実行ファイルを探す。"""
    if not root_dir.exists():
        return None
    for candidate in root_dir.rglob(binary_name):
        if candidate.is_file():
            return candidate
    return None


def _default_download_file(
    url: str,
    dest_path: Path,
    cancel_event: threading.Event | None = None,
) -> str:
    """URL から一時ファイルへストリーミング保存し、SHA-256（小文字 hex）を返す。"""
    hasher = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "AudioTranscriber-app/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(dest_path, "wb") as dst:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise ProofreadCancelledError()
                chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                dst.write(chunk)
                hasher.update(chunk)
    except ProofreadCancelledError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LlmRuntimeError(
            "ローカル LLM 実行ファイルのダウンロードに失敗しました。"
            "インターネット接続を確認してください。"
        ) from exc
    return hasher.hexdigest()


def ensure_llama_server(
    app_root: Path,
    cancel_event: threading.Event | None = None,
    *,
    downloader: Callable[[str, Path, threading.Event | None], str] | None = None,
    asset: LlamaRuntimeAsset | None = None,
) -> Path:
    """アプリフォルダ内（.runtime/llama.cpp/）に llama-server を準備してパスを返す。"""
    env_bin = os.getenv("AUDIOTRANSCRIBER_LLAMA_SERVER_BIN", "").strip()
    if env_bin:
        env_path = Path(env_bin)
        if env_path.is_file():
            return env_path
        raise LlmRuntimeError(
            "AUDIOTRANSCRIBER_LLAMA_SERVER_BIN で指定されたファイルが見つかりません。"
        )

    if cancel_event is not None and cancel_event.is_set():
        raise ProofreadCancelledError()

    resolved_asset = asset if asset is not None else resolve_runtime_asset()
    runtime_base = app_root / ".runtime" / "llama.cpp"
    install_dir = runtime_base / LLAMA_CPP_RELEASE_TAG

    existing = _find_binary(install_dir, resolved_asset.binary_name)
    if existing is not None:
        return existing

    runtime_base.mkdir(parents=True, exist_ok=True)
    token = uuid4().hex[:8]
    tmp_archive = runtime_base / f".download_{token}.tmp"
    tmp_extract = runtime_base / f".extract_{token}"
    download_fn = downloader if downloader is not None else _default_download_file

    try:
        actual_sha256 = download_fn(resolved_asset.url, tmp_archive, cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise ProofreadCancelledError()
        if actual_sha256.lower() != resolved_asset.sha256.lower():
            raise LlmRuntimeError("ローカル LLM 実行ファイルの整合性検証に失敗しました。")

        if resolved_asset.archive_type == "zip":
            safe_extract_zip(tmp_archive, tmp_extract)
        elif resolved_asset.archive_type == "tar.gz":
            safe_extract_tar(tmp_archive, tmp_extract)
        else:
            raise LlmRuntimeError("未対応のアーカイブ形式です。")

        extracted_bin = _find_binary(tmp_extract, resolved_asset.binary_name)
        if extracted_bin is None:
            raise LlmRuntimeError(
                f"展開後のアーカイブ内に {resolved_asset.binary_name} が見つかりませんでした。"
            )
        if os.name != "nt":
            try:
                os.chmod(extracted_bin, 0o755)
            except OSError:
                pass

        if install_dir.exists():
            shutil.rmtree(install_dir, ignore_errors=True)
        shutil.move(str(tmp_extract), str(install_dir))

        final_bin = _find_binary(install_dir, resolved_asset.binary_name)
        if final_bin is None:
            raise LlmRuntimeError("ローカル LLM 実行ファイルの配置に失敗しました。")
        return final_bin
    except (ProofreadCancelledError, LlmRuntimeError):
        raise
    except (zipfile.BadZipFile, tarfile.TarError, OSError) as exc:
        logger.warning("llama.cpp アーカイブ展開に失敗しました (%s)", type(exc).__name__)
        raise LlmRuntimeError("ローカル LLM 実行ファイルの展開に失敗しました。") from exc
    finally:
        if tmp_archive.exists():
            try:
                tmp_archive.unlink()
            except OSError:
                pass
        if tmp_extract.exists():
            shutil.rmtree(tmp_extract, ignore_errors=True)


def _default_hf_downloader(repo_id: str, filename: str, local_dir: str) -> str:
    """huggingface_hub を遅延インポートして GGUF ファイルをローカルへ直接保存する。"""
    try:
        from huggingface_hub import hf_hub_download  # type: ignore[import-not-found]
    except ImportError as exc:
        raise LlmModelDownloadError(
            "huggingface_hub が見つかりません。依存パッケージを確認してください。"
        ) from exc
    # huggingface_hub 1.x で廃止済みの local_dir_use_symlinks は渡さない
    return str(hf_hub_download(repo_id=repo_id, filename=filename, local_dir=local_dir))


def ensure_gguf_model(
    app_root: Path,
    model_id: str,
    cancel_event: threading.Event | None = None,
    *,
    hf_downloader: Callable[[str, str, str], str] | None = None,
) -> Path:
    """アプリフォルダ内（.cache/llm/<model_id>/）に GGUF モデルを準備してパスを返す。"""
    spec = LLM_MODEL_SPECS.get(model_id)
    if spec is None:
        raise LlmModelDownloadError("指定されたローカル LLM モデルは未対応です。")

    model_dir = app_root / ".cache" / "llm" / spec.model_id
    model_dir.mkdir(parents=True, exist_ok=True)

    missing_files = [
        fname
        for fname in spec.files
        if not (model_dir / fname).is_file() or (model_dir / fname).stat().st_size <= 0
    ]
    if not missing_files:
        return model_dir / spec.primary_file

    downloader = hf_downloader if hf_downloader is not None else _default_hf_downloader
    for fname in missing_files:
        if cancel_event is not None and cancel_event.is_set():
            raise ProofreadCancelledError()
        try:
            downloader(spec.repo_id, fname, str(model_dir))
        except (ProofreadCancelledError, LlmModelDownloadError):
            raise
        except Exception as exc:
            logger.warning("GGUF モデルダウンロードに失敗しました (%s)", type(exc).__name__)
            raise LlmModelDownloadError() from exc

    primary_path = model_dir / spec.primary_file
    if not primary_path.is_file() or primary_path.stat().st_size <= 0:
        raise LlmModelDownloadError("ダウンロード後のモデルファイルが見つかりません。")
    return primary_path
