"""后台异步任务管理（防长耗时视频生成触发 Agent 工具调用超时）。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from .config import AppConfig


def _atomic_write(path: str, obj: Any) -> None:
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".job-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


class JobStore:
    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.cfg.ensure_dirs()

    def job_file(self, job_id: str) -> str:
        safe = os.path.basename(job_id)
        return os.path.join(self.cfg.jobs_dir, f"{safe}.json")

    def log_file(self, job_id: str) -> str:
        safe = os.path.basename(job_id)
        return os.path.join(self.cfg.jobs_dir, f"{safe}.log")

    def create_and_spawn(
        self,
        cli_script: str,
        kind: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        ts = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        job_id = f"job-{ts}-{uuid.uuid4().hex[:8]}"
        now = int(time.time())
        record: Dict[str, Any] = {
            "job_id": job_id,
            "kind": kind,
            "status": "queued",
            "created_at": now,
            "updated_at": now,
            "pid": None,
            "progress": "已入队",
            "payload": payload,
            "result": None,
            "error": None,
            "error_code": None,
            "log_file": self.log_file(job_id),
        }
        _atomic_write(self.job_file(job_id), record)

        log_fp = open(self.log_file(job_id), "ab")
        try:
            env = dict(os.environ)
            env["MUSE_MEDIA_HOME"] = self.cfg.home_dir
            if self.cfg.browser_path:
                env["MUSE_MEDIA_BROWSER"] = self.cfg.browser_path
            cmd = [sys.executable, os.path.abspath(cli_script), "_run-job", job_id]
            kwargs: Dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": log_fp,
                "stderr": subprocess.STDOUT,
                "env": env,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **kwargs)
        finally:
            log_fp.close()

        record["pid"] = proc.pid
        record["status"] = "running"
        record["updated_at"] = int(time.time())
        _atomic_write(self.job_file(job_id), record)
        return record

    def read(self, job_id: str) -> Optional[Dict[str, Any]]:
        path = self.job_file(job_id)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                rec = json.load(f)
        except Exception:
            return None
        if rec.get("status") in ("queued", "running"):
            pid = rec.get("pid")
            if pid and not _is_pid_alive(int(pid)):
                rec["status"] = "failed"
                rec["error_code"] = rec.get("error_code") or "WORKER_EXITED"
                rec["error"] = rec.get("error") or "后台任务进程意外退出，请查看日志文件"
                rec["updated_at"] = int(time.time())
                _atomic_write(path, rec)
        return rec

    def update(self, job_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        rec = self.read(job_id)
        if rec is None:
            return None
        rec.update(fields)
        rec["updated_at"] = int(time.time())
        _atomic_write(self.job_file(job_id), rec)
        return rec

    def execute_job(self, job_id: str, runner: Callable[[Dict[str, Any], Callable[[str], None]], Dict[str, Any]]) -> Dict[str, Any]:
        rec = self.read(job_id)
        if rec is None:
            raise KeyError(f"任务不存在: {job_id}")
        self.update(job_id, status="running", pid=os.getpid(), progress="启动生成引擎...")

        def on_log(msg: str) -> None:
            ts = time.strftime("%H:%M:%S", time.localtime())
            sys.stderr.write(f"[{ts}] {msg}\n")
            sys.stderr.flush()
            self.update(job_id, progress=msg[:240])

        try:
            result = runner(rec["payload"], on_log)
            return self.update(
                job_id,
                status="completed",
                progress="已完成",
                result=result,
                error=None,
                error_code=None,
            ) or rec
        except Exception as exc:
            code = getattr(exc, "code", "JOB_FAILED")
            return self.update(
                job_id,
                status="failed",
                progress="执行失败",
                error=str(exc),
                error_code=code,
            ) or rec

    def wait(self, job_id: str, timeout: int = 600, poll: float = 1.0) -> Dict[str, Any]:
        dl = time.monotonic() + timeout
        while True:
            rec = self.read(job_id)
            if rec is None:
                raise KeyError(f"任务不存在: {job_id}")
            if rec.get("status") in ("completed", "failed"):
                return rec
            if time.monotonic() >= dl:
                return rec
            time.sleep(poll)

    def list_jobs(self, limit: int = 20) -> List[Dict[str, Any]]:
        if not os.path.isdir(self.cfg.jobs_dir):
            return []
        items = []
        for fn in os.listdir(self.cfg.jobs_dir):
            if not fn.endswith(".json"):
                continue
            job_id = fn[:-5]
            rec = self.read(job_id)
            if rec:
                items.append(rec)
        items.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
        return items[:limit]
