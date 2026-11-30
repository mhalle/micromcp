"""The OLD official Python client, `mcp` 1.x (the 2025 handshake era), against
micromcp servers built with legacy="stateless", on uvicorn (ASGI) and
waitress (WSGI).

    python tests/clients/legacy_v1.py [--fresh]

mcp 1.x cannot be installed beside mcp 2.x, so the client runs in its own
virtual environment, which this file builds with `uv` the first time (into
tests/clients/.cache/, git-ignored; --fresh rebuilds it). The servers run in
the interpreter that runs this file, which needs micromcp, uvicorn, and
waitress; the checks themselves are in legacy_v1_client.py.

Needs `uv` on PATH, and the network for the first build. Without either the
suite SKIPs; MICROMCP_REQUIRE=1 makes that a failure.
"""
import argparse
import os
import shutil
import subprocess
import sys
import time

from _support import HERE, Servers, missing_modules, parse_tally, run_logged, skip

# The client this suite pins. To bump: change it here (the environment is
# rebuilt on the next run, since its directory name carries the pin), then run
# this file twice.
MCP_V1 = "1.30.0"
PYTHON = "3.12"

ENV_DIR = HERE / ".cache" / f"mcp-{MCP_V1}-py{PYTHON}"
CLIENT = HERE / "legacy_v1_client.py"


def env_python(root):
    return root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def ensure_env(uv, fresh):
    """The isolated client environment, built once. Built beside its final
    place and renamed into it, so an interrupted build is never mistaken for
    a finished one."""
    ready = ENV_DIR / ".micromcp-ready"
    if fresh and ENV_DIR.exists():
        shutil.rmtree(ENV_DIR)
    if ready.exists() and env_python(ENV_DIR).exists():
        return env_python(ENV_DIR)
    shutil.rmtree(ENV_DIR, ignore_errors=True)
    tmp = ENV_DIR.with_name(ENV_DIR.name + f".building-{os.getpid()}")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.parent.mkdir(parents=True, exist_ok=True)
    # No project, no config, no inherited venv: this environment must hold
    # mcp 1.x and its own dependencies only, whatever the repo's uv setup.
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
    steps = [
        [uv, "venv", "--no-project", "--no-config", "--python", PYTHON, "--quiet", str(tmp)],
        [uv, "pip", "install", "--no-config", "--quiet", "--python", str(env_python(tmp)),
         f"mcp=={MCP_V1}"],
    ]
    print(f"building the mcp {MCP_V1} client environment in {ENV_DIR.relative_to(HERE)}",
          flush=True)
    for cmd in steps:
        p = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=tmp.parent,
                           stdin=subprocess.DEVNULL, timeout=600)
        if p.returncode:
            shutil.rmtree(tmp, ignore_errors=True)
            skip(f"legacy_v1: could not build the mcp {MCP_V1} environment (no network?): "
                 f"{' '.join(cmd[:3])} said: {(p.stderr or p.stdout).strip()[-800:]}")
    (tmp / ".micromcp-ready").write_text(f"mcp=={MCP_V1}\n")
    try:
        tmp.rename(ENV_DIR)
    except OSError:              # another run finished first; use its environment
        shutil.rmtree(tmp, ignore_errors=True)
    return env_python(ENV_DIR)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh", action="store_true", help="rebuild the client environment")
    a = ap.parse_args()
    t0 = time.time()
    uv = shutil.which("uv")
    gone = missing_modules("uvicorn", "waitress") + ([] if uv else ["uv (on PATH)"])
    if gone:
        skip(f"legacy_v1: missing {', '.join(gone)} (see tests/clients/README.md)")
    python = ensure_env(uv, a.fresh)
    print(f"client environment ready ({time.time() - t0:.1f}s)", flush=True)

    specs = {"asgi-legacy": ["--kind", "asgi", "--legacy"],
             "wsgi-legacy": ["--kind", "wsgi", "--legacy"]}
    with Servers(specs) as urls:
        # -I: the client sees only its own environment, not this directory or
        # PYTHON* variables from the repo's environment.
        rc, out = run_logged([str(python), "-I", str(CLIENT),
                              *(f"{k}={v}" for k, v in urls.items())], timeout=300, cwd=HERE)
    got = parse_tally(out)
    if got is None:
        print(f"  FAIL  the client crashed (exit {rc})\n\n0 passed, 1 failed")
        return 1
    return 1 if rc or got[1] else 0


if __name__ == "__main__":
    sys.exit(main())
