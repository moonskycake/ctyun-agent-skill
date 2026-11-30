"""Pure protocol helpers shared by rpc.py (host) and agent.ps1 (guest).

No I/O, no Win32, no clipboard.  Everything here is unit-testable offline.

Frame (unchanged shell, HMAC-SHA256 truncated to 32 hex = 128 bit):

    req : #PI#req#<id>#<tmo>#<b64len>#<sig32>#<b64>#END
    res : #PI#res#<id>#<b64len>#<sig32>#<b64>#END
    sig = hex(HMAC-SHA256(PSK, tag|id|extra|b64))[:32]

Structured envelope (new, appended to the payload *body*):

    <body>[PI:ENV]<b64(json)>#END#
    json = {"v":2,"ok":true,"kind":"exec","err":null,"meta":{...},"total":<utf16 units>}

Old agents simply never append the trailer; the host then reports
kind="text" and makes no completeness claim beyond length checks.
Unknown envelope versions are rejected (fail closed), never guessed.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re

PROTO = 2
AGENT_VER = '4'
ENV_MARK = '[PI:ENV]'
ENV_END = '#END#'
SIG_LEN = 32                     # hex chars of HMAC-SHA256 actually sent
MAX_OUT = 100000                 # guest head budget (utf-16 units)
MAX_CHUNK = 100000               # host slice request size
MAX_KEEP = 4000000               # guest retained body budget
MAX_TOTAL = 1 << 30              # sanity bound for the *original* length
WSENE = '\r\n\x00 '

REQ_RE = re.compile(r'^#PI#req#([0-9A-Za-z]{1,32})#(\d{1,9})#(\d{1,9})#([0-9a-zA-Z]{1,32})#(.*)#END$', re.S)
RES_RE = re.compile(r'^#PI#res#([0-9A-Za-z]{1,32})#(\d{1,9})#([0-9a-zA-Z]{1,32})#(.*)#END$', re.S)
ID_RE = re.compile(r'^[0-9a-f]{1,32}$')
SIG_RE = re.compile(r'^(?:[0-9a-f]{32}|nosig)$')

# Payloads that are read-only by construction.  Everything else - including
# any PowerShell - is treated as side-effecting / unknown and is never replayed
# unless the caller explicitly marks the call idempotent.
READ_ONLY_VERBS = ('PING', 'PI_HELLO')


class EnvelopeError(ValueError):
    pass


# ------------------------------------------------------------------ helpers
def units(s):
    """length in UTF-16 code units, what PowerShell's .Length counts"""
    return len(s.encode('utf-16-le')) // 2


def clamp_tail(text):
    """drop a trailing lone high surrogate so chunk boundaries stay lossless"""
    while text and '\ud800' <= text[-1] <= '\udbff':
        text = text[:-1]
    return text


def sign(psk, tag, rid, extra, b64):
    """32 hex chars, or '' when HMAC cannot be computed (caller must reject)"""
    if not psk or not isinstance(psk, str) or not isinstance(b64, str):
        return ''
    try:
        msg = ('%s|%s|%s|%s' % (tag, rid, extra, b64)).encode('utf-8')
        mac = hmac.new(psk.encode('utf-8'), msg, hashlib.sha256).hexdigest()
    except Exception:
        return ''
    return mac[:SIG_LEN]


def verify(psk, tag, rid, extra, b64, sig):
    """strict: 32 lowercase hex comparing against a freshly computed HMAC.

    No PSK configured => the only accepted token is the literal 'nosig'.
    A failed HMAC computation is a rejection, never a pass.
    """
    if not isinstance(sig, str):
        return False
    if not psk:
        return sig == 'nosig'
    if len(sig) != SIG_LEN or not re.fullmatch(r'[0-9a-f]{32}', sig):
        return False
    try:
        want = sign(psk, tag, rid, extra, b64)
    except Exception:
        return False
    if not want:
        return False
    try:
        return hmac.compare_digest(want, sig)
    except Exception:
        return False


def build_req(psk, rid, b64, timeout_s):
    tmo, ln = int(timeout_s), len(b64)
    sig = sign(psk, 'q', rid, '%d|%d' % (tmo, ln), b64) or 'nosig'
    return '#PI#req#%s#%d#%d#%s#%s#END' % (rid, tmo, ln, sig, b64)


def build_res(psk, rid, b64):
    sig = sign(psk, 's', rid, str(len(b64)), b64) or 'nosig'
    return '#PI#res#%s#%d#%s#%s#END' % (rid, len(b64), sig, b64)


def parse_req(cur, psk):
    """-> dict(id, tmo, b64) or None"""
    if not cur:
        return None
    cur = cur.rstrip(WSENE)
    m = REQ_RE.match(cur)
    if not m:
        return None
    rid, tmo, ln, sig, b64 = m.groups()
    if not ID_RE.match(rid):
        return None
    try:
        tmo, ln = int(tmo), int(ln)
    except ValueError:
        return None
    if ln != len(b64):
        return None
    if not verify(psk, 'q', rid, '%d|%d' % (tmo, ln), b64, sig):
        return None
    return {'id': rid, 'tmo': tmo, 'b64': b64}


