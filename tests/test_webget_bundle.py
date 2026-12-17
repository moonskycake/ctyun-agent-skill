"""Test actual offline packaging in a temporary directory, without running webget.exe."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from cloud_webget import WEBGET_SHA256


class TestBundle(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.folder = self.home / 'bundle with spaces'
        self.bundle = self.folder / 'webget'
        shutil.copytree(ROOT / 'cloud-agent' / 'webget', self.bundle)
        for script in ('setup_webget.py', 'Setup-Webget.ps1'):
            shutil.copyfile(ROOT / 'cloud-agent' / script, self.folder / script)
        self.dest = self.home / 'webget-cloud' / ('wg-' + WEBGET_SHA256[:16]) / 'webget.exe'

    def invoke(self, *args, fail=False, powershell=False):
        if powershell:
            shell = shutil.which('pwsh') or shutil.which('powershell.exe')
            if not shell:
                self.skipTest('PowerShell unavailable')
            cmd = [shell, '-NoProfile', '-NonInteractive', '-File', self.folder / 'Setup-Webget.ps1',
                   '-Python', sys.executable]
        else:
            cmd = [sys.executable, '-I', '-B', self.folder / 'setup_webget.py']
        proc = subprocess.run([*cmd, *args], cwd=self.home, timeout=30, capture_output=True,
                              env={**os.environ, 'LOCALAPPDATA': str(self.home)})
        self.assertEqual(proc.returncode != 0, fail, (proc.stdout, proc.stderr))

    def test_manifest_and_client_match(self):
        data = (self.bundle / 'webget.exe').read_bytes()
        self.assertTrue(data.startswith(b'MZ'))
        self.assertEqual(hashlib.sha256(data).hexdigest(), WEBGET_SHA256)
        self.assertIn(WEBGET_SHA256, (ROOT / 'references/webget.md').read_text(encoding='utf-8'))
        self.assertTrue((self.bundle / 'THIRD_PARTY_NOTICES.txt').is_file())
        self.invoke('--check')
        self.assertFalse((self.home / 'webget-cloud').exists())

    def test_copy_and_reuse(self):
        self.invoke()
        self.assertEqual(hashlib.sha256(self.dest.read_bytes()).hexdigest(), WEBGET_SHA256)
        previous = self.dest.stat()
        self.invoke()
        self.assertTrue(os.path.samestat(previous, self.dest.stat()))
        self.assertEqual(previous.st_mtime_ns, self.dest.stat().st_mtime_ns)
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_reject_corrupt_source_or_manifest(self):
        (self.bundle / 'webget.exe').write_bytes(b'damaged')
        self.invoke(fail=True)
        (self.bundle / 'SHA256SUMS').write_text('bad format', encoding='ascii')
        self.invoke(fail=True)
        self.assertFalse((self.home / 'webget-cloud').exists())

    def test_never_replace_different_destination(self):
        self.dest.parent.mkdir(parents=True)
        self.dest.write_bytes(b'existing')
        self.invoke(fail=True)
        self.assertEqual(self.dest.read_bytes(), b'existing')

    def test_powershell_entry(self):
        self.invoke('-Check', powershell=True)
        self.assertFalse(self.dest.exists())
        self.invoke(powershell=True)
        self.assertEqual(hashlib.sha256(self.dest.read_bytes()).hexdigest(), WEBGET_SHA256)
