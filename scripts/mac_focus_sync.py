"""Explicit opt-in workaround for the macOS Ctyun clipboard client.

The observed client only forwards external clipboard changes on reactivation.
Hide -> write one request -> reactivate; no keystrokes, clicks, app launch,
settings changes or computer-use tools. Importing this module does no I/O.
"""
import subprocess
import sys

BUNDLE_ID = 'com.chinatelecom.clouddesktop-qml'

# Visibility changes are asynchronous: observe the requested state, rather
# than trusting set visible/activate to have completed when they return.
_HIDE = '''tell application "System Events"
set p to first application process whose bundle identifier is "com.chinatelecom.clouddesktop-qml"
set visible of p to false
repeat 30 times
if not (visible of p) then return "hidden"
delay 0.05
end repeat
error "hide timeout"
end tell'''

_ACTIVATE = '''tell application "System Events"
set p to first application process whose bundle identifier is "com.chinatelecom.clouddesktop-qml"
end tell
tell application id "com.chinatelecom.clouddesktop-qml" to activate
tell application "System Events"
repeat 30 times
if (frontmost of p) and (visible of p) then return "active"
delay 0.05
end repeat
error "activate timeout"
end tell'''


class FocusSyncError(RuntimeError):
    def __init__(self, stage, frame_written=False, detail='', recovery_error=''):
        self.stage = stage
        # True includes "writer raised, so a write may have happened".
        self.frame_written = bool(frame_written)
        self.detail = detail
        self.recovery_error = recovery_error
        self.code = 'E_MAC_FOCUS_SYNC_' + stage.upper()
        super().__init__(self.code)


def _apple(script, expected):
    result = subprocess.run(['/usr/bin/osascript', '-e', script],
                            capture_output=True, text=True, timeout=5)
    if result.returncode != 0 or result.stdout.strip() != expected:
        raise RuntimeError(result.stderr.strip() or 'application state not confirmed')


def send_frame(frame, write):
    """Send exactly once; report whether failure could follow a clipboard write.

    Caller must already hold the RPC clipboard lock. Always attempt to make
    the client visible again, including after a failed hide/write. Never use
    this for clipboard restoration: restoring a user's text must not steal
    focus or forward that text to the guest unnecessarily.
    """
    if sys.platform != 'darwin':
        raise FocusSyncError('platform')
    if not isinstance(frame, str) or not frame.startswith('#PI#req#'):
        raise FocusSyncError('frame')
    stage = 'hide'
    written = False
    problem = None
    recovery_error = ''
    try:
        _apple(_HIDE, 'hidden')
        stage = 'write'
        written = True  # an exception from the writer cannot prove zero I/O
        written = bool(write(frame))
    except Exception as exc:
        problem = (stage, str(exc))
    try:
        _apple(_ACTIVATE, 'active')
    except Exception as exc:
        if problem is None:
            problem = ('activate', str(exc))
        else:
            recovery_error = str(exc)
    if problem is not None:
        raise FocusSyncError(problem[0], written, problem[1], recovery_error)
    return written
