"""Opt-in, visible Safari session. Never read or copy browser cookies."""
import base64
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, suppress

from .config import NEW_THREAD_URL
from .driver import (MuseAuthError, MuseError, MuseGenerationError, _FILE_INPUT_JS,
                     _PageMediaRunner, _WAIT_READY_JS)
from .media_utils import build_image_prompt, build_video_prompt, prepare_references, sniff_mime
from .profiles import FileLock


class SafariError(MuseError):
    code = "SAFARI_ERROR"


def _apple(script, timeout=15):
    if sys.platform != "darwin":
        raise SafariError("Safari requires macOS")
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-"], text=True, capture_output=True,
            input='tell application "Safari"\n' + script + '\nend tell', timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SafariError("Safari Apple Event failed or timed out") from exc
    if result.returncode:
        # AppleScript diagnostics can include the submitted JavaScript or prompt.
        raise SafariError("Check Safari > Develop > Allow JavaScript from Apple Events, "
                          "macOS Automation permission and the dedicated window")
    return result.stdout.strip()


class SafariPage:
    def __init__(self, window_id, origin):
        self.window_id = int(window_id)
        self.origin = origin

    def js(self, expression, timeout=15):
        # Check the origin in the same execution as the DOM operation, including
        # during redirects. Never retarget the user's current tab or window.
        js = ("(() => {if (location.origin !== " + json.dumps(self.origin) +
              ") return 'wrong-origin'; try {return JSON.stringify([(" +
              expression + "\n)])} catch(e) {return 'script-error'}})()")
        value = _apple(f'''set w to window id {self.window_id}
            if (count of tabs of w) is not 1 then error "unexpected tabs"
            return do JavaScript {json.dumps(js, ensure_ascii=False)} in tab 1 of w''', timeout)
        if value == 'wrong-origin':
            raise SafariError("Safari left Muse. Sign in at https://muse.ai/ and retry")
        if not value.startswith('['):
            raise SafariError("Safari JavaScript failed; check the page and permissions")
        return json.loads(value)[0]

    def send(self, method, params):
        if method == 'Input.dispatchMouseEvent':
            if params['type'] == 'mouseReleased':
                x, y = int(params['x']), int(params['y'])
                self.js(f'document.elementFromPoint({x},{y})?.click()')
        elif method == 'Input.dispatchKeyEvent':
            event = {'keyDown': 'keydown', 'keyUp': 'keyup', 'char': 'keypress'}[params['type']]
            key = json.dumps(params['key'])
            self.js(f'document.activeElement.dispatchEvent(new KeyboardEvent("{event}",'
                    f'{{key:{key},code:{key},bubbles:true,cancelable:true}}))')
        elif method == 'Input.insertText':
            self.js("document.execCommand('insertText',false," + json.dumps(params['text']) + ")")
        else:
            raise SafariError("Unsupported Safari operation: " + method)


@contextmanager
def window(url=NEW_THREAD_URL, origin='https://muse.ai'):
    marker = 'about:blank#' + secrets.token_hex(12)
    wid = _apple(f'''make new document with properties {{URL:"{marker}"}}
        repeat 50 times
            repeat with w in windows
                if URL of tab 1 of w is "{marker}" then return id of w
            end repeat
            delay 0.05
        end repeat
        error "Safari window not found"''')
    page = SafariPage(wid, origin)
    try:
        if url:
            _apple(f'''set w to window id {page.window_id}
                if URL of tab 1 of w is not "{marker}" then error "Window changed"
                set index of w to 1
                activate
                set URL of tab 1 of w to {json.dumps(url)}''')
        yield page
    finally:
        with suppress(SafariError):
            _apple(f'''set w to window id {page.window_id}
                if (count of tabs of w) is 1 then
                    set u to URL of tab 1 of w
                    if u is "{marker}" or u starts with "{origin}/" then close w
                end if''')


