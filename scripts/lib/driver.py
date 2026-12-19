"""Muse 核心网页驱动：物理隔离 Profile 启动、交互登录、同源 One-Tap 自愈、生图/生视频与 Failover 调度。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .cdp import CDPClient, CDPError, http_get_json
from .config import (
    AppConfig,
    DEVICE_COOKIE,
    EPHEMERAL_AUTH_COOKIES,
    ESSENTIAL_COOKIE,
    NEW_THREAD_URL,
    ONE_TAP_COOKIE,
    SELECTORS,
    SITE_URL,
    VML_COOKIE,
)
from .media_utils import (
    PreparedReference,
    ReferenceError,
    build_image_prompt,
    build_video_prompt,
    pick_extension,
    prepare_references,
    resolve_output_path,
)
from .profiles import ProfileStore
from .proxy_relay import HTTPProxyRelay


# ---------------- 结构化异常体系 ----------------

class MuseError(RuntimeError):
    code = "MUSE_ERROR"

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class BrowserNotFoundError(MuseError):
    code = "BROWSER_NOT_FOUND"


class MuseProxyError(MuseError):
    code = "PROXY_ERROR"


class MuseAuthError(MuseError):
    code = "NOT_LOGGED_IN"


class MuseQuotaExhaustedError(MuseError):
    code = "QUOTA_EXHAUSTED"


class MuseServiceBusyError(MuseError):
    code = "SERVICE_BUSY"


class MuseRefusalError(MuseError):
    code = "CONTENT_REFUSED"


class MuseRegionError(MuseError):
    code = "REGION_UNSUPPORTED"


class MuseGenerationError(MuseError):
    code = "GENERATION_FAILED"


# ---------------- JS 片段（复用 muse2api 实战验证逻辑） ----------------

_WAIT_READY_JS = r"""(function(){
    if (document.readyState !== 'complete') return 'loading';
    var ta = document.querySelector('textarea');
    if (!ta) return 'no-ta';
    var h = document.querySelector('[data-hatch-shell-hydration-state]');
    if (h && h.getAttribute('data-hatch-shell-hydration-state') !== 'hydrated') return 'hydrating';
    var b = document.body ? (document.body.innerText || '') : '';
    if (b.indexOf('Connecting...') !== -1) return 'connecting';
    if (ta.disabled) return 'input-disabled';
    return 'ready';
})()"""

_INPAGE_RENEW_JS = r"""(async function(wakeVm, allowOneTap){
    async function runOneTap(){
        try {
            var r1 = await fetch('/api/auth/native/restart', {
                method: 'POST',
                credentials: 'include',
                headers: {'Content-Type': 'application/json'},
                body: '{}'
            });
            if (r1.status !== 200 && r1.status !== 201) return {ok: false, step: 'restart', status: r1.status};
            var j1 = await r1.json();
            var csrf = j1 && j1.csrf_token;
            if (!csrf) return {ok: false, step: 'restart-csrf'};
            var saved = Array.isArray(j1.saved_accounts) ? j1.saved_accounts : [];
            if (!saved.length) {
                var r2 = await fetch('/api/auth/native/saved-accounts', {
                    method: 'POST',
                    credentials: 'include',
                    headers: {'Content-Type': 'application/json', 'X-Hatch-CSRF-Token': csrf},
                    body: '{}'
                });
                if (r2.status === 200) {
                    var j2 = await r2.json();
                    saved = Array.isArray(j2.saved_accounts) ? j2.saved_accounts : [];
                }
            }
            var cand = saved.find(function(x){
                return x && typeof x.saved_account_id === 'string' && x.saved_account_id && x.one_tap_available !== false;
            });
            if (!cand) return {ok: false, step: 'no-card'};
            var r3 = await fetch('/api/auth/native/one-tap-login', {
                method: 'POST',
                credentials: 'include',
                headers: {'Content-Type': 'application/json', 'X-Hatch-CSRF-Token': csrf},
                body: JSON.stringify({saved_account_id: cand.saved_account_id, security_key_related_origins: false})
            });
            var j3 = {};
            try { j3 = await r3.json(); } catch (e) {}
            if (r3.status !== 200 && r3.status !== 201 && r3.status !== 302 && r3.status !== 303) {
                return {ok: false, step: 'login', status: r3.status};
            }
            if (j3 && (j3.one_tap === 'unavailable' || j3.registration_state === 'two_factor_required' || j3.reactivation_required === true)) {
                return {ok: false, step: 'login-blocked', detail: j3};
            }
            return {ok: true, label: cand.display_label || ''};
        } catch (e) {
            return {ok: false, step: 'exception', error: String(e)};
        }
    }

    var out = {ok: false, status_code: 0, session_status: '', vm_id: '', vm_state: '', woke: false, one_tap_renewed: false};
    try {
        var r = await fetch('/api/session', {method: 'GET', credentials: 'include'});
        out.status_code = r.status;
        if (r.status === 401 && allowOneTap) {
            var ot = await runOneTap();
            out.one_tap = ot;
            if (ot && ot.ok) {
                out.one_tap_renewed = true;
                r = await fetch('/api/session', {method: 'GET', credentials: 'include'});
                out.status_code = r.status;
            }
        }
        if (r.status !== 200) return JSON.stringify(out);
        var sj = {};
        try { sj = await r.json(); } catch (e) { return JSON.stringify(out); }
        out.session_status = sj.status || '';
        out.vm_id = sj.vm_id || '';
        out.vm_state = sj.vm_state || '';
        out.ok = (sj.status === 'assigned');
        if (wakeVm && out.ok && out.vm_id && out.vm_state !== 'DISABLED') {
            try {
                var cid = (typeof crypto !== 'undefined' && crypto.randomUUID)
                    ? crypto.randomUUID()
                    : ('wake-' + Date.now() + '-' + Math.random().toString(16).slice(2));
                var rw = await fetch('/api/hatch/vm/wake', {
                    method: 'POST',
                    credentials: 'include',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({vm_id: out.vm_id, retry_count: 0, connect_attempt_id: cid})
                });
                if (rw.status === 200) {
                    var rv = await fetch('/api/session', {method: 'GET', credentials: 'include'});
                    if (rv.status === 200) {
                        var sv = await rv.json();
                        if (sv && sv.vm_state) out.vm_state = sv.vm_state;
                        out.woke = (out.vm_state === 'RUNNING');
                    }
                }
            } catch (e) {}
        }
    } catch (e) {
        out.error = String(e);
    }
    return JSON.stringify(out);
})(%s, %s)"""

_ATT_JS = r"""(function(){
    var list = []; var seen = new Set();
    function addEl(el, tid){
        if(!el || seen.has(el)) return;
        seen.add(el);
        if(el.closest('form, [class*=chat-user-bubble], [class*="group/msg"]')) return;
        var v = el.querySelector('video') || (el.tagName === 'VIDEO' ? el : null);
        var img = el.querySelector('img') || (el.tagName === 'IMG' ? el : null);
        var isVid = (tid || '').includes('video') || !!v;
        var primary = isVid ? (v || img) : (img || v);
        var src = primary ? (primary.currentSrc || primary.src || '') : '';
        var wrap = el.querySelector('[data-hatch-video-wrapper]');
        if(src && !seen.has(src)){
            seen.add(src);
            list.push({
                tid: tid || el.getAttribute('data-testid') || (isVid ? 'video' : 'image'),
                hasVideo: !!v,
                hasImg: !!img,
                src: src,
                vSrc: v ? (v.currentSrc || v.src || '') : '',
                iSrc: img ? (img.currentSrc || img.src || '') : '',
                w: primary ? (primary.videoWidth || primary.naturalWidth || 0) : 0,
                h: primary ? (primary.videoHeight || primary.naturalHeight || 0) : 0,
                videoWrapper: !!wrap,
                videoReady: wrap ? (wrap.getAttribute('data-hatch-video-ready') || '') : ''
            });
        }
    }
    document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]').forEach(function(a){
        addEl(a, a.getAttribute('data-testid'));
    });
    document.querySelectorAll('div[class*="hatch-agent-bubble-bg"] img, div[class*="hatch-agent-bubble-bg"] video').forEach(function(m){
        var s = m.currentSrc || m.src || '';
        if(s && !s.includes('avatar') && !s.includes('emoji')) addEl(m.parentElement || m, 'agent-media');
    });
    return JSON.stringify(list);
})()"""

_COMPOSER_ROOTS_JS = r"""
    function __composerRoots(){
        var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
        var legacy = ov ? (ov.closest('form') || ov.parentElement.parentElement.parentElement) : null;
        if (legacy) return [legacy];
        var ta = document.querySelector('textarea');
        if (!ta) return [];
        var form = ta.closest('form');
        if (form) return [form];
        var out = [], el = ta.parentElement;
        for (var i = 0; i < 4 && el && el !== document.body; i++) { out.push(el); el = el.parentElement; }
        return out;
    }
