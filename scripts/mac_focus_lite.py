"""Lightweight macOS focus hand-off for the clipboard RPC channel (opt-in).

Why this exists: the client's Qt 6.8 clipboard layer only notices an external
clipboard change when the app becomes active (`qcocoaclipboard.mm`:
`applicationStateChanged(ApplicationActive)` -> `QMacPasteboard::sync()` ->
`emitChanged`).  One host->guest delivery therefore needs one inactive->active
edge on the client, and that is the only thing this module produces.

What it does *not* do: no hide, no minimize, no keystroke/mouse injection, no
settings change, no client modification.  A windowless AppKit *accessory*
helper process borrows the focus for a few hundred milliseconds, the caller
writes the frame, the helper activates the client, and the user's frontmost app
is put back afterwards -- but only when that is still safe.

Contract (mirrors `mac_focus_sync.send_frame`):
  * the caller must already hold the RPC clipboard lock;
  * exactly one write, never retried here;
  * a failure reports whether the frame may already have been written;
  * restoring focus is best effort and never raises.

Import has no side effects.  `--helper` is the child-process entry point.
"""
import ctypes
import json
import math
import os
import select
import stat
import subprocess
import sys
import threading
import time

BUNDLE_ID = 'com.chinatelecom.clouddesktop-qml'

_ACCESSORY = 1                 # NSApplicationActivationPolicyAccessory
_IGNORE_OTHER_APPS = 2         # NSApplicationActivateIgnoringOtherApps
_HID_STATE = 1                 # kCGEventSourceStateHIDSystemState
_ANY_INPUT = 0xFFFFFFFF        # kCGAnyInputEventType

DEFAULT_MIN_IDLE = 0.0         # opted-in hand-offs ignore input before borrowing focus
DEFAULT_WAIT_IDLE = 8.0        # give up waiting for the user to pause
DEFAULT_FOCUS_TIMEOUT = 3.0    # per focus transition
RESTORE_IDLE_WAIT = 2.0
RESTORE_IPC_TIMEOUT = RESTORE_IDLE_WAIT + DEFAULT_FOCUS_TIMEOUT + 1.0
# Two deliveries closer together than this were observed to hang the guest
# handshake (轻量焦点同步研究.md).  It is a sample parameter, not a protocol
# requirement; callers can lower it, but the default stays conservative.
MIN_DELIVERY_GAP = 1.2
# Longest we keep the user's focus while waiting for an answer; the answer
# itself comes back on the free guest->host direction, so this can be short.
MAX_FOREGROUND_HOLD = 3.0
# The guest fetches the frame ~0.1 s after activation (median 0.097 s, p90
# 0.151 s), while the answer only arrives ~0.7 s later on the free guest->host
# direction.  Handing the focus back early therefore costs nothing as long as
# we keep waiting for the answer.  PI_FOCUS_RELEASE=0 disables it.
FAST_RELEASE_SECONDS = 0.35
FAST_RELEASE_MAX_CHARS = 12000      # big frames may take longer to be fetched
# The client only notices the change when it becomes active, and the pasteboard
# write has to be visible to it by then.  A few tens of milliseconds between
# the write and the activation makes the first delivery after an idle spell
# reliable; PI_FOCUS_SETTLE=0 disables the wait.
WRITE_SETTLE_SECONDS = 0.05


def write_settle_seconds():
    raw = os.environ.get('PI_FOCUS_SETTLE')
    if raw is None:
        return WRITE_SETTLE_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return WRITE_SETTLE_SECONDS


def fast_release_seconds():
    raw = os.environ.get('PI_FOCUS_RELEASE')
    if raw is None:
        return FAST_RELEASE_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return FAST_RELEASE_SECONDS



# Remember the last real user app, so a client left in front by an earlier run
# does not stay in front forever.  Only pid + bundle + timestamp are stored.
STATE_PATH = os.path.expanduser('~/Library/Caches/pi-focus-lite.json')
REMEMBER_MAX_AGE = 1800.0      # a remembered app older than this is not trusted
LEFT_FRONT_WINDOW = 600.0      # "we stranded the client in front" stays valid this long
PACE_PATH = os.path.expanduser('~/Library/Caches/pi-focus-lite.pace')


class FocusLiteError(RuntimeError):
    def __init__(self, stage, frame_written=False, detail=''):
        self.stage = stage
        # True also covers "the writer raised, so a write may have happened".
        self.frame_written = bool(frame_written)
        self.detail = detail
        self.code = 'E_MAC_FOCUS_LITE_' + stage.upper()
        super().__init__(self.code)


