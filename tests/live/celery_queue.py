"""CeleryTasks against real processes: uvicorn with two web processes serving
micromcp, and a separate `celery worker` process doing the work, sharing a
file-based broker and result backend (celery_app/jobs.py), so no Redis or
RabbitMQ is needed. Covers what docs/design/tasks.md 13.5 promises of a real
deployment: a handle at once with no worker up, readable from every web
process; queued, running, completed, with the work done in the worker; a
failure reported by exception class only; a queued job cancelled by revoke,
and a running one left to finish; a task outliving a restart of the web
processes; inline results for a client without the extension; forged IDs and
bad arguments refused.

Run: python tests/live/celery_queue.py [--keep]
Needs celery, uvicorn, and httpx; skips without them (MICROMCP_REQUIRE=1
makes that a failure). Takes about 20 seconds.
Verified with Python 3.12.14, celery 5.7.0 (kombu 5.7.0), uvicorn 0.53.0 and
0.55.0, httpx 0.28.1 and 0.29.0."""
import os
import pathlib
import sys
import time

from _live import TASKS_EXT, Client, Live, check, finish, free_port, missing, read_everywhere, skip_if, until, web_processes

skip_if(missing("celery", "uvicorn", "httpx"))

APP = pathlib.Path(__file__).resolve().parent / "celery_app"
# Fixed, so the web processes, the worker, and this suite agree. Any 32+ bytes.
SECRET = "live-suite-only-not-a-real-secret-0123456789"
WEB_PROCESSES = 2
WORKER = "live@suite"     # the worker's node name, to address control commands to it