class SafariRunner(_PageMediaRunner):
    def run(self, prompt, expect, refs, timeout, output_arg, default_outputs_dir):
        self.deadline = time.monotonic() + timeout
        self.expect = expect
        return super().run(prompt, expect, refs, timeout, output_arg, default_outputs_dir)

    def _extract_bytes(self, src, retries=1):
        # Keep the Blob in Safari and encode only one Apple Event's worth at a time.
        slot = 'window.__muse_' + secrets.token_hex(12)
        self.page.js(f'''(() => {{const state = {slot} = {{}};
            fetch({json.dumps(src)}).then(r => {{if (!r.ok) throw Error(); return r.blob()}})
                .then(blob => state.blob = blob).catch(() => state.failed = true);
        }})()''')
        data = bytearray()
        try:
            while time.monotonic() < self.deadline:
                result = self.page.js(f'''(() => {{const s = {slot};
                    if (s.failed) return 'failed';
                    if (!s.blob) return null;
                    if (!s.blob.size || s.blob.size > 256 * 1024 * 1024) return 'invalid';
                    if (s.chunk) {{const chunk = s.chunk; s.chunk = null; return chunk;}}
                    if (!s.busy) {{
                        s.busy = true;
                        const reader = new FileReader();
                        reader.onerror = () => s.failed = true;
                        reader.onload = () => {{s.chunk = [s.blob.size, reader.result.split(',')[1]]; s.busy = false;}};
                        reader.readAsDataURL(s.blob.slice({len(data)}, {len(data) + 384 * 1024}));
                    }}
                    return null;
                }})()''')
                if result is None:
                    time.sleep(0.05)
                    continue
                if not isinstance(result, list):
                    raise SafariError('Safari could not read the media blob (limit 256 MiB)')
                size, chunk = result
                data.extend(base64.b64decode(chunk, validate=True))
                if len(data) >= size:
                    mime = sniff_mime(bytes(data[:512])) or ''
                    if len(data) != size or not mime.startswith(self.expect + '/'):
                        raise SafariError('Unexpected media type or size')
                    return bytes(data), mime, src
            raise SafariError('Safari media transfer timed out')
        finally:
            with suppress(SafariError):
                self.page.js('delete ' + slot)

    def _set_input_files(self, paths):
        # Only send the explicitly staged reference, never a local filesystem path.
        path, = paths
        slot = 'window.__muse_' + secrets.token_hex(12)
        self.page.js(f'({slot} = [], true)')
        try:
            with open(path, 'rb') as src:
                while chunk := src.read(192 * 1024):
                    data = base64.b64encode(chunk).decode('ascii')
                    self.page.js(f"{slot}.push(Uint8Array.from(atob('{data}'), c => c.charCodeAt(0)))")
            name = json.dumps(os.path.basename(path))
            mime = json.dumps(self._mime[path])
            self.page.js(f'''(() => {{const input = {_FILE_INPUT_JS};
                const transfer = new DataTransfer();
                transfer.items.add(new File({slot}, {name}, {{type:{mime}}}));
                input.files = transfer.files;
                input.dispatchEvent(new Event('input', {{bubbles:true}}));
                input.dispatchEvent(new Event('change', {{bubbles:true}}));
            }})()''')
        finally:
            with suppress(SafariError):
                self.page.js('delete ' + slot)

    def upload_references(self, refs):
        self._mime = {ref.path: ref.mime for ref in refs}
        return super().upload_references(refs)

    def _download_fallback(self, src, timeout=120):
        # Safari's shared Downloads folder cannot be safely attributed to this job.
        return None


def _wait_editor(page, timeout):
    deadline = time.monotonic() + timeout
    state = 'loading'
    while time.monotonic() < deadline:
        try:
            state = page.js(_WAIT_READY_JS)
            if state == 'ready' and page.js("!!document.querySelector('textarea')?.getClientRects().length"):
                return
            if page.js("!!document.querySelector('input[type=email],input[type=password]') || "
                       "Array.from(document.querySelectorAll('a,button')).some(e => "
                       "e.getClientRects().length && /^(log in|sign in)$/i.test(e.innerText.trim()))"):
                raise MuseAuthError('Sign in at https://muse.ai/ in Safari and retry')
        except SafariError:
            state = 'navigation or permission error'
        time.sleep(0.5)
    raise MuseGenerationError('Muse editor unavailable. Check Safari login and permissions',
                              {'last_state': state})


def doctor(check_workspace=False, timeout=60):
    with window(None, 'null') as page:
        ready = page.js('1 + 1') == 2
    if check_workspace:
        with window() as page:
            _wait_editor(page, timeout)
    return {'ok': ready, 'ready': ready, 'browser': 'safari', 'workspace_checked': check_workspace,
            'login_checked': False}


def generate(cfg, payload, log):
    lock = FileLock(os.path.join(cfg.home_dir, 'safari.lock'))
    if not lock.try_acquire():
        raise SafariError('A Safari generation is already running')
    try:
        return _generate(cfg, payload, log)
    finally:
        lock.release()


def _generate(cfg, payload, log):
    video = payload['kind'] == 'video'
    with tempfile.TemporaryDirectory() as staging:
        refs = prepare_references(payload['refs'], staging,
                                  videos_first_order=video and payload.get('mode') == 'edit')
        options = dict(prompt=payload['prompt'], kinds=[r.kind for r in refs],
                       ratio=payload['ratio'], extra=payload['extra'])
        if video:
            prompt = build_video_prompt(**options, duration=payload['duration'],
                                        mode=payload['mode'], resolution=payload['resolution'])
        else:
            prompt = build_image_prompt(**options, clean_watermark=payload['clean_watermark'])
        with window() as page:
            _wait_editor(page, cfg.page_ready_timeout)
            result = SafariRunner(page, staging, log).run(
                prompt, payload['kind'], refs,
                payload['timeout'] or (cfg.video_timeout if video else cfg.image_timeout),
                payload['output_path'], cfg.outputs_dir)
            return {'ok': True, 'browser': 'safari', **result}
