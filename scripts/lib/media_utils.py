"""参考素材校验（文件头 MIME 嗅探、MP4/WebM 时长解析、SHA-256）与双模态 Prompt 构造。"""
from __future__ import annotations

import base64
import binascii
import collections
import hashlib
import mimetypes
import os
import re
import struct
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .config import (
    MAX_REFERENCE_FILES,
    MAX_REFERENCE_FILE_BYTES,
    MAX_REFERENCE_TOTAL_BYTES,
    MAX_REFERENCE_VIDEO_SECONDS,
)

_MIB = 1024 * 1024

REFERENCE_MIME_EXT: Dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/avif": ".avif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/3gpp": ".3gp",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/aac": ".aac",
    "audio/opus": ".opus",
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}

_MIME_ALIASES: Dict[str, str] = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "video/x-m4v": "video/mp4",
    "video/mov": "video/quicktime",
    "audio/mp3": "audio/mpeg",
    "audio/x-mp3": "audio/mpeg",
    "audio/mpeg3": "audio/mpeg",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "audio/x-m4a": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "audio/x-flac": "audio/flac",
    "audio/x-aac": "audio/aac",
    "audio/aacp": "audio/aac",
}

_GENERIC_MIMES = frozenset({
    "",
    "application/octet-stream",
    "binary/octet-stream",
    "application/binary",
    "application/unknown",
})


class ReferenceError(ValueError):
    """参考素材格式、体积或时长不合规。"""


@dataclass
class PreparedReference:
    path: str
    mime: str
    kind: str
    sha256: str
    size: int
    source: str


def reference_kind(mime: str) -> str:
    head = (mime or "").split("/", 1)[0]
    return head if head in ("image", "video", "audio") else "document"


