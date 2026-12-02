"""Comprehensive offline tests for artifacts catalog, trust verification, transport, and safe ZIP extraction."""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import stat
import struct
import sys
import threading
import types
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from backend.app import config
from backend.app.services import (
    artifacts,
    download_archive,
    download_engine,
    download_trust,
    jobs,
)
from backend.app.services.processes import JobCancelled


# --------------------------------------------------------------------------- test helpers
class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _settings(
    tmp_path: Path,
    *,
    strategy: str = "auto",
    mirrors: dict[str, list[str]] | None = None,
    custom_urls: dict[str, str | None] | None = None,
    cache_dir: Path | None = None,
    proxy: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        data_dir=str(tmp_path / "data"),
        gcam_root=str(tmp_path / "model"),
        download_strategy=strategy,
        download_mirrors=mirrors if mirrors is not None else {"java": [], "r": ["tuna", "ustc"], "gcam": []},
        download_custom_urls=custom_urls if custom_urls is not None else {"java": None, "r": None, "gcam": None},
        download_cache_dir=str(cache_dir) if cache_dir is not None else None,
        download_proxy=proxy,
    )


def _make_zip_bytes(
    entries: list[tuple[str, bytes, dict[str, Any] | None]],
) -> bytes:
    buf = io.BytesIO()
    byte_patches: list[tuple[bytes, bytes]] = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for idx, (name, data, meta) in enumerate(entries):
            actual_name = name
            if "\\" in name:
                placeholder = f"__bs_{idx}_" + ("x" * max(0, len(name) - len(f"__bs_{idx}_")))
                placeholder = placeholder[: len(name)]
                if len(placeholder) != len(name):
                    placeholder = "x" * len(name)
                actual_name = placeholder
                byte_patches.append((placeholder.encode("utf-8"), name.encode("utf-8")))
            info = zipfile.ZipInfo(actual_name)
            if name.endswith("/"):
                info.compress_type = zipfile.ZIP_STORED
                info.external_attr = (0o755 << 16) | 0x10
            else:
                info.compress_type = zipfile.ZIP_DEFLATED
            if meta:
                if "external_attr" in meta:
                    info.external_attr = meta["external_attr"]
                if "flag_bits" in meta:
                    info.flag_bits = meta["flag_bits"]
            zf.writestr(info, b"" if name.endswith("/") else data)
    raw = buf.getvalue()
    for src_b, dst_b in byte_patches:
        assert len(src_b) == len(dst_b)
        raw = raw.replace(src_b, dst_b)
    return raw


def _valid_gcam_entries(prefix: str = "gcam-china-v8-Release/") -> list[tuple[str, bytes, dict[str, Any] | None]]:
    pe = bytearray(512)
    pe[:2] = b"MZ"
    struct.pack_into("<I", pe, 0x3C, 0x80)
    pe[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<HHIIIHHH", pe, 0x84, 0x8664, 1, 0, 0, 0, 0xF0, 0x0022, 0x20B)
    return [
        (f"{prefix}exe/gcam.exe", bytes(pe), None),
        (f"{prefix}input/gcamdata/xml/modeltime.xml", b"<scenario><modeltime/></scenario>", None),
        (f"{prefix}output/modelinterface/ModelInterface.jar", b"PK\x03\x04fake-jar", None),
        (f"{prefix}docs/模型使用说明.txt", "中文说明内容".encode("utf-8"), None),
    ]


def _valid_java_entries(prefix: str = "jdk-21.0.13.0.2+7/", *, jdk8: bool = False) -> list[tuple[str, bytes, dict[str, Any] | None]]:
    dll = f"{prefix}jre/bin/server/jvm.dll" if jdk8 else f"{prefix}bin/server/jvm.dll"
    return [
        (f"{prefix}bin/java.exe", b"MZ-java-binary", None),
        (dll, b"MZ-jvm-dll", None),
        (f"{prefix}release", b'IMPLEMENTOR="Microsoft"\n', None),
    ]


def _patch_artifact(monkeypatch: pytest.MonkeyPatch, artifact_id: str, **updates: Any) -> dict[str, Any]:
    patched = dict(artifacts._ARTIFACT_SPECS[artifact_id])
    patched.update(updates)
    monkeypatch.setitem(artifacts._ARTIFACT_SPECS, artifact_id, patched)
    return patched


def _usage_tuple(free_bytes: int):
    return shutil._ntuple_diskusage(total=max(free_bytes * 2, 1), used=max(free_bytes, 0), free=free_bytes)


# --------------------------------------------------------------------------- catalog & artifact specs
def test_catalog_contract_shape_and_pinned_specs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(download_trust, "authenticode_verifier_status", lambda: (True, None))
    s = _settings(tmp_path)
    items = artifacts.catalog(s)
    assert [item["artifact_id"] for item in items] == [
        "java-ms-21.0.13.0.2-win-x64",
        "r-4.4.0-win-x64",
        "gcam-china-v8-win-x64",
    ]
    by_id = {item["artifact_id"]: item for item in items}

    java_item = by_id["java-ms-21.0.13.0.2-win-x64"]
    assert java_item["component"] == "java"
    assert java_item["vendor"] == "Microsoft"
    assert java_item["available"] is True
    assert java_item["reason"] is None
    assert java_item["sources"] == ["official"]

    r_item = by_id["r-4.4.0-win-x64"]
    assert r_item["component"] == "r"
    assert r_item["version"] == "4.4.0"
    assert r_item["available"] is True
    assert r_item["sources"] == ["official", "tuna", "ustc"]
    assert r_item["archive_bytes"] == 85_720_856

    gcam_item = by_id["gcam-china-v8-win-x64"]
    assert gcam_item["component"] == "gcam"
    assert gcam_item["version"] == "v8"
    assert gcam_item["available"] is True
    assert gcam_item["sources"] == ["official"]
    assert gcam_item["archive_bytes"] is None
    assert gcam_item["unpacked_bytes_estimate"] == 6_200_000_000
    assert Path(gcam_item["default_target_dir"]).parts[-2:] == ("models", "gcam-china-v8")

    # Verify exact pinned hashes & no Zenodo mirror fallback
    r_full = artifacts.artifact("r-4.4.0-win-x64", s)
    assert r_full["sha256"] == "3de8dc70e0e1019422ba29e046b95e6a3501e0fe1a20150367f94547086ff5d2"
    assert r_full["md5"] == "fa77aac9b7ca57f353a6505187741e91"
    assert r_full["official_url"].startswith("https://")
    assert "zenodo" not in str(artifacts.artifact("gcam-china-v8-win-x64")["mirrors"]).lower()
    assert artifacts.artifact("java-ms-21.0.13.0.2-win-x64")["sha256"] == (
        "c5706a9cf482ef1a0622a86eea5b13d557b07f04554572af061e2d02b58c0f99"
    )
    assert artifacts.artifact("gcam-china-v8-win-x64")["sha256"] == (
        "972a4b195d872664ea42151f985dfaa79f5790111a7c0ffe30943f3fb23ea774"
    )


def test_unknown_artifact_error_compatible_with_http_and_keyerror() -> None:
    with pytest.raises(download_engine.DownloadError) as exc_info:
        artifacts.artifact("gcam-china-v7.1-win-x64")
    exc = exc_info.value
    assert isinstance(exc, KeyError)
    assert exc.status_code == 400
    assert exc.code == "invalid_artifact"
    assert "未识别" in exc.detail


def test_r_catalog_unavailable_when_verifier_unverifiable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        download_trust,
        "authenticode_verifier_status",
        lambda: (False, "签名校验器不可用，请手动安装 R。"),
    )
    s = _settings(tmp_path)
    items = {item["artifact_id"]: item for item in artifacts.catalog(s)}
    assert items["r-4.4.0-win-x64"]["available"] is False
    assert "手动" in items["r-4.4.0-win-x64"]["reason"]
    assert items["java-ms-21.0.13.0.2-win-x64"]["available"] is True
    assert items["gcam-china-v8-win-x64"]["available"] is True

    with pytest.raises(download_engine.DownloadError) as exc_info:
        download_engine.precheck("r-4.4.0-win-x64", s, tmp_path / "r-target")
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "artifact_unverified"


