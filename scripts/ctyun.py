#!/usr/bin/env python3
"""Portable setup and unrestricted clipboard RPC client."""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys

import cloud_webget


CLOUD_DIR = Path(__file__).resolve().parents[1] / 'cloud-agent'
HEX64 = re.compile(r'[0-9a-fA-F]{64}')
IDENTITY_FIELDS = ('host', 'user', 'agent_ver', 'build_hash', 'instance', 'proto', 'psk')

KEY_ALIASES = {
    'enter': 0x0D, 'return': 0x0D,
    'tab': 0x09,
    'esc': 0x1B, 'escape': 0x1B,
    'space': 0x20,
    'left': 0x25, 'up': 0x26, 'right': 0x27, 'down': 0x28,
    'backspace': 0x08, 'bksp': 0x08,
    'delete': 0x2E, 'del': 0x2E,
}


class SetupError(Exception):
    pass


def config_path():
    return Path.home() / '.ctyun-agent-skill' / 'host.json'


def local_build_hash():
    return hashlib.sha256((CLOUD_DIR / 'agent.ps1').read_bytes()).hexdigest()


def check_platform():
    if sys.version_info < (3, 9) or sys.platform not in ('darwin', 'win32'):
        raise SetupError('Python 3.9+ on macOS or Windows is required')


def validate_config(config):
    if not isinstance(config, dict):
        raise SetupError('Invalid host config')
    for name in ('host', 'user'):
        value = config.get(name)
        if value is not None and not isinstance(value, str):
            raise SetupError('Invalid %s in host config' % name)
    key = config.get('key', '')
    if key is None:
        key = ''
    if not isinstance(key, str) or (key and not HEX64.fullmatch(key)):
        raise SetupError('Deployment key must be 64 hexadecimal characters or empty')
    return {'host': (config.get('host') or '').strip(),
            'user': (config.get('user') or '').strip(),
            'key': key}


def read_config(path):
    if not os.path.lexists(path):
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, UnicodeError):
        raise SetupError('Invalid host config JSON') from None
    return validate_config(data)


def configure(host='', user='', key=None, no_key=False, force=True):
    check_platform()
    path = config_path()
    if not force and os.path.lexists(path):
        raise SetupError('Config already exists')
    if no_key:
        resolved_key = ''
    elif key is not None:
        resolved_key = key.strip()
    elif sys.stdin.isatty():
        resolved_key = getpass.getpass('Deployment key (64 hex chars, or Enter for keyless): ').strip()
    else:
        resolved_key = sys.stdin.read().strip()
    config = validate_config({'host': host, 'user': user, 'key': resolved_key})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2) + '\n', encoding='utf-8')
    return path


def configure_client(*, mac_focus_lite=False, mac_focus_sync=False):
    """Load local config/flags into rpc without issuing a network/clipboard call."""
    check_platform()
    if mac_focus_lite and mac_focus_sync:
        raise SetupError('Mac focus modes are mutually exclusive')
    if sys.platform != 'darwin' and (mac_focus_lite or mac_focus_sync):
        raise SetupError('Mac focus flags are only for macOS')
    config = read_config(config_path()) or {'host': '', 'user': '', 'key': os.environ.get('PI_PSK', '')}
    import rpc

    rpc.configure_peer(
        key=config.get('key') or '',
        host=config.get('host') or None,
        user=config.get('user') or None,
        build_hash=None,
    )
    rpc.enable_mac_focus_lite(mac_focus_lite)
    rpc.enable_mac_focus_sync(mac_focus_sync)
    return config


def connect(*, mac_focus_lite=False, mac_focus_sync=False):
    """Connect and run hello handshake with the paired cloud desktop."""
    configure_client(mac_focus_lite=mac_focus_lite, mac_focus_sync=mac_focus_sync)
    import rpc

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


def parse_vk(text):
    low = text.strip().lower()
    if low in KEY_ALIASES:
        return KEY_ALIASES[low]
    try:
        v = int(low, 0)
    except ValueError:
        raise argparse.ArgumentTypeError('expected virtual key code or name (%s)' % ', '.join(sorted(KEY_ALIASES)))
    if not 0 < v <= 0xFF:
        raise argparse.ArgumentTypeError('virtual key out of range (1..255)')
    return v


