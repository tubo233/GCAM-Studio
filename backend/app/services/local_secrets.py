"""Per-user DPAPI-backed secret storage fixed to the bootstrap directory."""
from __future__ import annotations

import base64
import binascii
import ctypes
from ctypes import wintypes
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any
import uuid

from .. import config as _config

_LOGGER = logging.getLogger(__name__)

_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_SDDL_REVISION_1 = 1
_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000

_SECRET_FORMAT = "gcam-studio-dpapi-v1"
_SECRETS_DIR_NAME = "secrets"
_SLOT_LLM_KEY = "llm_api_key"
_SLOT_PROXY_SECRET = "proxy_secret"
_SLOT_FILES = {
    _SLOT_LLM_KEY: "llm_api_key.json",
    _SLOT_PROXY_SECRET: "proxy_secret.json",
}
_FORBIDDEN_PLAINTEXT_KEYS = frozenset({
    "value",
    "secret",
    "plaintext",
    "api_key",
    "key",
    "password",
    "username",
    "token",
    "last4",
    "raw",
})

_LOCK = threading.RLock()


class LocalSecretError(RuntimeError):
    """Base error for local DPAPI secret operations."""


class SecretStoreUnavailableError(LocalSecretError):
    """Raised when the local DPAPI store cannot save or update a secret."""


class SecretUnreadableError(LocalSecretError):
    """Raised when a saved secret exists on disk but cannot be decrypted."""


class DATA_BLOB(ctypes.Structure):
    """Win32 CRYPT_INTEGER_BLOB / DATA_BLOB structure."""

    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _win32_crypto_libs() -> tuple[Any, Any]:
    if os.name != "nt":
        raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except OSError as exc:
        raise SecretStoreUnavailableError("无法使用本机密钥保护服务。") from exc

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def _slot_entropy(slot: str) -> bytes:
    return f"gcam-china-studio:local-secret:v1:{slot}".encode("utf-8")


def _dpapi_protect(plaintext: bytes, entropy: bytes) -> bytes:
    """Encrypt bytes for the current Windows user with UI prompts disabled."""
    if not plaintext:
        raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
    crypt32, kernel32 = _win32_crypto_libs()

    in_buf = (ctypes.c_ubyte * len(plaintext)).from_buffer_copy(plaintext)
    in_blob = DATA_BLOB(len(plaintext), in_buf)

    ent_buf = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy) if entropy else None
    ent_blob = DATA_BLOB(len(entropy), ent_buf) if ent_buf is not None else None
    out_blob = DATA_BLOB()

    try:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob) if ent_blob is not None else None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok or not out_blob.pbData or out_blob.cbData == 0:
            raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.memset(ctypes.addressof(in_buf), 0, len(plaintext))
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(ciphertext: bytes, entropy: bytes) -> bytes:
    """Decrypt current-user DPAPI ciphertext with UI prompts disabled."""
    if not ciphertext:
        raise SecretUnreadableError("已保存的 Key 无法读取，请重新填写")
    crypt32, kernel32 = _win32_crypto_libs()

    in_buf = (ctypes.c_ubyte * len(ciphertext)).from_buffer_copy(ciphertext)
    in_blob = DATA_BLOB(len(ciphertext), in_buf)

    ent_buf = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy) if entropy else None
    ent_blob = DATA_BLOB(len(entropy), ent_buf) if ent_buf is not None else None
    out_blob = DATA_BLOB()

    try:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob) if ent_blob is not None else None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok or not out_blob.pbData or out_blob.cbData == 0:
            raise SecretUnreadableError("已保存的 Key 无法读取，请重新填写")
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            if out_blob.cbData:
                ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
            kernel32.LocalFree(out_blob.pbData)


def _current_user_sid_string() -> str:
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, _TOKEN_USER, buf, needed.value, ctypes.byref(needed)):
            raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
        psid = ctypes.c_void_p.from_buffer(buf).value
        sid_ptr = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(psid, ctypes.byref(sid_ptr)) or not sid_ptr.value:
            raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
        try:
            return str(sid_ptr.value)
        finally:
            kernel32.LocalFree(sid_ptr)
    finally:
        kernel32.CloseHandle(token)


