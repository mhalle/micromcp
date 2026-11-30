"""What the live suites share: the check() of every suite in this repo, the
prerequisite check that skips, a scratch directory that is removed unless a
check failed, child processes that are always stopped, and a small MCP
client over plain HTTP."""
import importlib.util
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback

from micromcp import META_CAPS, META_VER, PROTOCOL, TASKS_EXT

OK = FAIL = 0


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {label}")
    if not good:
        print(f"        got  {got!r}\n        want {want!r}")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def finish():
    print(f"\n{OK} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


# ── prerequisites ────────────────────────────────────────────────────────────
def missing(*modules):
    """The modules in `modules` that cannot be imported, as 'X is not installed'."""
    return [f"{m} is not installed" for m in modules if importlib.util.find_spec(m) is None]


def skip_if(reasons):
    """Without its prerequisites a suite skips and passes, unless
    MICROMCP_REQUIRE=1 says this environment is meant to have them (CI)."""
    if not reasons:
        return
    required = os.environ.get("MICROMCP_REQUIRE") == "1"
    for r in reasons:
        print(f"  {'FAIL' if required else 'SKIP'}  {r}" + ("  (MICROMCP_REQUIRE=1)" if required else ""))
    sys.exit(1 if required else 0)


# ── processes ────────────────────────────────────────────────────────────────
def _terminated(signum, frame):
    raise KeyboardInterrupt


class Live:
    """A scratch directory and the processes started in it.

    Each process gets a session of its own, so stopping it stops its whole
    process group (uvicorn's and gunicorn's workers too), and a Ctrl-C at the
    terminal reaches only the suite, which then stops them all. The directory
    holds every spool, database, and log; it is kept, and its path printed,
    when a check failed, the suite crashed, or --keep was given."""

    def __init__(self, name):
        self.keep = "--keep" in sys.argv[1:]
        self.dir = tempfile.mkdtemp(prefix=f"micromcp-live-{name}-")
        self.procs = []
        # Stop cleanly on SIGTERM too, and on Ctrl-C even if started with
        # SIGINT ignored (as a shell does for a command run in the background).
        signal.signal(signal.SIGTERM, _terminated)
        signal.signal(signal.SIGINT, signal.default_int_handler)

    def path(self, *parts):
        return os.path.join(self.dir, *parts)

    def start(self, label, args, cwd, env):
        log = open(self.path(f"{label}.log"), "ab")
        p = subprocess.Popen([sys.executable, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                             stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        log.close()
        p.label = label
        self.procs.append(p)
        return p

    def run(self, label, args, cwd, env, timeout=120.0):
        """Run a command to completion (as a process that is stopped if the
        suite is), raising if it fails."""
        p = self.start(label, args, cwd, env)
        try:
            p.wait(timeout)
        finally:
            self.stop(p)
        if p.returncode != 0:
            self.alive(p)       # raises, with the end of the log

    def alive(self, p):
        """Raise, with the end of its log, if `p` has exited."""
        if p.poll() is not None:
            with open(self.path(f"{p.label}.log"), "rb") as f:
                tail = f.read()[-3000:].decode(errors="replace")
            raise RuntimeError(f"{p.label} exited with {p.returncode}; its log ends:\n{tail}")

    def stop(self, p, timeout=20.0):
        """SIGTERM to the process group (a graceful stop), SIGKILL if it lingers,
        then make sure nothing in the group outlived its leader."""
        if p in self.procs:
            self.procs.remove(p)
        for sig, wait in ((signal.SIGTERM, timeout), (signal.SIGKILL, 5.0)):
            _signal_group(p.pid, sig)
            try:
                p.wait(wait)
            except subprocess.TimeoutExpired:
                continue
            if not _group_alive(p.pid, 5.0):
                return
        _signal_group(p.pid, signal.SIGKILL)

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, tb):
        for p in list(reversed(self.procs)):
            self.stop(p)
        global FAIL
        interrupted = kind is not None and issubclass(kind, KeyboardInterrupt)
        crashed = kind is not None and not issubclass(kind, (KeyboardInterrupt, SystemExit))
        if crashed:             # a crash is a failure: report it and go on to the tally
            traceback.print_exception(kind, exc, tb)
            FAIL += 1
        if interrupted:
            print("\n  interrupted")
        if FAIL or self.keep:
            print(f"\n  logs and data kept in {self.dir}")
        else:
            shutil.rmtree(self.dir, ignore_errors=True)
        if interrupted:
            sys.exit(130)
        return crashed


# These groups hold only processes this suite started, so a signal is never
# refused for want of permission. macOS still answers EPERM, not ESRCH, when
# every member left is a zombie waiting to be reaped (a web server's workers,
# for an instant after their parent exits): nothing there is running.

def _signal_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _group_alive(pgid, within):
    """Whether anything in the group is still running after up to `within`
    seconds."""
    end = time.monotonic() + within
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            zombies_only = True
        else:
            zombies_only = False
        if time.monotonic() > end:
            return not zombies_only
        time.sleep(0.05)


def until(fn, timeout, what, every=0.1, procs=(), live=None):
    """Poll `fn` until it returns something truthy; raise after `timeout`
    seconds, or as soon as one of `procs` has exited."""
    end = time.monotonic() + timeout
    while True:
        for p in procs:
            live.alive(p)
        got = fn()
        if got:
            return got
        if time.monotonic() > end:
            raise TimeoutError(f"gave up after {timeout:.0f}s waiting for {what}")
        time.sleep(every)


# ── an MCP client ────────────────────────────────────────────────────────────
class Client:
    """Every request on a new connection, so any web process may answer it,
    and the answering process's ID read from the fixture's X-Served-By."""

    def __init__(self, url):
        self.url = url
        self.bodies = []        # every response body, to look for leaks

    def post(self, method, params=None, name=None, declare=True):
        import httpx
        caps = {"extensions": {TASKS_EXT: {}}} if declare else {}
        params = {**(params or {}), "_meta": {META_VER: PROTOCOL, META_CAPS: caps}}
        headers = {"MCP-Protocol-Version": PROTOCOL, "Mcp-Method": method, "Connection": "close",
                   "Accept": "application/json, text/event-stream"}
        if name:
            headers["Mcp-Name"] = name
        r = httpx.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                       headers=headers, timeout=30.0)
        self.bodies.append(r.text)
        served = r.headers.get("x-served-by")
        return r.status_code, r.json(), int(served) if served else None

    def call(self, tool, args, declare=True):
        return self.post("tools/call", {"name": tool, "arguments": args}, tool, declare)

    def get(self, tid):
        return self.post("tasks/get", {"taskId": tid}, tid)

    def cancel(self, tid):
        return self.post("tasks/cancel", {"taskId": tid}, tid)

    def ready(self):
        """The answering process's ID once the server answers discovery, else None."""
        import httpx
        try:
            st, d, pid = self.post("server/discover")
        except (httpx.TransportError, ValueError):
            return None
        return pid if st == 200 and "result" in d else None

    def watch(self, tid, timeout=60.0):
        """Poll tasks/get until the task leaves `working`. Returns every
        distinct (status, statusMessage) seen, in order, and the last result."""
        states, end = [], time.monotonic() + timeout
        while True:
            r = self.get(tid)[1]["result"]
            s = (r["status"], r.get("statusMessage"))
            if not states or states[-1] != s:
                states.append(s)
            if r["status"] != "working" or time.monotonic() > end:
                return states, r
            time.sleep(0.05)


def read_everywhere(client, tid, pids, polls=20, timeout=60.0):
    """tasks/get on `tid` until each of `pids` has answered it, at least
    `polls` times in all. Which process takes a new connection is up to the
    operating system, and a busy machine favors some, so this goes by time,
    not by count. Returns the statusMessages seen and the processes that
    answered."""
    seen, answered, n, end = set(), set(), 0, time.monotonic() + timeout
    while (n < polls or not pids <= answered) and time.monotonic() < end:
        st, d, pid = client.get(tid)
        seen.add(d.get("result", {}).get("statusMessage"))
        answered.add(pid)
        n += 1
    return seen, answered


def web_processes(client, n, live, proc, timeout=90.0):
    """Wait until `n` distinct web processes have answered; their IDs."""
    seen = set()

    def all_up():
        pid = client.ready()
        if pid:
            seen.add(pid)
        return len(seen) >= n
    until(all_up, timeout, f"{n} web processes to answer", every=0.02, procs=[proc], live=live)
    return seen
