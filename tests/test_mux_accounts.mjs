#!/usr/bin/env node
// Test of the account routing of services/mux (accounts.mjs, --router gsc|ga4) against
// tests/fake-accounts-server.mjs: several Google accounts and Bing keys behind one connector.
//
//   cd services/mux && npm ci && node ../../tests/test_mux_accounts.mjs [scenario...]
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Catalog, firstJson, loadAccounts, parseSite, profileEnv, propertyKey } from "../services/mux/accounts.mjs";

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const TMP = mkdtempSync(join(tmpdir(), "mux-accounts-"));
let passed = 0, failed = 0;
const check = (name, cond, detail = "") => {
  cond ? passed++ : failed++;
  console.log(`${cond ? "PASS" : "FAIL"}  ${name}${cond ? "" : `  -> ${typeof detail === "string" ? detail : JSON.stringify(detail)}`}`);
};
const same = (name, got, want) => check(name, JSON.stringify(got) === JSON.stringify(want), got);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const freePort = () => new Promise((r) => { const s = createServer().listen(0, () => { const p = s.address().port; s.close(() => r(p)); }); });

// --- Data directories, as /setup writes them ------------------------------------------------------

/** { google: ["alice", ...], bing: ["KEY1", ...] }: the label of alice is alice@example.com, that of KEY1 is "Bing KEY1". */
function dataDir({ google = [], bing = [] }, manifest = true) {
  const dir = mkdtempSync(join(TMP, "data-"));
  mkdirSync(join(dir, "google/accounts"), { recursive: true });
  mkdirSync(join(dir, "bing_keys"));
  const entries = { google: [], bing: [] };
  google.forEach((who, i) => {
    const file = i ? `google/accounts/${String(i).padStart(12, "a")}.json` : "google/authorized_user.json";
    writeFileSync(join(dir, file), JSON.stringify({ who }));
    entries.google.push({ id: i ? String(i).padStart(12, "a") : "primary", label: `${who}@example.com`, file });
  });
  bing.forEach((key, i) => {
    const file = i ? `bing_keys/${String(i).padStart(12, "b")}` : "bing_api_key";
    writeFileSync(join(dir, file), `${key}\n`);
    entries.bing.push({ id: i ? String(i).padStart(12, "b") : "primary", label: `Bing ${key}`, file });
  });
  if (manifest) writeFileSync(join(dir, "accounts.json"), JSON.stringify(entries));
  return { dir, entries };
}

const gsc = (siteUrl, permissionLevel = "siteOwner") => ({ siteUrl, permissionLevel });
const bwt = (Url, IsVerified = true) => ({ AuthenticationCode: "x", DnsVerificationCode: "y", IsVerified, Url });

// --- mux under test ---------------------------------------------------------------------------------

async function start({ router, dir, world, env = {} }) {
  const port = await freePort();
  const files = { log: join(dir, "fake.log"), world: join(dir, "world.json") };
  writeFileSync(files.log, "");
  const setWorld = (w) => writeFileSync(files.world, JSON.stringify(w));
  setWorld(world);
  let output = "";
  const child = spawn(process.execPath, [join(ROOT, "services/mux/mux.mjs"), "--port", String(port), "--path", "/x/mcp", "--health", "/x/healthz",
    ...(router ? ["--router", router] : []), "--", process.execPath, join(ROOT, "tests/fake-accounts-server.mjs")], {
    env: { ...process.env, DATA_DIR: dir, FAKE_KIND: router || "gsc", FAKE_LOG: files.log, FAKE_WORLD: files.world, MUX_BACKENDS: "1",
           MUX_CATALOG_REFRESH_MS: "400", ...env },
    stdio: ["ignore", "ignore", "pipe"] });
  child.stderr.on("data", (d) => (output += d));
  const base = `http://127.0.0.1:${port}/x`;
  const health = async () => (await fetch(`${base}/healthz`)).json();
  for (let i = 0; i < 100; i++) {
    try { if ((await health()).status === "ok") break; } catch {}
    await sleep(100);
  }
  let sid;
  const post = async (body) => {
    const r = await fetch(`${base}/mcp`, { method: "POST", body: JSON.stringify({ jsonrpc: "2.0", ...body }), headers: {
      "content-type": "application/json", accept: "application/json, text/event-stream", ...(sid ? { "mcp-session-id": sid } : {}) } });
    sid ??= r.headers.get("mcp-session-id");
    const raw = await r.text();
    const messages = raw.split("\n").filter((l) => l.startsWith("data:")).map((l) => JSON.parse(l.slice(5)));
    return { messages, answer: messages.find((m) => m.id === body.id) };
  };
  let id = 1;
  await post({ id: id++, method: "initialize", params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "test", version: "1" } } });
  const call = async (name, args, meta) => {
    const r = await post({ id: id++, method: "tools/call", params: { name, arguments: args, ...(meta ? { _meta: meta } : {}) } });
    const result = r.answer?.result;
    const texts = (result?.content ?? []).map((c) => c.text);
    let data;
    try { data = JSON.parse(texts[0]); } catch {}
    return { ...r, id: id - 1, result, texts, data, error: result?.isError === true };
  };
  return {
    setWorld, health, post, call,
    /** Cancels the last call. */
    cancel: () => post({ method: "notifications/cancelled", params: { requestId: id - 1, reason: "test" } }),
    /** "google+bing" of the process that answered. */
    who: async (name, args) => { const { data, texts } = await call(name, args); return data?.pid ? `${data.google}+${data.bing}` : texts[0]; },
    tools: async () => (await post({ id: id++, method: "tools/list" })).answer.result.tools,
    lines: (prefix) => readFileSync(files.log, "utf8").split("\n").filter((l) => l.startsWith(prefix)),
    output: () => output,
    stop: async () => { child.kill("SIGTERM"); await new Promise((r) => child.once("exit", r)); },
  };
}