"""

_FILE_INPUT_JS = "(function(){" + _COMPOSER_ROOTS_JS + r"""
    var inputs = Array.from(document.querySelectorAll('input[type="file"]'));
    var roots = __composerRoots();
    for (var i = 0; i < roots.length; i++) {
        var r = roots[i];
        var hit = inputs.find(function(x){ return r.contains(x); });
        if (hit) return hit;
    }
    return inputs[0] || null;
})()"""

_ATTACHED_COUNT_JS = "(function(){" + _COMPOSER_ROOTS_JS + r"""
    var rx = /remove\s*attachment|移除附件|删除附件/i;
    var bubble = '[class*=chat-user-bubble], [class*="group/msg"], [class*=hatch-chat-groupable-bubble]';
    var roots = __composerRoots();
    for (var i = 0; i < roots.length; i++) {
        var r = roots[i];
        var n = Array.from(r.querySelectorAll('button[aria-label]')).filter(function(b){
            return rx.test(b.getAttribute('aria-label') || '') && !b.closest(bubble);
        }).length;
        if (n) return n;
    }
    return 0;
})()"""

_SEND_BUTTON_JS = r"""(function(){
    function visible(e){
        return e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
    }
    var ta = document.activeElement;
    if (!ta || !ta.matches('textarea') || !visible(ta)) {
        ta = Array.from(document.querySelectorAll('textarea')).find(visible);
    }
    if (!ta) return null;
    var label = /^(?:send(?:\s+message)?|发送(?:消息)?|發送(?:訊息)?|傳送(?:訊息)?|送出)$/i;
    var testId = /^(?:hatch-composer-send-button|composer-send-button|send-button)$/i;
    function isSend(b){
        if (!visible(b) || b.closest('aside,nav,[role="navigation"],div[class*="chat-user-bubble"],div[class*="group/msg"],div[class*="hatch-chat-groupable-bubble"]')) return false;
        return label.test((b.getAttribute('aria-label') || '').trim())
            || testId.test((b.getAttribute('data-testid') || '').trim())
            || label.test((b.innerText || '').trim());
    }
    for (var r = ta.parentElement; r && r !== document.body; r = r.parentElement) {
        var b = Array.from(r.querySelectorAll('button,[role="button"]')).find(isSend);
        if (b) return b;
        if (r.matches('form,main,[role="main"]')) break;
    }
    return null;
})()"""

_SEND_DISABLED_JS = (
    "b.disabled || b.matches(':disabled') "
    "|| b.getAttribute('aria-disabled') === 'true' || b.closest('[inert]')"
)
_CLICK_SEND_JS = (
    "(function(){var b=" + _SEND_BUTTON_JS + ";"
    "if(!b)return 'no-button';"
    "if(" + _SEND_DISABLED_JS + ")return 'disabled';"
    "b.click();return 'clicked';})()"
)

_SCROLL_BOTTOM_JS = r"""(function(){
    var els = Array.from(document.querySelectorAll('*')).filter(function(e){
        var s = getComputedStyle(e);
        return (s.overflowY === 'auto' || s.overflowY === 'scroll') && e.scrollHeight > e.clientHeight + 100;
    });
    els.sort(function(a, b){ return b.scrollHeight - a.scrollHeight; });
    if (els[0]) els[0].scrollTop = els[0].scrollHeight;
    var s = document.scrollingElement || document.body;
    if (s) s.scrollTop = s.scrollHeight;
    var ta = document.querySelector('textarea');
    if (ta) ta.scrollIntoView({block: 'end'});
    return 1;
})()"""

_POLL_STATE_JS = r"""(function(){
    var bs = Array.from(document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]'))
        .filter(function(b){ return /hatch-agent-bubble-bg/.test(b.className || ''); });
    var lastTxt = bs.length ? (bs[bs.length - 1].innerText || '').trim() : '';
    var hasStop = !!(
        document.querySelector('[data-testid="hatch-composer-stop-button"]')
        || document.querySelector('button[aria-label*="Stop" i]')
        || document.querySelector('button[aria-label*="停止"]')
    );
    var tail = document.body ? (document.body.innerText || '').slice(-1200) : '';
    return JSON.stringify({
        cnt: bs.length,
        txt: lastTxt,
        stop: hasStop,
        tail: tail,
        path: location.pathname || ''
    });
})()"""

_OPEN_VIDEO_VIEWER_JS = r"""(function(src){
    var img = Array.from(document.querySelectorAll('img')).find(function(m){ return (m.currentSrc || m.src || '') === src; });
    if (!img) return 'no-poster';
    var box = img.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
    var b = img.closest('button,[role=button]');
    if (!b || !box || !box.contains(b)) return 'no-button';
    if (b.disabled || b.getAttribute('aria-disabled') === 'true') return 'disabled';
    b.scrollIntoView({block: 'center', inline: 'nearest'});
    b.click();
    return 'clicked';
})(%s)"""

_VIEWER_VIDEO_JS = r"""(function(stale){
    var best = null;
    document.querySelectorAll('video').forEach(function(v){
        var s = v.currentSrc || v.src || '';
        if (!s || stale.indexOf(s) !== -1) return;
        if (!v.closest('[role=dialog],[aria-modal=true]')) return;
        if (!(v.videoWidth > 0) || !(v.videoHeight > 0)) return;
        if (!(v.duration > 0) || !isFinite(v.duration)) return;
        var area = v.videoWidth * v.videoHeight;
        if (!best || area > best.area) {
            best = {src: s, w: v.videoWidth, h: v.videoHeight, area: area, dur: v.duration};
        }
    });
    return JSON.stringify(best);
})(%s)"""

_OPEN_IMG_VIEWER_JS = _OPEN_VIDEO_VIEWER_JS

_VIEWER_IMG_JS = r"""(function(src, minW){
    var best = null;
    document.querySelectorAll('img').forEach(function(m){
        var s = m.currentSrc || m.src || '';
        if (!s || s === src || !m.complete || !(m.naturalWidth > minW)) return;
        if (m.closest('[data-testid^="hatch-chat-attachment-presentation-"]')) return;
        var area = m.naturalWidth * m.naturalHeight;
        if (!best || area > best.area) {
            best = {src: s, w: m.naturalWidth, h: m.naturalHeight, area: area};
        }
    });
    return JSON.stringify(best);
})(%s, %s)"""

_BUILTIN_OPTION_JS = r"""(function(){
    var bs = Array.from(document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]'))
        .filter(function(b){ return /hatch-agent-bubble-bg/.test(b.className || ''); });
    if (!bs.length) return '';
    var last = bs[bs.length - 1];
    function txt(e){ return (e.innerText || e.textContent || '').replace(/\s+/g, ' ').trim(); }
    var cands = Array.from(last.querySelectorAll('button,a,[role="button"],[role="option"],[role="menuitem"],[tabindex]'));
    var hits = cands.filter(function(e){
        var t = txt(e);
        if (!t || t.length > 160) return false;
        if (!e.getClientRects().length) return false;
        if (/MuseGate|不接|没接|待生成清单|拒绝|不要用|不用内置|额度恢复|耗尽|用完/.test(t)) return false;
        return /内置|built[-\s]?in/i.test(t);
    });
    var best = hits.filter(function(e){ return !hits.some(function(o){ return o !== e && e.contains(o); }); })[0];
    if (!best) return '';
    if (best.disabled || best.getAttribute('aria-disabled') === 'true') return 'disabled';
    var r = best.getBoundingClientRect();
    best.click();
    return JSON.stringify({t: txt(best), x: r.left + r.width / 2, y: r.top + r.height / 2});
})()"""

_EXTRACT_JS = r"""(async function(src){
    try {
        if (!src) return JSON.stringify({ok: false, err: 'no-media-src'});
        var r = await fetch(src);
        if (!r.ok) return JSON.stringify({ok: false, err: 'media-http-' + r.status});
        var b = await r.blob();
        var ab = await b.arrayBuffer();
        var bytes = new Uint8Array(ab);
        var chunks = [];
        for (var i = 0; i < bytes.length; i += 32768) {
            chunks.push(String.fromCharCode.apply(null, bytes.subarray(i, i + 32768)));
        }
        return JSON.stringify({ok: true, mime: b.type || '', size: b.size, url: src, b64: btoa(chunks.join(''))});
    } catch (e) {
        return JSON.stringify({ok: false, err: String(e)});
    }
})(%s)"""

_QUOTA_SETTINGS_JS = r"""(() => {
    const visible = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
    const labels = ['Settings', '設定', '设置'];
    const b = [...document.querySelectorAll('[data-testid="hatch-dock-more"]')].find(visible)
        || [...document.querySelectorAll('button,[role=button]')].find(e =>
            visible(e) && labels.includes((e.getAttribute('aria-label') || '').trim()));
    if (!b) return null;
    const r = b.getBoundingClientRect();
    return JSON.stringify({x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2)});
})()"""

_QUOTA_MENU_JS = r"""(() => {
    const visible = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
    const labels = ['Settings', '設定', '设置'];
    const exact = e => labels.includes((e.textContent || '').trim());
    const b = [...document.querySelectorAll('[role=menuitem]')].find(e =>
        visible(e) && (exact(e) || [...e.querySelectorAll('span,div')].some(exact)))
        || [...document.querySelectorAll('[role=menu] button,[role=menu] span,[role=menu] div')]
            .find(e => visible(e) && exact(e));
    if (!b) return null;
    const r = b.getBoundingClientRect();
    return JSON.stringify({x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2)});
})()"""

_QUOTA_DIALOG_JS = r"""(() => {
    const d = [...document.querySelectorAll('[role=dialog],[aria-modal=true]')]
        .find(e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden');
    return d ? (d.innerText || '') : '';
})()"""


# ---------------- 文本诊断正则 ----------------

_QUOTA_EXHAUSTED_RE = re.compile(
    r"(?:滚动\s*24\s*小时[^。！？!?\n]{0,40}(?:已耗尽|耗尽|已用完|用完|用尽|达到上限|上限|已满|不足|限额|耗尽周期|同一额度周期|没法|无法|不能|没能|恢复后)|"
    r"(?:视频|内置视频|图片|媒体|生成)?(?:通道|额度|配额|限额|积分)[^。！？!?\n]{0,24}(?:已耗尽|已用完|用尽|达到上限|已满|不足|仍在耗尽周期)|"
    r"额度恢复后(?:再|自动)?(?:生成|交付|重试|处理)|"
    r"(?:今日|今天|24\s*小时|每日|每天)[^。！？!?\n]{0,18}(?:额度|配额|次数|限额)[^。！？!?\n]{0,14}(?:耗尽|用完|上限|已满|不足)|"
    r"返回了?限额|仍在耗尽周期|仍在同一额度周期|"
    r"(?:rolling\s*24[\s-]*h(?:our)?|daily|24[\s-]*h(?:our)?)\s*(?:video\s*)?(?:quota|limit|allowance|credits?)\s*(?:is\s*)?(?:exhausted|reached|used\s*up|exceeded|depleted)|"
    r"quota\s*(?:is\s*)?(?:exhausted|exceeded|reached|depleted|used\s*up)|"
    r"out\s*of\s*(?:credits?|quota)|\blimit\s*reached\b)",
    re.I,
)

_SERVICE_BUSY_RE = re.compile(
    r"(?:\b50[234]\b|过载|超载|繁忙|拥挤|"
    r"(?:服务|接口|后端|那边)[^。！？!?\n]{0,12}(?:暂时)?(?:不可用|无法使用|出错|返回(?:了)?(?:错误|不可用))|"
    r"暂时不可用|暂不可用|"
    r"\boverload(?:ed)?\b|\btemporarily unavailable\b|\bservice unavailable\b|"
    r"\b(?:service|server|backend)\b[^.\n]{0,40}\b(?:unavailable|down|busy|error)\b)",
    re.I,
)

_SERVICE_BUSY_EXCLUDE_RE = re.compile(
    r"国家|地区|country|region|违规|政策|policy|安全|safety|不允许|not allowed|"
    r"额度|积分|credits?\b|quota|上限|limit reached",
    re.I,
)

_REGION_UNSUPPORTED_RE = re.compile(
    r"(?:国家|地区|country|region)[^\n]{0,120}(?:不支持|不可用|受限|not available|unavailable|not supported)|"
    r"(?:not available|unavailable|not supported)[^\n]{0,60}(?:country|region)",
    re.I,
)


_EXTEND_MEDIA_TIMEOUT_JS = r"""(function(){
    var origST = window.setTimeout;
    window.setTimeout = function(fn, delay){
        var d = Number(delay);
        if (isFinite(d) && d >= 55000 && d <= 130000) {
            arguments[1] = Math.min(360000, d * 4);
        }
        return origST.apply(this, arguments);
    };
    if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
        var origAT = AbortSignal.timeout.bind(AbortSignal);
        AbortSignal.timeout = function(ms){
            var d = Number(ms);
            if (isFinite(d) && d >= 55000 && d <= 130000) {
                return origAT(Math.min(360000, d * 4));
            }
            return origAT(ms);
        };
    }
})();"""

_VIEWER_ERROR_RE = re.compile(
    r"影音内容无法显示|无法显示|无法加载|Unable to display|Media unavailable|Failed to load",
    re.I,
)


def _clean_text(text: str, limit: int = 240) -> str:
    return re.sub(r"\s+", " ", text or "").strip()[:limit]


def _is_quota_exhausted(text: str) -> bool:
    clean = _clean_text(text, limit=2000)
    return bool(clean and _QUOTA_EXHAUSTED_RE.search(clean))


def _is_service_busy(text: str) -> bool:
    clean = _clean_text(text, limit=2000)
    if not clean or _SERVICE_BUSY_EXCLUDE_RE.search(clean):
        return False
    return bool(_SERVICE_BUSY_RE.search(clean))


def _is_media_pending(text: str) -> bool:
    if _is_quota_exhausted(text):
        return False
    if re.search(
        r"(?:未|没(?:有)?|无法|不能|未能)[^。！？!?\n]{0,16}(?:生成|制作|提供|完成)|"
        r"(?:生成|制作|渲染|处理)[^。！？!?\n]{0,12}(?:失败|未成功)|"
        r"\b(?:not|never|hasn['’]t|wasn['’]t|isn['’]t)\s+(?:(?:be|been|successfully)\s+){0,3}"
        r"(?:generated|created|completed|ready)|"
        r"\b(?:failed|cannot|can['’]t|could not|couldn['’]t|unable to)\b"
        r"[^.\n]{0,60}\b(?:generat(?:e|ed|ing)|creat(?:e|ed|ing)|render|provide|video|image)\b",
        text,
        re.I,
    ):
        return False
    return bool(
        re.search(
            r"\.(?:webp|png|jpe?g|mp4|webm)|imagine_media|deliverable|"
            r"generated\s+.*image|verified\s+generated|artifact|"
            r"^(?:已(?:经)?(?:成功)?生成|生成好了|生成完毕|已完成|做好了)(?:[，。！\s]|$)|"
            r"(?:还在|正在|仍在)(?:生成|渲染|制作|处理|排队)(?:中)?|没卡住|成品一出来|"
            r"\b(?:still\s+)?(?:generating|rendering|processing|in\s+progress|queued)\b|"
            r"(?:视频|影片|短片|图片|图像)[^。！？!?\n]{0,40}"
            r"(?:已(?:经)?(?:成功)?生成|生成(?:成功|好了|完毕|完成)|已(?:经)?完成|做好了)|"
            r"\b(?:video|clip|image|picture|animation)\b[^.\n]{0,60}"
            r"\b(?:generated|created|rendered|completed|ready)\b",
            text,
            re.I,
        )
    )


def _extract_explicit_refusal(text: str, expect: str) -> str:
    if not text:
        return ""
    patterns = (
        [
            r"^(?:没生成成|视频没生成成功|视频未生成成功|视频生成失败)",
            r"^(?:could not|couldn't|cannot|can't|unable to)[^\n]{0,120}video",
        ]
        if expect == "video"
        else [
            r"^(?:图片没生成成功|图片未生成成功|图片生成失败|无法生成图片)",
            r"^(?:could not|couldn't|cannot|can't|unable to)[^\n]{0,120}image",
        ]
    )
    for line in reversed((text or "").splitlines()):
        clean = _clean_text(line)
        if clean and any(re.search(p, clean, re.I) for p in patterns):
            return clean
    return ""


def parse_quota_text(txt: str) -> Dict[str, Any]:
    """解析 Muse Settings -> Usage 弹窗文本（支持英/繁/简及最新「使用情况」布局）。"""
    normalized = unicodedata.normalize("NFKC", txt or "")
    lines = [ln.strip() for ln in normalized.splitlines() if ln.strip()]
    start = next(
        (i + 1 for i, ln in enumerate(lines) if ln.lower() in ("usage", "用量", "使用量", "使用情况", "使用情況")),
        0,
    )
    lines = lines[start:]
    end = next(
        (i for i, ln in enumerate(lines) if ln.lower() in ("language", "语言", "語言")),
        len(lines),
    )
    lines = lines[:end]
    out: Dict[str, Any] = {"raw": "\n".join(lines[:40])}
    for ln in lines:
        if re.fullmatch(
            r"(?:.{1,60}?(?:\s+plan|計劃|计划|方案)|.{0,40}?(?:免费版|免費版|专业版|專業版|高级版|高級版|旗舰版|旗艦版|标准版|標準版))",
            ln,
            re.I,
        ):
            out["plan"] = ln
            break
    text = "\n".join(lines)
    reset = re.search(r"Weekly limit resets? on ([^\n]+)", text, re.I)
    if not reset:
        reset = re.search(
            r"(?:每(?:週|周|星期)|週|周)(?:上限|限額|限额|額度|额度)"
            r"(?:(?:重置|重設)(?:時間|时间)\s*[:：]\s*([^\n]+)|"
            r"(?:會|会|將|将)?(?:於|于|在)\s*([^\n]+?)\s*(?:重設|重置))",
            text,
        )
    if reset:
        out["weekly_reset"] = (reset.group(1) or (reset.group(2) if reset.lastindex and reset.lastindex >= 2 else "")).strip()

    extra_at = next(
        (
            i
            for i, ln in enumerate(lines)
            if re.match(
                r"^(?:(?:Additional|Extra)\s+(?:tokens|usage)|"
                r"(?:額外|额外)(?:的)?(?:使用)?(?:額度|额度|符元|符記|代幣|代币|令牌|憑證|凭证|tokens))",
                ln,
                re.I,
            )
        ),
        len(lines),
    )

    def pct(line: str) -> Optional[Any]:
        m = re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:used\b|已(?:使)?用)", line, re.I)
        if not m:
            m = re.search(r"已(?:使)?用\s*(\d+(?:\.\d+)?)\s*%", line)
        if not m:
            return None
        val = float(m.group(1))
        if not (0 <= val <= 100):
            return None
        return int(val) if val.is_integer() else val

    for ln in lines[:extra_at]:
        val = pct(ln)
        if val is not None:
            out["weekly_used_pct"] = val
            break
    for ln in lines[extra_at:]:
        val = pct(ln)
        if val is not None:
            out["extra_used_pct"] = val
            left = re.search(r"\(([^)]+)\)", ln)
            if left:
                out["extra_left"] = left.group(1).strip()
            break
    if re.search(r"Never expires|永不過期|永不过期|从不过期|從不過期", text, re.I):
        out["extra_expires"] = "never"
    out["found"] = "weekly_used_pct" in out
    return out


# ---------------- 单个 Profile 的物理隔离浏览器会话 ----------------

class ProfileBrowserSession:
    """绑定单个 Profile 的独立 Chrome 进程、独立用户数据目录、独立临时目录与可选独立代理中继。"""

    def __init__(
        self,
        cfg: AppConfig,
        profile_name: str,
        proxy: Optional[Dict[str, Any]] = None,
        headless: bool = True,
        initial_url: str = "about:blank",
        log_fn: Optional[Callable[[str], None]] = None,
    ):
        self.cfg = cfg
        self.profile_name = profile_name
        self.proxy = proxy
        self.headless = headless
        self.initial_url = initial_url
        self.log = log_fn or (lambda msg: None)

        self.chrome_dir = cfg.profile_chrome_dir(profile_name)
        self.tmp_root = cfg.profile_tmp_dir(profile_name)
        self.download_dir: Optional[str] = None
        self.relay: Optional[HTTPProxyRelay] = None
        self.proc: Optional[subprocess.Popen] = None
        self.browser_cdp: Optional[CDPClient] = None
        self.page: Optional[CDPClient] = None
        self.debug_port: Optional[int] = None
        self._log_fp: Optional[Any] = None

    def start(self) -> CDPClient:
        browser = self.cfg.browser_path
        if not browser or not os.path.isfile(browser):
            raise BrowserNotFoundError(
                "未在本机找到 Chrome / Edge / Chromium；请安装浏览器或设置环境变量 MUSE_MEDIA_BROWSER"
            )

        os.makedirs(self.chrome_dir, exist_ok=True)
        os.makedirs(self.tmp_root, exist_ok=True)
        self.download_dir = tempfile.mkdtemp(prefix="dl-", dir=self.tmp_root)

        # 清理上次异常退出可能残留的端口文件与锁文件（当前 Profile 已受 profile.lock 保护）
        for stale in ("DevToolsActivePort", "SingletonLock", "SingletonSocket", "SingletonCookie"):
            p = os.path.join(self.chrome_dir, stale)
            if os.path.exists(p) or os.path.islink(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass

        args = [
            browser,
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "--autoplay-policy=no-user-gesture-required",
            "--remote-debugging-port=0",
            "--remote-allow-origins=*",
            f"--user-data-dir={self.chrome_dir}",
        ]
        if sys.platform.startswith("linux"):
            args.extend(["--no-sandbox", "--disable-dev-shm-usage"])

        if self.headless:
            args.extend(["--headless=new", "--disable-gpu", "--window-size=1440,2400"])
        else:
            args.append("--window-size=1200,860")

        if self.proxy:
            self.relay = HTTPProxyRelay(self.proxy)
            args.extend([
                f"--proxy-server={self.relay.url}",
                "--proxy-bypass-list=<-loopback>",
            ])

        args.append(self.initial_url)

        log_path = os.path.join(self.tmp_root, "chrome.log")
        self._log_fp = open(log_path, "wb")
        try:
            self.proc = subprocess.Popen(
                args,
                stdout=self._log_fp,
                stderr=subprocess.STDOUT,
            )
            port_file = os.path.join(self.chrome_dir, "DevToolsActivePort")
            deadline = time.monotonic() + 30.0
            port = None
            browser_ws_path = None
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise MuseGenerationError(
                        f"Chrome 启动后意外退出 (exit={self.proc.returncode})，日志: {log_path}"
                    )
                if os.path.isfile(port_file):
                    try:
                        with open(port_file, "r", encoding="utf-8") as f:
                            lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
                        if len(lines) >= 2 and lines[0].isdigit():
                            port = int(lines[0])
                            browser_ws_path = lines[1]
                            break
                    except OSError:
                        pass
                time.sleep(0.1)

            if port is None or not browser_ws_path:
                raise MuseGenerationError(f"等待 Chrome DevToolsActivePort 超时，日志: {log_path}")

            self.debug_port = port
            browser_ws_url = f"ws://127.0.0.1:{port}{browser_ws_path}"
            self.browser_cdp = CDPClient(browser_ws_url, timeout=180.0)

            page_ws_url = self._attach_page_ws(port)
            self.page = CDPClient(page_ws_url, timeout=180.0)
            self.page.send("Network.enable")
            self.page.send("Page.enable")
            self.page.send("Runtime.enable")
            try:
                # 放宽 Muse 前端对加密 WS 大视频（15–30s / 20–40MB）写死的 60s 拉取超时，防止跨境网络中途报「影音内容无法显示」
                self.page.send("Page.addScriptToEvaluateOnNewDocument", {"source": _EXTEND_MEDIA_TIMEOUT_JS})
            except Exception:
                pass
            try:
                self.browser_cdp.send(
                    "Browser.setDownloadBehavior",
                    {"behavior": "allow", "downloadPath": self.download_dir},
                )
            except Exception:
                try:
                    self.page.send(
                        "Page.setDownloadBehavior",
                        {"behavior": "allow", "downloadPath": self.download_dir},
                    )
                except Exception:
                    pass
            return self.page
        except Exception:
            self.close()
            raise

    def _attach_page_ws(self, port: int) -> str:
        """优先复用已打开的页面标签；没有则通过 CDP 创建。"""
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                targets = http_get_json(f"http://127.0.0.1:{port}/json/list", timeout=3.0)
                if isinstance(targets, list):
                    for t in targets:
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                            return t["webSocketDebuggerUrl"]
            except Exception:
                pass
            time.sleep(0.15)

        assert self.browser_cdp is not None
        res = self.browser_cdp.send("Target.createTarget", {"url": self.initial_url})
        target_id = (res.get("result") or {}).get("targetId")
        if not target_id:
            raise MuseGenerationError("无法创建 Chrome 页面目标")
        return f"ws://127.0.0.1:{port}/devtools/page/{target_id}"

    def close(self) -> None:
        if self.page is not None:
            try:
                self.page.close()
            except Exception:
                pass
            self.page = None
        if self.browser_cdp is not None:
            try:
                self.browser_cdp.close()
            except Exception:
                pass
            self.browser_cdp = None
        if self.proc is not None:
            proc = self.proc
            self.proc = None
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=8.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=4.0)
                    except Exception:
                        pass
        if self._log_fp is not None:
            try:
                self._log_fp.close()
            except Exception:
                pass
            self._log_fp = None
        if self.relay is not None:
            try:
                self.relay.close()
            except Exception:
                pass
            self.relay = None
        if self.download_dir and os.path.isdir(self.download_dir):
            shutil.rmtree(self.download_dir, ignore_errors=True)
            self.download_dir = None

    def __enter__(self) -> "ProfileBrowserSession":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


# ---------------- 核心页面操作函数 ----------------

def read_cookie_metadata(page: CDPClient) -> Dict[str, Any]:
    """仅读取核心 Cookie 的存在性与过期时间（不落盘、不返回敏感明文值）。"""
    try:
        resp = page.send("Network.getCookies", {"urls": [SITE_URL]}, timeout=20.0)
    except Exception:
        return {"has_sess": False, "one_tap_ready": False, "cookie_expires": {}, "cookie_count": 0}

    cookies = (resp.get("result") or {}).get("cookies") or []
    now = int(time.time())
    expires: Dict[str, int] = {}
    has_sess = False
    one_tap_ready = False
    valid_count = 0

    for c in cookies:
        name = c.get("name") or ""
        val = c.get("value") or ""
        if not name or not val or name in EPHEMERAL_AUTH_COOKIES:
            continue
        valid_count += 1
        try:
            exp = int(float(c.get("expires", -1)))
        except (TypeError, ValueError):
            exp = -1
        if exp > 0 and name in (ESSENTIAL_COOKIE, VML_COOKIE, ONE_TAP_COOKIE, DEVICE_COOKIE):
            expires[name] = exp
        if name == ESSENTIAL_COOKIE:
            has_sess = True
        if name == ONE_TAP_COOKIE and (exp <= 0 or exp > now):
            one_tap_ready = True

    return {
        "has_sess": has_sess,
        "one_tap_ready": one_tap_ready,
        "cookie_expires": expires,
        "cookie_count": valid_count,
    }


def inject_cookies_to_profile(page: CDPClient, cookies: Dict[str, str]) -> int:
    """将外部导入的 Cookie 写入当前 Profile 的持久化 Chrome 存储（无桌面服务器兜底）。"""
    count = 0
    for name, value in cookies.items():
        if not name or not value or name in EPHEMERAL_AUTH_COOKIES:
            continue
        if name.startswith("__Host-"):
            params = {
                "name": name,
                "value": value,
                "url": SITE_URL,
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "sameSite": "Strict",
            }
            page.send("Network.setCookie", params)
            count += 1
            continue
        for domain in (".muse.ai", "muse.ai"):
            page.send(
                "Network.setCookie",
                {
                    "name": name,
                    "value": value,
                    "domain": domain,
                    "path": "/",
                    "secure": True,
                },
            )
        count += 1
    return count


def _wait_workspace_ready(page: CDPClient, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            state = page.js(_WAIT_READY_JS, timeout=10.0)
            if state == "ready":
                return True
        except Exception:
            pass
        time.sleep(0.15)
    return False


def _inpage_renew(page: CDPClient, wake_vm: bool = True, allow_one_tap: bool = True) -> Dict[str, Any]:
    expr = _INPAGE_RENEW_JS % ("true" if wake_vm else "false", "true" if allow_one_tap else "false")
    try:
        raw = page.js(expr, await_promise=True, timeout=30.0)
        return json.loads(raw) if isinstance(raw, str) else {}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _ensure_muse_workspace(
    page: CDPClient,
    has_proxy: bool,
    timeout: float = 60.0,
    wake_vm: bool = True,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """打开 muse.ai/thread/new，必要时执行同源 48h 续租 / 90 天 One-Tap 免密自愈，确认工作台就绪。"""
    log = log_fn or (lambda msg: None)
    page.send("Page.navigate", {"url": NEW_THREAD_URL})

    first_wait = min(30.0, max(12.0, timeout * 0.5))
    if _wait_workspace_ready(page, timeout=first_wait):
        renew = _inpage_renew(page, wake_vm=wake_vm, allow_one_tap=True)
        return {"renew": renew, "cookies": read_cookie_metadata(page)}

    try:
        body_lower = (page.js("document.body ? document.body.innerText.slice(0, 1200) : ''") or "").lower()
    except Exception:
        body_lower = ""

    if has_proxy and re.search(r"err_(?:proxy|tunnel)|proxy authentication|代理认证失败", body_lower, re.I):
        raise MuseProxyError("账号独立代理连接或认证失败（未回退直连），请检查代理配置")

    # 即使落到登录页，也先在同源上下文尝试原生 One-Tap 免密自愈
    renew = _inpage_renew(page, wake_vm=wake_vm, allow_one_tap=True)
    if renew.get("one_tap_renewed"):
        log("One-Tap 静默免密续签成功，正在重新加载工作台...")
        page.send("Page.navigate", {"url": NEW_THREAD_URL})
        if _wait_workspace_ready(page, timeout=max(20.0, timeout - first_wait)):
            return {"renew": renew, "cookies": read_cookie_metadata(page)}

    if renew.get("status_code") == 401 or re.search(
        r"log in|sign in|create an account|登录|use another account", body_lower
    ):
        raise MuseAuthError("当前 Profile 未登录或会话已过期，请执行 profile login 重新登录")

    # 非登录错误：重发一次导航，利用剩余预算等待
    rest_wait = max(15.0, timeout - first_wait)
    log(f"首次加载未就绪，重新导航等待工作台（剩余 {rest_wait:.0f}s）...")
    try:
        page.send("Page.navigate", {"url": NEW_THREAD_URL})
    except Exception:
        pass
    if _wait_workspace_ready(page, timeout=rest_wait):
        renew = _inpage_renew(page, wake_vm=wake_vm, allow_one_tap=True)
        return {"renew": renew, "cookies": read_cookie_metadata(page)}

    try:
        body_lower = (page.js("document.body ? document.body.innerText.slice(0, 1200) : ''") or "").lower()
    except Exception:
        body_lower = ""

    if has_proxy and re.search(r"err_(?:proxy|tunnel)|proxy authentication|代理认证失败", body_lower, re.I):
        raise MuseProxyError("账号独立代理连接失败（未回退直连）")
    if "connecting..." in body_lower:
        raise MuseGenerationError("Muse 页面网关连接超时 (Connecting...)")
    if re.search(r"log in|sign in|create an account|登录|use another account", body_lower):
        raise MuseAuthError("当前 Profile 会话已被登出，请执行 profile login 重新登录")
    raise MuseGenerationError("Muse 页面加载超时（未出现聊天输入框），请检查网络或代理")


def interactive_login_profile(
    cfg: AppConfig,
    store: ProfileStore,
    profile_name: str,
    proxy_url: Optional[str] = None,
    timeout: int = 300,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """弹出可见独立 Chrome 窗口供用户登录 Muse；登录完成后自动保存状态并关闭窗口。"""
    log = log_fn or (lambda msg: None)
    profile = store.upsert_profile(profile_name, proxy_url=proxy_url)
    proxy = profile.get("proxy")

    meta: Dict[str, Any] = {}
    with store.acquire_profile(preferred=profile_name, wait_timeout=5.0) as (locked, _):
        if locked is None:
            raise MuseGenerationError(f"Profile '{profile_name}' 正被其他任务占用，请稍后再登录")
        log(f"正在为 Profile '{profile_name}' 打开独立 Chrome 窗口，请在浏览器中完成 muse.ai 登录...")
        with ProfileBrowserSession(
            cfg,
            profile_name=profile_name,
            proxy=proxy,
            headless=False,
            initial_url=SITE_URL,
            log_fn=log,
        ) as session:
            page = session.page
            assert page is not None
            deadline = time.monotonic() + timeout
            logged_in = False
            while time.monotonic() < deadline:
                if session.proc and session.proc.poll() is not None:
                    raise MuseAuthError("登录完成前浏览器窗口被关闭")
                try:
                    ready = page.js(_WAIT_READY_JS, timeout=5.0)
                    href = str(page.js("location.href || ''", timeout=5.0) or "")
                    meta = read_cookie_metadata(page)
                    if (
                        ready == "ready"
                        and meta["has_sess"]
                        and "/login" not in href
                        and "/auth" not in href
                    ):
                        log("检测到 Muse 工作台已登录，正在同步会话元数据并关闭窗口...")
                        _inpage_renew(page, wake_vm=False, allow_one_tap=False)
                        time.sleep(2.0)  # 等待 Chrome 将 Cookie/Storage 完整刷盘
                        meta = read_cookie_metadata(page)
                        store.update_auth_state(
                            profile_name,
                            auth_ok=True,
                            note="登录成功",
                            cookie_expires=meta["cookie_expires"],
                            one_tap_ready=meta["one_tap_ready"],
                        )
                        logged_in = True
                        break
                except Exception:
                    pass
                time.sleep(1.0)
            if not logged_in:
                raise MuseAuthError(f"等待登录超时（{timeout}s），请重新执行 profile login")

    return {
        "profile": store.public_profile(store.get_profile(profile_name) or profile),
        "cookie_count": meta.get("cookie_count", 0),
        "one_tap_ready": meta.get("one_tap_ready", False),
    }


def import_cookies_profile(
    cfg: AppConfig,
    store: ProfileStore,
    profile_name: str,
    cookies: Dict[str, str],
    proxy_url: Optional[str] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """无桌面环境兜底：无头写入 Cookie 到指定 Profile 持久化目录并校验。"""
    log = log_fn or (lambda msg: None)
    if not cookies.get(ESSENTIAL_COOKIE):
        raise MuseAuthError(f"导入的 Cookie 缺少核心字段 '{ESSENTIAL_COOKIE}'")
    profile = store.upsert_profile(profile_name, proxy_url=proxy_url)
    proxy = profile.get("proxy")

    injected = 0
    ws_info: Dict[str, Any] = {}
    with store.acquire_profile(preferred=profile_name, wait_timeout=5.0) as (locked, _):
        if locked is None:
            raise MuseGenerationError(f"Profile '{profile_name}' 正被其他任务占用")
        with ProfileBrowserSession(
            cfg, profile_name=profile_name, proxy=proxy, headless=True, log_fn=log
        ) as session:
            page = session.page
            assert page is not None
            injected = inject_cookies_to_profile(page, cookies)
            ws_info = _ensure_muse_workspace(
                page, has_proxy=bool(proxy), timeout=cfg.page_ready_timeout, wake_vm=True, log_fn=log
            )
            time.sleep(1.5)
            meta = ws_info["cookies"]
            store.update_auth_state(
                profile_name,
                auth_ok=True,
                note=f"Cookie 导入验证通过（{injected} 条）",
                cookie_expires=meta["cookie_expires"],
                one_tap_ready=meta["one_tap_ready"],
            )
    return {
        "profile": store.public_profile(store.get_profile(profile_name) or profile),
        "injected_count": injected,
        "renew": ws_info.get("renew", {}),
    }


def check_profile_health(
    cfg: AppConfig,
    store: ProfileStore,
    profile_name: str,
    wake_vm: bool = True,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """无头巡检指定 Profile：验证登录态、自动触发 48h 续租 / One-Tap 免密自愈与 VM 唤醒。"""
    log = log_fn or (lambda msg: None)
    profile = store.get_profile(profile_name)
    if profile is None:
        raise KeyError(f"Profile 不存在: {profile_name}")
    proxy = profile.get("proxy")

    renew: Dict[str, Any] = {}
    with store.acquire_profile(preferred=profile_name, wait_timeout=10.0) as (locked, _):
        if locked is None:
            raise MuseGenerationError(f"Profile '{profile_name}' 正在被其他任务占用")
        try:
            with ProfileBrowserSession(
                cfg, profile_name=profile_name, proxy=proxy, headless=True, log_fn=log
            ) as session:
                page = session.page
                assert page is not None
                ws_info = _ensure_muse_workspace(
                    page,
                    has_proxy=bool(proxy),
                    timeout=cfg.page_ready_timeout,
                    wake_vm=wake_vm,
                    log_fn=log,
                )
                meta = ws_info["cookies"]
                renew = ws_info["renew"]
                note = "巡检健康"
                if renew.get("one_tap_renewed"):
                    note = "巡检健康（已自动 One-Tap 免密续签）"
                elif renew.get("woke"):
                    note = "巡检健康（VM 已唤醒 RUNNING）"
                store.update_auth_state(
                    profile_name,
                    auth_ok=True,
                    note=note,
                    cookie_expires=meta["cookie_expires"],
                    one_tap_ready=meta["one_tap_ready"],
                )
        except MuseAuthError as exc:
            store.update_auth_state(profile_name, auth_ok=False, note=str(exc))
            return {"ok": False, "name": profile_name, "error_code": exc.code, "error": str(exc)}
        except MuseProxyError as exc:
            store.update_auth_state(profile_name, auth_ok=None, note=f"代理异常: {exc}")
            return {"ok": False, "name": profile_name, "error_code": exc.code, "error": str(exc)}
        except Exception as exc:
            store.update_auth_state(profile_name, auth_ok=None, note=f"巡检异常: {exc}")
            return {"ok": False, "name": profile_name, "error_code": "CHECK_FAILED", "error": str(exc)}

    return {
        "ok": True,
        "profile": store.public_profile(store.get_profile(profile_name) or profile),
        "renew": renew,
    }


def query_profile_quota(
    cfg: AppConfig,
    store: ProfileStore,
    profile_name: str,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """无头读取指定 Profile 的 Muse 剩余额度。"""
    log = log_fn or (lambda msg: None)
    profile = store.get_profile(profile_name)
    if profile is None:
        raise KeyError(f"Profile 不存在: {profile_name}")
    proxy = profile.get("proxy")

    def click_js(page: CDPClient, expr: str, err: str, timeout: float = 8.0) -> None:
        dl = time.monotonic() + timeout
        while True:
            raw = page.js(expr)
            if raw:
                pt = json.loads(raw)
                for typ in ("mousePressed", "mouseReleased"):
                    page.send(
                        "Input.dispatchMouseEvent",
                        {"type": typ, "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1},
                    )
                return
            if time.monotonic() >= dl:
                raise MuseGenerationError(err)
            time.sleep(0.15)

    with store.acquire_profile(preferred=profile_name, wait_timeout=10.0) as (locked, _):
        if locked is None:
            raise MuseGenerationError(f"Profile '{profile_name}' 正在被其他任务占用")
        with ProfileBrowserSession(
            cfg, profile_name=profile_name, proxy=proxy, headless=True, log_fn=log
        ) as session:
            page = session.page
            assert page is not None
            ws_info = _ensure_muse_workspace(
                page, has_proxy=bool(proxy), timeout=cfg.page_ready_timeout, wake_vm=False, log_fn=log
            )
            meta = ws_info["cookies"]
            store.update_auth_state(
                profile_name,
                auth_ok=True,
                cookie_expires=meta["cookie_expires"],
                one_tap_ready=meta["one_tap_ready"],
            )
            click_js(page, _QUOTA_SETTINGS_JS, "找不到设置入口 (Settings/设置)")
            click_js(page, _QUOTA_MENU_JS, "设置菜单未出现 Settings 项")
            dl = time.monotonic() + 12.0
            while True:
                parsed = parse_quota_text(str(page.js(_QUOTA_DIALOG_JS) or ""))
                if parsed.get("found"):
                    store.update_quota(profile_name, parsed)
                    return {"profile": profile_name, "quota": parsed}
                if time.monotonic() >= dl:
                    raise MuseGenerationError("额度面板未读到有效用量")
                time.sleep(0.2)


# ---------------- 核心单次媒体生成执行器 ----------------

class _PageMediaRunner:
    """在已就绪的单个页面会话内完成：上传参考素材 -> 发送 Prompt -> 等待附件 -> 提取真源。"""

    def __init__(
        self,
        page: CDPClient,
        download_dir: str,
        log_fn: Callable[[str], None],
    ):
        self.page = page
        self.download_dir = download_dir
        self.log = log_fn

    def attachments(self) -> List[Dict[str, Any]]:
        try:
            raw = self.page.js(_ATT_JS)
            return json.loads(raw) if raw else []
        except Exception:
            return []

    def scroll_bottom(self) -> None:
        try:
            self.page.js(_SCROLL_BOTTOM_JS)
        except Exception:
            pass

    def clear_attachments(self) -> None:
        try:
            self.page.js(
                "(function(){"
                "var btns=Array.from(document.querySelectorAll('button[aria-label]')).filter(function(b){"
                "return /remove\\s*attachment|移除附件|删除附件/i.test(b.getAttribute('aria-label')||'');"
                "});"
                "btns.forEach(function(b){b.click();});"
                "Array.from(document.querySelectorAll('input[type=\"file\"]')).forEach(function(i){i.value='';});"
                "return btns.length;})()"
            )
            time.sleep(0.25)
        except Exception:
            pass

    def _set_input_files(self, paths: List[str]) -> None:
        res = self.page.send("Runtime.evaluate", {"expression": _FILE_INPUT_JS, "returnByValue": False})
        obj_id = ((res.get("result") or {}).get("result") or {}).get("objectId")
        if not obj_id:
            raise MuseGenerationError("找不到网页文件上传控件 (input[type=file])")
        self.page.send("DOM.setFileInputFiles", {"files": paths, "objectId": obj_id}, timeout=60.0)

    def upload_references(self, refs: List[PreparedReference]) -> Set[str]:
        self.clear_attachments()
        if not refs:
            return set()
        hashes = {r.sha256 for r in refs}
        deadline = time.monotonic() + max(30.0, 15.0 * len(refs))
        for expected, ref in enumerate(refs, 1):
            self.log(f"上传参考素材 {expected}/{len(refs)}: {os.path.basename(ref.path)} ({ref.mime})")
            self._set_input_files([ref.path])
            retry_at = time.monotonic() + 8.0
            retried = False
            while time.monotonic() < deadline:
                attached = int(self.page.js(_ATTACHED_COUNT_JS) or 0)
                if attached >= expected:
                    break
                if not retried and time.monotonic() >= retry_at:
                    retried = True
                    self._set_input_files([ref.path])
                time.sleep(0.3)
            else:
                raise MuseGenerationError(f"参考素材上传未确认（目标 {expected}/{len(refs)}）")
            if expected < len(refs):
                time.sleep(0.25)
        time.sleep(0.4)
        return hashes

    def send_prompt(self, prompt: str) -> str:
        try:
            self.page.js(
                "(function(){var ta=document.querySelector('textarea');"
                "if(ta){ta.scrollIntoView({block:'center',inline:'nearest'});ta.focus();}})()"
            )
        except Exception:
            pass
        time.sleep(0.1)

        rect_raw = self.page.js(
            "(function(){var t=document.querySelector('textarea');if(!t)return null;"
            "var r=t.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.left+r.width/2),y:Math.round(r.top+r.height/2)});})()"
        )
        if not rect_raw:
            raise MuseGenerationError("找不到聊天输入框 (textarea)")
        pt = json.loads(rect_raw)
        for typ in ("mousePressed", "mouseReleased"):
            self.page.send(
                "Input.dispatchMouseEvent",
                {"type": typ, "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1},
            )
        time.sleep(0.1)

        setter_js = (
            "(function(t){var ta=document.querySelector('textarea');if(!ta)return 0;"
            "ta.focus();"
            "var s=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set;"
            "s.call(ta,t);"
            "ta.dispatchEvent(new Event('input',{bubbles:true}));"
            "ta.dispatchEvent(new Event('change',{bubbles:true}));"
            "return (ta.value||'').length;})(%s)"
        )
        val_len = self.page.js(setter_js % json.dumps(prompt)) or 0
        if not val_len and len(prompt) < 500:
            self.page.send("Input.insertText", {"text": prompt})
            self.page.js(setter_js % json.dumps(prompt))

        clicked = "no-button"
        dl = time.monotonic() + 3.0
        while time.monotonic() < dl:
            res = str(self.page.js(_CLICK_SEND_JS) or "")
            if res == "clicked":
                clicked = "clicked"
                break
            time.sleep(0.08)

        if clicked != "clicked":
            for mods in (1, 0):
                for typ in ("keyDown", "char", "keyUp"):
                    params: Dict[str, Any] = {
                        "type": typ,
                        "key": "Enter",
                        "code": "Enter",
                        "windowsVirtualKeyCode": 13,
                        "nativeVirtualKeyCode": 13,
                        "modifiers": mods,
                    }
                    if typ == "char":
                        params["text"] = "\r"
                        params["unmodifiedText"] = "\r"
                    self.page.send("Input.dispatchKeyEvent", params)
                time.sleep(0.9)
                try:
                    if self.page.js("!(document.querySelector('textarea')||{value:''}).value"):
                        clicked = "enter-sent"
                        break
                except Exception:
                    pass
        time.sleep(0.3)
        return clicked

    def _composer_unsent(self) -> str:
        try:
            n = int(self.page.js(_ATTACHED_COUNT_JS) or 0)
            t = int(self.page.js("(document.querySelector('textarea')||{value:''}).value.length") or 0)
        except Exception:
            return ""
        parts = []
        if n:
            parts.append(f"{n} 个附件")
        if t:
            parts.append(f"{t} 字提示词")
        return "、".join(parts)

    def _close_viewer(self) -> None:
        try:
            state = self.page.js(
                "(function(){var d=document.querySelector('[role=dialog],[aria-modal=true]');"
                "if(!d)return 'none';"
                "var b=d.querySelector('button[aria-label=\"Close\" i],button[aria-label*=\"close\" i],button[aria-label*=\"关闭\"]');"
                "if(!b)return 'no-btn';b.click();return 'clicked';})()"
            )
        except Exception:
            state = "error"
        if state == "none":
            return
        for attempt in ("button", "key"):
            if attempt == "key":
                try:
                    for typ in ("keyDown", "keyUp"):
                        self.page.send(
                            "Input.dispatchKeyEvent",
                            {
                                "type": typ,
                                "key": "Escape",
                                "code": "Escape",
                                "windowsVirtualKeyCode": 27,
                                "nativeVirtualKeyCode": 27,
                            },
                        )
                except Exception:
                    pass
            dl = time.monotonic() + 2.0
            while time.monotonic() < dl:
                try:
                    if not self.page.js(f"!!document.querySelector('{SELECTORS['dialog']}')"):
                        return
                except Exception:
                    return
                time.sleep(0.15)

    def _open_video_viewer(self, poster_src: str, timeout: float = 240.0) -> Optional[Dict[str, Any]]:
        try:
            stale_raw = self.page.js(
                "JSON.stringify(Array.from(document.querySelectorAll('[role=dialog] video,[aria-modal=true] video'))"
                ".map(function(v){return v.currentSrc||v.src||'';}))"
            )
            stale = json.loads(stale_raw) if stale_raw else []
        except Exception:
            stale = []

        try:
            opened = self.page.js(_OPEN_VIDEO_VIEWER_JS % json.dumps(poster_src))
        except Exception:
            opened = "error"
        if opened != "clicked":
            return None

        best, stable = None, 0
        t0 = time.monotonic()
        last_log = t0
        dl = t0 + timeout
        while time.monotonic() < dl:
            time.sleep(0.5)
            now_m = time.monotonic()
            if now_m - last_log >= 10.0:
                last_log = now_m
                self.log(f"视频查看器正在经加密隧道拉取原片... 已等待 {now_m - t0:.0f}s")
            try:
                raw = self.page.js(_VIEWER_VIDEO_JS % json.dumps(stale))
                cur = json.loads(raw) if raw else None
            except Exception:
                cur = None
            if not cur:
                # 若查看器已明确报错（如「影音内容无法显示」），立即退出重试，不白等剩余超时
                if (now_m - t0) >= 3.0:
                    try:
                        dlg_txt = str(
                            self.page.js(
                                "(function(){var d=document.querySelector('[role=dialog],[aria-modal=true]');"
                                "return d ? (d.innerText||'').slice(0,240) : '';})()"
                            )
                            or ""
                        )
                        if dlg_txt and _VIEWER_ERROR_RE.search(dlg_txt):
                            self.log(f"视频查看器出现加载错误（{_clean_text(dlg_txt, 80)}），关闭后重试...")
                            self._close_viewer()
                            return None
                    except Exception:
                        pass
                continue
            if best and cur["src"] == best["src"]:
                stable += 1
            else:
                best, stable = cur, 0
            if stable >= 2:
                return best
        self._close_viewer()
        return None

    def _open_full_image(self, att: Dict[str, Any], timeout: float = 60.0) -> Optional[Dict[str, Any]]:
        src = att.get("src") or ""
        w, h = int(att.get("w") or 0), int(att.get("h") or 0)
        if not src or not w or max(w, h) >= 1000:
            return None
        try:
            opened = self.page.js(_OPEN_IMG_VIEWER_JS % json.dumps(src))
        except Exception:
            opened = "error"
        if opened != "clicked":
            return None

        best, stable = None, 0
        t0 = time.monotonic()
        last_log = t0
        dl = t0 + timeout
        while time.monotonic() < dl:
            time.sleep(0.5)
            now_m = time.monotonic()
            if now_m - last_log >= 10.0:
                last_log = now_m
                self.log(f"图片查看器正在拉取高清原图... 已等待 {now_m - t0:.0f}s")
            try:
                raw = self.page.js(_VIEWER_IMG_JS % (json.dumps(src), w))
                cur = json.loads(raw) if raw else None
            except Exception:
                cur = None
            if not cur:
                continue
            if best and cur["src"] == best["src"]:
                stable += 1
            else:
                best, stable = cur, 0
            if stable >= 2:
                return best
        return best

    def _click_builtin_option(self) -> str:
        try:
            before = str(self.page.js(_POLL_STATE_JS) or "")
            raw = str(self.page.js(_BUILTIN_OPTION_JS) or "")
        except Exception:
            return ""
        if not raw or raw == "disabled":
            return ""
        try:
            info = json.loads(raw)
        except Exception:
            return ""
        label = (info.get("t") or "").strip()
        time.sleep(1.2)
        try:
            after = str(self.page.js(_POLL_STATE_JS) or "")
        except Exception:
            after = before
        if after == before and info.get("x") is not None:
            try:
                for typ in ("mousePressed", "mouseReleased"):
                    self.page.send(
                        "Input.dispatchMouseEvent",
                        {
                            "type": typ,
                            "x": info["x"],
                            "y": info["y"],
                            "button": "left",
                            "clickCount": 1,
                        },
                    )
            except Exception:
                pass
            time.sleep(0.8)
        return label or "内置通道"

    def _wait_attachment(
        self,
        expect: str,
        deadline: float,
        base_agent_cnt: int,
        base_att_cnt: int,
        baseline_sources: Set[str],
    ) -> Optional[Dict[str, Any]]:
        t_start = time.monotonic()
        stable_src, stable_n = "", 0
        last_txt, txt_stable = "", 0
        refusal_last, refusal_stable = "", 0
        quota_last, quota_stable = "", 0
        seen_stop = False
        prev_state = None
        last_activity = t_start
        resent = False
        viewer_retry_at = 0.0
        option_clicks = 0
        option_txt, option_stable = "", 0
        option_retry_at = 0.0
        last_log_at = t_start

        while time.monotonic() < deadline:
            time.sleep(0.6)
            self.scroll_bottom()
            atts = self.attachments()

            matching = []
            for a in atts:
                tid = (a.get("tid") or "").lower()
                has_vid = bool(a.get("hasVideo"))
                src = a.get("src") or ""
                v_src = a.get("vSrc") or ""
                if expect == "video":
                    is_match = (
                        has_vid
                        or bool(v_src)
                        or src.endswith((".mp4", ".webm", ".mov"))
                        or bool(a.get("videoWrapper"))
                    )
                else:
                    is_match = ("image" in tid) or (
                        not has_vid and not src.endswith((".mp4", ".webm", ".mov"))
                    )
                if is_match:
                    matching.append(a)

            att = matching[-1] if matching else None
            if att:
                src = att.get("src") or ""
                v_src = att.get("vSrc") or ""
                w, h = int(att.get("w") or 0), int(att.get("h") or 0)
                if expect == "video":
                    check_src = v_src if v_src else (
                        src if src.endswith((".mp4", ".webm", ".mov")) else ""
                    )
                else:
                    check_src = src

                if check_src and check_src not in baseline_sources:
                    if w > 0 and h > 0:
                        return att
                    if check_src == stable_src:
                        stable_n += 1
                    else:
                        stable_src, stable_n = check_src, 0
                    if stable_n >= 1:
                        return att
                elif (
                    expect == "video"
                    and not check_src
                    and att.get("videoWrapper")
                    and src
                    and src not in baseline_sources
                    and time.monotonic() >= viewer_retry_at
                ):
                    viewer_retry_at = time.monotonic() + 20.0
                    self.log("检测到视频封面附件，正在打开查看器提取真实视频源...")
                    viewer_budget = max(60.0, min(260.0, deadline - time.monotonic()))
                    resolved = self._open_video_viewer(src, timeout=viewer_budget)
                    if resolved:
                        found = dict(att)
                        found.update({
                            "vSrc": resolved["src"],
                            "w": resolved["w"],
                            "h": resolved["h"],
                            "viewer": True,
                        })
                        return found

            now_m = time.monotonic()
            elapsed = now_m - t_start
            if now_m - last_log_at >= 15.0:
                last_log_at = now_m
                self.log(f"等待 {expect} 生成中... 已耗时 {elapsed:.0f}s")

            try:
                st = json.loads(str(self.page.js(_POLL_STATE_JS) or "{}"))
            except Exception:
                st = {}
            cur_cnt = int(st.get("cnt") or 0)
            cur_txt = st.get("txt") or ""
            has_stop = bool(st.get("stop"))
            tail = st.get("tail") or ""
            path = st.get("path") or ""
            seen_stop = seen_stop or has_stop
            state = (cur_cnt, cur_txt, len(atts), has_stop, path)
            if prev_state is None or state != prev_state:
                last_activity = now_m
                prev_state = state

            # 25s 防漏发检测与补点
            if elapsed > 25.0 and cur_cnt == base_agent_cnt:
                unsent = self._composer_unsent()
                if unsent and not resent:
                    resent = True
                    self.log(f"发出 {elapsed:.0f}s 后仍在输入框（{unsent}），补点一次发送...")
                    self.page.js(_CLICK_SEND_JS)
                elif unsent and elapsed > 60.0:
                    raise MuseGenerationError(f"提示词未发出（{unsent} 仍在输入框中）")

            if re.search(r"额度不足|积分不足|out of credits|达到上限|token limit", tail, re.I):
                raise MuseQuotaExhaustedError("账号额度不足")
            if elapsed > 30.0 and cur_cnt == base_agent_cnt and re.search(
                r"Still sending|Delivery not confirmed|正在发送|未确认送达", tail, re.I
            ):
                raise MuseGenerationError("提示词未送达后端 (Still sending / Delivery not confirmed)")

            # 视频任务：自动点「内置通道」选项
            if (
                expect == "video"
                and option_clicks < 3
                and cur_cnt > base_agent_cnt
                and cur_txt
                and not has_stop
                and len(atts) <= base_att_cnt
                and not _is_quota_exhausted(cur_txt)
            ):
                if cur_txt == option_txt:
                    option_stable += 1
                else:
                    option_txt, option_stable = cur_txt, 0
                if option_stable >= 3 and now_m >= option_retry_at:
                    option_retry_at = now_m + 3.0
                    clicked_label = self._click_builtin_option()
                    if clicked_label:
                        option_clicks += 1
                        option_txt, option_stable = "", 0
                        last_txt, txt_stable = "", 0
                        refusal_last, refusal_stable = "", 0
                        self.log(f"自动点击视频通道选项: {clicked_label}")
            else:
                option_txt, option_stable = "", 0

            # 显式拒答 / 地区不支持快速检测
            refusal_src = cur_txt if cur_cnt > base_agent_cnt else (
                tail if seen_stop and not has_stop and elapsed > 20.0 else ""
            )
            refusal = _extract_explicit_refusal(refusal_src, expect)
            if refusal and not has_stop and len(atts) <= base_att_cnt:
                if refusal == refusal_last:
                    refusal_stable += 1
                else:
                    refusal_last, refusal_stable = refusal, 0
                if refusal_stable >= 4 and elapsed > 8.0:
                    if _REGION_UNSUPPORTED_RE.search(refusal):
                        raise MuseRegionError(f"当前地区/出口不支持生成: {refusal}")
                    raise MuseRefusalError(f"模型未生成媒体，仅返回文本: {refusal}")
            else:
                refusal_last, refusal_stable = "", 0

            # 助手纯文本完结快速分流
            if cur_cnt > base_agent_cnt and cur_txt and not has_stop and len(atts) <= base_att_cnt:
                if _is_quota_exhausted(cur_txt):
                    if cur_txt == quota_last:
                        quota_stable += 1
                    else:
                        quota_last, quota_stable = cur_txt, 0
                    if quota_stable >= 3 and elapsed > 5.0:
                        raise MuseQuotaExhaustedError(f"账号额度已耗尽: {_clean_text(cur_txt)}")
                else:
                    quota_last, quota_stable = "", 0

                if not _is_media_pending(cur_txt):
                    if cur_txt == last_txt:
                        txt_stable += 1
                    else:
                        last_txt, txt_stable = cur_txt, 0
                    if txt_stable >= 15 and elapsed > 8.0:
                        clean = _clean_text(cur_txt)
                        if _is_quota_exhausted(cur_txt):
                            raise MuseQuotaExhaustedError(f"账号额度已耗尽: {clean}")
                        if _REGION_UNSUPPORTED_RE.search(clean):
                            raise MuseRegionError(f"当前地区/出口不支持生成: {clean}")
                        if _is_service_busy(cur_txt):
                            raise MuseServiceBusyError(f"Muse 上游服务暂时过载/不可用: {clean}")
                        raise MuseRefusalError(f"模型未生成媒体，仅返回文本: {clean}")
                else:
                    txt_stable = 0
            else:
                txt_stable = 0
                quota_last, quota_stable = "", 0

            if (
                expect == "video"
                and seen_stop
                and not has_stop
                and path.rstrip("/").endswith("/thread/new")
                and cur_cnt <= base_agent_cnt
                and len(atts) <= base_att_cnt
                and elapsed >= 180.0
                and (now_m - last_activity) >= 90.0
            ):
                raise MuseGenerationError("Muse 未建立视频任务线程，页面持续无响应")

        return None

    def _extract_bytes(self, src: str, retries: int = 4) -> Tuple[bytes, str, str]:
        last_err = "未知错误"
        for _ in range(retries):
            raw = self.page.js(_EXTRACT_JS % json.dumps(src), await_promise=True, timeout=300.0)
            try:
                info = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:
                info = {"ok": False, "err": f"解析失败: {str(raw)[:120]}"}
            if info.get("ok"):
                return base64.b64decode(info["b64"]), info.get("mime", ""), info.get("url", "")
            last_err = str(info.get("err") or "未知错误")
            time.sleep(1.5)
        raise MuseGenerationError(f"页面内提取生成字节失败: {last_err}")

    def _download_fallback(self, src: str, timeout: int = 120) -> Optional[str]:
        before = set(os.listdir(self.download_dir))
        clicked = self.page.js(
            "(function(src){"
            "var m=Array.from(document.querySelectorAll('img,video')).find(function(x){return (x.currentSrc||x.src||'')===src;});"
            "var node=m && m.closest('[data-testid^=\"hatch-chat-attachment-presentation-\"]');"
            "if(!node)return 'none';"
            "node=node.closest('[class*=\"group/widget-presentation\"]')||node;"
            "var b=Array.from(node.querySelectorAll('button,[role=button]')).find(function(x){"
            "return /下载|保存|download/i.test(x.getAttribute('aria-label')||'');});"
            "if(!b)return 'none';b.click();return 'ok';})(%s)" % json.dumps(src)
        )
        if clicked != "ok":
            return None
        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            time.sleep(1.0)
            new_files = [
                f for f in (set(os.listdir(self.download_dir)) - before) if not f.endswith(".crdownload")
            ]
            if new_files:
                latest = max(new_files, key=lambda f: os.path.getmtime(os.path.join(self.download_dir, f)))
                path = os.path.join(self.download_dir, latest)
                if os.path.getsize(path) > 0:
                    return path
        return None

    def run(
        self,
        prompt: str,
        expect: str,
        refs: List[PreparedReference],
        timeout: int,
        output_arg: Optional[str],
        default_outputs_dir: str,
    ) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        self.scroll_bottom()
        upload_hashes = self.upload_references(refs)

        atts_before = self.attachments()
        baseline_sources: Set[str] = {
            a[k] for a in atts_before for k in ("src", "vSrc", "iSrc") if a.get(k)
        }
        try:
            st_before = json.loads(str(self.page.js(_POLL_STATE_JS) or "{}"))
            base_agent_cnt = int(st_before.get("cnt") or 0)
        except Exception:
            base_agent_cnt = 0

        if time.monotonic() >= deadline:
            raise MuseGenerationError("任务准备超时，已停止发送")

        self.log(f"发送 {expect} 生成提示词...")
        sent = self.send_prompt(prompt)
        if sent not in ("clicked", "enter-sent"):
            raise MuseGenerationError("提示词发送未确认")

        while time.monotonic() < deadline:
            att = self._wait_attachment(
                expect=expect,
                deadline=deadline,
                base_agent_cnt=base_agent_cnt,
                base_att_cnt=len(atts_before),
                baseline_sources=baseline_sources,
            )
            if not att:
                raise MuseGenerationError("等待生成超时，未出现新的生成结果")

            try:
                data: Optional[bytes] = None
                mime = ""
                url = ""
                selected_src = (att.get("vSrc") if expect == "video" else None) or att.get("src") or ""
                out_w, out_h = att.get("w"), att.get("h")

                if expect == "image":
                    full = self._open_full_image(att)
                    if full:
                        try:
                            data, mime, url = self._extract_bytes(full["src"])
                            out_w, out_h = full["w"], full["h"]
                            self.log(f"已提取原图 {out_w}x{out_h}")
                        except Exception:
                            data = None
                        self._close_viewer()

                if data is None:
                    try:
                        data, mime, url = self._extract_bytes(selected_src)
                    except Exception:
                        data = None

                if data is not None:
                    if hashlib.sha256(data).hexdigest() in upload_hashes:
                        self.log("检测到附件与参考素材哈希一致，忽略并继续等待真成品...")
                        baseline_sources |= {a_v for k in ("src", "vSrc", "iSrc") if (a_v := att.get(k))}
                        continue
                    ext = pick_extension(mime, url, expect)
                    actual_kind = "video" if ext in (".mp4", ".webm", ".mov") else "image"
                    if expect == "video" and actual_kind != "video":
                        raise MuseGenerationError(f"期望视频但取回图片类型 ({ext})，拒绝交付静帧")
                    dst = resolve_output_path(output_arg, default_outputs_dir, actual_kind, ext)
                    with open(dst, "wb") as f:
                        f.write(data)
                    return {
                        "path": dst,
                        "size": len(data),
                        "ext": ext,
                        "mime": mime,
                        "kind": actual_kind,
                        "width": out_w,
                        "height": out_h,
                        "via": "blob",
                    }

                dl_path = self._download_fallback(selected_src)
                if not dl_path:
                    raise MuseGenerationError("已检测到生成结果但未能取回文件")
                with open(dl_path, "rb") as f:
                    digest = hashlib.sha256(f.read()).hexdigest()
                if digest in upload_hashes:
                    os.remove(dl_path)
                    baseline_sources |= {a_v for k in ("src", "vSrc", "iSrc") if (a_v := att.get(k))}
                    continue
                ext = os.path.splitext(dl_path)[1].lower() or (".mp4" if expect == "video" else ".png")
                actual_kind = "video" if ext in (".mp4", ".webm", ".mov") else "image"
                if expect == "video" and actual_kind != "video":
                    raise MuseGenerationError(f"期望视频但下载文件为图片 ({ext})，拒绝交付")
                dst = resolve_output_path(output_arg, default_outputs_dir, actual_kind, ext)
                shutil.move(dl_path, dst)
                return {
                    "path": dst,
                    "size": os.path.getsize(dst),
                    "ext": ext,
                    "mime": "",
                    "kind": actual_kind,
                    "width": out_w,
                    "height": out_h,
                    "via": "download",
                }
            finally:
                if att.get("viewer"):
                    self._close_viewer()

        raise MuseGenerationError("页面只返回了参考素材，未出现新的生成结果")


# ---------------- 高阶多 Profile 轮换与 Failover 入口 ----------------

def generate_with_failover(
    cfg: AppConfig,
    store: ProfileStore,
    kind: str,
    prompt: str,
    refs: Optional[List[str]] = None,
    ratio: Optional[str] = None,
    duration: Optional[int] = None,
    mode: str = "auto",
    resolution: Optional[str] = None,
    clean_watermark: bool = True,
    extra: Optional[str] = None,
    output_path: Optional[str] = None,
    preferred_profile: Optional[str] = None,
    timeout: Optional[int] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """多 Profile 自动轮换 + 任务内故障转移的统一生成入口（同时支持 image 与 video）。"""
    log = log_fn or (lambda msg: None)
    expect = "video" if kind == "video" else "image"
    total_timeout = int(timeout or (cfg.video_timeout if expect == "video" else cfg.image_timeout))
    t0 = time.monotonic()

    if not prompt or not prompt.strip():
        raise MuseGenerationError("prompt 不能为空")

    raw_refs = list(refs or [])
    videos_first = (expect == "video" and (mode or "").strip().lower() in ("edit", "restyle", "编辑"))

    tried: Set[str] = set()
    attempts: List[Dict[str, Any]] = []
    busy_retries_left = cfg.busy_retries
    last_error: Optional[MuseError] = None

    while True:
        with store.acquire_profile(
            kind=expect,
            preferred=preferred_profile,
            exclude=tried,
            wait_timeout=15.0,
        ) as (profile, diag):
            if profile is None:
                if attempts and last_error is not None:
                    last_error.details["attempts"] = attempts
                    raise last_error
                if preferred_profile:
                    if store.get_profile(preferred_profile) is None:
                        raise MuseGenerationError(
                            f"指定的 Profile '{preferred_profile}' 不存在，请先运行 profile login {preferred_profile}"
                        )
                    raise MuseGenerationError(
                        f"指定的 Profile '{preferred_profile}' 当前不可用或已被尝试过",
                        {"attempts": attempts},
                    )
                if diag.get("total", 0) == 0:
                    raise MuseAuthError(
                        "尚未配置任何 Muse Profile，请先运行 profile login 登录至少一个账号"
                    )
                if diag.get("all_busy"):
                    raise MuseGenerationError("所有可用 Profile 均在执行其他任务，请稍后重试", {"diag": diag})
                if expect == "video" and diag.get("cooling_count", 0) > 0:
                    until = diag.get("earliest_cooldown_until")
                    wake_str = time.strftime("%H:%M", time.localtime(until)) if until else "稍后"
                    raise MuseQuotaExhaustedError(
                        f"所有健康 Profile 均处于 24h 视频额度冷却中（最早预计 {wake_str} 解禁），可新增 Profile 或稍后再试",
                        {"earliest_cooldown_until": until, "attempts": attempts},
                    )
                raise MuseAuthError(
                    "当前没有可用的已登录 Profile，请运行 profile login 登录或重登账号",
                    {"diag": diag, "attempts": attempts},
                )

            pname = profile["name"]
            proxy = profile.get("proxy")
            log(f"选中 Profile '{pname}' 执行 {expect} 生成" + (f"（独立代理: {proxy['server']}）" if proxy else ""))
            store.record_use(pname)

            staging_dir = tempfile.mkdtemp(prefix="refs-", dir=cfg.profile_tmp_dir(pname))
            try:
                try:
                    prepared = prepare_references(raw_refs, staging_dir, videos_first_order=videos_first)
                except ReferenceError as exc:
                    raise MuseGenerationError(str(exc)) from exc

                kinds = [r.kind for r in prepared]
                if expect == "video":
                    final_prompt = build_video_prompt(
                        prompt=prompt,
                        kinds=kinds,
                        ratio=ratio,
                        duration=duration,
                        mode=mode,
                        resolution=resolution,
                        extra=extra,
                    )
                else:
                    final_prompt = build_image_prompt(
                        prompt=prompt,
                        kinds=kinds,
                        ratio=ratio,
                        clean_watermark=clean_watermark,
                        extra=extra,
                    )

                with ProfileBrowserSession(
                    cfg, profile_name=pname, proxy=proxy, headless=True, log_fn=log
                ) as session:
                    page = session.page
                    assert page is not None
                    ws_info = _ensure_muse_workspace(
                        page,
                        has_proxy=bool(proxy),
                        timeout=cfg.page_ready_timeout,
                        wake_vm=True,
                        log_fn=log,
                    )
                    meta = ws_info["cookies"]
                    store.update_auth_state(
                        pname,
                        auth_ok=True,
                        cookie_expires=meta["cookie_expires"],
                        one_tap_ready=meta["one_tap_ready"],
                    )
                    assert session.download_dir is not None
                    runner = _PageMediaRunner(page, session.download_dir, log)
                    res = runner.run(
                        prompt=final_prompt,
                        expect=expect,
                        refs=prepared,
                        timeout=total_timeout,
                        output_arg=output_path,
                        default_outputs_dir=cfg.outputs_dir,
                    )
                    # 生成成功后同步最新 Cookie 过期时间
                    post_meta = read_cookie_metadata(page)
                    store.update_auth_state(
                        pname,
                        auth_ok=True,
                        note=f"最近 {expect} 生成成功",
                        cookie_expires=post_meta["cookie_expires"],
                        one_tap_ready=post_meta["one_tap_ready"],
                    )
                    if expect == "video":
                        store.record_video_success(pname)

                    res["profile"] = pname
                    res["elapsed_seconds"] = round(time.monotonic() - t0, 2)
                    res["attempts"] = attempts + [{"profile": pname, "ok": True}]
                    return res

            except MuseRefusalError as exc:
                # 内容政策拒答：立即停止，不浪费其他账号额度
                exc.details["profile"] = pname
                exc.details["attempts"] = attempts + [{"profile": pname, "ok": False, "code": exc.code, "error": str(exc)}]
                raise

            except MuseAuthError as exc:
                store.update_auth_state(pname, auth_ok=False, note=str(exc))
                attempts.append({"profile": pname, "ok": False, "code": exc.code, "error": str(exc)})
                last_error = exc
                tried.add(pname)
                log(f"Profile '{pname}' 会话失效，尝试切换下一个 Profile...")
                if preferred_profile:
                    exc.details["attempts"] = attempts
                    raise

            except MuseQuotaExhaustedError as exc:
                if expect == "video":
                    until = store.mark_video_cooldown(pname, str(exc), mode="quota")
                    wake_str = time.strftime("%H:%M", time.localtime(until))
                    log(f"Profile '{pname}' 触发 24h 视频额度上限，已冷却至 {wake_str}，自动切号重试...")
                else:
                    store.update_auth_state(pname, auth_ok=True, note=f"媒体额度受限: {str(exc)[:160]}")
                attempts.append({"profile": pname, "ok": False, "code": exc.code, "error": str(exc)})
                last_error = exc
                tried.add(pname)
                if preferred_profile:
                    exc.details["attempts"] = attempts
                    raise

            except MuseProxyError as exc:
                store.update_auth_state(pname, auth_ok=None, note=f"代理异常: {str(exc)[:160]}")
                attempts.append({"profile": pname, "ok": False, "code": exc.code, "error": str(exc)})
                last_error = exc
                tried.add(pname)
                log(f"Profile '{pname}' 独立代理不可用，尝试切换下一个 Profile...")
                if preferred_profile:
                    exc.details["attempts"] = attempts
                    raise

            except MuseRegionError as exc:
                attempts.append({"profile": pname, "ok": False, "code": exc.code, "error": str(exc)})
                last_error = exc
                tried.add(pname)
                # 仅当存在其他配置了不同代理的账号时继续尝试，否则不重复失败
                remaining, _ = store.candidate_profiles(kind=expect, exclude=tried)
                cur_srv = (proxy or {}).get("server")
                has_diff_proxy = any(((p.get("proxy") or {}).get("server") != cur_srv) for p in remaining)
                if preferred_profile or not has_diff_proxy:
                    exc.details["attempts"] = attempts
                    raise
                log(f"Profile '{pname}' 地区不支持，切换不同代理 Profile 重试...")

            except MuseServiceBusyError as exc:
                attempts.append({"profile": pname, "ok": False, "code": exc.code, "error": str(exc)})
                last_error = exc
                if busy_retries_left <= 0:
                    exc.details["attempts"] = attempts
                    raise
                busy_retries_left -= 1
                log(f"Muse 服务暂时过载，等待 {cfg.busy_retry_delay}s 后重试（剩余 {busy_retries_left} 次）...")
                time.sleep(cfg.busy_retry_delay)
                # 若还有其他可用 Profile，则优先换号；否则允许复试当前号
                remaining, _ = store.candidate_profiles(kind=expect, exclude=tried | {pname})
                if remaining and not preferred_profile:
                    tried.add(pname)

            except MuseGenerationError as exc:
                if expect == "video" and "等待生成超时" in str(exc):
                    store.mark_video_cooldown(pname, str(exc), mode="timeout")
                else:
                    store.update_auth_state(pname, auth_ok=None, note=f"任务异常: {str(exc)[:180]}")
                attempts.append({"profile": pname, "ok": False, "code": exc.code, "error": str(exc)})
                last_error = exc
                tried.add(pname)
                if preferred_profile:
                    exc.details["attempts"] = attempts
                    raise
                log(f"Profile '{pname}' 执行失败 ({exc})，尝试切换下一个 Profile...")

            finally:
                shutil.rmtree(staging_dir, ignore_errors=True)
