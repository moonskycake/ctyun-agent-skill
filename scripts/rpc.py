"""Host-side client for the cloud-desktop clipboard RPC channel.

  req : #PI#req#<id>#<tmo>#<b64len>#<sig32>#<b64>#END   sig = HMAC-SHA256(PSK,"q|id|tmo|len|b64")[:32]
  res : #PI#res#<id>#<b64len>#<sig32>#<b64>#END         sig = HMAC-SHA256(PSK,"s|id|len|b64")[:32]

Everything travels over the SPICE clipboard (vdagent): no network, no window
focus, no screenshot of the client window.

Result semantics (v4, see wire.py):
    r.ok        True only for a complete, error-free answer
    r.status    ok | exec_error | truncated | comm_error | denied | unknown
    r.klass     comm | exec | denied     (coarse class for callers)
    r.complete  transport-complete; False when the guest capped the body
The four legacy fields (ok, text, complete, err) keep their positions, so
existing positional callers and tuple unpacking still work.

Oversized output is returned in slices bound to the originating epoch.  A
side-effect payload is never retried blindly: an unknown outcome is reported
as status='unknown' instead of being replayed.
"""
import base64, json, os, random, re, sys, time
import threading

import wire

PSK = os.environ.get('PI_PSK', '')
_PEER_PIN = None


def valid_key(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-fA-F]{64}', value) is not None


def configure_peer(key, host, user, build_hash):
    """Set one deployment's credentials and pins for this Python process."""
    if not valid_key(key) or not host or not user or not valid_key(build_hash):
        raise ValueError('invalid deployment key or peer pin')
    global PSK, _PEER_PIN
    PSK = key
    _PEER_PIN = (host, user, build_hash.lower())
    reset_hello()
_WS = wire.WSENE
MAX_CHUNK = wire.MAX_CHUNK
MARK_RE = wire.MARK_RE
_LOCAL = threading.Lock()   # in-process mutex: the file lock alone cannot
                           # serialize threads of the same process
PROTO = wire.PROTO
AGENT_VER = wire.AGENT_VER
_MAC_FOCUS_SYNC = False  # explicit opt-in; never infer permission to take focus
_MAC_FOCUS_LITE = False  # explicit opt-in: accessory hand-off, no hide


def enable_mac_focus_sync(enabled=True):
    """Allow hide/reactivate per request. Default off; no I/O until a call."""
    if enabled and sys.platform != 'darwin':
        raise ValueError('--mac-focus-sync requires macOS')
    global _MAC_FOCUS_SYNC, _MAC_FOCUS_LITE
    _MAC_FOCUS_SYNC = bool(enabled)
    if enabled:
        _MAC_FOCUS_LITE = False


def enable_mac_focus_lite(enabled=True):
    """Allow the accessory hand-off per request. Default off; no I/O until a call.

    Unlike --mac-focus-sync this never hides the client window; it borrows the
    focus for a few hundred milliseconds and gives it back afterwards.
    """
    if enabled and sys.platform != 'darwin':
        raise ValueError('--mac-focus-lite requires macOS')
    global _MAC_FOCUS_SYNC, _MAC_FOCUS_LITE
    _MAC_FOCUS_LITE = bool(enabled)
    if enabled:
        _MAC_FOCUS_SYNC = False


def _configure_cli(argv):
    args = list(argv)
    if args[:1] == ['--mac-focus-sync']:
        enable_mac_focus_sync()
        args.pop(0)
    elif args[:1] == ['--mac-focus-lite']:
        enable_mac_focus_lite()
        args.pop(0)
    return args


class Result(object):
    """Legacy four fields first, then the v4 extras.

    Iterating/unpacking yields exactly (ok, text, complete, err) so old callers
    keep working; meta/status/klass are attributes.
    """
    __slots__ = ('ok', 'text', 'complete', 'err', 'meta', 'status')
    _fields = ('ok', 'text', 'complete', 'err', 'meta', 'status')

    def __init__(self, ok, text, complete, err, meta=None, status=None):
        self.ok = bool(ok)
        self.text = text or ''
        self.complete = bool(complete)
        self.err = err
        self.meta = meta or {}
        self.status = status or ('ok' if (ok and complete)
                                 else ('comm_error' if not ok else 'truncated'))

    @property
    def klass(self):
        if self.status == 'comm_error':
            return 'comm'
        if self.status == 'denied':
            return 'denied'
        return 'ok' if self.status == 'ok' else 'exec'

    def __iter__(self):
        return iter((self.ok, self.text, self.complete, self.err))

    def __len__(self):
        return 4

    def __getitem__(self, i):
        return (self.ok, self.text, self.complete, self.err,
                self.meta, self.status)[i]

    def _asdict(self):
        return dict(zip(self._fields, (self.ok, self.text, self.complete,
                                       self.err, self.meta, self.status)))

    def __repr__(self):
        return 'Result(ok=%r, complete=%r, status=%r, err=%r, text=%r)' % (
            self.ok, self.complete, self.status, self.err, self.text[:60])


# Platform primitives stay patchable here for the offline transport tests.
import host_clipboard
from host_clipboard import (get_text, set_text, clip_seq, LOCK_PATH,
                            acquire_lock as _acquire_lock,
                            release_lock as _release_lock)


def _u16len(s):
    """length in UTF-16 code units, i.e. what PowerShell counts"""
    return wire.units(s)


def _is_proto_frame(text):
    """protocol frames are recognised by their own grammar, not by '#PI#'"""
    if not isinstance(text, str):
        return False
    s = text.rstrip(_WS)
    return bool(wire.REQ_RE.match(s) or wire.RES_RE.match(s) or s == '#PI#bye#')


def _restore(orig, owned_text, owned_seqs):
    """Put `orig` back only if the slot is still the one we were handed.

    Ownership = sequence number we observed plus byte-identical frame text.
    A user copy in between changes either one, and is preserved.
    """
    if orig is None or not owned_text or not owned_seqs:
        return False
    try:
        cur_seq = clip_seq()
        if cur_seq not in owned_seqs:
            return False
        cur = get_text()
        if cur is None:
            return False
        body = cur.rstrip(_WS)
        if owned_text is not None and body != owned_text.rstrip(_WS):
            return False
        if clip_seq() != cur_seq:
            return False
        if body == orig.rstrip(_WS):
            return True
        return set_text(orig)
    except Exception:
        return False


