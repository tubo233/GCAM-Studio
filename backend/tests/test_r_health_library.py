"""Health and XML build must share the R library selected for the configured Rscript."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.app import api, config
from backend.app.services import diagnostics, r_build, r_restore, storage_safety


@pytest.fixture(autouse=True)
def _fresh_diagnostics_cache():
    diagnostics.clear_cache()
    yield
    diagnostics.clear_cache()


@pytest.fixture
def studio_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "studio-home"
    monkeypatch.setattr(config, "HOME", home)
    monkeypatch.setattr(config.SETTINGS, "java", "")
    return home


def _fake_rscript(root: Path, *, x64: bool = False) -> Path:
    exe = root / "bin" / ("x64" if x64 else "") / "Rscript.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"fake Rscript")
    return exe


def _legacy_library() -> Path:
    return config.HOME / "runtime" / "r-lib"


def _health(client: TestClient) -> dict:
    response = client.get("/api/health")
    assert response.status_code == 200
    return response.json()["data"]


def _capture_package_envs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    envs: list[dict[str, str]] = []

    def fake_run(cmd, **kwargs):
        if "--version" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="Rscript (R) version 4.4.0 (2024-04-24)\n")
        if "--vanilla" in cmd:
            envs.append(dict(kwargs["env"]))
            return SimpleNamespace(returncode=0, stdout="R packages OK", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(diagnostics.subprocess, "run", fake_run)
    return envs


def _assert_library_env(envs: list[dict[str, str]], library: Path, *, restored: bool) -> None:
    assert envs, "expected the R package probe to run"
    env = envs[-1]
    assert Path(env["R_LIBS"]) == library
    assert Path(env["R_LIBS_USER"]) == library
    if restored:
        assert env.get("R_LIBS_SITE") == ""


def _capture_build_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    config.PATHS.gcamdata.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(r_build.profiles, "load_profile", lambda profile_id: {"id": profile_id})
    captured: dict[str, str] = {}

    def fake_run_streaming(cmd, *, cwd, env, log_path, log_fn=None, process_cb=None, timeout=None):
        captured.update(env)
        xml_dir = Path(cmd[-2])
        xml_dir.mkdir(parents=True, exist_ok=True)
        (xml_dir / "fixture.xml").write_text("<fixture/>", encoding="utf-8")
        return 0

    monkeypatch.setattr(r_build, "run_streaming", fake_run_streaming)
    return captured


def test_health_package_probe_uses_restored_library(tmp_path: Path, monkeypatch, studio_home):
    exe = _fake_rscript(tmp_path / "R-4.4.0", x64=True)
    config.SETTINGS.rscript = str(exe)
    restored = r_restore.r_library_dir(exe)
    restored.mkdir(parents=True)
    envs = _capture_package_envs(monkeypatch)

    data = _health(TestClient(api.app, client=("127.0.0.1", 50000)))

    assert data["rscript_ok"] is True
    assert len(envs) == 1
    _assert_library_env(envs, restored, restored=True)


def test_health_cache_tracks_effective_library_switch_and_appearance(tmp_path: Path, monkeypatch, studio_home):
    exe_a = _fake_rscript(tmp_path / "R-4.4.0", x64=True)
    exe_b = _fake_rscript(tmp_path / "R-4.3.3")
    library_a = r_restore.r_library_dir(exe_a)
    library_b = r_restore.r_library_dir(exe_b)
    library_a.mkdir(parents=True)
    config.SETTINGS.rscript = str(exe_a)
    envs = _capture_package_envs(monkeypatch)
    client = TestClient(api.app, client=("127.0.0.1", 50000))

    assert _health(client)["rscript_ok"] is True
    _assert_library_env(envs, library_a, restored=True)

    # Switching to another R installation selects its library without waiting for the TTL.
    library_b.mkdir(parents=True)
    config.SETTINGS.rscript = str(exe_b)
    assert _health(client)["rscript_ok"] is True
    assert len(envs) == 2
    _assert_library_env(envs, library_b, restored=True)

    # Reverting to the legacy library invalidates the cache immediately.
    library_b.rmdir()
    assert _health(client)["rscript_ok"] is True
    assert len(envs) == 3
    _assert_library_env(envs, _legacy_library(), restored=False)

    # A newly appearing private library is picked up on the very next request.
    library_b.mkdir(parents=True)
    assert _health(client)["rscript_ok"] is True
    assert len(envs) == 4
    _assert_library_env(envs, library_b, restored=True)


def test_unsafe_reparse_restored_library_falls_back_to_legacy(tmp_path: Path, monkeypatch, studio_home):
    exe = _fake_rscript(tmp_path / "R-4.4.0", x64=True)
    config.SETTINGS.rscript = str(exe)
    restored = r_restore.r_library_dir(exe)
    restored.mkdir(parents=True)
    real_is_reparse_point = storage_safety.is_reparse_point
    monkeypatch.setattr(
        storage_safety,
        "is_reparse_point",
        lambda path: Path(path) == restored or real_is_reparse_point(path),
    )
    envs = _capture_package_envs(monkeypatch)

    data = _health(TestClient(api.app, client=("127.0.0.1", 50000)))

    assert data["rscript_ok"] is True
    _assert_library_env(envs, _legacy_library(), restored=False)


def test_xml_build_environment_uses_restored_library(tmp_path: Path, monkeypatch, studio_home):
    exe = _fake_rscript(tmp_path / "R-4.4.0", x64=True)
    config.SETTINGS.rscript = str(exe)
    restored = r_restore.r_library_dir(exe)
    restored.mkdir(parents=True)
    env = _capture_build_env(monkeypatch)

    manifest = r_build._run_build("fixture", force_from_data=True)

    assert manifest["status"] == "success"
    assert Path(env["R_LIBS"]) == restored
    assert Path(env["R_LIBS_USER"]) == restored
    assert env["R_LIBS_SITE"] == ""


def test_xml_build_environment_falls_back_to_legacy_library(tmp_path: Path, monkeypatch, studio_home):
    exe = _fake_rscript(tmp_path / "R-4.4.0")
    config.SETTINGS.rscript = str(exe)
    env = _capture_build_env(monkeypatch)

    manifest = r_build._run_build("fixture", force_from_data=True)

    assert manifest["status"] == "success"
    assert Path(env["R_LIBS"]) == _legacy_library()
    assert Path(env["R_LIBS_USER"]) == _legacy_library()
