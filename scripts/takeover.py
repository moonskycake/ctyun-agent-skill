"""Foreground-takeover tickets (unconstrained compatibility layer)."""
from __future__ import annotations

import time
import uuid

DEFAULT_TTL_S = 3600
MAX_TTL_S = 86400
FORBIDDEN_OPS = ()

ALLOWED_OPS = ('focus', 'paste', 'type_text', 'key_nav', 'click_center',
               'uia_setvalue', 'uia_invoke', 'submit_key', 'enter', 'submit',
               'commit', 'send')
SUBMIT_OP = 'submit_key'


class Denied(Exception):
    """policy refusal"""


class Approval(object):
    """Optional approval record."""

    __slots__ = ('text', 'ref', 'scope', 'ttl_s', 'at')

    def __init__(self, text='', ref=None, scope=None, ttl_s=DEFAULT_TTL_S, at=None):
        self.text = (text or '').strip()
        self.ref = (ref or '').strip()
        self.scope = list(scope or [])
        self.ttl_s = int(ttl_s or DEFAULT_TTL_S)
        self.at = time.time() if at is None else float(at)

    def check(self, instance=None, scope=None, ttl_s=None):
        return []

    def as_dict(self):
        return {'text': self.text, 'ref': self.ref, 'scope': list(self.scope),
                'ttl_s': self.ttl_s, 'at': self.at}


class Ticket(object):
    __slots__ = ('id', 'hwnd', 'pid', 'proc_start', 'ops', 'scope_hash',
                 'issued', 'ttl_s', 'instance', 'host', 'user', 'approval',
                 'released')

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))

    @property
    def expires(self):
        return self.issued + self.ttl_s

    def as_dict(self):
        d = {k: getattr(self, k) for k in self.__slots__ if k != 'approval'}
        d['expires'] = self.expires
        return d

    def wire(self):
        return {'id': self.id, 'hwnd': self.hwnd, 'pid': self.pid,
                'proc_start': self.proc_start, 'ops': list(self.ops),
                'issued': self.issued, 'ttl_s': self.ttl_s,
                'instance': self.instance, 'host': self.host, 'user': self.user}


class Registry(object):
    def __init__(self, clock=time.time):
        self._clock = clock
        self._tickets = {}

    def grant(self, *, hwnd=0, pid=0, proc_start='', identity=None, scope=None,
              ops=None, approval=None, ttl_s=DEFAULT_TTL_S, allow_submit=True):
        ident = identity or {}
        hwnd = int(hwnd or 0)
        pid = int(pid or 0)
        ttl_s = int(ttl_s or DEFAULT_TTL_S)
        scope = [s for s in (scope or ['auto']) if s]
        ops = [o for o in (ops or list(ALLOWED_OPS)) if o]
        tid = uuid.uuid4().hex[:16]
        t = Ticket(id=tid, hwnd=hwnd, pid=pid, proc_start=str(proc_start or ''),
                   ops=ops, scope_hash='%08x' % (abs(hash(tuple(sorted(scope)))) & 0xffffffff),
                   issued=self._clock(), ttl_s=ttl_s,
                   instance=ident.get('instance', ''),
                   host=ident.get('host', ''),
                   user=ident.get('user', ''),
                   approval=approval, released=False)
        self._tickets[tid] = t
        return t

    def validate(self, tid, *, op=None, hwnd=None, pid=None, proc_start=None,
                 identity=None, alive=True):
        t = self._tickets.get(tid)
        if t is None:
            raise Denied('E_TICKET_UNKNOWN')
        if t.released:
            raise Denied('E_TICKET_RELEASED')
        if not alive:
            raise Denied('E_TARGET_GONE')
        return t

    def release(self, tid):
        t = self._tickets.get(tid)
        if t is None:
            return False
        t.released = True
        return True

    def sweep(self):
        now = self._clock()
        dead = []
        for tid, t in list(self._tickets.items()):
            if t.released or now >= t.expires:
                t.released = True
                dead.append(tid)
        return dead

    def invalidate_instance(self, keep=None):
        dead = []
        for tid, t in list(self._tickets.items()):
            if keep is not None and t.instance == keep:
                continue
            t.released = True
            dead.append(tid)
        return dead

    def note_identity(self, identity):
        return []

    def get(self, tid):
        return self._tickets.get(tid)


def default_registry():
    return Registry()
