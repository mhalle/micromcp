"""A conformance suite for TaskStore implementations.

`run(factory)` builds fresh stores with `factory()` and checks every sentence
of the TaskStore docstrings against them. It returns `(passed, failures)`,
where `failures` is a list of `(label, detail)`; it prints nothing, so a test
can run it against a store it expects to fail. A check that raises counts as
a failure, never as a crash of the suite.

Any store can be run through it: MemoryTaskStore, a SqliteTaskStore, or a
user's own Redis or Postgres store.
"""
import threading

from micromcp import TaskRecord, TaskStore

T0 = 1000.0       # creation time used throughout
EXP = 2000.0      # default expiry of a record made by `rec`


def rec(task_id="t1", **kw):
    fields = dict(task_id=task_id, owner="owner-1", tool="slow", status="working",
                  created=T0, updated=T0, deadline=T0 + 500, expires=EXP)
    fields.update(kw)
    return TaskRecord(**fields)


class _Run:
    def __init__(self):
        self.passed = 0
        self.failures = []

    def eq(self, label, got, want):
        if got == want:
            self.passed += 1
        else:
            self.failures.append((label, f"got {got!r}, want {want!r}"))

    def raises(self, label, fn, exc):
        try:
            fn()
        except exc:
            self.passed += 1
            return
        except Exception as e:  # noqa: BLE001 - the wrong type is the finding
            self.failures.append((label, f"raised {type(e).__name__}: {e}"))
            return
        self.failures.append((label, f"did not raise {exc.__name__}"))


# Each case gets a fresh store and the run to report into.

def case_shape(s, r):
    r.eq("store: satisfies the TaskStore protocol", isinstance(s, TaskStore), True)
    r.eq("store: blocking is a bool", type(getattr(s, "blocking", None)), bool)


def case_create_get(s, r):
    orig = rec(message="hi", result={"content": []}, heartbeat=5.0)
    s.create(orig)
    r.eq("create/get: the record comes back field for field", s.get("t1", T0), orig)
    r.eq("get: an unknown id is None", s.get("nope", T0), None)


def case_get_copies(s, r):
    s.create(rec())
    got = s.get("t1", T0)
    got.status, got.message, got.cancel_requested = "failed", "changed", True
    back = s.get("t1", T0)
    r.eq("get: changing the returned record leaves the stored one",
         (back.status, back.message, back.cancel_requested), ("working", None, False))
    r.eq("get: two reads return distinct objects", s.get("t1", T0) is s.get("t1", T0), False)


def case_create_copies(s, r):
    orig = rec()
    s.create(orig)
    orig.status, orig.message = "failed", "changed"
    back = s.get("t1", T0)
    r.eq("create: changing the caller's record afterward leaves the stored one",
         (back.status, back.message), ("working", None))


def case_create_duplicate(s, r):
    s.create(rec(message="first"))
    r.raises("create: a duplicate task_id raises ValueError",
             lambda: s.create(rec(message="second")), ValueError)
    r.eq("create: a refused duplicate does not overwrite", s.get("t1", T0).message, "first")


def case_create_duplicate_expired(s, r):
    s.create(rec(message="first", expires=T0 + 10))
    r.raises("create: a duplicate of an expired, unpurged record raises ValueError",
             lambda: s.create(rec(message="second", created=T0 + 20, updated=T0 + 20,
                                  expires=EXP)), ValueError)
    r.eq("create: an expired record is not replaced by a refused duplicate",
         s.get("t1", T0) and s.get("t1", T0).message, "first")


def case_expiry_boundary(s, r):
    s.create(rec(expires=EXP))
    r.eq("expiry: found just before expires", s.get("t1", EXP - 0.001) is not None, True)
    r.eq("expiry: hidden at exactly expires", s.get("t1", EXP), None)
    r.eq("expiry: hidden after expires", s.get("t1", EXP + 100), None)


