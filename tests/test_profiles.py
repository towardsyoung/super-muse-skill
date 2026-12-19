"""多 Profile 隔离、文件锁并发分流、视频 24h 冷却与脱敏测试。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))

from lib.config import AppConfig, validate_profile_name
from lib.profiles import FileLock, ProfileStore


class TestProfileStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = AppConfig(home_dir=self.tmp.name, browser_path="/bin/true")
        self.store = ProfileStore(self.cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def test_profile_name_validation(self):
        self.assertEqual(validate_profile_name("main_01-a.b"), "main_01-a.b")
        for bad in ("", "../etc", "a/b", ".hidden", "has space", "-dash"):
            with self.assertRaises(ValueError):
                validate_profile_name(bad)

    def test_isolation_dirs_and_proxy_redaction(self):
        self.store.upsert_profile("p1", proxy_url="http://alice:secret123@10.0.0.1:8080")
        self.store.upsert_profile("p2")
        self.assertNotEqual(self.cfg.profile_chrome_dir("p1"), self.cfg.profile_chrome_dir("p2"))
        self.assertTrue(os.path.isdir(self.cfg.profile_chrome_dir("p1")))
        self.assertTrue(os.path.isdir(self.cfg.profile_chrome_dir("p2")))

        pub = {p["name"]: p for p in self.store.list_profiles()}
        self.assertEqual(pub["p1"]["proxy"]["server"], "http://10.0.0.1:8080")
        self.assertEqual(pub["p1"]["proxy"]["username"], "alice")
        self.assertTrue(pub["p1"]["proxy"]["has_password"])
        self.assertNotIn("password", pub["p1"]["proxy"])
        self.assertIsNone(pub["p2"]["proxy"])

    def test_video_rotation_and_cooldown_does_not_block_image(self):
        self.store.upsert_profile("p1")
        self.store.upsert_profile("p2")
        self.store.update_auth_state("p1", auth_ok=True)
        self.store.update_auth_state("p2", auth_ok=True)

        # p1 已有 2 条视频记录 -> 选视频号时优先 p2
        self.store.record_video_success("p1")
        self.store.record_video_success("p1")
        cands, _ = self.store.candidate_profiles(kind="video")
        self.assertEqual([c["name"] for c in cands], ["p2", "p1"])

        # p2 触发视频额度冷却 -> 视频只剩 p1，但生图 p1/p2 都可用
        until = self.store.mark_video_cooldown("p2", "rolling 24h quota exhausted", mode="quota")
        self.assertGreater(until, time.time())

        vid_cands, diag = self.store.candidate_profiles(kind="video")
        self.assertEqual([c["name"] for c in vid_cands], ["p1"])
        self.assertEqual(diag["cooling_count"], 1)

        img_cands, _ = self.store.candidate_profiles(kind="image")
        self.assertEqual({c["name"] for c in img_cands}, {"p1", "p2"})

    def test_file_lock_diverts_concurrent_acquire(self):
        self.store.upsert_profile("p1")
        self.store.upsert_profile("p2")
        self.store.update_auth_state("p1", auth_ok=True)
        self.store.update_auth_state("p2", auth_ok=True)

        # 先手工占用 p1 的文件锁，模拟另一个并发进程正在跑 p1
        lock1 = FileLock(self.cfg.profile_lock_file("p1"))
        self.assertTrue(lock1.try_acquire())
        try:
            with self.store.acquire_profile(kind="image", wait_timeout=1.0) as (picked, _):
                self.assertIsNotNone(picked)
                self.assertEqual(picked["name"], "p2")

                # 此时 p1、p2 都被锁住，第三次并发请求应返回 None + all_busy
                with self.store.acquire_profile(kind="image", wait_timeout=0.3) as (third, diag):
                    self.assertIsNone(third)
                    self.assertTrue(diag.get("all_busy"))
        finally:
            lock1.release()


if __name__ == "__main__":
    unittest.main()
