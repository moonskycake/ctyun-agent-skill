"""Browser task runner. Webget receives an argument list and a declarative JSON plan, not a shell command."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import zlib


READ_OPS = {'wait', 'assert', 'read', 'inspect', 'snapshot', 'tables', 'table', 'frames', 'screenshot'}
INPUT_OPS = {'fill', 'click', 'select', 'press', 'hover', 'scroll'}


def validate(request):
    action = request['action']
    if action not in ('run', 'open', 'batch', 'doctor', 'close', 'ps'):
        raise ValueError('未知子命令')
    if action not in ('run', 'ps') and not re.fullmatch('[a-z0-9][a-z0-9-]{0,31}', request['name']):
        raise ValueError('会话名须为 1 至 32 位小写英文、数字或连字符，不能以连字符开头')
    if action in ('run', 'open'):
        url = request['url']
        prefixes = ('https://', 'http://', 'data:text/html,', 'data:text/html;')
        if not isinstance(url, str) or not (url == 'about:blank' or url.startswith(prefixes)):
            raise ValueError('仅支持 HTTP、HTTPS、内嵌 HTML 测试页和 about:blank')
    if action not in ('run', 'batch'):
        return
    plan = request['plan']
    if not isinstance(plan, dict) or plan.get('version') != 1:
        raise ValueError('需要 webget version 1 JSON 任务')
    if not isinstance(plan.get('steps'), list):
        raise ValueError('需要 webget version 1 JSON 任务')
    if not 1 <= len(plan['steps']) <= 100:
        raise ValueError('只接受 1 至 100 步')
    allowed = READ_OPS | INPUT_OPS if request.get('allow_input') is True else READ_OPS
    for step in plan['steps']:
        if not isinstance(step, dict) or not isinstance(step.get('op'), str) or step['op'] not in allowed:
            raise ValueError('不支持该操作，填写、点击等交互需要明确指定 --allow-input')
        if step['op'] == 'screenshot':
            filename = step.get('output')
            if not isinstance(filename, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,48}\.png', filename):
                raise ValueError('截图仅支持简单的 .png 文件名')
            if re.fullmatch(r'(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])\.png', filename):
                raise ValueError('不能使用 Windows 设备名')
        elif 'output' in step:
            raise ValueError('请直接返回表格数据，不允许写入任意云端路径')


def execute(exe, request):
    validate(request)
    name = request.get('name')
    action = request['action']
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('WEBGET_')}
    env['WEBGET_SESSION_HOME'] = str(exe.parent / 'sessions')

    def call(*args, plan=None, cwd=None):
        data = None if plan is None else json.dumps(plan, ensure_ascii=False).encode()
        proc = subprocess.run([exe, *args], cwd=cwd or exe.parent, input=data, capture_output=True,
                              timeout=65, env=env, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if proc.returncode and not (plan and proc.returncode == 1 and proc.stdout):
            raise RuntimeError(proc.stderr.decode('utf-8', 'replace')[:600] or 'webget 异常退出')
        if args[:2] == ('session', 'close'):
            return {'closed': True, 'message': proc.stdout.decode().strip()}
        return json.loads(proc.stdout)

    if action == 'ps':
        return call('ps')
    if action == 'doctor':
        return call('doctor', name)
    if action == 'close':
        return call('session', 'close', name)
    if action == 'run':
        name = 'once-' + secrets.token_hex(10)
    if action in ('open', 'run'):
        opened = call('session', 'open', name, request['url'], '--temporary', '--idle-timeout', '600')
        if action == 'open':
            return opened
    try:
        with tempfile.TemporaryDirectory(dir=exe.parent, prefix='output-') as folder:
            result = call('session', 'batch', name, '--stdin', '--deadline', '55000',
                          plan=request['plan'], cwd=folder)
            for row in result['outputs']:
                if row['op'] == 'screenshot':
                    filename = request['plan']['steps'][row['step'] - 1]['output']
                    image = Path(folder) / filename
                    if image.stat().st_size > 1500000:
                        raise RuntimeError('截图超过返回限制，请缩小截图区域')
                    row['result'] = {'name': filename, 'pngBase64': base64.b64encode(image.read_bytes()).decode()}
    finally:
        if action == 'run':
            call('session', 'close', name)
    if action == 'run':
        result['sessionPreserved'] = False
    return result


def main(encoded):
    try:
        request = json.loads(base64.b64decode(encoded, validate=True))
        digest = request['sha256']
        if not re.fullmatch('[0-9a-f]{64}', digest):
            raise ValueError('无效程序校验值')
        root = Path(os.environ['LOCALAPPDATA']) / 'webget-cloud'
        exe = root / ('wg-' + digest[:16]) / 'webget.exe'
        if exe.resolve(strict=True) != exe or hashlib.sha256(exe.read_bytes()).hexdigest() != digest:
            raise RuntimeError('云端程序路径或 SHA256 不匹配')
        result = execute(exe, request)
        data = json.dumps({'result': result}, ensure_ascii=False, separators=(',', ':')).encode()
        if len(data) > 2800000:
            raise RuntimeError('任务已执行，响应过大，请核对会话，不要重放')
    except Exception as error:
        data = json.dumps({'error': str(error)[:700]}).encode()
    print(base64.b64encode(zlib.compress(data)).decode())
