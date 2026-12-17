"""Browser commands for the existing ctyun CLI."""
import base64
import json
from pathlib import Path
import re
import sys
import zlib

import cloud_webget_guest as guest
import rpc

# This digest selects the webget-rust artifact, not a user, machine or Agent build.
WEBGET_SHA256 = 'a3f3b1a18cd00ce17d78a7539924cf4aae9677accb136160e04890c488d75579'


def script(request, python):
    if python != 'python.exe' and not re.fullmatch(r'[A-Za-z]:\\[a-zA-Z0-9_ .\\-]+\\python\.exe', python):
        raise ValueError('请配置云端 Python 绝对路径')
    raw = json.dumps(request, ensure_ascii=False, separators=(',', ':')).encode()
    if len(raw) > 65536:
        raise ValueError('云端任务请求超过 64 KiB，请拆分')
    source = Path(guest.__file__).read_bytes() + b'\nmain(' + repr(base64.b64encode(raw).decode()).encode() + b')\n'
    packed = base64.b64encode(zlib.compress(source)).decode()
    return ("$ErrorActionPreference='Stop'\n"
            f'''"exec(__import__('zlib').decompress(__import__('base64').b64decode('{packed}')))" | & '{python}' -I -B -\n'''
            "if($LASTEXITCODE -ne 0){throw 'cloud webget failed'}")


def send(request, python='python.exe'):
    guest.validate(request)
    payload = script(dict(request, sha256=WEBGET_SHA256), python)
    response = rpc.run_ex(payload, timeout=210, retries=0)
    if not response.ok or not response.complete:
        raise RuntimeError(f'通信异常 {response.status} {response.err}，请核实执行状态，不要重放')
    try:
        compressed = base64.b64decode(response.text.strip(), validate=True)
        decoder = zlib.decompressobj()
        data = decoder.decompress(compressed, 2800001)
        if len(data) > 2800000 or not decoder.eof or decoder.unused_data:
            raise ValueError('无效返回长度')
        envelope = json.loads(data)
    except (ValueError, zlib.error) as error:
        raise RuntimeError('返回数据不完整，请核实任务结果，不要重放') from error
    if not isinstance(envelope, dict):
        raise RuntimeError('返回格式错误，请核实任务状态')
    if 'error' in envelope:
        raise RuntimeError(str(envelope['error']))
    if not isinstance(envelope.get('result'), dict):
        raise RuntimeError('任务无有效结果，请核实任务状态')
    return envelope['result']


def add_commands(sub):
    parser = sub.add_parser('webget', help='run a batch in an isolated cloud browser')
    parser.add_argument('--python', default='python.exe', help='absolute path to cloud python.exe if not on PATH')
    commands = parser.add_subparsers(required=True, dest='action')
    for action in ['run', 'open', 'batch', 'doctor', 'close', 'ps']:
        sub = commands.add_parser(action)
        if action not in ('run', 'ps'):
            sub.add_argument('name')
        if action in ('run', 'open'):
            sub.add_argument('url')
        if action in ('run', 'batch'):
            sub.add_argument('plan', help='JSON 任务文件或 - 表示标准输入')
            sub.add_argument('--allow-input', action='store_true', help='本次允许已确认的页面交互步骤')


def run(args):
    fields = ('action', 'name', 'url', 'plan', 'allow_input')
    request = {key: getattr(args, key) for key in fields if hasattr(args, key)}
    if 'plan' in request:
        filename = request['plan']
        if filename == '-':
            data = sys.stdin.buffer.read(65537)
        else:
            with open(filename, 'rb') as stream:
                data = stream.read(65537)
        if len(data) > 65536:
            raise ValueError('计划文件超过 64 KiB')
        request['plan'] = json.loads(data)
    return send(request, args.python)
