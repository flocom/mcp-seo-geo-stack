#!/usr/bin/env node
// Multiplexeur MCP : de nombreuses sessions Streamable HTTP, quelques processus serveur MCP partagés.
//
//   node mux.mjs --port 8000 --path /gsc-bing/mcp --health /gsc-bing/healthz [--router gsc|ga4] -- <commande stdio...>
//
// Pourquoi : supergateway (mode stateful) lance un processus serveur MCP par session HTTP
// (~180 Mo pour search-console-mcp). 50 connexions simultanées = 50 processus, la mémoire du
// serveur s'épuise et cloudflared tombe avec le reste (erreur Cloudflare 1033).
//
// Ici, MUX_BACKENDS processus (2 par défaut) sont lancés une fois et partagés par toutes les
// sessions. Une session ne coûte que quelques Ko : son propre objet Server du SDK MCP, qui relaie
// chaque requête (tools/list, tools/call, prompts, resources, completion) au processus le moins
// chargé, avec progression, annulation et délai. C'est sûr parce que search-console-mcp et
// analytics-mcp sont sans état côté client : mêmes identifiants pour tous, aucune requête du
// serveur vers le client (sampling, roots, elicitation).
//
// Un processus qui s'arrête est relancé aussitôt (avec un délai croissant s'il échoue à démarrer) ;
// les sessions continuent, servies en attendant par les autres processus.
//
// Une connexion MCP n'expire pas : une session dont le mux n'a plus trace (redémarrage, mise à jour
// du conteneur, plafond atteint) est recréée sous le même identifiant à la requête suivante. C'est
// possible parce qu'elle ne porte aucun état, et sûr parce que gate a déjà authentifié la requête.
// Seule une session fermée par son client (DELETE) reste fermée (404). Au retour d'une session, le
// client est prévenu que la liste des outils a pu changer (compte ajouté, mise à jour).
//
// À l'arrêt (SIGTERM), les appels en cours ont DRAIN_MS pour finir ; les autres reçoivent une erreur
// JSON-RPC : un client n'attend jamais une réponse qui ne viendra plus.
//
// Plusieurs comptes Google ou clés Bing (--router) : un processus par combinaison de comptes utilisée,
// au lieu de MUX_BACKENDS processus identiques, et chaque appel est dirigé vers le bon (accounts.mjs).
//
// Réglages (variables d'environnement) :
//   MUX_BACKENDS          processus serveur MCP partagés (défaut 2)
//   MUX_MAX_SESSIONS      sessions ouvertes au plus ; au-delà, la plus ancienne inactive est fermée (défaut 200)
//   MUX_SESSION_IDLE_MS   session sans requête pendant ce délai : fermée (défaut 0 = jamais)
//   MUX_KEEPALIVE_MS      commentaire envoyé sur les flux SSE ouverts, pour que Cloudflare ne les coupe pas (défaut 25 s)
//   MUX_REQUEST_TIMEOUT_MS délai maximal d'une requête relayée, remis à zéro à chaque progression (défaut 5 min)
//   MUX_MAX_PROFILES      plusieurs comptes : processus au plus ; le moins récemment utilisé est arrêté (défaut 6, minimum 2)
//   MUX_CATALOG_REFRESH_MS plusieurs comptes : délai minimal entre deux relectures des sites d'un compte (défaut 1 min)
//   MUX_STDERR=1          recopie la sortie d'erreur des processus serveur, pour ceux qui n'y écrivent rien de privé
//   MUX_DEBUG=1           recopie la sortie d'erreur des processus serveur dans les logs, et y nomme les comptes
import http from "node:http";
import { randomUUID } from "node:crypto";
import { setMaxListeners } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import * as T from "@modelcontextprotocol/sdk/types.js";
import { AccountRouter, ProfilePool, ROUTERS, abortable, loadAccounts, profileEnv } from "./accounts.mjs";

// --- Configuration ------------------------------------------------------------------------------

function parseArgs(argv) {
  const sep = argv.indexOf("--");
  if (sep < 0 || sep === argv.length - 1) throw new Error("usage: mux.mjs [--port N] [--path P] [--health H] [--router gsc|ga4] -- <commande...>");
  const opts = { port: 8000, path: "/mcp", health: "/healthz", router: "" };
  const flags = argv.slice(0, sep);
  for (let i = 0; i < flags.length; i += 2) {
    const key = flags[i].replace(/^--/, "");
    if (!(key in opts)) throw new Error(`option inconnue : ${flags[i]}`);
    opts[key] = key === "port" ? Number(flags[i + 1]) : flags[i + 1];
  }
  if (opts.router && !Object.hasOwn(ROUTERS, opts.router)) throw new Error(`routeur inconnu : ${opts.router}`);
  return { ...opts, command: argv[sep + 1], args: argv.slice(sep + 2) };
}