def case_reads_never_delete(s, r):
    s.create(rec(expires=EXP))
    s.get("t1", EXP + 1)
    s.transition("t1", EXP + 1, expect="working", status="completed")
    s.set_message("t1", "x", EXP + 1)
    s.request_cancel("t1", EXP + 1)
    s.heartbeat("t1", EXP + 1)
    back = s.get("t1", T0)
    r.eq("expiry: no method but purge deletes an expired record", back is not None, True)
    r.eq("expiry: calls on an expired record change nothing",
         back and (back.status, back.message, back.cancel_requested, back.heartbeat,
                   back.updated),
         ("working", None, False, 0.0, T0))
    r.eq("purge: then deletes it", s.purge(EXP + 1), 1)


def case_transition(s, r):
    s.create(rec(message="start"))
    r.eq("transition: the wrong expect returns False",
         s.transition("t1", T0 + 1, expect="completed", status="failed"), False)
    back = s.get("t1", T0 + 1)
    r.eq("transition: the wrong expect changes nothing",
         (back.status, back.updated, back.message), ("working", T0, "start"))
    r.eq("transition: the right expect returns True",
         s.transition("t1", T0 + 2, expect="working", status="completed",
                      result={"content": [{"type": "text", "text": "ok"}]},
                      expires=T0 + 900), True)
    back = s.get("t1", T0 + 2)
    r.eq("transition: sets status, updated, result, and expires",
         (back.status, back.updated, back.result, back.expires),
         ("completed", T0 + 2, {"content": [{"type": "text", "text": "ok"}]}, T0 + 900))
    r.eq("transition: a None argument leaves its field alone",
         (back.message, back.error), ("start", None))
    r.eq("transition: a second working->x fails once the status moved",
         s.transition("t1", T0 + 3, expect="working", status="cancelled"), False)
    r.eq("transition: an unknown id returns False",
         s.transition("nope", T0, expect="working", status="completed"), False)


def case_transition_fields(s, r):
    s.create(rec())
    err = {"code": -32603, "message": "boom"}
    s.transition("t1", T0 + 1, expect="working", status="failed", message="bad", error=err)
    back = s.get("t1", T0 + 1)
    r.eq("transition: sets message and error",
         (back.status, back.message, back.error, back.expires), ("failed", "bad", err, EXP))
    r.eq("transition: other fields are untouched",
         (back.owner, back.tool, back.created, back.deadline, back.heartbeat,
          back.cancel_requested), ("owner-1", "slow", T0, T0 + 500, 0.0, False))


def case_transition_same_status(s, r):
    s.create(rec())
    r.eq("transition: working->working still counts and bumps updated",
         (s.transition("t1", T0 + 4, expect="working", status="working"),
          s.get("t1", T0 + 4).updated), (True, T0 + 4))


def case_transition_bad_status(s, r):
    s.create(rec())
    r.raises("transition: an unknown status raises ValueError",
             lambda: s.transition("t1", T0, expect="working", status="done"), ValueError)
    r.eq("transition: an unknown status changes nothing", s.get("t1", T0).status, "working")


def case_transition_expired(s, r):
    s.create(rec(expires=T0 + 10))
    r.eq("transition: an expired record returns False",
         s.transition("t1", T0 + 10, expect="working", status="completed",
                      expires=T0 + 1000), False)
    r.eq("transition: an expired record is not revived", s.get("t1", T0 + 20), None)


def case_set_message(s, r):
    s.create(rec())
    r.eq("set_message: a working task returns True", s.set_message("t1", "50%", T0 + 1), True)
    back = s.get("t1", T0 + 1)
    r.eq("set_message: sets message and updated", (back.message, back.updated), ("50%", T0 + 1))
    s.transition("t1", T0 + 2, expect="working", status="completed")
    r.eq("set_message: a finished task returns False", s.set_message("t1", "x", T0 + 3), False)
    back = s.get("t1", T0 + 3)
    r.eq("set_message: a finished task is unchanged", (back.message, back.updated), ("50%", T0 + 2))
    r.eq("set_message: an unknown id returns False", s.set_message("nope", "x", T0), False)


