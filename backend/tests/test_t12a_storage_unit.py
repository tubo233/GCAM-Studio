"""Unit and concurrency tests for A4 storage accounting, cleanup, deletion, and manager gate."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import config, db
from backend.app.services import jobs, profiles, r_build, storage


def _seed_profile(pid: str = "p1") -> Path:
    pdir = config.PATHS.profiles / pid
    (pdir / "builds").mkdir(parents=True, exist_ok=True)
    (pdir / "runs").mkdir(parents=True, exist_ok=True)
    (pdir / "overlay").mkdir(parents=True, exist_ok=True)
    (pdir / "snapshots").mkdir(parents=True, exist_ok=True)
    (pdir / "profile.json").write_text(json.dumps({"id": pid, "name": pid}), encoding="utf-8")
    (pdir / "config.xml").write_text("<Configuration><Strings/><Bools/><Ints/></Configuration>", encoding="utf-8")
    return pdir


def _seed_build(
    pid: str,
    bid: str,
    *,
    status: str = "success",
    created_at: str = "2026-01-01T00:00:00+00:00",
    reused_baseline: bool = False,
    files: dict[str, bytes] | None = None,
    manifest_override: dict | None = None,
) -> Path:
    bdir = config.PATHS.profiles / pid / "builds" / bid
    xml_dir = bdir / "xml"
    xml_dir.mkdir(parents=True, exist_ok=True)
    if files is not None:
        for rel, data in files.items():
            target = bdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    manifest = {
        "build_id": bid,
        "profile_id": pid,
        "created_at": created_at,
        "status": status,
        "reused_baseline": reused_baseline,
        "xml_dir": str(config.PATHS.baseline_xml if reused_baseline else xml_dir),
    }
    if manifest_override is not None:
        manifest.update(manifest_override)
    (bdir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return bdir


def _seed_run(
    pid: str,
    rid: str,
    *,
    status: str = "success",
    build_id: str = "",
    xml_dir: str = "",
    extra_manifest: dict | None = None,
    config_xml: str | None = None,
    files: dict[str, bytes] | None = None,
    in_sqlite: bool = False,
) -> Path:
    rdir = config.PATHS.profiles / pid / "runs" / rid
    rdir.mkdir(parents=True, exist_ok=True)
    if files is not None:
        for rel, data in files.items():
            target = rdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    if config_xml is not None:
        (rdir / "configuration.xml").write_text(config_xml, encoding="utf-8")
    manifest = {
        "run_id": rid,
        "profile_id": pid,
        "status": status,
        "created_at": "2026-01-05T00:00:00+00:00",
        "build_id": build_id,
        "xml_dir": xml_dir,
        "run_dir": str(rdir),
    }
    if extra_manifest:
        manifest.update(extra_manifest)
    (rdir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    if in_sqlite:
        db.init_db()
        with db.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO runs(id, profile_id, status, build_id, config_path, db_path, log_path, meta) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    rid,
                    pid,
                    status,
                    build_id,
                    str(rdir / "configuration.xml") if config_xml else "",
                    str(rdir / "database_basexdb"),
                    str(rdir / "gcam.log"),
                    json.dumps(manifest, ensure_ascii=False),
                ),
            )
    return rdir


def _make_junction(link_path: Path, target_path: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"mklink /J unavailable: {proc.stderr or proc.stdout}")


# --------------------------------------------------------------------------- manager gate & concurrency
def test_manager_gate_mutual_exclusion_and_download_lease() -> None:
    mgr = jobs.JobManager()
    entered = threading.Event()
    release = threading.Event()
    cleanup_done = threading.Event()

    def slow_job(job: jobs.Job):
        entered.set()
        try:
            release.wait(timeout=5)
        finally:
            time.sleep(0.05)
            cleanup_done.set()
        return {"ok": True}

    j1 = mgr.submit("run", "normal-1", slow_job, profile_id="p1")
    assert entered.wait(timeout=3)

    # Normal jobs still queue behind one another
    j2 = mgr.submit("build", "normal-2", lambda _j: {"ok": True}, profile_id="p1")
    assert j2.status == "queued"

    # Cancellation requested while still in finally cleanup must STILL block maintenance
    assert mgr.cancel(j1.id) is True
    with pytest.raises(jobs.ManagerBusyError) as exc_m:
        with mgr.maintenance_gate("cleanup", "test"):
            pass
    assert exc_m.value.status_code == 409
    assert exc_m.value.code == "busy"

    with pytest.raises(jobs.ManagerBusyError):
        mgr.submit_download("dl", lambda _j: None)

    release.set()
    deadline = time.monotonic() + 5
    while (j1.finished_at is None or j2.finished_at is None) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert cleanup_done.is_set()
    assert j1.status == "cancelled"
    assert j2.status == "success"

    # Maintenance gate blocks normal submit & nested maintenance, and cleans up on exit
    with mgr.maintenance_gate("settings", "switch") as token:
        assert token
        with pytest.raises(jobs.ManagerBusyError) as exc_s:
            mgr.submit("run", "blocked", lambda _j: None)
        assert exc_s.value.status_code == 409
        assert exc_s.value.code == "busy"
        with pytest.raises(jobs.ManagerBusyError):
            with mgr.maintenance_gate("cleanup", "nested"):
                pass

    # Download precheck failure must release the lease
    with pytest.raises(ValueError, match="bad-target"):
        mgr.submit_download("dl-fail", lambda _j: None, precheck=lambda: (_ for _ in ()).throw(ValueError("bad-target")))
    assert mgr.is_idle()

    # Download job holds lease until final cleanup, allows self-lease component switch, blocks bogus tokens
    dl_started = threading.Event()
    dl_release = threading.Event()
    switched = []

    def dl_work(job: jobs.Job):
        dl_started.set()
        assert "lease_token" not in job.to_dict()
        assert "_lease_token" not in job.to_dict()
        assert job.lease_token
        with mgr.maintenance_gate("settings", "activate", lease_token=job.lease_token):
            switched.append("activated")
        dl_release.wait(timeout=5)
        return {"outcome": "complete"}

    dl_job = mgr.submit_download("download r", dl_work)
    assert dl_started.wait(timeout=3)
    assert switched == ["activated"]

    with pytest.raises(jobs.ManagerBusyError):
        mgr.submit("run", "blocked-by-dl", lambda _j: None)
    with pytest.raises(jobs.ManagerBusyError):
        with mgr.maintenance_gate("settings", "forged", lease_token="wrong-token"):
            pass
    with pytest.raises(jobs.ManagerBusyError):
        with mgr.maintenance_gate("settings", "empty", lease_token=""):
            pass

    dl_release.set()
    deadline = time.monotonic() + 5
    while dl_job.finished_at is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert dl_job.status == "success"
    assert mgr.is_idle()

    # Expired lease token cannot bypass anything after download finished
    with pytest.raises(jobs.ManagerBusyError):
        with mgr.maintenance_gate("settings", "stale", lease_token=dl_job.lease_token):
            pass

    # Even when a normal job is running, a stale lease token cannot bypass it
    n_started = threading.Event()
    n_release = threading.Event()
    n_job = mgr.submit("run", "normal", lambda _j: (n_started.set(), n_release.wait(5))[1])
    assert n_started.wait(timeout=3)
    with pytest.raises(jobs.ManagerBusyError):
        with mgr.maintenance_gate("settings", "bypass", lease_token=dl_job.lease_token):
            pass
    n_release.set()
    deadline = time.monotonic() + 5
    while n_job.finished_at is None and time.monotonic() < deadline:
        time.sleep(0.01)


def test_concurrent_admission_race_strict_mutual_exclusion() -> None:
    mgr = jobs.JobManager()
    for _ in range(15):
        barrier = threading.Barrier(4)
        outcomes: dict[str, str] = {}
        gate_hold = threading.Event()

        def try_run():
            barrier.wait()
            try:
                j = mgr.submit("run", "race-run", lambda _j: time.sleep(0.02))
                outcomes["run"] = "admitted"
                deadline = time.monotonic() + 3
                while j.finished_at is None and time.monotonic() < deadline:
                    time.sleep(0.005)
            except jobs.ManagerBusyError:
                outcomes["run"] = "busy"

        def try_build():
            barrier.wait()
            try:
                j = mgr.submit("build", "race-build", lambda _j: time.sleep(0.02))
                outcomes["build"] = "admitted"
                deadline = time.monotonic() + 3
                while j.finished_at is None and time.monotonic() < deadline:
                    time.sleep(0.005)
            except jobs.ManagerBusyError:
                outcomes["build"] = "busy"

        def try_query():
            barrier.wait()
            try:
                j = mgr.submit("query", "race-query", lambda _j: time.sleep(0.02))
                outcomes["query"] = "admitted"
                deadline = time.monotonic() + 3
                while j.finished_at is None and time.monotonic() < deadline:
                    time.sleep(0.005)
            except jobs.ManagerBusyError:
                outcomes["query"] = "busy"

        def try_maint():
            barrier.wait()
            try:
                with mgr.maintenance_gate("cleanup", "race-maint"):
                    outcomes["maint"] = "admitted"
                    gate_hold.wait(timeout=0.05)
            except jobs.ManagerBusyError:
                outcomes["maint"] = "busy"

        threads = [
            threading.Thread(target=try_run),
            threading.Thread(target=try_build),
            threading.Thread(target=try_query),
            threading.Thread(target=try_maint),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        normal_admitted = any(outcomes[k] == "admitted" for k in ("run", "build", "query"))
        maint_admitted = outcomes["maint"] == "admitted"
        assert not (normal_admitted and maint_admitted), f"Race allowed both! {outcomes}"
        assert normal_admitted or maint_admitted



# --------------------------------------------------------------------------- stats & hardlinks
def test_storage_stats_hardlinks_and_unreadable_disk(tmp_path: Path, monkeypatch) -> None:
    _seed_profile("p1")
    monkeypatch.setattr(config.SETTINGS, "max_builds", 2)
    monkeypatch.setattr(config.SETTINGS, "max_runs_kept", 1)

    outside_file = tmp_path / "external_gcamdata.csv"
    outside_file.write_bytes(b"E" * 1000)

    # b1 (oldest, candidate): 100 unique bytes + 1000 external hardlink bytes + manifest
    b1 = _seed_build("p1", "b1", created_at="2026-01-01T00:00:00+00:00", files={"xml/u1.xml": b"1" * 100})
    os.link(outside_file, b1 / "gcamdata_link.csv")
    b1_manifest_size = (b1 / "manifest.json").stat().st_size

    # b2 (retained, candidate if max_builds=1, kept when max_builds=2) + shared internal hardlink with b1
    b2 = _seed_build("p1", "b2", created_at="2026-01-02T00:00:00+00:00", files={"xml/u2.xml": b"2" * 200})
    shared_kept = b2 / "xml" / "shared_with_kept.xml"
    shared_kept.write_bytes(b"S" * 400)
    os.link(shared_kept, b1 / "xml" / "shared_with_kept.xml")

    # b3 (newest, kept)
    _seed_build("p1", "b3", created_at="2026-01-03T00:00:00+00:00", files={"xml/u3.xml": b"3" * 300})

    # Two runs (over max_runs_kept=1 -> runs_over_limit=1, never auto-reclaimed!)
    _seed_run("p1", "r1", files={"gcam.log": b"L" * 50})
    _seed_run("p1", "r2", files={"gcam.log": b"L" * 60})

    stats = storage.get_storage_stats()
    assert stats["complete"] is True
    assert stats["warnings"] == []
    assert stats["max_builds"] == 2
    assert stats["max_runs_kept"] == 1
    assert stats["used_bytes"] == stats["runs_bytes"] + stats["builds_bytes"] + stats["other_bytes"]
    assert stats["profiles"] == [{"profile_id": "p1", "build_count": 3, "run_count": 2, "runs_over_limit": 1}]
    # Reclaimable bytes from b1 must EXCLUDE both the 1000-byte external hardlink and the 400-byte kept-build hardlink!
    expected_reclaimable = 100 + b1_manifest_size
    assert stats["reclaimable_bytes"] == expected_reclaimable
    # builds_bytes counts unique inodes in builds (includes 1000 external hardlink once + 400 shared once)
    assert stats["builds_bytes"] > stats["reclaimable_bytes"] + 1000

    # Cleanup preview & execute preserves external_file and shared_kept
    prev = storage.preview_cleanup("p1")
    assert prev["candidates"] == [{"profile_id": "p1", "build_id": "b1", "bytes": expected_reclaimable}]
    assert prev["estimated_bytes"] == expected_reclaimable

    res = storage.execute_cleanup(prev["preview_id"], "p1")
    assert res["complete"] is True
    assert res["deleted"] == [{"profile_id": "p1", "build_id": "b1"}]
    assert res["freed_bytes"] == expected_reclaimable
    assert outside_file.read_bytes() == b"E" * 1000
    assert shared_kept.read_bytes() == b"S" * 400
    assert (config.PATHS.profiles / "p1" / "runs" / "r1").is_dir()
    assert (config.PATHS.profiles / "p1" / "runs" / "r2").is_dir()

    # Disk usage failure returns free_bytes=None and complete=False
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _p: (_ for _ in ()).throw(OSError("disk offline")))
    degraded = storage.get_storage_stats()
    assert degraded["free_bytes"] is None
    assert degraded["complete"] is False
    assert degraded["warnings"]


def test_shared_hardlink_between_two_candidates_counted_once_and_fail_partial(tmp_path: Path, monkeypatch) -> None:
    _seed_profile("p1")
    monkeypatch.setattr(config.SETTINGS, "max_builds", 1)

    b1 = _seed_build("p1", "b1", created_at="2026-01-01T00:00:00+00:00", files={"xml/only1.xml": b"A" * 50})
    b2 = _seed_build("p1", "b2", created_at="2026-01-02T00:00:00+00:00", files={"xml/only2.xml": b"B" * 70})
    _seed_build("p1", "b3", created_at="2026-01-03T00:00:00+00:00", files={"xml/keep.xml": b"K" * 10})

    shared = b1 / "xml" / "shared_cands.xml"
    shared.write_bytes(b"X" * 300)
    os.link(shared, b2 / "xml" / "shared_cands.xml")

    m1 = (b1 / "manifest.json").stat().st_size
    m2 = (b2 / "manifest.json").stat().st_size

    prev = storage.preview_cleanup("p1")
    assert len(prev["candidates"]) == 2
    assert prev["estimated_bytes"] == 50 + m1 + 70 + m2 + 300

    # Case A: Lock a file inside b2 so b1 deletes and b2 fails -> freed_bytes must NOT count the 300-byte shared hardlink!
    with open(b2 / "xml" / "only2.xml", "rb"):
        partial = storage.execute_cleanup(prev["preview_id"], "p1")
    assert partial["complete"] is False
    assert partial["deleted"] == [{"profile_id": "p1", "build_id": "b1"}]
    assert len(partial["failed"]) == 1
    assert partial["failed"][0]["build_id"] == "b2"
    assert partial["failed"][0]["reason"]
    assert partial["freed_bytes"] == 50 + m1
    assert (b2 / "manifest.json").is_file()
    assert (b2 / "xml" / "shared_cands.xml").read_bytes() == b"X" * 300

    # Case B: After lock released, re-preview & delete b2 -> now remaining link of shared is freed!
    prev2 = storage.preview_cleanup("p1")
    assert prev2["estimated_bytes"] == 70 + m2 + 300
    done = storage.execute_cleanup(prev2["preview_id"], "p1")
    assert done["complete"] is True
    assert done["deleted"] == [{"profile_id": "p1", "build_id": "b2"}]
    assert done["freed_bytes"] == 70 + m2 + 300


# --------------------------------------------------------------------------- retention, history & fail-safe protection
def test_retention_protects_all_history_refs_reused_baseline_and_duplicates(monkeypatch) -> None:
    _seed_profile("p1")
    monkeypatch.setattr(config.SETTINGS, "max_builds", 1)

    # Create baseline XML sentinel that must NEVER be touched when cleaning reused_baseline builds
    config.PATHS.baseline_xml.mkdir(parents=True, exist_ok=True)
    baseline_sentinel = config.PATHS.baseline_xml / "modeltime.xml"
    baseline_sentinel.write_text("<baseline/>", encoding="utf-8")

    # b1: unreferenced reused_baseline -> safe to clean (without touching baseline_xml!)
    _seed_build("p1", "b1", created_at="2026-01-01T00:00:00+00:00", reused_baseline=True)
    # b2: failed run references via manifest build_id
    _seed_build("p1", "b2", created_at="2026-01-02T00:00:00+00:00", reused_baseline=True)
    _seed_run("p1", "r_fail", status="failed", build_id="b2")
    # b3: dry-run references via old migrated xml_dir path
    _seed_build("p1", "b3", created_at="2026-01-03T00:00:00+00:00")
    _seed_run("p1", "r_dry", status="dry-run", xml_dir=r"D:\old_studio\profiles\p1\builds\b3\xml")
    # b4: SQLite-only run references via SQLite meta/build_id
    _seed_build("p1", "b4", created_at="2026-01-04T00:00:00+00:00")
    db.init_db()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO runs(id, profile_id, status, build_id, meta) VALUES(?,?,?,?,?)",
            ("r_sql", "p1", "interrupted", "b4", json.dumps({"xml_dir": str(config.PATHS.profiles / "p1" / "builds" / "b4" / "xml")})),
        )
    # b5: configuration.xml reference only
    _seed_build("p1", "b5", created_at="2026-01-05T00:00:00+00:00")
    _seed_run(
        "p1",
        "r_cfg",
        status="cancelled",
        config_xml=f"<Configuration><ScenarioComponents><Value>{config.PATHS.profiles / 'p1' / 'builds' / 'b5' / 'xml' / 'a.xml'}</Value></ScenarioComponents></Configuration>",
    )
    # b6: duplicate build_id across two directories -> BOTH fail-safe protected!
    _seed_build("p1", "b6", created_at="2026-01-06T00:00:00+00:00")
    _seed_build("p1", "b6_dup", created_at="2026-01-06T01:00:00+00:00", manifest_override={"build_id": "b6"})
    # b7: newest valid build (active)
    _seed_build("p1", "b7", created_at="2026-01-07T00:00:00+00:00")

    prev = storage.preview_cleanup("p1")
    # Only b1 is eligible; total kept exceeds max_builds=1 because b2..b7 are protected
    assert [c["build_id"] for c in prev["candidates"]] == ["b1"]
    res = storage.execute_cleanup(prev["preview_id"], "p1")
    assert res["deleted"] == [{"profile_id": "p1", "build_id": "b1"}]
    assert baseline_sentinel.read_text(encoding="utf-8") == "<baseline/>"
    for kept in ("b2", "b3", "b4", "b5", "b6", "b6_dup", "b7"):
        assert (config.PATHS.profiles / "p1" / "builds" / kept).is_dir()


def test_corrupt_index_malformed_ref_and_junctions_fail_safe(tmp_path: Path, monkeypatch) -> None:
    _seed_profile("p1")
    monkeypatch.setattr(config.SETTINGS, "max_builds", 1)
    _seed_build("p1", "b1", created_at="2026-01-01T00:00:00+00:00", files={"xml/a.xml": b"a" * 30})
    _seed_build("p1", "b2", created_at="2026-01-02T00:00:00+00:00")

    # 1) Descendant junction inside b1 protects external target & skips b1
    ext_dir = tmp_path / "external_user_dir"
    ext_dir.mkdir()
    secret = ext_dir / "keep_me.txt"
    secret.write_text("user-data", encoding="utf-8")
    b1_dir = config.PATHS.profiles / "p1" / "builds" / "b1"
    _make_junction(b1_dir / "user_junc", ext_dir)
    try:
        prev = storage.preview_cleanup("p1")
        assert prev["candidates"] == []
        stats = storage.get_storage_stats()
        assert stats["complete"] is False
        assert stats["reclaimable_bytes"] == 0
        assert secret.read_text(encoding="utf-8") == "user-data"
    finally:
        (b1_dir / "user_junc").rmdir()

    # 2) Ancestor junction above data_dir skips cleanup safely
    junc_data = tmp_path / "junc_data"
    _make_junction(junc_data, config.PATHS.data)
    old_data = config.PATHS.data
    try:
        config.PATHS.data = junc_data
        config.PATHS.profiles = junc_data / "profiles"
        prev_anc = storage.preview_cleanup("p1")
        assert prev_anc["candidates"] == []
        stats_anc = storage.get_storage_stats()
        assert stats_anc["complete"] is False
    finally:
        config.PATHS.data = old_data
        config.PATHS.profiles = old_data / "profiles"
        junc_data.rmdir()

    # 3) Corrupt run manifest protects all builds in profile
    corrupt_run = config.PATHS.profiles / "p1" / "runs" / "r_bad"
    corrupt_run.mkdir(parents=True, exist_ok=True)
    (corrupt_run / "manifest.json").write_text("{bad json", encoding="utf-8")
    assert storage.preview_cleanup("p1")["candidates"] == []
    assert storage.get_storage_stats()["complete"] is False

    # 4) Malformed xml_dir in run manifest protects all builds in profile
    (corrupt_run / "manifest.json").write_text(json.dumps({"run_id": "r_bad", "xml_dir": "relative/mystery/xml"}), encoding="utf-8")
    assert storage.preview_cleanup("p1")["candidates"] == []
    (corrupt_run / "manifest.json").write_text(json.dumps({"run_id": "r_bad", "build_id": "", "xml_dir": ""}), encoding="utf-8")
    # Once run manifest is clean again, b1 becomes candidate
    assert [c["build_id"] for c in storage.preview_cleanup("p1")["candidates"]] == ["b1"]

    # 5) Corrupt SQLite studio.db protects all profiles
    db_file = config.PATHS.data / "studio.db"
    db_file.write_bytes(b"not a sqlite file")
    assert storage.preview_cleanup("p1")["candidates"] == []
    assert storage.get_storage_stats()["complete"] is False


def test_preview_token_revalidation_stale_cases(monkeypatch) -> None:
    _seed_profile("p1")
    monkeypatch.setattr(config.SETTINGS, "max_builds", 1)
    b1 = _seed_build("p1", "b1", created_at="2026-01-01T00:00:00+00:00", files={"xml/a.xml": b"1" * 20})
    _seed_build("p1", "b2", created_at="2026-01-02T00:00:00+00:00")

    # Unknown preview token -> 409 preview_stale
    with pytest.raises(storage.StorageApiError) as exc_unk:
        storage.execute_cleanup("prev-unknown", "p1")
    assert exc_unk.value.status_code == 409 and exc_unk.value.code == "preview_stale"

    # Empty preview token -> 400 invalid_input
    with pytest.raises(storage.StorageApiError) as exc_emp:
        storage.execute_cleanup("", "p1")
    assert exc_emp.value.status_code == 400 and exc_emp.value.code == "invalid_input"

    # Settings change invalidates preview
    p_set = storage.preview_cleanup("p1")
    monkeypatch.setattr(config.SETTINGS, "max_builds", 2)
    with pytest.raises(storage.StorageApiError) as exc_set:
        storage.execute_cleanup(p_set["preview_id"], "p1")
    assert exc_set.value.code == "preview_stale"
    monkeypatch.setattr(config.SETTINGS, "max_builds", 1)

    # Profile filter mismatch invalidates preview
    p_all = storage.preview_cleanup(None)
    with pytest.raises(storage.StorageApiError) as exc_pid:
        storage.execute_cleanup(p_all["preview_id"], "p1")
    assert exc_pid.value.code == "preview_stale"

    # Content modification inside candidate invalidates preview
    p_mod = storage.preview_cleanup("p1")
    (b1 / "xml" / "extra.xml").write_bytes(b"new")
    with pytest.raises(storage.StorageApiError) as exc_mod:
        storage.execute_cleanup(p_mod["preview_id"], "p1")
    assert exc_mod.value.code == "preview_stale"

    # New run referencing b1 invalidates preview
    p_ref = storage.preview_cleanup("p1")
    _seed_run("p1", "r_new", build_id="b1")
    with pytest.raises(storage.StorageApiError) as exc_ref:
        storage.execute_cleanup(p_ref["preview_id"], "p1")
    assert exc_ref.value.code == "preview_stale"

    # Replay of already consumed token -> 409 preview_stale
    (config.PATHS.profiles / "p1" / "runs" / "r_new" / "manifest.json").write_text(json.dumps({"run_id": "r_new"}), encoding="utf-8")
    p_ok = storage.preview_cleanup("p1")
    res = storage.execute_cleanup(p_ok["preview_id"], "p1")
    assert res["deleted"] == [{"profile_id": "p1", "build_id": "b1"}]
    with pytest.raises(storage.StorageApiError) as exc_replay:
        storage.execute_cleanup(p_ok["preview_id"], "p1")
    assert exc_replay.value.code == "preview_stale"


# --------------------------------------------------------------------------- single-run deletion & rollback
def test_delete_run_report_protection_evidence_resolution_and_external_safety(tmp_path: Path) -> None:
    _seed_profile("p1")
    _seed_profile("p2")
    reports_dir = config.PATHS.data / "agent" / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    # Run r_ref has results res-1 in SQLite and res-file-only on disk
    r_ref = _seed_run(
        "p1",
        "r_ref",
        files={"results/res-file-only.csv": b"a,b\n1,2\n", "database_basexdb/t.basex": b"db"},
        in_sqlite=True,
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO results(id, run_id, name, path, rows) VALUES(?,?,?,?,?)",
            ("res-1", "r_ref", "CO2", str(r_ref / "results" / "res-1.csv"), 1),
        )

    # rep-1 references run_id directly; rep-2 references ONLY via result_id="res-1"; rep-3 via result file path
    (reports_dir / "rep-1.json").write_text(json.dumps({"report_id": "rep-1", "evidence": [{"id": "E01", "run_id": "r_ref"}]}), encoding="utf-8")
    (reports_dir / "rep-2.json").write_text(json.dumps({"report_id": "rep-2", "evidence": [{"id": "E01", "operands": [{"result_id": "res-1"}]}]}), encoding="utf-8")
    (reports_dir / "rep-3.json").write_text(json.dumps({"report_id": "rep-3", "tools": [{"args": {"result_id": "res-file-only"}}]}), encoding="utf-8")

    with pytest.raises(storage.StorageApiError) as exc_ref:
        storage.delete_run("r_ref", "r_ref")
    assert exc_ref.value.status_code == 409
    assert exc_ref.value.code == "run_referenced"
    assert [r["report_id"] for r in exc_ref.value.extra["reports"]] == ["rep-1", "rep-2", "rep-3"]
    for rid in ("rep-1", "rep-2", "rep-3"):
        assert rid in exc_ref.value.detail

    # Duplicate run_id across profiles fails safe with delete_blocked
    _seed_run("p1", "r_dup")
    _seed_run("p2", "r_dup")
    with pytest.raises(storage.StorageApiError) as exc_dup:
        storage.delete_run("r_dup", "r_dup")
    assert exc_dup.value.status_code == 409 and exc_dup.value.code == "delete_blocked"

    # Corrupt report blocks deletion fail-safe
    r_free = _seed_run("p1", "r_free", in_sqlite=True)
    bad_rep = reports_dir / "rep-corrupt.json"
    bad_rep.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(storage.StorageApiError) as exc_cor:
        storage.delete_run("r_free", "r_free")
    assert exc_cor.value.code == "delete_blocked"
    bad_rep.unlink()

    # External result path in SQLite results & external hardlink target are NEVER deleted when r_free is deleted
    ext_csv = tmp_path / "user_exported_result.csv"
    ext_csv.write_text("keep,external\n1,2\n", encoding="utf-8")
    ext_hardlink_src = tmp_path / "external_shared.dat"
    ext_hardlink_src.write_bytes(b"SHARED")
    os.link(ext_hardlink_src, r_free / "shared.dat")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO results(id, run_id, name, path, rows) VALUES(?,?,?,?,?)",
            ("res-ext", "r_free", "Ext", str(ext_csv), 1),
        )

    out = storage.delete_run("r_free", "r_free")
    assert out == {"run_id": "r_free", "deleted": True}
    assert not r_free.exists()
    assert ext_csv.read_text(encoding="utf-8") == "keep,external\n1,2\n"
    assert ext_hardlink_src.read_bytes() == b"SHARED"
    assert db.get_row("SELECT * FROM runs WHERE id = ?", ("r_free",)) is None
    assert db.get_row("SELECT * FROM results WHERE run_id = ?", ("r_free",)) is None


def test_delete_run_rollback_on_db_and_post_commit_failures(monkeypatch) -> None:
    _seed_profile("p1")
    r_dir = _seed_run("p1", "r_rb", files={"gcam.log": b"important-log"}, in_sqlite=True)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO results(id, run_id, name, path, rows) VALUES(?,?,?,?,?)",
            ("res-rb", "r_rb", "CO2", str(r_dir / "results" / "out.csv"), 2),
        )

    # 1) DB transaction failure rolls back staged directory & preserves SQLite rows
    real_connect = storage.sqlite3.connect

    class FailCommitConn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def commit(self):
            raise sqlite3.OperationalError("injected commit failure")

    calls = {"n": 0}

    def flaky_connect(target, *args, **kwargs):
        calls["n"] += 1
        conn = real_connect(target, *args, **kwargs)
        # First connect checks ownership; second connect performs delete transaction
        if calls["n"] == 2:
            return FailCommitConn(conn)
        return conn

    monkeypatch.setattr(storage.sqlite3, "connect", flaky_connect)
    with pytest.raises(storage.StorageApiError) as exc_db:
        storage.delete_run("r_rb", "r_rb")
    assert exc_db.value.status_code == 409 and exc_db.value.code == "delete_blocked"
    assert (r_dir / "gcam.log").read_bytes() == b"important-log"
    assert db.get_row("SELECT id FROM runs WHERE id = ?", ("r_rb",)) is not None
    assert db.get_row("SELECT id FROM results WHERE id = ?", ("res-rb",)) is not None

    # 2) Post-commit deletion failure triggers compensating restore of BOTH files and SQLite rows
    monkeypatch.setattr(storage.sqlite3, "connect", real_connect)
    monkeypatch.setattr(storage, "safe_delete_tree", lambda _p, manifest_last=True: ([], "文件占用"))
    with pytest.raises(storage.StorageApiError) as exc_post:
        storage.delete_run("r_rb", "r_rb")
    assert exc_post.value.status_code == 409 and exc_post.value.code == "delete_blocked"
    assert (r_dir / "gcam.log").read_bytes() == b"important-log"
    assert db.get_row("SELECT id FROM runs WHERE id = ?", ("r_rb",)) is not None
    assert db.get_row("SELECT id FROM results WHERE id = ?", ("res-rb",)) is not None



def test_failed_and_cancelled_builds_cleaned_and_zero_cap_keeps_latest_and_active(tmp_path: Path, monkeypatch) -> None:
    _seed_profile("p1")
    monkeypatch.setattr(config.SETTINGS, "max_builds", 0)

    # b1: old failed build -> eligible for cleanup even with max_builds=0
    b1 = _seed_build("p1", "b1_failed", status="failed", created_at="2026-01-01T00:00:00+00:00", files={"gcamdata/tmp.csv": b"F" * 45})
    # b2: old cancelled build -> eligible for cleanup
    b2 = _seed_build("p1", "b2_cancelled", status="cancelled", created_at="2026-01-02T00:00:00+00:00", files={"xml/partial.xml": b"C" * 55})
    # b3: latest valid success build -> MUST stay protected as active build even when max_builds=0!
    b3 = _seed_build("p1", "b3_active_success", status="success", created_at="2026-01-03T00:00:00+00:00", files={"xml/ok.xml": b"S" * 80})
    # b4: newer running build -> MUST stay protected as running!
    b4 = _seed_build("p1", "b4_running", status="running", created_at="2026-01-04T00:00:00+00:00", files={"xml/cur.xml": b"R" * 90})
    # b5: old build hardlinked to a run -> bytes excluded from reclaimable; and referenced via results.meta
    b5 = _seed_build("p1", "b5_shared_run", status="failed", created_at="2025-12-31T00:00:00+00:00", files={"xml/u.xml": b"U" * 25})
    r1 = _seed_run("p1", "r1", status="failed")
    shared_run_file = b5 / "xml" / "shared_r.xml"
    shared_run_file.write_bytes(b"Q" * 200)
    os.link(shared_run_file, r1 / "shared_r.xml")
    # Also test build referenced only via SQLite results.meta
    b6 = _seed_build("p1", "b6_res_meta", status="failed", created_at="2025-12-31T12:00:00+00:00", files={"xml/z.xml": b"Z" * 30})
    db.init_db()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO results(id, run_id, name, path, rows, meta) VALUES(?,?,?,?,?,?)",
            ("res-m1", "r1", "CO2", str(r1 / "results" / "m1.csv"), 1, json.dumps({"build_id": "b6_res_meta"})),
        )
    # Also test stray non-dir file in builds/ is untouched
    stray = config.PATHS.profiles / "p1" / "builds" / "README.txt"
    stray.write_text("keep stray", encoding="utf-8")

    prev = storage.preview_cleanup("p1")
    cand_ids = [c["build_id"] for c in prev["candidates"]]
    assert cand_ids == ["b5_shared_run", "b1_failed", "b2_cancelled"]
    # b5_shared_run only counts unique 25 + manifest, NOT the 200 bytes hardlinked with r1!
    b5_m = (b5 / "manifest.json").stat().st_size
    b5_cand = next(c for c in prev["candidates"] if c["build_id"] == "b5_shared_run")
    assert b5_cand["bytes"] == 25 + b5_m

    res = storage.execute_cleanup(prev["preview_id"], "p1")
    assert res["complete"] is True
    assert {d["build_id"] for d in res["deleted"]} == {"b5_shared_run", "b1_failed", "b2_cancelled"}
    assert b3.is_dir() and b4.is_dir() and b6.is_dir()
    assert (r1 / "shared_r.xml").read_bytes() == b"Q" * 200
    assert stray.read_text(encoding="utf-8") == "keep stray"


def test_delete_run_blocks_junction_locked_file_and_corrupt_manifest(tmp_path: Path) -> None:
    _seed_profile("p1")

    # 1) Descendant junction inside run_dir -> 409 delete_blocked, external file untouched
    ext_dir = tmp_path / "user_data"
    ext_dir.mkdir()
    keep_file = ext_dir / "precious.txt"
    keep_file.write_text("precious", encoding="utf-8")
    r_junc = _seed_run("p1", "r_junc")
    _make_junction(r_junc / "junc", ext_dir)
    try:
        with pytest.raises(storage.StorageApiError) as exc_j:
            storage.delete_run("r_junc", "r_junc")
        assert exc_j.value.status_code == 409 and exc_j.value.code == "delete_blocked"
        assert keep_file.read_text(encoding="utf-8") == "precious"
    finally:
        (r_junc / "junc").rmdir()

    # 2) Locked file inside run_dir -> 409 delete_blocked, run stays intact
    r_lock = _seed_run("p1", "r_lock", files={"gcam.log": b"busy"})
    with open(r_lock / "gcam.log", "rb"):
        with pytest.raises(storage.StorageApiError) as exc_l:
            storage.delete_run("r_lock", "r_lock")
        assert exc_l.value.status_code == 409 and exc_l.value.code == "delete_blocked"
    assert (r_lock / "gcam.log").read_bytes() == b"busy"

    # 3) Corrupt manifest inside run_dir -> 409 delete_blocked
    r_bad = _seed_run("p1", "r_bad")
    (r_bad / "manifest.json").write_text("{corrupt", encoding="utf-8")
    with pytest.raises(storage.StorageApiError) as exc_b:
        storage.delete_run("r_bad", "r_bad")
    assert exc_b.value.status_code == 409 and exc_b.value.code == "delete_blocked"


def test_delete_run_realistic_mid_purge_sharing_violation_after_first_unlink_preserves_every_byte(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from backend.app.services import storage_safety

    _seed_profile("p1")
    ext_keep = tmp_path / "external_keep.dat"
    ext_bytes = b"EXTERNAL-HARDLINK-DATA-" * 17
    ext_keep.write_bytes(ext_bytes)

    r_mid = _seed_run(
        "p1",
        "r_mid",
        files={
            "early.csv": b"early-col1,early-col2\n10,20\n" * 25,
            "z_late.csv": b"late-col1,late-col2\n30,40\n" * 30,
            "results/nested.csv": b"region,val\nChina,42.5\n",
            "database_basexdb/data.basex": bytes(range(256)) * 4,
        },
        in_sqlite=True,
    )
    (r_mid / "empty_subdir").mkdir()
    os.link(ext_keep, r_mid / "shared_ext.dat")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO results(id, run_id, name, path, rows) VALUES(?,?,?,?,?)",
            ("res-mid-1", "r_mid", "CO2", str(r_mid / "results" / "nested.csv"), 1),
        )

    snapshot_bytes: dict[str, bytes] = {
        p.relative_to(r_mid).as_posix(): p.read_bytes()
        for p in sorted(r_mid.rglob("*"))
        if p.is_file()
    }
    assert "early.csv" in snapshot_bytes and "z_late.csv" in snapshot_bytes

    real_unlink = storage_safety.os.unlink
    state: dict[str, object] = {"unlinked_first": None, "locked_handle": None}

    def realistic_sharing_violation_after_first(path, *args, **kwargs):
        p_str = str(path)
        if ".storage-staging" in p_str and p_str.endswith(".tmp") is False and "journal.json" not in p_str:
            if Path(p_str).parent.name != "backup" and "/backup/" not in p_str.replace("\\", "/"):
                if state["unlinked_first"] is None:
                    state["unlinked_first"] = p_str
                    real_unlink(path, *args, **kwargs)
                    assert not Path(p_str).exists()
                    return None
                if state["locked_handle"] is None:
                    # Open a real Windows file handle without FILE_SHARE_DELETE on a later file
                    state["locked_handle"] = open(p_str, "rb")
                    real_unlink(path, *args, **kwargs)
                    return None
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(storage_safety.os, "unlink", realistic_sharing_violation_after_first)
    try:
        with pytest.raises(storage.StorageApiError) as exc_mid:
            storage.delete_run("r_mid", "r_mid")
        assert exc_mid.value.status_code == 409 and exc_mid.value.code == "delete_blocked"
        assert state["unlinked_first"] is not None
        assert state["locked_handle"] is not None

        # Immediately after 409 delete_blocked, EVERY original file & byte, empty dir, external link, and SQLite rows exist!
        actual_bytes = {
            p.relative_to(r_mid).as_posix(): p.read_bytes()
            for p in sorted(r_mid.rglob("*"))
            if p.is_file()
        }
        assert actual_bytes == snapshot_bytes
        assert (r_mid / "empty_subdir").is_dir()
        assert ext_keep.read_bytes() == ext_bytes
        assert db.get_row("SELECT id FROM runs WHERE id = ?", ("r_mid",)) is not None
        assert db.get_row("SELECT id FROM results WHERE id = ?", ("res-mid-1",)) is not None
    finally:
        if state["locked_handle"] is not None:
            state["locked_handle"].close()
        monkeypatch.setattr(storage_safety.os, "unlink", real_unlink)

    # Once the lingering file lock is released, retrying delete_run cleans both r_mid and residue cleanly
    res = storage.delete_run("r_mid", "r_mid")
    assert res == {"run_id": "r_mid", "deleted": True}
    assert not r_mid.exists()
    assert not (config.PATHS.data / ".storage-staging").exists()
    assert ext_keep.read_bytes() == ext_bytes
    assert db.get_row("SELECT id FROM runs WHERE id = ?", ("r_mid",)) is None
    assert db.get_row("SELECT id FROM results WHERE id = ?", ("res-mid-1",)) is None


def test_delete_run_recoverable_crash_windows_and_corrupt_backup_refusal(monkeypatch) -> None:
    from backend.app.services import storage_safety

    _seed_profile("p1")
    monkeypatch.setattr(config.SETTINGS, "max_builds", 1)
    eligible_build = _seed_build("p1", "b1", created_at="2026-01-01T00:00:00Z", files={"xml/input.xml": b"old"})
    _seed_build("p1", "b2", created_at="2026-01-02T00:00:00Z", files={"xml/input.xml": b"new"})
    r_crash = _seed_run(
        "p1",
        "r_crash",
        files={
            "early.csv": b"early-crash-bytes\n" * 10,
            "z_late.csv": b"late-crash-bytes\n" * 10,
            "database_basexdb/db.basex": b"\x00\x01\x02\x03" * 20,
        },
        in_sqlite=True,
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO results(id, run_id, name, path, rows) VALUES(?,?,?,?,?)",
            ("res-crash", "r_crash", "CO2", str(r_crash / "results" / "c.csv"), 3),
        )
    expected_bytes = {
        p.relative_to(r_crash).as_posix(): p.read_bytes()
        for p in sorted(r_crash.rglob("*"))
        if p.is_file()
    }

    class SimulatedProcessCrash(BaseException):
        pass

    real_unlink = storage_safety.os.unlink
    hook_state = {"count": 0}

    def crash_after_first_purge_unlink(path, *args, **kwargs):
        p_str = str(path)
        if ".storage-staging" in p_str and "/purge/" in p_str.replace("\\", "/"):
            hook_state["count"] += 1
            if hook_state["count"] == 1:
                real_unlink(path, *args, **kwargs)
                return None
            raise SimulatedProcessCrash("process killed mid-purge")
        return real_unlink(path, *args, **kwargs)

    # 1) Crash mid-purge after SQLite commit and first file unlink
    monkeypatch.setattr(storage_safety.os, "unlink", crash_after_first_purge_unlink)
    with pytest.raises(SimulatedProcessCrash):
        storage.delete_run("r_crash", "r_crash")
    monkeypatch.setattr(storage_safety.os, "unlink", real_unlink)

    assert not r_crash.exists()
    assert db.get_row("SELECT id FROM runs WHERE id = ?", ("r_crash",)) is None
    assert (config.PATHS.data / ".storage-staging").is_dir()

    # Both reads leave the interrupted transaction, its missing target and the DB untouched.
    data_dir = config.PATHS.data

    def snapshot_data():
        return {p.relative_to(data_dir): p.read_bytes() if p.is_file() else None for p in data_dir.rglob("*")}

    before_reads = snapshot_data()
    stats = storage.get_storage_stats()
    assert not stats["complete"] and stats["reclaimable_bytes"] == 0
    assert snapshot_data() == before_reads
    preview = storage.preview_cleanup()
    assert preview["candidates"] == [] and preview["estimated_bytes"] == 0
    assert preview["warnings"] == stats["warnings"] == ["存在待恢复的存储操作，已保守跳过构建清理。"]
    assert snapshot_data() == before_reads

    # An explicit cleanup recovers all bytes and rows. The preview issued while
    # the transaction was pending must be refreshed before deleting anything.
    with pytest.raises(storage.StorageApiError) as stale:
        storage.execute_cleanup(preview["preview_id"])
    assert (stale.value.status_code, stale.value.code) == (409, "preview_stale")
    assert storage.get_storage_stats()["complete"] is True
    assert eligible_build.is_dir()
    assert [item["build_id"] for item in storage.preview_cleanup()["candidates"]] == ["b1"]
    assert {
        p.relative_to(r_crash).as_posix(): p.read_bytes()
        for p in sorted(r_crash.rglob("*"))
        if p.is_file()
    } == expected_bytes
    assert db.get_row("SELECT id FROM runs WHERE id = ?", ("r_crash",)) is not None
    assert db.get_row("SELECT id FROM results WHERE id = ?", ("res-crash",)) is not None
    assert not (config.PATHS.data / ".storage-staging").exists()

    # 2) Corrupt backup in staging must NEVER report a restored run with partial files
    hook_state["count"] = 0
    monkeypatch.setattr(storage_safety.os, "unlink", crash_after_first_purge_unlink)
    with pytest.raises(SimulatedProcessCrash):
        storage.delete_run("r_crash", "r_crash")
    monkeypatch.setattr(storage_safety.os, "unlink", real_unlink)

    tx_dirs = list((config.PATHS.data / ".storage-staging").iterdir())
    assert len(tx_dirs) == 1
    bak_early = tx_dirs[0] / "backup" / "early.csv"
    bak_early.unlink()
    rec_bad = storage.recover_pending_operations()
    assert rec_bad["recovered"] is False
    assert not r_crash.exists()
    # Restore clean state for the remainder of the test
    storage._cleanup_tx_dir_best_effort(tx_dirs[0], config.PATHS.data / ".storage-staging")
    storage._cleanup_empty_staging(config.PATHS.data / ".storage-staging")

    # 3) Crash in state="purged" (after purge finished, before backup cleanup) must NOT resurrect run
    r_purged = _seed_run("p1", "r_purged", files={"early.csv": b"gone"}, in_sqlite=True)
    stg_root = config.PATHS.data / ".storage-staging"
    tx_purged = stg_root / "tx-run-p1-r_purged-deadbeef"
    (tx_purged / "backup").mkdir(parents=True)
    (tx_purged / "backup" / "early.csv").write_bytes(b"gone")
    storage_safety.write_json_atomic(
        tx_purged / "journal.json",
        {
            "version": 1,
            "op": "delete_run",
            "state": "purged",
            "tx_id": tx_purged.name,
            "data_dir_key": storage._norm_path_key(config.PATHS.data),
            "profile_id": "p1",
            "item_id": "r_purged",
            "target_rel": "profiles/p1/runs/r_purged",
            "purge_rel": "purge",
            "backup_rel": "backup",
            "has_db": True,
            "db_path_key": storage._norm_path_key(db.db_path()),
            "manifest_dirs": [],
            "manifest_files": [],
            "saved_runs_rows": [],
            "saved_results_rows": [],
        },
    )
    # Simulate DB & run already gone
    storage._cleanup_tx_dir_best_effort(tx_purged, stg_root, remove_purge=True, remove_backup=False)
    for f in r_purged.rglob("*"):
        if f.is_file():
            f.unlink()
    r_purged.rmdir()
    with db.connect() as conn:
        conn.execute("DELETE FROM runs WHERE id = ?", ("r_purged",))
    rec_purged = storage.recover_pending_operations()
    assert rec_purged["recovered"] is True
    assert not r_purged.exists()
    assert not stg_root.exists()


def test_staging_root_junction_and_checked_space_copy_fallback(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from backend.app.services import storage_safety

    _seed_profile("p1")
    r_safe = _seed_run("p1", "r_safe", files={"early.csv": b"A" * 128, "late.csv": b"B" * 256}, in_sqlite=True)

    # 1) .storage-staging as Windows junction pointing outside -> rejected, external data untouched
    victim = tmp_path / "external_staging_victim"
    victim.mkdir()
    precious = victim / "precious.txt"
    precious.write_text("do-not-touch", encoding="utf-8")
    stg_junc = config.PATHS.data / ".storage-staging"
    _make_junction(stg_junc, victim)
    try:
        with pytest.raises(storage.StorageApiError) as exc_j:
            storage.delete_run("r_safe", "r_safe")
        assert exc_j.value.status_code == 409 and exc_j.value.code == "delete_blocked"
        assert precious.read_text(encoding="utf-8") == "do-not-touch"
        assert (r_safe / "early.csv").read_bytes() == b"A" * 128
    finally:
        stg_junc.rmdir()

    # 2) os.link unavailable + insufficient disk space -> 409 delete_blocked without losing files or DB rows
    monkeypatch.setattr(storage_safety.os, "link", lambda _s, _d: (_ for _ in ()).throw(OSError("EXDEV")))
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _p: SimpleNamespace(total=100000, used=99990, free=10))
    with pytest.raises(storage.StorageApiError) as exc_spc:
        storage.delete_run("r_safe", "r_safe")
    assert exc_spc.value.status_code == 409 and exc_spc.value.code == "delete_blocked"
    assert (r_safe / "early.csv").read_bytes() == b"A" * 128
    assert (r_safe / "late.csv").read_bytes() == b"B" * 256
    assert db.get_row("SELECT id FROM runs WHERE id = ?", ("r_safe",)) is not None

    # 3) os.link unavailable + enough space + mid-purge failure -> copy fallback preserves every byte
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _p: SimpleNamespace(total=10_000_000, used=1000, free=9_999_000))
    real_unlink = storage_safety.os.unlink
    seen = {"first": False}

    def fail_second_unlink(path, *args, **kwargs):
        if ".storage-staging" in str(path) and "/purge/" in str(path).replace("\\", "/"):
            if not seen["first"]:
                seen["first"] = True
                return real_unlink(path, *args, **kwargs)
            raise PermissionError("simulated sharing violation on copy fallback")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(storage_safety.os, "unlink", fail_second_unlink)
    with pytest.raises(storage.StorageApiError) as exc_cp:
        storage.delete_run("r_safe", "r_safe")
    monkeypatch.setattr(storage_safety.os, "unlink", real_unlink)
    assert exc_cp.value.status_code == 409 and exc_cp.value.code == "delete_blocked"
    assert (r_safe / "early.csv").read_bytes() == b"A" * 128
    assert (r_safe / "late.csv").read_bytes() == b"B" * 256
    assert db.get_row("SELECT id FROM runs WHERE id = ?", ("r_safe",)) is not None


def test_execute_cleanup_mid_purge_failure_preserves_build_bytes_and_freed_accounting(monkeypatch) -> None:
    from backend.app.services import storage_safety

    _seed_profile("p1")
    monkeypatch.setattr(config.SETTINGS, "max_builds", 1)

    b1 = _seed_build("p1", "b1", created_at="2026-01-01T00:00:00+00:00", files={"xml/a.xml": b"1" * 40})
    b2 = _seed_build(
        "p1",
        "b2",
        created_at="2026-01-02T00:00:00+00:00",
        files={"xml/early.xml": b"EARLY-BUILD" * 5, "xml/z_late.xml": b"LATE-BUILD" * 6},
    )
    _seed_build("p1", "b3", created_at="2026-01-03T00:00:00+00:00", files={"xml/keep.xml": b"K" * 10})
    b1_manifest_size = (b1 / "manifest.json").stat().st_size

    prev = storage.preview_cleanup("p1")
    assert [c["build_id"] for c in prev["candidates"]] == ["b1", "b2"]

    real_unlink = storage_safety.os.unlink
    b2_unlinked = {"done_first": False}

    def fail_b2_second_unlink(path, *args, **kwargs):
        p_norm = str(path).replace("\\", "/")
        if ".storage-staging" in p_norm and "tx-build-p1-b2-" in p_norm and "/purge/" in p_norm:
            if not b2_unlinked["done_first"]:
                b2_unlinked["done_first"] = True
                return real_unlink(path, *args, **kwargs)
            raise PermissionError("WinError 32 sharing violation")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(storage_safety.os, "unlink", fail_b2_second_unlink)
    res = storage.execute_cleanup(prev["preview_id"], "p1")
    monkeypatch.setattr(storage_safety.os, "unlink", real_unlink)

    assert res["complete"] is False
    assert res["deleted"] == [{"profile_id": "p1", "build_id": "b1"}]
    assert len(res["failed"]) == 1 and res["failed"][0]["build_id"] == "b2"
    assert res["freed_bytes"] == 40 + b1_manifest_size
    assert (b2 / "xml" / "early.xml").read_bytes() == b"EARLY-BUILD" * 5
    assert (b2 / "xml" / "z_late.xml").read_bytes() == b"LATE-BUILD" * 6
    assert (b2 / "manifest.json").is_file()


@pytest.mark.parametrize("corruption", ["missing_run_id", "missing_result_run_id", "foreign_run", "foreign_result", "result_pk_collision"])
def test_recovery_journal_cannot_overwrite_unrelated_sqlite_rows(monkeypatch, corruption: str) -> None:
    _seed_profile("p1")
    target = _seed_run("p1", "target", files={"target.bin": b"\x00target"}, in_sqlite=True)
    unrelated = _seed_run("p1", "unrelated", files={"keep.bin": b"\x01keep"}, in_sqlite=True)
    with db.connect() as conn:
        for rid in ("target", "unrelated"):
            conn.execute(
                "INSERT INTO results(id, run_id, name, path) VALUES(?,?,?,?)",
                (f"res-{rid}", rid, rid, str(config.PATHS.data / f"{rid}.csv")),
            )

    class CrashBeforePurge(BaseException):
        pass

    def crash_before_purge(*args, **kwargs):
        raise CrashBeforePurge

    with monkeypatch.context() as patch, pytest.raises(CrashBeforePurge):
        patch.setattr(storage, "safe_delete_tree", crash_before_purge)
        storage.delete_run("target", "target")

    journal, = (config.PATHS.data / ".storage-staging").glob("*/journal.json")
    payload = json.loads(journal.read_text(encoding="utf-8"))
    runs, = payload["saved_runs_rows"]
    results, = payload["saved_results_rows"]
    if corruption.startswith("missing_"):
        snapshot, column = (runs, "id") if corruption == "missing_run_id" else (results, "run_id")
        idx = snapshot["cols"].index(column)
        snapshot["cols"].pop(idx)
        snapshot["rows"][0].pop(idx)
    else:
        snapshot, column, value = {
            "foreign_run": (runs, "id", "unrelated"),
            "foreign_result": (results, "run_id", "unrelated"),
            "result_pk_collision": (results, "id", "res-unrelated"),
        }[corruption]
        snapshot["rows"][0][snapshot["cols"].index(column)] = value
    journal.write_text(json.dumps(payload), encoding="utf-8")
    journal_bytes = journal.read_bytes()
    db_bytes = db.db_path().read_bytes()
    assert not target.exists()

    report = storage.recover_pending_operations()
    assert report["recovered"] is False and report["warnings"]
    assert journal.read_bytes() == journal_bytes
    assert db.db_path().read_bytes() == db_bytes
    assert db.get_row("SELECT id FROM runs WHERE id = 'target'") is None
    assert db.get_row("SELECT run_id, name FROM results WHERE id = 'res-unrelated'") == {
        "run_id": "unrelated", "name": "unrelated",
    }
    assert (unrelated / "keep.bin").read_bytes() == b"\x01keep"
    if corruption != "result_pk_collision":
        assert not target.exists()


def test_storage_reads_do_not_create_sqlite_wal_sidecars(monkeypatch) -> None:
    _seed_profile("p1")
    monkeypatch.setattr(config.SETTINGS, "max_builds", 1)
    _seed_build("p1", "b1", created_at="2026-01-01T00:00:00Z", files={"xml/input.xml": b"old"})
    _seed_build("p1", "b2", created_at="2026-01-02T00:00:00Z", files={"xml/input.xml": b"new"})
    db.init_db()
    with db.connect() as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    db_file = db.db_path()
    before = db_file.read_bytes()
    assert not list(db_file.parent.glob("studio.db-*"))

    stats = storage.get_storage_stats()
    preview = storage.preview_cleanup()
    assert stats["complete"] is False and stats["reclaimable_bytes"] == 0
    assert preview["candidates"] == [] and any("WAL" in warning for warning in preview["warnings"])
    assert not list(db_file.parent.glob("studio.db-*"))
    assert db_file.read_bytes() == before
