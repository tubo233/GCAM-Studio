"""Bounded HTTP download transport, source fallback, precheck, and atomic extraction."""
from __future__ import annotations

import errno
import importlib
import os
import ssl
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping
from urllib.parse import urljoin, urlsplit

import httpx

from .. import config as _config
from . import artifacts
from .download_archive import (
    check_ancestors_no_reparse,
    check_disk_space,
    extract_zip_atomic,
    is_reparse_point,
    zip_expanded_bytes,
    validate_cache_dir,
    validate_clean_target_dir,
)
from .download_trust import (
    DownloadError,
    UnknownArtifactError,
    sanitize_text,
    sanitize_url,
    validate_https_url,
    validate_proxy_url,
    verify_archive_trust,
    verify_authenticode as _verify_authenticode_trust,
)
from .processes import JobCancelled

DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
DEFAULT_READ_TIMEOUT_SECONDS = 20.0
DEFAULT_STALL_TIMEOUT_SECONDS = 20.0
DEFAULT_SLOW_WINDOW_SECONDS = 15.0
DEFAULT_SLOW_MIN_BPS = 32 * 1024
DEFAULT_PROBE_CONNECT_TIMEOUT_SECONDS = 8.0
DEFAULT_PROBE_READ_TIMEOUT_SECONDS = 8.0
DEFAULT_PROBE_SLOW_THRESHOLD_MS = 2500
DEFAULT_MAX_REDIRECTS = 10
DEFAULT_STREAM_CHUNK_BYTES = 64 * 1024
DEFAULT_SOURCE_TIMEOUT_SECONDS = 6 * 60 * 60
MAX_ARCHIVE_CONTENT_LENGTH = 16 * 1024 * 1024 * 1024

_ARTIFACT_GUARD_LOCK = threading.Lock()
_ACTIVE_ARTIFACTS: dict[str, str] = {}
_UNSET = object()


class _SourceRetryableError(RuntimeError):
    def __init__(self, reason_kind: str, message: str) -> None:
        super().__init__(message)
        self.reason_kind = reason_kind
        self.message = message


def _check_cancelled(job: Any) -> None:
    if job is None:
        return
    fn = getattr(job, "check_cancelled", None)
    if callable(fn):
        fn()
    elif getattr(job, "cancel_requested", False):
        raise JobCancelled("任务已取消")


def _log_job(job: Any, message: str, *, secrets: tuple[str, ...] = ()) -> None:
    if job is None:
        return
    cleaned = sanitize_text(message, secrets=secrets)
    log_fn = getattr(job, "log", None)
    if callable(log_fn):
        log_fn(cleaned)


def _update_job_download(
    job: Any,
    *,
    progress: float | None = None,
    **fields: Any,
) -> None:
    if job is None:
        return
    job.set_download_progress(progress=progress, **fields)


def _record_cleanup_warning(job: Any, warning: str, *, secrets: tuple[str, ...] = ()) -> None:
    cleaned = sanitize_text(warning, secrets=secrets)
    _log_job(job, cleaned, secrets=secrets)
    if job is None:
        return
    dl = getattr(job, "download", None)
    if isinstance(dl, dict):
        warnings = dl.get("cleanup_warnings", [])
        if cleaned not in warnings:
            job.set_download_progress(cleanup_warnings=[*warnings, cleaned])


def _secret_tokens_for_proxy(proxy_url: str | None) -> tuple[str, ...]:
    if not proxy_url:
        return ()
    tokens: list[str] = [proxy_url]
    try:
        parsed = urlsplit(proxy_url)
        if parsed.username:
            tokens.append(parsed.username)
        if parsed.password:
            tokens.append(parsed.password)
    except ValueError:
        pass
    return tuple(dict.fromkeys(t for t in tokens if t))


def effective_proxy_url(settings: Any = None) -> str | None:
    """Resolve the saved endpoint and DPAPI credentials through the settings owner."""
    raw = artifacts._get_setting(settings, "download_proxy", _UNSET)
    if raw is _UNSET:
        raw = getattr(_config.SETTINGS, "download_proxy", None)
    endpoint = validate_proxy_url(raw)
    if settings is not None and not isinstance(settings, Mapping) and hasattr(settings, "download_proxy"):
        source_settings = settings
    else:
        source_settings = SimpleNamespace(download_proxy=endpoint)
    try:
        env_settings = importlib.import_module(".env_settings", package=__package__)
        resolved = validate_proxy_url(env_settings.effective_proxy_url(source_settings))
    except Exception:
        # Suppress the underlying exception: a proxy URL from a failed resolver may carry auth.
        raise DownloadError(503, "secret_store_unavailable", "已保存的代理凭据无法读取，请重新填写。") from None
    if endpoint and not resolved:
        raise DownloadError(503, "secret_store_unavailable", "无法读取生效的代理设置，请重新填写。")
    return resolved