QS = {"q1": {"method": "elicitation/create",
             "params": {"mode": "form", "message": "Go on?",
                        "requestedSchema": {"type": "object", "properties": {}}}}}
QS2 = {"q2": {"method": "roots/list", "params": {}}}


def case_input_required(s, r):
    s.create(rec())
    r.eq("input_required: working -> input_required returns True",
         s.transition("t1", T0 + 1, expect="working", status="input_required",
                      input_requests=QS), True)
    back = s.get("t1", T0 + 1)
    r.eq("input_required: stores status, updated, and input_requests",
         (back.status, back.updated, back.input_requests), ("input_required", T0 + 1, QS))
    r.eq("input_required: input_required -> input_required replaces the questions",
         (s.transition("t1", T0 + 2, expect="input_required", status="input_required",
                       input_requests=QS2), s.get("t1", T0 + 2).input_requests), (True, QS2))
    s.transition("t1", T0 + 3, expect="input_required", status="input_required")
    r.eq("input_required: a None input_requests leaves the questions alone",
         s.get("t1", T0 + 3).input_requests, QS2)
    r.eq("input_required: input_required -> working returns True",
         s.transition("t1", T0 + 4, expect="input_required", status="working"), True)
    back = s.get("t1", T0 + 4)
    r.eq("input_required: input_requests is cleared on leaving input_required",
         (back.status, back.input_requests), ("working", None))
    s.transition("t1", T0 + 5, expect="working", status="input_required", input_requests=QS)
    s.transition("t1", T0 + 6, expect="input_required", status="cancelled", message="Cancelled")
    back = s.get("t1", T0 + 6)
    r.eq("input_required: input_requests is cleared when the task ends",
         (back.status, back.input_requests, back.message), ("cancelled", None, "Cancelled"))


def case_input_requests_only_when_input_required(s, r):
    s.create(rec())
    s.transition("t1", T0 + 1, expect="working", status="working", input_requests=QS)
    r.eq("input_required: input_requests given with another status is not stored",
         s.get("t1", T0 + 1).input_requests, None)


def case_expect_tuple(s, r):
    s.create(rec())
    both = ("working", "input_required")
    r.eq("expect tuple: matches working",
         s.transition("t1", T0 + 1, expect=both, status="input_required", input_requests=QS),
         True)
    r.eq("expect tuple: matches input_required",
         s.transition("t1", T0 + 2, expect=both, status="completed",
                      result={"content": []}), True)
    r.eq("expect tuple: a status in none of them returns False",
         s.transition("t1", T0 + 3, expect=both, status="failed"), False)
    back = s.get("t1", T0 + 3)
    r.eq("expect tuple: a refused transition changes nothing",
         (back.status, back.updated, back.input_requests), ("completed", T0 + 2, None))
    s.create(rec("t2"))
    r.eq("expect tuple: a one-status tuple works",
         s.transition("t2", T0 + 1, expect=("working",), status="failed"), True)


def case_input_required_running(s, r):
    s.create(rec())
    s.transition("t1", T0 + 1, expect="working", status="input_required", input_requests=QS)
    r.eq("set_message: an input_required task returns True",
         s.set_message("t1", "waiting", T0 + 2), True)
    back = s.get("t1", T0 + 2)
    r.eq("set_message: an input_required task keeps its status and questions",
         (back.message, back.updated, back.status, back.input_requests),
         ("waiting", T0 + 2, "input_required", QS))
    r.eq("heartbeat: an input_required task returns False before a cancel",
         s.heartbeat("t1", T0 + 3), False)
    r.eq("heartbeat: sets heartbeat on an input_required task", s.get("t1", T0 + 3).heartbeat,
         T0 + 3)
    r.eq("request_cancel: an input_required task returns True",
         s.request_cancel("t1", T0 + 4), True)
    back = s.get("t1", T0 + 4)
    r.eq("request_cancel: an input_required task gets the flag and keeps its status",
         (back.cancel_requested, back.status, back.input_requests), (True, "input_required", QS))
    r.eq("heartbeat: an input_required task returns True after a cancel",
         s.heartbeat("t1", T0 + 5), True)


