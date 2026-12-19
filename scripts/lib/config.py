"""路径配置、跨平台浏览器探测、限额常量与 DOM 选择器集中定义。"""
from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from typing import Dict, Optional

SITE_URL = "https://muse.ai/"
NEW_THREAD_URL = "https://muse.ai/thread/new"

# 默认超时（秒）
DEFAULT_LOGIN_TIMEOUT = 300
DEFAULT_PAGE_READY_TIMEOUT = 60
DEFAULT_IMAGE_TIMEOUT = 240
DEFAULT_VIDEO_TIMEOUT = 900
DEFAULT_BUSY_RETRIES = 2
DEFAULT_BUSY_RETRY_DELAY = 15

# 参考素材限制（对齐 muse.ai 网页端）
MAX_REFERENCE_FILES = 10
MAX_REFERENCE_FILE_BYTES = 40 * 1024 * 1024
MAX_REFERENCE_TOTAL_BYTES = 100 * 1024 * 1024
MAX_REFERENCE_VIDEO_SECONDS = 120

# 核心认证 Cookie 名称
ESSENTIAL_COOKIE = "hatch_sess"
VML_COOKIE = "hatch_vml"
ONE_TAP_COOKIE = "__Host-hatch_one_tap"
DEVICE_COOKIE = "hatch_native_auth_device"

EPHEMERAL_AUTH_COOKIES = frozenset({
    "hatch_native_auth_csrf",
    "hatch_native_auth_state",
    "hatch_native_auth_temp",
    "hatch_native_auth_save_login",
    "hatch_native_auth_provider_sso",
    "hatch_native_auth_provider_disclosure",
    "hatch_native_auth_provider_completion",
    "oauth_csrf_token",
    "hatch_post_login_oauth_url",
})

# 集中管理 Muse 网页 DOM 选择器，前端改版时优先核对此处
SELECTORS: Dict[str, str] = {
    "attachment": '[data-testid^="hatch-chat-attachment-presentation-"]',
    "hydration": "[data-hatch-shell-hydration-state]",
    "composer_overlay": '[data-testid="hatch-composer-placeholder-overlay"]',
    "stop_button": '[data-testid="hatch-composer-stop-button"]',
    "agent_bubble": 'div[class*="hatch-chat-groupable-bubble"]',
    "video_wrapper": "[data-hatch-video-wrapper]",
    "dock_more": '[data-testid="hatch-dock-more"]',
    "dialog": '[role="dialog"],[aria-modal="true"]',
}

PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_profile_name(name: str) -> str:
    """校验 Profile 名称，防止路径穿越和非法文件名。"""
    cleaned = (name or "").strip()
    if not cleaned or not PROFILE_NAME_RE.match(cleaned):
        raise ValueError(
            "Profile 名称仅支持 1-64 位字母、数字、点、下划线或连字符，且须以字母或数字开头"
        )
    if cleaned in (".", ".."):
        raise ValueError("非法的 Profile 名称")
    return cleaned


def detect_browser(configured: Optional[str] = None) -> Optional[str]:
    """自动探测本机可用的 Chrome / Edge / Chromium 可执行文件路径。"""
    env_candidates = [
        configured,
        os.environ.get("MUSE_MEDIA_BROWSER"),
        os.environ.get("MUSE2API_CHROMIUM"),
    ]
    for cand in env_candidates:
        c = (cand or "").strip()
        if not c:
            continue
        if os.path.isfile(c):
            return c
        found = shutil.which(c)
        if found:
            return found

    candidates = []
    if sys.platform == "darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ])
    elif sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        prog_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        candidates.extend([
            os.path.join(prog_files, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(prog_x86, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(prog_files, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(prog_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
        ])
    else:
        candidates.extend([
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/snap/bin/chromium",
            "/usr/bin/microsoft-edge",
            "/usr/bin/brave-browser",
        ])

    for path in candidates:
        if path and os.path.isfile(path):
            return path

    for bin_name in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "microsoft-edge",
        "chrome",
        "msedge",
    ):
        found = shutil.which(bin_name)
        if found:
            return found
    return None


def default_home_dir() -> str:
    raw = os.environ.get("MUSE_MEDIA_HOME", "").strip()
    if raw:
        return os.path.abspath(os.path.expanduser(raw))
    return os.path.abspath(os.path.expanduser("~/.muse-media"))


@dataclass
class AppConfig:
    home_dir: str = field(default_factory=default_home_dir)
    browser_path: Optional[str] = field(default_factory=detect_browser)
    image_timeout: int = DEFAULT_IMAGE_TIMEOUT
    video_timeout: int = DEFAULT_VIDEO_TIMEOUT
    page_ready_timeout: int = DEFAULT_PAGE_READY_TIMEOUT
    login_timeout: int = DEFAULT_LOGIN_TIMEOUT
    busy_retries: int = DEFAULT_BUSY_RETRIES
    busy_retry_delay: int = DEFAULT_BUSY_RETRY_DELAY

    @property
    def state_file(self) -> str:
        return os.path.join(self.home_dir, "state.json")

    @property
    def state_lock_file(self) -> str:
        return os.path.join(self.home_dir, "state.lock")

    @property
    def profiles_dir(self) -> str:
        return os.path.join(self.home_dir, "profiles")

    @property
    def jobs_dir(self) -> str:
        return os.path.join(self.home_dir, "jobs")

    @property
    def outputs_dir(self) -> str:
        return os.path.join(self.home_dir, "outputs")

    def profile_root(self, name: str) -> str:
        safe = validate_profile_name(name)
        return os.path.join(self.profiles_dir, safe)

    def profile_chrome_dir(self, name: str) -> str:
        return os.path.join(self.profile_root(name), "chrome-data")

    def profile_tmp_dir(self, name: str) -> str:
        return os.path.join(self.profile_root(name), "tmp")

    def profile_lock_file(self, name: str) -> str:
        return os.path.join(self.profile_root(name), "profile.lock")

    def ensure_dirs(self) -> None:
        for d in (self.home_dir, self.profiles_dir, self.jobs_dir, self.outputs_dir):
            os.makedirs(d, exist_ok=True)