class _LiteClipboard:
    """A lossless snapshot of the user's clipboard for one locked lite call.

    Taking the system clipboard destroys every representation we do not write
    back, so the snapshot keeps *all* types (including a clipboard manager's
    private blob) and restores them byte for byte.  When the slot cannot be
    captured completely - several items, promised/lazy data - the call is
    refused before any focus is taken.
    """

    def __init__(self):
        self.snapshot = host_clipboard.snapshot()
        if self.snapshot is None:
            raise OSError('clipboard cannot be captured without loss')
        if not host_clipboard.snapshot_is_plain_text(self.snapshot):
            kinds = ', '.join(kind for kind, _raw in self.snapshot['types'])
            raise OSError('clipboard holds non-text content (%s)' % (kinds or 'unknown'))
        self.seq = self.snapshot['seq']
        self.frame = None
        self.verified_reply = None

    def _replace(self, text):
        if self.verified_reply is not None:
            return host_clipboard.set_text_if_unchanged(text, self.seq,
                                                        verified_reply=self.verified_reply)
        return host_clipboard.set_text_if_unchanged(text, self.seq)

    def write(self, frame):
        seq = self._replace(frame)
        if seq is None:
            return False
        self.seq, self.frame = seq, frame
        self.verified_reply = None
        return True

    def observe_response(self, meta):
        if meta.get('resp_frame') is not None and meta.get('resp_seq') is not None:
            self.seq, self.frame = meta['resp_seq'], meta['resp_frame']
            # _wait already verified this answer for the current RID. The
            # permissive mode without a PSK never gets extra write rights.
            self.verified_reply = self.frame if PSK else None

    def restore(self):
        if self.frame is None:
            return False
        if clip_seq() != self.seq or get_text() != self.frame:
            return False
        return host_clipboard.restore_snapshot(self.snapshot, self.seq)


_CLIPBOARD_RETRY_HINT = (
    '本次请求未发送。请用户复制纯文本后回复「可以继续」（建议从终端或纯文本编辑器复制）。'
    '等用户确认后再重试。'
)


def _lite_clipboard_refusal(detail):
    return {'frame_written': False, 'detail': str(detail), 'hint': _CLIPBOARD_RETRY_HINT}


# ------------------------------------------------------------------ framing
def _sign(tag, rid, extra, b64):
    """32 hex chars of HMAC-SHA256 over "tag|id|extra|b64" ('' = refused)"""
    return wire.sign(PSK, tag, rid, extra, b64)


def _build_req(rid, b64, timeout_s):
    return wire.build_req(PSK, rid, b64, timeout_s)


def _parse_res(cur, rid):
    return wire.parse_res(cur, rid, PSK)


MAX_TIMEOUT_S = 600


def clamp_timeout(value, default=30):
    """-> float seconds, or None when the value is unusable.

    Negative / NaN / non-numeric / absurdly large timeouts are refused instead
    of being handed to the wire (a request timeout travels inside the frame).
    """
    if value is None:
        value = default
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v or v <= 0:            # NaN or non-positive
        return None
    return min(v, float(MAX_TIMEOUT_S))


def _wait(rid, timeout, poll):
    """-> (ok, data|err, frame_read, seq_read)

    The first two seconds poll fast (50 ms): the answer typically arrives
    within a second, and a 200 ms poll wasted up to that much per call.  After
    that we fall back to the caller's interval so a long timeout stays cheap.
    """
    started = time.time()
    deadline = started + timeout
    while time.time() < deadline:
        fast = (time.time() - started) < 2.0
        seq = clip_seq()
        cur = get_text()
        if cur is None:
            time.sleep(poll)
            continue                      # same seq may still be syncing
        stripped = cur.rstrip(_WS)
        if stripped == '#PI#bye#':
            return False, 'E_AGENT_GONE', cur, seq
        data = _parse_res(cur, rid)
        if data is not None:
            # A late copy doesn't undo a valid answer, but it does mean we
            # cannot establish ownership of the clipboard slot we just read.
            response_seq = seq if clip_seq() == seq else None
            return True, data, cur, response_seq
        time.sleep(min(poll, 0.05) if fast else poll)
    return False, 'E_TIMEOUT', None, None


def _call(rid, payload, timeout=30, poll=0.2, clipboard=None):
    """one round trip -> (ok, data_or_err, meta)

    ok is False for every failure path (clipboard busy, no answer in time,
    agent gone); data then holds the error string, never the last good body.
    meta carries the frames/sequence numbers that prove which clipboard slot
    we owned, so the caller can restore conditionally inside the lock.
    """
    t = clamp_timeout(timeout)
    if t is None:
        return False, 'E_TIMEOUT_RANGE', {}
    if payload in ('PING', 'STOP', 'PI_HELLO'):
        b64 = payload
    else:
        b64 = base64.b64encode(payload.encode('utf-8')).decode('ascii')
    frame = _build_req(rid, b64, max(1, t - 2))
    wrote_seq = None
    meta = {}
    if _MAC_FOCUS_LITE:
        try:
            if clipboard is None:
                clipboard = _LiteClipboard()
            if clip_seq() != clipboard.seq:
                raise OSError('clipboard changed before focus hand-off')
        except Exception as exc:
            return False, 'E_MAC_FOCUS_LITE_CLIPBOARD_UNSAFE', _lite_clipboard_refusal(exc)
        ok, data, meta = _call_lite(rid, frame, t, poll, write=clipboard.write)
        if ok:
            clipboard.observe_response(meta)
        return ok, data, meta
    for _ in range(4):
        if _MAC_FOCUS_SYNC:
            from mac_focus_sync import FocusSyncError, send_frame
            try:
                written = send_frame(frame, set_text)
            except FocusSyncError as exc:
                # Never retry the write here: activation may have failed AFTER
                # the frame was written/forwarded. The caller preserves the
                # existing unknown-outcome rule for non-idempotent payloads.
                return False, exc.code, {
                    'req_frame': frame, 'wrote_seq': None,
                    'frame_written': exc.frame_written, 'sync_stage': exc.stage,
                    'detail': exc.detail, 'recovery_error': exc.recovery_error,
                }
        else:
            written = set_text(frame)
        if written:
            wrote_seq = clip_seq()
            break
        time.sleep(0.25)
    else:
        return False, 'E_CLIPBOARD_BUSY', {'req_frame': frame, 'wrote_seq': None}
    ok, data, resp_frame, resp_seq = _wait(rid, t, poll)
    meta = {'req_frame': frame, 'wrote_seq': wrote_seq,
            'resp_frame': resp_frame, 'resp_seq': resp_seq}
    if not ok:
        return False, data, meta
    return True, data.decode('utf-8', 'replace'), meta


def _call_lite(rid, frame, timeout, poll, *, write):
    """One delivery through the accessory hand-off (see mac_focus_lite).

    Exactly one write attempt: a retry costs another focus flip, and a failed
    activation may already have forwarded the frame, so the caller's
    unknown-outcome rule applies unchanged.
    """
    from mac_focus_lite import FocusLiteError, begin_frame, mark_finished
    try:
        # Nothing remembered and the client already in front: give the focus
        # back to the terminal that drives us rather than leaving the client.
        session = begin_frame(frame, write,
                              fallback_name=os.environ.get('TERM_PROGRAM'))
    except FocusLiteError as exc:
        return False, exc.code, {
            'req_frame': frame, 'wrote_seq': None,
            'frame_written': exc.frame_written, 'sync_stage': exc.stage,
            'detail': exc.detail,
        }
    ok = False
    wrote_seq = resp_frame = resp_seq = None
    transport_detail = None
    try:
        wrote_seq = clip_seq()
        ok, data, resp_frame, resp_seq = _wait(rid, timeout, poll)
    except Exception as exc:
        data = 'E_MAC_FOCUS_LITE_TRANSPORT'
        transport_detail = str(exc)
    finally:
        try:
            restored = session.finish() or {}
        except Exception as exc:
            restored = {'detail': str(exc)}
        # Settle after response waiting, not when the focus is handed back.
        mark_finished(ok=ok)
    meta = {'req_frame': frame, 'wrote_seq': wrote_seq,
            'resp_frame': resp_frame, 'resp_seq': resp_seq,
            'frame_written': True,
            'focus_restored': bool(restored.get('restored')),
            'focus_restore_detail': restored.get('detail')}
    if transport_detail is not None:
        meta['detail'] = transport_detail
    if not ok:
        return False, data, meta
    return True, data.decode('utf-8', 'replace'), meta