def _add_target_args(p):
    p.add_argument('--hwnd', type=window_handle, default=None)
    p.add_argument('--title', default=None)


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    focus = parser.add_mutually_exclusive_group()
    focus.add_argument('--mac-focus-lite', action='store_true', help='allow brief Mac focus hand-offs')
    focus.add_argument('--mac-focus-sync', action='store_true', help='allow Mac hide/reactivate fallback')
    sub = parser.add_subparsers(dest='command', required=True)

    sub.add_parser('doctor', help='offline package and configuration check; no clipboard')
    sub.add_parser('keygen', help='generate a 64-hex PSK')

    setup = sub.add_parser('configure', help='save host config (overwrites existing)')
    setup.add_argument('--host', default='')
    setup.add_argument('--user', default='')
    setup.add_argument('--key', default=None)
    setup.add_argument('--no-key', action='store_true')

    sub.add_parser('hello', help='handshake with cloud desktop')
    check = sub.add_parser('check', help='run a fixed round trip check')
    check.add_argument('--runtime', action='store_true',
                       help='also verify PowerShell version in the same round trip')

    ex = sub.add_parser('exec', help='execute PowerShell script on cloud desktop')
    ex.add_argument('script', nargs='?', default=None)
    ex.add_argument('--script', dest='script_opt', default=None)
    ex.add_argument('--file', dest='script_file', default=None)
    ex.add_argument('--timeout', type=int, default=60)

    cloud_webget.add_commands(sub)
    sub.add_parser('windows', help='list visible cloud windows')

    ps = sub.add_parser('processes', help='list running processes on cloud desktop')
    ps.add_argument('--top', type=int, default=15)
    ps.add_argument('--sort', default='CPU')

    fg = sub.add_parser('foreground', help='inspect foreground or matched window')
    _add_target_args(fg)

    tgt = sub.add_parser('target', help='resolve a window identity')
    _add_target_args(tgt)

    page = sub.add_parser('page-text', help='read UIA text of a window')
    _add_target_args(page)
    page.add_argument('--limit', type=int, default=80)

    dump = sub.add_parser('uia-dump', help='dump UIA control tree')
    _add_target_args(dump)
    dump.add_argument('--lines', type=int, default=30)
    dump.add_argument('--depth', type=int, default=3)

    find = sub.add_parser('uia-find', help='find UIA controls by substring/id')
    find.add_argument('text')
    _add_target_args(find)
    find.add_argument('--limit', type=int, default=8)

    inv = sub.add_parser('uia-invoke', help='invoke/click a UIA control by name')
    inv.add_argument('name')
    _add_target_args(inv)
    inv.add_argument('--index', type=int, default=0)

    sv = sub.add_parser('uia-setvalue', help='set UIA control value')
    sv.add_argument('name')
    sv.add_argument('value')
    _add_target_args(sv)
    sv.add_argument('--index', type=int, default=0)

    pst = sub.add_parser('paste', help='paste text into a window')
    pst.add_argument('text')
    _add_target_args(pst)
    pst.add_argument('--no-focus', action='store_true')
    pst.add_argument('--retention-ms', type=int, default=None)

    ky = sub.add_parser('key', help='press a virtual key in a window')
    ky.add_argument('vk', type=parse_vk)
    _add_target_args(ky)
    ky.add_argument('--scan', type=int, default=None)
    ky.add_argument('--no-focus', action='store_true')

    fc = sub.add_parser('focus', help='focus a window on the cloud desktop')
    _add_target_args(fc)

    rf = sub.add_parser('read-file', help='read tail of a file on the cloud desktop')
    rf.add_argument('path')
    rf.add_argument('--tail', type=int, default=200)

    wf = sub.add_parser('write-file', help='write a file on the cloud desktop')
    wf.add_argument('path')
    wf.add_argument('--content', default=None)
    wf.add_argument('--local-file', default=None)

    sh = sub.add_parser('shot', help='capture cloud desktop screenshot')
    sh.add_argument('path', nargs='?', default='guest_shot.jpg')

    sub.add_parser('stop', help='stop the remote cloud agent')
    return parser