const intEnv = (name, def, min = 1) => {
  const n = Number.parseInt(process.env[name] ?? "", 10);
  return Number.isFinite(n) && n >= min ? n : def;
};

const CFG = {
  ...parseArgs(process.argv.slice(2)),
  backends: intEnv("MUX_BACKENDS", 2),
  maxSessions: intEnv("MUX_MAX_SESSIONS", 200),
  idleMs: intEnv("MUX_SESSION_IDLE_MS", 0, 0),
  keepAliveMs: intEnv("MUX_KEEPALIVE_MS", 25_000),
  requestTimeoutMs: intEnv("MUX_REQUEST_TIMEOUT_MS", 5 * 60_000),
  maxProfiles: intEnv("MUX_MAX_PROFILES", 6),
  catalogRefreshMs: intEnv("MUX_CATALOG_REFRESH_MS", 60_000),
  debug: process.env.MUX_DEBUG === "1",
};
const MAX_BODY = 10 * 1024 * 1024;
const RESTARTING = "The server is restarting (update or new settings). Try again in a few seconds.";
const MAX_CLOSED = 5000; // identifiants de sessions fermées par leur client gardés en mémoire
// Docker tue le conteneur 10 s après SIGTERM : 6 s pour les appels, 0,5 s pour les erreurs, 2 s pour les processus.
const DRAIN_MS = 6000;
const log = (...a) => console.error("[mux]", ...a);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let stopping = false;
const giveUp = new AbortController(); // interrompu quand les appels en cours doivent recevoir une erreur
setMaxListeners(0, giveUp.signal);

// Dossiers personnels temporaires des profils, effacés avec leur processus et, au plus tard, à la sortie.
const homes = new Set();
function dropHome(home) {
  if (homes.delete(home)) rmSync(home, { recursive: true, force: true });
}
process.on("exit", () => homes.forEach(dropHome));

// --- Processus serveur MCP partagés --------------------------------------------------------------

let backendCount = 0;

class Backend {
  /**
   * env() : environnement du processus. ownHome : HOME temporaire à lui, car search-console-mcp préfère la
   * configuration qu'il y trouverait aux identifiants de son environnement. onDemand : après un arrêt, une seule relance d'avance, puis à la
   * prochaine requête. after : à attendre avant le lancement. onSettled : lancement terminé ou échoué.
   */
  constructor({ env = () => process.env, ownHome = false, onDemand = false, after, onSettled = () => {} } = {}) {
    Object.assign(this, { index: ++backendCount, env, ownHome, onDemand, after, onSettled });
    this.retired = false;
    this.client = null;
    this.starting = null;
    this.inflight = 0;
    this.failures = 0;
    this.onListChanged = () => {};
  }

  /** Le client connecté au processus, lancé (ou relancé) au besoin. */
  get() {
    if (this.client) return Promise.resolve(this.client);
    this.starting ??= this.#spawn().finally(() => {
      this.starting = null;
      this.onSettled();
    });
    return this.starting;
  }

  async #spawn() {
    if (this.after) await this.after;
    if (this.failures) await sleep(Math.min(30_000, 500 * 2 ** this.failures));
    const client = new Client({ name: "mcp-seo-geo-stack-mux", version: "1.0.0" }, { capabilities: {} });
    let home;
    client.onclose = () => {
      dropHome(home);
      if (this.client === client) {
        this.client = null;
        if (stopping || this.retired) return;
        log(`processus serveur MCP n°${this.index} arrêté ; relance`);
        setTimeout(() => this.#restart(), 1000).unref();
      }
    };
    client.onerror = (err) => CFG.debug && log(`processus n°${this.index} :`, err?.message ?? err);
    for (const schema of [T.ToolListChangedNotificationSchema, T.PromptListChangedNotificationSchema,
                          T.ResourceListChangedNotificationSchema]) {
      client.setNotificationHandler(schema, (n) => this.onListChanged(n.method));
    }
    try {
      const env = this.env();
      if (this.ownHome) homes.add(home = mkdtempSync(join(tmpdir(), "mux-profile-"))); // 0700
      const transport = new StdioClientTransport({
        command: CFG.command,
        args: CFG.args,
        env: home ? { ...env, HOME: home } : env, // identifiants Google et clé Bing exportés par entrypoint.sh, ou ceux du profil
        stderr: CFG.debug || process.env.MUX_STDERR === "1" ? "inherit" : "ignore",
      });
      await client.connect(transport, { timeout: 120_000 });
    } catch (err) {
      this.failures++;
      await client.close().catch(() => {});
      dropHome(home);
      throw err;
    }
    this.failures = 0;
    this.client = client;
    return client;
  }

  #restart() {
    if (stopping || this.retired || this.client) return;
    this.get().catch((err) => {
      log(`relance du processus n°${this.index} impossible : ${err?.message ?? err}`);
      if (!this.onDemand) this.#restart();
    });
  }

  async close() {
    await this.client?.close().catch(() => {});
  }

  /** Arrêt définitif : plus aucune relance. */
  retire() {
    this.retired = true;
    return this.close();
  }
}

