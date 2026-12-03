from __future__ import annotations

import json
import os
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.app import api, config
from backend.app.services import artifacts, data_migrate, env_detect, env_settings, jobs, local_secrets, runtime_probe


def _client(peer: str = "127.0.0.1", host: str = "127.0.0.1") -> TestClient:
    return TestClient(api.app, base_url=f"http://{host}", client=(peer, 50000))


def _pe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    contents = bytearray(512)
    contents[:2] = b"MZ"
    struct.pack_into("<I", contents, 0x3C, 0x80)
    contents[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<HHIIIHHH", contents, 0x84, 0x8664, 1, 0, 0, 0, 0xF0, 0x0022, 0x20B)
    path.write_bytes(contents)
    return path


def _model(root: Path) -> Path:
    _pe(root / "exe" / "gcam.exe")
    xml = root / "input" / "gcamdata" / "xml" / "modeltime.xml"
    xml.parent.mkdir(parents=True)
    xml.write_text("<scenario><modeltime><start-year>1975</start-year><end-year>2100</end-year></modeltime></scenario>", encoding="utf-8")
    jar = root / "output" / "modelinterface" / "ModelInterface.jar"
    jar.parent.mkdir(parents=True)
    jar.write_bytes(b"test placeholder jar")
    return root


def _java(home: Path) -> Path:
    _pe(home / "bin" / "server" / "jvm.dll")
    return _pe(home / "bin" / "java.exe")


def _r(home: Path) -> Path:
    return _pe(home / "bin" / "x64" / "Rscript.exe")


@pytest.fixture
def fake_versions(monkeypatch):
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        if Path(argv[0]).name.lower() == "java.exe":
            assert argv[1:] == ["-version"]
            return 'openjdk version "21.0.13"\nMicrosoft OpenJDK Runtime Environment'
        assert Path(argv[0]).name.lower() == "rscript.exe" and argv[1:] == ["--version"]
        return "Rscript (R) version 4.4.2"

    monkeypatch.setattr(runtime_probe, "_run_tool_command", run)
    return calls


@pytest.fixture
def model_home(tmp_path, monkeypatch):
    home = tmp_path / "Studio"
    home.mkdir()
    monkeypatch.setattr(config, "HOME", home)
    monkeypatch.delenv("GCAM_STUDIO_GCAM_ROOT", raising=False)
    return home


def test_detect_deduplicates_candidates_reads_both_registry_views_and_refreshes(model_home, monkeypatch, fake_versions):
    java = _java(model_home / "runtime" / "jdk-managed")
    java_extra = _java(model_home.parent / "JdkRegistry")
    r = _r(model_home / "runtime" / "R-4.4.2")
    model = _model(model_home / "models" / "gcam-china-v8")
    (model / "input/gcamdata/renv.lock").write_text(
        json.dumps({"R": {"Version": "4.4.0"}, "Packages": {"fake": {"Version": "1.0"}}}), encoding="utf-8"
    )
    monkeypatch.setattr(config.SETTINGS, "java", str(java))
    monkeypatch.setattr(config.SETTINGS, "rscript", str(r))
    monkeypatch.setattr(config.SETTINGS, "gcam_root", str(model))
    monkeypatch.setenv("PATH", os.pathsep.join([str(java.parent), str(r.parent)]))
    monkeypatch.setenv("JAVA_HOME", str(java.parents[1]))
    for key in ("GCAM_STUDIO_JAVA", "JDK_HOME", "JRE_HOME", "GCAM_STUDIO_RSCRIPT", "R_HOME", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(key, raising=False)
    # Keep discovery fully isolated from host paths (including shutil.which's Windows CWD behavior).
    monkeypatch.setattr(env_detect.shutil, "which", lambda _: None)
    monkeypatch.setattr(env_detect, "_common_java_roots", lambda _: [(str(java.parents[1]), "managed")])
    monkeypatch.setattr(env_detect, "_common_r_roots", lambda _: [(str(r.parents[2]), "managed")])
    monkeypatch.setattr(artifacts, "_writable_runtime_base", lambda _: model_home / "runtime")
    jdk_key = r"SOFTWARE\JavaSoft\JDK"
    r_key = r"SOFTWARE\R-core\R"
    vc_key = r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64"
    views_seen = set()
    vc_access = {"installed": False}

    class Registry:
        HKEY_LOCAL_MACHINE = "HKLM"
        HKEY_CURRENT_USER = "HKCU"
        KEY_READ = 1
        KEY_WOW64_64KEY = 0x100
        KEY_WOW64_32KEY = 0x200

        def OpenKey(self, hive, key, _reserved, access):
            view = access & 0x300
            views_seen.add((hive, view))
            if key == vc_key:
                if vc_access["installed"]:
                    return nullcontext({"Installed": 1, "Version": "v14.42.34433.0"})
                raise PermissionError(key)
            if (hive, view, key) in (("HKLM", 0x100, jdk_key), ("HKCU", 0x200, jdk_key)):
                return nullcontext(["21"])
            if key == jdk_key + r"\21":
                return nullcontext({"JavaHome": str((java if view == 0x100 else java_extra).parents[1])})
            if (hive, view, key) == ("HKCU", 0x200, r_key):
                return nullcontext({"InstallPath": str(r.parents[2])})
            raise FileNotFoundError(key)

        def QueryValueEx(self, key, name):
            if name in key:
                return key[name], 1
            raise FileNotFoundError(name)

        def EnumKey(self, key, index):
            if isinstance(key, list) and index < len(key):
                return key[index]
            raise FileNotFoundError(2, "No more subkeys")

    monkeypatch.setattr(env_detect, "_get_winreg", Registry)
    client = _client()
    detected = client.get("/api/env/detect?refresh=true")
    assert detected.status_code == 200
    data = detected.json()["data"]
    assert len(data["java"]) == 2 and len(data["r"]) == 1
    selected, other = data["java"]
    assert selected["path"] == str(java) and selected["selected"] and selected["usable"]
    assert set(selected["sources"]) == {"selected", "java_home", "path", "registry", "managed"}
    assert selected["version"] == "21.0.13" and selected["bits"] == 64
    assert other["path"] == str(java_extra) and other["sources"] == ["registry"]
    assert set(data["r"][0]["sources"]) == {"selected", "path", "registry", "managed"}
    assert data["r"][0]["version"] == "4.4.2" and data["r"][0]["usable"]
    assert data["r_recommended"] == "4.4.0" and data["r_recommendation_source"] == "renv.lock"
    assert data["packages"] == {"locked": 1, "checked": False, "missing": None}
    assert data["gcam"]["usable"] and data["vc_runtime"]["status"] == "unknown"
    assert views_seen == {("HKLM", 0x100), ("HKLM", 0x200), ("HKCU", 0x100), ("HKCU", 0x200)}
    download = next(it for it in data["downloads"] if it["artifact_id"] == "gcam-china-v8-win-x64")
    assert Path(download["default_target_dir"]) == model
    vc_access["installed"] = True
    assert client.get("/api/env/detect").json()["data"]["vc_runtime"]["status"] == "unknown"
    assert len(fake_versions) == 3
    assert client.get("/api/env/detect?refresh=true").json()["data"]["vc_runtime"]["status"] == "installed"
    assert len(fake_versions) == 6
    invalid = client.get("/api/env/detect?refresh=bad-value")
    assert invalid.status_code == 400 and invalid.json()["code"] == "invalid_input"


def test_manual_selection_and_model_precedence(model_home, monkeypatch, fake_versions):
    preferred = _model(model_home / "models" / "gcam-china-v8")
    _model(model_home / "models" / "aaa-other-model")
    assert config.detect_gcam_root(model_home) == str(preferred)
    legacy = _model(model_home.parent)
    assert config.detect_gcam_root(model_home) == str(legacy)
    monkeypatch.setenv("GCAM_STUDIO_GCAM_ROOT", str(preferred))
    assert config.detect_gcam_root(model_home) == str(preferred)
    java = _java(model_home / "Java")
    r = _r(model_home / "R")
    client = _client()
    response = client.put("/api/settings", json={
        "java": f'  "{java.parents[1]}"  ', "rscript": str(r.parents[2]), "gcam_root": f' "{legacy}\\." ',
    })
    assert response.status_code == 200
    data = response.json()["data"]
    assert [data[x] for x in ("java", "rscript", "gcam_root")] == [str(java), str(r), str(legacy)]
    assert config.PATHS.root == legacy and config.load_settings().gcam_root == str(legacy)
    for rel, replacement in (
        ("exe/gcam.exe", b"non-empty impostor"),
        ("input/gcamdata/xml/modeltime.xml", b"<unrelated/>"),
        ("output/modelinterface/ModelInterface.jar", b""),
    ):
        broken = preferred / rel
        previous = broken.read_bytes()
        broken.write_bytes(replacement)
        response = client.put("/api/settings", json={"gcam_root": str(preferred)})
        assert response.status_code == 400 and response.json()["code"] == "invalid_component"
        assert config.PATHS.root == legacy
        broken.write_bytes(previous)
    for key in ("java", "rscript"):
        response = client.put("/api/settings", json={key: str(model_home / "missing.exe")})
        assert response.status_code == 400 and response.json()["code"] == "invalid_input"
    assert client.put("/api/settings", json={"rscript": None}).json()["data"]["rscript"] == ""
    assert client.get("/api/settings").json()["data"]["java"] == str(java)


def test_proxy_secret_roundtrip_unreadable_and_lan_settings(tmp_path, monkeypatch, caplog):
    # Stub only DPAPI and ACL calls, exercise the real secret file and settings routes.
    monkeypatch.setattr(local_secrets, "_dpapi_protect", lambda value, salt: bytes(x ^ 0xA5 for x in value))
    monkeypatch.setattr(local_secrets, "_dpapi_unprotect", lambda value, salt: bytes(x ^ 0xA5 for x in value))
    monkeypatch.setattr(local_secrets, "_restrict_path_permissions", lambda *_a, **_kw: None)
    client = _client()
    lan = _client("203.0.113.15")
    headers = {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"}
    settings_file = config.settings_path()
    raw = json.loads(settings_file.read_text(encoding="utf-8"))
    raw.update({"historical": {"feature": "keep"}, "llm_api_key": "obsolete-canary"})
    settings_file.write_text(json.dumps(raw), encoding="utf-8")
    username, password = "offline-user", "offline-canary%21"
    masked = "http://proxy.invalid:1080"
    full = f"http://{username}:{password}@proxy.invalid:1080"
    response = client.put("/api/settings", json={
        "download_proxy": full, "download_cache_dir": str(tmp_path / "cache"),
        "download_mirrors": {"r": ["ustc", "tuna"]}, "download_custom_urls": {"java": "https://mirror.invalid/test.zip"},
    })
    assert response.status_code == 200
    assert response.json()["data"]["download_proxy"] == masked
    assert response.json()["data"]["download_proxy_has_credentials"] is True
    same = client.put("/api/settings", json={"download_proxy": masked})
    assert same.status_code == 200 and same.json()["data"]["download_proxy_has_credentials"] is True
    assert env_settings.effective_proxy_url(config.SETTINGS) == full
    alternative = SimpleNamespace(download_proxy="http://different.invalid:1080")
    assert env_settings.effective_proxy_url(alternative) == alternative.download_proxy
    lan_read = lan.get("/api/settings", headers=headers)
    assert lan_read.status_code == 200
    assert not env_settings.LAN_HIDDEN_SETTINGS_KEYS.intersection(lan_read.json()["data"])
    for blocked in (lan.get("/api/env/detect", headers=headers), lan.put("/api/settings", headers=headers, json={"theme": "dark"}),
                    client.put("/api/settings", headers={"Origin": "https://untrusted.invalid"}, json={"theme": "dark"})):
        assert blocked.status_code == 403 and blocked.json()["code"] == "local_only"
    assert _client(host="10.99.99.99").put(
        "/api/settings", json={"llm_model": "nope"}
    ).status_code == 403
    for payload in ({"download_mirrors": {"java": ["tuna"]}},
                    {"download_custom_urls": {"r": "https://mirror.invalid/binary.exe?token=canary"}}):
        invalid = client.put("/api/settings", json=payload)
        assert invalid.status_code == 400 and invalid.json()["code"] == "invalid_input"
    def blocked_save(_settings):
        raise OSError("private-canary-disk-error")

    with monkeypatch.context() as save_failure:
        save_failure.setattr(config, "save_settings", blocked_save)
        failed_save = client.put("/api/settings", json={"download_proxy": "http://new:secret@another.invalid:8080"})
        assert failed_save.status_code == 500 and failed_save.json()["code"] == "internal_error"
        assert "private-canary-disk-error" not in failed_save.text + caplog.text
        assert env_settings.effective_proxy_url() == full

    disk = settings_file.read_text(encoding="utf-8")
    assert json.loads(disk)["historical"] == {"feature": "keep"}
    reloaded = config.load_settings()
    config.save_settings(reloaded)
    assert env_settings.effective_proxy_url(reloaded) == full
    pub = client.get("/api/settings")
    for text in (disk, response.text, same.text, pub.text, lan_read.text, caplog.text):
        assert all(canary not in text for canary in (username, password, "obsolete-canary"))
    assert "historical" not in pub.json()["data"]
    local_secrets._slot_path(local_secrets._SLOT_PROXY_SECRET).write_bytes(b"bad DPAPI envelope")
    with pytest.raises(env_settings.EnvSettingsError) as caught:
        env_settings.effective_proxy_url(config.SETTINGS)
    assert (caught.value.status_code, caught.value.code) == (503, "secret_store_unavailable")
    assert client.put("/api/settings", json={"download_proxy": masked}).status_code == 200
    with pytest.raises(env_settings.EnvSettingsError):
        env_settings.effective_proxy_url()
    assert client.put("/api/settings", json={"download_proxy": None}).status_code == 200
    assert local_secrets.proxy_secret_status()["state"] == "unset"
    assert env_settings.effective_proxy_url() is None


def test_migration_rollback_and_archived_reports(tmp_path, monkeypatch):
    old = config.PATHS.data
    new = tmp_path / "new-data"
    archived = Path("agent/reports/rep-1/report.json")
    manifest = Path("profiles/p1/runs/r1/manifest.json")
    for rel, contents in ((archived, {"report_id": "rep-1", "run_id": "r1"}), (manifest, {"path": str(old / "logs/log.txt")})):
        (old / rel).parent.mkdir(parents=True)
        (old / rel).write_text(json.dumps(contents), encoding="utf-8")
    original_manifest = (old / manifest).read_bytes()
    secret_dir = local_secrets._secrets_dir()
    secret_dir.mkdir(parents=True, exist_ok=True)
    bootstrap_marker = secret_dir / "sentinel"
    bootstrap_marker.write_bytes(b"bootstrap sentinel")
    before = config.settings_path().read_bytes()
    real_commit = data_migrate._commit_copies

    def fail_after_rewrite(_moved):
        assert json.loads((new / manifest).read_text(encoding="utf-8"))["path"] == str(new / "logs/log.txt")
        raise OSError("simulated IO failure")

    monkeypatch.setattr(data_migrate, "_commit_copies", fail_after_rewrite)
    client = _client()
    failed = client.put("/api/settings", json={"data_dir": str(new)})
    assert failed.status_code == 400 and failed.json()["code"] == "invalid_input"
    assert (old / archived).is_file() and not (new / archived).exists()
    assert (old / manifest).read_bytes() == original_manifest
    assert config.PATHS.data == old and config.settings_path().read_bytes() == before
    monkeypatch.setattr(data_migrate, "_commit_copies", real_commit)
    success = client.put("/api/settings", json={"data_dir": str(new)})
    assert success.status_code == 200 and success.json()["data"]["migration"] == {"from": str(old), "to": str(new)}
    assert (new / archived).is_file() and not (old / archived).exists()
    assert json.loads((new / manifest).read_text(encoding="utf-8"))["path"] == str(new / "logs/log.txt")
    assert bootstrap_marker.read_bytes() == b"bootstrap sentinel"
    assert config.PATHS.data == new and json.loads(config.settings_path().read_bytes())["data_dir"] == str(new)


def test_protected_settings_are_rejected_while_migration_holds_lock(tmp_path, monkeypatch):
    entered, released = Event(), Event()
    migrate = api.migrate_data_dir

    def held_migration(old, new):
        entered.set()
        assert released.wait(15)
        return migrate(old, new)

    monkeypatch.setattr(api, "migrate_data_dir", held_migration)
    # Share one event loop to catch synchronous route work blocking unrelated requests.
    with _client() as client, ThreadPoolExecutor(max_workers=2) as pool:
        migration = pool.submit(client.put, "/api/settings", json={"data_dir": str(tmp_path / "moved")})
        try:
            assert entered.wait(5)
            requests = (
                ("PUT", "/api/settings", {"max_builds": 7}),
                ("PUT", "/api/settings", {"java": "invalid relative path"}),
                ("POST", "/api/profiles/missing/run", {"dry_run": True}),
                ("POST", "/api/profiles/missing/build", {}),
                ("POST", "/api/runs/missing/query", {"query_ids": ["q1"]}),
            )
            for method, url, body in requests:
                res = pool.submit(client.request, method, url, json=body).result(timeout=3)
                assert res.status_code == 409 and res.json()["code"] == "busy"
                assert not migration.done()
            res = pool.submit(client.get, "/api/settings").result(timeout=3)
            assert res.status_code == 200 and res.json()["data"]["max_builds"] == 3
        finally:
            released.set()
        assert migration.result(timeout=5).status_code == 200
        assert client.put("/api/settings", json={"max_builds": 7}).status_code == 200
        assert config.PATHS.data == tmp_path / "moved"


def test_settings_reserve_maintenance_before_path_validation(tmp_path, monkeypatch):
    validating, release = Event(), Event()
    validate = config.validate_gcam_root
    model = _model(tmp_path / "manual")

    def held_validation(value):
        validating.set()
        assert release.wait(15)
        return validate(value)

    monkeypatch.setattr(config, "validate_gcam_root", held_validation)
    with _client() as client, ThreadPoolExecutor(max_workers=2) as pool:
        selecting = pool.submit(client.put, "/api/settings", json={"gcam_root": str(model)})
        try:
            assert validating.wait(5)
            response = pool.submit(client.put, "/api/settings", json={"download_strategy": "mirror"}).result(timeout=3)
            assert response.status_code == 409 and response.json()["code"] == "busy"
            with pytest.raises(jobs.ManagerBusyError):
                jobs.MANAGER.submit("build", "racing build", lambda _job: None)
            assert not selecting.done()
        finally:
            release.set()
        assert selecting.result(timeout=5).status_code == 200
    assert config.PATHS.root == model


def _wait_idle():
    deadline = time.monotonic() + 5
    while not jobs.MANAGER.is_idle() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert jobs.MANAGER.is_idle()


def test_ordinary_job_blocks_settings_and_download_owner_can_activate(tmp_path):
    released, entered, finished = Event(), Event(), Event()

    def hold(job):
        entered.set()
        assert released.wait(10)

    client = _client()
    jobs.MANAGER.submit("run", "offline test", hold)
    try:
        assert entered.wait(5)
        busy = client.put("/api/settings", json={"download_strategy": "mirror"})
        assert busy.status_code == 409 and busy.json()["code"] == "busy"
        assert client.put("/api/settings", json={"theme": "dark"}).json()["data"]["theme"] == "dark"
    finally:
        released.set()
        _wait_idle()
    model = _model(tmp_path / "downloaded-model")
    activation = {}

    def activate(job):
        activation["token"] = job.lease_token
        try:
            with pytest.raises(jobs.ManagerBusyError):
                env_settings.activate_tool("gcam", model, lease_token="another-job-token")
            activation["result"] = env_settings.activate_tool("gcam", model, lease_token=job.lease_token)
        finally:
            finished.set()

    download = jobs.MANAGER.submit_download("offline activation test", activate)
    assert finished.wait(5)
    _wait_idle()
    assert download.status == "success" and activation["result"]["path"] == str(model)
    assert client.get("/api/settings").json()["data"]["gcam_root"] == str(model)
    assert config.load_settings().gcam_root == str(model)
    with pytest.raises(jobs.ManagerBusyError):
        env_settings.activate_tool("gcam", model, lease_token=activation["token"])