def emit(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def run(args):
    if args.command == 'keygen':
        print(secrets.token_hex(32))
        return 0
    if args.command == 'configure':
        path = configure(args.host, args.user, key=args.key, no_key=args.no_key)
        print('Saved config: %s' % path)
        return 0
    if args.command == 'doctor':
        check_platform()
        digest = local_build_hash()
        path = config_path()
        cfg = read_config(path)
        emit({'platform': sys.platform, 'agent_sha256': digest,
              'config_ready': cfg is not None,
              'psk_configured': bool(cfg and cfg.get('key')),
              'clipboard_used': False})
        return 0

    cfg = configure_client(mac_focus_lite=args.mac_focus_lite, mac_focus_sync=args.mac_focus_sync)
    need_hello = args.command in ('hello', 'check') or bool(cfg.get('host') or cfg.get('user'))
    peer = None
    if need_hello:
        identity = connect(mac_focus_lite=args.mac_focus_lite, mac_focus_sync=args.mac_focus_sync)
        peer = {name: identity.get(name) for name in IDENTITY_FIELDS}
    if args.command == 'hello':
        emit({'ok': True, 'peer': peer})
        return 0

    import guest
    import rpc

    if args.command == 'webget':
        try:
            result = cloud_webget.run(args)
        except (ValueError, KeyError, TypeError) as error:
            raise SetupError(str(error)) from error
        emit(result)
        return int(result.get('success') is False)

    if args.command == 'stop':
        ok, msg = rpc.stop()
        if not ok:
            raise SetupError('stop failed: %s' % msg)
        emit({'ok': True, 'peer': peer, 'text': msg})
        return 0

    if args.command == 'shot':
        ok, info = guest.shot(args.path)
        if not ok:
            raise SetupError('shot failed: %s' % info)
        emit({'ok': True, 'peer': peer, 'path': args.path, 'bytes': info})
        return 0

    if args.command == 'paste':
        ok, status = guest.paste(
            args.text, hwnd=args.hwnd, title=args.title,
            focus=(not args.no_focus), retention_ms=args.retention_ms)
        if not ok:
            raise SetupError('paste failed: %s' % status)
        emit({'ok': True, 'peer': peer, 'status': status})
        return 0

    if args.command == 'key':
        ok, status = guest.press_key(
            args.vk, hwnd=args.hwnd, title=args.title,
            scan=args.scan, focus=(not args.no_focus))
        if not ok:
            raise SetupError('key failed: %s' % status)
        emit({'ok': True, 'peer': peer, 'status': status})
        return 0

    if args.command == 'check':
        script = "'CTYUN_AGENT_OK'"
        if args.runtime:
            script = "'CTYUN_AGENT_OK|' + $PSVersionTable.PSVersion.ToString()"
        result = rpc.run_ex(script, retries=0)
    elif args.command == 'exec':
        script = args.script_opt or args.script
        if args.script_file:
            script = Path(args.script_file).read_text(encoding='utf-8')
        if not script:
            raise SetupError('Provide PowerShell script via positional arg, --script, or --file')
        result = guest.exec_ps(script, timeout=args.timeout)
    elif args.command == 'windows':
        result = guest.windows()
    elif args.command == 'processes':
        result = guest.processes(top=args.top, sort=args.sort)
    elif args.command == 'foreground':
        result = guest.foreground(title=args.title, hwnd=args.hwnd)
    elif args.command == 'target':
        result = guest.target(title=args.title, hwnd=args.hwnd)
    elif args.command == 'page-text':
        result = guest.page_text(limit=args.limit, title=args.title, hwnd=args.hwnd)
    elif args.command == 'uia-dump':
        result = guest.uia_dump(lines=args.lines, depth=args.depth, title=args.title, hwnd=args.hwnd)
    elif args.command == 'uia-find':
        result = guest.uia_find(args.text, limit=args.limit, title=args.title, hwnd=args.hwnd)
    elif args.command == 'uia-invoke':
        result = guest.uia_invoke(args.name, title=args.title, hwnd=args.hwnd, index=args.index)
    elif args.command == 'uia-setvalue':
        result = guest.uia_setvalue(args.name, args.value, title=args.title, hwnd=args.hwnd, index=args.index)
    elif args.command == 'focus':
        result = guest.focus(title=args.title, hwnd=args.hwnd)
    elif args.command == 'read-file':
        result = guest.read_file(args.path, tail=args.tail)
    elif args.command == 'write-file':
        content = args.content
        if args.local_file:
            content = Path(args.local_file).read_text(encoding='utf-8')
        if content is None:
            raise SetupError('Provide --content or --local-file')
        result = guest.write_file(args.path, content)
    else:
        raise SetupError('Unknown command: %s' % args.command)

    if not result.ok or not result.complete:
        code = (result.meta or {}).get('reason', result.err)
        detail = result.text.strip()
        if detail:
            raise SetupError('%s: %s (%s)' % (result.status, code, detail))
        raise SetupError('%s: %s' % (result.status, code))
    if args.command == 'check' and args.runtime:
        match = re.fullmatch(r'CTYUN_AGENT_OK\|([0-9]+(?:\.[0-9]+){1,3})', result.text.strip())
        if not match:
            raise SetupError('E_ROUND_TRIP: invalid runtime response')
        emit({'ok': True, 'peer': peer, 'text': 'CTYUN_AGENT_OK', 'powershell': match.group(1)})
        return 0
    if args.command == 'check' and result.text.strip() != 'CTYUN_AGENT_OK':
        raise SetupError('E_ROUND_TRIP: unexpected marker')
    emit({'ok': True, 'peer': peer, 'text': result.text})
    return 0


def main(argv=None):
    args = make_parser().parse_args(argv)
    try:
        return run(args)
    except (SetupError, RuntimeError, OSError, EOFError) as exc:
        print('ctyun-agent: %s' % exc, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