def test_mirror_and_custom_url_policy_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(download_trust, "authenticode_verifier_status", lambda: (True, None))

    # JDK cannot use TUNA/USTC (TUNA hosts Temurin, not Microsoft JDK); GCAM cannot use Zenodo/TUNA
    bad_jdk = _settings(tmp_path, mirrors={"java": ["tuna"], "r": ["tuna"], "gcam": []})
    with pytest.raises(download_engine.DownloadError) as e_jdk:
        download_engine.precheck("java-ms-21.0.13.0.2-win-x64", bad_jdk, tmp_path / "jdk")
    assert e_jdk.value.status_code == 400
    assert e_jdk.value.code == "invalid_input"

    bad_gcam = _settings(tmp_path, mirrors={"java": [], "r": ["tuna"], "gcam": ["zenodo"]})
    with pytest.raises(download_engine.DownloadError) as e_gcam:
        download_engine.precheck("gcam-china-v8-win-x64", bad_gcam, tmp_path / "gcam")
    assert e_gcam.value.status_code == 400
    assert e_gcam.value.code == "invalid_input"

    # Non-HTTPS custom URL rejected
    http_custom = _settings(
        tmp_path,
        strategy="mirror",
        mirrors={"java": ["custom"], "r": ["tuna"], "gcam": []},
        custom_urls={"java": "http://mirror.example/jdk.zip", "r": None, "gcam": None},
    )
    with pytest.raises(download_engine.DownloadError) as e_http:
        download_engine.precheck("java-ms-21.0.13.0.2-win-x64", http_custom, tmp_path / "jdk")
    assert e_http.value.status_code == 400
    assert e_http.value.code == "invalid_input"

    # Embedded creds in custom URL rejected
    cred_custom = _settings(
        tmp_path,
        strategy="mirror",
        mirrors={"java": ["custom"], "r": ["tuna"], "gcam": []},
        custom_urls={"java": "https://user:pass@mirror.example/jdk.zip", "r": None, "gcam": None},
    )
    with pytest.raises(download_engine.DownloadError) as e_cred:
        download_engine.precheck("java-ms-21.0.13.0.2-win-x64", cred_custom, tmp_path / "jdk")
    assert e_cred.value.status_code == 400
    assert e_cred.value.code == "invalid_input"

    # Mirror-only with no mirrors disables catalog item and rejects precheck
    no_mirrors = _settings(tmp_path, strategy="mirror", mirrors={"java": [], "r": ["tuna"], "gcam": []})
    by_id = {item["artifact_id"]: item for item in artifacts.catalog(no_mirrors)}
    assert by_id["java-ms-21.0.13.0.2-win-x64"]["available"] is False
    assert by_id["java-ms-21.0.13.0.2-win-x64"]["sources"] == []
    with pytest.raises(download_engine.DownloadError) as e_nomir:
        download_engine.precheck("java-ms-21.0.13.0.2-win-x64", no_mirrors, tmp_path / "jdk")
    assert e_nomir.value.status_code == 400
    assert e_nomir.value.code == "invalid_input"


# --------------------------------------------------------------------------- Authenticode trust checks
def test_authenticode_signer_strict_matching_rejects_generic_and_substring(tmp_path: Path) -> None:
    sample = tmp_path / "R-4.4.0-win.exe"
    payload = b"R-installer-mock-bytes"
    sample.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    md5 = hashlib.md5(payload).hexdigest()
    spec = {
        "sha256": digest,
        "md5": md5,
        "archive_bytes": len(payload),
        "requires_authenticode": True,
        "expected_signer_rdns": {
            "CN": "Martyn Plummer",
            "O": "Martyn Plummer",
            "S": "West Midlands",
            "C": "GB",
        },
    }

    # Generic valid executable with different publisher must fail
    with pytest.raises(download_engine.DownloadError) as e_other:
        download_trust.verify_archive_trust(
            sample,
            spec,
            inspector=lambda _p: {
                "verifier_available": True,
                "valid": True,
                "status": "valid",
                "subject": "CN=Some Generic Signed Publisher, O=Random Corp, S=Washington, C=US",
            },
        )
    assert e_other.value.code == "artifact_unverified"

    # Substring spoofing ("Not Martyn Plummer") or extra RDN spoofing must fail
    for bad_subject in (
        "CN=Not Martyn Plummer, O=Martyn Plummer, S=West Midlands, C=GB",
        "CN=Martyn Plummer, O=Martyn Plummer, S=West Midlands, C=GB, OU=Malicious",
        "CN=Martyn Plummer, CN=Evil, O=Martyn Plummer, S=West Midlands, C=GB",
    ):
        with pytest.raises(download_engine.DownloadError) as e_sub:
            download_trust.verify_archive_trust(
                sample,
                spec,
                inspector=lambda _p, s=bad_subject: {
                    "verifier_available": True,
                    "valid": True,
                    "status": "valid",
                    "subject": s,
                },
            )
        assert e_sub.value.code == "artifact_unverified"

    # Exact signer match (including reversed RDN order or ST alias) succeeds
    res = download_trust.verify_archive_trust(
        sample,
        spec,
        inspector=lambda _p: {
            "verifier_available": True,
            "valid": True,
            "status": "valid",
            "subject": "C=GB, ST=West Midlands, O=Martyn Plummer, CN=Martyn Plummer",
        },
    )
    assert res["sha256"] == digest
    assert res["authenticode"]["valid"] is True

    # Real Windows Authenticode check against an unsigned temp exe must fail on Windows
    if os.name == "nt":
        real_check = download_trust.verify_authenticode(sample, spec["expected_signer_rdns"])
        assert real_check["verifier_available"] is True
        assert real_check["valid"] is False