def sniff_mime(data: bytes) -> Optional[str]:
    """按文件魔数嗅探 MIME 类型；无法识别返回 None。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand == b"qt  ":
            return "video/quicktime"
        if brand in (b"M4A ", b"M4B "):
            return "audio/mp4"
        if brand in (b"heic", b"heix", b"hevc", b"heim", b"heis"):
            return "image/heic"
        if brand in (b"mif1", b"msf1", b"heif"):
            return "image/heif"
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand.startswith(b"3g"):
            return "video/3gpp"
        return "video/mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if data.startswith(b"ID3") or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if data[:2] in (b"\xff\xf1", b"\xff\xf9"):
        return "audio/aac"
    if data.startswith(b"OggS"):
        return "audio/opus" if b"OpusHead" in data[:64] else "audio/ogg"
    if data.startswith(b"fLaC"):
        return "audio/flac"
    if data.startswith(b"%PDF"):
        return "application/pdf"
    return None


def mp4_duration(data: bytes) -> Optional[float]:
    """解析 MP4 / MOV 文件的 moov/mvhd 时长（秒）。"""
    def boxes(start: int, end: int):
        pos = start
        while pos + 8 <= end:
            size = int.from_bytes(data[pos : pos + 4], "big")
            kind = data[pos + 4 : pos + 8]
            header = 8
            if size == 1 and pos + 16 <= end:
                size = int.from_bytes(data[pos + 8 : pos + 16], "big")
                header = 16
            elif size == 0:
                size = end - pos
            if size < header or pos + size > end:
                return
            yield kind, pos + header, pos + size
            pos += size

    for kind, body, end in boxes(0, len(data)):
        if kind != b"moov":
            continue
        for sub, sbody, send in boxes(body, end):
            if sub != b"mvhd" or send - sbody < 20:
                continue
            if data[sbody] == 1:
                if send - sbody < 32:
                    return None
                scale = int.from_bytes(data[sbody + 20 : sbody + 24], "big")
                duration = int.from_bytes(data[sbody + 24 : sbody + 32], "big")
            else:
                scale = int.from_bytes(data[sbody + 12 : sbody + 16], "big")
                duration = int.from_bytes(data[sbody + 16 : sbody + 20], "big")
            return (duration / scale) if scale else None
    return None


def webm_duration(data: bytes) -> Optional[float]:
    """解析 WebM EBML Segment/Info 时长（秒）。"""
    def vint(pos: int, end: int, keep_marker: bool = False):
        if pos >= end or not data[pos]:
            raise ValueError("invalid EBML vint")
        width = 1
        while width <= 8 and not (data[pos] & (0x80 >> (width - 1))):
            width += 1
        if width > 8 or pos + width > end:
            raise ValueError("truncated EBML vint")
        val = int.from_bytes(data[pos : pos + width], "big")
        if not keep_marker:
            val &= (1 << (7 * width)) - 1
            if val == (1 << (7 * width)) - 1:
                val = None
        return val, pos + width

    def elements(start: int, end: int):
        while start < end:
            tag, pos = vint(start, end, True)
            size, body = vint(pos, end)
            stop = end if size is None else body + size
            if stop > end or stop <= start:
                raise ValueError("invalid EBML size")
            yield tag, body, stop
            start = stop

    try:
        for tag, body, end in elements(0, len(data)):
            if tag != 0x18538067:  # Segment
                continue
            for stag, sbody, send in elements(body, end):
                if stag != 0x1549A966:  # Info
                    continue
                scale, duration = 1000000, None
                for itag, ibody, iend in elements(sbody, send):
                    if itag == 0x2AD7B1 and 0 < iend - ibody <= 8:
                        scale = int.from_bytes(data[ibody:iend], "big")
                    elif itag == 0x4489 and (iend - ibody) in (4, 8):
                        fmt = ">f" if (iend - ibody) == 4 else ">d"
                        duration = struct.unpack(fmt, data[ibody:iend])[0]
                return (duration * scale / 1e9) if (duration is not None and scale) else None
    except (ValueError, struct.error):
        return None
    return None


def _load_one_reference(ref: str) -> Tuple[bytes, str, str]:
    raw = (ref or "").strip()
    if not raw:
        raise ReferenceError("空的参考素材引用")

    if raw.startswith("data:"):
        head, sep, payload = raw.partition(",")
        if not sep:
            raise ReferenceError("Data URL 格式无效")
        mime = head[5:].split(";", 1)[0].strip().lower()
        if ";base64" in head.lower():
            try:
                data = base64.b64decode(payload, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ReferenceError("Data URL Base64 解码失败") from exc
        else:
            data = urllib.parse.unquote_to_bytes(payload)
        return data, mime, "data-url"

    if raw.startswith(("http://", "https://")):
        req = urllib.request.Request(raw, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                mime = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                data = resp.read(MAX_REFERENCE_FILE_BYTES + 1)
        except Exception as exc:
            raise ReferenceError(f"下载远程参考素材失败 ({type(exc).__name__}): {raw}") from exc
        return data, mime, urllib.parse.urlsplit(raw).path

    expanded = os.path.abspath(os.path.expanduser(raw))
    if not os.path.isfile(expanded):
        raise ReferenceError(f"本地参考素材不存在: {raw}")
    if os.path.getsize(expanded) > MAX_REFERENCE_FILE_BYTES:
        raise ReferenceError(
            f"参考素材 {os.path.basename(expanded)} 超过 {MAX_REFERENCE_FILE_BYTES // _MIB} MiB 限制"
        )
    with open(expanded, "rb") as f:
        data = f.read(MAX_REFERENCE_FILE_BYTES + 1)
    guessed = mimetypes.guess_type(expanded)[0] or ""
    return data, guessed, expanded


def prepare_references(
    refs: List[str],
    staging_dir: str,
    videos_first_order: bool = False,
) -> List[PreparedReference]:
    """校验并落盘参考素材到 Profile 专属临时目录，返回按顺序排好的列表。"""
    cleaned = [r.strip() for r in (refs or []) if r and r.strip()]
    if not cleaned:
        return []
    if len(cleaned) > MAX_REFERENCE_FILES:
        raise ReferenceError(f"参考素材最多 {MAX_REFERENCE_FILES} 个（当前 {len(cleaned)} 个）")

    loaded: List[Tuple[bytes, str, str, str]] = []
    total_bytes = 0
    for idx, src in enumerate(cleaned, 1):
        data, declared_mime, name_hint = _load_one_reference(src)
        if len(data) > MAX_REFERENCE_FILE_BYTES:
            raise ReferenceError(
                f"第 {idx} 个参考素材超过 {MAX_REFERENCE_FILE_BYTES // _MIB} MiB 限制"
            )
        total_bytes += len(data)
        if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
            raise ReferenceError(
                f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // _MIB} MiB 限制"
            )

        mime = (declared_mime or "").split(";", 1)[0].strip().lower()
        mime = _MIME_ALIASES.get(mime, mime)
        # 优先以文件头魔数为准，避免错误扩展名（例如 WebP 内容命名为 .png）误导上传类型
        sniffed = sniff_mime(data)
        if sniffed and sniffed in REFERENCE_MIME_EXT:
            mime = sniffed
        elif mime in _GENERIC_MIMES or mime not in REFERENCE_MIME_EXT:
            guessed = mimetypes.guess_type(name_hint)[0] or ""
            guessed = _MIME_ALIASES.get(guessed.lower(), guessed.lower())
            mime = sniffed or guessed or mime
        if mime not in REFERENCE_MIME_EXT:
            raise ReferenceError(
                f"第 {idx} 个参考素材类型不受支持 ({mime or 'unknown'})；"
                "支持图片、视频(mp4/mov/webm/3gp)、音频(mp3/wav/m4a/ogg/flac/aac/opus)与 PDF/Word"
            )

        if mime.startswith("video/"):
            sec = webm_duration(data) if mime == "video/webm" else mp4_duration(data)
            if sec is not None and sec > MAX_REFERENCE_VIDEO_SECONDS:
                raise ReferenceError(
                    f"第 {idx} 个参考视频时长 {sec:.1f}s，超过 {MAX_REFERENCE_VIDEO_SECONDS}s 限制"
                )

        loaded.append((data, mime, reference_kind(mime), src))

    if videos_first_order:
        loaded.sort(key=lambda item: 0 if item[2] == "video" else 1)

    os.makedirs(staging_dir, exist_ok=True)
    out: List[PreparedReference] = []
    for idx, (data, mime, kind, src) in enumerate(loaded, 1):
        ext = REFERENCE_MIME_EXT.get(mime, ".bin")
        dst = os.path.join(staging_dir, f"ref_{idx}{ext}")
        with open(dst, "wb") as f:
            f.write(data)
        out.append(
            PreparedReference(
                path=dst,
                mime=mime,
                kind=kind,
                sha256=hashlib.sha256(data).hexdigest(),
                size=len(data),
                source=src,
            )
        )
    return out


# ---------------- 双模态 Prompt 构造 ----------------

_KIND_LABELS = {
    "image": ("张", "图片"),
    "video": ("段", "视频"),
    "audio": ("段", "音频"),
    "document": ("份", "文档"),
}
_KIND_TOKENS = {"image": "图", "video": "视频", "audio": "音频", "document": "文档"}
_KIND_TAGS = {"image": "Image", "video": "Video", "audio": "Audio"}
_REFERENCE_TOKEN_RE = re.compile(r"\[(?:图|视频|音频|文档)\d+\]|@(?:Image|Video|Audio)\d+", re.I)

VIDEO_MIN_SECONDS = 4
VIDEO_MAX_SECONDS = 30
VIDEO_RATIOS: Dict[str, float] = {
    "21:9": 21 / 9,
    "16:9": 16 / 9,
    "4:3": 4 / 3,
    "1:1": 1.0,
    "3:4": 3 / 4,
    "9:16": 9 / 16,
}
_RATIO_WORDS: Dict[str, Tuple[str, ...]] = {
    "9:16": ("9:16", "9/16", "portrait", "vertical", "竖屏"),
    "16:9": ("16:9", "16/9", "landscape", "horizontal", "横屏"),
    "21:9": ("21:9", "21/9", "ultrawide", "ultra-wide", "cinema", "超宽"),
    "1:1": ("1:1", "1/1", "square", "正方形", "方形"),
    "4:3": ("4:3", "4/3"),
    "3:4": ("3:4", "3/4"),
}
_VIDEO_RATIO_TEXT: Dict[str, Tuple[str, str]] = {
    "21:9": ("21:9超宽银幕横屏", "21:9 ultra-wide cinematic landscape video，宽高比约 2.33:1，严禁生成竖屏"),
    "4:3": ("4:3横向", "4:3 landscape video，宽略大于高，严禁生成竖屏或 16:9 宽屏"),
    "1:1": ("1:1正方形", "1:1 square video，宽高完全相等，严禁生成横屏或竖屏"),
    "3:4": ("3:4竖向", "3:4 portrait video，高略大于宽，严禁生成横屏或 9:16 全屏竖版"),
}


def describe_kinds(kinds: List[str]) -> str:
    counts = collections.Counter(kinds)
    return "、".join(
        f"{counts[k]} {_KIND_LABELS[k][0]}{_KIND_LABELS[k][1]}"
        for k in ("image", "video", "audio", "document")
        if counts[k]
    )


def reference_legend(kinds: List[str]) -> str:
    seen: collections.Counter = collections.Counter()
    parts = []
    for idx, kind in enumerate(kinds, 1):
        seen[kind] += 1
        tag = _KIND_TAGS.get(kind)
        label = f"[{_KIND_TOKENS[kind]}{seen[kind]}]" + (f" / @{tag}{seen[kind]}" if tag else "")
        parts.append(f"{label} 是第 {idx} 个附件（{_KIND_LABELS[kind][1]}）")
    return "附件对照：" + "，".join(parts)


def normalize_ratio(ratio: Optional[str]) -> Optional[str]:
    """将画幅/尺寸归一到 Muse 支持的标准比例（21:9 / 16:9 / 4:3 / 1:1 / 3:4 / 9:16）。"""
    text = (ratio or "").strip().lower()
    if not text:
        return None
    for std in ("21:9", "16:9", "9:16", "4:3", "3:4", "1:1"):
        if any(w in text for w in _RATIO_WORDS[std]):
            return std
    m = re.match(r"^(\d+(?:\.\d+)?)\s*[x×*:/]\s*(\d+(?:\.\d+)?)$", text)
    if m and float(m.group(2)) > 0:
        val = float(m.group(1)) / float(m.group(2))
        return min(VIDEO_RATIOS, key=lambda k: abs(VIDEO_RATIOS[k] - val))
    return None


def clamp_video_duration(duration: Optional[int]) -> int:
    try:
        val = int(duration) if duration is not None else 6
    except (TypeError, ValueError):
        val = 6
    return max(VIDEO_MIN_SECONDS, min(VIDEO_MAX_SECONDS, val))


def build_image_prompt(
    prompt: str,
    kinds: Optional[List[str]] = None,
    ratio: Optional[str] = None,
    clean_watermark: bool = True,
    extra: Optional[str] = None,
) -> str:
    """构造 Muse Image 2 专用提示词（支持文生图 / 单图编辑 / 多素材融合）。"""
    user_prompt = (prompt or "").strip()
    kinds = list(kinds or [])
    has_ref = bool(kinds)

    if has_ref and any(k != "image" for k in kinds):
        parts = [
            f"基于我本次上传附带的参考素材（{describe_kinds(kinds)}；{reference_legend(kinds)}；"
            f"只使用本次上传的这些附件，各附件的用途以下面的描述为准）"
            f"进行生图/编辑，输出一张图片：{user_prompt}"
        ]
    elif len(kinds) > 1 and _REFERENCE_TOKEN_RE.search(user_prompt):
        parts = [
            f"基于我本次上传附带的参考图片（{reference_legend(kinds)}）进行生图/编辑：{user_prompt}"
        ]
    elif has_ref:
        parts = [f"基于我本次上传附带的参考图片进行生图/编辑：{user_prompt}"]
    else:
        parts = [
            f"全新文生图创作（当前未提供任何参考图，请勿查找历史相册或向用户索要原图，"
            f"直接根据文字描述从零绘制生成一张全新图片）：{user_prompt}"
        ]

    std_ratio = normalize_ratio(ratio)
    if std_ratio == "9:16":
        parts.append("【画面构图与比例要求】：严格 9:16 竖屏满屏画幅（9:16 vertical portrait aspect ratio），严禁生成横屏")
    elif std_ratio == "16:9":
        parts.append("【画面构图与比例要求】：16:9 宽屏横屏画幅（16:9 widescreen landscape aspect ratio）")
    elif std_ratio == "1:1":
        parts.append("【画面构图与比例要求】：1:1 正方形画幅（1:1 square aspect ratio）")
    elif std_ratio == "4:3":
        parts.append("【画面构图与比例要求】：4:3 横向画幅")
    elif std_ratio == "3:4":
        parts.append("【画面构图与比例要求】：3:4 竖向画幅")
    elif std_ratio == "21:9":
        parts.append("【画面构图与比例要求】：21:9 超宽电影画幅")
    elif ratio:
        parts.append(f"【画面构图与比例要求】：{ratio.strip()} 画面比例")

    if clean_watermark and has_ref and "image" in kinds:
        parts.append(
            "【纯净画面要求】：彻底清除参考图中的水印、签名、角标及无关Logo"
            "（clean image without any watermark or logo）"
        )
    if extra and extra.strip():
        parts.append(extra.strip())
    return "，".join(parts)


def build_video_prompt(
    prompt: str,
    kinds: Optional[List[str]] = None,
    ratio: Optional[str] = None,
    duration: Optional[int] = 6,
    mode: str = "auto",
    resolution: Optional[str] = None,
    extra: Optional[str] = None,
) -> str:
    """构造 Muse Video 2 专用提示词（支持文生视频 / 图生视频 / edit / extend / 多模态参考）。"""
    user_prompt = (prompt or "").strip()
    kinds = list(kinds or [])
    has_ref = bool(kinds)
    dur = clamp_video_duration(duration)
    std_ratio = normalize_ratio(ratio)

    if any(k != "image" for k in kinds):
        ref_inst = (
            f"基于我本次上传的参考素材（{describe_kinds(kinds)}）生成视频"
            f"（{reference_legend(kinds)}；只使用本次上传的这些附件，严禁使用历史素材；"
            "各附件的用途以下面的描述为准）"
        )
    elif len(kinds) > 1 and _REFERENCE_TOKEN_RE.search(user_prompt):
        ref_inst = (
            f"基于我本次上传的 {len(kinds)} 张参考图片生成视频（{reference_legend(kinds)}；"
            "各图片的用途以下面的描述为准，未说明时以第一张作为主要起始画面；严禁使用历史图片或其他图像）"
        )
    elif len(kinds) > 1:
        ref_inst = (
            f"基于我本次上传的 {len(kinds)} 张参考图片生成视频（以第一张作为主要起始画面，"
            "其余图片作为主体、场景与风格参考，严禁使用历史图片或其他图像）"
        )
    else:
        ref_inst = (
            "基于我本次上传的参考图片附件作为第一帧参考图（严禁使用历史图片或任何其他图像，"
            "必须严格以我当前刚刚上传并附带在此处的这张图片为起始帧）"
        )

    m = (mode or "auto").strip().lower()
    if "video" in kinds:
        if m in ("edit", "restyle", "编辑"):
            ref_inst += (
                "；这是视频编辑任务：直接编辑 @Video1（[视频1]），不要接着它往下拍"
                "（Edit @Video1, do not continue it）；按下面的要求修改，场景、动作、镜头运动和节奏跟随 @Video1"
            )
        elif m in ("extend", "continue", "续拍", "延长"):
            ref_inst += (
                "；这是视频续拍任务：接着 @Video1（[视频1]）的最后一帧无缝往下拍"
                "（Continue seamlessly from the end of @Video1），人物、服装、场景、光线和声音保持一致，"
                "不要重复 @Video1 已有的内容"
            )

    gen_word = "图生视频" if (has_ref and all(k == "image" for k in kinds)) else "视频"
    parts = []
    if std_ratio in _VIDEO_RATIO_TEXT:
        zh, en = _VIDEO_RATIO_TEXT[std_ratio]
        if has_ref:
            parts.append(f"{ref_inst}：生成一个严格{zh}{gen_word}（{en}，时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个严格{zh}视频（{en}，时长严格为 {dur} 秒）：{user_prompt}")
    elif std_ratio == "9:16":
        if has_ref:
            parts.append(f"{ref_inst}：生成一个严格9:16竖屏手机满屏的动态{gen_word}（9:16 vertical portrait video，720x1280，严禁生成横屏或黑边，时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个严格9:16竖屏手机满屏视频（9:16 vertical portrait video，720x1280，严禁生成横屏或左右黑边，时长严格为 {dur} 秒）：{user_prompt}")
    elif std_ratio == "16:9":
        if has_ref:
            parts.append(f"{ref_inst}：生成一个16:9宽屏横屏{gen_word}（16:9 widescreen landscape video，时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个16:9横屏宽屏视频（16:9 widescreen landscape video，时长严格为 {dur} 秒）：{user_prompt}")
    else:
        if has_ref:
            parts.append(f"{ref_inst}：生成动态{gen_word}（时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个视频（时长严格为 {dur} 秒）：{user_prompt}")

    parts.append(
        "通道要求：请直接使用 Muse 内置通道按上述要求生成并交付成品视频文件，"
        "无需再向我确认通道或 MuseGate 连接，也不要只记待生成清单"
    )
    if resolution and resolution.strip():
        parts.append(f"画质规格：{resolution.strip()}")
    if extra and extra.strip():
        parts.append(extra.strip())
    return "，".join(parts)


def pick_extension(mime: str, url: str, expect: str) -> str:
    m = (mime or "").lower()
    for key, ext in (
        ("mp4", ".mp4"),
        ("webm", ".webm"),
        ("quicktime", ".mov"),
        ("png", ".png"),
        ("jpeg", ".jpg"),
        ("jpg", ".jpg"),
        ("webp", ".webp"),
        ("gif", ".gif"),
    ):
        if key in m:
            return ext
    u = (url or "").lower()
    for ext in (".mp4", ".webm", ".mov", ".png", ".jpg", ".webp"):
        if ext in u:
            return ext
    return ".mp4" if expect == "video" else ".png"


def resolve_output_path(
    output_arg: Optional[str],
    default_outputs_dir: str,
    kind: str,
    ext: str,
) -> str:
    """计算最终成品保存路径并确保父目录存在。"""
    norm_ext = ext if ext.startswith(".") else f".{ext}"
    ts = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    auto_name = f"{ts}-{kind}-{uuid.uuid4().hex[:8]}{norm_ext}"

    if not output_arg or not output_arg.strip():
        os.makedirs(default_outputs_dir, exist_ok=True)
        return os.path.join(default_outputs_dir, auto_name)

    target = os.path.abspath(os.path.expanduser(output_arg.strip()))
    if output_arg.endswith(os.sep) or os.path.isdir(target):
        os.makedirs(target, exist_ok=True)
        return os.path.join(target, auto_name)

    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    # 若未写扩展名，自动补上真实扩展名
    if not os.path.splitext(target)[1]:
        target += norm_ext
    return target
