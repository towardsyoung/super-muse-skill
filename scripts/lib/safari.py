"""Opt-in, visible Safari session. Never read or copy browser cookies."""
import base64
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from contextlib import ExitStack, contextmanager, nullcontext, suppress

from .config import NEW_THREAD_URL, validate_profile_name
from .driver import (MuseAuthError, MuseError, MuseGenerationError, _FILE_INPUT_JS,
                     _PageMediaRunner, _WAIT_READY_JS)
from .media_utils import build_image_prompt, build_video_prompt, prepare_references, sniff_mime
from .profiles import FileLock, _atomic_write_json

# Non-secret browser storage identifier. Never access Muse's own session keys.
PROFILE_KEY = 'muse-media.safari-profile.v1'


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
        raise SafariError("Check Safari's File menu profile name, JavaScript from Apple Events, "
                          "macOS Automation/Accessibility permissions and the dedicated window")
    return result.stdout.strip()


class SafariPage:
    def __init__(self, window_id, origin):
        self.window_id = int(window_id)
        self.origin = origin
        self.binding = None

    def js(self, expression, timeout=15):
        # Check the origin in the same execution as the DOM operation, including
        # during redirects. Never retarget the user's current tab or window.
        guard = ''
        if self.binding:
            guard = (f"if (localStorage.getItem('{PROFILE_KEY}') !== {json.dumps(self.binding)}) "
                     "return 'wrong-profile';")
        js = ("(() => {if (location.origin !== " + json.dumps(self.origin) +
              ") return 'wrong-origin'; try {" + guard + "return JSON.stringify([(" +
              expression + "\n)])} catch(e) {return 'script-error'}})()")
        value = _apple(f'''set w to window id {self.window_id}
            if (count of tabs of w) is not 1 then error "unexpected tabs"
            return do JavaScript {json.dumps(js, ensure_ascii=False)} in tab 1 of w''', timeout)
        if value == 'wrong-origin':
            raise SafariError("Safari left Muse. Sign in at https://muse.ai/ and retry")
        if value == 'wrong-profile':
            raise SafariError('Safari profile identity changed. Check the profile and register it again')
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


def _open_window(marker, profile):
    if profile is not None:
        # Safari's AppleScript dictionary has no profile argument. Use only the
        # exact File > New [Profile] Window item, never a keystroke or fallback.
        if (not isinstance(profile, str) or not profile.strip() or len(profile) > 100
                or not profile.isprintable() or profile.strip().casefold() == 'private'):
            raise ValueError('Invalid Safari profile name')
        title = json.dumps(f'New {profile} Window', ensure_ascii=False)
        return _apple(f'''activate
            set oldIDs to id of windows
            tell application "System Events" to tell process "Safari"
                set choices to every menu item of menu 1 of menu bar item "File" of menu bar 1 whose name is {title}
                if (count of choices) is not 1 then error "Missing or ambiguous profile"
                click item 1 of choices
            end tell
            repeat 60 times
                set w to front window
                if id of w is not in oldIDs and (count of windows) is (count of oldIDs) + 1 then
                    if (count of tabs of w) is not 1 then error "Unexpected window"
                    set u to URL of tab 1 of w
                    if u is not "" and u is not "about:blank" and u does not start with "favorites:" and u does not start with "x-safari-" then error "Unexpected start page"
                    set URL of tab 1 of w to "{marker}"
                    set wid to id of w
                    repeat 40 times
                        if URL of tab 1 of window id wid is "{marker}" then return wid
                        delay 0.05
                    end repeat
                    exit repeat
                end if
                delay 0.05
            end repeat
            error "Profile window not found"''')
    return _apple(f'''make new document with properties {{URL:"{marker}"}}
        repeat 50 times
            repeat with w in windows
                if URL of tab 1 of w is "{marker}" then return id of w
            end repeat
            delay 0.05
        end repeat
        error "Safari window not found"''')


@contextmanager
def window(url=NEW_THREAD_URL, origin='https://muse.ai', *, profile=None):
    marker = 'about:blank#' + secrets.token_hex(12)
    wid = _open_window(marker, profile)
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


def _wait_editor(page, timeout, *, interactive=False):
    deadline = time.monotonic() + timeout
    state = 'loading'
    while time.monotonic() < deadline:
        try:
            state = page.js(_WAIT_READY_JS)
            login = page.js("!!document.querySelector('input[type=email],input[type=password]') || "
                            "Array.from(document.querySelectorAll('a,button,[role=button]')).some(e => "
                            r"e.getClientRects().length && /^(log in|sign in)\b/i.test((e.innerText||'').trim()))")
            if login:
                if not interactive:
                    raise MuseAuthError('Sign in at https://muse.ai/ in Safari and retry')
                state = 'waiting for sign-in'
            elif state == 'ready' and page.js("!!document.querySelector('textarea')?.getClientRects().length"):
                return
        except SafariError:
            state = 'navigation or permission error'
        time.sleep(0.5)
    if state == 'waiting for sign-in':
        raise MuseAuthError('Safari sign-in timed out. Sign in at https://muse.ai/ and retry')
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


@contextmanager
def _locked(cfg):
    lock = FileLock(os.path.join(cfg.home_dir, 'safari.lock'))
    if not lock.try_acquire():
        raise SafariError('A Safari generation is already running')
    try:
        yield
    finally:
        lock.release()


