"""Trust anchors, Authenticode verification, hash checks, and secret sanitization."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import hashlib
import os
import re
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

_MAX_URL_CRED_RE = re.compile(r"(https?://)([^/\s@]+@)", re.IGNORECASE)
_URL_QUERY_RE = re.compile(r"(https?://[^\s?#]+)\?[^\s#]*", re.IGNORECASE)
_URL_FRAG_RE = re.compile(r"(https?://[^\s#]+)#[^\s]*", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization|proxy-authorization|x-api-key)\s*[:=]\s*[^\r\n,;]+"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")


class DownloadError(RuntimeError):
    """Normalized business/HTTP error raised by catalog, precheck, download, and extract APIs."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        *,
        error_code: str | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(detail)
        self.status_code = int(status_code)
        self.code = str(code)
        self.detail = str(detail)
        self.error_code = str(error_code or code)
        self.extra = dict(extra)


class UnknownArtifactError(DownloadError, KeyError):
    """Raised when an unknown artifact_id is requested."""

    def __init__(self, artifact_id: str = "", detail: str = "未识别的安装包。") -> None:
        DownloadError.__init__(self, 400, "invalid_artifact", detail, artifact_id=artifact_id)

    def __str__(self) -> str:
        return self.detail


def sanitize_url(url: str | None) -> str:
    """Return scheme://host[:port]/path without userinfo, query string, or fragment."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return "<invalid-url>"
    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname
    if not scheme or not host:
        return "<invalid-url>"
    try:
        port = parsed.port
    except ValueError:
        return "<invalid-url>"
    host_text = f"[{host}]" if ":" in host else host
    netloc = f"{host_text}:{port}" if port is not None else host_text
    path = parsed.path or "/"
    return f"{scheme}://{netloc}{path}"


def sanitize_text(text: str | None, *, secrets: Iterable[str] = ()) -> str:
    """Scrub proxy URLs, credentials, query strings, and auth tokens from diagnostic messages."""
    out = str(text or "")
    if not out:
        return ""
    for secret in sorted({str(s) for s in secrets if s}, key=len, reverse=True):
        out = out.replace(secret, "***")
    out = _MAX_URL_CRED_RE.sub(r"\1", out)
    out = _URL_QUERY_RE.sub(r"\1", out)
    out = _URL_FRAG_RE.sub(r"\1", out)
    out = _AUTH_HEADER_RE.sub(r"\1=***", out)
    out = _BEARER_RE.sub(r"\1 ***", out)
    return out


def validate_https_url(url: str | None, *, label: str = "下载地址") -> str:
    """Validate that a user/mirror URL is well-formed HTTPS without embedded credentials or fragments."""
    raw = str(url or "").strip()
    if not raw or any(ord(ch) < 32 or ch.isspace() for ch in raw):
        raise DownloadError(400, "invalid_input", f"路径或下载设置无效：{label}格式无效。")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise DownloadError(400, "invalid_input", f"路径或下载设置无效：{label}格式无效。") from exc
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise DownloadError(400, "invalid_input", f"路径或下载设置无效：{label}必须使用 HTTPS 协议。")
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise DownloadError(400, "invalid_input", f"路径或下载设置无效：{label}不能包含凭据或片段。")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise DownloadError(400, "invalid_input", f"路径或下载设置无效：{label}端口无效。") from exc
    return raw


def validate_proxy_url(url: str | None) -> str | None:
    """Validate optional HTTP/HTTPS proxy URL, returning trimmed string or None."""
    if url is None:
        return None
    raw = str(url).strip()
    if not raw:
        return None
    if any(ord(ch) < 32 or ch.isspace() for ch in raw):
        raise DownloadError(400, "invalid_input", "路径或下载设置无效：代理地址格式无效。")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise DownloadError(400, "invalid_input", "路径或下载设置无效：代理地址格式无效。") from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise DownloadError(400, "invalid_input", "路径或下载设置无效：代理地址仅支持 HTTP 或 HTTPS。")
    if parsed.fragment or parsed.query:
        raise DownloadError(400, "invalid_input", "路径或下载设置无效：代理地址不能包含查询参数或片段。")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise DownloadError(400, "invalid_input", "路径或下载设置无效：代理端口无效。") from exc
    return raw


def parse_x500_dn(dn: str | None) -> list[tuple[str, str]]:
    """Parse an X.500 / RFC 2253 distinguished name into normalized ``(KEY, value)`` pairs."""
    text = str(dn or "").strip()
    if not text:
        return []

    pairs: list[tuple[str, str]] = []
    idx = 0
    length = len(text)

    while idx < length:
        while idx < length and text[idx] in " ,;+":
            idx += 1
        if idx >= length:
            break

        eq_pos = text.find("=", idx)
        if eq_pos <= idx:
            return []
        raw_key = text[idx:eq_pos].strip().upper()
        if not raw_key or not re.fullmatch(r"[A-Z0-9.]+", raw_key):
            return []
        key = "S" if raw_key == "ST" else raw_key

        idx = eq_pos + 1
        while idx < length and text[idx] == " ":
            idx += 1
        if idx >= length:
            return []

        buf: list[str] = []
        if text[idx] == '"':
            idx += 1
            closed = False
            while idx < length:
                ch = text[idx]
                if ch == "\\":
                    if idx + 1 >= length:
                        return []
                    buf.append(text[idx + 1])
                    idx += 2
                elif ch == '"':
                    closed = True
                    idx += 1
                    break
                else:
                    buf.append(ch)
                    idx += 1
            if not closed:
                return []
            while idx < length and text[idx] == " ":
                idx += 1
            if idx < length and text[idx] not in (",", ";", "+"):
                return []
        else:
            while idx < length:
                ch = text[idx]
                if ch in (",", ";", "+"):
                    break
                if ch == "\\":
                    if idx + 1 >= length:
                        return []
                    buf.append(text[idx + 1])
                    idx += 2
                elif ch == '"':
                    return []
                else:
                    buf.append(ch)
                    idx += 1
        value = "".join(buf).strip()
        if not value:
            return []
        pairs.append((key, value))
    return pairs


def match_expected_signer(
    subject: str | None,
    expected_rdns: Mapping[str, str],
) -> tuple[bool, str | None]:
    """Strictly match an Authenticode certificate subject against expected RDN fields."""
    if not expected_rdns:
        return False, "缺少可信的发布者签名信息。"
    pairs = parse_x500_dn(subject)
    if not pairs:
        return False, "无法解析安装包签名发布者信息。"

    seen: dict[str, str] = {}
    for key, val in pairs:
        if key in seen:
            return False, "安装包签名主题存在重复身份字段，已拒绝。"
        seen[key] = val

    expected = {("S" if k.upper() == "ST" else k.upper()): v for k, v in expected_rdns.items()}
    if set(seen.keys()) != set(expected.keys()):
        return False, "安装包签名发布者与经核定的官方发布者不一致。"
    for key, expected_val in expected.items():
        if seen.get(key) != expected_val:
            return False, "安装包签名发布者与经核定的官方发布者不一致。"
    return True, None


# --------------------------------------------------------------------------- Windows Authenticode
_WINTRUST_REQUIRED_EXPORTS = ("WinVerifyTrust",)
_CRYPT32_REQUIRED_EXPORTS = (
    "CryptQueryObject",
    "CryptMsgGetParam",
    "CertFindCertificateInStore",
    "CertNameToStrW",
    "CertFreeCertificateContext",
    "CertCloseStore",
    "CryptMsgClose",
)


def authenticode_verifier_status() -> tuple[bool, str | None]:
    """Return ``(available, reason_if_unavailable)`` for Windows Authenticode verification."""
    if os.name != "nt":
        return False, "当前非 Windows 系统，无法校验官方安装包 Authenticode 数字签名，请手动安装后配置路径。"
    try:
        wintrust = ctypes.WinDLL("wintrust")
        crypt32 = ctypes.WinDLL("crypt32")
    except OSError:
        return False, "无法加载 Windows 数字签名校验组件，请手动安装后配置路径。"

    for name in _WINTRUST_REQUIRED_EXPORTS:
        if not hasattr(wintrust, name):
            return False, "当前系统缺少 WinVerifyTrust 签名校验接口，请手动安装后配置路径。"
    for name in _CRYPT32_REQUIRED_EXPORTS:
        if not hasattr(crypt32, name):
            return False, "当前系统缺少证书解析接口，请手动安装后配置路径。"
    return True, None


def _raw_authenticode_inspect(path: Path) -> dict[str, Any]:
    """Verify embedded Authenticode signature with WinVerifyTrust and extract signer DN."""
    available, unavail_reason = authenticode_verifier_status()
    if not available:
        return {
            "verifier_available": False,
            "valid": False,
            "status": "unverifiable",
            "subject": None,
            "reason": unavail_reason,
        }

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", w.DWORD),
            ("Data2", w.WORD),
            ("Data3", w.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class WINTRUST_FILE_INFO(ctypes.Structure):
        _fields_ = [
            ("cbStruct", w.DWORD),
            ("pcwszFilePath", w.LPCWSTR),
            ("hFile", w.HANDLE),
            ("pgKnownSubject", ctypes.POINTER(GUID)),
        ]

    class WINTRUST_DATA(ctypes.Structure):
        _fields_ = [
            ("cbStruct", w.DWORD),
            ("pPolicyCallbackData", ctypes.c_void_p),
            ("pSIPClientData", ctypes.c_void_p),
            ("dwUIChoice", w.DWORD),
            ("fdwRevocationChecks", w.DWORD),
            ("dwUnionChoice", w.DWORD),
            ("pFile", ctypes.POINTER(WINTRUST_FILE_INFO)),
            ("dwStateAction", w.DWORD),
            ("hWVTStateData", w.HANDLE),
            ("pwszURLReference", w.LPCWSTR),
            ("dwProvFlags", w.DWORD),
            ("dwUIContext", w.DWORD),
            ("pSignatureSettings", ctypes.c_void_p),
        ]

    class CRYPTOAPI_BLOB(ctypes.Structure):
        _fields_ = [("cbData", w.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    class CRYPT_ALGORITHM_IDENTIFIER(ctypes.Structure):
        _fields_ = [("pszObjId", ctypes.c_char_p), ("Parameters", CRYPTOAPI_BLOB)]

    class CRYPT_BIT_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", w.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
            ("cUnusedBits", w.DWORD),
        ]

    class CERT_PUBLIC_KEY_INFO(ctypes.Structure):
        _fields_ = [("Algorithm", CRYPT_ALGORITHM_IDENTIFIER), ("PublicKey", CRYPT_BIT_BLOB)]

    class CERT_INFO(ctypes.Structure):
        _fields_ = [
            ("dwVersion", w.DWORD),
            ("SerialNumber", CRYPTOAPI_BLOB),
            ("SignatureAlgorithm", CRYPT_ALGORITHM_IDENTIFIER),
            ("Issuer", CRYPTOAPI_BLOB),
            ("NotBefore", w.FILETIME),
            ("NotAfter", w.FILETIME),
            ("Subject", CRYPTOAPI_BLOB),
            ("SubjectPublicKeyInfo", CERT_PUBLIC_KEY_INFO),
            ("IssuerUniqueId", CRYPT_BIT_BLOB),
            ("SubjectUniqueId", CRYPT_BIT_BLOB),
            ("cExtension", w.DWORD),
            ("rgExtension", ctypes.c_void_p),
        ]

    class CERT_CONTEXT(ctypes.Structure):
        _fields_ = [
            ("dwCertEncodingType", w.DWORD),
            ("pbCertEncoded", ctypes.POINTER(ctypes.c_ubyte)),
            ("cbCertEncoded", w.DWORD),
            ("pCertInfo", ctypes.POINTER(CERT_INFO)),
            ("hCertStore", w.HANDLE),
        ]

    class CMSG_SIGNER_INFO(ctypes.Structure):
        _fields_ = [
            ("dwVersion", w.DWORD),
            ("Issuer", CRYPTOAPI_BLOB),
            ("SerialNumber", CRYPTOAPI_BLOB),
        ]

    wintrust = ctypes.WinDLL("wintrust")
    crypt32 = ctypes.WinDLL("crypt32")
    wintrust.WinVerifyTrust.argtypes = [w.HWND, ctypes.POINTER(GUID), ctypes.c_void_p]
    wintrust.WinVerifyTrust.restype = w.LONG

    crypt32.CryptQueryObject.argtypes = [
        w.DWORD,
        ctypes.c_void_p,
        w.DWORD,
        w.DWORD,
        w.DWORD,
        ctypes.POINTER(w.DWORD),
        ctypes.POINTER(w.DWORD),
        ctypes.POINTER(w.DWORD),
        ctypes.POINTER(w.HANDLE),
        ctypes.POINTER(w.HANDLE),
        ctypes.c_void_p,
    ]
    crypt32.CryptQueryObject.restype = w.BOOL
    crypt32.CryptMsgGetParam.argtypes = [w.HANDLE, w.DWORD, w.DWORD, ctypes.c_void_p, ctypes.POINTER(w.DWORD)]
    crypt32.CryptMsgGetParam.restype = w.BOOL
    crypt32.CertFindCertificateInStore.argtypes = [
        w.HANDLE,
        w.DWORD,
        w.DWORD,
        w.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    crypt32.CertFindCertificateInStore.restype = ctypes.POINTER(CERT_CONTEXT)
    crypt32.CertNameToStrW.argtypes = [w.DWORD, ctypes.POINTER(CRYPTOAPI_BLOB), w.DWORD, w.LPWSTR, w.DWORD]
    crypt32.CertNameToStrW.restype = w.DWORD
    crypt32.CertFreeCertificateContext.argtypes = [ctypes.POINTER(CERT_CONTEXT)]
    crypt32.CertFreeCertificateContext.restype = w.BOOL
    crypt32.CertCloseStore.argtypes = [w.HANDLE, w.DWORD]
    crypt32.CertCloseStore.restype = w.BOOL
    crypt32.CryptMsgClose.argtypes = [w.HANDLE]
    crypt32.CryptMsgClose.restype = w.BOOL

    action_guid = GUID(0xAAC56B, 0xCD44, 0x11D0, (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x0, 0xC0, 0x4F, 0xC2, 0x95, 0xEE))
    invalid_hwnd = w.HWND(-1)
    file_info = WINTRUST_FILE_INFO(ctypes.sizeof(WINTRUST_FILE_INFO), str(path), None, None)
    trust_data = WINTRUST_DATA(
        ctypes.sizeof(WINTRUST_DATA),
        None,
        None,
        2,  # WTD_UI_NONE
        0,  # WTD_REVOKE_NONE (offline-safe, never bypasses app proxy for CRL fetches)
        1,  # WTD_CHOICE_FILE
        ctypes.pointer(file_info),
        1,  # WTD_STATEACTION_VERIFY
        None,
        None,
        0x00001000,  # WTD_CACHE_ONLY_URL_RETRIEVAL
        0,
        None,
    )

    try:
        hr = wintrust.WinVerifyTrust(invalid_hwnd, ctypes.byref(action_guid), ctypes.byref(trust_data))
    finally:
        trust_data.dwStateAction = 2  # WTD_STATEACTION_CLOSE
        try:
            wintrust.WinVerifyTrust(invalid_hwnd, ctypes.byref(action_guid), ctypes.byref(trust_data))
        except Exception:
            pass

    if hr != 0:
        code_u32 = hr & 0xFFFFFFFF
        if code_u32 == 0x800B0100:
            return {
                "verifier_available": True,
                "valid": False,
                "status": "unsigned",
                "subject": None,
                "reason": "安装包缺少 Authenticode 数字签名。",
            }
        return {
            "verifier_available": True,
            "valid": False,
            "status": "invalid",
            "subject": None,
            "reason": f"安装包 Authenticode 数字签名验证未通过（0x{code_u32:08x}）。",
        }

    encoding = w.DWORD()
    content_type = w.DWORD()
    format_type = w.DWORD()
    h_store = w.HANDLE()
    h_msg = w.HANDLE()
    p_cert = None
    try:
        ok = crypt32.CryptQueryObject(
            1,  # CERT_QUERY_OBJECT_FILE
            ctypes.c_wchar_p(str(path)),
            1 << 10,  # CERT_QUERY_CONTENT_FLAG_PKCS7_SIGNED_EMBED
            1 << 1,  # CERT_QUERY_FORMAT_FLAG_BINARY
            0,
            ctypes.byref(encoding),
            ctypes.byref(content_type),
            ctypes.byref(format_type),
            ctypes.byref(h_store),
            ctypes.byref(h_msg),
            None,
        )
        if not ok or not h_store or not h_msg:
            return {
                "verifier_available": True,
                "valid": False,
                "status": "no_embedded_signer",
                "subject": None,
                "reason": "未能读取安装包内嵌的 Authenticode 签名证书。",
            }

        sz = w.DWORD(0)
        if not crypt32.CryptMsgGetParam(h_msg, 6, 0, None, ctypes.byref(sz)) or sz.value == 0:
            return {
                "verifier_available": True,
                "valid": False,
                "status": "no_signer_info",
                "subject": None,
                "reason": "未能读取安装包签名方信息。",
            }
        buf = ctypes.create_string_buffer(sz.value)
        if not crypt32.CryptMsgGetParam(h_msg, 6, 0, buf, ctypes.byref(sz)):
            return {
                "verifier_available": True,
                "valid": False,
                "status": "no_signer_info",
                "subject": None,
                "reason": "读取安装包签名方信息失败。",
            }

        signer = ctypes.cast(buf, ctypes.POINTER(CMSG_SIGNER_INFO)).contents
        cert_lookup = CERT_INFO()
        cert_lookup.Issuer = signer.Issuer
        cert_lookup.SerialNumber = signer.SerialNumber
        p_cert = crypt32.CertFindCertificateInStore(
            h_store,
            0x00010001,  # X509_ASN_ENCODING | PKCS_7_ASN_ENCODING
            0,
            0x000B0000,  # CERT_FIND_SUBJECT_CERT
            ctypes.byref(cert_lookup),
            None,
        )
        if not p_cert:
            return {
                "verifier_available": True,
                "valid": False,
                "status": "cert_not_found",
                "subject": None,
                "reason": "签名证书链中缺少匹配的签名者证书。",
            }

        flags = 3 | 0x02000000  # CERT_X500_NAME_STR | CERT_NAME_STR_REVERSE_FLAG
        chars = crypt32.CertNameToStrW(
            1,  # X509_ASN_ENCODING
            ctypes.byref(p_cert.contents.pCertInfo.contents.Subject),
            flags,
            None,
            0,
        )
        if chars <= 0:
            return {
                "verifier_available": True,
                "valid": False,
                "status": "subject_unreadable",
                "subject": None,
                "reason": "无法读取签名证书主题。",
            }
        sbuf = ctypes.create_unicode_buffer(chars)
        crypt32.CertNameToStrW(
            1,
            ctypes.byref(p_cert.contents.pCertInfo.contents.Subject),
            flags,
            sbuf,
            chars,
        )
        return {
            "verifier_available": True,
            "valid": True,
            "status": "valid",
            "subject": sbuf.value,
            "reason": None,
        }
    finally:
        if p_cert:
            crypt32.CertFreeCertificateContext(p_cert)
        if h_store:
            crypt32.CertCloseStore(h_store, 0)
        if h_msg:
            crypt32.CryptMsgClose(h_msg)


def verify_authenticode(
    path: Path,
    expected_rdns: Mapping[str, str],
    *,
    inspector: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify Authenticode validity AND strict RDN match against ``expected_rdns``."""
    inspect_fn = inspector or _raw_authenticode_inspect
    try:
        result = dict(inspect_fn(path))
    except Exception:
        return {
            "verifier_available": False,
            "valid": False,
            "status": "unverifiable",
            "subject": None,
            "reason": "调用数字签名校验器失败，无法核验安装包。",
        }

    if result.get("verifier_available", True) is not True:
        return {
            "verifier_available": False,
            "valid": False,
            "status": "unverifiable",
            "subject": None,
            "reason": str(result.get("reason") or "数字签名校验器不可用，无法核验安装包。"),
        }
    if result.get("valid") is not True:
        return {
            "verifier_available": True,
            "valid": False,
            "status": str(result.get("status") or "invalid"),
            "subject": result.get("subject"),
            "reason": str(result.get("reason") or "安装包数字签名校验失败。"),
        }

    subject = result.get("subject")
    matched, match_err = match_expected_signer(subject, expected_rdns)
    if not matched:
        return {
            "verifier_available": True,
            "valid": False,
            "status": "signer_mismatch",
            "subject": subject,
            "reason": match_err or "安装包签名发布者不符合要求。",
        }

    return {
        "verifier_available": True,
        "valid": True,
        "status": "valid",
        "subject": subject,
        "reason": None,
    }


