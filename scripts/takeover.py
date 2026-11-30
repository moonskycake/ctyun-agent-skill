"""Foreground-takeover tickets: pure policy, no I/O.

The ticket is a *scope reminder*, not proof of human consent.  The caller
(agent) must obtain explicit approval from the real user first and pass it
into `grant()` as an `Approval` record.  A token minted by code alone is not
approval and this module cannot verify one.

Rules enforced here (and re-checked guest side):
  * ttl default 120s, hard max 300s
  * identity = instance + host + user; any change invalidates all tickets
  * target binding = hwnd + pid + process start time
  * scope = explicit op allow-list; anything else is denied
  * release() revokes immediately; expired/released tickets never revive
  * no ticket may authorise an auto-submit / auto-Enter operation
"""
from __future__ import annotations

import time
import uuid

DEFAULT_TTL_S = 120
MAX_TTL_S = 300
FORBIDDEN_OPS = ('enter', 'submit', 'commit', 'send')

# ops a ticket may carry; read-only ops do not need one
ALLOWED_OPS = ('focus', 'paste', 'type_text', 'key_nav', 'click_center',
               'uia_setvalue', 'uia_invoke')
# submitting (Enter/Return) is NOT part of the normal takeover scope: it needs a
# separate, explicit grant and its own approval scope entry
SUBMIT_OP = 'submit_key'


class Denied(Exception):
    """policy refusal: the caller must not touch the desktop"""


class Approval(object):
    """Record of the human consent the caller obtained out of band."""

    __slots__ = ('text', 'ref', 'scope', 'ttl_s', 'at')

    def __init__(self, text, ref=None, scope=None, ttl_s=DEFAULT_TTL_S, at=None):
        self.text = (text or '').strip()
        self.ref = (ref or '').strip()
        self.scope = list(scope or [])
        self.ttl_s = int(ttl_s or DEFAULT_TTL_S)
        self.at = time.time() if at is None else float(at)

    def check(self, instance, scope, ttl_s):
        """-> problems list (empty means usable as *evidence*, not as proof)"""
        problems = []
        if len(self.text) < 4:
            problems.append('E_APPROVAL_TEXT_MISSING')
        if self.ttl_s != int(ttl_s):
            problems.append('E_APPROVAL_TTL_MISMATCH')
        if self.scope and sorted(self.scope) != sorted(scope):
            problems.append('E_APPROVAL_SCOPE_MISMATCH')
        if instance and not self.ref:
            # ref is free-form: parent's approval id, message id, or timestamp
            problems.append('E_APPROVAL_REF_MISSING')
        return problems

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
        """the subset the guest re-checks; approval text stays host side"""
        return {'id': self.id, 'hwnd': self.hwnd, 'pid': self.pid,
                'proc_start': self.proc_start, 'ops': list(self.ops),
                'issued': self.issued, 'ttl_s': self.ttl_s,
                'instance': self.instance, 'host': self.host, 'user': self.user}