def _clear_own_frame(meta):
    """Empty the clipboard when it still holds the exact frame we wrote/read.

    A '#PI#res#' frame is not user content; leaving it behind makes the next
    paste garbage.  Three conditions must all hold: we know a clipboard
    sequence number from this call, the slot still carries that sequence, and
    the text is byte-identical to one of our own frames.  Any user copy changes
    both the sequence and the bytes, so nothing of the user's is removed.
    """
    try:
        seqs = _seqs(meta)
        if not seqs:
            return False                      # no ownership evidence: do nothing
        ours = {t.rstrip(_WS) for t in (meta.get('req_frame'),
                                        meta.get('resp_frame')) if t}
        if not ours:
            return False
        if clip_seq() not in seqs:
            return False
        cur = get_text()
        if cur is None or cur.rstrip(_WS) not in ours:
            return False
        if clip_seq() not in seqs:             # narrow the check/write window
            return False
        return bool(set_text(''))
    except Exception:
        return False


def _seqs(meta, extra=None):
    s = set(x for x in (meta.get('wrote_seq'), meta.get('resp_seq')) if x is not None)
    if extra:
        s |= set(x for x in extra if x is not None)
    return s


RAW_VERBS = ('PING', 'STOP')     # protocol answers, no envelope by design

# ------------------------------------------------------- request binding
# Every request that can have a side effect carries the identity of the peer it
# was composed for, taken from the cached hello.  It travels as a one-line
# prefix inside the *payload* (the HMAC frame shell is unchanged), so the guest
# can refuse a mismatch before it runs anything.  No extra round trip.
META_TAG = 'PI_META '
UNBOUND_VERBS = ('PING', 'PI_HELLO')   # handshake + liveness only


def expected_identity():
    """identity the next request is bound to, or None when hello was never run"""
    inst = _INSTANCE['id']
    if not inst:
        return None
    hs = _HELLO['data'] or {}
    rec = {'v': 2, 'inst': inst}
    for k in ('host', 'user'):
        if hs.get(k):
            rec[k] = hs[k]
    return rec


def bind_request(payload):
    """-> (payload as sent, meta|None).  Pure: no I/O, no extra round trip.

    A session without a cached hello sends the payload unbound; a v4 guest
    refuses every side-effecting unbound request (E_PEER_UNBOUND), so nothing
    can be written to an unverified peer.  allow_legacy callers (the explicit
    legacy-bootstrap upgrade path) are the one documented exception.
    """
    if not isinstance(payload, str):
        return payload, None
    if payload.strip() in UNBOUND_VERBS:
        return payload, None
    meta = expected_identity()
    if meta is None:
        return payload, None
    try:
        blob = base64.b64encode(json.dumps(meta, sort_keys=True,
                                           separators=(',', ':')).encode('utf-8')).decode('ascii')
    except (TypeError, ValueError):
        return payload, None
    return META_TAG + blob + '\n' + payload, meta


def run_ex(script, timeout=30, retries=1, keep_clipboard=False, poll=0.2,
           allow_legacy=False, idempotent=False):
    """Execute, reassemble slices, report completeness and failure class.

    allow_legacy=True is the *explicit* opt-in for talking to a pre-v4 agent
    that never sends a structured envelope.  Without it an answer that carries
    no envelope is refused (fail closed) instead of being trusted blindly.

    Retrying is opt-in: arbitrary scripts are assumed to have side effects, so
    only protocol reads and explicit idempotent=True calls are replayed.
    """
    if not valid_key(PSK):
        return Result(False, '', False, 'E_PSK_REQUIRED', status='denied')
    t = clamp_timeout(timeout)
    if t is None:
        return Result(False, '', False, 'E_TIMEOUT_RANGE', status='comm_error')
    if not _LOCAL.acquire(timeout=40):
        return Result(False, '', False, 'E_LOCK_TIMEOUT', status='comm_error')
    try:
        return _run_locked(script, t, retries, keep_clipboard, poll,
                           allow_legacy, idempotent)
    finally:
        _LOCAL.release()


_INSTANCE = {'id': None}


def expected_instance():
    return _INSTANCE['id']


def _check_instance(env, allow_reset=False):
    """Every structured answer must name the guest instance it came from."""
    if env is None:
        return False, 'E_NO_ENVELOPE'
    inst = env.get('inst')
    if not inst or not isinstance(inst, str):
        return False, 'E_NO_INSTANCE'
    want = _INSTANCE['id']
    if want and inst != want and not allow_reset:
        return False, 'E_INSTANCE_CHANGED'
    return True, None


def _slice_fail(parts, env, off, code, **extra):
    detail = {'off': off, **extra}
    if env is not None:
        detail['env'] = env
    return Result(False, ''.join(parts), False, code, detail, status='truncated')


def _fetch_slices(rid, total, cap, head, timeout, poll, env, clipboard=None):
    """Pull the rest of a truncated body.

    Every slice answer is validated structurally (envelope ok, epoch == rid,
    echo of off/len, total, no overshoot).  A failure is returned as its own
    structured Result - never concatenated into the body text, so a script that
    happens to print 'E_SLICE...' can never be mistaken for a transport error.
    """
    parts = [head]
    off = _u16len(head)
    limit = min(total, cap)
    while off < limit:
        sid = '%08x' % random.getrandbits(32)
        want = min(MAX_CHUNK, limit - off)
        payload = 'PI_SLICE %s %d %d' % (rid, off, want)
        if clipboard is None:
            ok2, chunk, meta2 = _call(sid, payload, timeout, poll)
        else:
            ok2, chunk, meta2 = _call(sid, payload, timeout, poll, clipboard=clipboard)
        if not ok2:
            return _slice_fail(parts, env, off, 'E_SLICE_COMM:%s' % (chunk,))
        body2, env2 = None, None
        try:
            body2, env2 = wire.split_envelope(chunk)
        except wire.EnvelopeError as exc:
            return _slice_fail(parts, env, off, 'E_SLICE_ENVELOPE:%s' % exc)
        if env2 is None:
            return _slice_fail(parts, env, off, 'E_SLICE_NO_ENVELOPE')
        iok, ierr = _check_instance(env2)
        if not iok:
            return _slice_fail(parts, env, off, 'E_SLICE_%s' % ierr)
        if not env2.get('ok', True):
            return _slice_fail(parts, env, off, str(env2.get('err') or 'E_SLICE_GUEST'))
        m2 = env2.get('meta') or {}
        if str(m2.get('epoch')) != rid:
            return _slice_fail(parts, env, off, 'E_SLICE_EPOCH', got=m2.get('epoch'))
        try:
            got_off, got_len = int(m2.get('off')), int(m2.get('len'))
        except (TypeError, ValueError):
            return _slice_fail(parts, env, off, 'E_SLICE_META')
        if got_off != off:
            return _slice_fail(parts, env, off, 'E_SLICE_OFFSET', got=got_off)
        chunk = wire.clamp_tail(body2 or '')
        n = _u16len(chunk)
        if n == 0:
            return _slice_fail(parts, env, off, 'E_SLICE_STALL')
        if n > want or n > got_len:
            return _slice_fail(parts, env, off, 'E_SLICE_OVERSHOOT', got=n, want=want)
        if off + n > limit:
            return _slice_fail(parts, env, off, 'E_SLICE_PAST_END', got=n)
        if m2.get('total') is not None:
            try:
                if int(m2['total']) != int(total):
                    return _slice_fail(parts, env, off, 'E_SLICE_TOTAL', got=m2['total'])
            except (TypeError, ValueError):
                return _slice_fail(parts, env, off, 'E_SLICE_TOTAL_MALFORMED')
        parts.append(chunk)
        off += n
    return parts, off