# --------------------------------------------------------------------------- proxy & probe_sources
def test_lazy_env_settings_proxy_no_direct_fallback_and_secret_scrubbing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download_trust, "authenticode_verifier_status", lambda: (True, None))
    secret_pw = "UltraSecretPass987!"
    proxy_with_creds = f"http://alice:{secret_pw}@127.0.0.1:1080"

    fake_env_settings = types.ModuleType("backend.app.services.env_settings")
    fake_env_settings.effective_proxy_url = lambda _settings: proxy_with_creds  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "backend.app.services.env_settings", fake_env_settings)

    seen_client_kwargs: list[dict[str, Any]] = []

    def fail_proxy_client_factory(**kwargs: Any):
        seen_client_kwargs.append(kwargs)

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ProxyError(f"proxy failed at {proxy_with_creds} for {request.url}?secret=tok123")

        return httpx.Client(
            transport=httpx.MockTransport(handler),
            trust_env=kwargs["trust_env"],
            follow_redirects=kwargs["follow_redirects"],
            timeout=kwargs["timeout"],
        )

    s = _settings(tmp_path, strategy="official")
    probe = download_engine.probe_sources(
        "java-ms-21.0.13.0.2-win-x64",
        s,
        client_factory=fail_proxy_client_factory,
    )
    assert len(seen_client_kwargs) == 1
    assert seen_client_kwargs[0]["proxy"] == proxy_with_creds
    assert seen_client_kwargs[0]["trust_env"] is False
    assert seen_client_kwargs[0]["follow_redirects"] is False
    assert len(probe["sources"]) == 1
    assert probe["sources"][0]["status"] == "error"
    assert secret_pw not in probe["sources"][0]["message"]
    assert "alice" not in probe["sources"][0]["message"]
    assert "tok123" not in probe["sources"][0]["message"]

    # Confirm obtain does NOT fall back to direct if proxy fails, and logs never leak creds
    job = jobs.Job(id="j-proxy", kind="env_download", title="test")
    with pytest.raises(download_engine.DownloadError) as exc_info:
        download_engine.obtain(
            "java-ms-21.0.13.0.2-win-x64",
            s,
            job,
            tmp_path / "jdk-out",
            client_factory=fail_proxy_client_factory,
            disk_usage_fn=lambda _p: _usage_tuple(50 * 1024**3),
        )
    assert exc_info.value.code == "source_unavailable"
    assert secret_pw not in exc_info.value.detail
    assert all(secret_pw not in line for line in job.logs)
    # Only 1 client instantiation (no direct fallback retry)
    assert len(seen_client_kwargs) == 2


def test_probe_sources_statuses_and_redirect_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(download_trust, "authenticode_verifier_status", lambda: (True, None))
    clock = FakeClock(10.0)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "cran.r-project.org" in url:
            if request.method == "HEAD":
                return httpx.Response(405)
            clock.advance(0.12)
            return httpx.Response(206, content=b"M", headers={"Content-Range": "bytes 0-0/85720856"})
        if "mirrors.tuna.tsinghua.edu.cn" in url:
            clock.advance(3.2)
            return httpx.Response(200)
        if "mirrors.ustc.edu.cn" in url:
            raise httpx.ConnectTimeout("timed out")
        if "custom.mirror.example" in url:
            return httpx.Response(302, headers={"Location": "http://insecure.example/R-4.4.0-win.exe"})
        return httpx.Response(404)

    s = _settings(
        tmp_path,
        strategy="auto",
        mirrors={"java": [], "r": ["tuna", "ustc", "custom"], "gcam": []},
        custom_urls={"java": None, "r": "https://custom.mirror.example/R-4.4.0-win.exe", "gcam": None},
    )
    res = download_engine.probe_sources(
        "r-4.4.0-win-x64",
        s,
        transport=httpx.MockTransport(handler),
        clock=clock,
        slow_threshold_ms=2500,
    )
    by_id = {item["id"]: item for item in res["sources"]}
    assert by_id["official"]["status"] == "ok"
    assert by_id["official"]["latency_ms"] == 120
    assert by_id["tuna"]["status"] == "slow"
    assert by_id["tuna"]["latency_ms"] == 3200
    assert by_id["ustc"]["status"] == "timeout"
    assert by_id["ustc"]["latency_ms"] is None
    assert by_id["custom"]["status"] == "error"
    assert "HTTPS" in by_id["custom"]["message"]


# --------------------------------------------------------------------------- precheck & disk checks
def test_precheck_target_validation_and_disk_space(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(download_trust, "authenticode_verifier_status", lambda: (True, None))
    s = _settings(tmp_path)

    # Non-empty target rejected with 409 target_not_empty
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "existing.txt").write_text("keep me", encoding="utf-8")
    with pytest.raises(download_engine.DownloadError) as e_occ:
        download_engine.precheck("java-ms-21.0.13.0.2-win-x64", s, occupied)
    assert e_occ.value.status_code == 409
    assert e_occ.value.code == "target_not_empty"

    # Empty existing directory allowed
    empty_dir = tmp_path / "empty-dir"
    empty_dir.mkdir()
    ok = download_engine.precheck(
        "java-ms-21.0.13.0.2-win-x64",
        s,
        empty_dir,
        disk_usage_fn=lambda _p: _usage_tuple(10 * 1024**3),
    )
    assert ok["target_dir"] == str(empty_dir.resolve())

    # Invalid targets: empty, relative, drive root, reserved device name, trailing dot, too long
    bad_targets = [
        "",
        "relative/path",
        "C:\\",
        str(tmp_path / "CON"),
        str(tmp_path / "aux.dir"),
        str(tmp_path / "bad_space "),
        str(tmp_path / "bad_dot."),
        str(tmp_path / ("x" * 210)),
    ]
    for bad in bad_targets:
        with pytest.raises(download_engine.DownloadError) as e_bad:
            download_engine.precheck(
                "java-ms-21.0.13.0.2-win-x64",
                s,
                bad,
                disk_usage_fn=lambda _p: _usage_tuple(10 * 1024**3),
            )
        assert e_bad.value.status_code == 400
        assert e_bad.value.code == "invalid_target", (bad, e_bad.value)

    # Disk space check: same volume combines archive + unpacked
    # Java estimate: 205_000_000 + 420_000_000 = 625_000_000 (+2% margin)
    same_vol_target = tmp_path / "java-same"
    with pytest.raises(download_engine.DownloadError) as e_space_same:
        download_engine.precheck(
            "java-ms-21.0.13.0.2-win-x64",
            s,
            same_vol_target,
            disk_usage_fn=lambda _p: _usage_tuple(500_000_000),  # enough for unpacked alone, NOT combined!
        )
    assert e_space_same.value.status_code == 507
    assert e_space_same.value.code == "insufficient_space"

    # Separate volumes: cache volume vs target volume checked independently
    monkeypatch.setattr(download_archive, "same_volume", lambda _a, _b: False)
    cache_root = Path(s.data_dir) / "cache" / "downloads"
    with pytest.raises(download_engine.DownloadError) as e_space_split:
        download_engine.precheck(
            "java-ms-21.0.13.0.2-win-x64",
            s,
            same_vol_target,
            disk_usage_fn=lambda p: _usage_tuple(
                150_000_000 if str(cache_root) in str(p) else 2_000_000_000
            ),
        )
    assert e_space_split.value.status_code == 507
    assert e_space_split.value.code == "insufficient_space"


