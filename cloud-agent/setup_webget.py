"""Verify and copy only the bundled browser CLI. Never start a service or execute the binary."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile


BUNDLE = Path(__file__).resolve().parent / 'webget'


def ordinary(path, *, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f'Not a regular local path: {path}')


def verify(path, expected):
    ordinary(path)
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(128 * 1024), b''):
            digest.update(block)
    if digest.hexdigest() != expected:
        raise ValueError(f'SHA256 mismatch: {path}. No files overwritten.')


def setup(bundle, local, check_only):
    ordinary(bundle, directory=True)
    manifest = bundle / 'SHA256SUMS'
    ordinary(manifest)
    entry = re.fullmatch(r'([0-9a-f]{64})  webget\.exe\n?', manifest.read_text(encoding='ascii'))
    if not entry:
        raise ValueError('Expected one SHA256SUMS entry for webget.exe')
    digest = entry[1]
    source = bundle / 'webget.exe'
    verify(source, digest)
    print('Bundle SHA256 OK:', digest)
    if check_only:
        return
    if not local or not Path(local).is_absolute():
        raise ValueError('LOCALAPPDATA must be an absolute path')
    folder = Path(local)
    ordinary(folder, directory=True)
    for part in ('webget-cloud', 'wg-' + digest[:16]):
        folder = folder / part
        folder.mkdir(exist_ok=True)
        ordinary(folder, directory=True)
    target = folder / 'webget.exe'
    if os.path.lexists(target):
        verify(target, digest)
        print('Already installed:', target)
        return

    # Publish only a complete verified file. A concurrent installer must never be overwritten.
    temp = tempfile.NamedTemporaryFile(dir=folder, prefix='.webget-', delete=False)
    staging = Path(temp.name)
    try:
        with temp, source.open('rb') as src:
            shutil.copyfileobj(src, temp)
        verify(staging, digest)
        try:
            os.link(staging, target)
        except FileExistsError:
            verify(target, digest)
    finally:
        staging.unlink()
    verify(target, digest)
    print('Installed:', target)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='verify the bundle without copying')
    args = parser.parse_args()
    try:
        setup(BUNDLE, os.getenv('LOCALAPPDATA'), args.check)
    except (OSError, ValueError) as error:
        sys.exit(f'webget setup: {error}')
