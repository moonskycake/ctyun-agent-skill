#!/usr/bin/env python3
"""Portable setup and identity-checked clipboard client."""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import warnings


CLOUD_DIR = Path(__file__).resolve().parents[1] / 'cloud-agent'
HEX64 = re.compile(r'[0-9a-fA-F]{64}')
IDENTITY_FIELDS = ('host', 'user', 'agent_ver', 'build_hash', 'instance', 'proto')
RETRY_HINT = '请用户复制无敏感内容的纯文本并明确回复可以继续；不要自动重试。'


class SetupError(Exception):
    pass


def config_path():
    return Path.home() / '.ctyun-agent-skill' / 'host.json'


def local_build_hash():
    expected = (CLOUD_DIR / 'agent.sha256').read_text(encoding='ascii').strip()
    actual = hashlib.sha256((CLOUD_DIR / 'agent.ps1').read_bytes()).hexdigest()
    if not HEX64.fullmatch(expected) or actual != expected.lower():
        raise SetupError('E_LOCAL_BUILD_HASH: recopy the intact skill directory')
    return actual


def check_platform():
    if sys.version_info < (3, 9) or sys.platform not in ('darwin', 'win32'):
        raise SetupError('Python 3.9+ on macOS or Windows is required')


def check_private(path, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode):
        raise SetupError('Expected a real directory or file, not a link: %s' % path)
    if sys.platform != 'win32' and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise SetupError('Config directory/file must be private to your user: %s' % path)


def validate_config(config):
    if not isinstance(config, dict):
        raise SetupError('Invalid host config')
    for name in ('host', 'user'):
        value = config.get(name)
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise SetupError('Set the exact cloud %s in host config' % name)
    key = config.get('key')
    if not isinstance(key, str) or not HEX64.fullmatch(key):
        raise SetupError('Deployment key must be exactly 64 hexadecimal characters')
    return config


def read_config(path):
    try:
        check_private(path.parent, directory=True)
        check_private(path)
    except FileNotFoundError:
        raise SetupError('Run configure in your own terminal first') from None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, UnicodeError):
        raise SetupError('Invalid host config JSON') from None
    return validate_config(data)


def configure(host, user):
    check_platform()
    path = config_path()
    if os.path.lexists(path):
        raise SetupError('Config already exists; move it aside manually before reconfiguring')
    if not sys.stdin.isatty():
        raise SetupError('Run configure interactively in your own terminal')
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        key = getpass.getpass('Deployment key (64 hex characters, hidden): ')
    config = validate_config({'host': host, 'user': user, 'key': key})
    path.parent.mkdir(mode=0o700, exist_ok=True)
    check_private(path.parent, directory=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump(config, handle, indent=2)
        handle.write('\n')
    return path


def connect(*, mac_focus_lite=False, mac_focus_sync=False):
    """Authenticate and pin this deployment before calling any guest API."""
    check_platform()
    if mac_focus_lite and mac_focus_sync:
        raise SetupError('Mac focus modes are mutually exclusive')
    if sys.platform != 'darwin' and (mac_focus_lite or mac_focus_sync):
        raise SetupError('Mac focus flags are only for macOS')
    build_hash = local_build_hash()
    config = read_config(config_path())
    import rpc

    rpc.configure_peer(config['key'], config['host'], config['user'], build_hash)
    rpc.enable_mac_focus_lite(mac_focus_lite)
    rpc.enable_mac_focus_sync(mac_focus_sync)
    identity, problems = rpc.hello(force=True)
    if not identity:
        raise SetupError('HELLO failed: ' + '; '.join(problems))
    return identity


def window_handle(text):
    if not re.fullmatch(r'0[xX][0-9a-fA-F]+|[0-9]+', text):
        raise argparse.ArgumentTypeError('expected a positive decimal or hexadecimal HWND')
    base = 16 if text.lower().startswith('0x') else 10
    value = int(text, base)
    if not 0 < value < 2**63:
        raise argparse.ArgumentTypeError('HWND is out of range')
    return value


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    focus = parser.add_mutually_exclusive_group()
    focus.add_argument('--mac-focus-lite', action='store_true', help='allow brief Mac focus hand-offs')
    focus.add_argument('--mac-focus-sync', action='store_true', help='allow Mac hide/reactivate fallback')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('doctor', help='offline package and configuration check; no clipboard')
    sub.add_parser('keygen', help='generate a key in a human-owned interactive terminal')
    setup = sub.add_parser('configure', help='save host identity and key; no clipboard')
    setup.add_argument('--host', required=True)
    setup.add_argument('--user', required=True)
    sub.add_parser('hello', help='authenticate and verify the configured cloud desktop')
    sub.add_parser('check', help='authenticate, then run a fixed read-only round trip')
    sub.add_parser('windows', help='authenticate, then list visible cloud windows')
    target = sub.add_parser('target', help='authenticate, then resolve a window by HWND')
    target.add_argument('--hwnd', type=window_handle, required=True)
    page = sub.add_parser('page-text', help='authenticate, then read UIA text of one window')
    page.add_argument('--hwnd', type=window_handle, required=True)
    return parser


def emit(data):
    print(json.dumps(data, indent=2))


def run(args):
    if args.command == 'keygen':
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise SetupError('Run keygen in your own terminal without redirects or logging')
        print(secrets.token_hex(32))
        return 0
    if args.command == 'configure':
        print('Saved config: %s' % configure(args.host, args.user))
        return 0
    if args.command == 'doctor':
        check_platform()
        digest = local_build_hash()
        path = config_path()
        ready = os.path.lexists(path)
        if ready:
            read_config(path)
        emit({'platform': sys.platform, 'agent_sha256': digest,
              'config_ready': ready, 'clipboard_used': False})
        return 0
    identity = connect(mac_focus_lite=args.mac_focus_lite, mac_focus_sync=args.mac_focus_sync)
    peer = {name: identity[name] for name in IDENTITY_FIELDS}
    if args.command == 'hello':
        emit({'ok': True, 'peer': peer})
        return 0

    import guest
    import rpc

    if args.command == 'check':
        result = rpc.run_ex("'CTYUN_AGENT_OK'", retries=0)
    elif args.command == 'windows':
        result = guest.windows()
    elif args.command == 'target':
        result = guest.target(hwnd=args.hwnd)
    else:
        result = guest.page_text(hwnd=args.hwnd)
    if not result.ok or not result.complete:
        code = result.meta.get('reason', result.err)
        raise SetupError('%s: %s' % (result.status, code))
    if args.command == 'check' and result.text.strip() != 'CTYUN_AGENT_OK':
        raise SetupError('E_ROUND_TRIP: unexpected marker')
    emit({'ok': True, 'peer': peer, 'text': result.text})
    return 0


def main(argv=None):
    args = make_parser().parse_args(argv)
    try:
        return run(args)
    except (SetupError, OSError, getpass.GetPassWarning, EOFError) as exc:
        print('ctyun-agent: %s' % exc, file=sys.stderr)
        if 'E_MAC_FOCUS_LITE_CLIPBOARD_UNSAFE' in str(exc):
            print(RETRY_HINT, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