// --- Units --------------------------------------------------------------------------------------------

function units() {
  same("site keys: host lowercased, path case kept, trailing slash ignored",
    [" HTTPS://Example.COM/Shop/ ", "sc-domain:Example.com", "Example.com", "https://example.com"].map((s) => parseSite(s).key),
    ["https://example.com/Shop", "sc-domain:example.com", "example.com", "https://example.com"]);
  same("property ids: number, digits, resource name", [123, "123", " properties/123 ", "abc", undefined].map(propertyKey), ["123", "123", "123", "", ""]);
  same("JSON followed by a notice", firstJson('{"a":["}\\"",1]}\n\n[NOTICE {x}]'), { a: ['}"', 1] });

  const { dir, entries } = dataDir({ google: ["alice", "carol"], bing: ["KEY1"] });
  const write = (manifest) => writeFileSync(join(dir, "accounts.json"), typeof manifest === "string" ? manifest : JSON.stringify(manifest));
  const load = (router = "gsc") => { try { return loadAccounts(dir, router); } catch (err) { return `error: ${err.message}`; } };
  check("two Google accounts: routed", load()?.google?.length === 2 && load("ga4")?.google?.length === 2 && !load("ga4").bing);
  write({ google: entries.google.slice(0, 1), bing: [] });
  check("one account per engine: not routed", load() === null);
  write({ google: entries.google.slice(0, 1), bing: [...entries.bing, { ...entries.bing[0], label: "Other" }] });
  check("two Bing keys: routed for gsc, not for ga4", load()?.bing?.length === 2 && load("ga4") === null);
  write({ google: [...entries.google.slice(0, 1), { label: "gone", file: "google/accounts/gone.json" }], bing: [] });
  check("account without its file ignored", load() === null);

  // Malicious or damaged manifests: never a path outside DATA_DIR, never a crash.
  writeFileSync(join(TMP, "outside.json"), JSON.stringify({ who: "outside" }));
  symlinkSync(join(TMP, "outside.json"), join(dir, "google/link.json"));
  for (const file of ["../outside.json", "google/../../outside.json", join(TMP, "outside.json"), join(dir, entries.google[1].file), "google/link.json", ".", "", 5]) {
    write({ google: [entries.google[0], { label: "evil", file }], bing: [] });
    check(`manifest path refused: ${JSON.stringify(file).replaceAll(TMP, "<tmp>")}`, String(load()).startsWith("error:"), load());
  }
  for (const bad of ["{", "[]", "null", { google: {} }, { google: [{ file: "x" }] }, { google: [entries.google[0], { ...entries.google[1], label: "ALICE@example.com" }] }]) {
    write(bad);
    check(`invalid manifest refused: ${JSON.stringify(bad).slice(0, 40)}`, String(load()).startsWith("error:"), load());
  }
  rmSync(join(dir, "accounts.json"));
  check("no manifest: not routed", load() === null);

  const base = { PATH: "/bin", BING_API_KEY: "inherited", GOOGLE_APPLICATION_CREDENTIALS: "/inherited", GOOGLE_PRIVATE_KEY: "x", GOOGLE_CLIENT_EMAIL: "x" };
  same("environment of a Google-only profile", profileEnv({ google: { path: "/g" } }, base), { PATH: "/bin", GOOGLE_APPLICATION_CREDENTIALS: "/g" });
  same("environment of a Bing-only profile (key trimmed)", profileEnv({ bing: { path: join(dir, "bing_api_key") } }, base), { PATH: "/bin", BING_API_KEY: "KEY1" });
}

// --- Single account --------------------------------------------------------------------------------------

async function singleAccount() {
  const world = { google: { alice: { sites: [gsc("sc-domain:a.com")] } }, bing: { KEY1: { sites: [bwt("https://a.com/")] } } };
  const run = async (router, manifest) => {
    const { dir } = dataDir({ google: ["alice"], bing: ["KEY1"] }, manifest);
    const m = await start({ router, dir, world, env: { GOOGLE_APPLICATION_CREDENTIALS: join(dir, "google/authorized_user.json"), BING_API_KEY: "KEY1" } });
    const seen = [await m.tools(), (await m.call("sites_list", {})).result, (await m.call("accounts_manage", { action: "list" })).result,
                  (await m.call("analytics_query", { siteUrl: "a.com", account: "kept" })).data.args];
    await m.stop();
    return JSON.stringify(seen);
  };
  const today = await run("", false);
  check("single account: same answers without --router, without manifest and with a one-account manifest",
    today === await run("gsc", false) && today === await run("gsc", true), today);
  check("single account: tools and arguments untouched", !today.includes("Linked account") && today.includes('"account":"kept"') && today.includes("UPSTREAM accounts_manage"), today);

  const { dir, entries } = dataDir({ google: ["alice", "carol"] }, false);
  writeFileSync(join(dir, "accounts.json"), JSON.stringify({ google: [entries.google[0], { label: "evil@example.com", file: "../outside.json" }] }));
  const m = await start({ router: "gsc", dir, world, env: { GOOGLE_APPLICATION_CREDENTIALS: join(dir, "google/authorized_user.json"), BING_API_KEY: "KEY1" } });
  check("malicious manifest: the first account is served, without routing", await m.who("analytics_query", { siteUrl: "a.com" }) === "alice+KEY1" &&
    !JSON.stringify(await m.tools()).includes("Linked account"));
  check("and no label in the logs", m.output().includes("accounts.json ignoré") && !m.output().includes("@"), m.output());
  await m.stop();
}

// --- Search Console and Bing ------------------------------------------------------------------------------

