"""驱动诊断解析与多 Profile 自动故障转移状态机单元测试。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))

from lib.config import AppConfig
from lib.driver import (
    MuseAuthError,
    MuseQuotaExhaustedError,
    MuseRefusalError,
    _is_media_pending,
    _is_quota_exhausted,
    _is_service_busy,
    generate_with_failover,
    parse_quota_text,
)
from lib.profiles import ProfileStore


class _FakeSession:
    def __init__(self, cfg, profile_name, proxy=None, headless=True, log_fn=None):
        self.profile_name = profile_name
        self.page = object()
        self.download_dir = cfg.profile_tmp_dir(profile_name)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return None


class TestDriverLogic(unittest.TestCase):
    def test_quota_parser_multilang(self):
        en = "Usage\nFree plan\nWeekly limit resets on Dec 26\n18% used\nAdditional tokens\nNever expires\n0% used (2B tokens left)\nLanguage"
        p_en = parse_quota_text(en)
        self.assertTrue(p_en["found"])
        self.assertEqual(p_en["plan"], "Free plan")
        self.assertEqual(p_en["weekly_used_pct"], 18)
        self.assertEqual(p_en["extra_left"], "2B tokens left")

        zh = "用量\n免费计划\n每周额度将于 12月26日 重置\n已使用 42%\n语言"
        p_zh = parse_quota_text(zh)
        self.assertTrue(p_zh["found"])
        self.assertEqual(p_zh["weekly_used_pct"], 42)

        # 实测 2026-12-19 最新简体中文 UI 文案
        zh_new = "使用情况\n免费版\n周限额重置时间:12月21日\n已使用 65%\n额外的使用额度\n从不过期\n已使用 0%(剩余 40 亿个词元)\n升级"
        p_new = parse_quota_text(zh_new)
        self.assertTrue(p_new["found"])
        self.assertEqual(p_new["plan"], "免费版")
        self.assertEqual(p_new["weekly_reset"], "12月21日")
        self.assertEqual(p_new["weekly_used_pct"], 65)
        self.assertEqual(p_new["extra_used_pct"], 0)
        self.assertEqual(p_new["extra_left"], "剩余 40 亿个词元")
        self.assertEqual(p_new["extra_expires"], "never")

    def test_error_classifiers(self):
        self.assertTrue(_is_quota_exhausted("当前账号滚动 24 小时视频额度已耗尽，额度恢复后自动生成"))
        self.assertTrue(_is_service_busy("视频服务那边暂时过载了（503），请稍后再试"))
        self.assertFalse(_is_service_busy("所在地区不支持视频生成，请稍后再试"))
        self.assertTrue(_is_media_pending("视频已生成完毕，正在加载中"))
        self.assertTrue(_is_media_pending("还在生成中，已经跑了约 12 分钟，没卡住。成品一出来我就直接发你"))
        self.assertFalse(_is_media_pending("未能生成视频，触发安全策略"))

    def test_failover_quota_switches_profile_and_cools_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(home_dir=tmp, browser_path="/bin/true")
            store = ProfileStore(cfg)
            store.upsert_profile("acc1")
            store.upsert_profile("acc2")
            store.update_auth_state("acc1", auth_ok=True)
            store.update_auth_state("acc2", auth_ok=True)

            calls = []

            def fake_run(self_runner, **kw):
                # 通过当前调用次数决定行为
                if len(calls) == 0:
                    calls.append("first")
                    raise MuseQuotaExhaustedError("24h video quota exhausted")
                calls.append("second")
                return {"path": os.path.join(tmp, "out.mp4"), "size": 1024, "ext": ".mp4", "kind": "video"}

            with mock.patch("lib.driver.ProfileBrowserSession", _FakeSession), \
                 mock.patch("lib.driver._ensure_muse_workspace", return_value={"renew": {}, "cookies": {"cookie_expires": {}, "one_tap_ready": True}}), \
                 mock.patch("lib.driver.read_cookie_metadata", return_value={"cookie_expires": {}, "one_tap_ready": True}), \
                 mock.patch("lib.driver._PageMediaRunner.run", fake_run):
                res = generate_with_failover(cfg, store, kind="video", prompt="一只奔跑的柴犬")

            self.assertEqual(res["profile"], "acc2")
            self.assertEqual(len(res["attempts"]), 2)
            # acc1 必须已进入视频冷却
            p1 = store.public_profile(store.get_profile("acc1"))
            self.assertGreater(p1["video_cooldown_left"], 0)

    def test_refusal_stops_immediately_without_burning_other_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(home_dir=tmp, browser_path="/bin/true")
            store = ProfileStore(cfg)
            store.upsert_profile("acc1")
            store.upsert_profile("acc2")
            store.update_auth_state("acc1", auth_ok=True)
            store.update_auth_state("acc2", auth_ok=True)

            hit_count = {"n": 0}

            def fake_run(self_runner, **kw):
                hit_count["n"] += 1
                raise MuseRefusalError("违反内容政策，无法生成")

            with mock.patch("lib.driver.ProfileBrowserSession", _FakeSession), \
                 mock.patch("lib.driver._ensure_muse_workspace", return_value={"renew": {}, "cookies": {"cookie_expires": {}, "one_tap_ready": False}}), \
                 mock.patch("lib.driver._PageMediaRunner.run", fake_run):
                with self.assertRaises(MuseRefusalError):
                    generate_with_failover(cfg, store, kind="image", prompt="违规测试")

            self.assertEqual(hit_count["n"], 1)

    def test_auth_error_marks_invalid_and_fails_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(home_dir=tmp, browser_path="/bin/true")
            store = ProfileStore(cfg)
            store.upsert_profile("acc1")
            store.upsert_profile("acc2")
            store.update_auth_state("acc1", auth_ok=True)
            store.update_auth_state("acc2", auth_ok=True)

            seen = []

            def fake_ws(page, **kw):
                seen.append(1)
                if len(seen) == 1:
                    raise MuseAuthError("session expired")
                return {"renew": {}, "cookies": {"cookie_expires": {}, "one_tap_ready": True}}

            with mock.patch("lib.driver.ProfileBrowserSession", _FakeSession), \
                 mock.patch("lib.driver._ensure_muse_workspace", side_effect=fake_ws), \
                 mock.patch("lib.driver.read_cookie_metadata", return_value={"cookie_expires": {}, "one_tap_ready": True}), \
                 mock.patch("lib.driver._PageMediaRunner.run", return_value={"path": "/tmp/a.png", "size": 99, "ext": ".png", "kind": "image"}):
                res = generate_with_failover(cfg, store, kind="image", prompt="蓝天白云")

            self.assertEqual(res["profile"], "acc2")
            self.assertFalse(store.get_profile("acc1")["auth_ok"])
            self.assertTrue(store.get_profile("acc2")["auth_ok"])


if __name__ == "__main__":
    unittest.main()
