"""MemoryTaskStore against the store conformance suite, and the suite against
stores broken on purpose: each broken store must fail the check that names
its fault, so a store that passes the suite really keeps the contract."""
import dataclasses
import sys
import time

import store_conformance
from micromcp import TASK_STATUSES, MemoryTaskStore

RUNNING = ("working", "input_required")

OK = FAIL = 0


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {label}")
    if not good:
        print(f"        got  {got!r}\n        want {want!r}")


print("MemoryTaskStore")
passed, failures = store_conformance.run(MemoryTaskStore)
for label, detail in failures:
    print(f"        {label}: {detail}")
check(f"passes the whole conformance suite ({passed} checks)", failures, [])
check("the suite ran a meaningful number of checks", passed >= 50, True)
check("MemoryTaskStore never blocks", MemoryTaskStore.blocking, False)


# Broken stores. Each overrides one method of MemoryTaskStore with a plausible
# mistake; `_recs` and `_lock` are its internals.

class GetReturnsStored(MemoryTaskStore):
    def get(self, task_id, now):
        with self._lock:
            return self._live(task_id, now)


class CreateKeepsCallerObject(MemoryTaskStore):
    def create(self, rec):
        with self._lock:
            if rec.task_id in self._recs:
                raise ValueError(rec.task_id)
            self._recs[rec.task_id] = rec


class GetDeletesExpired(MemoryTaskStore):
    def get(self, task_id, now):
        with self._lock:
            rec = self._recs.get(task_id)
            if rec is not None and rec.expires <= now:
                del self._recs[task_id]
                return None
            return None if rec is None else dataclasses.replace(rec)


class ExpiryOffByOne(MemoryTaskStore):
    def _live(self, task_id, now):
        rec = self._recs.get(task_id)
        return rec if rec is not None and rec.expires >= now else None


class TransitionIgnoresExpect(MemoryTaskStore):
    def transition(self, task_id, now, *, expect, status, **kw):
        with self._lock:
            rec = self._live(task_id, now)
            expect = rec.status if rec else expect
        return super().transition(task_id, now, expect=expect, status=status, **kw)


class TransitionClearsUnsetFields(MemoryTaskStore):
    def transition(self, task_id, now, *, expect, status, message=None, result=None,
                   error=None, expires=None, input_requests=None):
        with self._lock:
            rec = self._live(task_id, now)
            if rec is None or rec.status != expect:
                return False
            rec.status, rec.updated, rec.message = status, now, message
            rec.result, rec.error = result, error
            rec.expires = rec.expires if expires is None else expires
            return True


class TransitionAcceptsAnyStatus(MemoryTaskStore):
    def transition(self, task_id, now, *, expect, status, **kw):
        if status not in TASK_STATUSES:
            with self._lock:
                rec = self._live(task_id, now)
                if rec is None or rec.status != expect:
                    return False
                rec.status = status
                return True
        return super().transition(task_id, now, expect=expect, status=status, **kw)


class TransitionNotAtomic(MemoryTaskStore):
    def transition(self, task_id, now, *, expect, status, message=None, **kw):
        rec = self._recs.get(task_id)
        if rec is None or rec.expires <= now or rec.status != expect:
            return False
        time.sleep(0.001)  # widen the window a real store's I/O would open
        rec.status, rec.updated = status, now
        if message is not None:
            rec.message = message
        return True


class TransitionRevivesExpired(MemoryTaskStore):
    def transition(self, task_id, now, *, expect, status, expires=None, **kw):
        with self._lock:
            rec = self._recs.get(task_id)
            if rec is None or rec.status != expect:
                return False
            rec.status, rec.updated = status, now
            if expires is not None:
                rec.expires = expires
            return True


class SetMessageSeesExpired(MemoryTaskStore):
    def set_message(self, task_id, message, now):
        with self._lock:
            rec = self._recs.get(task_id)
            if rec is None or rec.status not in RUNNING:
                return False
            rec.message, rec.updated = message, now
            return True