def host_idle_seconds():
    """Seconds since the last HID input event.  Read-only, no permission."""
    lib = ctypes.CDLL('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
    lib.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_uint32,
                                                           ctypes.c_uint32]
    lib.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
    return float(lib.CGEventSourceSecondsSinceLastEventType(_HID_STATE, _ANY_INPUT))


# Client policy, not a macOS performance limit. Keep the previous stop point as a warning.
WARN_DISABLED_KEYBOARD_TAPS = 64
MAX_DISABLED_KEYBOARD_TAPS = 128


def _warn_keyboard_taps(count):
    if count >= WARN_DISABLED_KEYBOARD_TAPS:
        print(f'天翼客户端已禁用的键盘监听数为 {count}，达到 {MAX_DISABLED_KEYBOARD_TAPS} 时停止投递。',
              file=sys.stderr)


class _TapInfo(ctypes.Structure):
    # CGEventTypes.h: CGEventTapInformation, including native alignment.
    _fields_ = [('tap_id', ctypes.c_uint32), ('point', ctypes.c_uint32),
                ('options', ctypes.c_uint32), ('mask', ctypes.c_uint64),
                ('owner', ctypes.c_int32), ('target', ctypes.c_int32),
                ('enabled', ctypes.c_bool), ('latency', ctypes.c_float * 3)]


def _disabled_keyboard_taps(pid):
    """Inspect metadata only, never install an event tap or read key events."""
    lib = ctypes.CDLL('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
    query = lib.CGGetEventTapList
    query.argtypes = [ctypes.c_uint32, ctypes.POINTER(_TapInfo),
                      ctypes.POINTER(ctypes.c_uint32)]
    query.restype = ctypes.c_int32
    count = ctypes.c_uint32()
    if query(0, None, ctypes.byref(count)):
        raise OSError('cannot count event taps')
    # Allow for taps appearing between the size query and the snapshot.
    taps = (_TapInfo * (count.value + 16))()
    if query(len(taps), taps, ctypes.byref(count)) or count.value >= len(taps):
        raise OSError('incomplete event tap list')
    return sum(1 for tap in taps[:count.value]
               if tap.owner == pid and not tap.enabled and tap.point == 1
               and tap.options == 0 and tap.mask == 0x1c00)


# --------------------------------------------------------------------- parent
class Session(object):
    """A helper that has been armed (and possibly already wrote the frame)."""

    def __init__(self, proc, info):
        self._proc = proc
        self._info = info or {}
        self._lock = threading.Lock()
        self._result = None
        self._timers = []
        self._closed = False
        self.written = bool(self._info.get('written'))
        self.target_pid = self._info.get('target_pid')
        self.previous = self._info.get('previous') or {}

    def _talk(self, payload, timeout):
        with self._lock:
            return self._talk_locked(payload, timeout)

    def _talk_locked(self, payload, timeout):
        if self._closed or self._proc.poll() is not None:
            return None
        try:
            self._proc.stdin.write(json.dumps(payload) + '\n')
            self._proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError):
            return None
        ready, _, _ = select.select([self._proc.stdout], [], [], timeout)
        if not ready:
            return None
        line = self._proc.stdout.readline()
        if not line:
            return None
        try:
            return json.loads(line)
        except ValueError:
            return None

    def schedule_finish(self, seconds):
        with self._lock:
            if self._closed:
                return
            timer = threading.Timer(seconds, self.finish)
            timer.daemon = True
            self._timers.append(timer)
            timer.start()

    def _reap(self):
        for stream in (self._proc.stdin, self._proc.stdout):
            try:
                stream.close()
            except (OSError, ValueError):
                pass
        for action in (None, 'terminate', 'kill'):
            try:
                if action:
                    getattr(self._proc, action)()
                self._proc.wait(timeout=2)
                return
            except (OSError, subprocess.TimeoutExpired):
                continue

    def _close(self, op, timeout):
        # Serialize early release, watchdog and caller through completed cleanup.
        with self._lock:
            if self._closed:
                return self._result
            self._result = {'ok': False, 'stage': 'timeout'}
            try:
                reply = self._talk_locked({'op': op}, timeout)
                if isinstance(reply, dict):
                    self._result = reply
            except (OSError, ValueError):
                self._result = {'ok': False, 'stage': 'ipc'}
            finally:
                self._closed = True
                for timer in self._timers:
                    timer.cancel()
                self._timers.clear()
                self._reap()
            return self._result

    def finish(self, timeout=RESTORE_IPC_TIMEOUT):
        return self._close('restore', timeout)

    def abort(self, timeout=RESTORE_IPC_TIMEOUT):
        return self._close('abort', timeout)


def _spawn_helper():
    """Start one helper process (stderr kept for diagnostics on failure)."""
    cmd = [sys.executable, '-B', os.path.abspath(__file__), '--helper']
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, bufsize=1)