def _restrict_path_permissions(path: Path, *, is_dir: bool) -> None:
    """Restrict filesystem access on the secrets directory or slot file to the current user."""
    if os.name != "nt":
        os.chmod(path, 0o700 if is_dir else 0o600)
        return

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD

    sid = _current_user_sid_string()
    sddl = f"D:P(A;OICI;FA;;;{sid})" if is_dir else f"D:P(A;;FA;;;{sid})"
    sd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, _SDDL_REVISION_1, ctypes.byref(sd), None
    ):
        raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
    try:
        present = wintypes.BOOL()
        dacl = ctypes.c_void_p()
        defaulted = wintypes.BOOL()
        if not advapi32.GetSecurityDescriptorDacl(
            sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
        ) or not present.value:
            raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
        err = advapi32.SetNamedSecurityInfoW(
            str(path),
            _SE_FILE_OBJECT,
            _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            dacl,
            None,
        )
        if err != 0:
            raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
    finally:
        kernel32.LocalFree(sd)


def _is_link_or_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _bootstrap_dir() -> Path:
    """Return the fixed bootstrap settings directory independent of data_dir migrations."""
    return _config.settings_path().parent


def _secrets_dir() -> Path:
    return _bootstrap_dir() / _SECRETS_DIR_NAME


def _slot_path(slot: str) -> Path:
    filename = _SLOT_FILES[slot]
    return _secrets_dir() / filename


def _validate_storage_paths(slot: str) -> tuple[Path, Path]:
    boot = _bootstrap_dir()
    if _is_link_or_reparse(boot):
        raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
    sdir = _secrets_dir()
    if _is_link_or_reparse(sdir):
        raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
    spath = sdir / _SLOT_FILES[slot]
    if _is_link_or_reparse(spath):
        raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
    return sdir, spath


def _read_slot_raw(slot: str) -> tuple[str, str | None]:
    """Return (state, value) where state is 'set', 'unset', or 'unreadable'."""
    with _LOCK:
        boot = _bootstrap_dir()
        sdir = _secrets_dir()
        spath = _slot_path(slot)
        if _is_link_or_reparse(boot) or _is_link_or_reparse(sdir) or _is_link_or_reparse(spath):
            return "unreadable", None
        if not spath.exists():
            return "unset", None
        if not spath.is_file():
            return "unreadable", None
        try:
            raw_text = spath.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, ValueError):
            return "unreadable", None

        if not isinstance(payload, dict):
            return "unreadable", None
        if payload.get("format") != _SECRET_FORMAT or payload.get("slot") != slot:
            return "unreadable", None
        if any(key in payload for key in _FORBIDDEN_PLAINTEXT_KEYS):
            return "unreadable", None
        if set(payload) - {"format", "slot", "ciphertext_b64"}:
            return "unreadable", None

        encoded = payload.get("ciphertext_b64")
        if not isinstance(encoded, str) or not encoded.strip():
            return "unreadable", None
        try:
            ciphertext = base64.b64decode(encoded.encode("ascii"), validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError):
            return "unreadable", None
        if not ciphertext:
            return "unreadable", None

        try:
            plaintext_bytes = _dpapi_unprotect(ciphertext, _slot_entropy(slot))
            value = plaintext_bytes.decode("utf-8")
        except (LocalSecretError, UnicodeDecodeError, OSError):
            return "unreadable", None

        if not value:
            return "unreadable", None
        return "set", value


