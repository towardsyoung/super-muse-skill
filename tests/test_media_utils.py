"""参考素材校验、MIME 嗅探、MP4/WebM 时长解析与双模态 Prompt 构造测试。"""
from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))

from lib.media_utils import (
    ReferenceError,
    build_image_prompt,
    build_video_prompt,
    clamp_video_duration,
    mp4_duration,
    normalize_ratio,
    prepare_references,
    sniff_mime,
    webm_duration,
)


def _make_fake_mp4(duration_sec: int, timescale: int = 1000) -> bytes:
    ftyp = struct.pack(">I4s4sI", 16, b"ftyp", b"isom", 0)
    # mvhd v0: version(1)+flags(3)+creation(4)+mod(4)+timescale(4)+duration(4) = 20 bytes body
    mvhd_body = struct.pack(">4sIIII", b"\x00\x00\x00\x00", 0, 0, timescale, duration_sec * timescale)
    mvhd = struct.pack(">I4s", 8 + len(mvhd_body), b"mvhd") + mvhd_body
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    return ftyp + moov


def _make_fake_webm(duration_ms: float) -> bytes:
    # EBML header + Segment(0x18538067) -> Info(0x1549A966) -> TimestampScale(0x2AD7B1=1000000) + Duration(0x4489 float64)
    ebml_hdr = b"\x1a\x45\xdf\xa3\x80"
    scale_el = b"\x2a\xd7\xb1\x83" + (1000000).to_bytes(3, "big")
    dur_el = b"\x44\x89\x88" + struct.pack(">d", duration_ms)
    info_body = scale_el + dur_el
    info = b"\x15\x49\xa9\x66" + bytes([0x80 | len(info_body)]) + info_body
    seg = b"\x18\x53\x80\x67" + bytes([0x80 | len(info)]) + info
    return ebml_hdr + seg


class TestMediaUtils(unittest.TestCase):
    def test_sniff_mime_and_durations(self):
        self.assertEqual(sniff_mime(b"\x89PNG\r\n\x1a\n1234"), "image/png")
        self.assertEqual(sniff_mime(b"\xff\xd8\xff\xe01234"), "image/jpeg")
        self.assertEqual(sniff_mime(b"RIFFxxxxWEBP"), "image/webp")
        self.assertEqual(sniff_mime(b"RIFFxxxxWAVE"), "audio/wav")

        mp4 = _make_fake_mp4(15)
        self.assertEqual(sniff_mime(mp4), "video/mp4")
        self.assertAlmostEqual(mp4_duration(mp4), 15.0, places=2)

        webm = _make_fake_webm(12500.0)
        self.assertEqual(sniff_mime(webm), "video/webm")
        self.assertAlmostEqual(webm_duration(webm), 12.5, places=2)

    def test_prepare_references_ordering_and_duration_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            img_path = os.path.join(tmp, "a.png")
            vid_ok = os.path.join(tmp, "b.mp4")
            vid_long = os.path.join(tmp, "long.mp4")
            with open(img_path, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            with open(vid_ok, "wb") as f:
                f.write(_make_fake_mp4(10))
            with open(vid_long, "wb") as f:
                f.write(_make_fake_mp4(180))

            stage = os.path.join(tmp, "stage")
            prepared = prepare_references([img_path, vid_ok], stage, videos_first_order=True)
            self.assertEqual([r.kind for r in prepared], ["video", "image"])

            # 魔数嗅探优先于错误文件后缀（WebP 字节命名为 .png -> 仍按 image/webp 落盘）
            fake_png = os.path.join(tmp, "actually_webp.png")
            with open(fake_png, "wb") as f:
                f.write(b"RIFF\x12\x00\x00\x00WEBP" + b"\x00" * 16)
            prep_webp = prepare_references([fake_png], stage)
            self.assertEqual(prep_webp[0].mime, "image/webp")
            self.assertTrue(prep_webp[0].path.endswith(".webp"))

            with self.assertRaises(ReferenceError):
                prepare_references([vid_long], stage)

    def test_ratio_duration_and_prompts(self):
        self.assertEqual(normalize_ratio("9:16"), "9:16")
        self.assertEqual(normalize_ratio("1920x1080"), "16:9")
        self.assertEqual(normalize_ratio("ultrawide"), "21:9")
        self.assertEqual(clamp_video_duration(2), 4)
        self.assertEqual(clamp_video_duration(60), 30)
        self.assertEqual(clamp_video_duration(None), 6)

        ip = build_image_prompt("一只猫", kinds=["image"], ratio="3:4", clean_watermark=False)
        self.assertIn("3:4", ip)
        self.assertNotIn("水印", ip)

        vp = build_video_prompt(
            "改为油画风", kinds=["video", "image"], ratio="21:9", duration=10, mode="edit"
        )
        self.assertIn("Edit @Video1, do not continue it", vp)
        self.assertIn("21:9", vp)
        self.assertIn("10 秒", vp)
        self.assertIn("Muse 内置通道", vp)


if __name__ == "__main__":
    unittest.main()
