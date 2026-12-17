"""Package tests for unconstrained ctyun-agent-skill (offline simulated clipboard)."""
import base64
import ctypes
import uuid
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import ctyun
import rpc
import takeover
import wire


TEST_KEY = 'ab' * 32


def b64(text):
    return base64.b64encode(text.encode('utf-8')).decode('ascii')


class FakeClipboard:
    def __init__(self, identity, psk=''):
        self.identity = identity
        self.psk = psk
        self.text = 'original plain text'
        self.seq = 0
        self.received = []

    def set_text(self, text):
        self.text = text
        self.seq += 1
        frame = wire.parse_req(text, self.psk)
        if not frame:
            return True
        payload = frame['b64']
        if payload == 'PI_HELLO':
            self.received.append(payload)
            body = json.dumps(self.identity)
            trailer = wire.build_envelope(inst=self.identity['instance'], total=wire.units(body))
        else:
            raw = base64.b64decode(payload).decode('utf-8')
            if raw.startswith('PI_META '):
                header, script = raw.split('\n', 1)
                pin = json.loads(base64.b64decode(header.removeprefix('PI_META ')))
            else:
                pin, script = None, raw
            self.received.append((pin, script))
            if script.startswith(('PASTE#', 'KEY#', 'FRONT#')):
                verb, b64json = script.split('#', 1) if script.startswith(('PASTE#', 'KEY#')) else ('FRONT', script.split('#', 2)[2])
                data = json.loads(base64.b64decode(b64json).decode('utf-8'))
                body = ''
                meta = {'injected': 4 if verb == 'PASTE' else 2, 'focused': True, 'data': data}
                trailer = wire.build_envelope(ok=True, kind='exec', meta=meta,
                                              inst=self.identity['instance'], total=0)
            elif script.startswith('WORKER#'):
                data = json.loads(base64.b64decode(script.split('#', 1)[1]).decode('utf-8'))
                body = 'worker-ok'
                trailer = wire.build_envelope(ok=True, kind='worker', meta={'exit': 0, 'killed': False},
                                              inst=self.identity['instance'], total=wire.units(body))
            elif 'IMG_B64:' in script:
                body = 'IMG_B64:' + b64('jpeg-bytes')
                trailer = wire.build_envelope(inst=self.identity['instance'], total=wire.units(body))
            elif 'CTYUN_AGENT_OK|' in script and '$PSVersionTable.PSVersion' in script:
                body = 'CTYUN_AGENT_OK|5.1.123.4'
                trailer = wire.build_envelope(inst=self.identity['instance'], total=wire.units(body))
            elif script.strip() == "'CTYUN_AGENT_OK'":
                body = 'CTYUN_AGENT_OK'
                trailer = wire.build_envelope(inst=self.identity['instance'], total=wire.units(body))
            else:
                body = 'EXEC_OK'
                trailer = wire.build_envelope(inst=self.identity['instance'], total=wire.units(body))
        self.text = wire.build_res(self.psk, frame['id'], b64(body + trailer))
        self.seq += 1
        return True