/** Le routeur entre comptes, ou null avec un seul compte (ou un manifeste inutilisable). */
function createRouter() {
  if (!CFG.router) return null;
  let accounts;
  try {
    accounts = loadAccounts(process.env.DATA_DIR || "/data", CFG.router);
  } catch (err) {
    log(`accounts.json ignoré, seul le premier compte est servi : ${err.message}`);
  }
  if (!accounts) return null;
  const profiles = new ProfilePool({
    max: CFG.maxProfiles,
    primary: AccountRouter.primary(accounts),
    create: (profile, { pinned, ...options }) => new Backend({ ...options, ownHome: true, onDemand: !pinned, env: () => profileEnv(profile) }),
  });
  log(`${Object.entries(accounts).map(([engine, list]) => `${list.length} ${engine}`).join(", ")} : appels dirigés par compte, ` +
      `${profiles.max} processus au plus`);
  return new AccountRouter({
    router: CFG.router, accounts, pool: profiles, send: forward, callSchema: T.CallToolResultSchema, toolsSchema: T.ListToolsResultSchema,
    requestTimeoutMs: CFG.requestTimeoutMs, minRefreshMs: CFG.catalogRefreshMs, debug: CFG.debug ? log : undefined,
  });
}

const router = createRouter();
const pool = router ? [] : Array.from({ length: CFG.backends }, () => new Backend());
const backends = () => (router ? router.pool.backends() : pool);

/** Le processus le moins chargé (à égalité : un déjà lancé). */
function pick() {
  return pool.reduce((best, b) =>
    b.inflight < best.inflight || (b.inflight === best.inflight && b.client && !best.client) ? b : best);
}

// --- Relais des requêtes ------------------------------------------------------------------------

const RELAYED = [
  ["tools", T.ListToolsRequestSchema, T.ListToolsResultSchema],
  ["tools", T.CallToolRequestSchema, T.CallToolResultSchema],
  ["prompts", T.ListPromptsRequestSchema, T.ListPromptsResultSchema],
  ["prompts", T.GetPromptRequestSchema, T.GetPromptResultSchema],
  ["resources", T.ListResourcesRequestSchema, T.ListResourcesResultSchema],
  ["resources", T.ListResourceTemplatesRequestSchema, T.ListResourceTemplatesResultSchema],
  ["resources", T.ReadResourceRequestSchema, T.ReadResourceResultSchema],
  ["completions", T.CompleteRequestSchema, T.CompleteResultSchema],
];

/** Envoie une requête à un processus ; extra : signal, et sendNotification s'il y a une progression à renvoyer. */
async function forward(backend, request, resultSchema, extra) {
  const client = await abortable(backend.get(), extra.signal);
  // Le jeton de progression du client est remplacé par celui du SDK côté processus ;
  // les progressions sont renvoyées au client avec son propre jeton.
  const { _meta, ...params } = request.params ?? {};
  const { progressToken, ...meta } = _meta ?? {};
  const outgoing = Object.keys(meta).length ? { ...params, _meta: meta } : params;
  return client.request({ method: request.method, params: outgoing }, resultSchema, {
    signal: extra.signal, // annulation côté client -> notifications/cancelled au processus
    timeout: CFG.requestTimeoutMs,
    resetTimeoutOnProgress: true,
    onprogress: progressToken === undefined ? undefined : (p) =>
      extra.sendNotification({ method: "notifications/progress", params: { ...p, progressToken } }).catch(() => {}),
  });
}

