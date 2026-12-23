#!/usr/bin/env node
// Test of services/mux/mux.mjs against tests/fake-mcp-server.mjs (fetch only, Node >= 18).
// Proves that many concurrent sessions are served by a fixed number of shared MCP server
// processes, with progress, cancellation, restart after a crash and a bounded session count, and
// that sessions never expire: an id lost by the mux (restart, eviction) works again.
//
//   cd services/mux && npm ci && node ../../tests/test_mux.mjs
import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const LOG = join(mkdtempSync(join(tmpdir(), "mux-")), "fake.log");
writeFileSync(LOG, "");
const SESSIONS = 50;
let passed = 0, failed = 0;
const check = (name, cond, detail = "") => {
  cond ? passed++ : failed++;
  console.log(`${cond ? "PASS" : "FAIL"}  ${name}${cond ? "" : `  -> ${typeof detail === "string" ? detail : JSON.stringify(detail)}`}`);
};
const port = await new Promise((r) => { const s = createServer().listen(0, () => { const p = s.address().port; s.close(() => r(p)); }); });
const URL_ = `http://127.0.0.1:${port}/x/mcp`;
const lines = () => readFileSync(LOG, "utf8").split("\n").filter(Boolean);

const startMux = (env = {}) => spawn(process.execPath, [join(ROOT, "services/mux/mux.mjs"), "--port", String(port), "--path", "/x/mcp",
  "--health", "/x/healthz", "--", process.execPath, join(ROOT, "tests/fake-mcp-server.mjs")],
  { env: { ...process.env, FAKE_LOG: LOG, MUX_BACKENDS: "2", MUX_MAX_SESSIONS: "60", MUX_KEEPALIVE_MS: "150", ...env },
    stdio: ["ignore", "inherit", "inherit"] });
let mux = startMux();

async function health() {
  const r = await fetch(`http://127.0.0.1:${port}/x/healthz`);
  return { code: r.status, ...(await r.json()) };
}

async function post(sid, body, extra = {}) {
  const headers = { "content-type": "application/json", accept: "application/json, text/event-stream",
                    "mcp-protocol-version": "2025-06-18", ...extra };
  if (sid) headers["mcp-session-id"] = sid;
  const r = await fetch(URL_, { method: "POST", headers, body: JSON.stringify(body) });
  const raw = await r.text();
  const messages = (r.headers.get("content-type") || "").includes("text/event-stream")
    ? raw.split("\n").filter((l) => l.startsWith("data:")).map((l) => JSON.parse(l.slice(5)))
    : raw ? [JSON.parse(raw)] : [];
  return { status: r.status, sid: r.headers.get("mcp-session-id") || sid, messages,
           result: messages.find((m) => m.id === body.id) };
}

