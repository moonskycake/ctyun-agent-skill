"""Native host clipboard and process lock (Windows/macOS, stdlib only).

Importing this module never reads/writes a clipboard or opens a lock file.
macOS uses NSPasteboard.changeCount, NOT a text hash: copying identical text
must still invalidate clipboard restoration ownership.
"""
import ctypes
import os
import sys
import time


if sys.platform == 'win32':
    from ctypes import wintypes
    MUTEX_NAME = 'Local' + chr(92) + 'pi-clipboard-rpc'
    WAIT_OBJECT_0, WAIT_ABANDONED = 0, 0x80
    LOCK_PATH = None  # Windows uses a kernel mutex, not a lock file

    u32 = ctypes.WinDLL('user32', use_last_error=True)
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    u32.OpenClipboard.argtypes = [wintypes.HWND]
    u32.OpenClipboard.restype = wintypes.BOOL
    u32.EmptyClipboard.restype = wintypes.BOOL
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u32.SetClipboardData.restype = wintypes.HANDLE
    u32.GetClipboardData.argtypes = [wintypes.UINT]
    u32.GetClipboardData.restype = wintypes.HANDLE
    u32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalAlloc.restype = wintypes.HANDLE
    k32.GlobalLock.argtypes = [wintypes.HANDLE]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [wintypes.HANDLE]
    k32.GlobalUnlock.restype = wintypes.BOOL
    k32.GlobalFree.argtypes = [wintypes.HANDLE]
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    k32.ReleaseMutex.restype = wintypes.BOOL


    # ---------------------------------------------------------------- clipboard
    def _open(retries=20):
        for _ in range(retries):
            if u32.OpenClipboard(None):
                return True
            time.sleep(0.05)
        return False


    def clip_seq():
        return u32.GetClipboardSequenceNumber()


    def get_text():
        """text of the clipboard, or None (unreadable / no CF_UNICODETEXT).

        Only CF_UNICODETEXT is ever restored; other formats are left untouched
        instead of being rewritten as text.
        """
        if not _open():
            return None
        try:
            h = u32.GetClipboardData(CF_UNICODETEXT)
            if not h:
                return None
            p = k32.GlobalLock(h)
            try:
                return ctypes.wstring_at(p)
            finally:
                k32.GlobalUnlock(h)
        finally:
            u32.CloseClipboard()


    def set_text(text):
        data = text.encode('utf-16-le') + b'\x00\x00'
        if not _open():
            return False
        try:
            if not u32.EmptyClipboard():
                return False
            h = k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not h:
                return False
            p = k32.GlobalLock(h)
            if not p:
                k32.GlobalFree(h)
                return False
            ctypes.memmove(p, data, len(data))
            k32.GlobalUnlock(h)
            if not u32.SetClipboardData(CF_UNICODETEXT, h):
                k32.GlobalFree(h)
                return False
            return True
        finally:
            u32.CloseClipboard()


    _MUTEX = None


    def _mutex():
        global _MUTEX
        if _MUTEX is None:
            _MUTEX = k32.CreateMutexW(None, False, MUTEX_NAME)
        return _MUTEX


    def _acquire_lock(timeout=30.0):
        """cross-process mutex; abandoned (owner died) is granted to us"""
        h = _mutex()
        if not h:
            return False
        rc = k32.WaitForSingleObject(h, int(timeout * 1000))
        return rc in (WAIT_OBJECT_0, WAIT_ABANDONED)


    def _release_lock():
        h = _MUTEX
        if h:
            try:
                k32.ReleaseMutex(h)
            except Exception:
                pass

    acquire_lock = _acquire_lock
    release_lock = _release_lock


# Representations observed on one macOS clipboard item returned by Ctyun/Qt.
# Never use this list when taking ownership of the user's initial clipboard.
_MAC_UTF8_TEXT = 'public.utf8-plain-text'
_CTYUN_REPLY_TYPES = frozenset((
    _MAC_UTF8_TEXT, 'public.utf16-plain-text', 'com.apple.traditional-mac-plain-text',
    'public.text', 'com.trolltech.anymime.text--plain',
))


# Representations whose *content* we would lose if we only put text back.
# Opaque private types (a clipboard manager's blob) are not in this list: they
# are restored byte for byte from the snapshot like any other type.
_MAC_CONTENT_TYPES = frozenset((
    'public.file-url', 'public.url', 'com.apple.pasteboard.promised-file-url',
    'NSFilenamesPboardType', 'public.rtf', 'public.html', 'public.png',
    'public.tiff', 'public.jpeg', 'public.heic', 'com.compuserve.gif',
    'com.apple.webarchive', 'public.vcard', 'public.calendar-event',
))
_MAC_TEXT_TYPES = frozenset((
    'public.utf16-external-plain-text',
    'public.utf8-plain-text', 'public.utf16-plain-text', 'public.text',
    'com.apple.traditional-mac-plain-text', 'com.trolltech.anymime.text--plain',
))


