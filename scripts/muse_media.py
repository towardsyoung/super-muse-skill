#!/usr/bin/env python3
"""Muse Multi-Profile Media — 零依赖多账号隔离 Muse 生图 / 生视频统一 CLI。

输出协议：
- 所有实时进度与诊断日志输出到 stderr；
- stdout 严格仅输出单条 JSON 结果，方便 Codex / Antigravity / WorkBuddy 等 Agent 解析。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from lib.config import AppConfig, SELECTORS, detect_browser, validate_profile_name
from lib.driver import (
    MuseError,
    check_profile_health,
    generate_with_failover,
    import_cookies_profile,
    interactive_login_profile,
    query_profile_quota,
)
from lib.jobs import JobStore
from lib.profiles import ProfileStore


def _log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S", time.localtime())
    sys.stderr.write(f"[{ts}] {msg}\n")
    sys.stderr.flush()


def _emit(payload: Dict[str, Any], pretty: bool = False) -> None:
    if pretty:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    else:
        text = json.dumps(payload, ensure_ascii=False)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _parse_cookie_input(raw: str) -> Dict[str, str]:
    text = (raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k).strip(): str(v).strip() for k, v in obj.items() if str(k).strip()}
        except ValueError:
            pass
    out: Dict[str, str] = {}
    for part in re.split(r"[;\n]+", text):
        p = part.strip()
        if not p or "=" not in p:
            continue
        k, v = p.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def _read_prompt(prompt: Optional[str], prompt_file: Optional[str]) -> str:
    if prompt_file:
        path = os.path.abspath(os.path.expanduser(prompt_file))
        if not os.path.isfile(path):
            raise MuseError(f"提示词文件不存在: {prompt_file}")
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    return (prompt or "").strip()


def _normalize_ref_arg(ref: str) -> str:
    r = (ref or "").strip()
    if r.startswith(("http://", "https://", "data:")):
        return r
    return os.path.abspath(os.path.expanduser(r))


def _build_config(args: argparse.Namespace) -> AppConfig:
    raw_home = getattr(args, "home", None)
    home = os.path.abspath(os.path.expanduser(raw_home)) if raw_home else None
    requested = getattr(args, "browser", None) or os.environ.get("MUSE_MEDIA_BROWSER")
    browser = "safari" if requested and requested.strip().lower() == "safari" else detect_browser(requested)
    cfg = AppConfig(browser_path=browser)
    if home:
        cfg.home_dir = home
    cfg.ensure_dirs()
    return cfg


# ---------------- 子命令实现 ----------------

def cmd_doctor(cfg: AppConfig, store: ProfileStore, check_workspace=False) -> Dict[str, Any]:
    if cfg.browser_path == "safari":
        from lib.safari import doctor
        return doctor(check_workspace, cfg.page_ready_timeout)
    if check_workspace:
        raise ValueError("--check-workspace requires --browser safari")
    profiles = store.list_profiles()
    enabled = [p for p in profiles if p["enabled"]]
    healthy = [p for p in enabled if p["auth_ok"] is True]
    invalid = [p for p in enabled if p["auth_ok"] is False]
    cooling = [p for p in enabled if p["video_cooldown_left"] > 0]
    proxy_env = {
        k: os.environ.get(k)
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
        if os.environ.get(k)
    }
    issues: List[str] = []
    if not cfg.browser_path:
        issues.append("未探测到本机 Chrome/Edge/Chromium，请安装浏览器或设置 MUSE_MEDIA_BROWSER")
    if not profiles:
        issues.append("尚未登录任何 Profile，请运行: python3 scripts/muse_media.py profile login")
    elif not enabled:
        issues.append("所有 Profile 均已禁用")
    elif len(invalid) == len(enabled):
        issues.append("所有已启用 Profile 均未登录或已失效，请重新登录")

    return {
        "ok": True,
        "ready": bool(cfg.browser_path and enabled and len(invalid) < len(enabled)),
        "python_version": sys.version.split()[0],
        "platform": sys.platform,
        "home_dir": cfg.home_dir,
        "browser_path": cfg.browser_path,
        "system_proxy_env": list(proxy_env.keys()),
        "selectors_count": len(SELECTORS),
        "profiles_summary": {
            "total": len(profiles),
            "enabled": len(enabled),
            "healthy": len(healthy),
            "invalid": len(invalid),
            "video_cooling": len(cooling),
        },
        "profiles": profiles,
        "issues": issues,
    }


def cmd_profile(args: argparse.Namespace, cfg: AppConfig, store: ProfileStore) -> Dict[str, Any]:
    action = args.profile_cmd
    if cfg.browser_path == 'safari':
        from lib.safari import profile_command
        return profile_command(cfg, args)
    if getattr(args, 'safari_profile', None) is not None:
        raise ValueError('--safari-profile requires --browser safari')
    if action == "list":
        return {"ok": True, "profiles": store.list_profiles()}

    if action == "login":
        name = validate_profile_name(args.name) if args.name else store.next_default_name()
        res = interactive_login_profile(
            cfg,
            store,
            profile_name=name,
            proxy_url=args.proxy,
            timeout=args.timeout,
            log_fn=_log,
        )
        return {"ok": True, **res}

    if action == "import-cookie":
        name = validate_profile_name(args.name)
        raw = args.cookie or ""
        if args.cookie_file:
            with open(os.path.abspath(os.path.expanduser(args.cookie_file)), "r", encoding="utf-8") as f:
                raw = f.read()
        cookies = _parse_cookie_input(raw)
        res = import_cookies_profile(
            cfg, store, profile_name=name, cookies=cookies, proxy_url=args.proxy, log_fn=_log
        )
        return {"ok": True, **res}

    if action == "check":
        if args.all or not args.name:
            names = [p["name"] for p in store.list_profiles()]
            if not names:
                return {"ok": True, "results": [], "note": "尚未配置任何 Profile"}
            results = [
                check_profile_health(cfg, store, n, wake_vm=not args.no_wake, log_fn=_log)
                for n in names
            ]
            return {"ok": all(r.get("ok") for r in results), "results": results}
        name = validate_profile_name(args.name)
        res = check_profile_health(cfg, store, name, wake_vm=not args.no_wake, log_fn=_log)
        return res

    if action == "quota":
        if args.name:
            name = validate_profile_name(args.name)
        else:
            cands, _ = store.candidate_profiles(kind="image")
            if not cands:
                raise MuseError("没有可用的 Profile 可查询额度，请先登录")
            name = cands[0]["name"]
        res = query_profile_quota(cfg, store, name, log_fn=_log)
        return {"ok": True, **res}

    if action == "set-proxy":
        name = validate_profile_name(args.name)
        p = store.set_proxy(name, args.proxy_url)
        return {"ok": True, "profile": store.public_profile(p)}

    if action == "enable":
        p = store.set_enabled(validate_profile_name(args.name), True)
        return {"ok": True, "profile": store.public_profile(p)}

    if action == "disable":
        p = store.set_enabled(validate_profile_name(args.name), False)
        return {"ok": True, "profile": store.public_profile(p)}

    if action == "clear-cooldown":
        p = store.clear_video_cooldown(validate_profile_name(args.name))
        return {"ok": True, "profile": store.public_profile(p)}

    if action == "remove":
        name = validate_profile_name(args.name)
        removed = store.remove_profile(name, purge=not args.keep_data)
        return {"ok": True, "name": name, "removed": removed, "purged": not args.keep_data}

    raise MuseError(f"未知的 profile 子命令: {action}")


def _run_media_payload(
    cfg: AppConfig,
    store: ProfileStore,
    payload: Dict[str, Any],
    log_fn,
) -> Dict[str, Any]:
    return generate_with_failover(
        cfg=cfg,
        store=store,
        kind=payload["kind"],
        prompt=payload["prompt"],
        refs=payload.get("refs"),
        ratio=payload.get("ratio"),
        duration=payload.get("duration"),
        mode=payload.get("mode", "auto"),
        resolution=payload.get("resolution"),
        clean_watermark=payload.get("clean_watermark", True),
        extra=payload.get("extra"),
        output_path=payload.get("output_path"),
        preferred_profile=payload.get("profile"),
        timeout=payload.get("timeout"),
        log_fn=log_fn,
    )


def cmd_media(args: argparse.Namespace, cfg: AppConfig, store: ProfileStore, kind: str) -> Dict[str, Any]:
    prompt = _read_prompt(args.prompt, args.prompt_file)
    if not prompt:
        raise MuseError("请通过 --prompt 或 --prompt-file 提供提示词")

    refs = [_normalize_ref_arg(r) for r in (args.ref or [])]
    output_path = os.path.abspath(os.path.expanduser(args.output)) if args.output else None

    payload: Dict[str, Any] = {
        "kind": kind,
        "prompt": prompt,
        "refs": refs,
        "ratio": args.ratio,
        "output_path": output_path,
        "profile": args.profile,
        "extra": args.extra,
        "timeout": args.timeout,
    }
    if kind == "video":
        payload["duration"] = args.duration
        payload["mode"] = args.mode
        payload["resolution"] = args.resolution
    else:
        payload["clean_watermark"] = not args.no_clean

    if cfg.browser_path == "safari":
        if args.run_async:
            raise ValueError("Safari requires a visible session; omit --async")
        from lib.safari import generate
        return generate(cfg, payload, _log)

    if args.run_async:
        jobs = JobStore(cfg)
        rec = jobs.create_and_spawn(os.path.abspath(__file__), kind=kind, payload=payload)
        return {
            "ok": True,
            "async": True,
            "job_id": rec["job_id"],
            "status": rec["status"],
            "pid": rec["pid"],
            "log_file": rec["log_file"],
        }

    res = _run_media_payload(cfg, store, payload, _log)
    return {"ok": True, **res}


def cmd_job(args: argparse.Namespace, cfg: AppConfig) -> Dict[str, Any]:
    jobs = JobStore(cfg)
    action = args.job_cmd
    if action == "status":
        rec = jobs.read(args.job_id)
        if rec is None:
            raise MuseError(f"任务不存在: {args.job_id}")
        return {"ok": rec.get("status") != "failed", "job": rec}
    if action == "wait":
        rec = jobs.wait(args.job_id, timeout=args.timeout)
        return {"ok": rec.get("status") == "completed", "job": rec}
    if action == "list":
        return {"ok": True, "jobs": jobs.list_jobs(limit=args.limit)}
    raise MuseError(f"未知的 job 子命令: {action}")


def build_parser() -> argparse.ArgumentParser:
    # 使用 SUPPRESS 避免子命令默认值覆盖根命令已设置的全局参数，使 --home/--browser/--pretty 放任意位置均生效
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--home", default=argparse.SUPPRESS, help="状态与 Profile 根目录（默认 ~/.muse-media）")
    common.add_argument("--browser", default=argparse.SUPPRESS, help="Chrome / Edge / Chromium 可执行文件路径，或 macOS 上的 safari")
    common.add_argument("--pretty", action="store_true", default=argparse.SUPPRESS, help="缩进格式化 JSON 输出")

    p = argparse.ArgumentParser(
        prog="muse_media.py",
        parents=[common],
        description="Muse Multi-Profile Media — 零依赖多账号隔离 Muse 生图 / 生视频 CLI",
    )

    sub = p.add_subparsers(dest="command", required=True)

    # doctor
    doctor = sub.add_parser("doctor", parents=[common], help="检查本机浏览器、代理与多 Profile 健康状态")
    doctor.add_argument("--check-workspace", action="store_true", help="在 Safari 打开 Muse，检查编辑器，不发送提示词")

    # profile
    p_prof = sub.add_parser("profile", parents=[common], help="管理多个物理隔离的 Muse 浏览器 Profile")
    sub_prof = p_prof.add_subparsers(dest="profile_cmd", required=True)

    p_login = sub_prof.add_parser("login", parents=[common], help="弹出独立 Chrome 窗口登录账号（登录完自动关闭）")
    p_login.add_argument("name", nargs="?", help="Profile 名称（默认自动分配 default / acc2...）")
    p_login.add_argument('--safari-profile', help='Safari 浏览器的配置文件名，如 Work（仅限 --browser safari）')
    p_login.add_argument("--proxy", help="为该账号绑定独立代理（http:// 或 socks5[h]://，支持账密）")
    p_login.add_argument("--timeout", type=int, default=300, help="等待登录超时秒数（默认 300）")

    p_imp = sub_prof.add_parser("import-cookie", parents=[common], help="无桌面兜底：导入 Cookie 到指定 Profile")
    p_imp.add_argument("name", help="Profile 名称")
    p_imp.add_argument("--cookie", help="Cookie 字符串（a=1; b=2）或 JSON")
    p_imp.add_argument("--cookie-file", help="包含 Cookie 的文本/JSON 文件路径")
    p_imp.add_argument("--proxy", help="可选独立代理 URL")

    sub_prof.add_parser("list", parents=[common], help="列出所有 Profile 状态、24h 视频次数与冷却倒计时")

    p_chk = sub_prof.add_parser("check", parents=[common], help="无头巡检登录态、触发 One-Tap 自愈与 VM 唤醒")
    p_chk.add_argument("name", nargs="?", help="Profile 名称（省略或传 --all 则巡检全部）")
    p_chk.add_argument("--all", action="store_true", help="巡检全部 Profile")
    p_chk.add_argument("--no-wake", action="store_true", help="不主动唤醒云端 VM")

    p_quota = sub_prof.add_parser("quota", parents=[common], help="读取 Muse 账号剩余额度")
    p_quota.add_argument("name", nargs="?", help="Profile 名称（留空选当前可用账号）")

    p_proxy = sub_prof.add_parser("set-proxy", parents=[common], help="绑定或清除指定 Profile 的独立代理")
    p_proxy.add_argument("name", help="Profile 名称")
    p_proxy.add_argument("proxy_url", help="代理 URL，传 none 可清除")

    for act, help_txt in (
        ("enable", "启用 Profile 参与自动轮换"),
        ("disable", "禁用 Profile（不参与轮换）"),
        ("clear-cooldown", "手动解除 Profile 的视频冷却状态"),
    ):
        sp = sub_prof.add_parser(act, parents=[common], help=help_txt)
        sp.add_argument("name", help="Profile 名称")

    p_rm = sub_prof.add_parser("remove", parents=[common], help="删除 Profile（默认同步清理独立 Chrome 目录）")
    p_rm.add_argument("name", help="Profile 名称")
    p_rm.add_argument("--keep-data", action="store_true", help="仅移除注册记录，保留磁盘目录")

    # image
    p_img = sub.add_parser("image", parents=[common], help="Muse Image 2 生图 / 图生图 / 多图融合")
    p_img.add_argument("--prompt", help="生图提示词")
    p_img.add_argument("--prompt-file", help="从文件读取提示词")
    p_img.add_argument("--ref", action="append", default=[], help="参考素材（本地路径/URL/Data URL，可重复多次）")
    p_img.add_argument("--ratio", help="画幅比例，如 9:16、16:9、1:1、3:4、4:3、21:9")
    p_img.add_argument("--output", "-o", help="输出文件路径或目录")
    p_img.add_argument("--profile", help="强制指定 Profile（留空自动多号轮换）")
    p_img.add_argument("--no-clean", action="store_true", help="图生图时不注入去水印/去文字指令")
    p_img.add_argument("--extra", help="附加到提示词末尾的额外要求")
    p_img.add_argument("--timeout", type=int, help="超时秒数（默认 240）")
    p_img.add_argument("--async", dest="run_async", action="store_true", help="后台异步执行，立即返回 job_id")

    # video
    p_vid = sub.add_parser("video", parents=[common], help="Muse Video 2 文生视频 / 图生视频 / 视频编辑与续拍")
    p_vid.add_argument("--prompt", help="视频生成提示词")
    p_vid.add_argument("--prompt-file", help="从文件读取提示词")
    p_vid.add_argument("--ref", action="append", default=[], help="参考素材（图/视频/音频/文档，可重复多次）")
    p_vid.add_argument("--ratio", help="画幅比例：21:9 / 16:9 / 4:3 / 1:1 / 3:4 / 9:16")
    p_vid.add_argument("--duration", type=int, default=6, help="视频时长 4-30 秒（默认 6）")
    p_vid.add_argument("--mode", choices=("auto", "edit", "extend"), default="auto", help="有参考视频时的模式：auto / edit / extend")
    p_vid.add_argument("--resolution", help="画质规格提示，如 1080p / 720p")
    p_vid.add_argument("--output", "-o", help="输出文件路径或目录")
    p_vid.add_argument("--profile", help="强制指定 Profile（留空自动多号轮换）")
    p_vid.add_argument("--extra", help="附加到提示词末尾的额外要求")
    p_vid.add_argument("--timeout", type=int, help="超时秒数（默认 900）")
    p_vid.add_argument("--async", dest="run_async", action="store_true", help="后台异步执行，立即返回 job_id")

    # job
    p_job = sub.add_parser("job", parents=[common], help="查询或等待后台异步任务")
    sub_job = p_job.add_subparsers(dest="job_cmd", required=True)
    p_js = sub_job.add_parser("status", parents=[common], help="查看任务状态")
    p_js.add_argument("job_id")
    p_jw = sub_job.add_parser("wait", parents=[common], help="等待任务完成")
    p_jw.add_argument("job_id")
    p_jw.add_argument("--timeout", type=int, default=600)
    p_jl = sub_job.add_parser("list", parents=[common], help="列出历史后台任务")
    p_jl.add_argument("--limit", type=int, default=20)

    # 内部后台 worker
    p_worker = sub.add_parser("_run-job", parents=[common], help=argparse.SUPPRESS)
    p_worker.add_argument("job_id")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    pretty = bool(getattr(args, "pretty", False))
    cfg = _build_config(args)
    store = ProfileStore(cfg)

    try:
        if cfg.browser_path == "safari" and args.command not in ("doctor", "profile", "image", "video"):
            raise ValueError("Safari does not support background jobs")
        if args.command == "doctor":
            out = cmd_doctor(cfg, store, args.check_workspace)
        elif args.command == "profile":
            out = cmd_profile(args, cfg, store)
        elif args.command == "image":
            out = cmd_media(args, cfg, store, kind="image")
        elif args.command == "video":
            out = cmd_media(args, cfg, store, kind="video")
        elif args.command == "job":
            out = cmd_job(args, cfg)
        elif args.command == "_run-job":
            jobs = JobStore(cfg)
            rec = jobs.execute_job(
                args.job_id,
                lambda payload, log_fn: _run_media_payload(cfg, store, payload, log_fn),
            )
            out = {"ok": rec.get("status") == "completed", "job": rec}
        else:
            raise MuseError(f"未知命令: {args.command}")

        _emit(out, pretty=pretty)
        return 0 if out.get("ok", True) else 1
    except MuseError as exc:
        _emit(
            {
                "ok": False,
                "error_code": exc.code,
                "error": exc.message,
                "details": exc.details,
            },
            pretty=pretty,
        )
        return 1
    except (KeyError, ValueError) as exc:
        _emit({"ok": False, "error_code": "INVALID_ARGUMENT", "error": str(exc)}, pretty=pretty)
        return 1
    except Exception as exc:
        _emit(
            {"ok": False, "error_code": "UNEXPECTED_ERROR", "error": f"{type(exc).__name__}: {exc}"},
            pretty=pretty,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