const GSC_WORLD = {
  google: {
    alice: { sites: [gsc("sc-domain:alice.com"), gsc("https://shared.com/", "siteRestrictedUser"), gsc("sc-domain:parent.com"), gsc("sc-domain:tie.com"),
                     gsc("https://ghost.com/", "siteUnverifiedUser"), gsc("https://prefix.com/Shop/")] },
    carol: { sites: [gsc("sc-domain:carol.com"), gsc("https://shared.com/", "siteFullUser"), gsc("https://blog.parent.com/"), gsc("sc-domain:tie.com"),
                     gsc("https://ghost.com/", "siteRestrictedUser"), gsc("https://prefix.com/shop/"), gsc("https://onlyghost.com/", "siteUnverifiedUser")] },
  },
  bing: {
    KEY1: { sites: [bwt("https://carol.com/"), bwt("https://unverified.com/", false)] },
    KEY2: { sites: [bwt("https://alice.com/"), bwt("http://unverified.com/")] },
    KEY3: { sites: [bwt("https://three.com/")] },
  },
};

async function gscRouting() {
  const { dir } = dataDir({ google: ["alice", "carol"], bing: ["KEY1", "KEY2", "KEY3"] });
  const m = await start({ router: "gsc", dir, world: GSC_WORLD, env: { BING_API_KEY: "INHERITED", GOOGLE_APPLICATION_CREDENTIALS: "/inherited.json" } });
  const labels = ["alice@example.com", "carol@example.com", "Bing KEY1", "Bing KEY2", "Bing KEY3"];

  const tools = await m.tools();
  const account = (name) => tools.find((t) => t.name === name).inputSchema.properties.account;
  check("every tool has an optional account argument", tools.length === 15 && tools.every((t) =>
    t.inputSchema.properties.account.type === "string" && !t.inputSchema.required.includes("account")), tools);
  same("it lists the labels", account("analytics_query").enum, labels);
  same("of the engines the tool can use", account("analytics_advanced").enum, labels.slice(0, 2));
  // Each description follows from the schema of its tool.
  for (const [name, want] of [
    ["analytics_query", "Omit to select it from siteUrl. When engine is omitted, only this account's engine is used. Google: alice@example.com, carol@example.com; Bing: Bing KEY1, Bing KEY2, Bing KEY3."],
    ["compare_engines", "Omit to select it from siteUrl. Google:"],
    ["indexing_submit", "Omit to select it from siteUrl (without siteUrl: alice@example.com and Bing KEY1)."],
    ["analytics_advanced", "Omit to use alice@example.com. Google: alice@example.com, carol@example.com."],
    ["sites_list", "Omit to cover all linked accounts."],
    ["diagnostics", "Omit to cover all linked accounts. Google:"],
    ["site_health_check", "Omit to select it from siteUrl, or to cover all linked accounts without siteUrl."],
    ["pagespeed_analyze", "Not used by this tool."],
    ["accounts_manage", "Not used by this tool."],
  ]) check(`account of ${name}: ${want.slice(0, 60)}`, account(name).description.includes(want), account(name).description);
  check("other arguments kept", !!tools.find((t) => t.name === "analytics_query").inputSchema.properties.siteUrl);
  check("only the first profile started so far", m.lines("start").length === 1, m.lines("start"));

  // [site, expected Google + Bing]
  for (const [siteUrl, want, why] of [
    ["sc-domain:alice.com", "alice+KEY2", "mixed pair: first Google account, second Bing key"],
    ["sc-domain:carol.com", "carol+KEY1", "mixed pair: second Google account, first Bing key"],
    ["alice.com", "alice+KEY2", "bare domain"],
    ["https://www.carol.com/page", "carol+KEY1", "parent domain property; site unknown to Bing: first key"],
    ["https://shared.com", "carol+KEY1", "higher permission level wins"],
    ["https://blog.parent.com/", "carol+KEY1", "exact property before the parent domain"],
    ["https://other.parent.com/", "alice+KEY1", "parent domain"],
    ["https://notparent.com/", "alice+KEY1", "similar name is not a parent"],
    ["sc-domain:tie.com", "alice+KEY1", "tie: manifest order"],
    ["https://ghost.com/", "carol+KEY1", "unverified property ignored"],
    ["https://onlyghost.com/", "carol+KEY1", "unless nothing else matches"],
    ["https://prefix.com/Shop", "alice+KEY1", "path case kept"],
    ["https://prefix.com/shop", "carol+KEY1", "path case kept (2)"],
    ["https://unverified.com/", "alice+KEY2", "unverified Bing site ignored"],
    ["https://three.com/", "alice+KEY3", "Bing key without Google account of the same rank"],
  ]) {
    const got = await m.who("analytics_query", { siteUrl });
    check(`${siteUrl} -> ${want} (${why})`, got === want, got);
  }
  check("no site: first accounts", await m.who("analytics_query", {}) === "alice+KEY1");
  check("engine google: the Bing side does not start another process", await m.who("analytics_query", { siteUrl: "https://prefix.com/shop", engine: "google" }) === "carol+KEY2");

  const explicit = await m.call("analytics_query", { siteUrl: "sc-domain:alice.com", account: " Carol@Example.com " });
  same("explicit account, label in any case", explicit.data?.google, "carol");
  same("account removed before the call is relayed, engine set to its own", explicit.data?.args, { siteUrl: "sc-domain:alice.com", engine: "google" });
  check("explicit account with engine all: the other engine still follows the site",
    await m.who("analytics_query", { siteUrl: "sc-domain:alice.com", account: "carol@example.com", engine: "all" }) === "carol+KEY2");
  check("explicit Bing account", await m.who("analytics_query", { siteUrl: "sc-domain:carol.com", account: "Bing KEY3" }) === "carol+KEY3");
  const unknown = await m.call("analytics_query", { siteUrl: "sc-domain:alice.com", account: "bob@example.com" });
  check("unknown account: error listing the labels", unknown.error && labels.every((l) => unknown.texts[0].includes(l)), unknown.texts);
  check("empty account ignored", await m.who("analytics_query", { siteUrl: "sc-domain:alice.com", account: "" }) === "alice+KEY2");

  const accounts = await m.call("accounts_manage", { action: "list" });
  same("accounts_manage list: the linked accounts", accounts.data.map((a) => a.account), labels);
  for (const [name, args] of [["accounts_manage", { action: "remove", accountId: "x" }], ["accounts_manage", { action: "add_site" }], ["accounts_remove", { accountId: "x" }]]) {
    const r = await m.call(name, args);
    check(`${name} ${args.action ?? ""} refused, managed on /setup`, r.error && r.texts[0].includes("/setup"), r.texts);
  }

  check("no process inherited the credentials of the container", !m.lines("start").some((l) => /INHERITED|null/.test(l)), m.lines("start"));
  check("no label in the logs", !/@|Bing KEY/.test(m.output()), m.output());

  // Crash of an on-demand process: restarted.
  const starts = m.lines("start carol+KEY1").length;
  const crashed = await m.call("crash", { siteUrl: "sc-domain:carol.com" });
  check("call on a crashing process gets an error", !!crashed.answer?.error, crashed.answer);
  await sleep(1800);
  check("crashed process restarted", m.lines("start carol+KEY1").length === starts + 1, m.lines("start"));

  // Cancellation reaches the right process.
  const waiting = m.call("wait", { siteUrl: "sc-domain:alice.com" }).catch(() => {});
  await sleep(300);
  await m.cancel();
  await sleep(300);
  same("cancellation forwarded to the right process", m.lines("cancelled"), ["cancelled alice+KEY2"]);
  await m.stop();
  await waiting;
}

