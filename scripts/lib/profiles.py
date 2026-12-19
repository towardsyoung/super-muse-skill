"""多 Profile 注册表、跨进程文件锁、视频 24h 冷却与负载均衡轮换调度器。

账号隔离与并发安全保证：
- 全局 state.json 读写均受 state.lock 保护，采用「加锁 -> 读最新 -> 变更 -> 原子替换」模式；
- 每个 Profile 拥有独立目录 (<home>/profiles/<name>/) 与独立排他锁 profile.lock；
- 多进程并发调用时自动分流至不同空闲 Profile，同一 Profile 绝不同时启动两个浏览器。
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from .config import (
    AppConfig,
    DEVICE_COOKIE,
    ESSENTIAL_COOKIE,
    ONE_TAP_COOKIE,
    VML_COOKIE,
    validate_profile_name,
)
from .proxy_relay import parse_proxy_url, redact_proxy

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


VIDEO_WINDOW_SEC = 86400
VIDEO_QUOTA_MIN_COOLDOWN = 1800      # 至少冷却 30 分钟
VIDEO_QUOTA_MAX_COOLDOWN = 6 * 3600  # 单次最长冷却 6 小时
VIDEO_QUOTA_BUFFER_SEC = 300         # 超过最旧记录 24h 后额外留 5 分钟缓冲
VIDEO_TIMEOUT_SHORT_COOLDOWN = 1200  # 偶发超时冷却 20 分钟
VIDEO_TIMEOUT_HIGH_USAGE = 25        # 24h 已出 >=25 条再超时视为大概率触顶


class FileLock:
    """跨平台进程间文件排他锁。"""

    def __init__(self, path: str):
        self.path = path
        self._fp: Optional[Any] = None

    def try_acquire(self) -> bool:
        if self._fp is not None:
            return True
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fp = open(self.path, "a+", encoding="utf-8")
        try:
            if sys.platform == "win32":
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fp = fp
            return True
        except OSError:
            fp.close()
            return False

    def acquire(self, timeout: float = 30.0, poll_interval: float = 0.05) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if self.try_acquire():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll_interval)

    def release(self) -> None:
        fp = self._fp
        self._fp = None
        if fp is None:
            return
        try:
            if sys.platform == "win32":
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fp.close()
            except OSError:
                pass

    def __enter__(self) -> "FileLock":
        if not self.acquire():
            raise TimeoutError(f"获取文件锁超时: {self.path}")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()


def is_lock_busy(path: str) -> bool:
    """非阻塞探测某文件锁当前是否被其他进程持有。"""
    if not os.path.exists(path):
        return False
    lk = FileLock(path)
    if lk.try_acquire():
        lk.release()
        return False
    return True


def _atomic_write_json(path: str, data: Any) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _is_pos(value: Any) -> bool:
    try:
        return int(value) > 0
    except (TypeError, ValueError):
        return False


def _prune_video_ts(profile: Dict[str, Any], now: Optional[float] = None) -> List[int]:
    cur = int(time.time() if now is None else now)
    cutoff = cur - VIDEO_WINDOW_SEC
    raw = profile.get("video_timestamps") or []
    return sorted(int(x) for x in raw if isinstance(x, (int, float)) and int(x) > cutoff)


def _compute_expires_at(cookie_expires: Dict[str, int]) -> Optional[int]:
    vml = cookie_expires.get(VML_COOKIE)
    sess = cookie_expires.get(ESSENTIAL_COOKIE)
    vals = [int(v) for v in (vml, sess) if _is_pos(v)]
    if vals:
        return min(vals)
    all_vals = [int(v) for v in cookie_expires.values() if _is_pos(v)]
    return min(all_vals) if all_vals else None


class ProfileStore:
    """多 Profile 持久化存储与轮换调度器。"""

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.cfg.ensure_dirs()

    def _read_unlocked(self) -> Dict[str, Any]:
        if not os.path.isfile(self.cfg.state_file):
            return {"version": 1, "profiles": {}}
        try:
            with open(self.cfg.state_file, "r", encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, dict) and isinstance(obj.get("profiles"), dict):
                return obj
        except Exception:
            pass
        return {"version": 1, "profiles": {}}

    def _mutate(self, fn: Callable[[Dict[str, Any]], Any]) -> Any:
        with FileLock(self.cfg.state_lock_file):
            state = self._read_unlocked()
            result = fn(state)
            _atomic_write_json(self.cfg.state_file, state)
            return result

    def _read(self) -> Dict[str, Any]:
        with FileLock(self.cfg.state_lock_file):
            return self._read_unlocked()

    def ensure_profile_dirs(self, name: str) -> Tuple[str, str]:
        chrome_dir = self.cfg.profile_chrome_dir(name)
        tmp_dir = self.cfg.profile_tmp_dir(name)
        os.makedirs(chrome_dir, exist_ok=True)
        os.makedirs(tmp_dir, exist_ok=True)
        return chrome_dir, tmp_dir

    def next_default_name(self) -> str:
        state = self._read()
        profiles = state["profiles"]
        if "default" not in profiles:
            return "default"
        idx = 2
        while f"acc{idx}" in profiles:
            idx += 1
        return f"acc{idx}"

    def upsert_profile(
        self,
        name: str,
        proxy_url: Optional[str] = None,
        clear_proxy: bool = False,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        safe = validate_profile_name(name)
        self.ensure_profile_dirs(safe)
        parsed_proxy = None
        if proxy_url is not None and not clear_proxy:
            parsed_proxy = parse_proxy_url(proxy_url)

        def _op(state: Dict[str, Any]) -> Dict[str, Any]:
            now = int(time.time())
            p = state["profiles"].get(safe)
            if p is None:
                p = {
                    "name": safe,
                    "enabled": True,
                    "auth_ok": None,
                    "note": "",
                    "proxy": None,
                    "created_at": now,
                    "last_used": None,
                    "last_checked": None,
                    "use_count": 0,
                    "cookie_expires": {},
                    "one_tap_ready": False,
                    "quota": None,
                    "video_timestamps": [],
                    "video_cooldown_until": 0,
                    "video_cooldown_reason": "",
                    "video_quota_streak": 0,
                    "video_timeout_streak": 0,
                }
                state["profiles"][safe] = p
            if clear_proxy:
                p["proxy"] = None
            elif parsed_proxy is not None:
                p["proxy"] = parsed_proxy
            if note is not None:
                p["note"] = note[:300]
            return dict(p)

        return self._mutate(_op)

    def get_profile(self, name: str) -> Optional[Dict[str, Any]]:
        safe = validate_profile_name(name)
        state = self._read()
        p = state["profiles"].get(safe)
        return dict(p) if p else None

    def public_profile(self, profile: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
        cur = int(time.time() if now is None else now)
        vts = _prune_video_ts(profile, cur)
        v_until = int(profile.get("video_cooldown_until") or 0)
        ce = profile.get("cookie_expires") or {}
        name = profile["name"]
        return {
            "name": name,
            "enabled": bool(profile.get("enabled", True)),
            "auth_ok": profile.get("auth_ok"),
            "note": profile.get("note") or "",
            "proxy": redact_proxy(profile.get("proxy")),
            "created_at": profile.get("created_at"),
            "last_used": profile.get("last_used"),
            "last_checked": profile.get("last_checked"),
            "use_count": int(profile.get("use_count") or 0),
            "expires_at": _compute_expires_at(ce),
            "sess_expires_at": ce.get(ESSENTIAL_COOKIE),
            "vml_expires_at": ce.get(VML_COOKIE),
            "onetap_expires_at": ce.get(ONE_TAP_COOKIE),
            "device_expires_at": ce.get(DEVICE_COOKIE),
            "one_tap_ready": bool(profile.get("one_tap_ready")),
            "quota": profile.get("quota"),
            "video_24h_count": len(vts),
            "video_next_slot_at": (min(vts) + VIDEO_WINDOW_SEC) if vts else None,
            "video_cooldown_until": v_until if v_until > cur else None,
            "video_cooldown_left": max(0, v_until - cur),
            "video_cooldown_reason": (profile.get("video_cooldown_reason") or "") if v_until > cur else "",
            "busy": is_lock_busy(self.cfg.profile_lock_file(name)),
            "chrome_dir": self.cfg.profile_chrome_dir(name),
        }

    def list_profiles(self) -> List[Dict[str, Any]]:
        state = self._read()
        now = time.time()
        items = [self.public_profile(p, now=now) for p in state["profiles"].values()]
        items.sort(key=lambda x: (x.get("created_at") or 0, x["name"]))
        return items

    def set_enabled(self, name: str, enabled: bool) -> Dict[str, Any]:
        safe = validate_profile_name(name)

        def _op(state: Dict[str, Any]) -> Dict[str, Any]:
            p = state["profiles"].get(safe)
            if p is None:
                raise KeyError(f"Profile 不存在: {safe}")
            p["enabled"] = bool(enabled)
            return dict(p)

        return self._mutate(_op)

    def set_proxy(self, name: str, proxy_url: Optional[str]) -> Dict[str, Any]:
        safe = validate_profile_name(name)
        clear = proxy_url is None or proxy_url.strip().lower() in ("", "none", "off", "direct")
        parsed = None if clear else parse_proxy_url(proxy_url or "")

        def _op(state: Dict[str, Any]) -> Dict[str, Any]:
            p = state["profiles"].get(safe)
            if p is None:
                raise KeyError(f"Profile 不存在: {safe}")
            p["proxy"] = parsed
            return dict(p)

        return self._mutate(_op)

    def update_auth_state(
        self,
        name: str,
        auth_ok: Optional[bool],
        note: str = "",
        cookie_expires: Optional[Dict[str, int]] = None,
        one_tap_ready: Optional[bool] = None,
    ) -> Dict[str, Any]:
        safe = validate_profile_name(name)

        def _op(state: Dict[str, Any]) -> Dict[str, Any]:
            p = state["profiles"].get(safe)
            if p is None:
                raise KeyError(f"Profile 不存在: {safe}")
            now = int(time.time())
            if auth_ok is not None:
                p["auth_ok"] = auth_ok
            if note:
                p["note"] = note[:300]
            p["last_checked"] = now
            if cookie_expires is not None:
                merged = dict(p.get("cookie_expires") or {})
                for k, v in cookie_expires.items():
                    if _is_pos(v):
                        merged[k] = int(v)
                p["cookie_expires"] = merged
            if one_tap_ready is not None:
                p["one_tap_ready"] = bool(one_tap_ready)
            return dict(p)

        return self._mutate(_op)

    def update_quota(self, name: str, quota_info: Dict[str, Any]) -> Dict[str, Any]:
        safe = validate_profile_name(name)

        def _op(state: Dict[str, Any]) -> Dict[str, Any]:
            p = state["profiles"].get(safe)
            if p is None:
                raise KeyError(f"Profile 不存在: {safe}")
            info = dict(quota_info)
            info["checked_at"] = int(time.time())
            p["quota"] = info
            return dict(p)

        return self._mutate(_op)

    def record_use(self, name: str) -> None:
        safe = validate_profile_name(name)

        def _op(state: Dict[str, Any]) -> None:
            p = state["profiles"].get(safe)
            if p is None:
                return
            p["last_used"] = int(time.time())
            p["use_count"] = int(p.get("use_count") or 0) + 1

        self._mutate(_op)

    def record_video_success(self, name: str) -> None:
        safe = validate_profile_name(name)

        def _op(state: Dict[str, Any]) -> None:
            p = state["profiles"].get(safe)
            if p is None:
                return
            now = int(time.time())
            vts = _prune_video_ts(p, now)
            vts.append(now)
            p["video_timestamps"] = vts
            p["video_cooldown_until"] = 0
            p["video_cooldown_reason"] = ""
            p["video_quota_streak"] = 0
            p["video_timeout_streak"] = 0
            p["auth_ok"] = True
            p["last_checked"] = now

        self._mutate(_op)

    def mark_video_cooldown(self, name: str, reason: str, mode: str = "quota") -> int:
        """为触发 24h 视频限额或高负载超时的 Profile 设置阶梯冷却（不影响生图）。"""
        safe = validate_profile_name(name)

        def _op(state: Dict[str, Any]) -> int:
            p = state["profiles"].get(safe)
            if p is None:
                return int(time.time()) + VIDEO_QUOTA_MIN_COOLDOWN
            now = int(time.time())
            vts = _prune_video_ts(p, now)
            p["video_timestamps"] = vts
            rolling_wake = (min(vts) + VIDEO_WINDOW_SEC + VIDEO_QUOTA_BUFFER_SEC) if vts else 0

            if mode == "quota":
                streak = int(p.get("video_quota_streak") or 0) + 1
                p["video_quota_streak"] = streak
                esc = (3600, 7200, 14400, 21600)[min(streak - 1, 3)]
                if streak == 1 and rolling_wake > now:
                    until = max(
                        now + VIDEO_QUOTA_MIN_COOLDOWN,
                        min(rolling_wake, now + VIDEO_QUOTA_MAX_COOLDOWN),
                    )
                else:
                    cand = max(now + esc, rolling_wake) if rolling_wake > now else (now + esc)
                    until = min(cand, now + VIDEO_QUOTA_MAX_COOLDOWN)
            else:
                t_streak = int(p.get("video_timeout_streak") or 0) + 1
                p["video_timeout_streak"] = t_streak
                if len(vts) >= VIDEO_TIMEOUT_HIGH_USAGE or t_streak >= 2:
                    if rolling_wake > now:
                        until = max(now + 3600, min(rolling_wake, now + VIDEO_QUOTA_MAX_COOLDOWN))
                    else:
                        until = now + (3600 if t_streak == 1 else 7200)
                else:
                    until = now + VIDEO_TIMEOUT_SHORT_COOLDOWN

            p["video_cooldown_until"] = int(until)
            p["video_cooldown_reason"] = (reason or "")[:200]
            p["auth_ok"] = True
            p["last_checked"] = now
            wake_str = time.strftime("%H:%M", time.localtime(until))
            tag = "额度冷却" if mode == "quota" else "超时冷却"
            p["note"] = f"视频{tag}至 {wake_str}（24h已出 {len(vts)} 条）: {(reason or '')[:140]}"
            return int(until)

        return self._mutate(_op)

    def clear_video_cooldown(self, name: str) -> Dict[str, Any]:
        safe = validate_profile_name(name)

        def _op(state: Dict[str, Any]) -> Dict[str, Any]:
            p = state["profiles"].get(safe)
            if p is None:
                raise KeyError(f"Profile 不存在: {safe}")
            p["video_cooldown_until"] = 0
            p["video_cooldown_reason"] = ""
            p["video_quota_streak"] = 0
            p["video_timeout_streak"] = 0
            p["note"] = "已手动解除视频冷却"
            return dict(p)

        return self._mutate(_op)

    def remove_profile(self, name: str, purge: bool = True) -> bool:
        safe = validate_profile_name(name)
        lock = FileLock(self.cfg.profile_lock_file(safe))
        if not lock.try_acquire():
            raise RuntimeError(f"Profile '{safe}' 正在被其他任务占用，无法删除")
        try:
            def _op(state: Dict[str, Any]) -> bool:
                return state["profiles"].pop(safe, None) is not None

            existed = self._mutate(_op)
        finally:
            lock.release()
        if purge:
            root = self.cfg.profile_root(safe)
            if os.path.isdir(root):
                shutil.rmtree(root, ignore_errors=True)
        return existed

    def candidate_profiles(
        self,
        kind: str = "image",
        preferred: Optional[str] = None,
        exclude: Optional[Iterable[str]] = None,
        now: Optional[float] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """返回按负载均衡排好序的候选 Profile 列表，以及诊断摘要（便于构造精准错误码）。"""
        state = self._read()
        cur = time.time() if now is None else now
        blocked: Set[str] = set(exclude or ())
        all_profiles = list(state["profiles"].values())

        diag: Dict[str, Any] = {
            "total": len(all_profiles),
            "enabled": 0,
            "healthy": 0,
            "cooling_count": 0,
            "earliest_cooldown_until": None,
        }

        if preferred:
            safe = validate_profile_name(preferred)
            target = state["profiles"].get(safe)
            if target is None:
                return [], diag
            if safe in blocked:
                return [], diag
            return [dict(target)], diag

        enabled = [p for p in all_profiles if p.get("enabled", True)]
        diag["enabled"] = len(enabled)
        unblocked = [p for p in enabled if p["name"] not in blocked]
        healthy = [p for p in unblocked if p.get("auth_ok") is not False]
        diag["healthy"] = len(healthy)

        if kind == "video":
            ready = []
            cooling_untils = []
            for p in healthy:
                until = int(p.get("video_cooldown_until") or 0)
                if until > cur:
                    cooling_untils.append(until)
                else:
                    ready.append(p)
            diag["cooling_count"] = len(cooling_untils)
            if cooling_untils:
                diag["earliest_cooldown_until"] = min(cooling_untils)
            ready.sort(
                key=lambda p: (
                    len(_prune_video_ts(p, cur)),
                    p.get("last_used") or 0,
                    p.get("use_count") or 0,
                    p["name"],
                )
            )
            return [dict(p) for p in ready], diag

        # 生图（image）不受视频冷却影响
        candidates = list(healthy)
        candidates.sort(
            key=lambda p: (
                p.get("last_used") or 0,
                p.get("use_count") or 0,
                p["name"],
            )
        )
        return [dict(p) for p in candidates], diag

    @contextlib.contextmanager
    def acquire_profile(
        self,
        kind: str = "image",
        preferred: Optional[str] = None,
        exclude: Optional[Iterable[str]] = None,
        wait_timeout: float = 15.0,
    ):
        """选择并锁定一个可用 Profile，退出上下文时自动释放排他锁。

        若指定 preferred，则只尝试锁定该 Profile；
        若未指定，则按负载均衡依次尝试非阻塞锁定空闲 Profile，实现多进程并行自动分流。
        """
        deadline = time.monotonic() + max(0.0, wait_timeout)
        last_diag: Dict[str, Any] = {}
        while True:
            candidates, diag = self.candidate_profiles(
                kind=kind, preferred=preferred, exclude=exclude
            )
            last_diag = diag
            if not candidates:
                yield None, last_diag
                return

            for profile in candidates:
                name = profile["name"]
                self.ensure_profile_dirs(name)
                lock = FileLock(self.cfg.profile_lock_file(name))
                if lock.try_acquire():
                    try:
                        # 持锁后再读一次最新配置，确保代理等元数据最新
                        fresh = self.get_profile(name) or profile
                        yield fresh, last_diag
                    finally:
                        lock.release()
                    return

            if time.monotonic() >= deadline:
                last_diag["all_busy"] = True
                yield None, last_diag
                return
            time.sleep(0.2)