# --------------------------------------------------------------------------- obtain transport & fallback
def test_obtain_auto_fallback_on_timeout_stall_and_slow_without_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download_trust, "authenticode_verifier_status", lambda: (True, None))
    payload = b"R-installer-valid-fixture-bytes" * 2000
    sha = hashlib.sha256(payload).hexdigest()
    md5 = hashlib.md5(payload).hexdigest()
    _patch_artifact(
        monkeypatch,
        "r-4.4.0-win-x64",
        sha256=sha,
        md5=md5,
        archive_bytes=len(payload),
        archive_bytes_estimate=len(payload),
        unpacked_bytes_estimate=len(payload) * 2,
    )

    clock = FakeClock(1000.0)
    seen_requests: list[tuple[str, str | None]] = []

    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            yield payload[:512]
            clock.advance(6.0)
            yield payload[512:1024]
            clock.advance(6.0)
            yield payload[1024:1536]
            clock.advance(6.0)
            yield payload[1536:2048]

    class StallStream(httpx.SyncByteStream):
        def __iter__(self):
            yield payload[:512]
            clock.advance(25.0)
            yield payload[512:1024]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_requests.append((url, request.headers.get("range")))
        if "cran.r-project.org" in url:
            raise httpx.ConnectTimeout("official timeout")
        if "mirrors.tuna.tsinghua.edu.cn" in url:
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(payload))},
                stream=SlowStream(),
            )
        if "mirrors.ustc.edu.cn" in url:
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(payload))},
                stream=StallStream(),
            )
        if request.url.host == "custom.example":
            return httpx.Response(302, headers={"Location": "https://cdn.custom.example/R-4.4.0-win.exe?token=hidden"})
        if request.url.host == "cdn.custom.example":
            clock.advance(0.1)
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(payload))},
                content=payload,
            )
        return httpx.Response(404)

    s = _settings(
        tmp_path,
        strategy="auto",
        mirrors={"java": [], "r": ["tuna", "ustc", "custom"], "gcam": []},
        custom_urls={"java": None, "r": "https://custom.example/r.exe?key=secret", "gcam": None},
    )
    job = jobs.Job(id="j-auto", kind="env_download", title="下载 R")
    cache_archive = download_engine.obtain(
        "r-4.4.0-win-x64",
        s,
        job,
        tmp_path / "r-install",
        transport=httpx.MockTransport(handler),
        clock=clock,
        authenticode_inspector=lambda _p: {
            "verifier_available": True,
            "valid": True,
            "status": "valid",
            "subject": "CN=Martyn Plummer, O=Martyn Plummer, S=West Midlands, C=GB",
        },
        disk_usage_fn=lambda _p: _usage_tuple(5 * 1024**3),
        slow_window_seconds=15.0,
        slow_min_bps=32 * 1024,
        stall_timeout_seconds=20.0,
    )

    assert cache_archive.is_file()
    assert cache_archive.read_bytes() == payload
    # Every attempt started cleanly from byte 0 (no Range resume) and left no .part files
    assert all(rng is None for _, rng in seen_requests)
    assert [url.split("/")[2] for url, _ in seen_requests] == [
        "cran.r-project.org",
        "mirrors.tuna.tsinghua.edu.cn",
        "mirrors.ustc.edu.cn",
        "custom.example",
        "cdn.custom.example",
    ]
    assert not list(cache_archive.parent.glob("*.part"))
    assert job.download["component"] == "r"
    assert job.download["source_id"] == "custom"
    assert job.download["bytes_received"] == len(payload)
    assert job.download["bytes_total"] == len(payload)
    assert all("token=hidden" not in line and "key=secret" not in line for line in job.logs)

    # Second obtain must hit cache with ZERO HTTP calls
    calls_before = len(seen_requests)
    job2 = jobs.Job(id="j-cache", kind="env_download", title="下载 R")
    cached_again = download_engine.obtain(
        "r-4.4.0-win-x64",
        s,
        job2,
        tmp_path / "r-install-2",
        transport=httpx.MockTransport(handler),
        authenticode_inspector=lambda _p: {
            "verifier_available": True,
            "valid": True,
            "status": "valid",
            "subject": "CN=Martyn Plummer, O=Martyn Plummer, S=West Midlands, C=GB",
        },
        disk_usage_fn=lambda _p: _usage_tuple(5 * 1024**3),
    )
    assert cached_again == cache_archive
    assert len(seen_requests) == calls_before


def test_obtain_official_only_and_mirror_only_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download_trust, "authenticode_verifier_status", lambda: (True, None))
    payload = b"R-official-mirror-order" * 100
    _patch_artifact(
        monkeypatch,
        "r-4.4.0-win-x64",
        sha256=hashlib.sha256(payload).hexdigest(),
        md5=hashlib.md5(payload).hexdigest(),
        archive_bytes=len(payload),
        archive_bytes_estimate=len(payload),
        unpacked_bytes_estimate=len(payload),
    )

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "cran.r-project.org":
            return httpx.Response(503)
        if request.url.host == "mirrors.ustc.edu.cn":
            return httpx.Response(200, headers={"Content-Length": str(len(payload))}, content=payload)
        return httpx.Response(500)

    # official-only refuses to fall back to mirrors
    s_off = _settings(tmp_path, strategy="official", mirrors={"java": [], "r": ["ustc", "tuna"], "gcam": []})
    job1 = jobs.Job(id="j-off", kind="env_download", title="test")
    with pytest.raises(download_engine.DownloadError) as exc:
        download_engine.obtain(
            "r-4.4.0-win-x64",
            s_off,
            job1,
            tmp_path / "r1",
            transport=httpx.MockTransport(handler),
            disk_usage_fn=lambda _p: _usage_tuple(10**9),
        )
    assert exc.value.code == "source_unavailable"
    assert calls == ["cran.r-project.org"]

    # mirror-only skips official and follows configured order (ustc before tuna)
    calls.clear()
    s_mir = _settings(tmp_path, strategy="mirror", mirrors={"java": [], "r": ["ustc", "tuna"], "gcam": []})
    job2 = jobs.Job(id="j-mir", kind="env_download", title="test")
    out = download_engine.obtain(
        "r-4.4.0-win-x64",
        s_mir,
        job2,
        tmp_path / "r2",
        transport=httpx.MockTransport(handler),
        authenticode_inspector=lambda _p: {
            "verifier_available": True,
            "valid": True,
            "status": "valid",
            "subject": "CN=Martyn Plummer, O=Martyn Plummer, S=West Midlands, C=GB",
        },
        disk_usage_fn=lambda _p: _usage_tuple(10**9),
    )
    assert out.is_file()
    assert calls == ["mirrors.ustc.edu.cn"]


