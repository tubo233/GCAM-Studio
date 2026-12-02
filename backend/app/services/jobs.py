from __future__ import annotations

import queue
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from .processes import JobCancelled, terminate_tree


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class ManagerBusyError(RuntimeError):
    """Raised when an operation is blocked by an active job or maintenance lock."""

    def __init__(self, detail: str = "环境维护中，请结束后再提交任务。", code: str = "busy", status_code: int = 409) -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status_code = status_code


BusyError = ManagerBusyError


@dataclass
class Job:
    id: str
    kind: str
    title: str
    status: str = "queued"  # queued|running|success|failed|cancelled
    progress: float = 0.0
    logs: list[str] = field(default_factory=list)
    result: Any = None
    error: str = ""
    created_at: str = field(default_factory=utcnow)
    started_at: str | None = None
    finished_at: str | None = None
    cancel_requested: bool = False
    process: Any = None
    profile_id: str = ""
    log_offset: int = 0
    updated_at: str = field(default_factory=utcnow)
    _log_lock: Any = field(default_factory=threading.RLock, repr=False, compare=False)
    _lease_token: str | None = field(default=None, repr=False, compare=False)

    @property
    def lease_token(self) -> str | None:
        return self._lease_token

    def log(self, line: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        with self._log_lock:
            self.logs.append(f"[{stamp}] {line}")
            self.updated_at = utcnow()
            if len(self.logs) > 20000:
                self.log_offset += len(self.logs) - 10000
                self.logs = self.logs[-10000:]

    def logs_since(self, idx: int):
        with self._log_lock:
            start = max(idx, self.log_offset)
            return start, self.logs[start - self.log_offset:].copy()

    def check_cancelled(self) -> None:
        if self.cancel_requested:
            raise JobCancelled("任务已取消")

    def register_process(self, proc) -> None:
        self.process = proc
        if self.cancel_requested:
            terminate_tree(proc)
            self.check_cancelled()

    def to_dict(self, include_logs: bool = False) -> dict[str, Any]:
        d = {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "progress": self.progress,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "log_count": self.log_offset + len(self.logs),
            "log_offset": self.log_offset,
            "profile_id": self.profile_id,
            "updated_at": self.updated_at,
        }
        if include_logs:
            d["logs"] = self.logs
        if self.result is not None:
            d["result"] = self.result
        return d


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.queue: queue.Queue[str] = queue.Queue()
        self.lock = threading.RLock()
        self._maintenance_lease: dict[str, Any] | None = None
        self.worker = threading.Thread(target=self._loop, daemon=True, name="gcam-studio-worker")
        self.worker.start()

    def _active_job_locked(
        self,
        profile_id: str | None = None,
        *,
        exclude_job_id: str | None = None,
    ) -> Job | None:
        for job in self.jobs.values():
            if exclude_job_id and job.id == exclude_job_id:
                continue
            if profile_id is not None and job.profile_id != profile_id:
                continue
            if job.status in ("queued", "running"):
                return job
        return None

    def _release_job_lease_locked(self, job: Job) -> None:
        token = getattr(job, "_lease_token", None)
        if token and self._maintenance_lease and self._maintenance_lease.get("token") == token:
            self._maintenance_lease = None

    def active_job(self, profile_id: str | None = None) -> Job | None:
        with self.lock:
            return self._active_job_locked(profile_id=profile_id)

    def active_maintenance(self) -> dict[str, Any] | None:
        with self.lock:
            if self._maintenance_lease is None:
                return None
            return {
                "kind": self._maintenance_lease["kind"],
                "title": self._maintenance_lease["title"],
                "owner_job_id": self._maintenance_lease.get("owner_job_id"),
            }

    def is_idle(self) -> bool:
        with self.lock:
            return self._maintenance_lease is None and self._active_job_locked() is None

    def lease_active(self, lease_token: str) -> bool:
        if not isinstance(lease_token, str) or not lease_token:
            return False
        with self.lock:
            lease = self._maintenance_lease
            if lease is None or lease.get("token") != lease_token:
                return False
            owner_job_id = lease.get("owner_job_id")
            if not owner_job_id:
                return True
            owner = self.jobs.get(owner_job_id)
            return owner is not None and owner.status in ("queued", "running")

    @contextmanager
    def maintenance_gate(
        self,
        kind: str = "maintenance",
        title: str = "环境维护",
        *,
        lease_token: str | None = None,
    ) -> Iterator[str]:
        """Acquire exclusive maintenance access without blocking.

        When ``lease_token`` is supplied, only the currently running download job
        that owns that active lease may re-enter to switch installed components.
        """
        if lease_token is not None:
            if not isinstance(lease_token, str) or not lease_token:
                raise ManagerBusyError("环境维护中，请结束后再操作。")
            with self.lock:
                lease = self._maintenance_lease
                if lease is None:
                    if self._active_job_locked() is not None:
                        raise ManagerBusyError("有任务正在排队或运行，请结束后再操作。")
                    raise ManagerBusyError("环境维护租约无效或已过期。")
                if lease.get("token") != lease_token:
                    raise ManagerBusyError("环境维护中，请结束后再操作。")
                owner_job_id = lease.get("owner_job_id")
                owner = self.jobs.get(owner_job_id) if owner_job_id else None
                if owner is None or owner.status != "running" or owner.cancel_requested:
                    raise ManagerBusyError("环境维护租约无效或已过期。")
                if self._active_job_locked(exclude_job_id=owner_job_id) is not None:
                    raise ManagerBusyError("有任务正在排队或运行，请结束后再操作。")
                if int(lease.get("in_use", 0)) != 0:
                    raise ManagerBusyError("环境维护中，请结束后再操作。")
                lease["in_use"] = 1
                lease["holder_thread"] = threading.get_ident()
            try:
                yield lease_token
            finally:
                with self.lock:
                    lease = self._maintenance_lease
                    if lease is not None and lease.get("token") == lease_token:
                        lease["in_use"] = 0
                        lease["holder_thread"] = None
            return

        token = uuid.uuid4().hex
        with self.lock:
            if self._maintenance_lease is not None:
                raise ManagerBusyError("环境维护中，请结束后再操作。")
            if self._active_job_locked() is not None:
                raise ManagerBusyError("有任务正在排队或运行，请结束后再操作。")
            self._maintenance_lease = {
                "token": token,
                "kind": kind,
                "title": title,
                "owner_job_id": None,
                "in_use": 1,
                "holder_thread": threading.get_ident(),
            }
        try:
            yield token
        finally:
            with self.lock:
                if self._maintenance_lease is not None and self._maintenance_lease.get("token") == token:
                    self._maintenance_lease = None

    def submit(self, kind: str, title: str, fn: Callable[[Job], Any], profile_id: str = "") -> Job:
        job = Job(id=uuid.uuid4().hex[:12], kind=kind, title=title, profile_id=profile_id)
        setattr(job, "_fn", fn)
        with self.lock:
            if self._maintenance_lease is not None:
                raise ManagerBusyError("环境维护中，请结束后再提交任务。")
            self.jobs[job.id] = job
            self.queue.put(job.id)
        return job

    def submit_download(
        self,
        title: str,
        fn: Callable[[Job], Any],
        *,
        kind: str = "env_download",
        profile_id: str = "",
        precheck: Callable[[], Any] | None = None,
    ) -> Job:
        """Atomically verify idle, optionally run precheck under lock, and enqueue a download job."""
        token = uuid.uuid4().hex
        with self.lock:
            if self._maintenance_lease is not None:
                raise ManagerBusyError("环境维护中，请结束后再操作。")
            if self._active_job_locked() is not None:
                raise ManagerBusyError("有任务正在排队或运行，请结束后再操作。")
            self._maintenance_lease = {
                "token": token,
                "kind": kind,
                "title": title,
                "owner_job_id": None,
                "in_use": 1,
                "holder_thread": threading.get_ident(),
            }
        try:
            if precheck is not None:
                precheck()
            job = Job(
                id=uuid.uuid4().hex[:12],
                kind=kind,
                title=title,
                profile_id=profile_id,
                _lease_token=token,
            )
            setattr(job, "_fn", fn)
            with self.lock:
                if self._maintenance_lease is None or self._maintenance_lease.get("token") != token:
                    raise ManagerBusyError("环境维护租约无效或已过期。")
                self._maintenance_lease["owner_job_id"] = job.id
                self._maintenance_lease["in_use"] = 0
                self._maintenance_lease["holder_thread"] = None
                self.jobs[job.id] = job
                self.queue.put(job.id)
            return job
        except Exception:
            with self.lock:
                if self._maintenance_lease is not None and self._maintenance_lease.get("token") == token:
                    self._maintenance_lease = None
            raise

    def get(self, job_id: str) -> Job | None:
        with self.lock:
            return self.jobs.get(job_id)

    def list(self) -> list[dict[str, Any]]:
        with self.lock:
            snapshot = list(self.jobs.values())
        return [j.to_dict() for j in sorted(snapshot, key=lambda x: x.created_at, reverse=True)]

    def cancel(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                return False
            if job.status in ("success", "failed", "cancelled"):
                return False
            job.cancel_requested = True
            proc = job.process
        job.log("收到取消请求…")
        if proc is not None:
            try:
                terminate_tree(proc)
            except Exception as exc:
                job.log(f"终止进程失败：{exc}")
        return True

    def _loop(self) -> None:
        while True:
            job_id = self.queue.get()
            with self.lock:
                job = self.jobs.get(job_id)
                if not job:
                    continue
                if job.cancel_requested:
                    job.status = "cancelled"
                    job.finished_at = utcnow()
                    job.updated_at = job.finished_at
                    self._release_job_lease_locked(job)
                    continue
                job.status = "running"
                job.started_at = utcnow()
                job.updated_at = job.started_at
            fn = getattr(job, "_fn", None)
            final_status = "failed"
            try:
                if fn is None:
                    raise RuntimeError("job function missing")
                result = fn(job)
                if job.cancel_requested:
                    final_status = "cancelled"
                else:
                    job.result = result
                    job.progress = 1.0
                    final_status = "success"
            except Exception as exc:
                cancelled = job.cancel_requested or isinstance(exc, JobCancelled)
                job.error = str(exc)
                job.log(f"{'已取消' if cancelled else '失败'}：{exc}")
                final_status = "cancelled" if cancelled else "failed"
            finally:
                job.process = None
                with self.lock:
                    job.status = final_status
                    job.finished_at = utcnow()
                    job.updated_at = job.finished_at
                    self._release_job_lease_locked(job)


MANAGER = JobManager()
