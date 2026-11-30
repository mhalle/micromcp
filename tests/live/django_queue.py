"""DjangoTasks against real processes, in both of the ways a Django user would
deploy it: micromcp mounted in a Django site (django_site/urls.py) under
gunicorn with three workers, and micromcp served by uvicorn directly with
Django only configured (django_site/standalone.py) under two workers. In each,
the queue is Django 6.0's Tasks framework with django-tasks-db on SQLite, and
`manage.py db_worker` runs as a separate process. Covers what
docs/design/tasks.md 12 and 13.4 promise of a real deployment: a handle at
once with no worker up, readable from every web worker; queued, running,
completed, with the work done in db_worker; a failure reported by exception
class only; a cancel acknowledged while the job runs on (Django cannot
cancel); a task outliving a restart of the web server; inline results for a
client without the extension; forged IDs and bad arguments refused.

Run: python tests/live/django_queue.py [--keep]
Needs Django 6.0 or later, django-tasks-db, gunicorn, uvicorn, and httpx;
skips without them (MICROMCP_REQUIRE=1 makes that a failure). Takes about
15 seconds.
Verified with Python 3.12.14, Django 6.1.3, django-tasks-db 0.13.0,
gunicorn 27.0.1, uvicorn 0.55.0, httpx 0.29.0."""
import os
import pathlib
import time

from _live import TASKS_EXT, Client, Live, check, finish, free_port, missing, read_everywhere, skip_if, web_processes

reasons = missing("django", "django_tasks_db", "gunicorn", "uvicorn", "httpx")
if "django is not installed" not in reasons:
    import django
    if django.VERSION < (6, 0):
        reasons.append(f"django {django.get_version()} is too old: the Tasks framework is new in 6.0")
skip_if(reasons)

SITE = pathlib.Path(__file__).resolve().parent / "django_site"
# Fixed, so every web worker signs and verifies task IDs alike. Any 32+ bytes.
SECRET_KEY = "live-suite-only-not-a-real-secret-key-0123456789abcdef"
BODIES = []


