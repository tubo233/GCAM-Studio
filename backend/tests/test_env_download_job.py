"""End-to-end env download jobs through the production API with offline I/O."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import threading
import time
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app import api, config, db
from backend.app.services import (
    artifacts, download_engine, download_trust, env_install, jobs, profiles,
    r_build, r_restore, runtime_probe,
)

JAVA = "java-ms-21.0.13.0.2-win-x64"
R = "r-4.4.0-win-x64"
SECRET = "synthetic-proxy-password"


def zipped(entries):
    with io.BytesIO() as buf:
        with zipfile.ZipFile(buf, "w") as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
        return buf.getvalue()


JAVA_ZIP = zipped({"jdk/bin/java.exe": b"fixture", "jdk/bin/server/jvm.dll": b"fixture"})


def pin(monkeypatch, artifact_id, data, **kwargs):
    patch = dict(artifacts._ARTIFACT_SPECS[artifact_id])
    patch.update(sha256=hashlib.sha256(data).hexdigest(), md5=None, archive_bytes=len(data),
                 archive_bytes_estimate=len(data), unpacked_bytes_estimate=512)
    patch.update(kwargs)
    monkeypatch.setitem(artifacts._ARTIFACT_SPECS, artifact_id, patch)
    return patch


@pytest.fixture
def setup(tmp_path, monkeypatch):
    db.init_db()
    manager = jobs.JobManager()
    monkeypatch.setattr(jobs, "MANAGER", manager)
    monkeypatch.setattr(config, "HOME", tmp_path / "studio")
    monkeypatch.setattr(config.SETTINGS, "java", "")
    monkeypatch.setattr(config.SETTINGS, "rscript", "")
    monkeypatch.setattr(config.SETTINGS, "download_proxy", "")
    monkeypatch.setattr(config.SETTINGS, "download_cache_dir", str(tmp_path / "cache"))
    monkeypatch.setattr(config.SETTINGS, "download_strategy", "official")
    monkeypatch.setattr(env_install, "_PROBE_TIMESTAMPS", env_install.deque())
    monkeypatch.setattr(download_trust, "authenticode_verifier_status", lambda: (True, None))
    monkeypatch.setattr(shutil, "disk_usage", lambda _: shutil._ntuple_diskusage(2**40, 0, 2**40))
    monkeypatch.setattr(download_engine, "_build_http_client",
                        lambda **kwargs: pytest.fail("fixture has no HTTP transport"))
    monkeypatch.setattr(r_restore, "_build_opener", lambda _: pytest.fail("fixture has no R HTTP transport"))
    with TestClient(api.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 1234)) as local:
        with TestClient(api.app, base_url="http://127.0.0.1:8765", client=("192.0.2.91", 1234)) as lan:
            yield local, lan, manager


def mock_http(monkeypatch, handler):
    def client(**kwargs):
        return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False, follow_redirects=False)
    monkeypatch.setattr(download_engine, "_build_http_client", client)


def wait_finished(client, job_id, timeout=5):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        job = client.get(f"/api/jobs/{job_id}").json()["data"]
        if job["status"] in {"success", "failed", "cancelled"}:
            return job
        time.sleep(0.015)
    pytest.fail(f"job {job_id} did not finish")


def submit(client, artifact_id, **fields):
    response = client.post("/api/env/download", json={"artifact_id": artifact_id, **fields})
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"]


def test_probe_access_validation_and_rate_limit(setup, monkeypatch):
    local, lan, _ = setup
    requests = []

    def handle(request):
        requests.append(request.method)
        return httpx.Response(200, headers={"Content-Length": "42"})

    mock_http(monkeypatch, handle)
    assert lan.post("/api/env/probe", json={"artifact_id": JAVA},
                    headers={"X-Forwarded-For": "127.0.0.1"}).json()["code"] == "local_only"
    for headers in ({"Origin": "https://outside.invalid"}, {"Origin": "http://127.0.0.1:5432"},
                    {"Host": "rebind.invalid"}, {"Host": "127.rebind.invalid"},
                    {"Sec-Fetch-Site": "cross-site"}):
        assert local.post("/api/env/probe", json={"artifact_id": JAVA}, headers=headers).status_code == 403
    assert local.post("/api/env/probe", json={"artifact_id": "unknown"}).json()["code"] == "invalid_artifact"
    assert local.post("/api/env/download", json={"artifact_id": JAVA, "activate": "true"}).json()["code"] == "invalid_input"
    assert not requests
    monkeypatch.setattr(env_install, "_PROBE_MAX_REQUESTS", 1)
    response = local.post("/api/env/probe", json={"artifact_id": JAVA}, headers={"Origin": "http://127.0.0.1:8765"})
    assert response.status_code == 200
    assert response.json()["data"]["sources"][0]["status"] == "ok"
    assert requests == ["HEAD"]
    assert local.post("/api/env/probe", json={"artifact_id": JAVA}).status_code == 429


def test_java_real_engine_worker_progress_sse_and_exclusion(setup, tmp_path, monkeypatch):
    local, lan, manager = setup
    pin(monkeypatch, JAVA, JAVA_ZIP)
    entered = threading.Event()
    release = threading.Event()
    mock_http(monkeypatch, lambda _: httpx.Response(200, content=JAVA_ZIP))
    real_obtain = download_engine.obtain
    real_proxy = r_restore.proxy_secret_tokens
    monkeypatch.setattr(r_restore, "proxy_secret_tokens", lambda settings: [SECRET])
    seen = {}

    def obtain(artifact_id, settings, job, target):
        seen.update(settings=settings, target=target)
        job.set_download_progress(phase="downloading", target_dir=str(target), speed_bps=None,
                                  cleanup_warnings=[f"fixture {SECRET}"])
        job.log(f"fixture {target} https://fake:pw@fixture.invalid/archive?token=canaryquery {SECRET}")
        entered.set()
        assert release.wait(5)
        return real_obtain(artifact_id, settings, job, target)

    monkeypatch.setattr(download_engine, "obtain", obtain)
    target = tmp_path / "A private install"
    try:
        job_id = submit(local, JAVA, target_dir=" " + str(target.parent) + "/./" + target.name + " ")
        assert entered.wait(4)
        assert seen["target"] == target.resolve()
        monkeypatch.setattr(config.SETTINGS, "download_strategy", "mirror")
        monkeypatch.setattr(r_restore, "proxy_secret_tokens", real_proxy)
        assert seen["settings"].download_strategy == "official"
        public = lan.get("/api/jobs").json()["data"][0]
        assert public["download"]["phase"] == "downloading" and "target_dir" not in public["download"]
        assert SECRET not in json.dumps(manager.get(job_id).to_dict(include_logs=True))
        assert local.post("/api/env/download", json={"artifact_id": JAVA, "target_dir": str(target)}).json()["code"] == "busy"
        model = profiles.create_profile("fixture", config_bytes=b"<Configuration/>")
        blocked = local.post(f"/api/profiles/{model['id']}/build", json={})
        assert blocked.status_code == 409 and blocked.json()["code"] == "busy"
        assert lan.post(f"/api/jobs/{job_id}/cancel").json()["code"] == "local_only"
        assert local.post(f"/api/jobs/{job_id}/cancel", headers={"Origin": "https://outside.invalid"}).status_code == 403
    finally:
        release.set()
    finished = wait_finished(local, job_id)
    assert finished["status"] == "success", finished
    assert finished["result"]["target_dir"] == str(target)
    assert finished["download"]["phase"] == "done" and finished["progress"] == 1
    assert (target / "bin/java.exe").is_file()
    assert local.post(f"/api/jobs/{job_id}/cancel").json()["data"] == {"cancelled": False}
    assert "logs" not in local.get(f"/api/jobs/{job_id}?include_logs=false").json()["data"]
    url = f"/api/jobs/{job_id}/events"
    local_events = local.get(url, headers={"Last-Event-ID": "bad"}).text
    lan_events = lan.get(url).text
    assert "A private install" in local_events
    assert "A private install" not in lan_events and "target_dir" not in lan_events
    for body in (local_events, lan_events, json.dumps(finished)):
        assert SECRET not in body and "canaryquery" not in body and "fake:pw" not in body
    assert "event: done" in local_events and "event: done" in lan_events
    assert "id: 0\n" not in lan.get(url + "?after=0").text
    assert "id: 0\n" not in local.get(url, headers={"Last-Event-ID": "0"}).text
    assert "event: error" in lan.get("/api/jobs/missing/events").text
    assert lan.get("/api/jobs/missing").status_code == 404


def test_admission_busy_guards_and_target_safety(setup, tmp_path, monkeypatch):
    local, lan, manager = setup
    pin(monkeypatch, JAVA, JAVA_ZIP)
    target = tmp_path / "java"
    body = {"artifact_id": JAVA, "target_dir": str(target)}
    assert lan.post("/api/env/download", json=body).status_code == 403
    entered, release = threading.Event(), threading.Event()

    def ordinary(job):
        entered.set()
        assert release.wait(5)
        job.check_cancelled()

    existing_job = manager.submit("build", "old job", ordinary)
    try:
        assert entered.wait(4)
        assert local.post("/api/env/download", json=body).json()["code"] == "busy"
        assert lan.post(f"/api/jobs/{existing_job.id}/cancel").json()["data"] == {"cancelled": True}
        assert local.post("/api/env/download", json=body).json()["code"] == "busy"
    finally:
        release.set()
    assert wait_finished(local, existing_job.id)["status"] == "cancelled"
    assert "download" not in local.get(f"/api/jobs/{existing_job.id}").json()["data"]
    assert lan.post("/api/jobs/missing/cancel").json()["data"] == {"cancelled": False}

    target.mkdir()
    (target / "leave-alone").write_text("fixture", encoding="utf-8")
    assert local.post("/api/env/download", json=body).json()["code"] == "target_not_empty"
    assert (target / "leave-alone").read_text(encoding="utf-8") == "fixture"

    # An ancestor checked by the filesystem adapter reports a reparse point.
    # Exercise the endpoint's guard on Windows hosts without symlink privileges.
    from backend.app.services import download_archive
    ancestor = tmp_path / "marked-reparse"
    ancestor.mkdir()
    real_check = download_archive.is_reparse_point
    with monkeypatch.context() as patch:
        patch.setattr(download_archive, "is_reparse_point", lambda path: Path(path) == ancestor or real_check(path))
        resp = local.post("/api/env/download", json={**body, "target_dir": str(ancestor / "new-tool")})
        assert resp.status_code == 400 and resp.json()["code"] == "invalid_target"
    assert not list(ancestor.iterdir())
    real_tool = tmp_path / "tools" / "current" / "bin" / "java.exe"
    real_tool.parent.mkdir(parents=True)
    real_tool.write_bytes(b"keep")
    monkeypatch.setattr(config.SETTINGS, "java", str(real_tool))
    for path in (real_tool.parents[2], real_tool.parents[1] / "child", Path("relative")):
        resp = local.post("/api/env/download", json={**body, "target_dir": str(path)})
        assert resp.status_code == 400 and resp.json()["code"] == "invalid_target"
    assert real_tool.read_bytes() == b"keep"
    monkeypatch.setattr(shutil, "disk_usage", lambda _: shutil._ntuple_diskusage(1024, 1024, 0))
    resp = local.post("/api/env/download", json={**body, "target_dir": str(tmp_path / "new-tool")})
    assert resp.status_code == 507 and resp.json()["code"] == "insufficient_space"
    monkeypatch.setitem(artifacts._ARTIFACT_SPECS[JAVA], "sha256", None)
    assert local.post("/api/env/download", json={**body, "target_dir": str(tmp_path / "new-tool")}).json()["code"] == "artifact_unverified"
    assert [job["id"] for job in manager.list()] == [existing_job.id]


@pytest.mark.parametrize("cancel", [False, True])
def test_failure_or_cancel_cleans_unverified_part_and_releases_lease(setup, tmp_path, monkeypatch, cancel):
    local, _, manager = setup
    pin(monkeypatch, JAVA, JAVA_ZIP)
    entered, release = threading.Event(), threading.Event()
    payload = bytes([JAVA_ZIP[0] ^ 4]) + JAVA_ZIP[1:]

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            yield payload[:1]
            entered.set()
            assert release.wait(5)
            yield payload[1:]

    mock_http(monkeypatch, lambda _: httpx.Response(200, stream=Stream()))
    target = tmp_path / "target"
    default_target = Path(artifacts.default_target_dir(JAVA, config.SETTINGS))
    assert default_target.is_relative_to(config.HOME)
    job_id = submit(local, JAVA)
    try:
        assert entered.wait(4)
        if cancel:
            assert local.post(f"/api/jobs/{job_id}/cancel").json()["data"] == {"cancelled": True}
            assert local.post("/api/env/download", json={"artifact_id": JAVA, "target_dir": str(target)}).json()["code"] == "busy"
    finally:
        release.set()
    finished = wait_finished(local, job_id)
    assert finished["status"] == ("cancelled" if cancel else "failed"), finished
    assert finished["download"]["error_code"] == ("cancelled" if cancel else "checksum_mismatch")
    assert not default_target.exists() and not list((tmp_path / "cache").rglob("*.part"))
    with manager.maintenance_gate("test", "fixture"):
        pass


def fake_pe():
    data = bytearray(256)
    data[:2] = b"MZ"
    data[60:64] = (64).to_bytes(4, "little")
    data[64:70] = b"PE\x00\x00\x64\x86"
    data[84:86] = (112).to_bytes(2, "little")
    data[88:90] = (0x20B).to_bytes(2, "little")
    return bytes(data)


@pytest.mark.parametrize("mode", ["partial", "complete", "wrong_version", "post_move_failure", "cancel_install"])
def test_r_install_exact_version_restore_and_normal_build(setup, tmp_path, monkeypatch, mode):
    local, lan, _ = setup
    payload = b"signed executable fixture"
    spec = pin(monkeypatch, R, payload)
    subject = spec["expected_signer_subject"]
    from functools import partial
    monkeypatch.setattr(download_engine, "precheck", partial(download_engine.precheck,
                        authenticode_inspector=lambda _: {"valid": True, "verifier_available": True, "subject": subject}))
    monkeypatch.setattr(download_engine, "obtain", partial(download_engine.obtain,
                        authenticode_inspector=lambda _: {"valid": True, "verifier_available": True, "subject": subject}))
    mock_http(monkeypatch, lambda _: httpx.Response(200, content=payload))
    gcamdata = config.PATHS.gcamdata
    gcamdata.mkdir(parents=True, exist_ok=True)
    packages = {"pkgA": {"Package": "pkgA", "Version": "1.2", "Source": "Repository", "Repository": "CRAN"}}
    if mode == "partial":
        packages["pkgB"] = {"Package": "pkgB", "Version": "3.0", "Source": "Repository", "Repository": "CRAN"}
    (gcamdata / "renv.lock").write_text(json.dumps({"R": {"Version": "4.4.0"}, "Packages": packages}), encoding="utf-8")
    target = tmp_path / "R target"
    if mode == "post_move_failure":
        target.mkdir()
    old_script = tmp_path / "existing" / "bin" / "Rscript.exe"
    old_script.parent.mkdir(parents=True)
    old_script.write_bytes(fake_pe())
    monkeypatch.setattr(config.SETTINGS, "rscript", str(old_script))
    calls = []

    def run_probe(args, **kwargs):
        path = Path(args[0])
        assert path.is_file()
        if mode == "post_move_failure" and target in path.parents:
            raise OSError("simulated failure after move")
        calls.append(path)
        return f"Rscript (R) version {'4.4.2' if mode == 'wrong_version' else '4.4.0'} (fixture)"

    monkeypatch.setattr(runtime_probe, "_run_tool_command", run_probe)
    fixture_desc = "Package: pkgA\nVersion: 1.2\n"
    downloads = []
    installer_calls = []
    installing, installer_stopped = threading.Event(), threading.Event()

    class Child:
        def __init__(self, cmd, **kwargs):
            self.returncode = 0
            installer_calls.append((cmd, kwargs))
            if str(cmd[0]).endswith(spec["filename"]):
                assert {"/CURRENTUSER", "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"} <= set(cmd)
                staged = Path(next(arg[5:] for arg in cmd if arg.startswith("/DIR=")))
                assert staged.parent.parent == target.parent and staged != target
                (staged / "bin").mkdir(parents=True)
                (staged / "bin/Rscript.exe").write_bytes(fake_pe())
                if mode == "cancel_install":
                    self.returncode = None
            else:
                assert str(cmd[0]) == str(target / "bin/Rscript.exe")
                lib = Path(cmd[-1])
                assert kwargs["env"]["R_LIBS_USER"] == str(lib)
                with zipfile.ZipFile(cmd[-2]) as archive:
                    archive.extractall(lib)

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            if self.returncode is None:
                installing.set()
                assert installer_stopped.wait(5)
            return self.returncode

        def communicate(self, timeout):
            return "fixture", None

    monkeypatch.setattr(r_restore.subprocess, "Popen", Child)
    if mode == "cancel_install":
        def terminate(child):
            child.returncode = 1
            installer_stopped.set()
        monkeypatch.setattr(jobs, "terminate_tree", terminate)
        monkeypatch.setattr(r_restore, "terminate_tree", terminate)

    def package_index(url, **kwargs):
        assert "/bin/windows/contrib/4.4/" in url
        return (fixture_desc + "\nPackage: pkgB\nVersion: 3.1\n").encode()

    def download_package(url, path, **kwargs):
        downloads.append(url.rsplit("/", 1)[1])
        path.write_bytes(zipped({"pkgA/DESCRIPTION": fixture_desc, "pkgA/Meta/package.rds": b"fixture"}))

    monkeypatch.setattr(r_restore, "_default_fetch_bytes", package_index)
    monkeypatch.setattr(r_restore, "_default_download_to_part", download_package)
    job_id = submit(local, R, target_dir=str(target), activate=True)
    if mode == "cancel_install":
        try:
            assert installing.wait(4)
            assert list(tmp_path.glob(".rs-*"))
            assert local.post(f"/api/jobs/{job_id}/cancel").json()["data"]["cancelled"]
        finally:
            installer_stopped.set()
    result = wait_finished(local, job_id)
    assert not list(tmp_path.glob(".rs-*"))
    assert old_script.read_bytes() == fake_pe()
    if mode == "cancel_install":
        assert result["status"] == "cancelled" and result["download"]["error_code"] == "cancelled", result
        assert config.SETTINGS.rscript == str(old_script) and not downloads and not target.exists()
        return
    if mode in {"wrong_version", "post_move_failure"}:
        assert result["status"] == "failed" and result["download"]["error_code"] == "install_failed", result
        assert len(installer_calls) == 1 and not downloads
        assert config.SETTINGS.rscript == str(old_script)
        if mode == "post_move_failure":
            assert target.is_dir() and not list(target.iterdir())
        else:
            assert not target.exists()
        return
    assert result["status"] == "success", result
    assert result["result"]["outcome"] == mode
    assert downloads == ["pkgA_1.2.zip"]
    summary = result["result"]["packages"]
    lib = Path(summary["library_dir"])
    assert lib.parent == config.HOME / "runtime/r-libs"
    assert (lib / "pkgA/DESCRIPTION").read_text(encoding="utf-8") == fixture_desc
    assert not list(lib.parent.glob(".pkg-stage-*"))
    public_result = lan.get(f"/api/jobs/{job_id}").json()["data"]["result"]
    assert "library_dir" not in public_result["packages"]
    if mode == "partial":
        assert summary["failed"] == [{"name": "pkgB", "version": "3.0", "reason": "binary_unavailable"}]
        assert summary["missing_packages"][0]["message"] == r_restore.BINARY_UNAVAILABLE_MSG
        assert result["result"]["activated"] is False and config.SETTINGS.rscript == str(old_script)
        expected_lib = config.HOME / "runtime/r-lib"
    else:
        assert result["result"]["activated"] is True
        assert Path(config.SETTINGS.rscript) == target / "bin/Rscript.exe"
        expected_lib = lib

    def run_build(cmd, *, env, **kwargs):
        assert cmd[0] == config.SETTINGS.rscript
        assert Path(env["R_LIBS"]) == expected_lib == Path(env["R_LIBS_USER"])
        xml_dir = Path(cmd[-2])
        xml_dir.mkdir(parents=True, exist_ok=True)
        (xml_dir / "fixture.xml").write_text("<fixture/>", encoding="utf-8")
        return 0

    monkeypatch.setattr(r_build, "run_streaming", run_build)
    model = profiles.create_profile("fixture", config_bytes=b"<Configuration/>")
    build_response = local.post(f"/api/profiles/{model['id']}/build", json={})
    assert build_response.status_code == 200, build_response.text
    built = wait_finished(local, build_response.json()["data"]["id"])
    assert built["status"] == "success" and built["result"]["status"] == "success", built