async function merging() {
  const { dir } = dataDir({ google: ["alice", "carol", "dave"], bing: ["KEY1", "KEY2"] });
  const world = structuredClone(GSC_WORLD);
  world.google.dave = { error: "invalid_grant" };
  const m = await start({ router: "gsc", dir, world, env: { MUX_REQUEST_TIMEOUT_MS: "1500" } });
  const all = await m.call("sites_list", {}, { progressToken: "tok" });
  check("sites_list covers every account", !all.error && all.data.google.length === 13 && all.data.bing.length === 4, all.data);
  same("each entry tagged with its account", [...new Set([...all.data.google, ...all.data.bing].map((s) => s.account))],
    ["alice@example.com", "carol@example.com", "Bing KEY1", "Bing KEY2"]);
  same("the failing account is reported, not hidden", all.data.errors, [{ account: "dave@example.com", engine: "google", error: "invalid_grant" }]);
  same("each account read once", m.lines("list").sort(), ["list bing KEY1", "list bing KEY2", "list google alice", "list google carol", "list google dave"]);
  const progress = all.messages.filter((x) => x.method === "notifications/progress").map((x) => x.params);
  check("one increasing progress stream", progress.length === 5 && progress.every((p, i) => p.progress === i + 1 && p.total === 5 && p.progressToken === "tok"), progress);

  const one = await m.call("sites_list", { account: "carol@example.com" });
  check("sites_list for one account", one.data.google.length === 7 && !one.data.bing && !one.data.errors, one.data);
  const onlyBing = await m.call("sites_list", { engine: "bing" });
  check("sites_list for one engine", onlyBing.data.bing.length === 4 && !onlyBing.data.google, onlyBing.data);
  check("account of the other engine: clear error", (await m.call("sites_list", { engine: "bing", account: "alice@example.com" })).error);
  const broken = await m.call("sites_list", { account: "dave@example.com" });
  check("all requested accounts failing: isError", broken.error && broken.data.errors[0].error === "invalid_grant", broken);

  // An account that hangs is cut, the others are still answered.
  world.google.dave = { hang: true };
  m.setWorld(world);
  const t0 = Date.now();
  const hung = await m.call("sites_list", {});
  check(`a hanging account does not hide the others (${Date.now() - t0} ms)`, hung.data?.google?.length === 13 && /no answer/.test(hung.data.errors?.[0]?.error), hung);

  // Cancelling a merged call is passed on to the processes.
  same("only the hanging account was cancelled", m.lines("cancelled"), ["cancelled dave+KEY1"]);
  const pending = m.call("sites_list", { engine: "google" }).catch(() => {});
  await sleep(300);
  await m.cancel();
  await sleep(300);
  same("cancelling a merged call cancels it in the processes", m.lines("cancelled"), ["cancelled dave+KEY1", "cancelled dave+KEY1"]);
  await m.stop();
  await pending;
}