async function dispatch(request, extra, resultSchema) {
  if (router) return router.handle(request, extra, resultSchema);
  const backend = pick();
  backend.inflight++;
  try {
    return await forward(backend, request, resultSchema, extra);
  } finally {
    backend.inflight--;
  }
}

const BATCH = "x-mux-batch"; // en-tête interne : plusieurs requêtes, donc plusieurs réponses, dans un même POST

// Le mux est le seul client que voit le processus : il lui dit si celui de la session affiche les fiches
// MCP Apps (validation d'un changement Google Ads). Noté dans l'identifiant (UUID de version 8), que la
// session garde quand elle est recréée. Un client plus récent le déclare à chaque requête.
const UI = "io.modelcontextprotocol/ui";
const CARDS_META = "mcp-seo-geo-stack/cards";
const showsCards = (body) => [body].flat().some((m) => m?.method === "initialize" && m.params?.capabilities?.extensions?.[UI]);
const newSessionId = (cards) => (cards ? randomUUID().replace(/^(.{14})4/, "$18") : randomUUID());

function withCards(request, id) {
  const { [CARDS_META]: forged, ...meta } = request.params?._meta ?? {};
  if (id[14] !== "8" && !meta["io.modelcontextprotocol/clientCapabilities"]?.extensions?.[UI]) {
    return forged === undefined ? request : { ...request, params: { ...request.params, _meta: meta } };
  }
  return { ...request, params: { ...request.params, _meta: { ...meta, [CARDS_META]: true } } };
}

const relay = (session, resultSchema) => (request, extra) => {
  // Un appel annulé n'a pas de réponse : sans cela, son flux resterait ouvert et sa session occupée.
  extra.signal.addEventListener("abort", () => {
    if (!extra.requestInfo?.headers[BATCH]) session.transport.closeSSEStream(extra.requestId);
  }, { once: true });
  return abortable(dispatch(withCards(request, session.id), extra, resultSchema), giveUp.signal);
};

// --- Sessions HTTP -----------------------------------------------------------------------------

let serverInfo, serverCapabilities, instructions;
const sessions = new Map(); // id -> { id, server, transport, lastSeen, busy, streams, restored }
const restoring = new Map(); // id -> promesse de la session en cours de recréation
const closedByClient = new Set(); // du plus ancien au plus récent
const SESSION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/; // randomUUID()

function rememberClosed(id) {
  closedByClient.add(id);
  if (closedByClient.size > MAX_CLOSED) closedByClient.delete(closedByClient.values().next().value);
}

async function openSession(id) {
  const server = new Server(serverInfo, { capabilities: serverCapabilities, instructions });
  const session = { id, server, transport: null, lastSeen: Date.now(), busy: 0, streams: 0, restored: false };
  for (const [cap, requestSchema, resultSchema] of RELAYED) {
    if (serverCapabilities[cap]) server.setRequestHandler(requestSchema, relay(session, resultSchema));
  }
  if (serverCapabilities.logging) server.setRequestHandler(T.SetLevelRequestSchema, () => ({}));
  session.transport = new WebStandardStreamableHTTPServerTransport({
    sessionIdGenerator: () => id,
    keepAliveMs: CFG.keepAliveMs, // « : keepalive » entre deux événements, sur les flux GET et POST
    onsessioninitialized: () => sessions.set(id, session),
    onsessionclosed: () => { sessions.delete(id); rememberClosed(id); }, // DELETE du client
  });
  session.transport.onclose = () => {
    if (sessions.get(id) === session) sessions.delete(id);
  };
  await server.connect(session.transport);
  return session;
}

/**
 * Recrée une session sous son identifiant, en rejouant une initialisation à la place du client : même
 * chemin que la sienne, par l'interface publique du SDK. Une seule recréation par identifiant à la fois.
 */