def case_set_message_expired(s, r):
    s.create(rec(expires=T0 + 10))
    r.eq("set_message: an expired task returns False", s.set_message("t1", "x", T0 + 10), False)
    back = s.get("t1", T0)
    r.eq("set_message: an expired task is unchanged", (back.message, back.updated), (None, T0))


def case_request_cancel(s, r):
    s.create(rec())
    r.eq("request_cancel: a working task returns True", s.request_cancel("t1", T0 + 1), True)
    r.eq("request_cancel: sets the flag", s.get("t1", T0 + 1).cancel_requested, True)
    r.eq("request_cancel: asking again still returns True", s.request_cancel("t1", T0 + 2), True)
    r.eq("request_cancel: does not change the status", s.get("t1", T0 + 2).status, "working")
    s.create(rec("t2"))
    s.transition("t2", T0 + 1, expect="working", status="completed")
    r.eq("request_cancel: a finished task returns False", s.request_cancel("t2", T0 + 2), False)
    r.eq("request_cancel: a finished task keeps its flag clear",
         s.get("t2", T0 + 2).cancel_requested, False)
    r.eq("request_cancel: an unknown id returns False", s.request_cancel("nope", T0), False)


def case_request_cancel_expired(s, r):
    s.create(rec(expires=T0 + 10))
    r.eq("request_cancel: an expired task returns False", s.request_cancel("t1", T0 + 10), False)
    r.eq("request_cancel: an expired task keeps its flag clear",
         s.get("t1", T0).cancel_requested, False)


def case_heartbeat(s, r):
    s.create(rec())
    r.eq("heartbeat: returns False before a cancel", s.heartbeat("t1", T0 + 5), False)
    back = s.get("t1", T0 + 5)
    r.eq("heartbeat: sets heartbeat and leaves updated", (back.heartbeat, back.updated),
         (T0 + 5, T0))
    s.request_cancel("t1", T0 + 6)
    r.eq("heartbeat: returns True after a cancel", s.heartbeat("t1", T0 + 7), True)
    r.eq("heartbeat: leaves updated after a cancel too", s.get("t1", T0 + 7).updated, T0)
    s.transition("t1", T0 + 8, expect="working", status="cancelled")
    r.eq("heartbeat: a finished task returns False", s.heartbeat("t1", T0 + 9), False)
    r.eq("heartbeat: a finished task is unchanged", s.get("t1", T0 + 9).heartbeat, T0 + 7)
    r.eq("heartbeat: an unknown id returns False", s.heartbeat("nope", T0), False)


def case_heartbeat_expired(s, r):
    s.create(rec(expires=T0 + 10))
    s.request_cancel("t1", T0 + 1)
    r.eq("heartbeat: an expired task returns False", s.heartbeat("t1", T0 + 10), False)
    r.eq("heartbeat: an expired task is unchanged", s.get("t1", T0).heartbeat, 0.0)


def case_purge(s, r):
    s.create(rec("a", expires=T0 + 10))
    s.create(rec("b", expires=T0 + 20))
    s.create(rec("c", expires=T0 + 30))
    r.eq("purge: nothing expired deletes nothing", s.purge(T0), 0)
    r.eq("purge: counts records at or before now", s.purge(T0 + 20), 2)
    r.eq("purge: keeps the unexpired", s.get("c", T0) is not None, True)
    r.eq("purge: deleted records are gone", (s.get("a", T0), s.get("b", T0)), (None, None))
    r.eq("purge: a second purge finds nothing more", s.purge(T0 + 20), 0)
    s.create(rec("a", expires=EXP, message="again"))
    r.eq("purge: a purged id can be created again", s.get("a", T0).message, "again")