/** Routing lookups: units on Catalog, whose delays are too long for a whole mux. */
async function lookups() {
  const [a, b, c] = ["a", "b", "c"].map((label) => ({ label }));
  const key = (value) => ({ key: value, host: value });
  const make = (fetch, options = {}) => {
    const reads = { a: 0, b: 0, c: 0 };
    const catalog = new Catalog({ accounts: { google: [a, b, c] }, minIntervalMs: 0, lookupWaitMs: 200, ...options,
      fetch: (account) => { reads[account.label]++; return fetch(account.label); },
      index: { parse: key, valid: () => true, read: (e) => [e], score: (t, p) => (t.key === p.key ? [2] : t.key.endsWith(`.${p.key}`) ? [1] : null),
               exact: (t, p) => t.key === p.key, best: (p) => !p.weak } });
    return { catalog, reads };
  };
  const timed = async (promise) => { const t = Date.now(); const found = await promise; return [found?.label, Date.now() - t]; };
  const never = new Promise(() => {});

  let { catalog, reads } = make((who) => (who === "b" ? never : Promise.resolve([{ key: `${who}.com` }])));
  let [found, ms] = await timed(catalog.find("google", "a.com"));
  check(`exact match: returned at once although another account hangs (${ms} ms)`, found === "a" && ms < 100, [found, ms]);
  [found, ms] = await timed(catalog.find("google", "none.com"));
  check(`unknown site: a hanging account is waited for a bounded time (${ms} ms)`, found === undefined && ms < 400, [found, ms]);
  [found, ms] = await timed(catalog.find("google", "none2.com"));
  check(`and only once (${ms} ms)`, found === undefined && ms < 100, [found, ms]);
  same("read once, still pending in the background", [reads.b, catalog.problem(b), catalog.problem(a)], [1, "no answer yet", null]);

  ({ catalog, reads } = make((who) => new Promise((ok) => setTimeout(ok, who === "b" ? 50 : 1, [{ key: "s.com", weak: who === "a" }]))));
  [found] = await timed(catalog.find("google", "s.com"));
  check("restricted access: accounts not read yet are waited for", reads.b === 1 && found === "a", [found, reads]);

  ({ catalog, reads } = make((who) => Promise.resolve([{ key: `${who}.com` }]), { missMs: 300 }));
  await catalog.find("google", "a.com");
  await sleep(5);
  for (let i = 0; i < 5; i++) { await catalog.find("google", "none.com"); await sleep(5); }
  same("a site in no account: accounts read again once, not at every call", reads, { a: 2, b: 2, c: 2 });
  await sleep(300);
  await catalog.find("google", "none.com");
  same("and again after a longer delay", reads, { a: 3, b: 3, c: 3 });

  let broken = true;
  ({ catalog, reads } = make((who) => (who === "b" && broken ? Promise.reject(new Error("expired")) : Promise.resolve([{ key: `${who}.com` }]))));
  await catalog.find("google", "b.com");
  same("last error kept", catalog.problem(b), "expired");
  broken = false;
  await sleep(5);
  same("an account that failed is asked again without that delay", (await catalog.find("google", "b.com"))?.label, "b");
  same("and its error forgotten", catalog.problem(b), null);
  await catalog.find("google", "x.b.com");
  const before = reads.c;
  await sleep(5);
  await catalog.find("google", "y.c.com");
  check("parent domain only: accounts read again", reads.c === before + 1, [before, reads]);
}

/** The account that answered by default is always named; tools that write refuse to guess. */
async function fallbacks() {
  const { dir } = dataDir({ google: ["alice", "carol"], bing: ["KEY1", "KEY2"] });
  const world = { google: { alice: { sites: [gsc("sc-domain:a.com"), gsc("sc-domain:p.com")] }, carol: { sites: [gsc("sc-domain:c.com")] } },
                  bing: { KEY1: { sites: [bwt("https://a.com/")] }, KEY2: { sites: [bwt("https://c.com/")] } } };
  const m = await start({ router: "gsc", dir, world });
  same("site found: nothing added to the answer", (await m.call("analytics_query", { siteUrl: "c.com" })).texts.length, 1);
  const miss = await m.call("analytics_query", { siteUrl: "none.com", engine: "google" });
  same("site in no account: said, with the account that answered", miss.texts[1],
    'Note: no linked Google account has the site "none.com". The Google part of this answer comes from alice@example.com. To use another account, pass account: carol@example.com.');
  same("still answered", [miss.data.google, miss.error], ["alice", false]);
  same("one line per engine", (await m.call("analytics_query", { siteUrl: "none.com" })).texts[1].split("\n").length, 2);
  same("no site at all: said too", (await m.call("analytics_advanced", { propertyId: "1" })).texts[1],
    "Note: the Google part of this answer comes from alice@example.com. To use another account, pass account: carol@example.com.");
  same("tool without account: nothing to say", (await m.call("pagespeed_analyze", { url: "https://none.com/" })).texts.length, 1);
  same("explicit account: nothing to say", (await m.call("analytics_query", { siteUrl: "none.com", account: "alice@example.com" })).texts.length, 1);

  const down = await start({ router: "gsc", dir: dataDir({ google: ["alice", "carol"], bing: ["KEY1", "KEY2"] }).dir, world: { google: { alice: { error: "expired" }, carol: { error: "expired" } }, bing: world.bing } });
  check("every account unreadable: said", (await down.call("analytics_query", { siteUrl: "a.com", engine: "google" })).texts[1]
    .includes('carol@example.com could not be read (expired), so the one that has the site "a.com" is unknown. The Google part'));
  await down.stop();

  // Tools that write.
  const relayed = (r) => !r.error && r.data?.pid !== undefined;
  check("write on a known site relayed", relayed(await m.call("sitemaps_submit", { siteUrl: "a.com" })));
  for (const [name, args] of [["sitemaps_submit", {}], ["sitemaps_delete", {}], ["sites_manage", { action: "add" }], ["indexing_submit", {}]]) {
    const r = await m.call(name, { ...args, siteUrl: "none.com" });
    check(`${name} on an unknown site refused`, r.error && r.texts[0].startsWith('Nothing was changed: no linked Google account has the site "none.com"'), r.texts);
  }
  same("site known to one engine only: the other one can be left out", (await m.call("sitemaps_submit", { siteUrl: "p.com" })).texts[0],
    'Nothing was changed: no linked Bing account has the site "p.com". Pass account to choose one (Bing: Bing KEY1, Bing KEY2), or engine: "google" to leave Bing out.');
  check("no such advice when the call uses one engine", !(await m.call("indexing_submit", { siteUrl: "none.com" })).texts[0].includes("engine:"));
  check("write with an explicit account relayed", relayed(await m.call("sitemaps_submit", { siteUrl: "none.com", account: "Bing KEY2" })));
  check("IndexNow uses no account: relayed", relayed(await m.call("indexing_submit", { siteUrl: "none.com", method: "index_now" })));

  // Property added to another account although a parent domain already matches.
  check("parent domain", await m.who("analytics_query", { siteUrl: "https://shop.p.com/", engine: "google" }) === "alice+KEY1");
  world.google.carol.sites.push(gsc("https://new.p.com/"));
  m.setWorld(world);
  await sleep(500);
  check("exact property added since to another account found", (await m.who("analytics_query", { siteUrl: "https://new.p.com/", engine: "google" })).startsWith("carol+"));

  // An account whose list cannot be read.
  world.google.carol = { error: "invalid_grant" };
  m.setWorld(world);
  await m.call("sites_list", { account: "carol@example.com" });
  const unread = await m.call("analytics_query", { siteUrl: "other.com", engine: "google" });
  same("unreadable account named, with its error", unread.texts[1],
    'Note: the Google account carol@example.com could not be read (invalid_grant), and no other one has the site "other.com". ' +
    "The Google part of this answer comes from alice@example.com. To use another account, pass account: carol@example.com.");
  const write = await m.call("sitemaps_submit", { siteUrl: "other.com", engine: "google" });
  same("write refused", [write.error, write.texts[0]], [true, "Nothing was changed: the Google account carol@example.com could not be read (invalid_grant), " +
    'and no other one has the site "other.com". Pass account to choose one (Google: alice@example.com, carol@example.com).']);
  const partial = await m.call("sitemaps_submit", { siteUrl: "a.com" });
  check("sites of the other accounts not affected", relayed(partial), partial.texts);
  await m.stop();

  // One hanging account (Bing KEY2) and a site known to Google only.
  world.bing.KEY1.sites = [];
  world.bing.KEY2 = { hang: true };
  const h = await start({ router: "gsc", dir, world });
  const t0 = Date.now();
  const slow = await h.call("analytics_query", { siteUrl: "a.com" });
  const first = Date.now() - t0;
  check(`hanging account: answered within about 5 s (${first} ms), and said`, slow.data.google === "alice" && first < 7000 && slow.texts[1].includes("Bing KEY2 could not be read (no answer yet)"), slow.texts);
  const t1 = Date.now();
  await h.call("analytics_query", { siteUrl: "b.com" });
  check(`next calls do not wait (${Date.now() - t1} ms)`, Date.now() - t1 < 1000);
  await h.stop();
}