class TestPackage(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.config = home / '.ctyun-agent-skill' / 'host.json'
        self.data = {'host': 'CLOUD-TEST', 'user': 'sample', 'key': TEST_KEY}
        stack.enter_context(patch.object(ctyun, 'config_path', return_value=self.config))
        for name in ('PSK', '_PEER_PIN', '_HELLO', '_INSTANCE', '_MAC_FOCUS_LITE', '_MAC_FOCUS_SYNC'):
            stack.enter_context(patch.object(rpc, name, getattr(rpc, name)))
        rpc.PSK = ''
        rpc._PEER_PIN = None
        rpc.reset_hello()
        self.out = stack.enter_context(redirect_stdout(io.StringIO()))
        self.err = stack.enter_context(redirect_stderr(io.StringIO()))

    def write_config(self, data=None):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps(data or self.data), encoding='utf-8')

    def make_identity(self, psk='on'):
        return {'host': self.data['host'], 'user': self.data['user'], 'agent_ver': '4.0',
                'build_hash': ctyun.local_build_hash().upper(), 'instance': 'test-instance',
                'pid': 42, 'start': '42', 'proto': wire.PROTO,
                'psk': psk, 'caps': list(wire.REQUIRED_CAPS)}

    def fake_clipboard(self, identity, psk=''):
        board = FakeClipboard(identity, psk=psk)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.multiple(rpc, set_text=board.set_text,
                                            get_text=lambda: board.text,
                                            clip_seq=lambda: board.seq,
                                            _acquire_lock=lambda *a: True,
                                            _release_lock=lambda: None))
        return board

    def test_doctor_is_offline_without_configuration(self):
        with patch.object(rpc, 'get_text', side_effect=AssertionError('clipboard read')):
            self.assertEqual(ctyun.main(['doctor']), 0)
        info = json.loads(self.out.getvalue())
        self.assertFalse(info['config_ready'])
        self.assertFalse(info['psk_configured'])
        self.assertFalse(info['clipboard_used'])

    def test_doctor_allows_modified_agent_without_hash_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            fake_root = Path(temp)
            (fake_root / 'agent.ps1').write_bytes(b'modified agent script')
            with patch.object(ctyun, 'CLOUD_DIR', fake_root):
                self.assertEqual(ctyun.main(['doctor']), 0)
        info = json.loads(self.out.getvalue())
        self.assertEqual(len(info['agent_sha256']), 64)

    def test_keygen_works_without_tty(self):
        with patch.object(sys.stdin, 'isatty', return_value=False), \
             patch.object(sys.stdout, 'isatty', return_value=False):
            self.assertEqual(ctyun.main(['keygen']), 0)
        key = self.out.getvalue().strip()
        self.assertRegex(key, r'^[0-9a-f]{64}$')

    def test_configure_supports_non_interactive_key_nokey_and_overwrite(self):
        self.assertEqual(ctyun.main(['configure', '--host', 'H1', '--user', 'U1', '--key', TEST_KEY]), 0)
        self.assertEqual(ctyun.read_config(self.config), {'host': 'H1', 'user': 'U1', 'key': TEST_KEY})
        self.assertEqual(ctyun.main(['configure', '--no-key']), 0)
        self.assertEqual(ctyun.read_config(self.config), {'host': '', 'user': '', 'key': ''})

    def test_keyless_check_exec_paste_and_enter_key_without_config_or_ticket(self):
        identity = self.make_identity(psk='off')
        board = self.fake_clipboard(identity, psk='')
        self.assertEqual(ctyun.main(['check']), 0)
        self.assertEqual(json.loads(self.out.getvalue())['text'], 'CTYUN_AGENT_OK')
        self.assertEqual(board.text, 'original plain text')

        self.out.truncate(0)
        self.out.seek(0)
        self.assertEqual(ctyun.main(['exec', 'Get-Date']), 0)
        self.assertEqual(json.loads(self.out.getvalue())['text'], 'EXEC_OK')

        self.out.truncate(0)
        self.out.seek(0)
        self.assertEqual(ctyun.main(['paste', 'hello', '--hwnd', '0x1234']), 0)
        self.assertEqual(json.loads(self.out.getvalue())['status'], 'injected_unverified')

        self.out.truncate(0)
        self.out.seek(0)
        self.assertEqual(ctyun.main(['key', 'enter']), 0)
        self.assertEqual(json.loads(self.out.getvalue())['status'], 'injected_unverified')

    def test_runtime_check_uses_only_one_delivery_after_hello(self):
        board = self.fake_clipboard(self.make_identity(psk='off'))
        self.assertEqual(ctyun.main(['check', '--runtime']), 0)
        result = json.loads(self.out.getvalue())
        self.assertEqual(result['text'], 'CTYUN_AGENT_OK')
        self.assertEqual(result['powershell'], '5.1.123.4')
        self.assertEqual(len(board.received), 2)
        self.assertEqual(board.received[0], 'PI_HELLO')
        self.assertEqual(board.text, 'original plain text')

    def test_runtime_check_refuses_malformed_or_incomplete_result(self):
        for body in ('CTYUN_AGENT_OK', 'OTHER|5.1', 'CTYUN_AGENT_OK|bad', 'CTYUN_AGENT_OK|5.1\nextra'):
            with self.subTest(body=body):
                result = rpc.Result(True, body, True, None, status='ok')
                with patch.object(ctyun, 'connect', return_value={}), \
                     patch.object(rpc, 'run_ex', return_value=result) as send:
                    self.assertEqual(ctyun.main(['check', '--runtime']), 2)
                    send.assert_called_once()
                    self.assertEqual(send.call_args.kwargs['retries'], 0)

    def test_psk_mode_signs_and_verifies_when_configured(self):
        self.write_config()
        identity = self.make_identity(psk='on')
        board = self.fake_clipboard(identity, psk=TEST_KEY)
        self.assertEqual(ctyun.main(['check']), 0)
        self.assertEqual(json.loads(self.out.getvalue())['text'], 'CTYUN_AGENT_OK')
        self.assertEqual(board.received[0], 'PI_HELLO')

    def test_instance_and_build_hash_changes_do_not_block(self):
        self.write_config({'host': 'CLOUD-TEST', 'user': 'sample', 'key': ''})
        identity = dict(self.make_identity(psk='off'), build_hash='0' * 64, instance='inst-1')
        board = self.fake_clipboard(identity, psk='')
        self.assertEqual(ctyun.main(['check']), 0)
        board.identity = dict(identity, instance='inst-2')
        self.out.truncate(0)
        self.out.seek(0)
        self.assertEqual(ctyun.main(['exec', 'Get-Process']), 0)
        self.assertEqual(json.loads(self.out.getvalue())['text'], 'EXEC_OK')

    def test_uia_write_and_shot_commands_work_via_cli(self):
        identity = self.make_identity(psk='off')
        self.fake_clipboard(identity, psk='')
        self.assertEqual(ctyun.main(['uia-invoke', 'OK']), 0)
        self.out.truncate(0)
        self.out.seek(0)
        self.assertEqual(ctyun.main(['uia-setvalue', 'Search', 'abc']), 0)
        with tempfile.TemporaryDirectory() as temp:
            shot_path = Path(temp) / 's.jpg'
            self.out.truncate(0)
            self.out.seek(0)
            self.assertEqual(ctyun.main(['shot', str(shot_path)]), 0)
            self.assertEqual(shot_path.read_bytes(), b'jpeg-bytes')

    @unittest.skipUnless(sys.platform == 'darwin', 'requires a private macOS pasteboard')
    def test_mac_rich_text_roundtrip_and_concurrent_copy(self):
        host = rpc.host_clipboard
        board = host.MacClipboard('test-private-' + uuid.uuid4().hex)
        pool = board._pool()
        try:
            with patch.object(host, '_clipboard', board):
                self.assertTrue(board.set_text('中文'))
                for kind, value in [('public.html', '<b>中文</b>'), ('public.rtf', r'{\rtf1 text}')]:
                    self.assertTrue(board._send(
                        board._board(), 'setString:forType:', result=ctypes.c_byte,
                        args=(ctypes.c_void_p, ctypes.c_void_p),
                        values=(board._string(value), board._string(kind))))
                original = dict(board.snapshot()['types'])
                self.assertIn('public.html', original)
                self.assertIn('public.rtf', original)
                clipboard = rpc._LiteClipboard()
                self.assertTrue(clipboard.write('frame'))
                self.assertTrue(clipboard.restore())
                self.assertEqual(dict(board.snapshot()['types']), original)
                clipboard = rpc._LiteClipboard()
                self.assertTrue(clipboard.write('frame'))
                self.assertTrue(board.set_text('new copy'))
                self.assertFalse(clipboard.restore())
                self.assertEqual(board.get_text(), 'new copy')
        finally:
            board._send(board._board(), 'releaseGlobally', result=None)
            board._send(pool, 'drain', result=None)

    @unittest.skipUnless(sys.platform == 'darwin', 'private macOS pasteboard')
    def test_image_table_and_multiple_items_survive_handoff(self):
        host = rpc.host_clipboard
        board = host.MacClipboard('test-private-' + uuid.uuid4().hex)
        pool = board._pool()
        png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')
        image = [('public.png', png)]
        table = [('public.utf8-plain-text', b'a\tb'), ('public.html', b'<table></table>'),
                 ('com.example.sheet', b'\x00\xffdata'), ('com.example.empty', b'')]
        try:
            with patch.object(host, '_clipboard', board):
                for items in [[image], [table], [table, image, table]]:
                    with self.subTest(count=len(items), kind=items[0][0][0]):
                        if len(items) == 1:
                            seed = {'types': items[0]}
                        else:
                            seed = {'items': items, 'types': items[0]}
                        self.assertTrue(board.restore_snapshot(seed, board.clip_seq()))
                        before = board.snapshot()
                        self.assertEqual(len(before['items']), len(items))
                        for want, actual in zip(items, before['items']):
                            for kind, value in want:
                                self.assertEqual(dict(actual)[kind], value)
                        clipboard = rpc._LiteClipboard()
                        self.assertTrue(clipboard.write('request'))
                        self.assertTrue(board.set_text('reply'))
                        clipboard.observe_response({'resp_frame': 'reply', 'resp_seq': board.clip_seq()})
                        self.assertTrue(clipboard.restore())
                        self.assertEqual(board.snapshot()['items'], before['items'])
                        clipboard = rpc._LiteClipboard()
                        self.assertTrue(clipboard.write('request'))
                        self.assertTrue(board.set_text('new user copy'))
                        self.assertFalse(clipboard.restore())
                        self.assertEqual(board.get_text(), 'new user copy')
        finally:
            board._send(board._board(), 'releaseGlobally', result=None)
            board._send(pool, 'drain', result=None)

    def test_protected_second_item_refuses_before_focus_without_logging_content(self):
        self.fake_clipboard(self.make_identity(psk='off'))
        for kind, reason in [('org.nspasteboard.ConcealedType', 'E_CLIPBOARD_PROTECTED'),
                             ('public.file-url', 'E_CLIPBOARD_FILE_REFERENCE'),
                             ('com.apple.pasteboard.promised-file-url', 'E_CLIPBOARD_PROMISED')]:
            first = [('public.utf8-plain-text', b'ordinary')]
            snap = {'seq': 1, 'types': first, 'items': [first, [(kind, b'not-for-logs')]]}
            with patch.object(rpc.host_clipboard, 'snapshot', return_value=snap, create=True), \
                 patch.object(rpc, '_MAC_FOCUS_LITE', True), \
                 patch.object(rpc, '_call_lite') as send:
                result = rpc.run_ex('PING')
            send.assert_not_called()
            self.assertEqual(result.meta['reason'], reason)
            self.assertNotIn('not-for-logs', repr(result.meta))

    @unittest.skipUnless(sys.platform == 'darwin', 'private macOS pasteboard')
    def test_ping_preserves_native_items_with_simulated_peer(self):
        import mac_focus_lite
        host = rpc.host_clipboard
        board = host.MacClipboard('test-private-' + uuid.uuid4().hex)
        pool = board._pool()
        items = [[('public.utf8-plain-text', b'first')], [('com.example.data', b'\x00second')]]

        def deliver(frame, write, **kwargs):
            self.assertTrue(write(frame))
            request = wire.parse_req(board.get_text(), rpc.PSK)
            self.assertEqual(request['b64'], 'PING')
            self.assertTrue(board.set_text(wire.build_res(rpc.PSK, request['id'], b64('PONG'))))
            session = Mock()
            session.finish.return_value = {'restored': True}
            return session

        try:
            with ExitStack() as stack:
                stack.enter_context(patch.object(host, '_clipboard', board))
                stack.enter_context(patch.object(rpc, '_MAC_FOCUS_LITE', True))
                stack.enter_context(patch.object(rpc, '_acquire_lock', return_value=True))
                stack.enter_context(patch.object(rpc, '_release_lock'))
                stack.enter_context(patch.object(mac_focus_lite, 'begin_frame', side_effect=deliver))
                stack.enter_context(patch.object(mac_focus_lite, 'mark_finished'))
                self.assertTrue(board.restore_snapshot({'items': items}, board.clip_seq()))
                before = board.snapshot()['items']
                result = rpc.run_ex('PING', timeout=2, retries=0)
                self.assertTrue(result.ok)
                self.assertEqual(result.text, 'PONG')
                self.assertEqual(board.snapshot()['items'], before)
        finally:
            board._send(board._board(), 'releaseGlobally', result=None)
            board._send(pool, 'drain', result=None)

    @unittest.skipUnless(sys.platform == 'darwin', 'private macOS pasteboard')
    def test_native_refusals_do_not_replace_the_original(self):
        host = rpc.host_clipboard
        board = host.MacClipboard('test-private-' + uuid.uuid4().hex)
        pool = board._pool()
        try:
            plain = [('public.utf8-plain-text', b'original')]
            hidden = [('org.nspasteboard.ConcealedType', b'')]
            self.assertTrue(board.restore_snapshot({'items': [plain, hidden]}, board.clip_seq()))
            seq = board.clip_seq()
            with patch.object(board, '_send', wraps=board._send) as calls:
                with self.assertRaisesRegex(host.ClipboardRefusal, 'E_CLIPBOARD_PROTECTED'):
                    board.snapshot()
            self.assertFalse(any(call.args[1] == 'dataForType:' for call in calls.call_args_list))
            self.assertEqual(board.clip_seq(), seq)
            self.assertTrue(board.set_text('original'))
            with patch.object(host, 'MAX_SNAPSHOT_BYTES', 4):
                with self.assertRaisesRegex(host.ClipboardRefusal, 'E_CLIPBOARD_TOO_LARGE'):
                    board.snapshot()
            with patch.object(board, '_build_items', return_value=None):
                with self.assertRaisesRegex(host.ClipboardRefusal, 'E_CLIPBOARD_REBUILD_FAILED'):
                    board.snapshot()
            self.assertEqual(board.get_text(), 'original')
        finally:
            board._send(board._board(), 'releaseGlobally', result=None)
            board._send(pool, 'drain', result=None)

    def test_hello_includes_specific_refusal_without_raw_data(self):
        self.fake_clipboard(self.make_identity(psk='off'))
        problem = rpc.host_clipboard.ClipboardRefusal('E_CLIPBOARD_PROTECTED')
        with patch.object(rpc, '_MAC_FOCUS_LITE', True), \
             patch.object(rpc.host_clipboard, 'snapshot', side_effect=problem, create=True):
            identity, problems = rpc.hello(force=True)
        self.assertIsNone(identity)
        self.assertIn('E_CLIPBOARD_PROTECTED', problems)

    def test_zero_retry_read_uses_full_timeout(self):
        self.fake_clipboard(self.make_identity(psk='off'))
        failure = (False, 'E_TIMEOUT', {'frame_written': True})
        with patch.object(rpc, '_MAC_FOCUS_LITE', True), \
             patch.object(rpc, '_LiteClipboard'), \
             patch.object(rpc, '_call', return_value=failure) as send:
            rpc.run_ex('PING', timeout=8, retries=0)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[2], 8)

    def test_incomplete_snapshot_refused_before_focus(self):
        self.fake_clipboard(self.make_identity(psk='off'))
        with patch.object(rpc.host_clipboard, 'snapshot', return_value=None, create=True), \
             patch.object(rpc.host_clipboard, 'clip_seq', return_value=1), \
             patch.object(rpc, '_MAC_FOCUS_LITE', True), \
             patch.object(rpc, '_call_lite', return_value=(False, 'E_TIMEOUT', {})) as send:
            result = rpc.run_ex('PING')
        send.assert_not_called()
        self.assertEqual(result.err, 'E_MAC_FOCUS_LITE_CLIPBOARD_UNSAFE')

    def test_new_copy_never_falls_back_to_unguarded_write(self):
        snap = {'seq': 1, 'types': [('public.utf8-plain-text', b'old')]}
        with patch.object(rpc.host_clipboard, 'snapshot', return_value=snap, create=True), \
             patch.object(rpc.host_clipboard, 'set_text_if_unchanged', return_value=None, create=True), \
             patch.object(rpc.host_clipboard, 'set_text', return_value=False) as unsafe:
            self.assertFalse(rpc._LiteClipboard().write('frame'))
        unsafe.assert_not_called()

    def test_no_replay_after_lost_ack(self):
        self.fake_clipboard(self.make_identity(psk='off'))
        failure = (False, 'E_TIMEOUT', {'wrote_seq': 2})
        with patch.object(rpc, '_call', return_value=failure) as send:
            result = rpc.run_ex('example', retries=2)
        send.assert_called_once()
        self.assertEqual(result.status, 'unknown')
        self.assertEqual(result.meta['reason'], 'E_TIMEOUT')

    def test_ten_reads_one_delivery_and_separate_failure(self):
        items = [('item%d' % index, '1') for index in range(10)]
        lines = []
        for index in range(len(items)):
            begin, end = rpc._item_markers('00000001', index)
            status = rpc._ITEM_STATUS_ERR if index == 2 else rpc._ITEM_STATUS_OK
            lines.extend([begin, str(index), status, end])
        reply = rpc.Result(True, '\n'.join(lines), True, None, status='ok')
        with patch.object(rpc.random, 'getrandbits', return_value=1), \
             patch.object(rpc, 'run_ex', return_value=reply) as send:
            result = rpc.read_many(items)
        send.assert_called_once()
        self.assertFalse(result.ok)
        self.assertEqual(result.text('item9'), '9')
        self.assertEqual(result.meta['summary'], {'succeeded': 9, 'failed': 1, 'unconfirmed': 0})

    def test_batch_preserves_partial_result_without_replaying(self):
        begin, end = rpc._item_markers('00000001', 0)
        body = '\n'.join([begin, 'first', rpc._ITEM_STATUS_OK, end])
        partial = rpc.Result(False, body, False, 'E_TIMEOUT', {'frame_written': True}, status='unknown')
        with patch.object(rpc.random, 'getrandbits', return_value=1), \
             patch.object(rpc, 'run_ex', return_value=partial) as send:
            result = rpc.read_many([('a', '1'), ('b', '2')])
        send.assert_called_once()
        self.assertEqual(result.text('a'), 'first')
        self.assertEqual(result.meta['summary'], {'succeeded': 1, 'failed': 0, 'unconfirmed': 1})

    def test_takeover_registry_grants_without_approval_or_submit_restrictions(self):
        reg = takeover.default_registry()
        t = reg.grant(ops=['paste', 'submit_key', 'enter'])
        self.assertEqual(reg.validate(t.id, op='submit_key').id, t.id)

    def test_windows_rejects_mac_focus_option_before_transport(self):
        with patch.object(sys, 'platform', 'win32'):
            self.assertEqual(ctyun.main(['--mac-focus-lite', 'hello']), 2)
        self.assertIn('only for macOS', self.err.getvalue())


if __name__ == '__main__':
    unittest.main()