def case_close(s, r):
    s.create(rec())
    try:
        s.close()
        s.close()
        r.eq("close: is idempotent", True, True)
    except Exception as e:  # noqa: BLE001 - the failure is the finding
        r.eq("close: is idempotent", f"{type(e).__name__}: {e}", True)


def _race(n, fn):
    """Run fn(i) on n threads released together; return the results by i."""
    barrier = threading.Barrier(n)
    out = [None] * n

    def go(i):
        barrier.wait()
        try:
            out[i] = fn(i)
        except Exception as e:  # noqa: BLE001 - reported as a result
            out[i] = e

    threads = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def case_concurrent_transition(s, r, *, threads=16, rounds=30):
    bad = []
    for k in range(rounds):
        tid = f"race{k}"
        s.create(rec(tid))
        statuses = ["completed", "failed", "cancelled"]
        out = _race(threads, lambda i, tid=tid: s.transition(
            tid, T0 + 1, expect="working", status=statuses[i % 3], message=f"m{i}"))
        wins = [i for i, v in enumerate(out) if v is True]
        back = s.get(tid, T0 + 1)
        if len(wins) != 1 or out.count(False) != threads - 1:
            bad.append((k, out))
        elif (back.status, back.message) != (statuses[wins[0] % 3], f"m{wins[0]}"):
            bad.append((k, "stored record is not the winner's", back))
    r.eq(f"concurrency: of {threads} transitions with one expect, exactly one wins "
         f"({rounds} rounds)", bad, [])


def case_concurrent_create(s, r, *, threads=16, rounds=10):
    bad = []
    for k in range(rounds):
        tid = f"dup{k}"
        out = _race(threads, lambda i, tid=tid: s.create(rec(tid, message=f"m{i}")))
        ok = [i for i, v in enumerate(out) if v is None]
        if len(ok) != 1 or not all(isinstance(v, ValueError) for v in out if v is not None):
            bad.append((k, out))
        elif s.get(tid, T0).message != f"m{ok[0]}":
            bad.append((k, "stored record is not the one that was accepted"))
    r.eq(f"concurrency: of {threads} creates with one id, exactly one succeeds", bad, [])


def case_concurrent_transition_tuple(s, r, *, threads=16, rounds=20):
    bad = []
    for k in range(rounds):
        tid = f"tup{k}"
        s.create(rec(tid))
        s.transition(tid, T0, expect="working", status="input_required", input_requests=QS)
        # Each ends the task, out of either running status: one wins.
        targets = ["completed", "cancelled", "failed"]
        out = _race(threads, lambda i, tid=tid: s.transition(
            tid, T0 + 1, expect=("working", "input_required"), status=targets[i % 3],
            message=f"m{i}"))
        wins = [i for i, v in enumerate(out) if v is True]
        back = s.get(tid, T0 + 1)
        if len(wins) != 1 or out.count(False) != threads - 1:
            bad.append((k, out))
        elif (back.status, back.message) != (targets[wins[0] % 3], f"m{wins[0]}"):
            bad.append((k, "stored record is not the winner's", back))
    r.eq(f"concurrency: of {threads} transitions with one tuple expect, exactly one wins "
         f"({rounds} rounds)", bad, [])


CASES = [v for k, v in sorted(globals().items()) if k.startswith("case_")]


def run(factory):
    """Run every case on a fresh store from `factory`. Returns (passed, failures)."""
    r = _Run()
    for case in CASES:
        s = None
        try:
            s = factory()
            case(s, r)
        except Exception as e:  # noqa: BLE001 - a crash is a failure of that case
            r.failures.append((case.__name__, f"raised {type(e).__name__}: {e}"))
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception as e:  # noqa: BLE001
                    r.failures.append((f"{case.__name__}: close", repr(e)))
    return r.passed, r.failures