_PROTECTED_TYPES = frozenset((
    'org.nspasteboard.ConcealedType', 'org.nspasteboard.TransientType',
    'com.agilebits.onepassword', 'com.apple.pasteboard.promised-file-url',
))


def snapshot_is_safe_text(snap):
    """Rich text is eligible only with a plain representation and no attachments."""
    if not snap or snap.get('seq') is None:
        return False
    kinds = {kind for kind, _ in snap['types']}
    if kinds & _PROTECTED_TYPES:
        return False
    if snapshot_is_plain_text(snap):
        return True
    return bool(kinds & _MAC_TEXT_TYPES) and kinds <= _MAC_TEXT_TYPES | {'public.html', 'public.rtf'}


def snapshot_is_plain_text(snap):
    """True when the slot is empty or holds text plus opaque extras only.

    Rich content (a file reference, an image, RTF) is refused even though the
    snapshot could restore it: taking the slot for a plain-text round trip is
    only worth the risk for text the user can re-copy in one gesture.
    """
    if not snap:
        return False
    kinds = [kind for kind, _raw in snap['types']]
    if not kinds:
        return True
    if any(kind in _MAC_CONTENT_TYPES for kind in kinds):
        return False
    return any(kind in _MAC_TEXT_TYPES for kind in kinds)