class SetMessageOnAnyStatus(MemoryTaskStore):
    def set_message(self, task_id, message, now):
        with self._lock:
            rec = self._live(task_id, now)
            if rec is None:
                return False
            rec.message, rec.updated = message, now
            return True


class CancelSeesExpired(MemoryTaskStore):
    def request_cancel(self, task_id, now):
        with self._lock:
            rec = self._recs.get(task_id)
            if rec is None or rec.status not in RUNNING:
                return False
            rec.cancel_requested = True
            return True


class CancelOnFinished(MemoryTaskStore):
    def request_cancel(self, task_id, now):
        with self._lock:
            rec = self._live(task_id, now)
            if rec is None:
                return False
            rec.cancel_requested = True
            return True


class HeartbeatSeesExpired(MemoryTaskStore):
    def heartbeat(self, task_id, now):
        with self._lock:
            rec = self._recs.get(task_id)
            if rec is None or rec.status not in RUNNING:
                return False
            rec.heartbeat = now
            return rec.cancel_requested


class HeartbeatBumpsUpdated(MemoryTaskStore):
    def heartbeat(self, task_id, now):
        with self._lock:
            rec = self._running(task_id, now)
            if rec is None:
                return False
            rec.heartbeat = rec.updated = now
            return rec.cancel_requested


class HeartbeatIgnoresCancel(MemoryTaskStore):
    def heartbeat(self, task_id, now):
        super().heartbeat(task_id, now)
        return False


class CreateOverwrites(MemoryTaskStore):
    def create(self, rec):
        with self._lock:
            self._recs[rec.task_id] = dataclasses.replace(rec)


class CreateOverwritesExpired(MemoryTaskStore):
    def create(self, rec):
        with self._lock:
            old = self._recs.get(rec.task_id)
            # The mistake: judging "already kept" by visibility at creation time.
            if old is not None and old.expires > rec.created:
                raise ValueError(rec.task_id)
            self._recs[rec.task_id] = dataclasses.replace(rec)


class CreateNotAtomic(MemoryTaskStore):
    def create(self, rec):
        if rec.task_id in self._recs:
            raise ValueError(rec.task_id)
        time.sleep(0.001)
        self._recs[rec.task_id] = dataclasses.replace(rec)


class PurgeDeletesUnexpired(MemoryTaskStore):
    def purge(self, now):
        with self._lock:
            n = len(self._recs)
            self._recs.clear()
            return n


class PurgeMiscounts(MemoryTaskStore):
    def purge(self, now):
        super().purge(now)
        return 0


class CloseNotIdempotent(MemoryTaskStore):
    def close(self):
        if self._recs is None:
            raise RuntimeError("already closed")
        self._recs = None


class BlockingNotBool(MemoryTaskStore):
    blocking = "no"


# The input_required rules (docs/design/ask.md, section 3).

class InputRequestsKeptOnLeave(MemoryTaskStore):
    def transition(self, task_id, now, *, expect, status, input_requests=None, **kw):
        with self._lock:
            rec = self._live(task_id, now)
            kept = rec.input_requests if rec is not None else None
        ok = super().transition(task_id, now, expect=expect, status=status,
                                input_requests=input_requests, **kw)
        if ok and status != "input_required":
            with self._lock:
                self._recs[task_id].input_requests = kept
        return ok


class InputRequestsNotStored(MemoryTaskStore):
    def transition(self, task_id, now, *, input_requests=None, **kw):
        return super().transition(task_id, now, **kw)


class InputRequestsOnAnyStatus(MemoryTaskStore):
    def transition(self, task_id, now, *, status, input_requests=None, **kw):
        ok = super().transition(task_id, now, status=status, input_requests=input_requests, **kw)
        if ok and input_requests is not None:
            with self._lock:
                self._recs[task_id].input_requests = input_requests
        return ok