def _run_locked(script, timeout, retries, keep_clipboard, poll, allow_legacy=False,
                idempotent=False):
    if not _acquire_lock():
        return Result(False, '', False, 'E_LOCK_TIMEOUT', status='comm_error')
    rid = '%08x' % random.getrandbits(32)
    side_effect = wire.has_side_effect(script)
    retryable = idempotent or not side_effect
    original = None
    meta = {}
    owned = None
    clipboard = None
    try:
        if _MAC_FOCUS_LITE:
            try:
                clipboard = _LiteClipboard()
            except Exception as exc:
                return Result(False, '', False, 'E_MAC_FOCUS_LITE_CLIPBOARD_UNSAFE',
                              _lite_clipboard_refusal(exc), status='comm_error')
        elif not keep_clipboard:
            cand = get_text()
            if cand and not _is_proto_frame(cand):
                original = cand

        # The lite path produces one focus flip per delivery; a retry would
        # cost another flip and could replay a frame the guest already ran.
        # Protocol reads (PING/PI_HELLO) are the one exception: they have no
        # side effect, and the first delivery after an idle spell sometimes
        # never reaches the guest.
        lite_read = _MAC_FOCUS_LITE and not side_effect
        if _MAC_FOCUS_LITE:
            attempts = 2 if lite_read else 1
        else:
            attempts = (max(1, int(retries)) + 1) if retryable else 1
        data = None
        err = 'E_TIMEOUT'
        bound, _bind_meta = bind_request(script)
        for attempt in range(attempts):
            # Give protocol reads a short first wait. A retry may have a different
            # wire timeout, so it must not reuse the guest's deduplication key.
            per_try = min(timeout, 2.0) if lite_read and attempt == 0 else timeout
            if lite_read and attempt > 0:
                previous_id = int(rid, 16)
                next_id = random.getrandbits(32)
                if next_id == previous_id:
                    next_id = (previous_id + 1) & 0xffffffff
                rid = '%08x' % next_id
            if clipboard is None:
                ok, data, meta = _call(rid, bound, per_try, poll)
            else:
                ok, data, meta = _call(rid, bound, per_try, poll, clipboard=clipboard)
            if ok:
                err = None
                break
            err = data
            owned = meta.get('req_frame')
            if data.startswith(('E_MAC_FOCUS_SYNC_', 'E_MAC_FOCUS_LITE_')):
                if not meta.get('frame_written'):
                    break                # local refusal before send; don't steal focus again
            if _MAC_FOCUS_LITE and side_effect and meta.get('frame_written'):
                # An unsigned goodbye or a local error doesn't establish execution outcome.
                return Result(False, '', False, 'E_UNKNOWN_SIDE_EFFECT',
                              dict(meta, attempts=attempt + 1, reason=data),
                              status='unknown')
            if data in ('E_CLIPBOARD_BUSY', 'E_AGENT_GONE', 'E_TIMEOUT_RANGE'):
                break                    # retrying will not help
            if not retryable:
                # the request may have been executed; replaying it could
                # double the side effect, so report the unknown outcome
                return Result(False, '', False, 'E_UNKNOWN_SIDE_EFFECT',
                              dict(meta, attempts=attempt + 1, reason=data),
                              status='unknown')
            # Lite already waits in the shared pacing/backoff slot before sending.
            if not _MAC_FOCUS_LITE and attempt + 1 < attempts:
                time.sleep(0.3)
        if err:
            return Result(False, '', False, err, meta, status='comm_error')

        body = data
        env = None
        try:
            body, env = wire.split_envelope(data)
        except wire.EnvelopeError as exc:
            return Result(False, '', False, 'E_ENVELOPE:%s' % exc, meta, status='comm_error')
        is_protocol = isinstance(script, str) and script.strip() in RAW_VERBS
        if env is None and not (allow_legacy or is_protocol):
            # pre-v4 agent: no instance binding, no ok flag, no total.  Never
            # silently trusted; the caller has to opt in explicitly.
            return Result(False, body, False, 'E_NO_ENVELOPE', meta, status='comm_error')
        iok, ierr = _check_instance(env, allow_reset=(script.strip() == 'PI_HELLO'))
        if env is not None and not iok:
            return Result(False, '', False, ierr, {'env': env}, status='denied')
        if env is not None and not env.get('ok', True):
            emeta = env.get('meta') or {}
            if isinstance(emeta, dict) and emeta.get('outcome') == 'unknown':
                # the guest ran a worker whose result file never appeared: the
                # effect may have landed, so it is unknown - never a definite
                # failure and never replayed (retries are already 0 here).
                return Result(False, body, False, env.get('err') or 'E_EXEC',
                              {'env': env}, status='unknown')
            return Result(False, body, True, env.get('err') or 'E_EXEC', {'env': env},
                          status='exec_error')
        if env is not None and env.get('total') is not None:
            try:
                env_total = int(env['total'])
            except (TypeError, ValueError):
                return Result(False, '', False, 'E_ENV_TOTAL', {'env': env},
                              status='comm_error')
            if env_total < 0:
                return Result(False, '', False, 'E_ENV_TOTAL', {'env': env},
                              status='comm_error')
        else:
            env_total = None

        m = wire.parse_marker(body)
        if not m:
            if env_total is not None and _u16len(body) < env_total:
                return Result(False, body, False, 'E_SILENT_LOSS', {'env': env},
                              status='truncated')
            return Result(True, body, True, None, {'env': env}, status='ok')

        # truncated head: pull the rest in slices bound to this request id
        head = body[:m['start']]
        total, cap = m['total'], m['cap']
        if m['returned'] != _u16len(head):
            return Result(False, head, False, 'E_HEAD_LEN',
                          {'env': env, 'returned': m['returned']}, status='truncated')
        if env_total is not None and env_total != total:
            return Result(False, head, False, 'E_TOTAL_MISMATCH',
                          {'env': env, 'marker_total': total}, status='truncated')
        if total < 0 or cap < 0 or cap > wire.MAX_KEEP or total > wire.MAX_TOTAL:
            return Result(False, head, False, 'E_TOTAL_RANGE',
                          {'total': total, 'cap': cap}, status='truncated')
        got = _fetch_slices(rid, total, cap, head, timeout, poll, env, clipboard=clipboard)
        if isinstance(got, Result):
            return got
        parts, off = got
        text = ''.join(parts)
        complete, capped = wire.completeness(total, cap, _u16len(text))
        if capped:
            return Result(False, text, False, 'E_TRUNCATED_BY_GUEST',
                          {'total': total, 'cap': cap, 'env': env}, status='truncated')
        if not complete:
            return Result(False, text, False, 'E_SLICE_INCOMPLETE@%d' % off,
                          {'total': total, 'off': off, 'env': env}, status='truncated')
        if env_total is not None and _u16len(text) < env_total:
            return Result(False, text, False, 'E_SILENT_LOSS', {'env': env},
                          status='truncated')
        return Result(True, text, True, None, {'env': env}, status='ok')
    finally:
        try:
            if not keep_clipboard:
                if clipboard is not None:
                    try:
                        clipboard.restore()
                    except Exception:
                        pass  # best effort; a clipboard error must not replace the RPC result
                elif not _MAC_FOCUS_LITE:
                    restored = _restore(original, meta.get('resp_frame') or owned, _seqs(meta))
                    if not restored and original is None:
                        _clear_own_frame(meta)
        finally:
            _release_lock()