function restoreSession(id, protocolVersion = T.LATEST_PROTOCOL_VERSION) {
  let pending = restoring.get(id);
  if (!pending) {
    pending = (async () => {
      const session = await openSession(id);
      const response = await session.transport.handleRequest(
        new Request("http://mux/", { method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json, text/event-stream" } }),
        { parsedBody: { jsonrpc: "2.0", id: 0, method: "initialize",
          params: { protocolVersion, capabilities: {}, clientInfo: { name: "restored-session", version: "0" } } } });
      const answer = await response.text();
      if (!response.ok || sessions.get(id) !== session) throw new Error(`session non recréée (${response.status}) ${answer}`);
      session.restored = true;
      if (CFG.debug) log("session recréée");
      return session;
    })().finally(() => restoring.delete(id));
    restoring.set(id, pending);
  }
  return pending;
}

function closeSession(id, reason) {
  const session = sessions.get(id);
  if (!session) return;
  sessions.delete(id);
  if (CFG.debug) log(`session fermée (${reason})`);
  session.server.close().catch(() => {});
}

/**
 * Place pour une session de plus : ferme la plus ancienne inactive, de préférence sans flux ouvert (un
 * client dont le flux est coupé se reconnecte aussitôt). false si toutes sont occupées.
 */
function makeRoom() {
  while (sessions.size + restoring.size >= CFG.maxSessions) {
    const [oldest] = [...sessions].filter(([, s]) => !s.busy)
      .sort(([, a], [, b]) => !!a.streams - !!b.streams || a.lastSeen - b.lastSeen);
    if (!oldest) return false;
    closeSession(oldest[0], "plafond de sessions");
  }
  return true;
}

if (CFG.idleMs) setInterval(() => {
  const limit = Date.now() - CFG.idleMs;
  for (const [id, s] of sessions) if (!s.busy && s.lastSeen < limit) closeSession(id, "inactive");
}, Math.min(60_000, CFG.idleMs)).unref();

function broadcast(method) {
  for (const { server } of sessions.values()) server.notification({ method }).catch(() => {});
}
for (const b of router ? backends().slice(0, 1) : pool) b.onListChanged = broadcast;

// --- Serveur HTTP ------------------------------------------------------------------------------

function sendJson(res, status, payload, headers = {}) {
  const body = JSON.stringify(payload);
  res.writeHead(status, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body), ...headers });
  res.end(body);
}

const rpcError = (code, message) => ({ jsonrpc: "2.0", error: { code, message }, id: null });

async function readJson(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > MAX_BODY) throw Object.assign(new Error("body too large"), { status: 413 });
    chunks.push(chunk);
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    throw Object.assign(new Error("invalid JSON"), { status: 400 });
  }
}

const isInitialize = (body) => (Array.isArray(body) ? body : [body]).some((m) => T.isInitializeRequest(m));

/** Passe la requête au transport de la session et relaie sa réponse (JSON, ou flux SSE en continu). */
async function serve(session, req, res, body) {
  const kind = req.method === "GET" ? "streams" : "busy"; // un flux GET ouvert n'est pas une requête en cours
  session[kind]++;
  session.lastSeen = Date.now();
  res.once("close", () => { session[kind]--; session.lastSeen = Date.now(); });
  const headers = Object.entries(req.headers).map(([name, value]) => [name, String(value)]);
  if (Array.isArray(body)) headers.push([BATCH, "1"]);
  const response = await session.transport.handleRequest(
    new Request("http://mux/", { method: req.method, headers }), { parsedBody: body });
  if (!(response.headers.get("content-type") ?? "").startsWith("text/event-stream")) {
    const payload = Buffer.from(await response.arrayBuffer());
    res.writeHead(response.status, { ...Object.fromEntries(response.headers), "Content-Length": payload.length });
    return res.end(payload);
  }
  res.writeHead(response.status, Object.fromEntries(response.headers));
  res.flushHeaders();
  if (kind === "streams" && session.restored) {
    session.restored = false; // une fois : le client a peut-être une liste d'outils périmée
    session.server.sendToolListChanged().catch(() => {});
  }
  // Client parti : pipeline annule le flux, ce que le transport attend pour le libérer.
  await pipeline(Readable.fromWeb(response.body), res).catch(() => {});
}

const notFound = (res) => sendJson(res, 404, rpcError(-32001, "Session not found"));
const stoppingAnswer = (res) => sendJson(res, 503, rpcError(-32000, RESTARTING), { "Retry-After": "5", Connection: "close" });
const tooMany = (res) => sendJson(res, 503, rpcError(-32000, "Too many busy sessions"), { "Retry-After": "5" });

