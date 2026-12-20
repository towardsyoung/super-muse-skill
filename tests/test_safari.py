"""Run the optional macOS smoke test with MUSE_TEST_SAFARI=1. No Muse requests."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import muse_media
from lib import safari


class SafariTests(unittest.TestCase):
    def cli(self, *args):
        with tempfile.TemporaryDirectory() as home, contextlib.redirect_stdout(io.StringIO()) as out:
            muse_media.main(['--home', home, *args])
            return json.loads(out.getvalue())

    def test_explicit_backend(self):
        with mock.patch.object(safari, 'generate', return_value={'ok': True}) as generate:
            for kind in ('image', 'video'):
                self.assertTrue(self.cli(kind, '--browser', 'safari', '--prompt', 'test')['ok'])
                self.assertEqual(generate.call_args.args[1]['kind'], kind)

    def test_no_chromium_fallback(self):
        for args in [('profile', 'login'), ('image', '--prompt', 'test', '--async'),
                     ('video', '--prompt', 'test', '--profile', 'main')]:
            self.assertEqual(self.cli('--browser', 'safari', *args)['error_code'], 'INVALID_ARGUMENT')

    def test_profile_switch_blocks_javascript(self):
        page = safari.SafariPage(8, 'https://muse.ai')
        page.binding = 'a' * 32
        with mock.patch.object(safari, '_apple', return_value='wrong-profile') as apple:
            with self.assertRaises(safari.SafariError):
                page.js('submitJob()')
        script = apple.call_args.args[0]
        self.assertLess(script.index('localStorage.getItem'), script.index('submitJob'))

    def test_invalid_profile_cannot_click_menu(self):
        with mock.patch.object(safari, '_apple') as apple:
            for name in ['Private', '', 'bad\nname']:
                with self.assertRaises(ValueError):
                    safari._open_window('about:blank', name)
            apple.assert_not_called()

    def test_registration_and_rotation(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(safari, 'window') as window, \
                mock.patch.object(safari, '_wait_editor'), mock.patch.object(safari, '_generate', return_value={'ok': True}) as run:
            def cli(*args):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    muse_media.main(['--home', home, '--browser', 'safari', *args])
                    return json.loads(out.getvalue())

            page = window.return_value.__enter__.return_value
            for name, binding in [('one', 'a'), ('two', 'b'), ('three', 'c')]:
                page.js.return_value = binding * 32
                self.assertTrue(cli('profile', 'login', name, '--safari-profile', name)['ok'])
            self.assertFalse(cli('profile', 'login', 'duplicate', '--safari-profile', 'other')['ok'])
            self.assertNotIn('binding', str(cli('profile', 'list')))
            self.assertTrue(cli('profile', 'check', '--all')['ok'])
            self.assertFalse(Path(home, 'state.json').exists())
            job = ('image', '--prompt', 'test')
            self.assertEqual([cli(*job)['profile'] for _ in range(4)], ['one', 'two', 'three', 'one'])
            self.assertEqual(cli(*job, '--profile', 'three')['profile'], 'three')
            cli('profile', 'disable', 'two')
            self.assertFalse(cli(*job, '--profile', 'two')['ok'])
            self.assertEqual(cli('video', '--prompt', 'test')['profile'], 'one')
            cli('profile', 'enable', 'two')
            self.assertEqual(cli(*job)['profile'], 'two')
            run.reset_mock()
            with mock.patch.object(safari, '_verify', side_effect=[safari.MuseAuthError('signed out'), None]):
                self.assertEqual(cli(*job)['profile'], 'one')
            run.assert_called_once()
            run.reset_mock()
            run.side_effect = safari.MuseGenerationError('ambiguous submission')
            self.assertFalse(cli(*job)['ok'])
            run.assert_called_once()
            for name in ('one', 'two', 'three'):
                self.assertTrue(cli('profile', 'remove', name)['ok'])
            self.assertFalse(cli(*job)['ok'])
            run.assert_called_once()

    def test_bad_registry_never_uses_default(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(safari, 'window') as window:
            cfg = muse_media.AppConfig(home_dir=home, browser_path='safari')
            for contents in ('', 'null', '{"main":{}}'):
                Path(home, 'safari-profiles.json').write_text(contents)
                with self.assertRaises(safari.SafariError):
                    safari.generate(cfg, {}, print)
            window.assert_not_called()

    def test_origin_guard(self):
        with mock.patch.object(safari, '_apple', return_value='wrong-origin') as apple:
            with self.assertRaises(safari.SafariError):
                safari.SafariPage(42, 'https://muse.ai').js('1')
            script = apple.call_args.args[0]
            self.assertIn('window id 42', script)
            self.assertIn('location.origin', script)

    def test_workspace_login_required(self):
        page = mock.Mock()
        page.js.side_effect = ['no-ta', True]
        with self.assertRaises(safari.MuseAuthError):
            safari._wait_editor(page, 1)

    def test_single_session_and_release_on_failure(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = muse_media.AppConfig(home_dir=home, browser_path='safari')
            with safari.FileLock(os.path.join(home, 'safari.lock')):
                with self.assertRaises(safari.SafariError):
                    safari.generate(cfg, {}, print)
            with mock.patch.object(safari, '_generate', side_effect=[safari.SafariError('failed'), 'ok']):
                with self.assertRaises(safari.SafariError):
                    safari.generate(cfg, {}, print)
                self.assertEqual(safari.generate(cfg, {}, print), 'ok')

    def test_workspace_check_routing(self):
        with mock.patch.object(safari, 'doctor', return_value={'ok': True}) as check:
            self.assertTrue(self.cli('--browser', 'Safari', 'doctor', '--check-workspace')['ok'])
            self.assertTrue(check.call_args.args[0])

    def test_reject_html_disguised_as_media(self):
        page = mock.Mock()
        page.js.side_effect = [None, [6, 'PGh0bWw+'], True]
        runner = safari.SafariRunner(page, '', print)
        runner.deadline = time.monotonic() + 2
        runner.expect = 'video'
        with self.assertRaisesRegex(safari.SafariError, 'Unexpected media'):
            runner._extract_bytes('blob:test')
        self.assertTrue(page.js.call_args.args[0].startswith('delete '))

    def test_safari_failure_redacts_script(self):
        with mock.patch.object(safari.sys, 'platform', 'darwin'), mock.patch.object(
            safari.subprocess, 'run', return_value=mock.Mock(returncode=1, stderr='secret')):
            with self.assertRaises(safari.SafariError) as ctx:
                safari._apple('secret')
            self.assertNotIn('secret', str(ctx.exception))


@unittest.skipUnless(sys.platform == 'darwin' and os.getenv('MUSE_TEST_SAFARI') == '1',
                     'requires interactive Safari on macOS')
class LiveSafariTest(unittest.TestCase):
    def test_isolated_origins_rotate(self):
        # Stand in for two signed-in profiles with distinct WebKit storage origins.
        # Use real Safari, Apple Events and localStorage, without editing Safari profiles.
        class Editor(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.end_headers()
                self.wfile.write(b'<textarea></textarea>')

        with contextlib.ExitStack() as stack:
            home = stack.enter_context(tempfile.TemporaryDirectory())
            origins = {}
            for alias in ['one', 'two']:
                server = stack.enter_context(ThreadingHTTPServer(('127.0.0.1', 0), Editor))
                threading.Thread(target=server.serve_forever, daemon=True).start()
                stack.callback(server.shutdown)
                origins[alias] = f'http://127.0.0.1:{server.server_port}'
            real_window = safari.window

            def local_window(*, profile):
                return real_window(origins[profile] + '/', origins[profile])

            def cli(*args):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    muse_media.main(['--home', home, '--browser', 'safari', *args])
                    return json.loads(out.getvalue())

            def report_origin(cfg, payload, log, page):
                return {'ok': True, 'origin': page.js('location.origin')}

            stack.enter_context(mock.patch.object(safari, 'window', local_window))
            stack.enter_context(mock.patch.object(safari, '_generate', report_origin))
            for alias in origins:
                result = cli('profile', 'login', alias, '--safari-profile', alias, '--timeout', '8')
                self.assertTrue(result['ok'], result)
            for expected in ('one', 'two', 'one'):
                result = cli('image', '--prompt', 'local test')
                self.assertEqual(result.get('origin'), origins[expected], result)
                self.assertEqual(result['profile'], expected)
            origins['two'] = origins['one']
            result = cli('image', '--profile', 'two', '--prompt', 'must not send')
            self.assertEqual(result.get('error_code'), 'SAFARI_ERROR', result)

    def test_local_composer(self):
        video = (ROOT / 'docs/assets/sample-nobody-15s.mp4').read_bytes()
        fixture = b'''<form><textarea></textarea><input type="file">
        <button type="button" aria-label="Send">Send</button></form><script>
        const input = document.querySelector('input');
        input.onchange = () => input.insertAdjacentHTML('afterend',
            '<button type="button" aria-label="Remove attachment"></button>');
        document.querySelector('button').onclick = async () => {
            const isVideo = document.querySelector('textarea').value.includes('test-video');
            const box = document.createElement('div');
            box.dataset.testid = 'hatch-chat-attachment-presentation-' + (isVideo?'video':'image');
            const media = document.createElement(isVideo?'video':'img');
            if (isVideo) media.src = URL.createObjectURL(await (await fetch('/video')).blob());
            else {
                const canvas = document.createElement('canvas'); canvas.width = 1100;
                media.src = URL.createObjectURL(await new Promise(cb => canvas.toBlob(cb)));
            }
            box.append(media); document.body.append(box);
        };</script>'''

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                data, mime = (video, 'video/mp4') if self.path == '/video' else (fixture, 'text/html')
                self.send_response(200)
                self.send_header('Content-Type', mime)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.assertTrue(safari.doctor()['ready'])
        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server, tempfile.TemporaryDirectory() as tmp:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            origin = f'http://127.0.0.1:{server.server_port}'
            for kind in ('image', 'video'):
                with safari.window(origin + '/', origin) as page:
                    for _ in range(40):
                        try:
                            if page.js(safari._WAIT_READY_JS) == 'ready':
                                break
                        except safari.SafariError:
                            pass
                        time.sleep(0.1)
                    else:
                        self.fail('Safari did not load the local fixture')
                    with self.assertRaises(safari.SafariError):
                        safari.SafariPage(page.window_id, 'https://muse.ai').js('1')
                    refs = safari.prepare_references([str(ROOT / 'docs/assets/sample-coast.jpg')], tmp)
                    prompt = 'test-' + kind + ' "quoted"\n雪 ☀'
                    result = safari.SafariRunner(page, tmp, print).run(prompt, kind, refs, 45, None, tmp)
                    self.assertEqual(page.js("document.querySelector('textarea').value"), prompt)
                    self.assertEqual(page.js("document.querySelector('input').files[0].size"), refs[0].size)
                    data = Path(result['path']).read_bytes()
                    if kind == 'video':
                        self.assertTrue(data == video, 'transferred MP4 bytes differ')
                    else:
                        self.assertTrue(data.startswith(b'\x89PNG'))
