"""Bounded, cancellable subprocesses with lossless line streaming."""
from __future__ import annotations

import os
import queue
import subprocess
import threading
import time
from pathlib import Path


class JobCancelled(RuntimeError):
    pass


class NonconvergenceStop(RuntimeError):
    """The run was stopped by Studio itself after the configured failure threshold."""


NONCONVERGENCE_STOP_DETAIL = "连续两个计算期未收敛，已按本次设置自动停止运行。"
EARLY_STOP_NO_RESULTS = "提前停止的运行不会生成结果库。"
NONCONVERGENCE_STOP_MESSAGE = NONCONVERGENCE_STOP_DETAIL + EARLY_STOP_NO_RESULTS


# Progress callbacks only need coarse granularity.  Keeping this above the
# queue poll interval avoids repeatedly doing filesystem work while GCAM emits
# a burst of stdout lines.
TICK_INTERVAL_SECONDS = 1.0


def terminate_tree(proc) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        result = subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
            timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode == 0:
            return
    proc.kill()


def run_streaming(cmd, *, cwd, env, log_path: Path, log_fn=None, process_cb=None, timeout=14400, on_started=None, on_tick=None, stop_requested=None):
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    lines: queue.Queue = queue.Queue()

    def read() -> None:
        try:
            for line in proc.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    reader = threading.Thread(target=read, daemon=True)
    started = time.monotonic()
    # Tick once as the stream starts, then at a coarse interval so a burst of
    # stdout cannot cause filesystem work on every line.
    next_tick = started
    stopping = False

    def should_stop() -> bool:
        if stop_requested is None:
            return False
        try:
            return bool(stop_requested())
        except Exception:
            # A stop predicate must never turn a model run into a failure.
            return False

    def maybe_tick() -> None:
        """Give a quiet stdout pipe a chance to run a low-frequency callback."""
        nonlocal next_tick
        if on_tick is None:
            return
        now = time.monotonic()
        if now < next_tick:
            return
        next_tick = now + TICK_INTERVAL_SECONDS
        try:
            on_tick()
        except Exception:
            # A progress watcher must never turn a model run into a failure.
            pass

    try:
        if on_started:
            on_started()
        if process_cb:
            process_cb(proc)
        reader.start()
        with log_path.open("w", encoding="utf-8") as output:
            while True:
                if time.monotonic() - started > timeout:
                    raise TimeoutError(f"运行超过 {timeout / 3600:g} 小时，已停止进程。日志：{log_path}")
                if not stopping and should_stop():
                    # Only the process tree we own is terminated; the caller's
                    # verdict is carried by NonconvergenceStop, never invented
                    # from an exit code.
                    stopping = True
                    terminate_tree(proc)
                maybe_tick()
                try:
                    line = lines.get(timeout=0.5)
                except queue.Empty:
                    continue
                if line is None:
                    break
                output.write(line)
                output.flush()
                # After Studio's own stop decision, remaining buffered engine
                # output is preserved in the log file but must not extend the
                # recorded failure sequence.
                if log_fn and line.strip() and not stopping:
                    log_fn(line.rstrip("\r\n"))
        if stopping:
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                # Retry once, but always report Studio's own stop reason.
                terminate_tree(proc)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            if getattr(getattr(process_cb, "__self__", None), "cancel_requested", False):
                raise JobCancelled("任务已取消")
            raise NonconvergenceStop(NONCONVERGENCE_STOP_MESSAGE)
        proc.wait(timeout=30)
        if getattr(getattr(process_cb, "__self__", None), "cancel_requested", False):
            raise JobCancelled("任务已取消")
        return proc.returncode
    finally:
        if proc.poll() is None:
            terminate_tree(proc)
        if reader.ident is not None:
            reader.join(timeout=5)
        if proc.stdout:
            proc.stdout.close()
