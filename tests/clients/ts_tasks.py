"""The official TypeScript Tasks client, @modelcontextprotocol/ext-tasks with
@modelcontextprotocol/client, against micromcp's in-process tasks on uvicorn
(ASGI) and waitress (WSGI).

    python tests/clients/ts_tasks.py [--reinstall]

The pins are in ts/package.json, exact. When ts/node_modules is missing, or
holds other versions than the pins, this file runs
`npm install --ignore-scripts --no-audit --no-fund` there (node_modules and
package-lock.json are git-ignored). The servers run in the interpreter that
runs this file (micromcp, uvicorn, waitress); the checks are in ts/client.mjs.

Needs node >= 20 and npm on PATH, and the network for the first install.
Without them the suite SKIPs; MICROMCP_REQUIRE=1 makes that a failure.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys

from _support import HERE, Servers, missing_modules, parse_tally, run_logged, skip

TS = HERE / "ts"
NODE_MAJOR = 20          # the packages' engines field


def pins():
    return json.loads((TS / "package.json").read_text())["dependencies"]


def installed(name):
    try:
        return json.loads((TS / "node_modules" / name / "package.json").read_text())["version"]
    except (OSError, ValueError, KeyError):
        return None


def ensure_modules(npm, reinstall):
    want = pins()
    if not reinstall and all(installed(n) == v for n, v in want.items()):
        return
    print(f"installing {', '.join(f'{n}@{v}' for n, v in want.items())} into ts/node_modules",
          flush=True)
    if reinstall:
        shutil.rmtree(TS / "node_modules", ignore_errors=True)
    # --ignore-scripts: nothing from the registry runs at install time.
    p = subprocess.run([npm, "install", "--ignore-scripts", "--no-audit", "--no-fund",
                        "--loglevel=error"], cwd=TS, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=600)
    if p.returncode:
        skip(f"ts_tasks: npm install failed (no network?): {(p.stderr or p.stdout).strip()[-800:]}")
    off = {n: installed(n) for n, v in want.items() if installed(n) != v}
    if off:
        skip(f"ts_tasks: npm installed other versions than the pins: {off}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reinstall", action="store_true", help="delete and reinstall node_modules")
    a = ap.parse_args()
    node, npm = shutil.which("node"), shutil.which("npm")
    gone = missing_modules("uvicorn", "waitress") + [
        f"{n} (on PATH)" for n, p in (("node", node), ("npm", npm)) if not p]
    if gone:
        skip(f"ts_tasks: missing {', '.join(gone)} (see tests/clients/README.md)")
    v = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip()
    if int(v.lstrip("v").split(".")[0] or 0) < NODE_MAJOR:
        skip(f"ts_tasks: needs node >= {NODE_MAJOR}, found {v}")
    ensure_modules(npm, a.reinstall)
    print(f"node {v}; " + ", ".join(f"{n} {installed(n)}" for n in pins()), flush=True)

    specs = {"asgi": ["--app", "tasks", "--kind", "asgi"],
             "wsgi": ["--app", "tasks", "--kind", "wsgi"]}
    with Servers(specs) as urls:
        rc, out = run_logged([node, str(TS / "client.mjs"), *(f"{k}={u}" for k, u in urls.items())],
                             timeout=300, cwd=TS, env={**os.environ, "NODE_NO_WARNINGS": "1"})
    got = parse_tally(out)
    if got is None:
        print(f"  FAIL  the client crashed (exit {rc})\n\n0 passed, 1 failed")
        return 1
    return 1 if rc or got[1] else 0


if __name__ == "__main__":
    sys.exit(main())