def _registry(cfg):
    path = Path(cfg.home_dir) / 'safari-profiles.json'
    if not path.exists():
        return path, None
    try:
        profiles = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(profiles, dict):
            raise ValueError
        seen = set()
        for name, row in profiles.items():
            if (validate_profile_name(name) != name or not isinstance(row, dict)
                    or not isinstance(row['enabled'], bool) or not isinstance(row['turn'], int)
                    or not isinstance(row['binding'], str) or len(row['binding']) != 32
                    or row['binding'] in seen
                    or not (row['profile'] is None or isinstance(row['profile'], str))):
                raise ValueError
            seen.add(row['binding'])
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise SafariError('Invalid safari-profiles.json; refusing to use the default account') from exc
    return path, profiles


def _verify(page, row, timeout):
    _wait_editor(page, timeout)
    page.binding = row['binding']
    page.js('true')  # Apply the same storage check used on every upload and send.


def profile_command(cfg, args):
    action = args.profile_cmd
    if action not in ('login', 'list', 'check', 'enable', 'disable', 'remove') or getattr(args, 'proxy', None):
        raise ValueError('Safari supports login, list, check, enable, disable and remove without --proxy')
    with _locked(cfg):
        path, profiles = _registry(cfg)
        profiles = profiles or {}
        if action == 'list':
            return {'ok': True, 'profiles': [dict(name=n, safari_profile=r['profile'],
                    enabled=r['enabled'], last_turn=r['turn']) for n, r in profiles.items()]}
        name = validate_profile_name(args.name) if args.name else None
        if name and name not in profiles and action != 'login':
            raise ValueError('Unknown Safari profile: ' + name)
        if action == 'login':
            if not name:
                raise ValueError('Specify a local alias: profile login main --browser safari')
            if name in profiles:
                raise ValueError('Alias already registered; remove it before rebinding')
            if any(row['profile'] == args.safari_profile for row in profiles.values()):
                raise ValueError('Safari window selector already registered')
            print('Sign in to Muse in the new Safari window if prompted.', file=sys.stderr)
            with window(profile=args.safari_profile) as page:
                _wait_editor(page, args.timeout, interactive=True)
                marker = secrets.token_hex(16)
                binding = page.js(f'''(() => {{const k = '{PROFILE_KEY}';
                    if (!localStorage.getItem(k)) localStorage.setItem(k, '{marker}');
                    return localStorage.getItem(k);}})()''')
                if (not isinstance(binding, str) or len(binding) != 32
                        or any(c not in '0123456789abcdef' for c in binding)):
                    raise SafariError('Could not bind Safari profile storage')
                if any(row['binding'] == binding for row in profiles.values()):
                    raise SafariError('This Safari profile is already registered')
                profiles[name] = dict(profile=args.safari_profile, binding=binding, enabled=True, turn=0)
        elif action == 'check':
            results = []
            for alias in ([name] if name and not args.all else profiles):
                try:
                    row = profiles[alias]
                    with window(profile=row['profile']) as page:
                        _verify(page, row, cfg.page_ready_timeout)
                    results.append({'name': alias, 'ok': True})
                except MuseError as exc:
                    results.append({'name': alias, 'ok': False, 'error': exc.message})
            return {'ok': bool(results) and all(r['ok'] for r in results), 'results': results}
        elif action == 'remove':
            del profiles[name]
        else:
            profiles[name]['enabled'] = action == 'enable'
        _atomic_write_json(str(path), profiles)
        return {'ok': True, 'profile': name, 'action': action}


def generate(cfg, payload, log):
    with _locked(cfg):
        path, profiles = _registry(cfg)
        preferred = payload.get('profile')
        if profiles is None and preferred is None:
            return _generate(cfg, payload, log)
        profiles = profiles or {}
        if preferred is not None and preferred not in profiles:
            raise ValueError('Unknown Safari profile: ' + preferred)
        names = [n for n, r in profiles.items() if r['enabled'] and (preferred is None or n == preferred)]
        if not names:
            raise SafariError('No enabled Safari profiles')
        failures = {}
        for name in sorted(names, key=lambda n: profiles[n]['turn']):
            row = profiles[name]
            # Only fail over before staging references or submitting the job.
            with ExitStack() as stack:
                try:
                    page = stack.enter_context(window(profile=row['profile']))
                    _verify(page, row, cfg.page_ready_timeout)
                except MuseError as exc:
                    if preferred is not None:
                        raise
                    failures[name] = exc.message
                    continue
                row['turn'] = max(r['turn'] for r in profiles.values()) + 1
                _atomic_write_json(str(path), profiles)
                log('Safari profile: ' + name)
                result = _generate(cfg, payload, log, page)
                return dict(result, profile=name)
        raise SafariError('No verified Safari workspace available', failures)


def _generate(cfg, payload, log, selected_page=None):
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
        with (nullcontext(selected_page) if selected_page else window()) as page:
            if selected_page is None:
                _wait_editor(page, cfg.page_ready_timeout)
            result = SafariRunner(page, staging, log).run(
                prompt, payload['kind'], refs,
                payload['timeout'] or (cfg.video_timeout if video else cfg.image_timeout),
                payload['output_path'], cfg.outputs_dir)
            return {'ok': True, 'browser': 'safari', **result}