with Live("celery") as live:
    settings = {"CELERY_SPOOL": live.path("spool"), "MCP_TASK_SECRET": SECRET}
    env = {**os.environ, **settings,
           "PYTHONPATH": os.pathsep.join(filter(None, [str(APP), os.environ.get("PYTHONPATH")]))}
    # The suite sends control commands (pausing the worker's consumer)
    # through the same Celery app, so they go through the same broker.
    os.environ.update(settings)
    sys.path.insert(0, str(APP))
    import jobs

    port = free_port()
    client = Client(f"http://127.0.0.1:{port}/")

    def start_web():
        p = live.start("web", ["-m", "uvicorn", "server:app", "--host", "127.0.0.1", "--port", str(port),
                               "--workers", str(WEB_PROCESSES), "--log-level", "warning"], APP, env)
        return p, web_processes(client, WEB_PROCESSES, live, p)

    web, pids = start_web()
    st, d, _ = client.post("server/discover")
    check("discover advertises the Tasks extension", d["result"]["capabilities"].get("extensions", {}).get(TASKS_EXT), {})
    check(f"{WEB_PROCESSES} web processes are answering", len(pids), WEB_PROCESSES)

    print("- no Celery worker running yet")
    t0 = time.monotonic()
    # Two seconds of work, so "running" is seen even on a busy machine.
    st, d, _ = client.call("build_report", {"account": 7, "seconds": 2.0})
    h = d.get("result", {})
    tid = h.get("taskId")
    # With no worker, an answer at all shows the call did not wait for the job.
    check("build_report answers with a task handle at once",
          (st, h.get("resultType"), h.get("status"), h.get("statusMessage"), time.monotonic() - t0 < 5),
          (200, "task", "working", "queued", True))
    check("its ttlMs is CeleryTasks' max_age, a day", h.get("ttlMs"), 86_400_000)
    seen, answered = read_everywhere(client, tid, pids)
    check("every web process reads it as queued", (seen, answered), ({"queued"}, pids))

    print("- starting a Celery worker process")
    worker = live.start("worker", ["-m", "celery", "-A", "jobs", "worker", "--pool", "solo", "-l", "warning",
                                   # Skip the startup handshake with other workers: there are none.
                                   "--without-mingle", "--without-gossip", "-n", WORKER], APP, env)
    # Watch from now on: the job is waiting, so the worker starts on it as
    # soon as it is up. (A solo worker cannot answer a ping while it works.)
    states, r = client.watch(tid, timeout=90)
    check("the job went queued -> running -> completed",
          states, [("working", "queued"), ("working", "running"), ("completed", None)])
    sc = r["result"]["structuredContent"]
    check("the result is the function's return value", sc["url"], "/reports/7.pdf")
    check("it ran in the worker process, not a web process", sc["pid"], worker.pid)
    check("ttlMs is unchanged once finished", r["ttlMs"], 86_400_000)

    st, d, _ = client.call("explode", {"why": "because"})
    states, r = client.watch(d["result"]["taskId"])
    check("a failed job is completed with isError", (r["status"], r["result"].get("isError")), ("completed", True))
    check("its text names the exception class only", r["result"]["content"][0]["text"], "explode failed: RuntimeError")

    print("- cancel")
    # A revoke reaches only a worker that is listening, and it must arrive
    # before the job does, or the job runs. So the worker stops taking jobs
    # (it still hears control messages) while the job is queued and cancelled.
    reply = jobs.app.control.cancel_consumer("celery", destination=[WORKER], reply=True, timeout=10)
    check("the worker stops taking jobs from the queue", len(reply), 1)
    st, d, _ = client.call("build_report", {"account": 2})
    queued = d["result"]["taskId"]
    st, d, _ = client.cancel(queued)
    check("tasks/cancel is acknowledged", (st, d.get("result", {}).get("resultType")), (200, "complete"))
    # The worker records the revoke in the result backend as it handles it.
    states, r = client.watch(queued)
    check("the queued job reads cancelled once the worker has the revoke", (states[-1], r.get("result")), (("cancelled", "Cancelled"), None))
    reply = jobs.app.control.add_consumer("celery", destination=[WORKER], reply=True, timeout=10)
    check("the worker takes jobs again", len(reply), 1)
    st, d, _ = client.call("build_report", {"account": 5, "seconds": 0.1})
    states, r = client.watch(d["result"]["taskId"])
    check("a job sent after it completes, so the queue has been drained", r["status"], "completed")
    st, d, _ = client.get(queued)
    check("and the cancelled job was dropped, not run", d["result"]["status"], "cancelled")

    st, d, _ = client.call("build_report", {"account": 1, "seconds": 2.0})
    busy = d["result"]["taskId"]
    until(lambda: client.get(busy)[1]["result"].get("statusMessage") == "running", 30, "the job to start")
    st, d, _ = client.cancel(busy)
    check("cancelling a running job is acknowledged", (st, d.get("result", {}).get("resultType")), (200, "complete"))
    states, r = client.watch(busy)
    check("and it runs to completion (CeleryTasks' terminate=False)",
          (r["status"], r["result"]["structuredContent"]["url"]), ("completed", "/reports/1.pdf"))

    print("- restarting the web processes while a job is in flight")
    st, d, _ = client.call("build_report", {"account": 9, "fmt": "html", "seconds": 2.0})
    tid2 = d["result"]["taskId"]
    live.stop(web)
    web, new_pids = start_web()
    check("the web processes are new ones", new_pids & pids, set())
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
    check("run in the web process that answered", sc["pid"], pid)

    bad = tid[:-3] + ("AAA" if not tid.endswith("AAA") else "BBB")
    a, b = client.get(bad), client.get("no-such-task")
    check("a tampered ID is not found, like an unknown one", (a[0], a[1].get("error")), (b[0], b[1].get("error")))
    check("that answer is -32602 Task not found", (b[1]["error"]["code"], b[1]["error"]["message"]), (-32602, "Task not found"))
    st, d, _ = client.call("build_report", {"account": "seven"})
    check("bad arguments are refused before anything is queued",
          (d["result"]["resultType"], d["result"].get("isError")), ("complete", True))
    check(f"no response of {len(client.bodies)} carried the exception message or a traceback",
          [b for b in client.bodies if "SECRET-MARKER" in b or "Traceback" in b], [])

finish()