def begin_frame(frame, write, bundle_id=BUNDLE_ID, min_idle=DEFAULT_MIN_IDLE,
                wait_idle=DEFAULT_WAIT_IDLE, focus_timeout=DEFAULT_FOCUS_TIMEOUT,
                fallback_name=None, max_hold=MAX_FOREGROUND_HOLD,
                release_after=None):
    """Borrow the focus, write exactly one frame, hand the focus to the client.

    Returns a `Session`; the caller must call `session.finish()` once the answer
    arrived (or the request timed out) so the user gets the focus back.

    Raises `FocusLiteError` with `frame_written` telling whether a write may
    have happened.  Never retries the write itself.
    """
    if sys.platform != 'darwin':
        raise FocusLiteError('platform')
    if not isinstance(frame, str) or not frame.startswith('#PI#req#'):
        raise FocusLiteError('frame')

    pace()
    try:
        proc = _spawn_helper()
    except OSError as exc:
        mark_finished(ok=None)
        raise FocusLiteError('spawn', detail=str(exc))

    session = Session(proc, {'written': False})

    try:
        return _deliver(session, frame, write, bundle_id, min_idle, wait_idle,
                        focus_timeout, fallback_name, max_hold, release_after)
    except BaseException as exc:
        session.abort()
        mark_finished(ok=False if session.written else None)
        if isinstance(exc, FocusLiteError) or not isinstance(exc, Exception):
            raise
        raise FocusLiteError('ipc', frame_written=session.written, detail=str(exc)) from exc


def _deliver(session, frame, write, bundle_id, min_idle, wait_idle,
             focus_timeout, fallback_name, max_hold, release_after):
    reply = session._talk({'op': 'arm', 'bundle_id': bundle_id,
                           'min_idle': float(min_idle),
                           'wait_idle': float(wait_idle),
                           'focus_timeout': float(focus_timeout),
                           'fallback_name': fallback_name or ''},
                          timeout=wait_idle + focus_timeout + 5)
    if not reply or not reply.get('ok'):
        stage = (reply or {}).get('stage') or 'arm'
        raise FocusLiteError(stage, frame_written=False,
                             detail=(reply or {}).get('detail', 'helper did not arm'))

    _warn_keyboard_taps(reply.get('disabled_taps', 0))
    session.target_pid = reply.get('target_pid')
    session.previous = reply.get('previous') or {}

    session.written = True  # an interrupted writer may have delivered the frame
    try:
        written = bool(write(frame))
    except Exception as exc:
        raise FocusLiteError('write', frame_written=True, detail=str(exc))
    if not written:
        session.written = False
        raise FocusLiteError('write', frame_written=False,
                             detail='clipboard write refused')

    settle = write_settle_seconds()
    if settle:
        time.sleep(settle)
    # Never hold the user's foreground while an unresponsive guest answers.
    if max_hold:
        session.schedule_finish(max(0.5, float(max_hold)))
    reply = session._talk({'op': 'activate'}, timeout=focus_timeout + 3)
    if not reply or not reply.get('ok'):
        # The frame is already in the pasteboard: it may have been forwarded,
        # so this is *not* "nothing happened".
        stage = (reply or {}).get('stage') or 'activate'
        raise FocusLiteError(stage, frame_written=True,
                             detail=(reply or {}).get('detail', 'client did not activate'))
    session._info['activated'] = True
    if release_after is None:
        release_after = fast_release_seconds()
    if release_after and len(frame) <= FAST_RELEASE_MAX_CHARS:
        # Give the focus back as soon as the guest has plausibly fetched the
        # frame; the caller keeps waiting for the answer.
        session.schedule_finish(max(0.05, float(release_after)))
    return session


IN_FLIGHT_MAX = 20.0          # a delivery older than this is not waited for
MAX_BACKOFF_SECONDS = 10.0    # ceiling for the failure backoff