async function session(capabilities = {}) {
  const init = await post(null, { jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-06-18", capabilities, clientInfo: { name: "test", version: "1" } } });
  if (init.status !== 200) throw new Error(`initialize -> ${init.status}`);
  await post(init.sid, { jsonrpc: "2.0", method: "notifications/initialized" });
  return init;
}
const call = (sid, name, id = 2, meta) =>
  post(sid, { jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: {}, ...(meta ? { _meta: meta } : {}) } });
async function ready() {
  for (let i = 0; i < 100; i++) {
    try { if ((await health()).code === 200) return; } catch {}
    await new Promise((r) => setTimeout(r, 100));
  }
}
async function restart(env) {
  mux.kill("SIGTERM");
  await new Promise((r) => mux.once("exit", r));
  mux = startMux(env);
  await ready();
}
const remove = (sid, extra = {}) => fetch(URL_, { method: "DELETE",
  headers: { "mcp-session-id": sid, "mcp-protocol-version": "2025-06-18", ...extra } }).then((r) => r.status);
/** Opens the GET stream of a session, reads it for `ms`, then leaves. */
async function stream(sid, ms) {
  const ctl = new AbortController();
  const r = await fetch(URL_, { headers: { accept: "text/event-stream", "mcp-session-id": sid }, signal: ctl.signal });
  let text = "";
  setTimeout(() => ctl.abort(), ms);
  try { for await (const chunk of r.body) text += Buffer.from(chunk).toString(); } catch {}
  return { status: r.status, text };
}
const textOf = (r) => r.result?.result?.content?.[0]?.text;

try {
  await ready();
  check("health answers once the first MCP server process is up", (await health()).code === 200);

  const init = await session();
  check("initialize returns the MCP server's own name, version and instructions",
    init.result?.result?.serverInfo?.name === "fake-mcp" && init.result.result.instructions === "fake instructions", init.result);

  // 50 sessions at once, each with a 500 ms tool call.
  const t0 = Date.now();
  const all = await Promise.all(Array.from({ length: SESSIONS }, async () => {
    const s = await session();
    const [slow, pid] = await Promise.all([call(s.sid, "slow", 2), call(s.sid, "pid", 3)]);
    return { sid: s.sid, slow: textOf(slow), pid: textOf(pid) };
  }));
  const elapsed = Date.now() - t0;
  check(`${SESSIONS} concurrent sessions all answered`, all.every((r) => r.slow === "slow done" && r.pid), all.find((r) => r.slow !== "slow done"));
  check(`${SESSIONS} slow calls ran in parallel (${elapsed} ms)`, elapsed < 5000, elapsed);
  const pids = new Set(all.map((r) => r.pid));
  check(`served by the 2 shared MCP processes only (${pids.size})`, pids.size <= 2 && lines().filter((l) => l.startsWith("start")).length === 2, lines());
  check("all sessions distinct", new Set(all.map((r) => r.sid)).size === SESSIONS);

  const listed = await post(init.sid, { jsonrpc: "2.0", id: 4, method: "tools/list" });
  check("tools/list relayed", listed.result?.result?.tools?.length === 6, listed.result);

  const prog = await call(init.sid, "progress", 5, { progressToken: "tok-1" });
  const notes = prog.messages.filter((m) => m.method === "notifications/progress");
  check("progress relayed to the client with its own token", notes.length === 3 && notes.every((n) => n.params.progressToken === "tok-1"), prog.messages);
  check("progress call answered", textOf(prog) === "progress done");

  // Cancellation: the client cancels its call, the MCP process is told.
  const waiting = call(init.sid, "wait", 6);
  await new Promise((r) => setTimeout(r, 200));
  await post(init.sid, { jsonrpc: "2.0", method: "notifications/cancelled", params: { requestId: 6, reason: "test" } });
  await Promise.race([waiting, new Promise((r) => setTimeout(r, 1000))]);
  await new Promise((r) => setTimeout(r, 200));
  check("cancellation forwarded to the MCP server process", lines().some((l) => l.startsWith("cancelled")), lines());

  // Crash: the call fails, the process is restarted, the session keeps working.
  const starts = lines().filter((l) => l.startsWith("start")).length;
  const crashed = await call(init.sid, "crash", 7);
  check("call on a crashing MCP process gets a JSON-RPC error", !!crashed.result?.error, crashed.messages);
  check("same session still works meanwhile (other shared process)", !!textOf(await call(init.sid, "pid", 8)));
  await new Promise((r) => setTimeout(r, 2500));
  const h0 = await health();
  check("crashed process restarted automatically",
    lines().filter((l) => l.startsWith("start")).length === starts + 1 && h0.backends.every((b) => b.running), [lines(), h0]);

  const unknown = await call("no-such-session", "pid");
  check("malformed session id refused (404, client re-initializes)", unknown.status === 404);
  const get = await fetch(URL_, { headers: { accept: "text/event-stream" } });
  check("GET without session -> 400", get.status === 400);
  const notInit = await post(null, { jsonrpc: "2.0", id: 1, method: "tools/list" });
  check("request without session that is not initialize -> 400", notInit.status === 400);

  // Session cap (60): 20 more sessions evict the oldest idle ones.
  const extra = await Promise.all(Array.from({ length: 20 }, () => session()));
  check("sessions beyond the cap still open", extra.every((s) => s.status === 200));
  const h = await health();
  check(`open sessions bounded by MUX_MAX_SESSIONS (${h.sessions})`, h.sessions <= 60, h);
  const statuses = await Promise.all(all.map((r, i) => call(r.sid, "pid", 30 + i).then((x) => x.status)));
  check("evicted sessions come back under the same id", statuses.every((st) => st === 200), statuses);
  check("still bounded afterwards", (await health()).sessions <= 60, await health());

  // End of a session: by its client it is final, by gate (X-Mux-Evict) it is not.
  check("DELETE ends a session", (await remove(extra[0].sid)) === 200 && (await call(extra[0].sid, "pid")).status === 404);
  check("its GET stream is refused too", (await stream(extra[0].sid, 100)).status === 404);
  check("second DELETE -> 404", (await remove(extra[0].sid)) === 404);
  await call(extra[1].sid, "pid"); // open for sure
  const before = (await health()).sessions;
  check("DELETE with X-Mux-Evict closes the session", (await remove(extra[1].sid, { "x-mux-evict": "1" })) === 200 &&
    (await health()).sessions === before - 1);
  check("session evicted by gate works again", !!textOf(await call(extra[1].sid, "pid")));

  const running = call(extra[1].sid, "slow", 70);
  await new Promise((r) => setTimeout(r, 200));
  check("X-Mux-Evict during a call: refused (409)", (await remove(extra[1].sid, { "x-mux-evict": "1" })) === 409);
  check("and the call is answered", textOf(await running) === "slow done");

  const abandoned = call(extra[1].sid, "wait", 71);
  await new Promise((r) => setTimeout(r, 200));
  await post(extra[1].sid, { jsonrpc: "2.0", method: "notifications/cancelled", params: { requestId: 71 } });
  check("the stream of a cancelled call is closed, without answer", (await Promise.race([abandoned, new Promise((r) => setTimeout(r, 2000, "open"))])).messages?.length === 0 &&
    (await remove(extra[1].sid, { "x-mux-evict": "1" })) === 200);

  // Keepalive comments on idle streams.
  await stream(extra[2].sid, 100); // a session that came back first announces tools/list_changed
  const idle = await stream(extra[2].sid, 700);
  check("idle GET stream gets keepalive comments, one whole block each",
    idle.status === 200 && idle.text.length > 0 && idle.text.replaceAll(": keepalive\n\n", "") === "", idle);
  check("the stream is released when its client leaves", (await stream(extra[2].sid, 100)).status === 200);
  const long = await fetch(URL_, { method: "POST", headers: { "content-type": "application/json",
    accept: "application/json, text/event-stream", "mcp-session-id": extra[2].sid },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "slow", arguments: {} } }) }).then((r) => r.text());
  check("long POST gets keepalives, then its answer", long.includes(": keepalive\n\n") && long.includes("slow done"), long);

  // The MCP server only sees the mux: it is told which clients show MCP Apps cards.
  const UI = { extensions: { "io.modelcontextprotocol/ui": { mimeTypes: ["text/html;profile=mcp-app"] } } };
  const CARDS = "mcp-seo-geo-stack/cards";
  const meta = async (sid, sent) => JSON.parse(textOf(await call(sid, "meta", 70, sent)))[CARDS];
  const withCards = await session(UI);
  check("client with cards: flag on its calls", (await meta(withCards.sid)) === true, withCards.sid);
  check("client without cards: no flag, even if it sends it", (await meta(all[0].sid)) === undefined && (await meta(all[0].sid, { [CARDS]: true })) === undefined);
  check("cards declared on the request itself", (await meta(all[0].sid, { "io.modelcontextprotocol/clientCapabilities": UI })) === true);

  // Restart of the mux process (update, new configuration): old ids keep working.
  await restart();
  check("cards flag kept after a restart", (await meta(withCards.sid)) === true);
  await remove(withCards.sid);
  const lost = await post(init.sid, { jsonrpc: "2.0", id: 50, method: "tools/list" });
  check("session id from before a restart still works", lost.status === 200 && lost.result?.result?.tools?.length === 6, lost);
  check("answered under the same id", lost.sid === init.sid, lost.sid);
  const count = (await health()).sessions;
  const together = await Promise.all(Array.from({ length: 10 }, (_, i) => call(all[0].sid, "slow", 60 + i)));
  check("10 concurrent requests on one lost id all served", together.every((r) => textOf(r) === "slow done"), together.map((r) => r.status));
  check("by a single recreated session", (await health()).sessions === count + 1, await health());
  const changed = (text) => text.split("notifications/tools/list_changed").length - 1;
  const back = await stream(all[1].sid, 300);
  check("GET stream on a lost id", back.text.includes(": keepalive"));
  check("which announces that the tools may have changed", changed(back.text) === 1, back);
  check("once", changed((await stream(all[1].sid, 300)).text) === 0);
  check("also when a call restored the session first", changed((await stream(all[0].sid, 300)).text) === 1);
  const note = await post(all[2].sid, { jsonrpc: "2.0", method: "notifications/cancelled", params: { requestId: 1 } });
  check("notification on a lost id accepted", note.status === 202, note.status);
  const again = await post(all[3].sid, { jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "test", version: "1" } } });
  check("listChanged announced", again.result?.result?.capabilities?.tools?.listChanged === true, again.result);
  check("new session: no announcement", changed((await stream(all[3].sid, 300)).text) === 0);
  check("initialize on a lost id reopens it", again.status === 200 && again.sid === all[3].sid && !!textOf(await call(all[3].sid, "pid")), again);
  check("DELETE on a lost id is final", (await remove(all[4].sid)) === 200 && (await call(all[4].sid, "pid")).status === 404);
  for (const bad of ["../../etc/passwd", "x".repeat(36), all[5].sid + "0", all[5].sid.toUpperCase().replace(/^./, "Z")]) {
    check(`malformed id refused (${bad.slice(0, 12)})`, (await call(bad, "pid")).status === 404);
  }

  // SIGTERM: running calls finish, those still running after 6 s get an error, all before Docker's SIGKILL (10 s).
  const [quick, stuck, listening] = [call(all[6].sid, "slow", 80), call(all[7].sid, "wait", 81), stream(all[8].sid, 20_000)];
  await new Promise((r) => setTimeout(r, 200));
  const t2 = Date.now();
  mux.kill("SIGTERM");
  check("SIGTERM: a running call finishes", textOf(await quick) === "slow done");
  check("new connections refused meanwhile", await health().then(() => false, () => true));
  const cut = await Promise.race([stuck.catch((err) => ({ err })), new Promise((r) => setTimeout(r, 12_000))]);
  const cutAfter = Date.now() - t2;
  check(`a call that does not finish gets a JSON-RPC error (${cutAfter} ms)`, cut?.result?.id === 81 &&
    cut.result.error?.code === -32000 && /restarting/.test(cut.result.error.message) && cutAfter > 5000 && cutAfter < 7000, cut);
  if (mux.exitCode === null) await new Promise((r) => mux.once("exit", r));
  check(`stopped before Docker kills it (${Date.now() - t2} ms)`, Date.now() - t2 < 9500);
  await listening;
  mux = startMux();
  await ready();
  mux.kill("SIGTERM");
  const t3 = Date.now();
  await new Promise((r) => mux.once("exit", r));
  check(`without running call: immediate stop (${Date.now() - t3} ms)`, Date.now() - t3 < 3000);
  mux = startMux();
  await ready();

  // A positive MUX_SESSION_IDLE_MS closes idle sessions; they come back as well.
  await restart({ MUX_SESSION_IDLE_MS: "300" });
  const idler = await session();
  await new Promise((r) => setTimeout(r, 900));
  check("MUX_SESSION_IDLE_MS > 0 closes idle sessions", (await health()).sessions === 0, await health());
  check("which work again under the same id", !!textOf(await call(idler.sid, "pid")));
} catch (err) {
  check("no exception", false, err.stack);
} finally {
  mux.kill("SIGTERM");
  await new Promise((r) => mux.once("exit", r));
}
console.log(`\n${passed}/${passed + failed} checks passed`);
process.exit(failed ? 1 : 0);
