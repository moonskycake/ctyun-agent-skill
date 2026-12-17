"""Offline CLI tests. Isolated Chrome is opt-in; no desktop or clipboard access."""
import base64
from contextlib import redirect_stdout, redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import cloud_webget as client
import ctyun
import rpc


def reply(data):
    text = base64.b64encode(zlib.compress(json.dumps(data).encode())).decode()
    return rpc.Result(True, text, True, None, status='ok')


class TestBridge(unittest.TestCase):
    def setUp(self):
        # Never read developer config or touch the actual desktop in a package test.
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name).resolve()
        for mocked in [patch.object(ctyun, 'config_path', return_value=self.root / 'missing.json'),
                       patch.dict(os.environ, {'PI_PSK': ''}),
                       patch.object(rpc, 'hello', side_effect=AssertionError('unexpected handshake')),
                       patch.object(rpc, 'run_ex')]:
            self.addCleanup(mocked.stop)
            mocked.start()

    def cli(self, *args, plan=None, expected=0):
        out = io.StringIO()
        err = io.StringIO()
        input_bytes = json.dumps(plan, ensure_ascii=False).encode()
        with redirect_stdout(out), redirect_stderr(err), patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(input_bytes))):
            code = ctyun.main(['webget', *args])
        self.assertEqual(code, expected, (err.getvalue(), out.getvalue()[:100]))
        return json.loads(out.getvalue()) if code != 2 else err.getvalue()

    def test_default_cli_no_pairing_or_agent_identity_needed(self):
        rpc.run_ex.return_value = reply({'result': {'sessions': []}})
        self.assertEqual(self.cli('ps'), {'sessions': []})
        rpc.run_ex.assert_called_once()
        self.assertEqual(rpc.run_ex.call_args.kwargs['retries'], 0)

    def test_refuse_before_rpc(self):
        for step in [{'op': 'click'}, {'op': 'upload'}, {'op': 'navigate'}, {'op': 'close'},
                     {'op': 'screenshot', 'output': '../bad.png'}, {'op': 'screenshot', 'output': 'nul.png'},
                     {'op': 'table', 'output': 'bad.csv'}]:
            self.cli('batch', 'test', '-', plan={'version': 1, 'steps': [step]}, expected=2)
        self.cli('open', '../bad', 'about:blank', expected=2)
        self.cli('--python', "C:\\app' ; something; #\\python.exe", 'ps', expected=2)
        rpc.run_ex.assert_not_called()

    def test_unknown_is_not_replayed(self):
        rpc.run_ex.return_value = rpc.Result(False, '', False, 'timeout', status='unknown')
        self.assertIn('unknown', self.cli('close', 'sample', expected=2))
        rpc.run_ex.assert_called_once()
        self.assertEqual(rpc.run_ex.call_args.kwargs['retries'], 0)

    def test_invalid_response_is_not_success(self):
        for response in [rpc.Result(True, 'invalid!', True, None), reply([]), reply({'result': None}),
                         reply({'error': 'cloud error'}), reply({'result': {'text': 'x' * 2800000}})]:
            rpc.run_ex.return_value = response
            self.cli('ps', expected=2)

    def test_plan_not_shell_code(self):
        rpc.run_ex.return_value = reply({'result': {'success': True}})
        plan = {'version': 1, 'steps': [{'op': 'wait', 'text': '中文";$(no-command);#'}]}
        self.cli('--python', r'C:\Program Files\Python\python.exe', 'batch', 'test', '-', plan=plan)
        self.assertNotIn('no-command', rpc.run_ex.call_args.args[0])

    @unittest.skipUnless(os.getenv('WEBGET_TEST_BINARY'), 'set WEBGET_TEST_BINARY for local Chrome')
    def test_local_browser(self):
        src = Path(os.environ['WEBGET_TEST_BINARY']).resolve()
        digest = hashlib.sha256(src.read_bytes()).hexdigest()
        folder = self.root / 'webget-cloud' / ('wg-' + digest[:16])
        folder.mkdir(parents=True)
        shutil.copy2(src, folder / 'webget.exe')

        def local(script, timeout, retries):
            self.assertEqual(retries, 0)
            code = re.search(r'^"(exec\(.+\))" \|', script, re.M)[1]
            out = subprocess.check_output([sys.executable, '-I', '-B', '-'], input=code.encode(),
                                          env={**os.environ, 'LOCALAPPDATA': str(self.root)}, timeout=timeout)
            return rpc.Result(True, out.decode(), True, None, status='ok')

        rpc.run_ex.side_effect = local
        with patch.object(client, 'WEBGET_SHA256', digest):
            page = ('data:text/html,<meta charset=utf-8><input id=f>'
                    '<button onclick="out.textContent=f.value">go</button>'
                    '<table><tr><th>col</th></tr><tr><td id=out></td></tr></table>')
            plan = {'version': 1, 'steps': [
                {'op': 'fill', 'selector': 'input', 'text': '中文 OK'},
                {'op': 'click', 'selector': 'button'}, {'op': 'wait', 'text': '中文 OK'},
                {'op': 'table', 'selector': 'table'}, {'op': 'screenshot', 'output': 'ok.png'}]}
            result = self.cli('run', page, '-', '--allow-input', plan=plan)
            rpc.run_ex.assert_called_once()
            self.assertEqual(result['completed'], 5)
            self.assertEqual(result['outputs'][0]['result']['data'], [{'col': '中文 OK'}])
            self.assertTrue(base64.b64decode(result['outputs'][1]['result']['pngBase64']).startswith(b'\x89PNG'))
            self.assertEqual(self.cli('ps')['sessions'], [])
            self.cli('open', 'sample', 'data:text/html,hello')
            try:
                self.assertTrue(self.cli('doctor', 'sample')['running'])
                plan = {'version': 1, 'steps': [{'op': 'read'}, {'op': 'assert', 'text': 'missing'}]}
                out = self.cli('batch', 'sample', '-', plan=plan, expected=1)
                self.assertEqual(out['outputs'][0]['result'], 'hello')
                self.assertEqual(out['failedStep'], 2)
                self.assertTrue(out['sessionPreserved'])
            finally:
                self.cli('close', 'sample')
            self.assertFalse(self.cli('doctor', 'sample')['running'])


if __name__ == '__main__':
    unittest.main()