class Registry(object):
    def __init__(self, clock=time.time):
        self._clock = clock
        self._tickets = {}

    # -------------------------------------------------------------- grant
    def grant(self, *, hwnd, pid, proc_start, identity, scope, ops,
              approval, ttl_s=DEFAULT_TTL_S, allow_submit=False):
        ident = identity or {}
        for k in ('instance', 'host', 'user'):
            if not ident.get(k):
                raise Denied('E_IDENTITY_INCOMPLETE:%s' % k)
        try:
            hwnd, pid = int(hwnd), int(pid)
        except (TypeError, ValueError):
            raise Denied('E_BAD_TARGET')
        if hwnd <= 0 or pid <= 0 or not proc_start:
            raise Denied('E_BAD_TARGET')
        try:
            ttl_s = int(ttl_s)
        except (TypeError, ValueError):
            raise Denied('E_BAD_TTL')
        if ttl_s <= 0 or ttl_s > MAX_TTL_S:
            raise Denied('E_TTL_RANGE')
        scope = [s for s in (scope or []) if s]
        ops = [o for o in (ops or []) if o]
        if not scope:
            raise Denied('E_SCOPE_EMPTY')
        bad = [o for o in ops if o in FORBIDDEN_OPS]
        if bad:
            raise Denied('E_OP_FORBIDDEN:%s' % ','.join(bad))
        if SUBMIT_OP in ops:
            # a focus/paste grant never implies 'press Enter'
            if not allow_submit:
                raise Denied('E_OP_SUBMIT_NOT_ALLOWED')
            if not any('submit' in s.lower() for s in scope):
                raise Denied('E_SUBMIT_SCOPE_MISSING')
        unknown = [o for o in ops if o not in ALLOWED_OPS and o != SUBMIT_OP]
        if unknown:
            raise Denied('E_OP_FORBIDDEN:%s' % ','.join(unknown))
        if not ops:
            raise Denied('E_OPS_EMPTY')
        if not isinstance(approval, Approval):
            raise Denied('E_APPROVAL_REQUIRED')
        problems = approval.check(ident.get('instance'), scope, ttl_s)
        if problems:
            raise Denied(problems[0])
        if self._clock() - approval.at > MAX_TTL_S:
            raise Denied('E_APPROVAL_STALE')
        tid = uuid.uuid4().hex[:16]
        t = Ticket(id=tid, hwnd=hwnd, pid=pid, proc_start=str(proc_start),
                   ops=ops, scope_hash='%08x' % (abs(hash(tuple(sorted(scope)))) & 0xffffffff),
                   issued=self._clock(), ttl_s=ttl_s,
                   instance=ident['instance'], host=ident['host'],
                   user=ident['user'], approval=approval, released=False)
        self._tickets[tid] = t
        return t

    # ----------------------------------------------------------- validate
    def validate(self, tid, *, op, hwnd, pid, proc_start, identity, alive=None):
        """Check one use of a ticket.

        `alive` has no default on purpose: the caller must have *observed* the
        target (guest-side Test-Target) and pass True; None means "not checked"
        and is refused rather than assumed alive.
        """
        t = self._tickets.get(tid)
        if t is None:
            raise Denied('E_TICKET_UNKNOWN')
        if t.released:
            raise Denied('E_TICKET_RELEASED')
        now = self._clock()
        if now >= t.expires:
            t.released = True
            raise Denied('E_TICKET_EXPIRED')
        ident = identity or {}
        for k in ('instance', 'host', 'user'):
            if ident.get(k) != getattr(t, k):
                # an identity change kills the ticket for good: if the old
                # identity comes back later, the ticket must NOT revive
                t.released = True
                raise Denied('E_TICKET_IDENTITY_CHANGED:%s' % k)
        if alive is None:
            raise Denied('E_TARGET_UNVERIFIED')
        if not alive:
            raise Denied('E_TARGET_GONE')
        try:
            hwnd, pid = int(hwnd), int(pid)
        except (TypeError, ValueError):
            raise Denied('E_BAD_TARGET')
        if hwnd != t.hwnd:
            raise Denied('E_TARGET_HWND_CHANGED')
        if pid != t.pid:
            raise Denied('E_TARGET_PID_CHANGED')
        if str(proc_start) != t.proc_start:
            raise Denied('E_TARGET_RESTARTED')
        if op not in t.ops:
            raise Denied('E_OP_NOT_GRANTED:%s' % op)
        return t

    # ------------------------------------------------------------ revoke
    def release(self, tid):
        t = self._tickets.get(tid)
        if t is None:
            return False
        t.released = True
        return True

    def sweep(self):
        """expire on identity change or timeout; returns revoked ids"""
        now = self._clock()
        dead = []
        for tid, t in list(self._tickets.items()):
            if t.released or now >= t.expires:
                t.released = True
                dead.append(tid)
        return dead

    def invalidate_instance(self, keep=None):
        """any guest restart invalidates every ticket of the old instance"""
        dead = []
        for tid, t in list(self._tickets.items()):
            if keep is not None and t.instance == keep:
                continue
            t.released = True
            dead.append(tid)
        return dead

    def note_identity(self, identity):
        """Called when the caller observes the peer identity.

        Every ticket bound to a *different* identity is revoked permanently, so
        a later return of the old identity cannot resurrect it.
        """
        ident = identity or {}
        dead = []
        for tid, t in list(self._tickets.items()):
            for k in ('instance', 'host', 'user'):
                if ident.get(k) and ident.get(k) != getattr(t, k):
                    t.released = True
                    dead.append(tid)
                    break
        return dead

    def get(self, tid):
        return self._tickets.get(tid)


def default_registry():
    return Registry()