def run(script, timeout=30, retries=1, keep_clipboard=False, poll=0.2,
        allow_legacy=False, idempotent=False):
    r = run_ex(script, timeout, retries, keep_clipboard, poll, allow_legacy, idempotent)
    if r.status in ('comm_error', 'denied', 'unknown', 'exec_error'):
        return False, r.err or r.text
    if r.status == 'truncated':
        return True, r.text + '\n...[PI:INCOMPLETE %s]' % r.err
    return True, r.text


# ------------------------------------------------------------- read batching
# Several small read-only queries normally cost one focus flip each, because
# every host->guest delivery needs an inactive->active edge on the client.
# read_many() puts them in ONE script, so one delivery covers the whole group.
# The clipboard has a single slot: results are therefore merged into one answer
# instead of being written back one by one (a second write would race the first
# read).  Batching is a latency optimisation, not a permission: the caller
# asserts that every item is read-only.
BATCH_MAX_ITEMS = 32
BATCH_MAX_UNITS = 30000
# A per-batch token keeps a script's own output from forging item boundaries.
_ITEM_MARK = '#PI:ITEM:%s:%d:'
_ITEM_ERROR = 'E_ITEM_ERR: '
_ITEM_STATUS_OK = '#PI:ITEM:OK#'
_ITEM_STATUS_ERR = '#PI:ITEM:ERR#'
_ITEM_PREFIX = '#PI:ITEM:'


class BatchResult(object):
    """Per-item text plus the transport outcome of the whole batch."""

    __slots__ = ('ok', 'items', 'err', 'status', 'meta', 'raw')

    def __init__(self, ok, items, err=None, status=None, meta=None, raw=''):
        self.ok = bool(ok)
        self.items = items or []
        self.err = err
        self.raw = raw
        self.meta = meta or {}
        self.status = status or ('ok' if ok else 'exec_error')

    def get(self, name):
        for item in self.items:
            if item['name'] == name:
                return item
        return None

    def text(self, name, default=''):
        item = self.get(name)
        return item['text'] if item and item['ok'] else default

    def as_dict(self):
        return {i['name']: (i['text'] if i['ok'] else None) for i in self.items}

    def __repr__(self):
        return 'BatchResult(ok=%r, status=%r, items=%d, err=%r)' % (
            self.ok, self.status, len(self.items), self.err)


def _item_markers(token, index):
    base = _ITEM_MARK % (token, index)
    return base + 'BEGIN#', base + 'END#'


def build_batch_script(items, token='00000000'):
    """Compose one script that runs each item in order between markers.

    Each item travels base64-encoded and is rebuilt with [scriptblock]::Create,
    so an unbalanced brace, a here-string or a quote in a script can never break
    the wrapper's own syntax.
    """
    parts = ["$ErrorActionPreference = 'Continue'"]
    for i, (_name, script) in enumerate(items):
        begin, end = _item_markers(token, i)
        payload = base64.b64encode(script.encode('utf-8')).decode('ascii')
        parts.append("'%s'" % begin)
        parts.append('try {')
        parts.append("$__pi_sb = [scriptblock]::Create([Text.Encoding]::UTF8"
                     ".GetString([Convert]::FromBase64String('%s')))" % payload)
        parts.append('$__pi_err0 = $Error.Count')
        parts.append('$__pi_out = & $__pi_sb 2>&1 | Out-String -Width 65536')
        parts.append('$__pi_out')
        parts.append('if (($Error.Count - $__pi_err0) -gt 0 -or -not $?) '
                     '{ \"%s\" } else { \"%s\" }'
                     % (_ITEM_STATUS_ERR, _ITEM_STATUS_OK))
        parts.append('} catch {')
        parts.append("'E_ITEM_ERR: ' + $_.Exception.Message")
        parts.append('}')
        parts.append("'%s'" % end)
    return '\n'.join(parts)


def _parse_batch(items, body, token='00000000'):
    out = []
    for i, (name, _script) in enumerate(items):
        begin, end = _item_markers(token, i)
        start = body.find(begin)
        stop = body.find(end, start + 1) if start >= 0 else -1
        if start < 0 or stop < 0:
            # never claim success for an item whose output did not arrive
            out.append({'name': name, 'ok': False, 'text': '',
                        'err': 'E_ITEM_MISSING' if body.find(begin) >= 0
                        else 'E_ITEM_TRUNCATED'})
            continue
        text = body[start + len(begin):stop].strip('\r\n')
        status = None
        lines = text.splitlines()
        if lines and lines[-1].strip() in (_ITEM_STATUS_OK, _ITEM_STATUS_ERR):
            status = lines[-1].strip()
            text = '\n'.join(lines[:-1]).strip('\r\n')
        if text.startswith(_ITEM_ERROR):
            # the wrapper's own catch block: the item never reported a status
            out.append({'name': name, 'ok': False, 'text': text, 'err': text})
        elif status is None:
            # no status line at all: output arrived but execution is unknown
            out.append({'name': name, 'ok': False, 'text': text,
                        'err': 'E_ITEM_NO_STATUS'})
        elif status == _ITEM_STATUS_ERR:
            out.append({'name': name, 'ok': False, 'text': text,
                        'err': 'E_ITEM_ERROR_RECORDED'})
        else:
            out.append({'name': name, 'ok': True, 'text': text, 'err': None})
    return out