def _pace_open():
    flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(PACE_PATH, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise OSError('unsafe pacing state file')
    except BaseException:
        os.close(fd)
        raise
    return fd


def _pace_read(fd):
    os.lseek(fd, 0, 0)
    raw = os.read(fd, 160).decode('ascii', 'replace').split()
    start = end = 0.0
    pid = 0
    failures = 0
    if raw:
        try:
            start = float(raw[0])
        except ValueError:
            start = 0.0
    if len(raw) > 1:
        try:
            end = float(raw[1])
        except ValueError:
            end = 0.0
    if len(raw) > 2:
        try:
            pid = int(raw[2])
        except ValueError:
            pid = 0
    if len(raw) > 3:
        try:
            failures = int(raw[3])
        except ValueError:
            failures = 0
    return start, end, pid, min(4, max(0, failures))


def _pid_alive(pid):
    if not 0 < pid < 2 ** 31:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _pace_write(fd, start, end, pid=0, failures=0):
    os.lseek(fd, 0, 0)
    os.ftruncate(fd, 0)
    os.write(fd, ('%.3f %.3f %d %d' % (start, end, pid, failures)).encode('ascii'))
    os.fsync(fd)


def delivery_gap():
    """Configured gap between deliveries; PI_FOCUS_GAP overrides for tests."""
    raw = os.environ.get('PI_FOCUS_GAP')
    if raw is None:
        return MIN_DELIVERY_GAP
    try:
        gap = float(raw)
    except ValueError:
        return MIN_DELIVERY_GAP
    if not math.isfinite(gap):
        return MIN_DELIVERY_GAP
    return min(MAX_BACKOFF_SECONDS, max(0.0, gap))


def pace(min_gap=None):
    """Claim the channel, after the previous delivery has settled.

    Two rules, both learned the hard way: deliveries are serialized (a second
    one while the first is still unanswered makes the guest miss the frame),
    and the gap is measured from the *end* of the previous delivery, not from
    its start.  The state lives in a small file because every `python3 rpc.py`
    is a separate process.  Returns the seconds waited.
    """
    if min_gap is None:
        min_gap = delivery_gap()
    if not min_gap:
        return 0.0
    try:
        fd = _pace_open()
    except OSError:
        return 0.0
    waited = 0.0
    try:
        import fcntl
        deadline = time.monotonic() + IN_FLIGHT_MAX + MAX_BACKOFF_SECONDS
        while True:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                now = time.time()
                start, end, owner, failures = _pace_read(fd)
                # an in-flight claim only counts while its owner is alive, so a
                # crashed process cannot block the channel for long
                if (end == 0.0 and start > 0 and 0 <= now - start < IN_FLIGHT_MAX
                        and _pid_alive(owner)):
                    busy = True
                    left = 0.0
                else:
                    busy = False
                    base = end or start
                    # No trusted answer: slow down regardless of the cause.
                    gap = min(float(min_gap) * (2 ** min(failures, 3)), MAX_BACKOFF_SECONDS)
                    # Ignore invalid timestamps (including a backward wall-clock jump).
                    left = base + gap - now if 0 < base <= now + 0.001 else 0.0
                    if left <= 0.0:
                        _pace_write(fd, now, 0.0, os.getpid(), failures)   # claim
                        return waited
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
            if time.monotonic() >= deadline:
                return waited
            nap = 0.05 if busy else min(left, 0.25)
            time.sleep(nap)
            waited += nap
    except OSError:
        return waited  # the RPC lock still serializes cooperating callers
    finally:
        os.close(fd)


def mark_finished(ok=True):
    """Record that the delivery is over; failures raise the next gap.

    `ok=False` increases the gap after a possible send without a trusted reply.
    `ok=True` resets it after a trusted reply. `ok=None` releases the claim
    without changing the failure count when the request was not sent.
    """
    try:
        fd = _pace_open()
    except OSError:
        return False
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX)
        start, _end, _owner, failures = _pace_read(fd)
        if ok is True:
            failures = 0
        elif ok is False:
            failures = min(failures + 1, 4)
        _pace_write(fd, start or time.time(), time.time(), os.getpid(), failures)
        return True
    except OSError:
        return False
    finally:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def pick_previous(snapshot, target_pid, remembered, left_front_at=None,
                  left_front_window=LEFT_FRONT_WINDOW):
    """Decide which app should get the focus back after this delivery.

    If the client is in front there are two very different situations:
      * the user is working in the cloud desktop right now -> keep them there;
      * an earlier run of ours failed to give the focus back -> use the
        remembered user app instead of leaving them stranded.
    Only `left_front_at` (written when our own restore failed) can tell them
    apart, so without that mark we never move the focus.
    """
    if snapshot and snapshot.get('pid') == target_pid:
        if not left_front_at:
            return {}
        if time.time() - float(left_front_at) > float(left_front_window):
            return {}
        if remembered and remembered.get('pid') and remembered.get('pid') != target_pid:
            return dict(remembered)
        return {}
    return dict(snapshot or {})