class MacClipboard:
    """Lazy Objective-C bridge; a named pasteboard can be used for safe tests."""

    def __init__(self, name=None):
        # Load AppKit so objc_getClass can resolve NSPasteboard. Fixed typed
        # objc_msgSend signatures are required by the Apple Silicon ABI.
        self._appkit = ctypes.CDLL('/System/Library/Frameworks/AppKit.framework/AppKit')
        self._objc = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
        self._objc.objc_getClass.argtypes = [ctypes.c_char_p]
        self._objc.objc_getClass.restype = ctypes.c_void_p
        self._objc.sel_registerName.argtypes = [ctypes.c_char_p]
        self._objc.sel_registerName.restype = ctypes.c_void_p
        self._address = ctypes.cast(self._objc.objc_msgSend, ctypes.c_void_p).value
        self._methods = {}
        self._name = name

    def _class(self, name):
        value = self._objc.objc_getClass(name.encode('ascii'))
        if not value:
            raise RuntimeError('Objective-C class unavailable: ' + name)
        return value

    def _send(self, obj, selector, result=ctypes.c_void_p, args=(), values=()):
        key = (selector, result, args)
        if key not in self._methods:
            fn = ctypes.CFUNCTYPE(result, ctypes.c_void_p, ctypes.c_void_p, *args)(self._address)
            sel = self._objc.sel_registerName(selector.encode('ascii'))
            self._methods[key] = (fn, sel)
        fn, sel = self._methods[key]
        return fn(obj, sel, *values)

    def _string(self, text):
        data = text.encode('utf-8')
        return self._send(self._class('NSString'), 'stringWithBytes:length:encoding:',
                          args=(ctypes.c_char_p, ctypes.c_ulong, ctypes.c_ulong),
                          values=(data, len(data), 4))  # NSUTF8StringEncoding

    def _pool(self):
        return self._send(self._send(self._class('NSAutoreleasePool'), 'alloc'), 'init')

    def _board(self):
        cls = self._class('NSPasteboard')
        if self._name is None:
            return self._send(cls, 'generalPasteboard')
        return self._send(cls, 'pasteboardWithName:', args=(ctypes.c_void_p,),
                          values=(self._string(self._name),))

    def clip_seq(self):
        pool = self._pool()
        try:
            return self._send(self._board(), 'changeCount', result=ctypes.c_long)
        finally:
            self._send(pool, 'drain', result=None)

    def _text_layout(self, board, response_types=False):
        if not board:
            return None
        items = self._send(board, 'pasteboardItems')
        count = self._send(items, 'count', result=ctypes.c_ulong)
        if count == 0:
            types = self._send(board, 'types')
            return 'empty' if self._send(types, 'count', result=ctypes.c_ulong) == 0 else None
        if count != 1:
            return None
        item = self._send(items, 'objectAtIndex:', args=(ctypes.c_ulong,), values=(0,))
        types = self._send(item, 'types')
        size = self._send(types, 'count', result=ctypes.c_ulong)
        allowed = _CTYUN_REPLY_TYPES if response_types else {_MAC_UTF8_TEXT}
        if not 0 < size <= len(allowed):
            return None
        names = []
        for index in range(size):
            value = self._send(types, 'objectAtIndex:', args=(ctypes.c_ulong,), values=(index,))
            raw = self._send(value, 'UTF8String', result=ctypes.c_char_p)
            if raw is None:
                return None
            kind = raw.decode('utf-8')
            if kind not in allowed:
                return None
            names.append(kind)
        if _MAC_UTF8_TEXT not in names:
            return None
        if not response_types:
            return 'text'
        # The extra representations are only redundant aliases when they carry
        # exactly the same characters. Anything else is content we could not
        # restore as plain text, so it stays untouched.
        text = self._read_text(board)
        if text is None:
            return None
        for kind in names:
            value = self._send(item, 'stringForType:', args=(ctypes.c_void_p,),
                               values=(self._string(kind),))
            if value is None:
                return None
            raw = self._send(value, 'UTF8String', result=ctypes.c_char_p)
            if raw is None or raw.decode('utf-8', 'replace') != text:
                return None
        return 'text'

    def text_layout(self, response_types=False):
        """Only an empty board or one plain-text item is safe to replace.

        `response_types=True` also accepts the extra UTIs the client publishes
        for the same text; the RPC layer only uses it for its own protocol
        markers, never to take over user content.
        """
        pool = self._pool()
        try:
            return self._text_layout(self._board(), response_types=response_types)
        finally:
            self._send(pool, 'drain', result=None)

    def _read_text(self, board):
        text = self._send(board, 'stringForType:', args=(ctypes.c_void_p,),
                          values=(self._string(_MAC_UTF8_TEXT),))
        if not text:
            return None
        data = self._send(text, 'dataUsingEncoding:', args=(ctypes.c_ulong,), values=(4,))
        if not data:
            return None
        size = self._send(data, 'length', result=ctypes.c_ulong)
        ptr = self._send(data, 'bytes')
        return ctypes.string_at(ptr, size).decode('utf-8') if size else ''

    def get_text(self):
        pool = self._pool()
        try:
            return self._read_text(self._board())
        finally:
            self._send(pool, 'drain', result=None)

    def _nsdata(self, raw):
        return self._send(self._class('NSData'), 'dataWithBytes:length:',
                          args=(ctypes.c_char_p, ctypes.c_ulong),
                          values=(raw, len(raw)))

    def snapshot(self):
        """Capture every representation of the single pasteboard item.

        -> {'seq': int, 'types': [(type, bytes), ...]} or None when the slot
        cannot be restored losslessly (several items, promised/lazy data).
        Restoring every type is what makes taking the clipboard safe: clearing
        it would otherwise drop representations we never captured.
        """
        pool = self._pool()
        try:
            board = self._board()
            if not board:
                return None
            seq = self._send(board, 'changeCount', result=ctypes.c_long)
            items = self._send(board, 'pasteboardItems')
            count = self._send(items, 'count', result=ctypes.c_ulong)
            if count > 1:
                return None
            pairs = []
            if count == 1:
                item = self._send(items, 'objectAtIndex:', args=(ctypes.c_ulong,), values=(0,))
                types = self._send(item, 'types')
                size = self._send(types, 'count', result=ctypes.c_ulong)
                if not size:
                    return None
                names = []
                for index in range(size):
                    value = self._send(types, 'objectAtIndex:',
                                       args=(ctypes.c_ulong,), values=(index,))
                    raw_name = self._send(value, 'UTF8String', result=ctypes.c_char_p)
                    if raw_name is None:
                        return None
                    kind = raw_name.decode('utf-8')
                    if kind in _PROTECTED_TYPES:
                        return None
                    names.append(kind)
                for kind in names:
                    data = self._send(item, 'dataForType:', args=(ctypes.c_void_p,),
                                      values=(self._string(kind),))
                    if not data:
                        return None          # promised/lazy: cannot restore it
                    length = self._send(data, 'length', result=ctypes.c_ulong)
                    ptr = self._send(data, 'bytes')
                    pairs.append((kind, ctypes.string_at(ptr, length) if length else b''))
            else:
                types = self._send(board, 'types')
                if self._send(types, 'count', result=ctypes.c_ulong) != 0:
                    return None
            if self._send(board, 'changeCount', result=ctypes.c_long) != seq:
                return None
            return {'seq': seq, 'types': pairs}
        finally:
            self._send(pool, 'drain', result=None)

    def restore_snapshot(self, snap, expected_seq):
        """Write every captured representation back; False if the slot moved."""
        if not snap or expected_seq is None:
            return False
        pool = self._pool()
        try:
            board = self._board()
            if not board:
                return False
            if self._send(board, 'changeCount', result=ctypes.c_long) != expected_seq:
                return False
            if not snap['types']:
                self._send(board, 'clearContents', result=ctypes.c_long)
                return True
            item_cls = self._class('NSPasteboardItem')
            item = self._send(self._send(item_cls, 'alloc'), 'init')
            if not item:
                return False
            try:
                for kind, raw in snap['types']:
                    if not self._send(item, 'setData:forType:', result=ctypes.c_byte,
                                      args=(ctypes.c_void_p, ctypes.c_void_p),
                                      values=(self._nsdata(raw), self._string(kind))):
                        return False
                array = self._send(self._class('NSArray'), 'arrayWithObject:',
                                   args=(ctypes.c_void_p,), values=(item,))
                # Creating rich representations can take time; recheck before clearing.
                if not array or self._send(board, 'changeCount', result=ctypes.c_long) != expected_seq:
                    return False
                self._send(board, 'clearContents', result=ctypes.c_long)
                return bool(self._send(board, 'writeObjects:', result=ctypes.c_byte,
                                       args=(ctypes.c_void_p,), values=(array,)))
            finally:
                self._send(item, 'release', result=None)
        finally:
            self._send(pool, 'drain', result=None)

    def set_text(self, text):
        return self._write_text(text) is not None

    def set_text_if_unchanged(self, text, expected_seq, *, verified_reply=None):
        """Guarded write; only the RPC caller may supply its HMAC-verified reply."""
        if expected_seq is None:
            return None
        return self._write_text(text, expected_seq, verified_reply)

    def _write_text(self, text, expected_seq=None, verified_reply=None):
        # Validate/encode before clearing anything; embedded NUL is allowed.
        if not isinstance(text, str):
            return None
        text.encode('utf-8')
        pool = self._pool()
        try:
            value = self._string(text)
            kind = self._string(_MAC_UTF8_TEXT)
            if not value or not kind:
                return None
            board = self._board()
            if not board:
                return None
            if expected_seq is not None:
                if verified_reply is not None and self._read_text(board) != verified_reply:
                    return None
                if self._send(board, 'changeCount', result=ctypes.c_long) != expected_seq:
                    return None
            seq = self._send(board, 'clearContents', result=ctypes.c_long)
            if not self._send(board, 'setString:forType:', result=ctypes.c_byte,
                              args=(ctypes.c_void_p, ctypes.c_void_p), values=(value, kind)):
                if expected_seq is not None:
                    raise OSError('pasteboard rejected data after clearing its contents')
                return None
            return seq
        finally:
            self._send(pool, 'drain', result=None)


