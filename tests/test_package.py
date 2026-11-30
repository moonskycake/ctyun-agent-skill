"""Package tests; no real desktop, clipboard, or cloud agent is contacted."""
import base64
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import ctyun
import rpc
import wire


TEST_KEY = 'ab' * 32


def b64(text):
    return base64.b64encode(text.encode('utf-8')).decode('ascii')


class FakeClipboard:
    def __init__(self, identity):
        self.identity = identity
        self.text = 'original plain text'
        self.seq = 0
        self.received = []

    def set_text(self, text):
        self.text = text
        self.seq += 1
        frame = wire.parse_req(text, TEST_KEY)
        if not frame:
            return True
        payload = frame['b64']
        if payload == 'PI_HELLO':
            self.received.append(payload)
            body = json.dumps(self.identity)
        else:
            payload = base64.b64decode(payload).decode('utf-8')
            header, script = payload.split('\n', 1)
            pin = json.loads(base64.b64decode(header.removeprefix('PI_META ')))
            self.received.append((pin, script))
            body = 'CTYUN_AGENT_OK'
        trailer = wire.build_envelope(inst=self.identity['instance'], total=wire.units(body))
        self.text = wire.build_res(TEST_KEY, frame['id'], b64(body + trailer))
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
        rpc.reset_hello()
        self.out = stack.enter_context(redirect_stdout(io.StringIO()))
        self.err = stack.enter_context(redirect_stderr(io.StringIO()))

    def write_config(self):
        self.config.parent.mkdir(mode=0o700)
        self.config.touch(mode=0o600)
        self.config.write_text(json.dumps(self.data), encoding='utf-8')

    def make_identity(self):
        return {'host': self.data['host'], 'user': self.data['user'], 'agent_ver': '4.0',
                'build_hash': ctyun.local_build_hash().upper(), 'instance': 'test-instance',
                'pid': 42, 'start': '42', 'proto': wire.PROTO,
                'psk': 'on', 'caps': list(wire.REQUIRED_CAPS)}

    def fake_clipboard(self, identity):
        board = FakeClipboard(identity)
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
        self.assertFalse(info['clipboard_used'])
        self.assertNotIn(TEST_KEY, self.out.getvalue())

    def test_configure_uses_hidden_input_exclusive_private_file(self):
        args = ['configure', '--host', self.data['host'], '--user', self.data['user']]
        with patch.object(sys.stdin, 'isatty', return_value=True), \
             patch.object(ctyun.getpass, 'getpass', return_value=TEST_KEY) as prompt:
            self.assertEqual(ctyun.main(args), 0)
            self.assertEqual(ctyun.main(args), 2)
            prompt.assert_called_once()
        self.assertEqual(ctyun.read_config(self.config), self.data)
        if sys.platform == 'darwin':
            self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.config.parent.stat().st_mode), 0o700)
        self.assertNotIn(TEST_KEY, self.out.getvalue() + self.err.getvalue())

    def test_keygen_refuses_redirected_output(self):
        with patch.object(sys.stdin, 'isatty', return_value=True), \
             patch.object(ctyun.secrets, 'token_hex') as generator:
            self.assertEqual(ctyun.main(['keygen']), 2)
            generator.assert_not_called()
        self.assertEqual(self.out.getvalue(), '')

    def test_missing_or_invalid_key_refuses_before_clipboard(self):
        with patch.object(rpc, '_acquire_lock', side_effect=AssertionError('clipboard lock')):
            for invalid in ('', 'legacy-key'):
                with patch.object(rpc, 'PSK', invalid):
                    self.assertEqual(rpc.run_ex('PING').err, 'E_PSK_REQUIRED')
                    self.assertEqual(rpc.stop(), (False, 'E_PSK_REQUIRED'))

    def test_modified_agent_fails_offline(self):
        with tempfile.TemporaryDirectory() as temp:
            fake_root = Path(temp)
            shutil.copy(ROOT / 'cloud-agent/agent.sha256', fake_root)
            (fake_root / 'agent.ps1').write_bytes(b'not the expected bytes')
            with patch.object(ctyun, 'CLOUD_DIR', fake_root):
                self.assertEqual(ctyun.main(['doctor']), 2)
        self.assertIn('E_LOCAL_BUILD_HASH', self.err.getvalue())

    def test_check_signs_round_trip_binds_instance_and_restores_text(self):
        self.write_config()
        identity = self.make_identity()
        board = self.fake_clipboard(identity)
        self.assertEqual(ctyun.main(['check']), 0)
        self.assertEqual(json.loads(self.out.getvalue())['text'], 'CTYUN_AGENT_OK')
        self.assertEqual(board.received, [
            'PI_HELLO',
            ({'v': 2, 'host': identity['host'], 'user': identity['user'],
              'inst': identity['instance']}, "'CTYUN_AGENT_OK'"),
        ])
        self.assertEqual(board.text, 'original plain text')
        self.assertNotIn(TEST_KEY, self.out.getvalue())

    def test_check_refuses_wrong_host_user_build_or_psk_mode(self):
        self.write_config()
        board = self.fake_clipboard(self.make_identity())
        for field, value in (('host', 'WRONG'), ('user', 'wrong'),
                             ('build_hash', '0' * 64), ('psk', 'off')):
            with self.subTest(field=field):
                board.identity = dict(self.make_identity(), **{field: value})
                board.received.clear()
                self.assertEqual(ctyun.main(['check']), 2)
                self.assertEqual(board.received, ['PI_HELLO'])
                self.assertIsNone(rpc.expected_identity())

    def test_hello_refresh_keeps_peer_pin(self):
        self.write_config()
        board = self.fake_clipboard(self.make_identity())
        self.assertEqual(ctyun.connect()['instance'], 'test-instance')
        board.identity = dict(board.identity, host='OTHER', instance='different')
        actual, problems = rpc.hello(force=True)
        self.assertIsNone(actual)
        self.assertIn('pinned host mismatch', problems)
        self.assertEqual(rpc.expected_identity()['inst'], 'test-instance')

    def test_windows_rejects_mac_focus_option_before_transport(self):
        with patch.object(sys, 'platform', 'win32'):
            self.assertEqual(ctyun.main(['--mac-focus-lite', 'hello']), 2)
        self.assertIn('only for macOS', self.err.getvalue())

    def test_clipboard_refusal_tells_caller_to_wait_for_user(self):
        self.write_config()
        result = rpc.Result(False, '', False, 'E_MAC_FOCUS_LITE_CLIPBOARD_UNSAFE')
        with patch.object(rpc, 'run_ex', return_value=result) as request:
            self.assertEqual(ctyun.main(['check']), 2)
        request.assert_called_once()
        self.assertIn('不要自动重试', self.err.getvalue())


if __name__ == '__main__':
    unittest.main()