async function handle(req, res) {
  const path = (req.url ?? "/").split("?", 1)[0];
  if (path === CFG.health) {
    const all = backends();
    const ready = all.some((b) => b.client);
    return sendJson(res, ready ? 200 : 503, { status: ready ? "ok" : "starting", sessions: sessions.size,
      backends: all.map((b) => ({ running: !!b.client, inflight: b.inflight })) });
  }
  if (path !== CFG.path) return sendJson(res, 404, { error: "not_found" });
  if (stopping) return stoppingAnswer(res); // connexion gardée ouverte : les nouvelles sont déjà refusées

  const sid = req.headers["mcp-session-id"];
  if (!["GET", "POST", "DELETE"].includes(req.method)) {
    return sendJson(res, 405, rpcError(-32000, "Method not allowed."), { Allow: "GET, POST, DELETE" });
  }
  const body = req.method === "POST" ? await readJson(req) : undefined;
  if (!sid) {
    if (!isInitialize(body)) return sendJson(res, 400, rpcError(-32000, "Bad Request: No valid session ID provided"));
    return makeRoom() ? serve(await openSession(newSessionId(showsCards(body))), req, res, body) : tooMany(res);
  }

  let session = sessions.get(sid) ?? await restoring.get(sid);
  if (req.method === "DELETE") {
    if (req.headers["x-mux-evict"] === "1") { // gate fait de la place : la session pourra revenir
      if (session?.busy) return sendJson(res, 409, rpcError(-32000, "Session busy"));
      closeSession(sid, "plafond de gate");
      return sendJson(res, 200, {});
    }
    if (session) return serve(session, req, res);
    if (!SESSION_ID.test(sid) || closedByClient.has(sid)) return notFound(res);
    rememberClosed(sid);
    return sendJson(res, 200, {});
  }
  while (!session) {
    if (!SESSION_ID.test(sid) || closedByClient.has(sid)) return notFound(res); // le client en rouvre une
    if (!restoring.has(sid) && !makeRoom()) return tooMany(res);
    if (isInitialize(body)) return serve(await openSession(sid), req, res, body);
    await restoreSession(sid, req.headers["mcp-protocol-version"]);
    session = sessions.get(sid); // absente si elle vient d'être refermée pour faire de la place
  }
  return serve(session, req, res, body);
}

const httpServer = http.createServer((req, res) => {
  handle(req, res).catch((err) => {
    if (res.headersSent) return res.destroy();
    sendJson(res, err.status ?? 500, rpcError(-32603, err.status ? err.message : "Internal error"));
    if (!err.status) log("erreur :", err?.message ?? err);
  });
});
httpServer.keepAliveTimeout = 65_000;
httpServer.requestTimeout = 0; // flux SSE longs
httpServer.headersTimeout = 70_000;

// --- Démarrage et arrêt -----------------------------------------------------------------------

async function main() {
  const first = await backends()[0].get(); // capacités, nom et instructions du serveur MCP
  serverInfo = first.getServerVersion() ?? { name: "mcp", version: "0.0.0" };
  const { subscribe, ...resources } = first.getServerCapabilities()?.resources ?? {};
  serverCapabilities = { ...first.getServerCapabilities() };
  if (serverCapabilities.resources) serverCapabilities.resources = resources; // abonnements non relayés
  if (serverCapabilities.tools) serverCapabilities.tools = { ...serverCapabilities.tools, listChanged: true }; // voir serve()
  instructions = first.getInstructions();
  await router?.loadTools();
  for (const b of pool.slice(1)) b.get().catch((err) => log(`processus n°${b.index} :`, err.message));
  // (un échec de démarrage d'un processus secondaire est retenté à sa première requête)
  httpServer.listen(CFG.port, "0.0.0.0", () =>
    log(`${serverInfo.name} ${serverInfo.version} sur :${CFG.port}${CFG.path} ; ` +
        `${router ? "processus par compte" : `${CFG.backends} processus partagés`}, ` +
        `${CFG.maxSessions} sessions max`));
}

async function stop() {
  if (stopping) return;
  stopping = true;
  httpServer.close(); // gate attend le redémarrage pour les requêtes suivantes
  const running = () => [...sessions.values()].reduce((n, s) => n + s.busy, 0);
  const idle = async (ms) => {
    for (const end = Date.now() + ms; running() && Date.now() < end;) await sleep(20);
  };
  await idle(DRAIN_MS);
  if (running()) {
    log(`arrêt : ${running()} appels interrompus`);
    giveUp.abort(Object.assign(new Error(RESTARTING), { code: -32000 }));
    await idle(500); // le temps d'envoyer les erreurs
  }
  for (const id of [...sessions.keys()]) closeSession(id, "arrêt");
  await Promise.race([Promise.all(backends().map((b) => b.close())), sleep(2000)]);
  process.exit(0);
}
process.on("SIGTERM", stop);
process.on("SIGINT", stop);

main().catch((err) => {
  log("démarrage impossible :", err?.message ?? err);
  process.exit(1);
});
