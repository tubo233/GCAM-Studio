"""Router and full-app integration tests for A4 storage endpoints and maintenance guards."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import api, config, db, storage_api
from backend.app.hostnet import is_local_client
from backend.app.services import agent_reports, jobs, profiles


def _setup_model_and_profile(pid: str = "p1") -> Path:
    root = config.PATHS.root
    (root / "exe").mkdir(parents=True, exist_ok=True)
    (root / "exe" / "gcam.exe").write_bytes(b"fake")
    (root / "exe" / "log_conf.xml").write_text("<LoggerFactory/>", encoding="utf-8")
    (root / "input" / "gcamdata" / "xml").mkdir(parents=True, exist_ok=True)
    (root / "input" / "gcamdata" / "xml" / "modeltime.xml").write_text("<scenario/>", encoding="utf-8")
    (root / "exe" / "configuration_china.xml").write_text(
        "<Configuration><Files><Value name='xmlInputFileName'>../input/gcamdata/xml/modeltime.xml</Value></Files>"
        "<ScenarioComponents/><Strings><Value name='scenarioName'>Ref</Value></Strings><Ints/><Bools/></Configuration>",
        encoding="utf-8",
    )
    db.init_db()
    meta = profiles.create_profile(pid)
    # Force deterministic profile directory id
    actual_pid = meta["id"]
    if actual_pid != pid:
        pdir = config.PATHS.profiles / pid
        (pdir / "builds").mkdir(parents=True, exist_ok=True)
        (pdir / "runs").mkdir(parents=True, exist_ok=True)
        (pdir / "overlay").mkdir(parents=True, exist_ok=True)
        (pdir / "snapshots").mkdir(parents=True, exist_ok=True)
        (pdir / "profile.json").write_text(json.dumps({"id": pid, "name": pid}), encoding="utf-8")
        (pdir / "config.xml").write_bytes((root / "exe" / "configuration_china.xml").read_bytes())
    return config.PATHS.profiles / pid


def _seed_build(pid: str, bid: str, created_at: str, content: bytes = b"xml") -> Path:
    bdir = config.PATHS.profiles / pid / "builds" / bid
    (bdir / "xml").mkdir(parents=True, exist_ok=True)
    (bdir / "xml" / "data.xml").write_bytes(content)
    (bdir / "manifest.json").write_text(
        json.dumps({"build_id": bid, "profile_id": pid, "status": "success", "created_at": created_at, "xml_dir": str(bdir / "xml")}),
        encoding="utf-8",
    )
    return bdir


def _seed_run(pid: str, rid: str, *, with_db: bool = True, status: str = "success") -> Path:
    rdir = config.PATHS.profiles / pid / "runs" / rid
    rdir.mkdir(parents=True, exist_ok=True)
    db_dir = rdir / "database_basexdb"
    if with_db:
        db_dir.mkdir(exist_ok=True)
        (db_dir / "tbl.basex").write_bytes(b"basex")
    (rdir / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": rid,
                "profile_id": pid,
                "status": status,
                "created_at": "2026-01-01T00:00:00+00:00",
                "db": str(db_dir) if with_db else "",
                "run_dir": str(rdir),
                "find_path": False,
            }
        ),
        encoding="utf-8",
    )
    db.init_db()
    with db.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO runs(id, profile_id, status, db_path, meta) VALUES(?,?,?,?,?)",
            (rid, pid, status, str(db_dir) if with_db else "", json.dumps({"run_id": rid})),
        )
    return rdir


def _router_test_app() -> FastAPI:
    test_app = FastAPI()

    def auth(request: Request) -> None:
        host = request.client.host if request.client else ""
        if not is_local_client(host):
            raise HTTPException(403, "local only")

    storage_api.register_storage_routes(test_app, auth)
    return test_app


# --------------------------------------------------------------------------- standalone router tests
def test_router_auth_origin_and_forwarded_spoof_rejected() -> None:
    _setup_model_and_profile("p1")
    test_app = _router_test_app()
    remote = TestClient(test_app, base_url="http://127.0.0.1", client=("203.0.113.10", 50000))
    local = TestClient(test_app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))

    # Remote client (even with X-Forwarded-For spoof) rejected with 403 local_only on all 3 endpoints
    spoof = {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"}
    for method, path, body in (
        ("GET", "/api/storage", None),
        ("POST", "/api/storage/cleanup", {"dry_run": True}),
        ("DELETE", "/api/runs/r1", {"confirm_run_id": "r1"}),
    ):
        resp = remote.request(method, path, json=body, headers=spoof)
        assert resp.status_code == 403, (method, path, resp.text)
        payload = resp.json()
        assert payload["code"] == "local_only"
        assert payload["detail"] == "此操作只能在运行模型的电脑上进行。"

    # Local remote-delete without body still returns 403 when untrusted origin/fetch-site
    for bad_headers in (
        {"Origin": "https://untrusted.example"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Referer": "https://evil.example/page"},
    ):
        r_clean = local.post("/api/storage/cleanup", json={"dry_run": True}, headers=bad_headers)
        assert r_clean.status_code == 403 and r_clean.json()["code"] == "local_only"
        r_del = local.request("DELETE", "/api/runs/r1", headers=bad_headers)
        assert r_del.status_code == 403 and r_del.json()["code"] == "local_only"

    untrusted_host = TestClient(test_app, base_url="http://untrusted.example", client=("127.0.0.1", 50000))
    assert untrusted_host.post("/api/storage/cleanup", json={"dry_run": True}).status_code == 403
    assert untrusted_host.request("DELETE", "/api/runs/r1", json={"confirm_run_id": "r1"}).status_code == 403

    # Trusted local Origin succeeds
    ok_clean = local.post(
        "/api/storage/cleanup",
        json={},
        headers={"Origin": "http://localhost:5173", "Sec-Fetch-Site": "same-site"},
    )
    assert ok_clean.status_code == 200 and ok_clean.json()["data"]["dry_run"] is True


def test_router_cleanup_validation_partial_and_run_delete_flow(monkeypatch) -> None:
    _setup_model_and_profile("p1")
    monkeypatch.setattr(config.SETTINGS, "max_builds", 1)
    test_app = _router_test_app()
    local = TestClient(test_app, client=("127.0.0.1", 50000))

    _seed_build("p1", "b1", "2026-01-01T00:00:00+00:00", b"1" * 40)
    b2 = _seed_build("p1", "b2", "2026-01-02T00:00:00+00:00", b"2" * 50)
    _seed_build("p1", "b3", "2026-01-03T00:00:00+00:00", b"3" * 60)

    # Stats check
    st = local.get("/api/storage")
    assert st.status_code == 200
    assert st.json()["ok"] is True
    assert st.json()["data"]["profiles"][0]["build_count"] == 3

    # Reject client-supplied paths/candidates & invalid inputs
    assert local.post("/api/storage/cleanup", json={"dry_run": False}).status_code == 400
    assert local.post("/api/storage/cleanup", json={"dry_run": "false"}).status_code == 400
    assert local.post("/api/storage/cleanup", json={"dry_run": True, "paths": [str(b2)]}).status_code == 400
    assert local.post("/api/storage/cleanup", content=b"{bad", headers={"Content-Type": "application/json"}).status_code == 400

    # Preview defaults to dry_run=True
    prev = local.post("/api/storage/cleanup", json={"profile_id": "p1"})
    assert prev.status_code == 200
    pdata = prev.json()["data"]
    assert pdata["dry_run"] is True
    assert [c["build_id"] for c in pdata["candidates"]] == ["b1", "b2"]

    # Partial failure (lock file in b2) returns HTTP 200 complete=False
    with open(b2 / "xml" / "data.xml", "rb"):
        exec_resp = local.post("/api/storage/cleanup", json={"dry_run": False, "preview_id": pdata["preview_id"], "profile_id": "p1"})
    assert exec_resp.status_code == 200
    edata = exec_resp.json()["data"]
    assert edata["complete"] is False
    assert edata["deleted"] == [{"profile_id": "p1", "build_id": "b1"}]
    assert len(edata["failed"]) == 1 and edata["failed"][0]["build_id"] == "b2" and edata["failed"][0]["reason"]

    # Replay same preview_id -> 409 preview_stale
    replay = local.post("/api/storage/cleanup", json={"dry_run": False, "preview_id": pdata["preview_id"], "profile_id": "p1"})
    assert replay.status_code == 409
    assert replay.json() == {"detail": "内容或保留设置已变化，请重新预览。", "code": "preview_stale"}

    # Run deletion: confirm_required, run_not_found, real agent_report run_referenced, then clean delete
    assert local.request("DELETE", "/api/runs/r_missing").status_code == 400
    assert local.request("DELETE", "/api/runs/r_missing", json={"confirm_run_id": "wrong"}).status_code == 400
    r404 = local.request("DELETE", "/api/runs/r_missing", json={"confirm_run_id": "r_missing"})
    assert r404.status_code == 404 and r404.json()["code"] == "run_not_found"

    r1 = _seed_run("p1", "r1")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO results(id, run_id, name, path, rows) VALUES(?,?,?,?,?)",
            ("res-r1", "r1", "CO2", str(r1 / "results" / "res-r1.csv"), 1),
        )
    real_rep = agent_reports.create_report(
        question="q",
        evidence=[{"id": "E01", "result_id": "res-r1", "value": 12.3, "unit": "Mt", "year": 2025}],
    )
    report_id = real_rep["report_id"]
    archive = config.PATHS.data / "agent" / "reports" / f"{report_id}.json"
    archive_before = archive.read_bytes()
    protected_before = {path.relative_to(r1): path.read_bytes() for path in r1.rglob("*") if path.is_file()}
    delete_request = {"confirm_run_id": "r1"}
    with jobs.MANAGER.maintenance_gate("settings", "migrating"):
        busy = local.request("DELETE", "/api/runs/r1", json=delete_request)
        assert busy.status_code == 409
        assert busy.json() == {"detail": "环境维护中，请结束后再操作。", "code": "busy"}

    ref_resp = local.request("DELETE", "/api/runs/r1", json=delete_request)
    assert ref_resp.status_code == 409
    assert ref_resp.json() == {
        "detail": f"报告 {report_id} 引用了本次运行，请保留其数据来源。",
        "code": "run_referenced",
        "reports": [{"report_id": report_id}],
    }

    r2 = _seed_run("p1", "r2")
    external_result = config.PATHS.data / "external.csv"
    external_result.write_bytes(b"result outside the run\r\n")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO results(id, run_id, name, path) VALUES(?,?,?,?)",
            ("res-r2", "r2", "export", str(external_result)),
        )
    ok_del = local.request("DELETE", "/api/runs/r2", json={"confirm_run_id": "r2"})
    assert ok_del.status_code == 200
    assert ok_del.json() == {"ok": True, "data": {"run_id": "r2", "deleted": True}}
    assert not r2.exists()
    assert db.get_row("SELECT id FROM runs WHERE id = 'r2'") is None
    assert db.get_row("SELECT id FROM results WHERE id = 'res-r2'") is None
    assert db.get_row("SELECT run_id FROM results WHERE id = 'res-r1'") == {"run_id": "r1"}
    assert {path.relative_to(r1): path.read_bytes() for path in r1.rglob("*") if path.is_file()} == protected_before
    assert external_result.read_bytes() == b"result outside the run\r\n"
    assert archive.read_bytes() == archive_before



# --------------------------------------------------------------------------- full api.app integration tests
def test_full_app_wiring_preserves_health_and_chat_models_and_guards_settings(tmp_path: Path, monkeypatch) -> None:
    _setup_model_and_profile("p1")
    _seed_run("p1", "r1")
    _seed_build("p1", "b1", "2026-01-01T00:00:00+00:00")
    _seed_build("p1", "b2", "2026-01-02T00:00:00+00:00")

    local = TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    remote = TestClient(api.app, base_url="http://127.0.0.1", client=("203.0.113.10", 50000))

    # Concurrent /health network and /chat/models edits are preserved
    health = local.get("/api/health")
    assert health.status_code == 200
    assert "network" in health.json()["data"]
    models_resp = local.post("/api/chat/models", json={})
    assert models_resp.status_code == 400 and models_resp.json()["code"] == "llm_config"

    # Storage routes are wired on api.app with _require_local
    assert remote.get("/api/storage").status_code == 403
    assert local.get("/api/storage").status_code == 200

    # Invalid max_builds / max_runs_kept rejected with 400 invalid_input
    for bad_body in ({"max_builds": -1}, {"max_builds": True}, {"max_runs_kept": -2}):
        bad = local.put("/api/settings", json=bad_body)
        assert bad.status_code == 400 and bad.json()["code"] == "invalid_input"

    # Changing max_builds invalidates issued preview token
    prev = local.post("/api/storage/cleanup", json={"dry_run": True}).json()["data"]
    upd = local.put("/api/settings", json={"max_builds": 1})
    assert upd.status_code == 200 and upd.json()["data"]["max_builds"] == 1
    stale = local.post("/api/storage/cleanup", json={"dry_run": False, "preview_id": prev["preview_id"]})
    assert stale.status_code == 409 and stale.json()["code"] == "preview_stale"

    # While a normal job is running, theme updates succeed, but path/tool/retention updates return 409 busy
    started = threading.Event()
    release = threading.Event()
    job = jobs.MANAGER.submit("run", "busy-run", lambda _j: (started.set(), release.wait(5))[1], profile_id="p1")
    assert started.wait(timeout=3)
    try:
        assert local.put("/api/settings", json={"theme": "dark"}).status_code == 200
        for protected_body in (
            {"max_builds": 3},
            {"max_runs_kept": 10},
            {"gcam_root": str(tmp_path / "other_model")},
            {"data_dir": str(tmp_path / "other_data")},
        ):
            r_busy = local.put("/api/settings", json=protected_body)
            assert r_busy.status_code == 409 and r_busy.json()["code"] == "busy"
        # Preview remains available while busy, execution returns 409 busy
        p_during = local.post("/api/storage/cleanup", json={"dry_run": True})
        assert p_during.status_code == 200
        exec_busy = local.post(
            "/api/storage/cleanup",
            json={"dry_run": False, "preview_id": p_during.json()["data"]["preview_id"]},
        )
        assert exec_busy.status_code == 409 and exec_busy.json()["code"] == "busy"
        del_busy = local.request("DELETE", "/api/runs/r1", json={"confirm_run_id": "r1"})
        assert del_busy.status_code == 409 and del_busy.json()["code"] == "busy"
    finally:
        release.set()
        deadline = time.monotonic() + 5
        while job.finished_at is None and time.monotonic() < deadline:
            time.sleep(0.01)


def test_maintenance_and_download_lease_block_normal_entry_points_with_409_busy(tmp_path: Path, monkeypatch) -> None:
    _setup_model_and_profile("p1")
    _seed_run("p1", "r1")
    _seed_run("p1", "r2")
    local = TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))

    # 1) Synchronous maintenance (e.g. PUT /api/settings data_dir migration) blocks run (incl dry_run), build, query, cleanup, delete
    mig_entered = threading.Event()
    mig_release = threading.Event()
    real_migrate = api.migrate_data_dir

    def slow_migrate(old_d, new_d):
        mig_entered.set()
        mig_release.wait(timeout=5)
        return real_migrate(old_d, new_d)

    monkeypatch.setattr(api, "migrate_data_dir", slow_migrate)
    new_data = tmp_path / "migrated_data"
    mig_result = {}

    def do_migrate():
        mig_result["resp"] = local.put("/api/settings", json={"data_dir": str(new_data)})

    mig_thread = threading.Thread(target=do_migrate)
    mig_thread.start()
    assert mig_entered.wait(timeout=3)
    try:
        # Read-only preflight, storage stats, runs list, jobs list, cleanup preview stay available!
        assert local.get("/api/storage").status_code == 200
        assert local.get("/api/profiles/p1/run-preflight").status_code == 200
        assert local.get("/api/runs").status_code == 200
        assert local.get("/api/jobs").status_code == 200
        p_ro = local.post("/api/storage/cleanup", json={"dry_run": True})
        assert p_ro.status_code == 200

        # Normal run (including dry_run=True), build, query, settings, cleanup exec, delete_run all return 409 busy!
        for method, url, body in (
            ("POST", "/api/profiles/p1/run", {"dry_run": True}),
            ("POST", "/api/profiles/p1/run", {}),
            ("POST", "/api/profiles/p1/build", {}),
            ("POST", "/api/runs/r1/query", {"query_ids": ["q0001"]}),
            ("PUT", "/api/settings", {"max_builds": 5}),
            ("POST", "/api/storage/cleanup", {"dry_run": False, "preview_id": p_ro.json()["data"]["preview_id"]}),
            ("DELETE", "/api/runs/r2", {"confirm_run_id": "r2"}),
        ):
            resp = local.request(method, url, json=body)
            assert resp.status_code == 409, (method, url, resp.status_code, resp.text)
            assert resp.json()["code"] == "busy"
    finally:
        mig_release.set()
        mig_thread.join(timeout=5)

    assert mig_result["resp"].status_code == 200

    # 2) Future download job lease blocks run/build/query/settings/cleanup/delete until finished
    dl_entered = threading.Event()
    dl_release = threading.Event()
    activated = []

    def dl_fn(job: jobs.Job):
        dl_entered.set()
        with jobs.MANAGER.maintenance_gate("settings", "activate", lease_token=job.lease_token):
            activated.append("ok")
        dl_release.wait(timeout=5)
        return {"outcome": "complete"}

    dl_job = jobs.MANAGER.submit_download("download r", dl_fn)
    assert dl_entered.wait(timeout=3)
    assert activated == ["ok"]
    try:
        for method, url, body in (
            ("POST", "/api/profiles/p1/run", {"dry_run": True}),
            ("POST", "/api/profiles/p1/build", {}),
            ("POST", "/api/runs/r1/query", {"query_ids": ["q0001"]}),
            ("PUT", "/api/settings", {"max_builds": 2}),
            ("DELETE", "/api/runs/r2", {"confirm_run_id": "r2"}),
        ):
            resp = local.request(method, url, json=body)
            assert resp.status_code == 409 and resp.json()["code"] == "busy"
    finally:
        dl_release.set()
        deadline = time.monotonic() + 5
        while dl_job.finished_at is None and time.monotonic() < deadline:
            time.sleep(0.01)

    # Once download job completes, normal dry_run submission works again
    ok_run = local.post("/api/profiles/p1/run", json={"dry_run": True})
    assert ok_run.status_code == 200
    jid = ok_run.json()["data"]["id"]
    deadline = time.monotonic() + 5
    while (j := jobs.MANAGER.get(jid)) is not None and j.finished_at is None and time.monotonic() < deadline:
        time.sleep(0.01)


def test_http_concurrent_admission_run_vs_delete_run() -> None:
    _setup_model_and_profile("p1")
    _seed_run("p1", "r_keep")
    local = TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))

    for idx in range(10):
        rid = f"r_race_{idx}"
        _seed_run("p1", rid)
        barrier = threading.Barrier(2)
        results: dict[str, tuple[int, dict]] = {}

        def submit_dry_run():
            barrier.wait()
            resp = local.post("/api/profiles/p1/run", json={"dry_run": True})
            results["run"] = (resp.status_code, resp.json())
            if resp.status_code == 200:
                jid = resp.json()["data"]["id"]
                deadline = time.monotonic() + 5
                while (j := jobs.MANAGER.get(jid)) is not None and j.finished_at is None and time.monotonic() < deadline:
                    time.sleep(0.005)

        def submit_delete():
            barrier.wait()
            resp = local.request("DELETE", f"/api/runs/{rid}", json={"confirm_run_id": rid})
            results["delete"] = (resp.status_code, resp.json())

        t1 = threading.Thread(target=submit_dry_run)
        t2 = threading.Thread(target=submit_delete)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        # They can either serialize cleanly (one finishes before the other checks) OR one rejects with 409 busy;
        # what must NEVER happen is unexpected 500 or uncaught race!
        assert results["run"][0] in (200, 409)
        assert results["delete"][0] in (200, 404, 409)
        if results["run"][0] == 409:
            assert results["run"][1]["code"] == "busy"
        if results["delete"][0] == 409:
            assert results["delete"][1]["code"] in ("busy", "delete_blocked")


def test_early_maintenance_guard_returns_409_busy_when_profiles_and_db_moved_or_incompatible(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _setup_model_and_profile("p1")
    _seed_run("p1", "r1", with_db=True, status="success")
    local = TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))

    # Spy that preflight/profile lookup is NOT invoked during early maintenance rejection
    preflight_calls = {"n": 0}
    real_preflight = api.preflight.check_profile

    def spy_preflight(*args, **kwargs):
        preflight_calls["n"] += 1
        return real_preflight(*args, **kwargs)

    monkeypatch.setattr(api.preflight, "check_profile", spy_preflight)

    moved_dir = tmp_path / "temp_moved_data"
    moved_dir.mkdir()
    profiles_dir = config.PATHS.profiles
    db_file = db.db_path()

    # 1) Hold maintenance_gate and temporarily move profiles + studio.db away (simulating mid-migration)
    with jobs.MANAGER.maintenance_gate("settings", "migrating"):
        os.rename(profiles_dir, moved_dir / "profiles")
        os.rename(db_file, moved_dir / "studio.db")
        try:
            for method, url, body in (
                ("POST", "/api/profiles/p1/build", {}),
                ("POST", "/api/profiles/p1/run", {}),
                ("POST", "/api/profiles/p1/run", {"dry_run": True}),
                ("POST", "/api/runs/r1/query", {"query_ids": ["q0001"]}),
            ):
                resp = local.request(method, url, json=body)
                assert resp.status_code == 409, (method, url, resp.status_code, resp.text)
                assert resp.json()["code"] == "busy"

            # 2) Incompatible/corrupt studio.db & missing ids during maintenance MUST still return 409 busy
            db_file.write_bytes(b"incompatible-v0-db-bytes")
            for method, url, body in (
                ("POST", "/api/profiles/missing_pid/build", {}),
                ("POST", "/api/profiles/missing_pid/run", {"dry_run": True}),
                ("POST", "/api/runs/missing_rid/query", {"query_ids": ["q0001"]}),
            ):
                resp = local.request(method, url, json=body)
                assert resp.status_code == 409, (method, url, resp.status_code, resp.text)
                assert resp.json()["code"] == "busy"
            db_file.unlink()
        finally:
            os.rename(moved_dir / "profiles", profiles_dir)
            os.rename(moved_dir / "studio.db", db_file)

    assert preflight_calls["n"] == 0

    # 3) Active download lease with profiles/DB temporarily unavailable -> 409 busy on all 3 routes
    dl_entered = threading.Event()
    dl_release = threading.Event()

    def hold_dl(_job: jobs.Job):
        dl_entered.set()
        dl_release.wait(timeout=5)
        return {"outcome": "complete"}

    dl_job = jobs.MANAGER.submit_download("install gcam", hold_dl)
    assert dl_entered.wait(timeout=3)
    os.rename(profiles_dir, moved_dir / "profiles")
    os.rename(db_file, moved_dir / "studio.db")
    try:
        for method, url, body in (
            ("POST", "/api/profiles/p1/build", {}),
            ("POST", "/api/profiles/p1/run", {}),
            ("POST", "/api/runs/r1/query", {"query_ids": ["q0001"]}),
        ):
            resp = local.request(method, url, json=body)
            assert resp.status_code == 409 and resp.json()["code"] == "busy"
    finally:
        os.rename(moved_dir / "profiles", profiles_dir)
        os.rename(moved_dir / "studio.db", db_file)
        dl_release.set()
        deadline = time.monotonic() + 5
        while dl_job.finished_at is None and time.monotonic() < deadline:
            time.sleep(0.01)

    # 4) Concurrent race: maintenance_gate acquired mid-flight during preflight moves profiles away -> 409 busy (not 404/500)
    gate_ctx = None

    def preflight_then_lose_profile(pid: str, **kwargs):
        nonlocal gate_ctx
        gate_ctx = jobs.MANAGER.maintenance_gate("settings", "late-migrate")
        gate_ctx.__enter__()
        shutil.move(str(profiles_dir), str(moved_dir / "profiles"))
        raise FileNotFoundError(f"Profile disappeared mid-preflight: {pid}")

    monkeypatch.setattr(api.preflight, "check_profile", preflight_then_lose_profile)
    try:
        race_resp = local.post("/api/profiles/p1/run", json={"dry_run": True})
        assert race_resp.status_code == 409 and race_resp.json()["code"] == "busy"
    finally:
        if (moved_dir / "profiles").exists() and not profiles_dir.exists():
            shutil.move(str(moved_dir / "profiles"), str(profiles_dir))
        if gate_ctx is not None:
            gate_ctx.__exit__(None, None, None)
        monkeypatch.setattr(api.preflight, "check_profile", real_preflight)

    # 5) Normal compute job running (NO maintenance) still allows queuing build/run/query, while blocking maintenance/download
    n_started = threading.Event()
    n_release = threading.Event()
    n_job = jobs.MANAGER.submit("run", "normal-compute", lambda _j: (n_started.set(), n_release.wait(5))[1], profile_id="p1")
    assert n_started.wait(timeout=3)
    queued_jobs = []
    try:
        # Maintenance & download still blocked with 409 busy
        with pytest.raises(jobs.ManagerBusyError):
            jobs.MANAGER.submit_download("blocked-dl", lambda _j: None)
        del_blocked = local.request("DELETE", "/api/runs/r1", json={"confirm_run_id": "r1"})
        assert del_blocked.status_code == 409 and del_blocked.json()["code"] == "busy"

        # Normal build / dry-run / query queue behind the normal job
        for method, url, body in (
            ("POST", "/api/profiles/p1/build", {}),
            ("POST", "/api/profiles/p1/run", {"dry_run": True}),
            ("POST", "/api/runs/r1/query", {"query_ids": ["q0001"]}),
        ):
            q_resp = local.request(method, url, json=body)
            assert q_resp.status_code == 200, (method, url, q_resp.text)
            queued_jobs.append(q_resp.json()["data"]["id"])
    finally:
        for qid in queued_jobs:
            jobs.MANAGER.cancel(qid)
        n_release.set()
        deadline = time.monotonic() + 5
        while any(
            (j := jobs.MANAGER.get(jid)) is not None and j.finished_at is None
            for jid in [n_job.id, *queued_jobs]
        ) and time.monotonic() < deadline:
            time.sleep(0.01)


def test_http_delete_run_mid_purge_failure_preserves_bytes_and_api_visibility(monkeypatch) -> None:
    from backend.app.services import storage_safety

    _setup_model_and_profile("p1")
    r_dir = _seed_run("p1", "r_http_fail", with_db=True, status="success")
    early_bytes = b"colA,colB\n1,2\n" * 15
    late_bytes = b"colC,colD\n3,4\n" * 20
    (r_dir / "early.csv").write_bytes(early_bytes)
    (r_dir / "z_late.csv").write_bytes(late_bytes)
    expected_snapshot = {
        p.relative_to(r_dir).as_posix(): p.read_bytes()
        for p in sorted(r_dir.rglob("*"))
        if p.is_file()
    }

    local = TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    real_unlink = storage_safety.os.unlink
    state: dict[str, object] = {"first_done": False}

    def fail_after_first(path, *args, **kwargs):
        p_norm = str(path).replace("\\", "/")
        if ".storage-staging" in p_norm and "/purge/" in p_norm:
            if not state["first_done"]:
                state["first_done"] = True
                return real_unlink(path, *args, **kwargs)
            with open(path, "rb"):
                return real_unlink(path, *args, **kwargs)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(storage_safety.os, "unlink", fail_after_first)
    resp = local.request("DELETE", "/api/runs/r_http_fail", json={"confirm_run_id": "r_http_fail"})
    monkeypatch.setattr(storage_safety.os, "unlink", real_unlink)

    assert resp.status_code == 409
    assert resp.json() == {
        "detail": "该运行无法安全删除，请检查文件占用或路径。",
        "code": "delete_blocked",
    }
    assert state["first_done"] is True
    assert {
        p.relative_to(r_dir).as_posix(): p.read_bytes()
        for p in sorted(r_dir.rglob("*"))
        if p.is_file()
    } == expected_snapshot

    # Run remains visible via GET /api/runs/{run_id} and GET /api/storage
    detail = local.get("/api/runs/r_http_fail")
    assert detail.status_code == 200
    assert detail.json()["data"]["run_id"] == "r_http_fail"
    def snapshot_data():
        root = config.PATHS.data
        return {path.relative_to(root): path.read_bytes() if path.is_file() else None for path in root.rglob("*")}

    staging = config.PATHS.data / ".storage-staging"
    assert list(staging.glob("*/journal.json"))
    before = snapshot_data()
    st = local.get("/api/storage")
    assert st.status_code == 200 and st.json()["data"]["complete"] is False
    assert snapshot_data() == before
    preview = local.post("/api/storage/cleanup", json={"dry_run": True})
    assert preview.status_code == 200 and preview.json()["data"]["candidates"] == []
    assert preview.json()["data"]["warnings"] == ["存在待恢复的存储操作，已保守跳过构建清理。"]
    assert snapshot_data() == before

    # Route registration performs the same recovery as backend startup.
    _router_test_app()
    assert not staging.exists()
    st = local.get("/api/storage")
    assert st.status_code == 200 and st.json()["data"]["complete"] is True


def test_full_app_maintenance_busy_vs_legacy_stale_revision() -> None:
    profile = _setup_model_and_profile("p1")
    local = TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    previous_revision = api.scenario_config.revision((profile / "config.xml").read_bytes())
    config_xml = profile / "config.xml"
    config_xml.write_bytes(config_xml.read_bytes().replace(b">Ref<", b">Updated<"))
    before_jobs = jobs.MANAGER.list()

    with jobs.MANAGER.maintenance_gate("settings", "migrating"):
        for path, body in (
            ("/api/profiles/unknown/build", {}),
            ("/api/profiles/unknown/run", {"config_revision": previous_revision}),
            ("/api/runs/unknown/query", {"query_ids": ["q0001"]}),
            ("/api/profiles/p1/run", {"config_revision": previous_revision}),
        ):
            response = local.post(path, json=body)
            assert response.status_code == 409
            assert response.json() == {"detail": "环境维护中，请结束后再提交任务。", "code": "busy"}
        cleanup = local.post("/api/storage/cleanup", json={"dry_run": False, "preview_id": "expired"})
        assert cleanup.status_code == 409
        assert cleanup.json() == {"detail": "环境维护中，请结束后再操作。", "code": "busy"}

    stale = local.post("/api/profiles/p1/run", json={"config_revision": previous_revision})
    assert stale.status_code == 409
    assert stale.json() == {"detail": "主配置在预检后已更新，请重新检查后再提交正式运行。"}
    assert jobs.MANAGER.list() == before_jobs