def read_many(items, timeout=30, poll=0.2):
    """Run several read-only scripts in one delivery (one focus flip).

    items: iterable of (name, script); names must be unique.
    The caller asserts every script is read-only and free of side effects -
    this function cannot verify that, and a mutating script here would break
    the channel's "never replay a side effect" rule.
    """
    items = [(str(n), str(s)) for n, s in items]
    if not items:
        return BatchResult(False, [], 'E_BATCH_EMPTY', status='comm_error')
    if len(items) > BATCH_MAX_ITEMS:
        return BatchResult(False, [], 'E_BATCH_TOO_MANY', status='comm_error')
    names = [n for n, _ in items]
    if len(set(names)) != len(names):
        return BatchResult(False, [], 'E_BATCH_DUP_NAME', status='comm_error')
    if sum(_u16len(s) for _n, s in items) > BATCH_MAX_UNITS:
        return BatchResult(False, [], 'E_BATCH_TOO_LARGE', status='comm_error')
    if any(re.search(r'(?im)^\s*exit\b', s) for _n, s in items):
        # `exit` would end the guest runspace instead of being item output
        return BatchResult(False, [], 'E_BATCH_EXIT_IN_SCRIPT', status='comm_error')
    if any(_ITEM_PREFIX in s for _n, s in items):
        # a script that prints our marker prefix could forge item boundaries
        return BatchResult(False, [], 'E_BATCH_MARKER_IN_SCRIPT',
                           status='comm_error')
    def attempt():
        nonce = '%08x' % random.getrandbits(32)
        return nonce, run_ex(build_batch_script(items, nonce), timeout=timeout,
                             retries=0, poll=poll)

    token, r = attempt()
    if not r.ok and (r.err or '').startswith(('E_PEER_UNBOUND', 'E_INSTANCE_CHANGED')):
        # The guest refused *before* executing anything, so one handshake and
        # one resend is safe.  This is the usual "fresh CLI process" case.
        if hello(force=True)[0]:
            token, r = attempt()
    elif not r.ok and r.status in ('unknown', 'comm_error'):
        # Rebinding and transport retry share a single resend budget. A local
        # refusal (e.g. lock timeout) isn't a reason to contend again.
        sent = r.meta.get('frame_written')
        if sent is None:
            sent = r.meta.get('wrote_seq') is not None
        if sent and r.meta.get('reason', r.err) != 'E_AGENT_GONE':
            token, r = attempt()
    parsed = _parse_batch(items, r.text or '', token)
    every = bool(r.ok and r.complete) and all(i['ok'] for i in parsed)
    if r.ok and r.complete:
        status = 'ok' if every else 'exec_error'
    else:
        status = r.status
    err = None if every else (r.err or 'E_ITEM_FAILED')
    return BatchResult(every, parsed, err, status=status, meta=r.meta,
                       raw=r.text or '')


# ------------------------------------------------------------- handshake
_HELLO = {'at': 0.0, 'data': None}


def _verify_peer(hs, expect):
    _, problems = wire.verify_hello(hs, expect)
    if _PEER_PIN and isinstance(hs, dict):
        host, user, build_hash = _PEER_PIN
        if hs.get('host') != host:
            problems.append('pinned host mismatch')
        if hs.get('user') != user:
            problems.append('pinned user mismatch')
        if str(hs.get('build_hash', '')).lower() != build_hash:
            problems.append('pinned build_hash mismatch')
        if hs.get('psk') != 'on':
            problems.append('pinned peer must have PSK enabled')
    return not problems, problems


def hello(force=False, timeout=20, max_age=300, expect=None):
    """Cached handshake.  Verifies proto/build/instance/host/user/caps.

    Old v3 agents have no PI_HELLO verb: the payload is executed as PowerShell,
    comes back as a script error, and this function fails closed.  Call it once
    per session (cached), not before every small call.
    """
    if not force and _HELLO['data'] and (time.time() - _HELLO['at']) < max_age:
        hs = _HELLO['data']
        ok, problems = _verify_peer(hs, expect)
        return (hs, []) if ok else (None, problems)
    r = run_ex('PI_HELLO', timeout=timeout)
    if not r.ok:
        detail = r.meta.get('reason', r.err)
        return None, ['E_NO_HELLO:%s' % (detail,)]
    body = r.text.strip()
    try:
        hs = json.loads(body)
    except ValueError:
        return None, ['E_NO_HELLO:not json (old agent?)']
    ok, problems = _verify_peer(hs, expect)
    if not ok:
        return None, problems
    env_inst = ((r.meta or {}).get('env') or {}).get('inst')
    if env_inst and env_inst != hs.get('instance'):
        return None, ['E_INSTANCE_ENVELOPE_MISMATCH']
    _INSTANCE['id'] = hs.get('instance')
    _HELLO['data'], _HELLO['at'] = hs, time.time()
    return hs, []


def identity(timeout=20, expect=None, force=False):
    hs, problems = hello(timeout=timeout, expect=expect, force=force)
    if not hs:
        return None, problems
    return wire.identity_of(hs), []


def reset_hello():
    _HELLO['data'], _HELLO['at'] = None, 0.0
    _INSTANCE['id'] = None


def _timed_ping(timeout):
    started = time.monotonic()
    result = run_ex('PING', timeout=timeout)
    ok = result.ok and result.text.strip() == 'PONG'
    return ok, round(time.monotonic() - started, 2), result


def ping(timeout=10):
    ok, elapsed, _ = _timed_ping(timeout)
    return ok, elapsed


# ------------------------------------------------------------ foreground
def front_grant(ticket, timeout=20):
    """Ask the guest to accept a takeover ticket (no focus yet).

    The ticket must already carry a real user approval record obtained *before*
    this call; grant only records that the caller says it has one.  The guest
    binds the ticket to its own instance/host/user and its own monotonic clock.
    """
    ident, problems = identity(timeout=timeout)
    if not ident:
        return Result(False, '', False, 'E_HELLO:%s' % ';'.join(problems), status='denied')
    wire_ticket = _ticket_wire(ticket)
    if wire_ticket is None:
        return Result(False, '', False, 'E_TICKET_REQUIRED', status='denied')
    if ident.get('instance') != wire_ticket.get('instance'):
        return Result(False, '', False, 'E_INSTANCE_CHANGED', status='denied')
    payload = 'FRONT#grant#%s' % base64.b64encode(
        json.dumps(wire_ticket).encode('utf-8')).decode('ascii')
    return run_ex(payload, timeout=timeout, retries=0)


def front_focus(ticket, timeout=20):
    wire_ticket = _ticket_wire(ticket)
    if wire_ticket is None:
        return Result(False, '', False, 'E_TICKET_REQUIRED', status='denied')
    payload = 'FRONT#focus#%s' % base64.b64encode(
        json.dumps(wire_ticket).encode('utf-8')).decode('ascii')
    return run_ex(payload, timeout=timeout, retries=0)


def front_release(ticket_id, timeout=15):
    return run_ex('RELEASE#%s' % ticket_id, timeout=timeout, retries=0)


# ----------------------------------------------------------------- input
ENTER_VK = 0x0D


def _hwnd_value(hwnd):
    if hwnd is None:
        return None
    try:
        v = int(hwnd, 0) if isinstance(hwnd, str) else int(hwnd)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _target_fields(hwnd, pid, proc_start):
    """Explicit target identity or None.  There is no 'current window' default."""
    h = _hwnd_value(hwnd)
    if h is None:
        return None, 'E_NO_HWND'
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return None, 'E_NO_PID'
    if p <= 0:
        return None, 'E_NO_PID'
    ps = str(proc_start).strip() if proc_start is not None else ''
    if not ps or not ps.isdigit():
        return None, 'E_NO_PROC_START'
    return {'hwnd': h, 'pid': p, 'proc_start': ps}, None