def test_obtain_checksum_mismatch_cancellation_part_cleanup_and_concurrency_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download_trust, "authenticode_verifier_status", lambda: (True, None))
    good_zip = _make_zip_bytes(_valid_java_entries())
    _patch_artifact(
        monkeypatch,
        "java-ms-21.0.13.0.2-win-x64",
        sha256=hashlib.sha256(good_zip).hexdigest(),
        archive_bytes=None,
        archive_bytes_estimate=len(good_zip),
        unpacked_bytes_estimate=len(good_zip) * 2,
    )

    # Checksum mismatch fails cleanly and deletes .part
    s = _settings(tmp_path, strategy="official")
    job_bad = jobs.Job(id="j-badhash", kind="env_download", title="test")
    with pytest.raises(download_engine.DownloadError) as e_hash:
        download_engine.obtain(
            "java-ms-21.0.13.0.2-win-x64",
            s,
            job_bad,
            tmp_path / "jdk-bad",
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=b"tampered-bytes")),
            disk_usage_fn=lambda _p: _usage_tuple(10**9),
        )
    assert e_hash.value.code == "checksum_mismatch"
    assert job_bad.download["error_code"] == "checksum_mismatch"
    cache_dir = Path(s.data_dir) / "cache" / "downloads"
    assert not list(cache_dir.glob("*.part"))
    assert not (cache_dir / "microsoft-jdk-21.0.13.0.2-windows-x64.zip").exists()

    # Cancellation during streaming + .part cleanup failure emits sanitized warning
    job_cancel = jobs.Job(id="j-cancel", kind="env_download", title="test")

    class CancelDuringStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"partial-"
            job_cancel.cancel_requested = True
            yield b"more"

    real_unlink = os.unlink

    def failing_part_unlink(path: Any, *args: Any, **kwargs: Any) -> None:
        if str(path).endswith(".part"):
            raise PermissionError("locked")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", failing_part_unlink)
    with pytest.raises(JobCancelled):
        download_engine.obtain(
            "java-ms-21.0.13.0.2-win-x64",
            s,
            job_cancel,
            tmp_path / "jdk-cancel",
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, stream=CancelDuringStream())),
            disk_usage_fn=lambda _p: _usage_tuple(10**9),
        )
    assert job_cancel.download["error_code"] == "cancelled"
    assert job_cancel.download["cleanup_warnings"]
    assert any(".part" in w for w in job_cancel.download["cleanup_warnings"])
    monkeypatch.setattr(os, "unlink", real_unlink)
    for leftover in cache_dir.glob("*.part"):
        leftover.unlink(missing_ok=True)

    # Per-artifact concurrency guard
    entered = threading.Event()
    release = threading.Event()

    class BlockingStream(httpx.SyncByteStream):
        def __iter__(self):
            entered.set()
            release.wait(timeout=5)
            yield good_zip

    results: list[Any] = []

    def worker() -> None:
        j = jobs.Job(id="j-first", kind="env_download", title="test")
        results.append(
            download_engine.obtain(
                "java-ms-21.0.13.0.2-win-x64",
                s,
                j,
                tmp_path / "jdk-first",
                transport=httpx.MockTransport(lambda _req: httpx.Response(200, stream=BlockingStream())),
                disk_usage_fn=lambda _p: _usage_tuple(10**9),
            )
        )

    t = threading.Thread(target=worker)
    t.start()
    try:
        assert entered.wait(timeout=3)
        job_second = jobs.Job(id="j-second", kind="env_download", title="test")
        with pytest.raises(download_engine.DownloadError) as e_busy:
            download_engine.obtain(
                "java-ms-21.0.13.0.2-win-x64",
                s,
                job_second,
                tmp_path / "jdk-second",
                disk_usage_fn=lambda _p: _usage_tuple(10**9),
            )
        assert e_busy.value.status_code == 409
        assert e_busy.value.code == "busy"
    finally:
        release.set()
        t.join(timeout=5)
    assert results and results[0].is_file()


# --------------------------------------------------------------------------- safe ZIP extraction
def test_extract_atomic_collapses_vendor_dir_and_validates_layouts(tmp_path: Path) -> None:
    # GCAM wrapped in vendor dir + Unicode docs -> collapsed at target_dir
    gcam_zip = tmp_path / "gcam.zip"
    gcam_zip.write_bytes(_make_zip_bytes(_valid_gcam_entries("gcam-china-v8-Windows-Release/")))
    gcam_target = tmp_path / "models" / "gcam-v8"
    job_gcam = jobs.Job(id="j-gcam", kind="env_download", title="extract gcam")
    out_gcam = download_engine.extract_atomic(gcam_zip, gcam_target, "gcam", job_gcam)
    assert out_gcam == gcam_target.resolve()
    assert (gcam_target / "exe" / "gcam.exe").is_file()
    assert (gcam_target / "input" / "gcamdata" / "xml" / "modeltime.xml").is_file()
    assert (gcam_target / "output" / "modelinterface" / "ModelInterface.jar").is_file()
    assert (gcam_target / "docs" / "模型使用说明.txt").read_text(encoding="utf-8") == "中文说明内容"
    assert not (gcam_target / "gcam-china-v8-Windows-Release").exists()

    # Java JDK8 wrapped layout extracted into pre-created empty directory
    java_zip = tmp_path / "jdk.zip"
    java_zip.write_bytes(_make_zip_bytes(_valid_java_entries("jdk-8u401/", jdk8=True)))
    java_target = tmp_path / "empty-jdk"
    java_target.mkdir()
    out_java = download_engine.extract_atomic(java_zip, java_target, "java", None)
    assert out_java == java_target.resolve()
    assert (java_target / "bin" / "java.exe").is_file()
    assert (java_target / "jre" / "bin" / "server" / "jvm.dll").is_file()


@pytest.mark.parametrize(
    "bad_entries,expected_code",
    [
        ([("../../evil.txt", b"x", None), *_valid_java_entries("")], "unsafe_archive"),
        ([("/abs/evil.txt", b"x", None), *_valid_java_entries("")], "unsafe_archive"),
        ([("C:/evil.txt", b"x", None), *_valid_java_entries("")], "unsafe_archive"),
        ([("bin\\..\\evil.txt", b"x", None), *_valid_java_entries("")], "unsafe_archive"),
        ([("bin/java.exe:ads", b"x", None), *_valid_java_entries("")], "unsafe_archive"),
        ([("docs/con.txt", b"x", None), *_valid_java_entries("")], "unsafe_archive"),
        ([("docs/NUL", b"x", None), *_valid_java_entries("")], "unsafe_archive"),
        ([("docs/com\u00b2.txt", b"x", None), *_valid_java_entries("")], "unsafe_archive"),
        ([("docs/trailing_dot.", b"x", None), *_valid_java_entries("")], "unsafe_archive"),
        ([("docs/trailing_space ", b"x", None), *_valid_java_entries("")], "unsafe_archive"),
        ([("docs/Case.txt", b"a", None), ("docs/case.txt", b"b", None), *_valid_java_entries("")], "unsafe_archive"),
        (
            [("docs/link", b"../target", {"external_attr": (stat.S_IFLNK | 0o777) << 16}), *_valid_java_entries("")],
            "unsafe_archive",
        ),
        (
            [("docs/reparse", b"x", {"external_attr": 0x0400}), *_valid_java_entries("")],
            "unsafe_archive",
        ),
        (
            [("docs/\u202eevil.txt", b"x", None), *_valid_java_entries("")],
            "unsafe_archive",
        ),
    ],
)
def test_extract_atomic_rejects_unsafe_zip_paths_and_links(
    tmp_path: Path, bad_entries: list[tuple[str, bytes, dict[str, Any] | None]], expected_code: str
) -> None:
    archive = tmp_path / "bad.zip"
    archive.write_bytes(_make_zip_bytes(bad_entries))
    target = tmp_path / "target-safe"
    with pytest.raises(download_engine.DownloadError) as exc:
        download_engine.extract_atomic(archive, target, "java", None)
    assert exc.value.code == expected_code
    assert not target.exists()
    assert not list(tmp_path.glob(".stage-*"))