def compute_file_digests(
    path: Path, *, include_md5: bool = False, check_cancelled: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Compute SHA-256 (and optionally MD5) and exact byte size for ``path``."""
    sha = hashlib.sha256()
    md5 = hashlib.md5() if include_md5 else None
    size = 0
    with path.open("rb") as stream:
        while True:
            if check_cancelled is not None:
                check_cancelled()
            chunk = stream.read(256 * 1024)
            if not chunk:
                break
            size += len(chunk)
            sha.update(chunk)
            if md5 is not None:
                md5.update(chunk)
    return {
        "bytes": size,
        "sha256": sha.hexdigest().lower(),
        "md5": md5.hexdigest().lower() if md5 is not None else None,
    }


def verify_archive_trust(
    path: Path,
    artifact_spec: Mapping[str, Any],
    *,
    inspector: Callable[[Path], dict[str, Any]] | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Verify exact size, SHA-256 (and MD5), and Authenticode signer if required."""
    expected_sha256 = str(artifact_spec.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise DownloadError(409, "artifact_unverified", "缺少可信 SHA-256，当前只能手动配置。")

    expected_md5 = str(artifact_spec.get("md5") or "").strip().lower() or None
    expected_size = artifact_spec.get("archive_bytes")

    digests = compute_file_digests(path, include_md5=expected_md5 is not None, check_cancelled=check_cancelled)
    size = digests["bytes"]
    actual_sha256 = digests["sha256"]
    actual_md5 = digests["md5"]

    if size <= 0:
        raise DownloadError(400, "checksum_mismatch", "下载的安装包为空文件，校验失败。")
    if expected_size is not None and size != int(expected_size):
        raise DownloadError(
            400,
            "checksum_mismatch",
            f"安装包大小不匹配（预期 {int(expected_size)} 字节，实际 {size} 字节）。",
        )
    if actual_sha256 != expected_sha256:
        raise DownloadError(400, "checksum_mismatch", "安装包 SHA-256 校验不匹配，已拒绝使用。")
    if expected_md5 is not None and actual_md5 != expected_md5:
        raise DownloadError(400, "checksum_mismatch", "安装包 MD5 校验不匹配，已拒绝使用。")

    auth_result: dict[str, Any] | None = None
    if artifact_spec.get("requires_authenticode"):
        expected_rdns = artifact_spec.get("expected_signer_rdns") or {}
        if check_cancelled is not None:
            check_cancelled()
        auth_result = verify_authenticode(path, expected_rdns, inspector=inspector)
        if not auth_result.get("verifier_available"):
            raise DownloadError(
                409,
                "artifact_unverified",
                "无法验证官方安装包数字签名，当前只能手动配置。",
            )
        if not auth_result.get("valid"):
            raise DownloadError(
                409,
                "artifact_unverified",
                "官方安装包数字签名或发布者核验未通过，当前只能手动配置。",
            )

    return {
        "bytes": size,
        "sha256": actual_sha256,
        "md5": actual_md5,
        "authenticode": auth_result,
    }
