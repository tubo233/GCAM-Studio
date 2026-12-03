"""HTTP acceptance tests for B1 agent session persistence and concurrency."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import sys
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import agent_sessions_api, api, config
from backend.app import main as main_module
from backend.app.agent_sessions_api import register_agent_session_routes
from backend.app.services import agent_sessions, data_migrate, jobs
from backend.app.services.data_migrate import migrate_data_dir

CONFLICT_DETAIL = "该对话已被他人更新，请刷新后再继续。"
LIMIT_DETAIL = "会话已达 300 个上限，请先删除旧会话"


def local_client() -> TestClient:
    return TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def _put(
    client: TestClient,
    session_id: str,
    *,
    title: str = "对话",
    messages: list | None = None,
    base: str | None = None,
):
    body: dict = {
        "title": title,
        "messages": messages if messages is not None else [{"role": "user", "content": "你好"}],
    }
    if base is not None:
        body["base_updated_at"] = base
    return client.put(f"/api/agent/sessions/{session_id}", json=body)


def _detail(client: TestClient, session_id: str) -> dict:
    response = client.get(f"/api/agent/sessions/{session_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _sessions_dir() -> Path:
    return config.PATHS.data / "agent" / "sessions"


def _index_path() -> Path:
    return config.PATHS.data / "agent" / "sessions.index.json"


def test_console_guard_is_injected_and_local_access_works() -> None:
    remote = TestClient(api.app, base_url="http://127.0.0.1", client=("203.0.113.10", 50000))
    assert remote.get("/api/agent/sessions").status_code == 403
    assert remote.put("/api/agent/sessions/session-remote", json={"title": "x", "messages": []}).status_code == 403
    assert remote.patch("/api/agent/sessions/session-remote", json={"title": "x"}).status_code == 403
    assert remote.delete("/api/agent/sessions/session-remote").status_code == 403

    untrusted_host = TestClient(api.app, base_url="http://untrusted.example", client=("127.0.0.1", 50000))
    assert untrusted_host.get("/api/agent/sessions").status_code == 403

    with local_client() as client:
        assert client.get("/api/agent/sessions").status_code == 200
        blocked = client.put(
            "/api/agent/sessions/session-origin",
            json={"title": "x", "messages": []},
            headers={"Origin": "https://untrusted.example"},
        )
        assert blocked.status_code == 403

    # The guard is a function parameter so B8 can replace it without touching storage.
    test_app = FastAPI()

    def deny(_request):
        raise HTTPException(403, "denied")

    register_agent_session_routes(test_app, deny)
    with TestClient(test_app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/agent/sessions").status_code == 403


def test_crud_sorting_title_patch_and_delete_keeps_other_agent_data() -> None:
    archived = config.PATHS.data / "agent" / "reports" / "archived.json"
    archived.parent.mkdir(parents=True, exist_ok=True)
    archived.write_text('{"report_id":"keep-me"}', encoding="utf-8")

    with local_client() as client:
        first = _put(
            client,
            "session-one",
            title="第一个",
            messages=[
                {"role": "user", "content": "问题一"},
                {"role": "assistant", "content": "回答一"},
            ],
        )
        assert first.status_code == 200
        one = first.json()["data"]
        assert set(one) == {"id", "title", "created_at", "updated_at", "messages"}
        assert one["messages"] == [
            {"role": "user", "content": "问题一"},
            {"role": "assistant", "content": "回答一"},
        ]
        assert one["created_at"].endswith("+00:00")
        assert one["updated_at"].endswith("+00:00")
        assert one["created_at"] == one["updated_at"]

        second = _put(client, "session-two", title="第二个")
        assert second.status_code == 200
        two = second.json()["data"]
        assert two["updated_at"] > one["updated_at"]

        listing = client.get("/api/agent/sessions")
        assert listing.status_code == 200
        payload = listing.json()
        assert payload["ok"] is True
        items = payload["data"]["items"]
        assert [item["id"] for item in items] == ["session-two", "session-one"]
        assert set(items[0]) == {
            "id", "title", "created_at", "updated_at", "message_count", "preview",
        }
        assert items[0]["message_count"] == 1
        assert items[1]["preview"] == "问题一"

        replaced = _put(
            client,
            "session-one",
            title="整份替换",
            messages=[{"role": "user", "content": "新的问题"}],
        )
        assert replaced.status_code == 200
        replaced_data = replaced.json()["data"]
        assert replaced_data["created_at"] == one["created_at"]
        assert replaced_data["updated_at"] > one["updated_at"]
        assert replaced_data["title"] == "整份替换"
        assert replaced_data["messages"] == [{"role": "user", "content": "新的问题"}]

        patch = client.patch("/api/agent/sessions/session-one", json={"title": "只改标题"})
        assert patch.status_code == 200
        patched = patch.json()["data"]
        assert patched["title"] == "只改标题"
        assert patched["messages"] == [{"role": "user", "content": "新的问题"}]
        assert patched["updated_at"] > replaced_data["updated_at"]
        assert patched["created_at"] == one["created_at"]

        items = client.get("/api/agent/sessions").json()["data"]["items"]
        assert items[0]["id"] == "session-one"
        assert items[0]["title"] == "只改标题"
        assert items[0]["preview"] == "新的问题"

        deleted = client.delete("/api/agent/sessions/session-one")
        assert deleted.status_code == 200
        assert deleted.json()["data"]["deleted"] is True
        assert client.get("/api/agent/sessions/session-one").status_code == 404
        assert client.delete("/api/agent/sessions/session-one").status_code == 404
        remaining = client.get("/api/agent/sessions").json()["data"]["items"]
        assert [item["id"] for item in remaining] == ["session-two"]
        assert archived.read_text(encoding="utf-8") == '{"report_id":"keep-me"}'


def test_title_rules_and_patch_blank_title() -> None:
    with local_client() as client:
        blank = _put(client, "title-blank", title=" \t\n ")
        assert blank.status_code == 200
        assert blank.json()["data"]["title"] == "新对话"

        eighty = "题" * 80
        accepted = _put(client, "title-eighty", title=eighty)
        assert accepted.status_code == 200
        assert accepted.json()["data"]["title"] == eighty

        secret = "密" * 81
        rejected = _put(client, "title-eighty-one", title=secret)
        assert rejected.status_code == 400
        assert rejected.json()["code"] == "invalid_input"
        assert "80" in rejected.json()["detail"]
        assert secret not in rejected.text

        patched = client.patch("/api/agent/sessions/title-blank", json={"title": "   "})
        assert patched.status_code == 200
        assert patched.json()["data"]["title"] == "新对话"

        assert _put(client, "title-wrong-type", title=123).status_code == 400


def test_id_validation_windows_names_case_aliases_and_path_escape(tmp_path: Path, monkeypatch) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "secret.json"
    marker.write_text('{"keep":true}', encoding="utf-8")
    monkeypatch.setattr(config.PATHS, "data", tmp_path / "studio-data")
    (tmp_path / "studio-data").mkdir()

    with local_client() as client:
        for bad_id in ("short", "a" * 65, "bad.id", "bad$id", "bad id", "CON", "COM1", ".index", "index"):
            response = client.put(f"/api/agent/sessions/{bad_id}", json={"title": "x", "messages": []})
            assert response.status_code == 400, bad_id

        escaped = client.get("/api/agent/sessions/%2E%2E%2Fsecret")
        assert escaped.status_code in (400, 404)
        assert marker.read_text(encoding="utf-8") == '{"keep":true}'

        created = _put(client, "CaseAlias-1", title="原始")
        assert created.status_code == 200
        same = _put(client, "casealias-1", title="大小写别名")
        assert same.status_code == 200
        assert same.json()["data"]["id"] == "CaseAlias-1"
        assert same.json()["data"]["title"] == "大小写别名"
        items = client.get("/api/agent/sessions").json()["data"]["items"]
        assert [item["id"] for item in items] == ["CaseAlias-1"]
        assert client.get("/api/agent/sessions/casealias-1").json()["data"]["id"] == "CaseAlias-1"


def test_sessions_directory_symlink_outside_data_is_rejected(tmp_path: Path, monkeypatch) -> None:
    data = tmp_path / "studio-data"
    data.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leaked-session.json").write_text(
        json.dumps({"id": "leaked-session", "title": "secret", "created_at": "x", "updated_at": "x", "messages": []}),
        encoding="utf-8",
    )
    (data / "agent").mkdir()
    try:
        (data / "agent" / "sessions").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are not available")
    monkeypatch.setattr(config.PATHS, "data", data)

    with local_client() as client:
        assert client.get("/api/agent/sessions").status_code == 500
        assert client.get("/api/agent/sessions/leaked-session").status_code == 500
        assert client.put("/api/agent/sessions/leaked-session", json={"title": "x", "messages": []}).status_code == 500
    assert (outside / "leaked-session.json").read_text(encoding="utf-8") == json.dumps(
        {"id": "leaked-session", "title": "secret", "created_at": "x", "updated_at": "x", "messages": []}
    )


def test_body_validation_count_and_size_limits() -> None:
    with local_client() as client:
        assert client.put("/api/agent/sessions/body-1", json={"title": "x"}).status_code == 400
        assert client.put("/api/agent/sessions/body-2", json={"title": "x", "messages": {}}).status_code == 400
        assert client.put("/api/agent/sessions/body-3", json={"title": "x", "messages": [], "extra": 1}).status_code == 400
        assert _put(client, "body-4", base=123).status_code == 400

        too_many = _put(
            client,
            "body-many",
            messages=[{"role": "user", "content": "x"} for _ in range(agent_sessions.MAX_MESSAGES + 1)],
        )
        assert too_many.status_code == 413
        assert too_many.json()["code"] == "too_large"
        assert "400" in too_many.json()["detail"]

        exactly_max = _put(
            client,
            "body-exact",
            messages=[{"role": "user", "content": "x"} for _ in range(agent_sessions.MAX_MESSAGES)],
        )
        assert exactly_max.status_code == 200
        assert len(exactly_max.json()["data"]["messages"]) == agent_sessions.MAX_MESSAGES

        huge = _put(
            client,
            "body-huge",
            messages=[{"role": "user", "content": "x" * (agent_sessions.MAX_SESSION_BYTES + 1)}],
        )
        assert huge.status_code == 413
        assert "8 MiB" in huge.json()["detail"]

        opaque = [
            {"role": "user", "content": "第一条"},
            123,
            "opaque string",
            None,
            {"nested": {"a": [1, 2, 3]}, "keep": True},
        ]
        created = _put(client, "body-opaque", messages=opaque)
        assert created.status_code == 200
        assert _detail(client, "body-opaque")["messages"] == opaque


def test_session_limit_updates_and_manual_delete_recreate() -> None:
    with local_client() as client:
        for index in range(agent_sessions.MAX_SESSIONS):
            response = _put(client, f"session-{index:03d}", title=f"对话{index}")
            assert response.status_code == 200, (index, response.text)

        items = client.get("/api/agent/sessions").json()["data"]["items"]
        assert len(items) == agent_sessions.MAX_SESSIONS

        before = _detail(client, "session-000")
        rejected = _put(client, "session-300", title="超出")
        assert rejected.status_code == 409
        assert rejected.json()["code"] == "session_limit"
        assert rejected.json()["detail"] == LIMIT_DETAIL

        # The failed create must not remove any existing conversation.
        assert len(client.get("/api/agent/sessions").json()["data"]["items"]) == agent_sessions.MAX_SESSIONS
        assert _detail(client, "session-000") == before

        # Updates remain allowed at the limit.
        updated = _put(client, "session-000", title="上限内更新", messages=[{"role": "user", "content": "更新"}])
        assert updated.status_code == 200
        assert updated.json()["data"]["title"] == "上限内更新"
        patched = client.patch("/api/agent/sessions/session-001", json={"title": "只改标题"})
        assert patched.status_code == 200

        # Deleting one allows exactly one new session; nothing is auto-cleaned.
        assert client.delete("/api/agent/sessions/session-000").status_code == 200
        created = _put(client, "session-300", title="重新创建")
        assert created.status_code == 200
        final_items = client.get("/api/agent/sessions").json()["data"]["items"]
        assert len(final_items) == agent_sessions.MAX_SESSIONS
        assert "session-000" not in {item["id"] for item in final_items}
        assert "session-300" in {item["id"] for item in final_items}


def test_preview_selection_truncation_and_unicode() -> None:
    with local_client() as client:
        cases = {
            "preview-content": (
                [{"role": "user", "content": "第一"}, {"role": "user", "content": "第二"}],
                "第一",
            ),
            "preview-empty": (
                [{"role": "user", "content": "", "text": "不应使用"}, {"role": "user", "content": "第二条"}],
                "",
            ),
            "preview-text": (
                [{"role": "user", "content": 123, "text": "文本备用"}],
                "文本备用",
            ),
            "preview-no-text": (
                [{"role": "user", "content": None}, {"role": "user", "content": "第二条"}],
                "",
            ),
            "preview-leading": (
                ["opaque", {"foo": "bar"}, {"role": "assistant", "content": "回答"}, {"role": "user", "content": "首个用户"}],
                "首个用户",
            ),
            "preview-long": (
                [{"role": "user", "content": "汉" * 60 + "尾巴"}],
                "汉" * 60,
            ),
            "preview-emoji": (
                [{"role": "user", "content": "😀" * 70}],
                "😀" * 60,
            ),
            "preview-none": ([{"role": "assistant", "content": "回答"}], ""),
        }
        for session_id, (messages, expected) in cases.items():
            response = _put(client, session_id, messages=messages)
            assert response.status_code == 200, session_id
            items = client.get("/api/agent/sessions").json()["data"]["items"]
            item = next(entry for entry in items if entry["id"] == session_id)
            assert item["preview"] == expected
            assert item["message_count"] == len(messages)
            assert _detail(client, session_id)["messages"] == messages


def test_normal_list_does_not_read_session_bodies(monkeypatch) -> None:
    with local_client() as client:
        response = _put(
            client,
            "light-index",
            messages=[{"role": "user", "content": "长" * 200000}],
        )
        assert response.status_code == 200
        assert _index_path().is_file()

        def explode(*_args, **_kwargs):
            raise AssertionError("list must not read session bodies")

        monkeypatch.setattr(agent_sessions, "_load_session", explode)
        items = client.get("/api/agent/sessions").json()["data"]["items"]
        assert items[0]["id"] == "light-index"
        assert items[0]["preview"] == "长" * 60


def test_index_is_only_a_cache_after_restart_and_index_write_failure(monkeypatch) -> None:
    with local_client() as client:
        assert _put(client, "cache-one", messages=[{"role": "user", "content": "缓存恢复"}]).status_code == 200
        index_path = _index_path()
        assert index_path.is_file()
        index_path.unlink()

        # A new client simulates a restarted process with an empty in-memory state.
        monkeypatch.setattr(agent_sessions, "_LAST_STAMP", None)
        with local_client() as restarted:
            items = restarted.get("/api/agent/sessions").json()["data"]["items"]
            assert [item["id"] for item in items] == ["cache-one"]
            assert items[0]["preview"] == "缓存恢复"
            assert _detail(restarted, "cache-one")["messages"] == [{"role": "user", "content": "缓存恢复"}]

        original_write_index = agent_sessions._write_index

        def fail_index(_root, _entries):
            raise OSError("index unavailable")

        monkeypatch.setattr(agent_sessions, "_write_index", fail_index)
        saved = _put(client, "cache-two", messages=[{"role": "user", "content": "索引失败"}])
        assert saved.status_code == 200
        monkeypatch.setattr(agent_sessions, "_write_index", original_write_index)
        if index_path.is_file():
            index_path.unlink()
        with local_client() as restarted:
            items = restarted.get("/api/agent/sessions").json()["data"]["items"]
            assert {item["id"] for item in items} == {"cache-one", "cache-two"}


def test_atomic_write_failure_keeps_previous_session_and_cleans_temp(monkeypatch) -> None:
    with local_client() as client:
        created = _put(client, "atomic-session", title="旧标题", messages=[{"role": "user", "content": "旧消息"}])
        assert created.status_code == 200
        before = created.json()["data"]

        original_replace = agent_sessions.os.replace

        def fail_session_replace(source, destination):
            if Path(destination).name == "atomic-session.json":
                raise OSError("disk full")
            return original_replace(source, destination)

        monkeypatch.setattr(agent_sessions.os, "replace", fail_session_replace)
        failed = _put(client, "atomic-session", title="新标题", messages=[{"role": "user", "content": "新消息"}])
        assert failed.status_code == 500
        assert "disk full" not in failed.text
        monkeypatch.setattr(agent_sessions.os, "replace", original_replace)

        after = _detail(client, "atomic-session")
        assert after["title"] == before["title"]
        assert after["messages"] == before["messages"]
        assert after["updated_at"] == before["updated_at"]
        assert not list(_sessions_dir().glob(".*.tmp"))


def test_migration_moves_agent_sessions_without_rewriting_message_text(tmp_path: Path, monkeypatch) -> None:
    old = tmp_path / "old-data"
    new = tmp_path / "new-data"
    old.mkdir()
    monkeypatch.setattr(config.PATHS, "data", old)

    old_path_text = str(old / "profiles" / "legacy" / "input.csv")
    message_text = f"参考旧路径 {old_path_text} 的说明"
    with local_client() as client:
        created = _put(
            client,
            "migrated-session",
            title="迁移对话",
            messages=[
                {"role": "user", "content": message_text},
                {"role": "assistant", "content": "收到", "nested": {"path": old_path_text}},
            ],
        )
        assert created.status_code == 200
        archived = old / "agent" / "reports" / "archived.json"
        archived.parent.mkdir(parents=True, exist_ok=True)
        archived.write_text('{"report_id":"keep"}', encoding="utf-8")

    moved = migrate_data_dir(old, new)
    assert moved is not None
    assert not (old / "agent").exists()
    assert (new / "agent" / "reports" / "archived.json").is_file()

    monkeypatch.setattr(config.PATHS, "data", new)
    with local_client() as client:
        items = client.get("/api/agent/sessions").json()["data"]["items"]
        assert [item["id"] for item in items] == ["migrated-session"]
        assert items[0]["preview"] == message_text[:60]
        detail = _detail(client, "migrated-session")
        assert detail["messages"][0]["content"] == message_text
        assert detail["messages"][1]["nested"]["path"] == old_path_text
        assert old_path_text in detail["messages"][0]["content"]


def test_list_rebuilds_from_manual_session_file_without_index() -> None:
    sessions = _sessions_dir()
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / "manual-session.json").write_text(
        json.dumps(
            {
                "id": "manual-session",
                "title": "手工文件",
                "created_at": "2026-01-01T00:00:00.000000+00:00",
                "updated_at": "2026-01-02T00:00:00.000000+00:00",
                "messages": [{"role": "user", "content": "手工预览"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with local_client() as client:
        items = client.get("/api/agent/sessions").json()["data"]["items"]
        assert [item["id"] for item in items] == ["manual-session"]
        assert items[0]["preview"] == "手工预览"
        assert _detail(client, "manual-session")["messages"] == [{"role": "user", "content": "手工预览"}]


def test_data_directory_switch_reads_the_current_paths(tmp_path: Path, monkeypatch) -> None:
    first = tmp_path / "data-a"
    second = tmp_path / "data-b"
    first.mkdir()
    second.mkdir()
    monkeypatch.setattr(config.PATHS, "data", first)
    with local_client() as client:
        assert _put(client, "data-a-session", title="A").status_code == 200

        monkeypatch.setattr(config.PATHS, "data", second)
        assert client.get("/api/agent/sessions").json()["data"]["items"] == []
        assert _put(client, "data-b-session", title="B").status_code == 200
        assert [item["id"] for item in client.get("/api/agent/sessions").json()["data"]["items"]] == ["data-b-session"]

        monkeypatch.setattr(config.PATHS, "data", first)
        assert [item["id"] for item in client.get("/api/agent/sessions").json()["data"]["items"]] == ["data-a-session"]


def test_two_concurrent_puts_with_same_base_exactly_one_wins() -> None:
    with local_client() as first_client, local_client() as second_client:
        created = _put(first_client, "concurrent-session", title="初始")
        assert created.status_code == 200
        base = created.json()["data"]["updated_at"]
        barrier = threading.Barrier(2)

        def attempt(client: TestClient, title: str):
            barrier.wait(timeout=10)
            return _put(
                client,
                "concurrent-session",
                title=title,
                messages=[{"role": "user", "content": title}],
                base=base,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(attempt, first_client, "并发甲"),
                pool.submit(attempt, second_client, "并发乙"),
            ]
            responses = [future.result(timeout=20) for future in futures]

        statuses = sorted(response.status_code for response in responses)
        assert statuses == [200, 409]
        loser = next(response for response in responses if response.status_code == 409)
        assert loser.json()["code"] == "session_conflict"
        assert loser.json()["detail"] == CONFLICT_DETAIL

        final = _detail(first_client, "concurrent-session")
        assert final["title"] in {"并发甲", "并发乙"}
        assert final["messages"] == [{"role": "user", "content": final["title"]}]
        items = first_client.get("/api/agent/sessions").json()["data"]["items"]
        assert len(items) == 1


def test_stale_version_after_delete_does_not_recreate_but_unversioned_put_does() -> None:
    with local_client() as client:
        created = _put(client, "deleted-session", title="待删除")
        assert created.status_code == 200
        old = created.json()["data"]
        assert client.delete("/api/agent/sessions/deleted-session").status_code == 200

        stale = _put(client, "deleted-session", title="不应重建", base=old["updated_at"])
        assert stale.status_code == 409
        assert stale.json()["code"] == "session_conflict"
        assert stale.json()["detail"] == CONFLICT_DETAIL
        assert client.get("/api/agent/sessions/deleted-session").status_code == 404
        assert client.get("/api/agent/sessions").json()["data"]["items"] == []

        recreated = _put(client, "deleted-session", title="兼容重建")
        assert recreated.status_code == 200
        assert recreated.json()["data"]["created_at"] != old["created_at"]


def test_busy_writes_are_distinct_from_session_conflicts() -> None:
    with local_client() as client:
        created = _put(client, "busy-session", title="忙测试")
        assert created.status_code == 200
        base = created.json()["data"]["updated_at"]

        queued = jobs.Job(id="queued-agent-session-test", kind="test", title="queued")
        with jobs.MANAGER.lock:
            jobs.MANAGER.jobs[queued.id] = queued
        try:
            for response in (
                _put(client, "busy-session", title="忙", base=base),
                client.patch("/api/agent/sessions/busy-session", json={"title": "忙"}),
                client.delete("/api/agent/sessions/busy-session"),
            ):
                assert response.status_code == 409
                assert response.json()["code"] == "busy"
                assert response.json()["detail"] != CONFLICT_DETAIL
            assert client.get("/api/agent/sessions").status_code == 200
            assert client.get("/api/agent/sessions/busy-session").status_code == 200
        finally:
            with jobs.MANAGER.lock:
                jobs.MANAGER.jobs.pop(queued.id, None)

        with jobs.MANAGER.maintenance_gate("test", "测试维护"):
            maintenance = _put(client, "busy-session", title="维护", base=base)
            assert maintenance.status_code == 409
            assert maintenance.json()["code"] == "busy"
            assert client.get("/api/agent/sessions").status_code == 200

        stale = _put(client, "busy-session", title="冲突", base="2000-01-01T00:00:00.000000+00:00")
        assert stale.status_code == 409
        assert stale.json()["code"] == "session_conflict"
        assert stale.json()["detail"] == CONFLICT_DETAIL


def test_errors_and_logs_do_not_echo_titles_messages_or_keys(monkeypatch, caplog) -> None:
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "fixture-secret-key")
    caplog.set_level(logging.DEBUG)
    secret_title = "密" * 81
    secret_message = "TOP-SECRET-MESSAGE"

    with local_client() as client:
        title_error = _put(
            client,
            "secret-title",
            title=secret_title,
            messages=[{"role": "user", "content": secret_message}],
        )
        assert title_error.status_code == 400
        assert secret_title not in title_error.text
        assert secret_message not in title_error.text

        too_many = _put(
            client,
            "secret-messages",
            messages=[{"role": "user", "content": secret_message} for _ in range(agent_sessions.MAX_MESSAGES + 1)],
        )
        assert too_many.status_code == 413
        assert secret_message not in too_many.text

        malformed = '{"title": "' + secret_message + '", "messages": [}'
        bad_json = client.put(
            "/api/agent/sessions/secret-json",
            content=malformed,
            headers={"content-type": "application/json"},
        )
        assert bad_json.status_code == 400
        assert secret_message not in bad_json.text

        huge = _put(
            client,
            "secret-huge",
            messages=[{"role": "user", "content": secret_message + "x" * agent_sessions.MAX_SESSION_BYTES}],
        )
        assert huge.status_code == 413
        assert secret_message not in huge.text

    assert secret_title not in caplog.text
    assert secret_message not in caplog.text
    assert "fixture-secret-key" not in caplog.text


class _FakeBodyRequest:
    """Minimal streaming request used to exercise the transport limit."""

    def __init__(self, chunks: list[bytes], content_length: int | None = None) -> None:
        self.headers = {} if content_length is None else {"content-length": str(content_length)}
        self._chunks = chunks
        self.stream_started = False

    async def stream(self):
        self.stream_started = True
        for chunk in self._chunks:
            yield chunk


def test_request_body_limit_is_enforced_while_streaming(monkeypatch) -> None:
    monkeypatch.setattr(agent_sessions_api, "MAX_REQUEST_BYTES", 64)
    monkeypatch.setattr(agent_sessions, "MAX_REQUEST_BYTES", 64)

    streamed = _FakeBodyRequest([b'{"title":"', b"x" * 80, b'"}'])
    with pytest.raises(agent_sessions.AgentSessionsError) as streamed_error:
        asyncio.run(agent_sessions_api._read_json_object(streamed))
    assert streamed_error.value.status_code == 413
    assert streamed_error.value.code == "too_large"
    assert streamed_error.value.detail

    declared = _FakeBodyRequest([b"x"], content_length=65)
    with pytest.raises(agent_sessions.AgentSessionsError) as declared_error:
        asyncio.run(agent_sessions_api._read_json_object(declared))
    assert declared_error.value.status_code == 413
    assert declared.stream_started is False

    valid = b'{"title":"x","messages":[]}'
    monkeypatch.setattr(agent_sessions_api, "MAX_REQUEST_BYTES", len(valid))
    monkeypatch.setattr(agent_sessions, "MAX_REQUEST_BYTES", len(valid))
    parsed = asyncio.run(
        agent_sessions_api._read_json_object(_FakeBodyRequest([valid[:5], valid[5:]]))
    )
    assert parsed == {"title": "x", "messages": []}

    monkeypatch.setattr(agent_sessions_api, "MAX_REQUEST_BYTES", 1024)
    monkeypatch.setattr(agent_sessions, "MAX_REQUEST_BYTES", 1024)
    secret = "TOP-SECRET-MESSAGE"
    malformed = ('{"title": "' + secret + '", "messages": [}').encode("utf-8")
    with pytest.raises(agent_sessions.AgentSessionsError) as invalid:
        asyncio.run(agent_sessions_api._read_json_object(_FakeBodyRequest([malformed])))
    assert invalid.value.status_code == 400
    assert secret not in invalid.value.detail


def test_http_transport_limit_applies_to_put_and_patch(monkeypatch) -> None:
    monkeypatch.setattr(agent_sessions_api, "MAX_REQUEST_BYTES", 64)
    monkeypatch.setattr(agent_sessions, "MAX_REQUEST_BYTES", 64)
    big = "x" * 200
    with local_client() as client:
        put = client.put(
            "/api/agent/sessions/transport-limit",
            json={"title": big, "messages": []},
        )
        assert put.status_code == 413
        assert put.json()["code"] == "too_large"
        patch = client.patch("/api/agent/sessions/transport-limit", json={"title": big})
        assert patch.status_code == 413
        assert patch.json()["code"] == "too_large"
        assert client.get("/api/agent/sessions/transport-limit").status_code == 404


def test_transport_accepts_a_valid_session_just_below_eight_mib() -> None:
    content = "x" * (agent_sessions.MAX_SESSION_BYTES - 64 * 1024)
    with local_client() as client:
        response = _put(
            client,
            "near-eight-mib",
            title="接近上限",
            messages=[{"role": "user", "content": content}],
        )
        assert response.status_code == 200, response.text[:200]
        assert len(response.json()["data"]["messages"][0]["content"]) == len(content)


def test_write_first_holds_the_maintenance_lease_until_storage_finishes(monkeypatch) -> None:
    entered, release = threading.Event(), threading.Event()
    original_atomic_write = agent_sessions._atomic_write

    def held_write(path, data):
        if Path(path).name == "write-first.json":
            entered.set()
            assert release.wait(10)
        return original_atomic_write(path, data)

    monkeypatch.setattr(agent_sessions, "_atomic_write", held_write)
    outcome: dict[str, object] = {}
    with local_client() as client:
        def attempt() -> None:
            outcome["response"] = _put(client, "write-first", title="写入先")

        thread = threading.Thread(target=attempt, daemon=True)
        thread.start()
        try:
            assert entered.wait(5)
            with pytest.raises(jobs.ManagerBusyError) as exc:
                with jobs.MANAGER.maintenance_gate("settings", "测试维护"):
                    pass
            assert exc.value.code == "busy"
        finally:
            release.set()
        thread.join(10)
        assert not thread.is_alive()
        assert outcome["response"].status_code == 200
        assert _detail(client, "write-first")["title"] == "写入先"


def test_maintenance_first_rejects_writes_but_keeps_reads_available() -> None:
    data = config.PATHS.data
    started = threading.Event()
    outcome: dict[str, object] = {}
    with local_client() as client:
        with jobs.MANAGER.maintenance_gate("settings", "测试维护"):
            def attempt() -> None:
                started.set()
                outcome["response"] = _put(client, "maintenance-first", title="维护先")

            thread = threading.Thread(target=attempt, daemon=True)
            thread.start()
            assert started.wait(5)
            thread.join(10)
            assert not thread.is_alive()
            assert outcome["response"].status_code == 409
            assert outcome["response"].json()["code"] == "busy"
            assert client.get("/api/agent/sessions").status_code == 200
            assert client.get("/api/agent/sessions/maintenance-first").status_code == 404
            assert not (data / "agent").exists()
        assert not (data / "agent").exists()


def test_read_paths_do_not_create_storage_or_write_a_repaired_index_during_maintenance() -> None:
    data = config.PATHS.data
    with local_client() as client:
        with jobs.MANAGER.maintenance_gate("settings", "测试维护"):
            assert client.get("/api/agent/sessions").json()["data"]["items"] == []
            assert client.get("/api/agent/sessions/missing-session").status_code == 404
            assert not (data / "agent").exists()

        assert _put(client, "read-cache", messages=[{"role": "user", "content": "缓存"}]).status_code == 200
        index_path = _index_path()
        assert index_path.is_file()
        index_path.write_text("{not-json", encoding="utf-8")

        with jobs.MANAGER.maintenance_gate("settings", "测试维护"):
            items = client.get("/api/agent/sessions").json()["data"]["items"]
            assert [item["id"] for item in items] == ["read-cache"]
            assert index_path.read_text(encoding="utf-8") == "{not-json"

        items = client.get("/api/agent/sessions").json()["data"]["items"]
        assert [item["id"] for item in items] == ["read-cache"]
        repaired = json.loads(index_path.read_text(encoding="utf-8"))
        assert repaired["version"] == 1
        assert [item["id"] for item in repaired["items"]] == ["read-cache"]


def test_reads_during_data_migration_do_not_recreate_the_old_agent_tree(tmp_path, monkeypatch) -> None:
    old = tmp_path / "old-data"
    new = tmp_path / "new-data"
    old.mkdir()
    monkeypatch.setattr(config.PATHS, "data", old)

    moved, release = threading.Event(), threading.Event()
    original_rewrite = data_migrate._rewrite_tree

    def held_rewrite(*args, **kwargs):
        moved.set()
        assert release.wait(10)
        return original_rewrite(*args, **kwargs)

    monkeypatch.setattr(data_migrate, "_rewrite_tree", held_rewrite)
    outcome: dict[str, object] = {}
    with local_client() as client:
        assert _put(client, "migrate-live", title="迁移").status_code == 200

        def migration() -> None:
            with jobs.MANAGER.maintenance_gate("settings", "迁移数据目录"):
                outcome["result"] = migrate_data_dir(old, new)

        thread = threading.Thread(target=migration, daemon=True)
        thread.start()
        try:
            assert moved.wait(5)
            assert not (old / "agent").exists()
            assert client.get("/api/agent/sessions").json()["data"]["items"] == []
            assert client.get("/api/agent/sessions/migrate-live").status_code == 404
            assert not (old / "agent").exists()
        finally:
            release.set()
        thread.join(10)
        assert not thread.is_alive()

        assert outcome["result"] is not None
        assert not (old / "agent").exists()
        assert (new / "agent" / "sessions" / "migrate-live.json").is_file()

        monkeypatch.setattr(config.PATHS, "data", new)
        items = client.get("/api/agent/sessions").json()["data"]["items"]
        assert [item["id"] for item in items] == ["migrate-live"]


def test_real_main_app_keeps_session_errors_in_json_and_routes_unknown_subpaths_to_404(
    tmp_path, monkeypatch
) -> None:
    assert main_module.app is api.app
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html><title>GCAM Studio</title>", encoding="utf-8")
    monkeypatch.setattr(main_module, "_dist", web)

    with TestClient(
        main_module.app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
    ) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "GCAM Studio" in page.text

        # A single-segment invalid id still reaches the business route and keeps
        # its own validation error.
        invalid = client.get("/api/agent/sessions/short")
        assert invalid.status_code == 400
        assert invalid.headers["content-type"].startswith("application/json")
        assert invalid.json()["code"] == "invalid_input"
        assert "会话 ID 无效" in invalid.json()["detail"]

        # A genuinely unknown multi-segment URL is a routing 404, not a session
        # validation error, and must never be answered with the SPA page.
        for path in ("/api/agent/sessions/extra/more", "/api/agent/sessions/a/b/c"):
            response = client.get(path)
            assert response.status_code == 404, (path, response.text[:200])
            assert response.json() == {"detail": "接口不存在", "code": "not_found"}
            assert "text/html" not in response.headers.get("content-type", "")

        blocked = client.put(
            "/api/agent/sessions/extra/more",
            json={"title": "x", "messages": []},
        )
        assert blocked.status_code == 404
        assert blocked.json() == {"detail": "接口不存在", "code": "not_found"}

        unknown = client.get("/api/definitely-missing")
        assert unknown.status_code == 404
        assert unknown.headers["content-type"].startswith("application/json")
        assert unknown.json() == {"detail": "接口不存在", "code": "not_found"}
        assert client.get("/api/settings").status_code == 200