def test_extract_atomic_rejects_max_path_unicode_zip_bomb_layout_and_preserves_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # MAX_PATH check with long Unicode member
    long_name = "说明目录/" + ("长文件名" * 40) + ".txt"
    long_zip = tmp_path / "long.zip"
    long_zip.write_bytes(_make_zip_bytes([(long_name, b"ok", None), *_valid_java_entries("")]))
    with pytest.raises(download_engine.DownloadError) as e_long:
        download_engine.extract_atomic(long_zip, tmp_path / "short-target", "java", None)
    assert e_long.value.code == "unsafe_archive"

    # Zip bomb (compression ratio / total cap)
    bomb_zip = tmp_path / "bomb.zip"
    bomb_data = b"\x00" * (25 * 1024 * 1024)
    bomb_zip.write_bytes(_make_zip_bytes([("big.bin", bomb_data, None), *_valid_java_entries("")]))
    with pytest.raises(download_engine.DownloadError) as e_bomb:
        download_engine.extract_atomic(bomb_zip, tmp_path / "bomb-target", "java", None)
    assert e_bomb.value.code == "unsafe_archive"

    # Forged info.file_size / disk space limit during actual expansion
    ok_zip = tmp_path / "ok_gcam.zip"
    ok_zip.write_bytes(_make_zip_bytes(_valid_gcam_entries()))
    with pytest.raises(download_engine.DownloadError) as e_disk:
        download_engine.extract_atomic(
            ok_zip,
            tmp_path / "gcam-tight",
            "gcam",
            None,
            disk_usage_fn=lambda _p: _usage_tuple(5),
        )
    assert e_disk.value.status_code == 507
    assert e_disk.value.code == "insufficient_space"

    # Invalid GCAM layout (e.g. Zenodo source archive missing gcam.exe/baseline xml/ModelInterface.jar)
    source_like = tmp_path / "zenodo-src.zip"
    source_like.write_bytes(
        _make_zip_bytes(
            [
                ("umd-cgs-gcam-china-v8/exe/source/main.cpp", b"int main(){}", None),
                ("umd-cgs-gcam-china-v8/input/gcamdata/xml/README.txt", b"no xml here", None),
            ]
        )
    )
    with pytest.raises(download_engine.DownloadError) as e_layout:
        download_engine.extract_atomic(source_like, tmp_path / "gcam-src", "gcam", None)
    assert e_layout.value.code == "invalid_component"
    assert not (tmp_path / "gcam-src").exists()

    # Preserves existing non-empty installation untouched
    existing = tmp_path / "existing-gcam"
    (existing / "exe").mkdir(parents=True)
    (existing / "exe" / "gcam.exe").write_bytes(b"original-installation")
    with pytest.raises(download_engine.DownloadError) as e_preserve:
        download_engine.extract_atomic(ok_zip, existing, "gcam", None)
    assert e_preserve.value.status_code == 409
    assert e_preserve.value.code == "target_not_empty"
    assert (existing / "exe" / "gcam.exe").read_bytes() == b"original-installation"

    # Reparse point target rejected cleanly
    reparse_target = tmp_path / "reparse-target"
    reparse_target.mkdir()
    monkeypatch.setattr(
        download_archive,
        "is_reparse_point",
        lambda p: os.path.normcase(str(p)) == os.path.normcase(str(reparse_target)),
    )
    with pytest.raises(download_engine.DownloadError) as e_rep:
        download_engine.extract_atomic(ok_zip, reparse_target, "gcam", None)
    assert e_rep.value.code == "invalid_target"


def test_extract_atomic_forged_header_and_cancellation_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Forged central-directory file_size smaller than actual stream expansion
    forged_zip = tmp_path / "forged.zip"
    forged_zip.write_bytes(_make_zip_bytes([("docs/readme.txt", b"A" * 5000, None), *_valid_java_entries("")]))

    real_open = zipfile.ZipFile.open

    def forged_zip_open(self, name, *args, **kwargs):
        if isinstance(name, zipfile.ZipInfo) and name.filename == "docs/readme.txt":
            name.file_size = 10  # forged smaller declared size
        return real_open(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", forged_zip_open)
    with pytest.raises(download_engine.DownloadError) as e_forged:
        download_engine.extract_atomic(forged_zip, tmp_path / "forged-target", "java", None)
    assert e_forged.value.code == "unsafe_archive"
    assert not (tmp_path / "forged-target").exists()
    assert not list(tmp_path.glob(".stage-*"))
    monkeypatch.undo()

    # Cancellation during extraction cleans up staging and preserves target_dir
    ok_zip = tmp_path / "ok_extract_cancel.zip"
    ok_zip.write_bytes(_make_zip_bytes(_valid_gcam_entries()))
    cancel_job = jobs.Job(id="j-ex-cancel", kind="env_download", title="cancel extract")
    orig_validate = download_archive._validate_component_layout

    def cancel_during_layout(root: Path, component: str) -> None:
        cancel_job.cancel_requested = True
        return orig_validate(root, component)

    # Cancel happens before promotion check inside extract_zip_atomic
    monkeypatch.setattr(download_archive, "_validate_component_layout", cancel_during_layout)
    target = tmp_path / "gcam-cancelled"
    with pytest.raises(JobCancelled):
        download_engine.extract_atomic(ok_zip, target, "gcam", cancel_job)
    assert not target.exists()
    assert not list(tmp_path.glob(".stage-*"))


def test_obtain_brief_slow_dip_recovers_and_authenticode_mismatch_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download_trust, "authenticode_verifier_status", lambda: (True, None))
    payload = b"R-dip-and-recover-payload-" * 5000  # ~130 KB
    _patch_artifact(
        monkeypatch,
        "r-4.4.0-win-x64",
        sha256=hashlib.sha256(payload).hexdigest(),
        md5=hashlib.md5(payload).hexdigest(),
        archive_bytes=len(payload),
        archive_bytes_estimate=len(payload),
        unpacked_bytes_estimate=len(payload),
    )

    clock = FakeClock(100.0)
    calls: list[str] = []

    class DipThenFastStream(httpx.SyncByteStream):
        def __iter__(self):
            yield payload[:1024]
            clock.advance(4.0)  # brief slow pause (< 15s)
            yield payload[1024:]  # fast burst brings window avg >> 32 KB/s

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(payload))},
            stream=DipThenFastStream(),
        )

    s = _settings(tmp_path, strategy="auto", mirrors={"java": [], "r": ["tuna"], "gcam": []})
    job1 = jobs.Job(id="j-dip", kind="env_download", title="dip")
    # First test wrong Authenticode signer from official must fail immediately (not fallback to mirror!)
    with pytest.raises(download_engine.DownloadError) as e_auth:
        download_engine.obtain(
            "r-4.4.0-win-x64",
            s,
            job1,
            tmp_path / "r-bad-sig",
            transport=httpx.MockTransport(handler),
            clock=clock,
            authenticode_inspector=lambda _p: {
                "verifier_available": True,
                "valid": True,
                "status": "valid",
                "subject": "CN=Wrong Publisher, O=Wrong Org, S=West Midlands, C=GB",
            },
            disk_usage_fn=lambda _p: _usage_tuple(10**9),
        )
    assert e_auth.value.status_code == 409
    assert e_auth.value.code == "artifact_unverified"
    assert calls == ["cran.r-project.org"]

    row = next(item for item in artifacts.catalog(s) if item["component"] == "r")
    assert row["available"] is False and "签名" in row["reason"]
    assert not list(tmp_path.rglob("*.part"))

    # Simulate a restart after repairing Windows trust. A brief dip should not trigger a switch.
    monkeypatch.setattr(artifacts, "_r_signature_failure", None)
    calls.clear()
    job2 = jobs.Job(id="j-ok-dip", kind="env_download", title="dip ok")
    out = download_engine.obtain(
        "r-4.4.0-win-x64",
        s,
        job2,
        tmp_path / "r-ok-dip",
        transport=httpx.MockTransport(handler),
        clock=FakeClock(200.0),
        authenticode_inspector=lambda _p: {
            "verifier_available": True,
            "valid": True,
            "status": "valid",
            "subject": "CN=Martyn Plummer, O=Martyn Plummer, S=West Midlands, C=GB",
        },
        disk_usage_fn=lambda _p: _usage_tuple(10**9),
    )
    assert out.is_file()
    assert calls == ["cran.r-project.org"]