def _write_slot(slot: str, value: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError("密钥内容不能为空。")
    raw_bytes = value.encode("utf-8")
    with _LOCK:
        try:
            sdir, spath = _validate_storage_paths(slot)
            if sdir.exists() and not sdir.is_dir():
                raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
            sdir.mkdir(parents=True, exist_ok=True)
            _restrict_path_permissions(sdir, is_dir=True)
            if spath.exists() and not spath.is_file():
                raise SecretStoreUnavailableError("无法使用本机密钥保护服务。")
        except LocalSecretError:
            raise
        except OSError as exc:
            raise SecretStoreUnavailableError("无法使用本机密钥保护服务。") from exc

        ciphertext = _dpapi_protect(raw_bytes, _slot_entropy(slot))
        envelope = {
            "format": _SECRET_FORMAT,
            "slot": slot,
            "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
        }
        serialized = json.dumps(envelope, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        temp_path = sdir / f".{spath.name}.{uuid.uuid4().hex}.tmp"
        try:
            with temp_path.open("wb") as stream:
                stream.write(serialized)
                stream.flush()
                os.fsync(stream.fileno())
            _restrict_path_permissions(temp_path, is_dir=False)
            os.replace(temp_path, spath)
            _restrict_path_permissions(spath, is_dir=False)
        except LocalSecretError:
            raise
        except OSError as exc:
            raise SecretStoreUnavailableError("无法使用本机密钥保护服务。") from exc
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _clear_slot(slot: str) -> None:
    with _LOCK:
        boot = _bootstrap_dir()
        sdir = _secrets_dir()
        spath = _slot_path(slot)
        if _is_link_or_reparse(boot) or _is_link_or_reparse(sdir) or _is_link_or_reparse(spath):
            raise SecretStoreUnavailableError("无法更新本机密钥存储。")
        if not spath.exists():
            return
        if not spath.is_file():
            raise SecretStoreUnavailableError("无法更新本机密钥存储。")
        try:
            spath.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise SecretStoreUnavailableError("无法更新本机密钥存储。") from exc


def _env_llm_key() -> str:
    return os.environ.get("GCAM_STUDIO_LLM_API_KEY", "").strip()


def _format_saved_llm_status(secret: str) -> dict[str, Any]:
    last4 = secret[-4:] if len(secret) > 4 else None
    message = f"已设置 · {last4}" if last4 is not None else "已设置"
    return {
        "source": "saved",
        "state": "set",
        "last4": last4,
        "message": message,
    }


def llm_key_status() -> dict[str, Any]:
    """Return non-secret status for the active LLM API key."""
    state, secret = _read_slot_raw(_SLOT_LLM_KEY)
    if state == "set" and secret is not None:
        return _format_saved_llm_status(secret)
    if state == "unreadable":
        return {
            "source": "saved",
            "state": "unreadable",
            "last4": None,
            "message": "已保存的 Key 无法读取，请重新填写",
        }
    if _env_llm_key():
        return {
            "source": "environment",
            "state": "set",
            "last4": None,
            "message": "使用环境变量",
        }
    return {
        "source": "none",
        "state": "unset",
        "last4": None,
        "message": "未设置",
    }


def get_llm_key() -> str:
    """Return the effective LLM API key: saved DPAPI first, env only when absent.

    When a saved DPAPI entry exists on disk but is corrupted or unreadable,
    never downgrade to the environment variable and never leak plaintext.
    """
    state, secret = _read_slot_raw(_SLOT_LLM_KEY)
    if state == "set" and secret is not None:
        return secret.strip()
    if state == "unreadable":
        _LOGGER.warning("Saved LLM API key is unreadable; refusing environment fallback")
        return ""
    return _env_llm_key()


def set_llm_key(value: str) -> dict[str, Any]:
    """Persist the LLM API key using CurrentUser DPAPI and return its status."""
    if not isinstance(value, str):
        raise ValueError("请求参数无效，请检查后重试。")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("请输入 Key，清除请使用删除操作。")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("请求参数无效，请检查后重试。")
    _write_slot(_SLOT_LLM_KEY, cleaned)
    return _format_saved_llm_status(cleaned)


def clear_llm_key() -> dict[str, Any]:
    """Delete the saved DPAPI LLM key (idempotent) and return the effective fallback status."""
    _clear_slot(_SLOT_LLM_KEY)
    return llm_key_status()


def set_proxy_secret(value: str) -> None:
    """Persist the B1 download proxy credential using CurrentUser DPAPI."""
    if not isinstance(value, str) or not value:
        raise ValueError("代理凭据不能为空。")
    _write_slot(_SLOT_PROXY_SECRET, value)


def get_proxy_secret() -> str | None:
    """Return the saved download proxy credential, or None if absent or unreadable."""
    state, secret = _read_slot_raw(_SLOT_PROXY_SECRET)
    if state == "set" and secret is not None:
        return secret
    if state == "unreadable":
        _LOGGER.warning("Saved download proxy credential is unreadable")
    return None


def clear_proxy_secret() -> None:
    """Delete the saved download proxy credential (idempotent)."""
    _clear_slot(_SLOT_PROXY_SECRET)


def proxy_secret_status() -> dict[str, str]:
    """Return non-secret state ('set' | 'unset' | 'unreadable') for the proxy slot."""
    state, _ = _read_slot_raw(_SLOT_PROXY_SECRET)
    return {"state": state}
