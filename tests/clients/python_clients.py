"""The official `mcp` 2.x client and FastMCP's client (with fastmcp-tasks)
against micromcp servers on both transports: uvicorn (ASGI) and waitress
(WSGI), each plain and with legacy="stateless", plus a pair started with
max_tasks=2 and task_timeout=2.

    python tests/clients/python_clients.py [-j JOBS]

Every check group runs in its own process (importing fastmcp_tasks switches
task support on for the whole process, and one group must run without it);
the groups are in _mcp_sdk_checks.py and _fastmcp_checks.py, the servers in
fixture_server.py.

Prerequisites, beyond micromcp: uvicorn, waitress, and the clients pinned
below. Without `mcp` 2.x the suite SKIPs; without fastmcp/fastmcp-tasks it
runs the mcp groups and SKIPs the FastMCP ones. MICROMCP_REQUIRE=1 turns
either skip, and a version that differs from a pin, into a failure.
"""
import argparse
import asyncio
import concurrent.futures
import importlib
import subprocess
import sys
import time

import _support
from _support import HERE, REQUIRE, Servers, check, missing_modules, parse_tally, skip

# The client versions this suite was verified against. To bump one: change it
# here and in the dependency group that installs the suite's clients, then run
# this file twice. FastMCP's tasks extra pulls the matching fastmcp-tasks.
PINS = {
    "mcp": "2.3.0",
    "fastmcp": "4.2.6",
    "fastmcp-tasks": "4.2.6",
}

SERVERS = {   # name: fixture_server.py arguments
    "asgi": ["--kind", "asgi"],
    "wsgi": ["--kind", "wsgi"],
    "asgi-legacy": ["--kind", "asgi", "--legacy"],
    "wsgi-legacy": ["--kind", "wsgi", "--legacy"],
    "asgi-busy": ["--kind", "asgi", "--max-tasks", "2", "--task-timeout", "2"],
    "wsgi-busy": ["--kind", "wsgi", "--max-tasks", "2", "--task-timeout", "2"],
}


def plan(fastmcp):
    """(module, group, server, extra args) for every child run."""
    runs = []
    for kind in ("asgi", "wsgi"):
        legacy = f"{kind}-legacy"
        runs += [
            ("_mcp_sdk_checks", "core", kind, ["auto"]),
            ("_mcp_sdk_checks", "core", kind, ["2026-07-28"]),
            ("_mcp_sdk_checks", "ask", kind, []),
            # The 2.x client in its legacy mode, and auto against a server
            # that also speaks the 2025 handshake.
            ("_mcp_sdk_checks", "core", legacy, ["legacy"]),
            ("_mcp_sdk_checks", "core", legacy, ["auto"]),
        ]
        if fastmcp:
            runs += [
                ("_fastmcp_checks", "core", kind, ["auto"]),
                ("_fastmcp_checks", "tasks", kind, []),
                ("_fastmcp_checks", "nocap", kind, []),
                ("_fastmcp_checks", "ask", kind, []),
                ("_fastmcp_checks", "mixed", kind, []),
                ("_fastmcp_checks", "core", legacy, ["legacy"]),
                # Modern requests to a server that also accepts the legacy handshake.
                ("_fastmcp_checks", "tasks", legacy, []),
                ("_fastmcp_checks", "mixed", legacy, ["legacy"]),
                ("_fastmcp_checks", "busy", f"{kind}-busy", []),
            ]
    return runs


def child(module, group, url, label, *extra):
    """One check group, in this process."""
    mod = importlib.import_module(module)
    asyncio.run(mod.GROUPS[group](url, label, *extra))
    return _support.tally()


def run_one(run, urls):
    module, group, server, extra = run
    cmd = [sys.executable, str(HERE / "python_clients.py"), "--child", module, group,
           urls[server], server, *extra]
    title = f"{module.strip('_').replace('_checks', '')} {group} {server} {' '.join(extra)}"
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=240, cwd=HERE,
                           stdin=subprocess.DEVNULL)
        out, err, rc = p.stdout, p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        out, err, rc = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (
            e.stdout or ""), "timed out after 240s", -1
    return title.strip(), out, err, rc, time.time() - t0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-j", "--jobs", type=int, default=4,
                    help="check groups run at once (default 4)")
    ap.add_argument("--child", nargs="+", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.child:
        return child(*a.child)

    t0 = time.time()
    gone = missing_modules("uvicorn", "waitress", "mcp")
    if gone:
        skip(f"python_clients: missing {', '.join(gone)} (see tests/clients/README.md)")
    found = _support.versions(PINS)
    if not found["mcp"].startswith("2."):
        skip(f"python_clients: needs the mcp 2.x client, found mcp {found['mcp']}")
    fastmcp = not missing_modules("fastmcp", "fastmcp_tasks")

    print("versions: " + ", ".join(f"{d} {found[d]} (pinned {v})" for d, v in PINS.items()))
    off = {d: found[d] for d, v in PINS.items() if found[d] is not None and found[d] != v}
    if off and REQUIRE:
        check("installed clients match the pins", off, {})
    elif off:
        print(f"NOTE  not the pinned versions: {off}; results may differ")
    skipped = 0
    if not fastmcp:
        what = ("FastMCP client groups: missing "
                + ", ".join(missing_modules("fastmcp", "fastmcp_tasks")))
        if REQUIRE:
            check(f"{what} (MICROMCP_REQUIRE=1)", "missing", "installed")
        else:
            print(f"SKIP  {what}; running the mcp client groups only")
            skipped = 1

    runs = plan(fastmcp)
    passed = failed = 0
    with Servers(SERVERS) as urls:
        with concurrent.futures.ThreadPoolExecutor(max(1, a.jobs)) as pool:
            for title, out, err, rc, secs in pool.map(lambda r: run_one(r, urls), runs):
                print(f"\n=== {title} ({secs:.1f}s)")
                got = parse_tally(out)
                # Its own tally line is folded into the total below.
                print(out.rstrip().rsplit("\n\n", 1)[0] if got else out.rstrip(), flush=True)
                if got is None or (rc and not got[1]):
                    print(f"  FAIL  the group crashed (exit {rc}):\n{err[-3000:]}")
                    failed += 1
                else:
                    passed += got[0]
                    failed += got[1]
    passed += _support.OK
    failed += _support.FAIL
    print(f"\n{len(runs)} groups in {time.time() - t0:.1f}s"
          + (" (FastMCP groups skipped)" if skipped else ""))
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