class PosixLock:
    """flock releases on process death; never unlink a shared lock inode.

    rpc._LOCAL serializes threads. Separate opens avoid inherited/stale
    descriptors. Refuse symlinks and files owned by another user.
    """

    def __init__(self, path):
        self.path = path
        self._fd = None

    def acquire(self, timeout=30.0):
        import errno
        import fcntl
        import stat

        if self._fd is not None:
            return False  # not reentrant
        fd = None
        deadline = time.monotonic() + max(0.0, timeout)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                return False
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._fd, fd = fd, None
                    return True
                except OSError as exc:
                    if exc.errno == errno.EINTR:
                        continue
                    if exc.errno not in (errno.EAGAIN, errno.EACCES):
                        return False
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    time.sleep(min(0.05, remaining))
        except OSError:
            return False
        finally:
            if fd is not None:
                os.close(fd)

    def release(self):
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)


if sys.platform == 'darwin':
    # Stable across processes even when their TMPDIR differs. The cache
    # directory already exists on macOS; no directory is created here.
    LOCK_PATH = os.path.expanduser('~/Library/Caches/pi-clipboard-rpc.lock')
    _lock = PosixLock(LOCK_PATH)
    _clipboard = None

    def _mac_clipboard():
        global _clipboard
        if _clipboard is None:
            _clipboard = MacClipboard()
        return _clipboard

    def get_text():
        return _mac_clipboard().get_text()

    def set_text(text):
        return _mac_clipboard().set_text(text)

    def clip_seq():
        return _mac_clipboard().clip_seq()

    def text_layout(response_types=False):
        return _mac_clipboard().text_layout(response_types=response_types)

    def snapshot():
        return _mac_clipboard().snapshot()

    def restore_snapshot(snap, expected_seq):
        return _mac_clipboard().restore_snapshot(snap, expected_seq)

    def set_text_if_unchanged(text, expected_seq, *, verified_reply=None):
        return _mac_clipboard().set_text_if_unchanged(text, expected_seq,
                                                      verified_reply=verified_reply)

    acquire_lock = _lock.acquire
    release_lock = _lock.release
elif sys.platform != 'win32':
    raise RuntimeError('Clipboard RPC host supports Windows and macOS only')