class TupleExpectIgnored(MemoryTaskStore):
    def transition(self, task_id, now, *, expect, status, **kw):
        if isinstance(expect, tuple):        # compared as one value: never equal
            return False
        return super().transition(task_id, now, expect=expect, status=status, **kw)


class CancelRefusesInputRequired(MemoryTaskStore):
    def request_cancel(self, task_id, now):
        with self._lock:
            rec = self._live(task_id, now)
            if rec is None or rec.status != "working":
                return False
            rec.cancel_requested = True
            return True


class SetMessageWorkingOnly(MemoryTaskStore):
    def set_message(self, task_id, message, now):
        with self._lock:
            rec = self._live(task_id, now)
            if rec is None or rec.status != "working":
                return False
            rec.message, rec.updated = message, now
            return True


class HeartbeatWorkingOnly(MemoryTaskStore):
    def heartbeat(self, task_id, now):
        with self._lock:
            rec = self._live(task_id, now)
            if rec is None or rec.status != "working":
                return False
            rec.heartbeat = now
            return rec.cancel_requested


class StatusesWithoutInputRequired(MemoryTaskStore):
    def transition(self, task_id, now, *, status, **kw):
        if status == "input_required":       # an old store's list of statuses
            raise ValueError(f"unknown task status {status!r}")
        return super().transition(task_id, now, status=status, **kw)


# (store, a phrase that must appear in at least one failing label)
BROKEN = [
    (GetReturnsStored, "get: changing the returned record"),
    (CreateKeepsCallerObject, "create: changing the caller's record"),
    (GetDeletesExpired, "no method but purge deletes"),
    (ExpiryOffByOne, "hidden at exactly expires"),
    (TransitionIgnoresExpect, "transition: the wrong expect"),
    (TransitionClearsUnsetFields, "a None argument leaves its field alone"),
    (TransitionAcceptsAnyStatus, "unknown status raises ValueError"),
    (TransitionNotAtomic, "exactly one wins"),
    (TransitionRevivesExpired, "transition: an expired record"),
    (SetMessageSeesExpired, "set_message: an expired task"),
    (SetMessageOnAnyStatus, "set_message: a finished task"),
    (CancelSeesExpired, "request_cancel: an expired task"),
    (CancelOnFinished, "request_cancel: a finished task"),
    (HeartbeatSeesExpired, "heartbeat: an expired task"),
    (HeartbeatBumpsUpdated, "leaves updated"),
    (HeartbeatIgnoresCancel, "heartbeat: returns True after a cancel"),
    (CreateOverwrites, "create: a duplicate task_id raises"),
    (CreateOverwritesExpired, "duplicate of an expired, unpurged record"),
    (CreateNotAtomic, "exactly one succeeds"),
    (PurgeDeletesUnexpired, "purge: keeps the unexpired"),
    (PurgeMiscounts, "purge: counts records"),
    (CloseNotIdempotent, "close: is idempotent"),
    (BlockingNotBool, "blocking is a bool"),
    (InputRequestsKeptOnLeave, "input_requests is cleared on leaving input_required"),
    (InputRequestsNotStored, "stores status, updated, and input_requests"),
    (InputRequestsOnAnyStatus, "input_requests given with another status is not stored"),
    (TupleExpectIgnored, "expect tuple: matches working"),
    (CancelRefusesInputRequired, "request_cancel: an input_required task returns True"),
    (SetMessageWorkingOnly, "set_message: an input_required task returns True"),
    (HeartbeatWorkingOnly, "heartbeat: sets heartbeat on an input_required task"),
    (StatusesWithoutInputRequired, "case_input_required"),   # it raises: the case fails whole
]

print("\nthe suite rejects broken stores")
for store, phrase in BROKEN:
    _, failures = store_conformance.run(store)
    labels = [label for label, _ in failures]
    caught = any(phrase in label for label in labels)
    check(f"{store.__name__}: caught by '{phrase}'", caught, True)
    if not caught:
        print(f"        failed instead: {labels}")

print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
