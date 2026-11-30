// The official TypeScript Tasks client (@modelcontextprotocol/ext-tasks) against
// micromcp's in-process tasks; run through ../ts_tasks.py, which installs the
// pinned packages and starts the servers ("tasks" app of fixture_server.py).
//
//     node client.mjs LABEL=URL [LABEL=URL ...]
//
// The package decides every request body and parses every response with its own
// V2 schemas; this file only supplies the HTTP hop (the "port"), framed the way
// the package's own SDK adapter frames V2 requests.
import { withTasks, resultFromTaskOutcome } from "@modelcontextprotocol/ext-tasks/client";

const PROTOCOL = "2026-07-28";
const TASKS = "io.modelcontextprotocol/tasks";
let nextId = 1, wire = [];
let OK = 0, FAIL = 0, PREFIX = "";
function check(label, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want), good = g === w;
  good ? OK++ : FAIL++;
  console.log(`  ${good ? "PASS" : "FAIL"}  ${PREFIX}${label}` + (good ? "" : `\n        got  ${g}\n        want ${w}`));
}
async function post(url, request, extraHeaders = {}, declare = true, accept = "application/json, text/event-stream") {
  const params = request.params ?? {};
  const meta = { ...(params._meta ?? {}),
    "io.modelcontextprotocol/protocolVersion": PROTOCOL,
    "io.modelcontextprotocol/clientInfo": { name: "ext-tasks-interop", version: "0" },
    "io.modelcontextprotocol/clientCapabilities": declare ? { extensions: { [TASKS]: {} } } : {} };
  const body = { jsonrpc: "2.0", id: nextId++, ...request, params: { ...params, _meta: meta } };
  const headers = { "Content-Type": "application/json", "Accept": accept,
    "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": body.method, ...extraHeaders };
  if (body.method === "tools/call" && !("Mcp-Name" in headers)) headers["Mcp-Name"] = params.name;
  const r = await fetch(url, { method: "POST", headers, body: JSON.stringify(body) });
  const j = await r.json();
  wire.push({ method: body.method, status: r.status, type: r.headers.get("content-type"),
              resultType: j.result?.resultType, taskStatus: j.result?.status, error: j.error?.code });
  return j;
}
function port(url, capabilities) {
  return {
    endpointId: url,
    taskCapabilities: { generation: "v2", capabilities },
    async dispatch(request, options) {
      const j = await post(url, request, options?.context?.headers ?? {});
      return "error" in j ? { kind: "error", error: j.error } : { kind: "result", result: j.result };
    },
    onServerRequest() { return () => {}; },
    onNotification() { return () => {}; },
    onInvalidated() { return () => {}; },
    invalidated: false,
  };
}
async function run(label, url) {
  console.log(`\n— ${label} —`);
  PREFIX = `[ext-tasks ${label}] `;
  const d = await post(url, { method: "server/discover", params: {} });
  const caps = d.result.capabilities.extensions?.[TASKS];
  check("server/discover advertises the Tasks extension", caps, {});
  const session = withTasks(port(url, caps));
  check("session reports execution and cancellation", [session.capabilities.execution, session.capabilities.cancellation], [true, true]);

  // 1. a task that completes, with status messages on the way
  wire = [];
  let ex = await session.callTool("render", { frames: 6 });
  check("render: the client sees a task", ex.kind, "task");
  const seen = [];
  let s = await ex.settle({ onEvent: (e) => { if (e.type === "task") seen.push([e.task.status, e.task.statusMessage]); } });
  check("render: outcome completed", s.outcome.status, "completed");
  const res = resultFromTaskOutcome(s.outcome);
  check("render: structured result", res.structuredContent, { frames: 6, as_task: true });
  check("render: not an error", res.isError ?? false, false);
  check("render: a status message was observed", seen.some(([st, m]) => st === "working" && /^frame \d of 6$/.test(m ?? "")), true);
  check("render: last task view completed", s.lastTask?.status, "completed");
  check("render: every HTTP answer was JSON 200", wire.every((w) => w.status === 200 && w.type === "application/json"), true);
  check("render: the client listed tools first, to learn their declarations", wire[0]?.method, "tools/list");
  check("render: tools/call answered resultType task", wire.find((w) => w.method === "tools/call"), { method: "tools/call", status: 200, type: "application/json", resultType: "task", taskStatus: "working" });
  check("render: polled tasks/get", wire.filter((w) => w.method === "tasks/get").length >= 2, true);

  // 2. ordinary exception -> completed with isError
  ex = await session.callTool("boom", {});
  s = await ex.settle();
  check("boom: completed (tool error is not a failed task)", s.outcome.status, "completed");
  check("boom: isError with the text", [s.outcome.result?.isError, s.outcome.result?.content?.[0]?.text], [true, "kaboom"]);

  // 3. JSON-RPC error -> failed
  ex = await session.callTool("rpc_fail", {});
  s = await ex.settle();
  check("rpc_fail: failed", s.outcome.status, "failed");
  check("rpc_fail: carries the error", /backend unavailable/.test(String(s.outcome.error?.message ?? s.outcome.error)), true);
  let threw = null; try { resultFromTaskOutcome(s.outcome); } catch (e) { threw = e.constructor.name; }
  check("rpc_fail: resultFromTaskOutcome throws", threw !== null, true);

  // 4. cancel an async task
  ex = await session.callTool("forever", {});
  check("forever: a task", ex.kind, "task");
  await new Promise((r) => setTimeout(r, 150));
  await ex.cancel();
  s = await ex.settle();
  check("forever: cancelled", s.outcome.status, "cancelled");

  // 5. cancel a sync task through the session API
  ex = await session.callTool("crunch", {});
  const tid = ex.handle.taskId;
  await new Promise((r) => setTimeout(r, 150));
  await session.cancelTask(tid);
  s = await ex.settle();
  check("crunch: cancelled", s.outcome.status, "cancelled");

  // 6. task controller: snapshot of a finished task, and a second read of its result
  ex = await session.callTool("render", { frames: 1 });
  const id2 = ex.handle.taskId;
  await ex.settle({ close: false });
  const ctl = session.task(id2);
  const snap = await ctl.snapshot();
  check("controller: snapshot completed", snap.status, "completed");
  check("controller: retention is a positive number of ms", typeof snap.retentionMs === "number" && snap.retentionMs > 0, true);
  check("controller: poll interval is what the server set", snap.suggestedPollIntervalMs, 100);
  const again = await ctl.result();
  check("controller: result can be read again", again.status === "completed" && again.result.structuredContent.frames, 1);

  // 7. recovery: serialize a running task's reference, resume it in a new session
  ex = await session.callTool("render", { frames: 4 });
  const ref = ex.serializeReference();
  await ex.detach();
  const session2 = withTasks(port(url, caps));
  const resumed = await session2.resumeTask(JSON.parse(JSON.stringify(ref)));
  s = await resumed.settle();
  check("resume: completed in a second session", [s.outcome.status, s.outcome.result?.structuredContent?.frames], ["completed", 4]);
  await session2.close();

  // 8. task="required"
  ex = await session.callTool("must_task", { n: 21 });
  s = await ex.settle();
  check("must_task: runs as a task", [ex.kind, s.outcome.result?.structuredContent], ["task", { n: 42 }]);

  // 9. a tool without task= is immediate through the same API
  ex = await session.callTool("plain", { x: 1 });
  s = await ex.settle();
  check("plain: immediate", [ex.kind, s.outcome.status, s.outcome.result?.structuredContent], ["immediate", "completed", { x: 2 }]);

  // 10. unknown task through the controller
  let err = null; try { await session.task("no-such-task").snapshot(); } catch (e) { err = e; }
  check("unknown task: the client surfaces an error", err !== null, true);

  // 11. bad arguments answer at once, as an immediate isError result
  ex = await session.callTool("render", { frames: "many" });
  s = await ex.settle();
  check("bad arguments: immediate isError", [ex.kind, s.outcome.result?.isError], ["immediate", true]);

  // 12. a client that does not declare the extension: inline, and -32021 for must_task
  let j = await post(url, { method: "tools/call", params: { name: "render", arguments: { frames: 1 } } }, {}, false, "application/json");
  check("undeclared: render answers inline", [j.result?.resultType, j.result?.structuredContent], ["complete", { frames: 1, as_task: false }]);
  j = await post(url, { method: "tools/call", params: { name: "must_task", arguments: { n: 1 } } }, {}, false);
  check("undeclared: must_task is -32021", j.error?.code, -32021);
  await session.close();
}
for (const arg of process.argv.slice(2)) {
  const i = arg.indexOf("=");
  try {
    await run(arg.slice(0, i), arg.slice(i + 1));
  } catch (e) {
    // One server's crash is a failure, not the end: the next one still runs.
    check(`${arg.slice(0, i)}: ran to the end`, String(e?.stack ?? e).slice(0, 400), "ran");
  }
}
console.log(`\n${OK} passed, ${FAIL} failed`);
process.exit(FAIL ? 1 : 0);