/** An explicit account of the wrong engine is an error, never ignored. */
async function engineOfAccount() {
  const { dir } = dataDir({ google: ["alice", "carol"], bing: ["KEY1", "KEY2"] });
  const m = await start({ router: "gsc", dir, world: GSC_WORLD });
  for (const [name, args, want] of [
    ["analytics_query", { engine: "google", account: "Bing KEY2" }, '"Bing KEY2" is a Bing account, but engine is "google". Omit engine, or choose one of: Google: alice@example.com, carol@example.com.'],
    ["sites_list", { engine: "bing", account: "alice@example.com" }, '"alice@example.com" is a Google account, but engine is "bing"'],
    ["indexing_status", { account: "Bing KEY1" }, "this indexing_status call only works with Google. Choose one of: Google: alice"],
    ["indexing_status", { type: "quota", account: "alice@example.com" }, "this indexing_status call only works with Bing"],
    ["indexing_submit", { method: "remove", account: "Bing KEY1" }, "only works with Google"],
    ["site_health_check", { level: "crawl_issues", account: "alice@example.com" }, "only works with Bing"],
    ["analytics_advanced", { propertyId: "1", account: "Bing KEY1" }, "only works with Google"],
  ]) {
    const r = await m.call(name, { ...(name === "sites_list" ? {} : { siteUrl: "sc-domain:alice.com" }), ...args });
    check(`${name} ${JSON.stringify(args)}: error`, r.error && r.texts[0].includes(want), r.texts);
  }
  const bing = await m.call("indexing_submit", { siteUrl: "sc-domain:alice.com", account: "Bing KEY1" });
  same("engine omitted: that of the account, not the default of the tool", [bing.data?.bing, bing.data?.args.engine], ["KEY1", "bing"]);
  const both = await m.call("compare_engines", { siteUrl: "sc-domain:alice.com", account: "Bing KEY1" });
  same("tool without engine: the other engine follows the site, nothing added", [both.data?.google, both.data?.bing, both.data?.args], ["alice", "KEY1", { siteUrl: "sc-domain:alice.com" }]);
  await m.stop();
}

/** Tools that describe everything linked cover all the accounts, not the first ones. */
async function coverage() {
  const { dir } = dataDir({ google: ["alice", "carol", "dave"], bing: ["KEY1", "KEY2"] });
  const m = await start({ router: "gsc", dir, world: {
    google: { alice: { sites: [gsc("sc-domain:a.com")] }, carol: { sites: [gsc("sc-domain:c.com")], status: "critical" }, dave: { error: "invalid_grant" } },
    bing: { KEY1: { sites: [bwt("https://a.com/")] }, KEY2: { sites: [bwt("https://c.com/")] } } } });
  const health = await m.call("site_health_check", {});
  same("site_health_check without site: every account, worst first", health.data?.google?.map((s) => [s.siteUrl, s.account]),
    [["sc-domain:c.com", "carol@example.com"], ["sc-domain:a.com", "alice@example.com"]]);
  same("Bing too", health.data?.bing?.map((s) => s.account), ["Bing KEY1", "Bing KEY2"]);
  same("failing account reported", health.data?.errors, [{ account: "dave@example.com", engine: "google", error: "invalid_grant" }]);
  same("for one engine", Object.keys((await m.call("site_health_check", { engine: "bing" })).data), ["bing"]);
  same("for one account", (await m.call("site_health_check", { account: "carol@example.com" })).data, { google: [{ siteUrl: "sc-domain:c.com", status: "critical", account: "carol@example.com" }] });
  check("with a site: only its account", await m.who("site_health_check", { siteUrl: "c.com", engine: "google" }) === "carol+KEY2");
  same("diagnostics: every account once", (await m.call("diagnostics", {})).data.map((d) => [d.account, d.engine, d.status]), [
    ["alice@example.com", "google", "ok"], ["carol@example.com", "google", "ok"], ["dave@example.com", "google", "error"], ["Bing KEY1", "bing", "ok"], ["Bing KEY2", "bing", "ok"]]);
  await m.stop();
}

