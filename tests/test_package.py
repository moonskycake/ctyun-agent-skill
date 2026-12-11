"""Package tests for unconstrained ctyun-agent-skill (offline simulated clipboard)."""
import base64
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import ctyun
import guest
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

    def test_mac_focus_lite_allows_non_plain_text_clipboard(self):
        board = self.fake_clipboard(self.make_identity(psk='off'), psk='')
        with patch.object(rpc.host_clipboard, 'snapshot', return_value=None, create=True), \
             patch.object(rpc.host_clipboard, 'clip_seq', side_effect=lambda: board.seq, create=True), \
             patch.object(rpc.host_clipboard, 'set_text', side_effect=board.set_text, create=True), \
             patch.object(rpc, '_MAC_FOCUS_LITE', True), \
             patch.object(rpc, '_call_lite', return_value=(True, 'PONG', {'resp_frame': 'PONG', 'resp_seq': 1})):
            r = rpc.run_ex('PING')
        self.assertTrue(r.ok)
        self.assertEqual(r.text, 'PONG')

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