effective_download_proxy = effective_proxy_url
effective_proxy = effective_proxy_url


def verify_authenticode(
    path: Path,
    *,
    artifact_id: str | None = None,
    artifact: dict[str, Any] | None = None,
    settings: Any = None,
    job: Any = None,
    inspector: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Verify Authenticode signature for ``path`` when required by the artifact manifest."""
    spec = dict(artifact) if isinstance(artifact, dict) else None
    if spec is None and artifact_id:
        spec = artifacts.artifact(artifact_id, settings)
    if spec is None or not spec.get("requires_authenticode"):
        return None
    expected_rdns = spec.get("expected_signer_rdns") or {}
    res = _verify_authenticode_trust(Path(path), expected_rdns, inspector=inspector)
    if not res.get("verifier_available") or not res.get("valid"):
        raise DownloadError(
            409,
            "artifact_unverified",
            str(res.get("reason") or "官方安装包数字签名校验未通过，已拒绝安装。"),
        )
    return res


def _build_http_client(
    *,
    proxy_url: str | None,
    timeout: httpx.Timeout,
    transport: httpx.BaseTransport | None = None,
    client_factory: Callable[..., Any] | None = None,
) -> Any:
    if client_factory is not None:
        return client_factory(
            proxy=proxy_url,
            trust_env=False,
            follow_redirects=False,
            timeout=timeout,
        )
    if transport is not None:
        return httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=timeout,
        )
    return httpx.Client(
        proxy=proxy_url or None,
        trust_env=False,
        follow_redirects=False,
        timeout=timeout,
    )


def _open_with_safe_redirects(
    client: Any,
    method: str,
    url: str,
    *,
    stream: bool,
    headers: dict[str, str],
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    job: Any = None,
    secrets: tuple[str, ...] = (),
) -> tuple[Any, str]:
    """Perform HTTP request with manual hop-by-hop HTTPS redirect validation."""
    current_url = validate_https_url(url, label="下载地址")
    visited = {current_url}
    current_method = method

    for _hop in range(max_redirects + 1):
        _check_cancelled(job)
        if stream:
            cm = client.stream(current_method, current_url, headers=headers)
            response = cm.__enter__()
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                cm.__exit__(None, None, None)
            else:
                return (cm, response), current_url
        else:
            response = client.request(current_method, current_url, headers=headers)
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                try:
                    response.close()
                except Exception:
                    pass
            else:
                return response, current_url

        if not location:
            raise _SourceRetryableError("redirect", "下载源返回重定向但缺少目标地址。")
        resolved = urljoin(current_url, location.strip())
        try:
            next_url = validate_https_url(resolved, label="重定向地址")
        except DownloadError as exc:
            raise _SourceRetryableError("redirect", sanitize_text(exc.detail, secrets=secrets)) from exc
        if next_url in visited:
            raise _SourceRetryableError("redirect", "下载源存在循环重定向。")
        visited.add(next_url)
        if response.status_code == 303 and current_method not in ("GET", "HEAD"):
            current_method = "GET"
        current_url = next_url

    raise _SourceRetryableError("redirect", "下载源重定向次数过多。")


def _describe_transport_exception(exc: Exception, *, proxy_url: str | None, secrets: tuple[str, ...]) -> str:
    if isinstance(exc, httpx.ConnectTimeout):
        return "连接超时"
    if isinstance(exc, httpx.ReadTimeout):
        return "读取超时"
    if isinstance(exc, httpx.TimeoutException):
        return "请求超时"
    if isinstance(exc, httpx.ProxyError):
        return "代理连接失败，请检查代理地址与凭据"
    if isinstance(exc, ssl.SSLError):
        return "TLS 安全连接校验失败"
    if isinstance(exc, httpx.ConnectError):
        raw = str(exc)
        if "ssl" in raw.lower() or "tls" in raw.lower() or "certificate" in raw.lower():
            return "TLS 握手或证书校验失败"
        return "代理连接失败" if proxy_url else "无法连接到下载源"
    if isinstance(exc, httpx.RemoteProtocolError):
        return "远端传输提前中断"
    if isinstance(exc, httpx.TransportError):
        return "网络传输异常"
    return sanitize_text(f"请求失败（{exc.__class__.__name__}）", secrets=secrets)


def _is_html_content_type(response: Any) -> bool:
    ctype = str(response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    return ctype in ("text/html", "application/xhtml+xml", "application/json", "text/plain")


def probe_sources(
    artifact_id: str,
    settings: Any = None,
    *,
    transport: httpx.BaseTransport | None = None,
    client_factory: Callable[..., Any] | None = None,
    clock: Callable[[], float] | None = None,
    slow_threshold_ms: int = DEFAULT_PROBE_SLOW_THRESHOLD_MS,
) -> dict[str, list[dict[str, Any]]]:
    """Probe reachability and latency of configured sources for ``artifact_id``."""
    artifacts.artifact(artifact_id, settings)
    artifacts.normalize_download_settings(settings, strict=True)
    sources = artifacts.resolve_artifact_sources(artifact_id, settings, strict=False)
    proxy_url = effective_proxy_url(settings)
    secrets = _secret_tokens_for_proxy(proxy_url)
    now_fn = clock or time.monotonic

    if not sources:
        return {"sources": []}

    timeout = httpx.Timeout(
        connect=DEFAULT_PROBE_CONNECT_TIMEOUT_SECONDS,
        read=DEFAULT_PROBE_READ_TIMEOUT_SECONDS,
        write=DEFAULT_PROBE_READ_TIMEOUT_SECONDS,
        pool=DEFAULT_PROBE_CONNECT_TIMEOUT_SECONDS,
    )
    results: list[dict[str, Any]] = []
    with _build_http_client(
        proxy_url=proxy_url,
        timeout=timeout,
        transport=transport,
        client_factory=client_factory,
    ) as client:
        for src in sources:
            src_id = src["id"]
            start = now_fn()
            try:
                resp, _final_url = _open_with_safe_redirects(
                    client,
                    "HEAD",
                    src["url"],
                    stream=False,
                    headers={"Accept-Encoding": "identity"},
                    secrets=secrets,
                )
                if resp.status_code in (405, 501):
                    try:
                        resp.close()
                    except Exception:
                        pass
                    cm_and_resp, _final_url = _open_with_safe_redirects(
                        client,
                        "GET",
                        src["url"],
                        stream=True,
                        headers={"Accept-Encoding": "identity", "Range": "bytes=0-0"},
                        secrets=secrets,
                    )
                    cm, stream_resp = cm_and_resp
                    try:
                        status_code = stream_resp.status_code
                        html_bad = _is_html_content_type(stream_resp)
                    finally:
                        cm.__exit__(None, None, None)
                else:
                    try:
                        status_code = resp.status_code
                        html_bad = _is_html_content_type(resp)
                    finally:
                        resp.close()

                elapsed_ms = max(0, int(round((now_fn() - start) * 1000)))
                if status_code not in (200, 206):
                    results.append(
                        {
                            "id": src_id,
                            "status": "error",
                            "latency_ms": None,
                            "message": f"远端返回 HTTP {status_code}",
                        }
                    )
                elif html_bad:
                    results.append(
                        {
                            "id": src_id,
                            "status": "error",
                            "latency_ms": None,
                            "message": "返回网页或文本而非安装包文件",
                        }
                    )
                elif elapsed_ms >= slow_threshold_ms:
                    results.append(
                        {
                            "id": src_id,
                            "status": "slow",
                            "latency_ms": elapsed_ms,
                            "message": "连接较慢",
                        }
                    )
                else:
                    results.append(
                        {
                            "id": src_id,
                            "status": "ok",
                            "latency_ms": elapsed_ms,
                            "message": "可连接",
                        }
                    )
            except httpx.TimeoutException:
                results.append(
                    {
                        "id": src_id,
                        "status": "timeout",
                        "latency_ms": None,
                        "message": "连接超时",
                    }
                )
            except _SourceRetryableError as exc:
                results.append(
                    {
                        "id": src_id,
                        "status": "error",
                        "latency_ms": None,
                        "message": sanitize_text(exc.message, secrets=secrets),
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "id": src_id,
                        "status": "error",
                        "latency_ms": None,
                        "message": _describe_transport_exception(exc, proxy_url=proxy_url, secrets=secrets),
                    }
                )

    return {"sources": results}


def _unpacked_size(path: Path, art: dict[str, Any], job: Any = None) -> int:
    if art.get("package_type") == "zip":
        return zip_expanded_bytes(path, art["component"], job)
    return int(art.get("unpacked_bytes_estimate") or 0)


def _file_snapshot(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_nlink


def _verify_artifact(
    path: Path, art: dict[str, Any], inspector: Callable[[Path], dict[str, Any]] | None, job: Any,
) -> None:
    try:
        verify_archive_trust(path, art, inspector=inspector, check_cancelled=lambda: _check_cancelled(job))
    except DownloadError as exc:
        if exc.code == "artifact_unverified":
            artifacts.record_signature_failure(art, exc.detail)
        raise


def _inspect_cached_archive(
    archive_path: Path,
    art: dict[str, Any],
    *,
    authenticode_inspector: Callable[[Path], dict[str, Any]] | None = None,
    job: Any = None,
) -> os.stat_result | None:
    if not os.path.lexists(archive_path):
        return None
    check_ancestors_no_reparse(archive_path, error_code="unsafe_archive")
    if not archive_path.is_file():
        raise DownloadError(400, "unsafe_archive", "下载缓存中的安装包不是普通文件。")
    try:
        st = archive_path.lstat()
        if st.st_nlink != 1:
            raise DownloadError(400, "unsafe_archive", "缓存安装包存在硬链接，已拒绝使用。")
        expected_size = art.get("archive_bytes")
        if not 0 < st.st_size <= MAX_ARCHIVE_CONTENT_LENGTH:
            return None
        if expected_size is not None and st.st_size != int(expected_size):
            return None
        _update_job_download(job, component=art["component"], artifact_id=art["id"],
                             phase="verifying", source_id="cache", bytes_received=st.st_size,
                             bytes_total=st.st_size, speed_bps=None, error_code=None)
        _log_job(job, "正在校验本地缓存安装包。")
        _verify_artifact(archive_path, art, authenticode_inspector, job)
        check_ancestors_no_reparse(archive_path, error_code="unsafe_archive")
        if _file_snapshot(archive_path.lstat()) != _file_snapshot(st):
            raise DownloadError(400, "unsafe_archive", "缓存安装包在校验过程中发生变化。")
        return st
    except OSError:
        raise DownloadError(400, "invalid_input", "无法读取缓存安装包。") from None
    except DownloadError as exc:
        if exc.code != "checksum_mismatch":
            raise
        return None


def _precheck_internal(
    artifact_id: str,
    settings: Any = None,
    target_dir: str | Path | None = None,
    *,
    verifier_status_fn: Callable[[], tuple[bool, str | None]] | None = None,
    authenticode_inspector: Callable[[Path], dict[str, Any]] | None = None,
    disk_usage_fn: Callable[[Any], Any] | None = None,
    job: Any = None,
) -> dict[str, Any]:
    art = artifacts.artifact(artifact_id, settings)
    ok_trust, trust_reason = artifacts._evaluate_trust_eligibility(art, verifier_status_fn=verifier_status_fn)
    if not ok_trust:
        raise DownloadError(
            409,
            "artifact_unverified",
            trust_reason or "缺少可信 SHA-256，当前只能手动配置。",
        )

    cfg = artifacts.normalize_download_settings(settings, strict=True)
    sources = artifacts.resolve_artifact_sources(artifact_id, settings, strict=True)
    proxy_url = effective_proxy_url(settings)

    raw_cache_dir = cfg["download_cache_dir"] or artifacts.resolve_cache_dir(settings)
    cache_dir = validate_cache_dir(raw_cache_dir)

    if target_dir is None:
        raw_target: str | Path = art["default_target_dir"]
    elif isinstance(target_dir, str) and not target_dir.strip():
        raise DownloadError(400, "invalid_target", "请选择可写且长度合适的绝对路径。")
    else:
        raw_target = target_dir

    clean_target = validate_clean_target_dir(raw_target, cache_dir=cache_dir)
    archive_path = cache_dir / art["filename"]

    cached_stat = _inspect_cached_archive(
        archive_path,
        art,
        authenticode_inspector=authenticode_inspector,
        job=job,
    )
    cache_hit = cached_stat is not None
    archive_needed = 0 if cache_hit else int(art.get("archive_bytes") or art.get("archive_bytes_estimate") or 0)
    unpacked_needed = _unpacked_size(archive_path, art, job) if cache_hit else int(art.get("unpacked_bytes_estimate") or 0)

    disk_info = check_disk_space(
        cache_dir=cache_dir,
        target_dir=clean_target,
        cache_needed_bytes=archive_needed,
        target_needed_bytes=unpacked_needed,
        disk_usage_fn=disk_usage_fn,
    )

    return {
        "artifact_id": artifact_id,
        "component": art["component"],
        "artifact": art,
        "sources": sources,
        "cache_dir": str(cache_dir),
        "archive_path": str(archive_path),
        "target_dir": str(clean_target),
        "cache_hit": cache_hit,
        "proxy_configured": bool(proxy_url),
        "disk": disk_info,
        "_cache_dir_path": cache_dir,
        "_archive_path": archive_path,
        "_target_dir_path": clean_target,
        "_cached_stat": cached_stat,
        "_proxy_url": proxy_url,
    }


def precheck(
    artifact_id: str,
    settings: Any = None,
    target_dir: str | Path | None = None,
    *,
    verifier_status_fn: Callable[[], tuple[bool, str | None]] | None = None,
    authenticode_inspector: Callable[[Path], dict[str, Any]] | None = None,
    disk_usage_fn: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Validate trust eligibility, settings/source policy, clean target path, and disk space before job admission."""
    info = _precheck_internal(
        artifact_id,
        settings,
        target_dir,
        verifier_status_fn=verifier_status_fn,
        authenticode_inspector=authenticode_inspector,
        disk_usage_fn=disk_usage_fn,
    )
    return {k: v for k, v in info.items() if not k.startswith("_")}


def _acquire_artifact_guard(artifact_id: str) -> str:
    token = uuid.uuid4().hex
    with _ARTIFACT_GUARD_LOCK:
        if artifact_id in _ACTIVE_ARTIFACTS:
            raise DownloadError(409, "busy", "该安装包已有正在进行的下载任务，请结束后再试。")
        _ACTIVE_ARTIFACTS[artifact_id] = token
    return token


def _release_artifact_guard(artifact_id: str, token: str) -> None:
    with _ARTIFACT_GUARD_LOCK:
        if _ACTIVE_ARTIFACTS.get(artifact_id) == token:
            _ACTIVE_ARTIFACTS.pop(artifact_id, None)


def _download_single_source(
    *,
    client: Any,
    source: dict[str, str],
    art: dict[str, Any],
    part_path: Path,
    job: Any,
    clock: Callable[[], float],
    stall_timeout_seconds: float,
    slow_window_seconds: float,
    slow_min_bps: float,
    chunk_bytes: int,
    source_timeout_seconds: float,
    cache_dir: Path,
    target_dir: Path,
    disk_usage_fn: Callable[[Any], Any] | None,
    on_part_created: Callable[[Any], None],
    secrets: tuple[str, ...],
) -> int:
    """Stream one source from byte 0 into ``part_path`` with stall & sustained-slow checks."""
    src_id = source["id"]
    src_label = source["label"]
    fixed_size = art.get("archive_bytes")

    _check_cancelled(job)
    started = clock()
    try:
        cm_and_resp, final_url = _open_with_safe_redirects(
            client,
            "GET",
            source["url"],
            stream=True,
            headers={"Accept-Encoding": "identity"},
            job=job,
            secrets=secrets,
        )
    except httpx.TimeoutException as exc:
        raise _SourceRetryableError("timeout", f"{src_label} 连接超时") from exc
    except (_SourceRetryableError, JobCancelled):
        raise
    except Exception as exc:
        raise _SourceRetryableError(
            "transport",
            _describe_transport_exception(exc, proxy_url="configured" if secrets else None, secrets=secrets),
        ) from exc

    cm, response = cm_and_resp
    try:
        if response.status_code != 200:
            raise _SourceRetryableError("http_status", f"{src_label} 返回 HTTP {response.status_code}")
        if _is_html_content_type(response):
            raise _SourceRetryableError("content_type", f"{src_label} 返回了网页或文本而非安装包文件")

        encoding = response.headers.get("content-encoding", "identity").strip().lower()
        if encoding != "identity":
            raise _SourceRetryableError("header", f"{src_label} 返回了不支持的内容编码")

        raw_len = response.headers.get("content-length")
        content_length: int | None = None
        if raw_len is not None and raw_len.strip():
            try:
                content_length = int(raw_len.strip())
                if content_length < 0:
                    raise ValueError("negative length")
            except ValueError as exc:
                raise _SourceRetryableError("header", f"{src_label} 响应长度头无效") from exc

        if content_length is not None:
            if content_length == 0 or content_length > MAX_ARCHIVE_CONTENT_LENGTH:
                raise _SourceRetryableError("size", f"{src_label} 文件大小异常")
            if fixed_size is not None and content_length != int(fixed_size):
                raise _SourceRetryableError(
                    "size",
                    f"{src_label} 返回文件长度（{content_length}）与官方清单（{int(fixed_size)}）不一致",
                )

        bytes_total: int | None = content_length if content_length is not None else (
            int(fixed_size) if fixed_size is not None else None
        )
        archive_budget = bytes_total or int(art.get("archive_bytes_estimate") or 0)
        check_disk_space(
            cache_dir=cache_dir, target_dir=target_dir, cache_needed_bytes=archive_budget,
            target_needed_bytes=int(art.get("unpacked_bytes_estimate") or 0), disk_usage_fn=disk_usage_fn,
        )
        if final_url != source["url"]:
            _log_job(job, f"{src_label} 已重定向至 {sanitize_url(final_url)}", secrets=secrets)

        bytes_received = 0
        stream_start = clock()
        last_data_t = stream_start
        last_ui_t = stream_start
        samples: deque[tuple[float, int]] = deque([(stream_start, 0)])

        _update_job_download(
            job,
            progress=0.05,
            component=art["component"],
            artifact_id=art["id"],
            phase="downloading",
            source_id=src_id,
            bytes_received=0,
            bytes_total=bytes_total,
            speed_bps=None,
            error_code=None,
        )

        check_ancestors_no_reparse(cache_dir, error_code="invalid_input")
        with part_path.open("xb") as out:
            on_part_created(out)
            # HTTPX's fixed-size aggregation can hide long gaps between small wire chunks.
            for incoming in response.iter_bytes():
                _check_cancelled(job)
                now = clock()
                if now - started >= source_timeout_seconds:
                    raise _SourceRetryableError("timeout", f"{src_label} 传输超时")
                if now - last_data_t >= stall_timeout_seconds:
                    raise _SourceRetryableError("stall", f"{src_label} 长时间未收到数据（连接停滞）")
                chunk = memoryview(incoming)
                next_count = bytes_received + len(chunk)
                if next_count > MAX_ARCHIVE_CONTENT_LENGTH or (bytes_total is not None and next_count > bytes_total):
                    raise _SourceRetryableError("size", f"{src_label} 返回的文件超过声明长度或安全上限")
                if next_count > archive_budget:
                    remaining = min(MAX_ARCHIVE_CONTENT_LENGTH, next_count + 64 * 1024**2) - bytes_received
                    check_disk_space(
                        cache_dir=cache_dir, target_dir=target_dir, cache_needed_bytes=remaining,
                        target_needed_bytes=int(art.get("unpacked_bytes_estimate") or 0), disk_usage_fn=disk_usage_fn,
                    )
                    archive_budget = bytes_received + remaining
                if chunk:
                    for offset in range(0, len(chunk), chunk_bytes):
                        _check_cancelled(job)
                        out.write(chunk[offset:offset + chunk_bytes])
                    bytes_received += len(chunk)
                    last_data_t = now
                    samples.append((now, bytes_received))

                # Prune sliding speed window while retaining the boundary sample before now - window.
                cutoff = now - slow_window_seconds
                while len(samples) >= 2 and samples[1][0] < cutoff:
                    samples.popleft()

                elapsed_stream = now - stream_start
                window_dt = now - samples[0][0]
                window_bytes = bytes_received - samples[0][1]
                speed_bps: int | None = None
                if window_dt > 0 and bytes_received > 0:
                    speed_bps = int(round(window_bytes / window_dt))

                if elapsed_stream >= slow_window_seconds:
                    effective_window = max(window_dt, slow_window_seconds)
                    sustained_bps = window_bytes / effective_window
                    if sustained_bps < slow_min_bps:
                        raise _SourceRetryableError(
                            "slow",
                            f"{src_label} 下载速度持续低于阈值（约 {int(round(sustained_bps))} B/s）",
                        )

                if bytes_total and bytes_total > 0:
                    frac = min(1.0, bytes_received / bytes_total)
                    progress = 0.05 + 0.80 * frac
                else:
                    progress = min(0.80, 0.05 + 0.75 * (bytes_received / (bytes_received + 100 * 1024 * 1024)))

                if (now - last_ui_t) >= 0.15 or (bytes_total is not None and bytes_received == bytes_total):
                    last_ui_t = now
                    _update_job_download(
                        job,
                        progress=progress,
                        component=art["component"],
                        artifact_id=art["id"],
                        phase="downloading",
                        source_id=src_id,
                        bytes_received=bytes_received,
                        bytes_total=bytes_total,
                        speed_bps=speed_bps,
                        error_code=None,
                    )

            out.flush()
            os.fsync(out.fileno())

        if bytes_received <= 0:
            raise _SourceRetryableError("empty", f"{src_label} 返回空内容")
        if content_length is not None and bytes_received != content_length:
            raise _SourceRetryableError(
                "truncated",
                f"{src_label} 传输提前中断（已接收 {bytes_received}/{content_length} 字节）",
            )

        total_elapsed = max(0.0, clock() - stream_start)
        final_speed = int(round(bytes_received / total_elapsed)) if total_elapsed > 0 else None
        _update_job_download(
            job,
            progress=0.85,
            component=art["component"],
            artifact_id=art["id"],
            phase="downloading",
            source_id=src_id,
            bytes_received=bytes_received,
            bytes_total=bytes_total or bytes_received,
            speed_bps=final_speed,
            error_code=None,
        )
        return bytes_received
    except (JobCancelled, DownloadError, _SourceRetryableError):
        raise
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise DownloadError(507, "insufficient_space", "缓存盘空间不足。") from None
        raise DownloadError(400, "invalid_input", "无法写入下载缓存，请检查目录权限和磁盘状态。") from None
    except httpx.TimeoutException as exc:
        raise _SourceRetryableError("timeout", f"{src_label} 读取超时") from exc
    except Exception as exc:
        raise _SourceRetryableError(
            "transport",
            _describe_transport_exception(exc, proxy_url="configured" if secrets else None, secrets=secrets),
        ) from exc
    finally:
        cm.__exit__(None, None, None)


def obtain(
    artifact_id: str,
    settings: Any,
    job: Any,
    target_dir: Path,
    *,
    transport: httpx.BaseTransport | None = None,
    client_factory: Callable[..., Any] | None = None,
    clock: Callable[[], float] | None = None,
    verifier_status_fn: Callable[[], tuple[bool, str | None]] | None = None,
    authenticode_inspector: Callable[[Path], dict[str, Any]] | None = None,
    disk_usage_fn: Callable[[Any], Any] | None = None,
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
    read_timeout_seconds: float = DEFAULT_READ_TIMEOUT_SECONDS,
    stall_timeout_seconds: float = DEFAULT_STALL_TIMEOUT_SECONDS,
    slow_window_seconds: float = DEFAULT_SLOW_WINDOW_SECONDS,
    slow_min_bps: float = DEFAULT_SLOW_MIN_BPS,
    chunk_bytes: int = DEFAULT_STREAM_CHUNK_BYTES,
    source_timeout_seconds: float = DEFAULT_SOURCE_TIMEOUT_SECONDS,
) -> Path:
    """Obtain and verify ``artifact_id`` into cache (with source fallback) before extraction/install."""
    guard_token = _acquire_artifact_guard(artifact_id)
    now_fn = clock or time.monotonic
    secrets: tuple[str, ...] = ()

    try:
        _check_cancelled(job)
        info = _precheck_internal(
            artifact_id,
            settings,
            target_dir,
            verifier_status_fn=verifier_status_fn,
            authenticode_inspector=authenticode_inspector,
            disk_usage_fn=disk_usage_fn,
            job=job,
        )
        art = info["artifact"]
        sources = info["sources"]
        cache_dir: Path = info["_cache_dir_path"]
        archive_path: Path = info["_archive_path"]
        clean_target: Path = info["_target_dir_path"]
        proxy_url: str | None = info["_proxy_url"]
        secrets = _secret_tokens_for_proxy(proxy_url)

        cached_stat = info["_cached_stat"]
        if cached_stat is not None:
            _check_cancelled(job)
            check_ancestors_no_reparse(archive_path, error_code="unsafe_archive")
            if _file_snapshot(archive_path.lstat()) != _file_snapshot(cached_stat):
                raise DownloadError(400, "unsafe_archive", "缓存安装包在校验过程中发生变化。")
            _update_job_download(
                job, progress=0.90, component=art["component"], artifact_id=artifact_id,
                phase="verifying", source_id="cache", bytes_received=cached_stat.st_size,
                bytes_total=cached_stat.st_size, speed_bps=None, error_code=None,
            )
            _log_job(job, "本地缓存校验通过，跳过下载。", secrets=secrets)
            return archive_path

        _update_job_download(
            job, progress=0.02, component=art["component"], artifact_id=artifact_id,
            phase="preparing", source_id=None, bytes_received=0,
            bytes_total=art.get("archive_bytes"), speed_bps=None, error_code=None,
        )
        _log_job(job, f"正在准备获取 {art['vendor']} {art['version']}…", secrets=secrets)
        check_ancestors_no_reparse(cache_dir, error_code="invalid_input")
        cache_dir.mkdir(parents=True, exist_ok=True)
        check_ancestors_no_reparse(cache_dir, error_code="invalid_input")
        if os.path.lexists(archive_path):
            _log_job(job, "本地缓存文件校验未通过，将从下载源重新获取。", secrets=secrets)

        timeout = httpx.Timeout(
            connect=connect_timeout_seconds,
            read=min(read_timeout_seconds, stall_timeout_seconds),
            write=read_timeout_seconds,
            pool=connect_timeout_seconds,
        )
        last_failure = "所有可用下载源均不可用，请检查网络或代理设置后重试。"

        with _build_http_client(
            proxy_url=proxy_url,
            timeout=timeout,
            transport=transport,
            client_factory=client_factory,
        ) as client:
            for idx, src in enumerate(sources):
                _check_cancelled(job)
                part_path = cache_dir / f".{art['filename']}.{uuid.uuid4().hex[:8]}.part"
                part_identity = None

                def remember_part(out: Any) -> None:
                    nonlocal part_identity
                    st = os.fstat(out.fileno())
                    part_identity = (st.st_dev, st.st_ino)

                _log_job(
                    job,
                    f"正在连接 {src['label']}（{sanitize_url(src['url'])}）…",
                    secrets=secrets,
                )
                try:
                    received_bytes = _download_single_source(
                        client=client,
                        source=src,
                        art=art,
                        part_path=part_path,
                        job=job,
                        clock=now_fn,
                        stall_timeout_seconds=stall_timeout_seconds,
                        slow_window_seconds=slow_window_seconds,
                        slow_min_bps=slow_min_bps,
                        chunk_bytes=chunk_bytes,
                        source_timeout_seconds=source_timeout_seconds,
                        cache_dir=cache_dir,
                        target_dir=clean_target,
                        disk_usage_fn=disk_usage_fn,
                        on_part_created=remember_part,
                        secrets=secrets,
                    )
                    _check_cancelled(job)
                    _update_job_download(
                        job,
                        progress=0.88,
                        component=art["component"],
                        artifact_id=artifact_id,
                        phase="verifying",
                        source_id=src["id"],
                        bytes_received=received_bytes,
                        bytes_total=received_bytes,
                        speed_bps=None,
                        error_code=None,
                    )
                    _log_job(job, "正在校验 SHA-256…", secrets=secrets)
                    if art.get("requires_authenticode"):
                        _log_job(job, "正在校验官方安装包 Authenticode 数字签名…", secrets=secrets)

                    check_ancestors_no_reparse(part_path, error_code="unsafe_archive")
                    st = part_path.lstat()
                    if (st.st_dev, st.st_ino) != part_identity or st.st_nlink != 1:
                        raise DownloadError(400, "unsafe_archive", "临时下载文件已发生变化，已中止写入缓存。")
                    _verify_artifact(part_path, art, authenticode_inspector, job)
                    _check_cancelled(job)

                    target_needed = _unpacked_size(part_path, art, job)
                    check_disk_space(
                        cache_dir=cache_dir, target_dir=clean_target, cache_needed_bytes=0,
                        target_needed_bytes=target_needed, disk_usage_fn=disk_usage_fn,
                    )
                    _check_cancelled(job)
                    check_ancestors_no_reparse(part_path, error_code="unsafe_archive")
                    if _file_snapshot(part_path.lstat()) != _file_snapshot(st):
                        raise DownloadError(400, "unsafe_archive", "临时下载文件已发生变化，已中止写入缓存。")
                    if os.path.lexists(archive_path) and (is_reparse_point(archive_path) or archive_path.stat().st_nlink != 1):
                        raise DownloadError(400, "unsafe_archive", "缓存目录存在链接文件，无法写入缓存。")
                    os.replace(part_path, archive_path)
                    _update_job_download(
                        job,
                        progress=0.92,
                        component=art["component"],
                        artifact_id=artifact_id,
                        phase="verifying",
                        source_id=src["id"],
                        bytes_received=received_bytes,
                        bytes_total=received_bytes,
                        speed_bps=None,
                        error_code=None,
                    )
                    _log_job(job, f"安装包已从 {src['label']} 获取并通过完整性核验。", secrets=secrets)
                    return archive_path
                except _SourceRetryableError as exc:
                    last_failure = sanitize_text(exc.message, secrets=secrets)
                    _log_job(job, last_failure, secrets=secrets)
                    if idx + 1 < len(sources):
                        next_src = sources[idx + 1]
                        _log_job(job, f"正在切换到 {next_src['label']}（从头重新下载）…", secrets=secrets)
                        continue
                    raise DownloadError(
                        502,
                        "source_unavailable",
                        f"下载失败：{last_failure}",
                    ) from None
                finally:
                    if part_identity is not None and os.path.lexists(part_path):
                        try:
                            check_ancestors_no_reparse(part_path.parent, error_code="unsafe_archive")
                            st = part_path.lstat()
                            if (st.st_dev, st.st_ino) != part_identity:
                                raise OSError("temporary file identity changed")
                            os.unlink(part_path)
                        except (OSError, DownloadError) as cleanup_exc:
                            _record_cleanup_warning(
                                job,
                                f"清理临时下载文件失败（{cleanup_exc.__class__.__name__}），请手动清理缓存中的 .part 文件。",
                                secrets=secrets,
                            )

        raise DownloadError(502, "source_unavailable", last_failure)
    except JobCancelled:
        _update_job_download(job, error_code="cancelled")
        raise
    except DownloadError as exc:
        _update_job_download(job, error_code=exc.error_code)
        raise
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            error = DownloadError(507, "insufficient_space", "缓存盘或目标盘空间不足。")
        else:
            error = DownloadError(409, "install_failed", "无法访问或替换下载缓存，请检查目录权限和文件占用。")
        _update_job_download(job, error_code=error.code)
        raise error from None
    finally:
        _release_artifact_guard(artifact_id, guard_token)


def extract_atomic(
    archive: Path,
    target_dir: Path,
    component: str,
    job: Any = None,
    *,
    disk_usage_fn: Callable[[Any], Any] | None = None,
) -> Path:
    """Safely pre-scan, stage-extract, validate layout, and atomically promote ``archive``."""
    _check_cancelled(job)
    comp = str(component or "").strip().lower()
    _update_job_download(
        job,
        progress=0.93,
        component=comp,
        phase="extracting",
        error_code=None,
    )
    _log_job(job, "正在安全检查并解压安装包…")
    try:
        result = extract_zip_atomic(
            archive,
            target_dir,
            comp,
            job,
            disk_usage_fn=disk_usage_fn,
        )
        _update_job_download(
            job,
            progress=0.97,
            component=comp,
            phase="extracting",
            error_code=None,
        )
        _log_job(job, "安装包安全解压与目录结构校验完成。")
        return result
    except JobCancelled:
        _update_job_download(job, error_code="cancelled")
        raise
    except DownloadError as exc:
        _update_job_download(job, error_code=exc.error_code)
        raise