def test_precheck_default_target_and_cache_overlap_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download_trust, "authenticode_verifier_status", lambda: (True, None))
    short_home = tmp_path / "home"
    short_home.mkdir()
    monkeypatch.setattr(config, "HOME", short_home)
    cache_dir = tmp_path / "cache"
    s = _settings(tmp_path, cache_dir=cache_dir)

    # target_dir=None resolves to default_target_dir
    info = download_engine.precheck(
        "gcam-china-v8-win-x64",
        s,
        None,
        disk_usage_fn=lambda _p: _usage_tuple(50 * 1024**3),
    )
    assert info["target_dir"] == str((short_home / "models" / "gcam-china-v8").resolve())

    # Literal backslash in ZipInfo filename (e.g. non-Windows zip) is also rejected
    literal_bs_zip = tmp_path / "literal_bs.zip"
    literal_bs_zip.write_bytes(_make_zip_bytes(_valid_java_entries("")))
    real_infolist = zipfile.ZipFile.infolist

    def patched_infolist(self):
        items = real_infolist(self)
        if items:
            items[0].filename = "bin\\evil.txt"
        return items

    monkeypatch.setattr(zipfile.ZipFile, "infolist", patched_infolist)
    with pytest.raises(download_engine.DownloadError) as e_bs:
        download_engine.extract_atomic(literal_bs_zip, tmp_path / "bs-target", "java", None)
    assert e_bs.value.code == "unsafe_archive"
    monkeypatch.undo()

    fake_r = tmp_path / "R-4.4.0-win.exe"
    fake_r.write_bytes(b"r-exe")
    with pytest.raises(download_engine.DownloadError) as e_ver:
        download_engine.verify_authenticode(
            fake_r,
            artifact_id="r-4.4.0-win-x64",
            inspector=lambda _p: {"verifier_available": True, "valid": True, "subject": "CN=Wrong"},
        )
    assert e_ver.value.code == "artifact_unverified"
    ok_ver = download_engine.verify_authenticode(
        fake_r,
        artifact_id="r-4.4.0-win-x64",
        inspector=lambda _p: {
            "verifier_available": True,
            "valid": True,
            "subject": "CN=Martyn Plummer, O=Martyn Plummer, S=West Midlands, C=GB",
        },
    )
    assert ok_ver is not None and ok_ver["valid"] is True

    # Overlapping cache_dir and target_dir rejected
    with pytest.raises(download_engine.DownloadError) as e_overlap:
        download_engine.precheck(
            "java-ms-21.0.13.0.2-win-x64",
            s,
            cache_dir / "nested-target",
            disk_usage_fn=lambda _p: _usage_tuple(50 * 1024**3),
        )
    assert e_overlap.value.status_code == 400
    assert e_overlap.value.code == "invalid_target"