/** Arguments of any size or type neither block the mux nor reach the catalog. */
async function hostileArguments() {
  const timed = (fn) => { const t = Date.now(); fn(); return Date.now() - t; };
  const n = 200_000;
  const ms = timed(() => { parseSite(`https://a.com${"/".repeat(n)}x`); parseSite(`${":1".repeat(n)}x`); propertyKey(`${"0".repeat(n)}x`); firstJson(`{"a":"${"/".repeat(n)}"} x`); });
  check(`long inputs parsed in linear time (${ms} ms)`, ms < 200, ms);
  same("longer than 2048 characters: ignored", [parseSite(`a.com/${"x".repeat(2048)}`).host, propertyKey("1".repeat(2049))], ["", ""]);
  same("up to 2048: used, trailing slashes removed", parseSite(`a.com/x${"/".repeat(2000)}`).key, "a.com/x");

  const { dir } = dataDir({ google: ["alice", "carol"], bing: ["KEY1"] });
  const m = await start({ router: "gsc", dir, world: GSC_WORLD });
  const t0 = Date.now();
  const long = await m.call("analytics_query", { siteUrl: `https://a.com${"/".repeat(150_000)}x`, engine: "google" });
  check(`call with a 150 kB site answered quickly (${Date.now() - t0} ms), note kept short`, Date.now() - t0 < 1500 && long.texts[1].length < 400 && !long.texts[1].includes("could not be read"), long.texts[1]);
  for (const args of [{ siteUrl: { toString: 1 } }, { siteUrl: ["a"] }, { siteUrl: null }]) {
    check(`siteUrl ${JSON.stringify(args.siteUrl)}: left to the server`, (await m.call("analytics_query", args)).data?.google === "alice");
  }
  check("account of the wrong type: unknown account", (await m.call("analytics_query", { account: { toString: 1 } })).texts[0]?.startsWith("Unknown account"));
  await m.stop();
}

/** search-console-mcp prefers $HOME/.search-console-mcp-config.enc to its environment: each profile has its own HOME. */
async function ownHome() {
  const { dir } = dataDir({ google: ["g1", "g2", "g3"] });
  const world = { google: Object.fromEntries(["g1", "g2", "g3"].map((g) => [g, { sites: [gsc(`sc-domain:${g}.com`)] }])) };
  const m = await start({ router: "gsc", dir, world, env: { MUX_MAX_PROFILES: "2", HOME: TMP, TMPDIR: TMP } });
  const home = async (g) => (await m.call("analytics_query", { siteUrl: `${g}.com` })).data.home;
  const homes = [await home("g1"), await home("g2"), await home("g3")];
  check("one HOME per profile, not that of the container", new Set([...homes, TMP]).size === 4, homes);
  check("private to its user", (statSync(homes[2]).mode & 0o777) === 0o700);
  same("removed with its process", homes.map((h) => existsSync(h)), [true, false, true]);
  await m.stop();
  same("and at the end", homes.map((h) => existsSync(h)), [false, false, false]);

  const single = dataDir({ google: ["g1"] });
  const s = await start({ router: "gsc", dir: single.dir, world, env: { GOOGLE_APPLICATION_CREDENTIALS: join(single.dir, "google/authorized_user.json"), HOME: TMP } });
  same("single account: HOME untouched", (await s.call("analytics_query", {})).data.home, TMP);
  await s.stop();
}

async function catalogRefresh() {
  const { dir } = dataDir({ google: ["alice", "carol"] });
  const world = { google: { alice: { sites: [gsc("sc-domain:a.com")] }, carol: { error: "temporary" } } };
  const m = await start({ router: "gsc", dir, world });
  const site = (siteUrl) => m.who("analytics_query", { siteUrl });
  const reads = (who) => m.lines(`list google ${who}`).length;
  check("a profile without Bing key has none", await site("a.com") === "alice+null");
  check("unknown site: first account", await site("c.com") === "alice+null");
  same("rate limited: no second reading right away", [reads("alice"), reads("carol")], [1, 1]);
  world.google.carol = { sites: [gsc("sc-domain:c.com")] };
  m.setWorld(world);
  await sleep(500);
  check("an account that failed is read again later", await site("c.com") === "carol+null");
  world.google.carol.sites.push(gsc("sc-domain:new.com"));
  m.setWorld(world);
  await sleep(500);
  const before = reads("carol");
  const got = await Promise.all(Array.from({ length: 10 }, () => site("new.com")));
  check("site added since: found after a refresh", got.every((g) => g === "carol+null"), got);
  check("shared by concurrent calls", reads("carol") === before + 1, m.lines("list"));
  world.google.carol.sites.push(gsc("sc-domain:listed.com"));
  m.setWorld(world);
  await m.call("sites_list", {});
  check("sites_list feeds the catalog", await site("listed.com") === "carol+null");
  await m.stop();
}