def parse_res(cur, rid, psk):
    """-> bytes or None (None means 'not ours yet', never 'partially valid')"""
    if not cur or not isinstance(rid, str) or not isinstance(cur, str):
        return None
    cur = cur.rstrip(WSENE)
    m = RES_RE.match(cur)
    if not m:
        return None
    got_id, ln, sig, b64 = m.groups()
    if got_id != rid or not ID_RE.match(got_id):
        return None
    try:
        exp = int(ln)
    except ValueError:
        return None
    if exp != len(b64):
        return None
    if not verify(psk, 's', rid, str(exp), b64, sig):
        return None
    try:
        return base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        return None


def digest(payload):
    """stable request digest, used to key duplicate-id result replay"""
    if not isinstance(payload, str):
        payload = repr(payload)
    return hashlib.sha256(payload.encode('utf-8', 'surrogatepass')).hexdigest()[:16]


def has_side_effect(payload):
    """Arbitrary payloads are side-effecting by default.

    Guessing from a handful of verb prefixes was wrong in both directions: an
    unknown PowerShell script may write files just as well as a PASTE does.
    Only protocol reads are known to be replayable; a caller that knows its own
    script is read-only opts in through run_ex(idempotent=True).
    """
    if not isinstance(payload, str):
        return True
    return payload.strip() not in READ_ONLY_VERBS


# ---------------------------------------------------------------- envelope
def build_envelope(ok=True, kind='exec', err=None, meta=None, total=None, inst=None):
    env = {'v': PROTO, 'ok': bool(ok), 'kind': kind, 'err': err,
           'meta': meta or {}, 'total': total, 'inst': inst}
    raw = json.dumps(env, separators=(',', ':'), ensure_ascii=False)
    return ENV_MARK + base64.b64encode(raw.encode('utf-8')).decode('ascii') + ENV_END


def split_envelope(text):
    """-> (body, env dict|None).  Raises EnvelopeError if a trailer is present
    but malformed / of an unknown version (fail closed, no guessing)."""
    if not isinstance(text, str):
        return text, None
    idx = text.rfind(ENV_MARK)
    if idx < 0:
        return text, None
    body = text[:idx]
    tail = text[idx + len(ENV_MARK):]
    if not tail.endswith(ENV_END):
        raise EnvelopeError('truncated envelope trailer')
    tail = tail[: -len(ENV_END)]
    try:
        env = json.loads(base64.b64decode(tail, validate=True).decode('utf-8'))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise EnvelopeError('undecodable envelope trailer')
    if not isinstance(env, dict):
        raise EnvelopeError('envelope is not an object')
    if env.get('v') != PROTO:
        raise EnvelopeError('unsupported envelope version %r' % (env.get('v'),))
    if env.get('kind') not in ('exec', 'text', 'comm', 'worker', 'handshake'):
        raise EnvelopeError('unknown envelope kind %r' % (env.get('kind'),))
    return body, env


# --------------------------------------------------------------- slicing
def truncation_marker(total, returned, cap, epoch):
    return '[PI:TRUNCATED total=%d returned=%d cap=%d epoch=%s]' % (
        int(total), int(returned), int(cap), epoch)


MARK_RE = re.compile(
    r'\[PI:TRUNCATED total=(\d+) returned=(\d+)(?: cap=(\d+))?'
    r'(?: epoch=([0-9a-fA-F]+))?\]\s*$')


def env_instance(env):
    """instance a structured answer claims to come from, or None"""
    return env.get('inst') if isinstance(env, dict) else None


def parse_marker(text):
    """-> dict(total, returned, cap, epoch) or None"""
    if not isinstance(text, str):
        return None
    m = MARK_RE.search(text)
    if not m:
        return None
    total = int(m.group(1))
    cap = int(m.group(3)) if m.group(3) else total
    return {'total': total, 'returned': int(m.group(2)),
            'cap': cap, 'epoch': m.group(4), 'start': m.start()}


def completeness(total, cap, received_units):
    """complete only when everything the guest *had* was transferred.

    total > cap means the guest itself dropped characters, so the answer can
    never be complete regardless of how many slices we pull.
    """
    total, cap = int(total), int(cap)
    if cap < total:
        return False, True
    return received_units >= total, False


# ------------------------------------------------------------- handshake
REQUIRED_CAPS = ('envelope', 'hello', 'front', 'worker', 'paste_verified')
IDENTITY_KEYS = ('instance', 'host', 'user', 'pid', 'start')


def verify_hello(hs, expect=None):
    """Return (ok, problems).  `expect` may pin any subset of identity keys."""
    problems = []
    if not isinstance(hs, dict):
        return False, ['handshake is not an object']
    if hs.get('proto') != PROTO:
        problems.append('proto=%r (want %d)' % (hs.get('proto'), PROTO))
    for k in ('agent_ver', 'build_hash') + IDENTITY_KEYS:
        if not hs.get(k):
            problems.append('missing %s' % k)
    caps = hs.get('caps')
    if not isinstance(caps, list):
        problems.append('caps missing')
    else:
        for need in REQUIRED_CAPS:
            if need not in caps:
                problems.append('cap %s missing' % need)
    if expect:
        for k, v in expect.items():
            if k in IDENTITY_KEYS and hs.get(k) != v:
                problems.append('%s mismatch' % k)
    return (not problems), problems


def identity_of(hs):
    return {k: hs.get(k) for k in IDENTITY_KEYS} if isinstance(hs, dict) else {}


def ticket_key(hwnd, pid, proc_start):
    """stable identity string for a window target"""
    return '0x%x|%d|%s' % (int(hwnd), int(pid), proc_start)