def _ticket_ops(ticket):
    if ticket is None:
        return []
    if isinstance(ticket, dict):
        ops = ticket.get('ops')
    else:
        ops = getattr(ticket, 'ops', None)
    return [str(o) for o in ops] if isinstance(ops, (list, tuple)) else []


def _ticket_id(ticket):
    """the guest-visible ticket reference.  One field name: 'id'.

    Accepts the wire dict *and* a takeover.Ticket object: the registry hands
    back an object, and treating only dicts as tickets silently produced a
    coop request with no ticket at all.
    """
    if ticket is None:
        return None
    if isinstance(ticket, dict):
        tid = ticket.get('id') or ticket.get('ticket')
    else:
        tid = getattr(ticket, 'id', None)
    return str(tid) if tid else None


def _ticket_wire(ticket):
    """the dict the guest re-checks (approval text stays host side)"""
    if ticket is None:
        return None
    if isinstance(ticket, dict):
        return ticket
    wire_fn = getattr(ticket, 'wire', None)
    if callable(wire_fn):
        return wire_fn()
    return {k: getattr(ticket, k) for k in
            ('id', 'hwnd', 'pid', 'proc_start', 'ops', 'issued', 'ttl_s',
             'instance', 'host', 'user') if hasattr(ticket, k)}


def ticket_ref(ticket):
    """-> {id} or None.  The target itself is sent separately, so a request
    can never smuggle a different window than the ticket was granted for."""
    tid = _ticket_id(ticket)
    return {'id': tid} if tid else None


def input_job(kind, hwnd=None, pid=None, proc_start=None, ticket=None,
              retention_ms=None, **fields):
    """Build the JSON object an input verb sends (one contract for both sides).

    Always: explicit target identity (hwnd+pid+process-start), a mode, and the
    ticket reference under `id`.  Never a title, never 'current window'.
    """
    tgt, err = _target_fields(hwnd, pid, proc_start)
    if not tgt:
        return None, err
    job = {'hwnd': tgt['hwnd'], 'pid': tgt['pid'],
           'proc_start': tgt['proc_start'],
           'mode': 'takeover' if _ticket_id(ticket) else 'coop'}
    ref = ticket_ref(ticket)
    if ref:
        job['id'] = ref['id']
    if retention_ms is not None:
        try:
            job['retention_ms'] = int(retention_ms)
        except (TypeError, ValueError, OverflowError):
            return None, 'E_BAD_RETENTION'
    job.update(fields)
    return job, None


def paste_job(hwnd=None, pid=None, proc_start=None, text=None, ticket=None,
              retention_ms=None):
    """the exact dict rpc.paste sends; tests feed this JSON to the real guest"""
    return input_job('paste', hwnd, pid, proc_start, ticket,
                     retention_ms=retention_ms, text=text)


def key_job(vk, hwnd=None, pid=None, proc_start=None, scan=None,
            ticket=None, submit=False):
    try:
        vk = int(vk)
    except (TypeError, ValueError):
        return None, 'E_BAD_VK'
    if vk <= 0 or vk > 0xFF:
        return None, 'E_BAD_VK'
    sc = scan if scan is not None else SCAN_CODES.get(vk, 0)
    is_enter = vk in (ENTER_VK, 0x0A)
    return input_job('key', hwnd, pid, proc_start, ticket, vk=vk,
                     scan=int(sc), submit=bool(submit and is_enter))


def _encode(verb, job):
    body = json.dumps(job, sort_keys=True)
    return '%s#%s' % (verb, base64.b64encode(body.encode('utf-8')).decode('ascii'))


def paste(text, hwnd=None, timeout=25, pid=None, proc_start=None, ticket=None,
          retention_ms=None):
    """Type <text> in the guest by clipboard paste, then report the outcome.

    Default mode is *cooperative*: the guest only types when the target is
    already the foreground window (checked before the clipboard is touched);
    it never steals focus.  Passing a takeover `ticket` (issued by
    takeover.Registry after the caller obtained real user approval) selects
    takeover mode, where the guest validates the ticket's bound hwnd/pid/
    process-start and may focus the window.

    Returns (ok, status); status is 'injected_unverified' on success.  There is
    no generic completion proof for an async paste, so nothing here submits.
    """
    if text is None or text == '':
        return False, 'E_EMPTY_TEXT'          # no clipboard touch at all
    if retention_ms is not None:
        # validate before the job is built: an unusable value must be a plain
        # False answer, never an exception and never a silent default
        try:
            retention_ms = max(0, min(int(retention_ms), 2000))
        except (TypeError, ValueError, OverflowError):
            return False, 'E_BAD_RETENTION'
    job, err = paste_job(hwnd, pid, proc_start, text, ticket, retention_ms)
    if job is None:
        return False, 'E_PASTE_' + err
    r = run_ex(_encode('PASTE', job), timeout=timeout, retries=0,
               keep_clipboard=True)
    if not r.ok:
        return False, r.err or r.status
    env = (r.meta or {}).get('env') or {}
    meta = env.get('meta') or {}
    if not meta.get('injected'):
        return False, 'E_NOT_INJECTED:%s' % (r.text.strip()[:120] or 'no events')
    return True, 'injected_unverified'


SCAN_CODES = {0x0D: 0x1C, 0x09: 0x0F, 0x1B: 0x01, 0x20: 0x39, 0x25: 0x4B,
              0x26: 0x48, 0x27: 0x4D, 0x28: 0x50, 0x08: 0x0E, 0x2E: 0x53}


def key(vk, scan=None, timeout=20, hwnd=None, pid=None, proc_start=None,
        ticket=None, submit=False):
    """Press a single key in the guest.

    Requires an explicit window identity (hwnd + pid + process start); there is
    no fallback to the current foreground window.  Enter (VK 0x0D) is refused
    unless the caller asks for a submit *and* holds a ticket that was granted
    with the separate 'submit_key' op - a paste/focus ticket never carries it.
    """
    tgt, err = _target_fields(hwnd, pid, proc_start)
    if not tgt:
        return False, 'E_KEY_' + err
    try:
        vk = int(vk)
    except (TypeError, ValueError):
        return False, 'E_BAD_VK'
    if vk <= 0 or vk > 0xFF:
        return False, 'E_BAD_VK'
    is_enter = vk in (ENTER_VK, 0x0A)   # Enter / LF: submit-like
    if is_enter:
        if not submit:
            return False, 'E_SUBMIT_NOT_CONFIRMED'
        if 'submit_key' not in _ticket_ops(ticket):
            return False, 'E_SUBMIT_NOT_GRANTED'
    job, jerr = key_job(vk, hwnd, pid, proc_start, scan, ticket, submit)
    if job is None:
        return False, 'E_KEY_' + jerr
    r = run_ex(_encode('KEY', job), timeout=timeout, retries=0,
               keep_clipboard=True)
    if not r.ok:
        return False, r.err or r.status
    env = (r.meta or {}).get('env') or {}
    if not (env.get('meta') or {}).get('injected'):
        return False, 'E_NOT_INJECTED:%s' % (r.text.strip()[:120] or 'no events')
    return True, 'injected_unverified'