async function bingOnly() {
  const { dir } = dataDir({ bing: ["KEY1", "KEY2"] });
  const m = await start({ router: "gsc", dir, world: GSC_WORLD, env: { GOOGLE_APPLICATION_CREDENTIALS: "/inherited.json" } });
  check("two Bing keys, no Google account", await m.who("analytics_query", { siteUrl: "https://alice.com/" }) === "null+KEY2");
  const all = await m.call("sites_list", {});
  check("sites_list: Bing sites only", all.data.bing.length === 4 && !all.data.google && !all.data.errors, all.data);
  // Credential file gone when the first process crashes: retried with a growing delay, the mux still answers.
  const file = join(dir, "bing_api_key");
  rmSync(file);
  await m.call("crash", {});
  await sleep(1500);
  const alive = await Promise.race([m.who("analytics_query", { siteUrl: "https://alice.com/" }), sleep(2000)]);
  check("missing credential file does not block the mux", alive === "null+KEY2", alive);
  writeFileSync(file, "KEY1\n");
  check("first process back once the file is", await m.who("analytics_query", {}) === "null+KEY1");
  await m.stop();
}

async function eviction() {
  const { dir } = dataDir({ google: ["g1", "g2", "g3", "g4"] });
  const world = { google: Object.fromEntries(["g1", "g2", "g3", "g4"].map((g) => [g, { sites: [gsc(`sc-domain:${g}.com`)] }])) };
  const m = await start({ router: "gsc", dir, world, env: { MUX_MAX_PROFILES: "2" } });
  const running = () => {
    const live = new Set();
    let max = 0;
    for (const l of m.lines("")) {
      const [what, , pid] = l.split(" ");
      if (what === "start") live.add(pid); else if (what === "end") live.delete(pid);
      max = Math.max(max, live.size);
    }
    return { live: live.size, max };
  };
  const sites = ["g1", "g2", "g3", "g4"];
  for (const g of sites) check(`${g}.com answered by its account`, await m.who("analytics_query", { siteUrl: `${g}.com` }) === `${g}+null`);
  check("never more than MUX_MAX_PROFILES processes", running().max === 2, m.lines(""));
  check("the first profile is never stopped", m.lines("end g1").length === 0 && m.lines("start g1").length === 1);

  // Busy profiles are not stopped: the calls take turns.
  const slow = await Promise.all(["g2", "g3", "g4", "g2"].map((g) => m.who("slow", { siteUrl: `${g}.com` })));
  same("concurrent calls on more accounts than processes all answered", slow, ["g2+null", "g3+null", "g4+null", "g2+null"]);
  check("still within the bound", running().max === 2, running());

  // Crashed, then evicted before its restart: stays stopped.
  await m.who("analytics_query", { siteUrl: "g2.com" });
  await m.call("crash", { siteUrl: "g2.com" });
  await m.who("analytics_query", { siteUrl: "g3.com" });
  const starts = m.lines("start g2").length;
  await sleep(1800);
  check("a crashed profile evicted meanwhile is not restarted", m.lines("start g2").length === starts, m.lines(""));
  const h = await m.health();
  check("health lists the running profiles, without any label", h.backends.length === 2 && !JSON.stringify(h).includes("g1"), h);
  await m.stop();
}

// --- GA4 -----------------------------------------------------------------------------------------------------

async function ga4() {
  const { dir } = dataDir({ google: ["alice", "carol", "dave"], bing: ["KEY1"] });
  const summary = (n, ...ids) => ({ name: `accountSummaries/${n}`, account: `accounts/${n}`, display_name: `Account ${n}`,
    property_summaries: ids.map((id) => ({ property: `properties/${id}`, display_name: `P${id}`, parent: `accounts/${n}` })) });
  const m = await start({ router: "ga4", dir, env: { BING_API_KEY: "KEY1" }, world: { google: {
    alice: { summaries: [summary(1, 111, 112)] }, carol: { summaries: [summary(2, 222), summary(3)] }, dave: { error: "403 denied" } } } });
  const tools = await m.tools();
  same("account lists the Google accounts only", tools[1].inputSchema.properties.account.enum, ["alice@example.com", "carol@example.com", "dave@example.com"]);
  check("merged tool announces no output schema", !tools[0].outputSchema);
  for (const [property_id, want] of [[222, "carol+null"], ["222", "carol+null"], ["properties/222", "carol+null"], ["properties/112", "alice+null"], [999, "alice+null"]]) {
    check(`property ${JSON.stringify(property_id)} -> ${want}`, await m.who("run_report", { property_id }) === want);
  }
  same("property_id relayed as given", (await m.call("run_report", { property_id: 222 })).data.args, { property_id: 222 });
  check("explicit account", await m.who("run_report", { property_id: 222, account: "dave@example.com" }) === "dave+null");
  same("property in no readable account: said", (await m.call("run_report", { property_id: 999 })).texts[1],
    "Note: the Google account dave@example.com could not be read (Failed to execute tool 'get_account_summaries': 403 denied), and no other one has the property \"999\". " +
    "The Google part of this answer comes from alice@example.com. To use another account, pass account: carol@example.com, dave@example.com.");
  const all = await m.call("get_account_summaries", {});
  same("summaries of every account, still a list", all.data.map((s) => [s.account, s.google_account]),
    [["accounts/1", "alice@example.com"], ["accounts/2", "carol@example.com"], ["accounts/3", "carol@example.com"]]);
  same("the failing account is reported beside it", JSON.parse(all.texts[1]).errors,
    [{ google_account: "dave@example.com", error: "Failed to execute tool 'get_account_summaries': 403 denied" }]);
  check("not an error as a whole", !all.error);
  await m.stop();
}

for (const scenario of [units, singleAccount, gscRouting, merging, lookups, fallbacks, engineOfAccount, coverage, hostileArguments, ownHome, catalogRefresh, bingOnly, eviction, ga4]) {
  if (process.argv.length > 2 && !process.argv.includes(scenario.name)) continue;
  console.log(`--- ${scenario.name}`);
  try { await scenario(); } catch (err) { check(`${scenario.name}: no exception`, false, err.stack); }
}
rmSync(TMP, { recursive: true, force: true });
console.log(`\n${passed}/${passed + failed} checks passed`);
process.exit(failed ? 1 : 0);