def arrangement(live, name, title, workers, web_command, path):
    print(f"\n== {title}")
    data = live.path(name)
    os.makedirs(data)
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "settings", "DJANGO_SECRET_KEY": SECRET_KEY,
           "DJANGO_DB_PATH": os.path.join(data, "db.sqlite3"),
           "PYTHONPATH": os.pathsep.join(filter(None, [str(SITE), os.environ.get("PYTHONPATH")]))}
    live.run(f"{name}-migrate", ["manage.py", "migrate", "-v", "0"], SITE, env)
    port = free_port()
    client = Client(f"http://127.0.0.1:{port}/{path}")
    client.bodies = BODIES

    def start_web():
        p = live.start(f"{name}-web", web_command(port), SITE, env)
        return p, web_processes(client, workers, live, p)

    web, pids = start_web()
    st, d, _ = client.post("server/discover")
    check("discover advertises the Tasks extension", d["result"]["capabilities"].get("extensions", {}).get(TASKS_EXT), {})
    check(f"{workers} web workers are answering", len(pids), workers)

    print("- no db_worker running yet")
    t0 = time.monotonic()
    # Two seconds of work, so "running" is seen even on a busy machine.
    st, d, _ = client.call("build_report", {"account": 7, "seconds": 2.0})
    h = d.get("result", {})
    tid = h.get("taskId")
    # With no worker, an answer at all shows the call did not wait for the job.
    check("build_report answers with a task handle at once",
          (st, h.get("resultType"), h.get("status"), h.get("statusMessage"), time.monotonic() - t0 < 5),
          (200, "task", "working", "queued", True))
    check("its ttlMs is DjangoTasks' max_age, a day", h.get("ttlMs"), 86_400_000)
    seen, answered = read_everywhere(client, tid, pids)
    check("every web worker reads it as queued", (seen, answered), ({"queued"}, pids))

    print("- starting db_worker")
    worker = live.start(f"{name}-worker", ["manage.py", "db_worker", "--interval", "0.1", "--no-startup-delay"], SITE, env)
    states, r = client.watch(tid, timeout=90)
    check("the job went queued -> running -> completed",
          states, [("working", "queued"), ("working", "running"), ("completed", None)])
    sc = r["result"]["structuredContent"]
    check("the result is the function's return value", sc["url"], "/reports/7.pdf")
    check("it ran in db_worker, not a web worker", sc["pid"], worker.pid)
    check("ttlMs is unchanged once finished", r["ttlMs"], 86_400_000)

    st, d, _ = client.call("explode", {"why": "because"})
    states, r = client.watch(d["result"]["taskId"])
    check("a failed job is completed with isError", (r["status"], r["result"].get("isError")), ("completed", True))
    check("its text names the exception class only", r["result"]["content"][0]["text"], "explode failed: RuntimeError")

    print("- cancel")
    st, d, _ = client.call("build_report", {"account": 4})
    tid3 = d["result"]["taskId"]
    st, d, _ = client.cancel(tid3)
    check("tasks/cancel is acknowledged", (st, d.get("result", {}).get("resultType")), (200, "complete"))
    states, r = client.watch(tid3)
    check("and the job runs on to completion (Django cannot cancel)",
          (r["status"], r["result"]["structuredContent"]["url"]), ("completed", "/reports/4.pdf"))

    print("- restarting the web server while a job is in flight")
    st, d, _ = client.call("build_report", {"account": 9, "fmt": "html", "seconds": 2.0})
    tid2 = d["result"]["taskId"]
    live.stop(web)
    web, new_pids = start_web()
    check("the web workers are new ones", new_pids & pids, set())
    states, r = client.watch(tid2)
    check("the task survives the restart and completes",
          (r["status"], r["result"]["structuredContent"]["url"]), ("completed", "/reports/9.html"))
    st, d, _ = client.get(tid)
    check("so does the first task's stored result",
          (d["result"]["status"], d["result"]["result"]["structuredContent"]["url"]), ("completed", "/reports/7.pdf"))

    print("- the rest")
    st, d, pid = client.call("build_report", {"account": 3, "seconds": 0.1}, declare=False)
    sc = d["result"]["structuredContent"]
    check("a client without the extension gets the result inline", (d["result"]["resultType"], sc["url"]), ("complete", "/reports/3.pdf"))
    check("run in the web worker that answered", sc["pid"], pid)

    bad = tid[:-3] + ("AAA" if not tid.endswith("AAA") else "BBB")
    a, b = client.get(bad), client.get("no-such-task")
    check("a tampered ID is not found, like an unknown one", (a[0], a[1].get("error")), (b[0], b[1].get("error")))
    check("that answer is -32602 Task not found", (b[1]["error"]["code"], b[1]["error"]["message"]), (-32602, "Task not found"))
    st, d, _ = client.call("build_report", {"account": "seven"})
    check("bad arguments are refused before anything is queued",
          (d["result"]["resultType"], d["result"].get("isError")), ("complete", True))

    live.stop(web)
    live.stop(worker)


with Live("django") as live:
    arrangement(live, "site", "micromcp in a Django site, gunicorn with 3 workers", 3,
                lambda port: ["-m", "gunicorn", "-w", "3", "-b", f"127.0.0.1:{port}", "--log-level", "warning",
                              "wsgi:application"],
                "mcp")
    arrangement(live, "standalone", "micromcp served by uvicorn, Django only configured, 2 workers", 2,
                lambda port: ["-m", "uvicorn", "standalone:app", "--host", "127.0.0.1", "--port", str(port),
                              "--workers", "2", "--log-level", "warning"],
                "")
    print()
    check(f"no response of {len(BODIES)} carried the exception message or a traceback",
          [b for b in BODIES if "SECRET-MARKER" in b or "Traceback" in b], [])

finish()