def run_worker(code, timeout=60, mode='mta', ticket=None, op=None,
               hwnd=None, pid=None, proc_start=None):
    """Run <code> in a one-shot killable child process (WORKER# verb).

    mode 'mta' (default) is required for UIA/COM work: a PS5 child defaults to
    STA, which cannot be used for the automation calls we make.  When a ticket
    is supplied it is validated guest-side (parent loop) before the child is
    spawned, so a UIA write needs either a ticket scope or an already-focused
    target window.

    The full target identity travels with the request - hwnd, pid AND the
    process start time - because a recycled pid would otherwise look identical
    to the window the ticket was granted for.
    """
    t = clamp_timeout(timeout)
    if t is None or t <= 0:
        return Result(False, '', False, 'E_TIMEOUT_RANGE', status='comm_error')
    body = {'code': code, 'timeout': int(t)}
    if mode:
        body['mode'] = str(mode)
    tid = _ticket_id(ticket)
    if tid:
        job, err = _target_fields(hwnd, pid, proc_start)
        if job is None:
            return Result(False, '', False, 'E_WORKER_' + err, status='denied')
        body['auth'] = {'id': tid, 'op': op,
                        'want_hwnd': job['hwnd'], 'want_pid': job['pid'],
                        'want_proc_start': job['proc_start']}
    payload = 'WORKER#%s' % base64.b64encode(
        json.dumps(body, sort_keys=True).encode('utf-8')).decode('ascii')
    r = run_ex(payload, timeout=t + 20, retries=0)
    # Host-side defence in depth: the guest must not be able to report success
    # for a child that was killed or exited non-zero.
    meta = ((r.meta or {}).get('env') or {}).get('meta') or {}
    if r.ok:
        if meta.get('killed'):
            return Result(False, r.text, False, 'E_WORKER_KILLED', {'env': r.meta.get('env')},
                          status='exec_error')
        code = meta.get('exit')
        if code is not None:
            try:
                code = int(code)
            except (TypeError, ValueError):
                code = -1
            if code != 0:
                return Result(False, r.text, False, 'E_WORKER_EXIT %d' % code,
                              {'env': r.meta.get('env')}, status='exec_error')
    return r


def stop(timeout=10):
    if not valid_key(PSK):
        return False, 'E_PSK_REQUIRED'
    if not _LOCAL.acquire(timeout=15):
        return False, 'E_LOCK_TIMEOUT'
    try:
        return _stop_locked(timeout)
    finally:
        _LOCAL.release()


def _stop_locked(timeout):
    if not _acquire_lock(5):
        return False, 'E_LOCK_TIMEOUT'
    try:
        # STOP is bound like every other side effect: the request names the
        # instance it wants stopped, so a restarted agent is never killed by a
        # stale host that still holds the old identity.
        bound, _meta = bind_request('STOP')
        ok, data, meta = _call('%08x' % random.getrandbits(32), bound, timeout)
        if data == 'E_AGENT_GONE':
            return True, 'OK'          # agent already gone: that is the goal
        return (True, 'OK') if (ok and data == 'OK') else (False, data)
    finally:
        _release_lock()


SCREENSHOT_PS = r'''
$bmp=$null; $thumb=$null; $g=$null; $ms=$null; $ep=$null
try {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
    $bmp = New-Object System.Drawing.Bitmap($b.Width, $b.Height, [System.Drawing.Imaging.PixelFormat]::Format24bppRgb)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size)
    $g.Dispose(); $g = $null
    $tw = [Math]::Min(1600, $b.Width)
    $th = [int][Math]::Round($b.Height * ($tw / [double]$b.Width))
    $thumb = New-Object System.Drawing.Bitmap($tw, $th, [System.Drawing.Imaging.PixelFormat]::Format24bppRgb)
    $g = [System.Drawing.Graphics]::FromImage($thumb)
    $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBilinear
    $g.DrawImage($bmp, 0, 0, $tw, $th)
    $g.Dispose(); $g = $null
    $codec = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq 'image/jpeg' } | Select-Object -First 1
    $ep = New-Object System.Drawing.Imaging.EncoderParameters(1)
    $ep.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality, [long]65)
    $ms = New-Object System.IO.MemoryStream
    $thumb.Save($ms, $codec, $ep)
    'IMG_B64:' + [Convert]::ToBase64String($ms.ToArray())
} finally {
    if ($g) { $g.Dispose() }; if ($ep) { $ep.Dispose() }; if ($ms) { $ms.Dispose() }
    if ($thumb) { $thumb.Dispose() }; if ($bmp) { $bmp.Dispose() }
}
'''


def screenshot(path, timeout=40):
    r = run_ex(SCREENSHOT_PS, timeout=timeout)
    if not r.ok:
        return False, r.err
    if not r.complete:
        return False, 'refused: incomplete transfer (%s)' % r.err
    out = r.text.strip()
    if not out.startswith('IMG_B64:'):
        return False, 'screenshot failed: %s' % out[:200]
    blob = base64.b64decode(out[8:])
    with open(path, 'wb') as fh:
        fh.write(blob)
    return True, len(blob)


if __name__ == '__main__':
    try:
        sys.argv = [sys.argv[0]] + _configure_cli(sys.argv[1:])
    except ValueError as exc:
        raise SystemExit(str(exc))
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'info'
    if cmd == 'info':
        print('host      :', sys.platform)
        print('mac sync  :', 'legacy hide+activate' if _MAC_FOCUS_SYNC
              else ('lite accessory hand-off' if _MAC_FOCUS_LITE else 'off'))
        print('lock      :', LOCK_PATH or 'Windows named mutex')
        print('psk       :', 'on' if PSK else 'off')
        print('proto     :', PROTO)
    elif cmd == 'ping':
        ok, elapsed, result = _timed_ping(10)
        print('PING ok=%s rtt=%.2fs' % (ok, elapsed))
        if result.meta.get('hint'):
            print(result.meta['hint'])
    elif cmd == 'hello':
        hs, problems = hello(force=True)
        print('hello ok' if hs else 'hello FAILED', problems)
        if 'E_NO_HELLO:E_MAC_FOCUS_LITE_CLIPBOARD_UNSAFE' in problems:
            print(_CLIPBOARD_RETRY_HINT)
        print(json.dumps(hs, indent=2, ensure_ascii=False) if hs else '')
    elif cmd == 'key':
        print('KEY ->', key(int(sys.argv[2], 0), None, hwnd=sys.argv[3] if len(sys.argv) > 3 else None))
    elif cmd == 'paste':
        print('PASTE ->', paste(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None))
    elif cmd == 'stop':
        print('STOP ->', stop())
    elif cmd == 'shot':
        print('screenshot ->', screenshot(sys.argv[2] if len(sys.argv) > 2 else 'guest_shot.jpg'))
    else:
        r = run_ex(sys.argv[1], timeout=float(sys.argv[2]) if len(sys.argv) > 2 else 30)
        print('ok=%s complete=%s status=%s err=%s' % (r.ok, r.complete, r.status, r.err))
        if r.meta.get('hint'):
            print(r.meta['hint'])
        print(r.text)