@pytest.mark.skipif(os.name != "nt", reason="CurrentUser DPAPI is Windows-only")
def test_proxy_dpapi_composition_and_corruption_fail_closed(tmp_path, monkeypatch):
    from backend.app.services import local_secrets

    monkeypatch.setattr(local_secrets, "_bootstrap_dir", lambda: tmp_path)
    endpoint = "http://127.0.0.1:1080"
    monkeypatch.setattr(config.SETTINGS, "download_proxy", endpoint)
    credentials = "fixture%40user:fake%3Apass"
    settings = _settings(tmp_path, proxy=endpoint)
    assert download_engine.effective_proxy_url(settings) == endpoint
    local_secrets.set_proxy_secret(credentials)
    slot = local_secrets._slot_path("proxy_secret")
    assert credentials not in slot.read_text(encoding="utf-8")
    assert download_engine.effective_proxy_url(settings) == f"http://{credentials}@127.0.0.1:1080"
    other_endpoint = "http://127.0.0.1:18080"
    assert download_engine.effective_proxy_url(_settings(tmp_path, proxy=other_endpoint)) == other_endpoint
    info = download_engine.precheck("java-ms-21.0.13.0.2-win-x64", settings, tmp_path / "java",
                                    disk_usage_fn=lambda _: _usage_tuple(10**9))
    assert info["proxy_configured"] is True and credentials not in str(info)

    slot.write_text("invalid test ciphertext envelope", encoding="utf-8")
    calls = []
    transport = httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(500))
    for action in (
        lambda: download_engine.precheck("java-ms-21.0.13.0.2-win-x64", settings, tmp_path / "java"),
        lambda: download_engine.probe_sources("java-ms-21.0.13.0.2-win-x64", settings, transport=transport),
        lambda: download_engine.obtain("java-ms-21.0.13.0.2-win-x64", settings, None, tmp_path / "java", transport=transport),
    ):
        with pytest.raises(download_engine.DownloadError) as exc:
            action()
        assert (exc.value.status_code, exc.value.code) == (503, "secret_store_unavailable")
        assert credentials not in str(exc.value)
    assert not calls


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("same_disk", [False, True])
def test_zip_expansion_budget_uses_actual_bytes(tmp_path, monkeypatch, cached, same_disk):
    artifact_id = "java-ms-21.0.13.0.2-win-x64"
    extra = ("docs/padding.dat", b"a" * 256_000, None)
    payload = _make_zip_bytes(_valid_java_entries("") + [extra])
    cache = tmp_path / "cache"
    target = tmp_path / "java"
    info = _patch_artifact(monkeypatch, artifact_id, sha256=hashlib.sha256(payload).hexdigest(),
                           archive_bytes=len(payload), unpacked_bytes_estimate=1024)
    monkeypatch.setattr(download_archive, "same_volume", lambda *_: same_disk)
    settings = _settings(tmp_path, cache_dir=cache, strategy="official")
    archive = cache / info["filename"]
    if cached:
        cache.mkdir()
        archive.write_bytes(payload)
    calls = []
    transport = httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(200, content=payload))

    def disk_usage(path):
        return _usage_tuple(128_000 if same_disk or Path(path) == target else 10**9)

    with pytest.raises(download_engine.DownloadError) as exc:
        if cached:
            download_engine.precheck(artifact_id, settings, target, disk_usage_fn=disk_usage)
        else:
            download_engine.obtain(artifact_id, settings, None, target, transport=transport, disk_usage_fn=disk_usage)
    assert (exc.value.status_code, exc.value.code) == (507, "insufficient_space")
    assert len(calls) == int(not cached)
    assert archive.exists() is cached
    assert not target.exists() and not list(cache.glob("*.part"))


def test_unadvertised_transfer_over_limit_restarts_on_matching_mirror(tmp_path, monkeypatch):
    artifact_id = "java-ms-21.0.13.0.2-win-x64"
    payload = _make_zip_bytes(_valid_java_entries(""))
    _patch_artifact(monkeypatch, artifact_id, sha256=hashlib.sha256(payload).hexdigest(),
                    archive_bytes=None, archive_bytes_estimate=len(payload), unpacked_bytes_estimate=1024)
    monkeypatch.setattr(download_engine, "MAX_ARCHIVE_CONTENT_LENGTH", len(payload) + 1)
    settings = _settings(tmp_path, mirrors={"java": ["custom"]},
                         custom_urls={"java": "https://mirror.example/jdk.zip"})
    calls = []

    class OversizedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"x" * (len(payload) + 2)
            pytest.fail("oversized response was still being consumed")

    def handler(request):
        calls.append((request.url.host, request.headers.get("range")))
        if request.url.host == "aka.ms":
            return httpx.Response(200, stream=OversizedStream())
        return httpx.Response(200, content=payload)

    cached = download_engine.obtain(artifact_id, settings, None, tmp_path / "java", transport=httpx.MockTransport(handler))
    assert cached.read_bytes() == payload
    assert calls == [("aka.ms", None), ("mirror.example", None)]
    assert not list(cached.parent.glob("*.part"))


@pytest.mark.parametrize("baseline", [b"<scenario/>", b"<modeltime>", None])
def test_gcam_requires_effective_modeltime(tmp_path, baseline):
    archive = tmp_path / "gcam.zip"
    entries = [entry for entry in _valid_gcam_entries("") if not entry[0].endswith("modeltime.xml")]
    entries.append(("input/gcamdata/xml/other.xml", b"<modeltime/>", None))
    if baseline is not None:
        entries.append(("input/gcamdata/xml/modeltime.xml", baseline, None))
    archive.write_bytes(_make_zip_bytes(entries))
    target = tmp_path / "gcam"
    with pytest.raises(download_engine.DownloadError) as exc:
        download_engine.extract_atomic(archive, target, "gcam")
    assert exc.value.code == "invalid_component"
    assert not target.exists() and not list(tmp_path.glob(".stage-*"))


def test_atomic_promotion_preserves_target_that_becomes_active(tmp_path, monkeypatch):
    archive = tmp_path / "jdk.zip"
    archive.write_bytes(_make_zip_bytes(_valid_java_entries("")))
    target = tmp_path / "active-jdk"
    original = download_archive._validate_component_layout

    def populate_target(root, component):
        original(root, component)
        target.mkdir()
        (target / "active-runtime").write_bytes(b"keep")

    monkeypatch.setattr(download_archive, "_validate_component_layout", populate_target)
    with pytest.raises(download_engine.DownloadError) as exc:
        download_engine.extract_atomic(archive, target, "java")
    assert exc.value.code == "target_not_empty"
    assert (target / "active-runtime").read_bytes() == b"keep"
    assert not list(tmp_path.glob(".stage-*"))


def test_cache_hard_link_to_active_file_is_never_reused_or_replaced(tmp_path):
    artifact_id = "java-ms-21.0.13.0.2-win-x64"
    cache = tmp_path / "cache"
    cache.mkdir()
    active = tmp_path / "tool-archive.zip"
    active.write_bytes(b"keep")
    archive = cache / artifacts.artifact(artifact_id)["filename"]
    os.link(active, archive)
    settings = _settings(tmp_path, cache_dir=cache)
    with pytest.raises(download_engine.DownloadError) as exc:
        download_engine.obtain(artifact_id, settings, None, tmp_path / "java",
                               transport=httpx.MockTransport(lambda _: pytest.fail("unexpected HTTP")))
    assert exc.value.code == "unsafe_archive"
    assert active.read_bytes() == archive.read_bytes() == b"keep"
    assert active.samefile(archive)


def test_corrupt_cache_is_reverified_before_atomic_replacement(tmp_path, monkeypatch):
    artifact_id = "java-ms-21.0.13.0.2-win-x64"
    payload = _make_zip_bytes(_valid_java_entries(""))
    info = _patch_artifact(monkeypatch, artifact_id, sha256=hashlib.sha256(payload).hexdigest(),
                           archive_bytes=len(payload), unpacked_bytes_estimate=1024)
    cache = tmp_path / "cache"
    cache.mkdir()
    archive = cache / info["filename"]
    invalid = b"x" * len(payload)
    archive.write_bytes(invalid)
    settings = _settings(tmp_path, cache_dir=cache, strategy="official")
    target = tmp_path / "java"
    assert download_engine.precheck(artifact_id, settings, target)["cache_hit"] is False

    def mock_transport(request):
        assert request.url.host == "aka.ms"
        assert archive.read_bytes() == invalid
        return httpx.Response(200, content=payload)

    result = download_engine.obtain(artifact_id, settings, None, target, transport=httpx.MockTransport(mock_transport))
    assert result == archive and archive.read_bytes() == payload
    assert download_engine.precheck(artifact_id, settings, target)["cache_hit"] is True
    assert not list(cache.glob("*.part"))
