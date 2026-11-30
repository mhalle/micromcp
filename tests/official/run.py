"""Run the official MCP conformance suite against micromcp, and check the result
against the baseline of failures we expect.

    python tests/official/run.py                      # every scenario, ASGI and WSGI
    python tests/official/run.py --transport wsgi     # one transport
    python tests/official/run.py tools-list caching   # only these scenarios

The suite (modelcontextprotocol/conformance) is a Node program, fetched by
`npx` at the version pinned in SUITE below. It drives server.py, served by
uvicorn (ASGI) or waitress (WSGI), and the run passes when exactly the
scenarios in expected_failures.json fail: a new failure fails the run, and so
does a baseline entry that now passes, so the baseline cannot go stale.

Without node/npx, the server packages, or the network for the first fetch,
this prints SKIP and exits 0; with MICROMCP_REQUIRE=1 (CI) that is a failure.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

# The one place the suite's version is named. Bump it here, run, and update
# expected_failures.json to match (README.md says how).
SUITE = "@modelcontextprotocol/conformance@0.2.0-alpha.12"
# The wire version the core scenarios run at. Extension scenarios (tasks-*,
# sep-2640-*) are listed as "[extension]" and take no --spec-version: the
# harness picks their wire itself.
SPEC_VERSION = "2026-07-28"
SCENARIO_TIMEOUT = 180     # seconds; the suite's own per-scenario limit is 30
FETCH_TIMEOUT = 300

HERE = pathlib.Path(__file__).resolve().parent
SERVER = HERE / "server.py"
BASELINE = HERE / "expected_failures.json"
TRANSPORTS = ("asgi", "wsgi")
SERVER_PACKAGE = {"asgi": "uvicorn", "wsgi": "waitress"}

REQUIRE = os.environ.get("MICROMCP_REQUIRE") == "1"
# The version is exact, so a cached copy is never stale: prefer it, and the
# suite runs without a registry round trip per scenario, or any network once
# fetched. No update notice in every captured log, either.
NPM_ENV = {**os.environ, "npm_config_prefer_offline": "true",
           "npm_config_update_notifier": "false"}


# Set on Ctrl-C: each transport's worker stops after its current scenario and
# shuts its server down, rather than leaving it running behind us.
STOP = threading.Event()


class Missing(Exception):
    """A prerequisite is not available (not a failure of micromcp)."""


def skip_or_fail(what: str) -> int:
    if REQUIRE:
        print(f"FAIL  official conformance suite: {what} (MICROMCP_REQUIRE=1)")
        return 1
    print(f"SKIP  official conformance suite: {what}")
    return 0


def suite(*args: str, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(["npx", "--yes", SUITE, *args], env=NPM_ENV, capture_output=True,
                          text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def list_scenarios() -> tuple[list[str], set[str]]:
    """Every server scenario this run covers, in the suite's order (the
    extension scenarios first, then the core ones that apply at SPEC_VERSION),
    and which of them are extensions. The first call also fetches the suite,
    so its failure means we have no suite."""
    pattern = re.compile(r"^\s+- ([a-z0-9-]+) \[([^\]]*)\]")

    def parse(out: str) -> list[tuple[str, str]]:
        return [m.groups() for m in map(pattern.match, out.splitlines()) if m]

    try:
        got = suite("list", "--server", timeout=FETCH_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise Missing(f"fetching {SUITE} timed out (no network?)") from exc
    if got.returncode != 0 or not parse(got.stdout):
        # npm puts the error code first (ECONNREFUSED, ENOTFOUND, E404).
        head = (got.stderr.strip() or got.stdout.strip()).splitlines()[:2]
        raise Missing(f"could not fetch {SUITE} (no network?): {' | '.join(head)}")
    extensions = [n for n, tags in parse(got.stdout) if tags == "extension"]
    core = suite("list", "--server", "--spec-version", SPEC_VERSION, timeout=60)
    if core.returncode != 0:
        raise RuntimeError(f"{SUITE} list --spec-version failed: {core.stderr.strip()}")
    return extensions + [n for n, tags in parse(core.stdout) if tags != "extension"], \
        set(extensions)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_transport(transport: str, scenarios: list[str], extensions: set[str],
                  out: pathlib.Path, results: dict) -> None:
    """Serve server.py on one transport and run each scenario against it,
    filling results[(transport, scenario)]. Always stops the server."""
    out.mkdir(parents=True, exist_ok=True)
    port = free_port()
    url = f"http://127.0.0.1:{port}/mcp"
    log = open(out / "server.log", "w")
    server = subprocess.Popen([sys.executable, str(SERVER), "--transport", transport,
                               "--port", str(port)], stdout=log, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, cwd=HERE)
    try:
        deadline = time.monotonic() + 30
        while True:
            if server.poll() is not None:
                raise RuntimeError(f"{transport} server exited with {server.returncode}:\n"
                                   + (out / "server.log").read_text()[-2000:])
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"{transport} server did not listen on {port}") from None
                time.sleep(0.1)
        for name in scenarios:
            if STOP.is_set():
                break
            results[(transport, name)] = run_scenario(name, url, name in extensions,
                                                      out / name)
            r = results[(transport, name)]
            print(f"  .. {transport} {name}: {r['result']}", file=sys.stderr, flush=True)
    finally:
        server.terminate()
        try:
            server.wait(10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
        log.close()


def run_scenario(name: str, url: str, extension: bool, out: pathlib.Path) -> dict:
    """One scenario's outcome: pass, fail, skipped (the harness ran no check),
    or error (it never produced results), with the failing check IDs."""
    args = ["server", "--url", url, "--scenario", name, "-o", str(out)]
    if not extension:
        args += ["--spec-version", SPEC_VERSION]
    try:
        got = suite(*args, timeout=SCENARIO_TIMEOUT)
        text, code = got.stdout + got.stderr, got.returncode
    except subprocess.TimeoutExpired:
        return {"result": "error", "failed": [], "counts": "", "note": "timed out"}
    (out.parent / f"{name}.txt").write_text(text)
    files = glob.glob(str(out / "*" / "checks.json"))
    if len(files) != 1:
        last = text.strip().splitlines()[-1:] or ["no output"]
        return {"result": "error", "failed": [], "counts": "",
                "note": f"exit {code}, {len(files)} checks.json; {last[0][:90]}"}
    checks = json.loads(pathlib.Path(files[0]).read_text())
    status = [c.get("status") for c in checks]
    failed = [c.get("id", "?") for c in checks if c.get("status") == "FAILURE"]
    # Checks passed (warnings included) out of those the harness ran or skipped.
    counts = f"{status.count('SUCCESS') + status.count('WARNING')}/{len(status)}"
    if failed:
        result = "fail"
    elif code != 0:
        # The suite exits non-zero only for failures; anything else is a
        # crash we must not count as a pass.
        return {"result": "error", "failed": [], "counts": counts, "note": f"exit {code}"}
    elif status.count("SUCCESS") + status.count("WARNING") == 0:
        result = "skipped"
    else:
        result = "pass"
    messages = {c.get("id"): (c.get("errorMessage") or c.get("description") or "")
                for c in checks if c.get("status") == "FAILURE"}
    return {"result": result, "failed": failed, "counts": counts, "messages": messages}


def load_baseline() -> dict:
    data = json.loads(BASELINE.read_text())
    if data.get("suite") != SUITE:
        # The baseline describes one version of the suite; after a bump it
        # must be reviewed, not silently carried over.
        raise SystemExit(f"FAIL  {BASELINE.name} was recorded for {data.get('suite')}, "
                         f"but SUITE is {SUITE}: rerun, review, and update its \"suite\"")
    entries = data["expected_failures"]
    for name, e in entries.items():
        for key in ("transports", "reason", "documented", "checks"):
            if key not in e:
                raise SystemExit(f"{BASELINE.name}: {name} has no {key!r}")
        bad = set(e["transports"]) - set(TRANSPORTS)
        if bad:
            raise SystemExit(f"{BASELINE.name}: {name} names unknown transports {sorted(bad)}")
    return entries


def judge(transport: str, name: str, r: dict, baseline: dict) -> tuple[bool, str]:
    """(ok, verdict) for one scenario against the baseline."""
    entry = baseline.get(name)
    expected = entry is not None and transport in entry["transports"]
    if r["result"] == "error":
        return False, f"error: {r.get('note', '')}"
    if r["result"] == "skipped":
        if expected:
            return False, "stale baseline: expected to fail, but the harness skipped it"
        return True, "skipped by the harness"
    if r["result"] == "pass":
        if expected:
            return False, "stale baseline: expected to fail, now passes; remove its entry"
        return True, ""
    if not expected:
        return False, "unexpected failure: " + ", ".join(r["failed"])
    # Expected to fail: the failing checks must be exactly the recorded ones,
    # so a new failure inside a baselined scenario cannot hide behind it.
    new = sorted(set(r["failed"]) - set(entry["checks"]))
    gone = sorted(set(entry["checks"]) - set(r["failed"]))
    if new:
        return False, "unexpected failing checks: " + ", ".join(new)
    if gone:
        return False, "stale baseline: these checks now pass: " + ", ".join(gone)
    return True, "expected: " + entry["reason"]


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the official MCP conformance suite.")
    ap.add_argument("scenarios", nargs="*", help="only these scenarios (default: all)")
    ap.add_argument("--transport", choices=[*TRANSPORTS, "both"], default="both")
    ap.add_argument("--output", type=pathlib.Path,
                    help="keep the suite's results here (default: a temporary directory)")
    a = ap.parse_args()
    transports = list(TRANSPORTS) if a.transport == "both" else [a.transport]

    for tool in ("node", "npx"):
        if shutil.which(tool) is None:
            return skip_or_fail(f"{tool} is not installed")
    for t in transports:
        try:
            __import__(SERVER_PACKAGE[t])
        except ImportError:
            return skip_or_fail(f"{SERVER_PACKAGE[t]} is not installed ({t} transport)")

    baseline = load_baseline()
    t0 = time.monotonic()
    try:
        listed, extensions = list_scenarios()
    except Missing as exc:
        return skip_or_fail(str(exc))
    fetched = time.monotonic() - t0
    print(f"{SUITE}, {len(listed)} server scenarios (listed in {fetched:.1f}s)")

    unknown = [s for s in a.scenarios if s not in listed]
    scenarios = a.scenarios or listed
    ok = fail = 0
    for s in unknown:
        print(f"  FAIL  {s}: not a scenario in {SUITE}")
        fail += 1
    scenarios = [s for s in scenarios if s not in unknown]
    if not a.scenarios:
        # A baseline entry for a scenario the suite no longer has is stale.
        for name in sorted(set(baseline) - set(listed)):
            print(f"  FAIL  {name}: stale baseline: {SUITE} has no such scenario")
            fail += 1

    results: dict = {}
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="micromcp-official-") as tmp:
        root = a.output.resolve() if a.output else pathlib.Path(tmp)

        def worker(t):
            try:
                run_transport(t, scenarios, extensions, root / t, results)
            except Exception as exc:     # reported below; never leaves a server running
                errors.append(f"{t}: {exc}")

        threads = [threading.Thread(target=worker, args=(t,)) for t in transports]
        for th in threads:
            th.start()
        try:
            for th in threads:
                th.join()
        except KeyboardInterrupt:
            STOP.set()
            print("\ninterrupted: stopping the servers", file=sys.stderr)
            for th in threads:
                th.join()
            return 130

    for e in errors:
        print(f"  FAIL  {e}")
        fail += 1
    for t in transports:
        print(f"\n{t}:")
        tally = {"pass": 0, "fail": 0, "skipped": 0, "error": 0}
        for name in scenarios:
            r = results.get((t, name))
            if r is None:
                r = {"result": "error", "failed": [], "counts": "", "note": "no result"}
            tally[r["result"]] += 1
            good, verdict = judge(t, name, r, baseline)
            ok += good
            fail += not good
            label = "PASS" if good else "FAIL"
            if r["result"] == "skipped" and good:
                label = "SKIP"
            line = f"  {label}  {name:46} {r['result']:7} {r['counts']:>5}"
            if verdict:
                line += f"  {verdict}"
            print(line)
            if not good:
                for cid, msg in r.get("messages", {}).items():
                    print(f"          {cid}: {str(msg)[:150]}")
        print(f"  {t}: {tally['pass']} pass, {tally['fail']} fail, {tally['skipped']} skipped "
              f"by the harness, {tally['error']} error")

    print(f"\n{ok} passed, {fail} failed in {time.monotonic() - t0:.1f}s "
          f"(suite fetch and listing {fetched:.1f}s)")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