def load_remembered():
    """Last non-client frontmost app we saw, or {} when unusable."""
    empty = {'pid': 0, 'bundle': None, 'at': 0.0, 'left_front_at': 0.0}
    try:
        with open(STATE_PATH, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return empty
        pid = int(data.get('pid') or 0)
    except (OSError, ValueError, TypeError):
        return empty
    if pid < 0:
        pid = 0
    bundle = data.get('bundle')
    try:
        at = float(data.get('at') or 0)
    except (TypeError, ValueError):
        at = 0.0
    try:
        left = float(data.get('left_front_at') or 0)
    except (TypeError, ValueError):
        left = 0.0
    return {'pid': pid, 'bundle': bundle if isinstance(bundle, str) else None,
            'at': at, 'left_front_at': left}


def _state_update(**fields):
    """Read-modify-write the small state file atomically; never raises."""
    current = load_remembered()
    current.update({k: v for k, v in fields.items() if v is not None})
    return _write_state(current)


def mark_left_front():
    """Remember that our own restore failed and the client stayed in front."""
    return _state_update(left_front_at=time.time())


def clear_left_front():
    return _state_update(left_front_at=0.0)


def save_remembered(identity):
    """Persist pid+bundle of a user app; never raises."""
    if not identity or not identity.get('pid'):
        return False
    return _state_update(pid=int(identity['pid']),
                         bundle=identity.get('bundle'),
                         at=time.time())


def _write_state(payload):
    folder = os.path.dirname(STATE_PATH)
    tmp = None
    try:
        if folder:
            os.makedirs(folder, exist_ok=True)
        import tempfile
        fd, tmp = tempfile.mkstemp(prefix='pi-focus-lite.', dir=folder or None)
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(payload, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, STATE_PATH)
        tmp = None
        return True
    except (OSError, ValueError, TypeError):
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# --------------------------------------------------------------------- helper
class _AppKit(object):
    """Minimal typed objc_msgSend bridge (Apple Silicon ABI needs signatures)."""

    def __init__(self):
        self._appkit = ctypes.CDLL('/System/Library/Frameworks/AppKit.framework/AppKit')
        self._objc = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
        self._objc.objc_getClass.argtypes = [ctypes.c_char_p]
        self._objc.objc_getClass.restype = ctypes.c_void_p
        self._objc.sel_registerName.argtypes = [ctypes.c_char_p]
        self._objc.sel_registerName.restype = ctypes.c_void_p
        self._address = ctypes.cast(self._objc.objc_msgSend, ctypes.c_void_p).value
        self._methods = {}

    def cls(self, name):
        value = self._objc.objc_getClass(name.encode('ascii'))
        if not value:
            raise RuntimeError('Objective-C class unavailable: ' + name)
        return value

    def send(self, obj, selector, result=ctypes.c_void_p, args=(), values=()):
        key = (selector, result, args)
        if key not in self._methods:
            fn = ctypes.CFUNCTYPE(result, ctypes.c_void_p, ctypes.c_void_p,
                                  *args)(self._address)
            sel = self._objc.sel_registerName(selector.encode('ascii'))
            self._methods[key] = (fn, sel)
        fn, sel = self._methods[key]
        return fn(obj, sel, *values)

    def pool(self):
        return self.send(self.send(self.cls('NSAutoreleasePool'), 'alloc'), 'init')

    def drain(self, pool):
        self.send(pool, 'drain', result=None)

    def string(self, text):
        data = text.encode('utf-8')
        return self.send(self.cls('NSString'), 'stringWithBytes:length:encoding:',
                         args=(ctypes.c_char_p, ctypes.c_ulong, ctypes.c_ulong),
                         values=(data, len(data), 4))      # NSUTF8StringEncoding

    def text(self, nsstring):
        if not nsstring:
            return None
        raw = self.send(nsstring, 'UTF8String', result=ctypes.c_char_p)
        return raw.decode('utf-8', 'replace') if raw else None


class _Focus(object):
    def __init__(self):
        self._retained = []
        self.k = _AppKit()
        self.app = self.k.send(self.k.cls('NSApplication'), 'sharedApplication')
        # accessory: no Dock icon, no menu bar, no window
        self.policy_ok = bool(self.k.send(
            self.app, 'setActivationPolicy:', result=ctypes.c_byte,
            args=(ctypes.c_long,), values=(_ACCESSORY,)))
        self.workspace = self.k.send(self.k.cls('NSWorkspace'), 'sharedWorkspace')

    # -- queries -----------------------------------------------------------
    def frontmost_pid(self):
        pool = self.k.pool()
        try:
            app = self.k.send(self.workspace, 'frontmostApplication')
            if not app:
                return None
            return int(self.k.send(app, 'processIdentifier', result=ctypes.c_int))
        finally:
            self.k.drain(pool)

    def frontmost_identity(self):
        pool = self.k.pool()
        try:
            app = self.k.send(self.workspace, 'frontmostApplication')
            if not app:
                return {}
            pid = int(self.k.send(app, 'processIdentifier', result=ctypes.c_int))
            name = self.k.text(self.k.send(app, 'bundleIdentifier'))
            return {'pid': pid, 'bundle': name}
        finally:
            self.k.drain(pool)

    def app_for_bundle(self, bundle_id):
        """First running app with that bundle id, retained across the pool.

        The NSArray returned by AppKit is autoreleased: it must be consumed
        (and its element retained) inside the same pool, never returned.
        """
        pool = self.k.pool()
        try:
            array = self.k.send(
                self.k.cls('NSRunningApplication'),
                'runningApplicationsWithBundleIdentifier:',
                args=(ctypes.c_void_p,), values=(self.k.string(bundle_id),))
            if not array:
                return None
            if not int(self.k.send(array, 'count', result=ctypes.c_ulong)):
                return None
            return self.keep(self.k.send(array, 'objectAtIndex:',
                                         args=(ctypes.c_ulong,), values=(0,)))
        finally:
            self.k.drain(pool)

    def keep(self, obj):
        """Retain across an autorelease pool boundary (helper is short-lived)."""
        if obj:
            self.k.send(obj, 'retain')
            self._retained.append(obj)
        return obj

    def release_apps(self):
        while self._retained:
            self.k.send(self._retained.pop(), 'release', result=None)

    def first_app_for_bundle(self, bundle_id):
        return self.app_for_bundle(bundle_id)

    def regular_apps(self):
        """Running apps with a normal Dock presence, retained across the pool."""
        pool = self.k.pool()
        try:
            array = self.k.send(self.workspace, 'runningApplications')
            if not array:
                return []
            count = int(self.k.send(array, 'count', result=ctypes.c_ulong))
            out = []
            for i in range(count):
                app = self.keep(self.k.send(array, 'objectAtIndex:',
                                            args=(ctypes.c_ulong,), values=(i,)))
                policy = int(self.k.send(app, 'activationPolicy', result=ctypes.c_long))
                if app and policy == 0:          # NSApplicationActivationPolicyRegular
                    out.append(app)
            return out
        finally:
            self.k.drain(pool)

    def app_by_name(self, name, exclude_pid=None):
        if not name:
            return None
        wanted = str(name).strip().lower()
        for app in self.regular_apps():
            if exclude_pid is not None and self.pid_of(app) == int(exclude_pid):
                continue
            pool = self.k.pool()
            try:
                label = self.k.text(self.k.send(app, 'localizedName'))
            finally:
                self.k.drain(pool)
            if label and label.strip().lower() == wanted:
                return app
        return None

    def app_for_pid(self, pid):
        pool = self.k.pool()
        try:
            return self.keep(self.k.send(
                self.k.cls('NSRunningApplication'),
                'runningApplicationWithProcessIdentifier:',
                args=(ctypes.c_int,), values=(int(pid),)))
        finally:
            self.k.drain(pool)

    def bundle_of(self, app):
        pool = self.k.pool()
        try:
            return self.k.text(self.k.send(app, 'bundleIdentifier'))
        finally:
            self.k.drain(pool)

    def pid_of(self, app):
        return int(self.k.send(app, 'processIdentifier', result=ctypes.c_int)) if app else None

    def is_alive(self, app):
        if not app:
            return False
        return not bool(self.k.send(app, 'isTerminated', result=ctypes.c_byte))

    # -- actions -----------------------------------------------------------
    def activate(self, app):
        return bool(self.k.send(app, 'activateWithOptions:', result=ctypes.c_byte,
                                args=(ctypes.c_ulong,),
                                values=(_IGNORE_OTHER_APPS,)))

    def activate_self(self):
        # NSApplication has no -activateWithOptions: (that is NSRunningApplication)
        # and -activateIgnoringOtherApps: returns void: absence of a crash is the
        # only thing it can tell us, so the frontmost check below decides.
        self.k.send(self.app, 'activateIgnoringOtherApps:', result=None,
                    args=(ctypes.c_byte,), values=(1,))
        return True

    def pump(self, seconds=0.05):
        """Run the main run loop briefly: activation is handled on it."""
        pool = self.k.pool()
        try:
            loop = self.k.send(self.k.cls('NSRunLoop'), 'currentRunLoop')
            when = self.k.send(self.k.cls('NSDate'), 'dateWithTimeIntervalSinceNow:',
                               args=(ctypes.c_double,), values=(seconds,))
            self.k.send(loop, 'runMode:beforeDate:', result=ctypes.c_byte,
                        args=(ctypes.c_void_p, ctypes.c_void_p),
                        values=(self.k.string('kCFRunLoopDefaultMode'), when))
        finally:
            self.k.drain(pool)

    def take_focus(self, timeout):
        self.activate_self()
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.pump()
            if self.frontmost_pid() == os.getpid():
                return True
        return False

    def wait_frontmost(self, pid, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.pump()
            if self.frontmost_pid() == int(pid):
                return True
        return False


def _reply(payload):
    sys.stdout.write(json.dumps(payload) + '\n')
    sys.stdout.flush()


def _helper_loop():
    focus = _Focus()
    me = os.getpid()
    state = {'min_idle': DEFAULT_MIN_IDLE, 'target': None, 'previous': {}, 'helper_pid': me}
    pool = focus.k.pool()
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                _reply({'ok': False, 'stage': 'protocol', 'detail': 'bad json'})
                continue
            op = msg.get('op')

            if op == 'arm':
                state['min_idle'] = float(msg.get('min_idle', DEFAULT_MIN_IDLE))
                timeout = float(msg.get('focus_timeout', DEFAULT_FOCUS_TIMEOUT))
                wait_idle = float(msg.get('wait_idle', DEFAULT_WAIT_IDLE))
                if not focus.policy_ok:
                    _reply({'ok': False, 'stage': 'policy',
                            'detail': 'setActivationPolicy(accessory) refused'})
                    return
                target = focus.first_app_for_bundle(msg.get('bundle_id', BUNDLE_ID))
                if not target:
                    _reply({'ok': False, 'stage': 'arm',
                            'detail': 'client not running'})
                    return
                state['target'] = target
                target_pid = focus.pid_of(target)
                try:
                    disabled = _disabled_keyboard_taps(target_pid)
                except (OSError, AttributeError) as exc:
                    _reply({'ok': False, 'stage': 'tap_query', 'detail': str(exc)})
                    return
                if disabled >= MAX_DISABLED_KEYBOARD_TAPS:
                    _reply({'ok': False, 'stage': 'tap_limit',
                            'detail': 'Client has %d disabled keyboard taps; pause automation' % disabled})
                    return
                # Only callers requesting a quiet period wait for earlier input.
                if state['min_idle'] > 0:
                    deadline = time.time() + wait_idle
                    while host_idle_seconds() < state['min_idle']:
                        if time.time() >= deadline:
                            _reply({'ok': False, 'stage': 'busy_user',
                                    'detail': 'user kept interacting'})
                            return
                        time.sleep(0.1)
                # snapshot only now: the user may have switched apps while we
                # waited for idle
                snapshot = focus.frontmost_identity()
                state_data = load_remembered()
                left_front_at = state_data.get('left_front_at') or 0.0
                remembered = dict(state_data)
                if (not remembered.get('pid')
                        or time.time() - float(remembered.get('at') or 0) > REMEMBER_MAX_AGE
                        or not focus.app_for_pid(remembered.get('pid'))):
                    remembered = {}
                stranded = bool(left_front_at) and (
                    time.time() - float(left_front_at) <= LEFT_FRONT_WINDOW)
                if stranded and host_idle_seconds() < (time.time() - float(left_front_at)):
                    # the user touched something after we stranded the client:
                    # they are working in the cloud desktop, leave them alone
                    stranded = False
                previous = pick_previous(snapshot, target_pid, remembered,
                                         left_front_at if stranded else None)
                if not previous and stranded and msg.get('fallback_name'):
                    app = focus.app_by_name(msg['fallback_name'], exclude_pid=target_pid)
                    if app:
                        previous = {'pid': focus.pid_of(app),
                                    'bundle': focus.bundle_of(app)}
                state['previous'] = previous
                state['client_was_front'] = snapshot.get('pid') == target_pid
                if snapshot and snapshot.get('pid') != target_pid:
                    save_remembered(snapshot)
                    clear_left_front()
                # Baseline before the steal: input during the steal itself
                # means the user is driving, so it must count too.
                state['borrow_at'] = time.time()
                # A background client already has the inactive edge required by Qt.
                front_pid = snapshot.get('pid')
                if not front_pid or front_pid == target_pid:
                    front_pid = me
                state['expected_front'] = front_pid
                if front_pid == me and not focus.take_focus(timeout):
                    _reply({'ok': False, 'stage': 'focus',
                            'detail': 'accessory did not become frontmost'})
                    return
                _reply({'ok': True, 'stage': 'armed', 'self_pid': me,
                        'disabled_taps': disabled, 'target_pid': focus.pid_of(target),
                        'previous': state['previous']})
            elif op == 'activate':
                target = state['target']
                if not target:
                    _reply({'ok': False, 'stage': 'activate', 'detail': 'not armed'})
                    continue
                pid = focus.pid_of(target)
                if (focus.frontmost_pid() != state['expected_front']
                        or time.time() - host_idle_seconds() >= state['borrow_at']):
                    _reply({'ok': False, 'stage': 'interrupted',
                            'detail': 'input or foreground changed before activation'})
                    continue
                focus.activate(target)
                ok = focus.wait_frontmost(pid, DEFAULT_FOCUS_TIMEOUT)
                _reply({'ok': ok, 'stage': 'active', 'target_pid': pid})
            elif op == 'restore':
                _reply(_restore(focus, state))
                return
            elif op == 'abort':
                _reply(_restore(focus, state))
                return
    finally:
        focus.release_apps()
        focus.k.drain(pool)


def _restore(focus, state, idle_wait=RESTORE_IDLE_WAIT):
    """Give the focus back only when nothing contradicts our snapshot."""
    target = state.get('target')
    previous = state.get('previous') or {}
    if not target:
        return {'ok': False, 'stage': 'restore', 'detail': 'nothing to restore',
                'restored': False}
    target_pid = focus.pid_of(target)
    borrowed_pid = focus.frontmost_pid()
    # A user-owned foreground is not a failed restore to retry next time.
    if state.get('client_was_front') and not previous and borrowed_pid == target_pid:
        clear_left_front()
        return {'ok': True, 'stage': 'unchanged', 'restored': True}

    def _decline(detail):
        if borrowed_pid and borrowed_pid == target_pid and focus.frontmost_pid() == target_pid:
            mark_left_front()
        return {'ok': False, 'stage': 'restore', 'detail': detail,
                'restored': False}

    if not borrowed_pid or borrowed_pid not in (target_pid, state.get('helper_pid')):
        # The user already moved on; don't activate anything else.
        return {'ok': False, 'stage': 'restore', 'detail': 'focus moved on',
                'restored': False}
    # A short input burst right after the answer should not leave the client
    # in front forever; a user typing *into the cloud desktop* must be left
    # alone.  But input *since we borrowed the focus* means the user is driving
    # the Mac again: switching apps mid-delivery (Cmd+Tab, a click) is not an
    # invitation to be pulled back to the app they just left.  Idle time alone
    # cannot tell those apart, because 0.6 s after a switch looks idle.
    def _user_was_active():
        # The user touched the Mac while we held the focus: they are driving,
        # so never pull them back. Deliberately no `left_front` mark here - the
        # marker means "we stranded the client", and a later delivery would
        # then yank a user who has since switched *into* the cloud desktop.
        return {'ok': False, 'stage': 'restore', 'restored': False,
                'detail': 'user was active during the hand-off'}

    borrow_at = float(state.get('borrow_at') or 0.0)
    if borrow_at and time.time() - host_idle_seconds() >= borrow_at:
        return _user_was_active()
    deadline = time.time() + max(0.0, float(idle_wait))
    while host_idle_seconds() < state['min_idle']:
        if time.time() >= deadline:
            return _decline('user is typing')
        time.sleep(0.1)
    if borrow_at and time.time() - host_idle_seconds() >= borrow_at:
        # a burst that ended during the wait still counts as user activity
        return _user_was_active()
    if previous.get('pid') == target_pid:
        return _decline('previous app is the client')
    prev_app = focus.app_for_pid(previous.get('pid')) if previous.get('pid') else None
    if not prev_app or int(previous.get('pid')) != focus.pid_of(prev_app):
        return _decline('previous app gone')
    # A pid alone is never proof: without a bundle we cannot tell a reused pid
    # from the app we borrowed the focus from.
    if not previous.get('bundle'):
        return _decline('no reliable identity for the previous app')
    if focus.bundle_of(prev_app) != previous['bundle']:
        return _decline('previous pid was reused')
    # Final check adjacent to the activation: the user may have switched while
    # we were validating the remembered app.
    if focus.frontmost_pid() != borrowed_pid:
        return {'ok': False, 'stage': 'restore', 'detail': 'focus moved on',
                'restored': False}
    if borrow_at and time.time() - host_idle_seconds() >= borrow_at:
        return _user_was_active()
    focus.activate(prev_app)
    ok = focus.wait_frontmost(previous['pid'], DEFAULT_FOCUS_TIMEOUT)
    if ok:
        save_remembered(previous)
        clear_left_front()
    return {'ok': ok, 'stage': 'restored', 'restored': ok,
            'previous': previous}


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--helper':
        _helper_loop()
        raise SystemExit(0)
    # Manual smoke use: `python3 -B mac_focus_lite.py idle` (read-only).
    if len(sys.argv) > 1 and sys.argv[1] == 'idle':
        print('idle_seconds=%.3f' % host_idle_seconds())
        raise SystemExit(0)
    print('usage: python3 -B mac_focus_lite.py {idle|--helper}')
