// Plusieurs comptes Google et plusieurs clés Bing derrière un même connecteur (mux.mjs --router).
//
// /setup écrit $DATA_DIR/accounts.json (libellés et chemins, aucun secret). Avec au plus un compte
// par moteur, loadAccounts() rend null et le multiplexeur fonctionne sans routage. Sinon :
//
//   - un profil = { google?, bing? } = un processus serveur MCP avec ces seuls identifiants, lancé à
//     la demande (ProfilePool). Un outil « all » a besoin du bon compte Google ET de la bonne clé Bing
//     dans le même processus : chaque moteur est donc résolu séparément.
//   - le compte vient de l'argument `account` ajouté à chaque outil, sinon du site ou de la propriété
//     demandés, cherchés dans un catalogue rempli par sites_list / get_account_summaries, sinon du
//     premier compte. Ce dernier cas est toujours dit dans la réponse ; un outil qui écrit refuse.
//   - sites_list / get_account_summaries (et, sans site, les diagnostics) interrogent tous les comptes.
//
// Seuls les outils publics des serveurs sont utilisés : leurs mises à jour ne cassent pas le routage.
// Un outil inconnu des tables ci-dessous est routé d'après son schéma.
import { readFileSync, realpathSync, statSync } from "node:fs";
import { isAbsolute, join, relative, resolve, sep } from "node:path";

const ENGINE_NAMES = { google: "Google", bing: "Bing" };

export const ROUTERS = {
  gsc: {
    engines: ["google", "bing"], target: "siteUrl", noun: "site", list: "sites_list", tag: "account",
    // Outils qui interrogent tous les comptes. flat : une liste, au lieu d'une par moteur.
    merged: { sites_list: {}, site_health_check: { unlessTarget: true }, diagnostics: { flat: true } },
    // Moteurs utilisés, quand le paramètre `engine` ne suffit pas à le savoir ([] : aucun compte).
    uses: {
      get_started: [], pagespeed_analyze: [], schema_validate: [],
      analytics_advanced: ["google"], adsense_accounts: ["google"], adsense_report: ["google"], adsense_payments_alerts: ["google"],
      indexing_status: ({ type }) => [type === "quota" ? "bing" : "google"],
      indexing_submit: ({ method }) => ({ index_now: [], remove: ["google"] })[method],
      site_health_check: ({ level, siteUrl }) => (level === "crawl_issues" && siteUrl ? ["bing"] : undefined),
    },
  },
  ga4: {
    // Les résumés GA4 ont déjà un champ `account` (accounts/123).
    engines: ["google"], target: "property_id", noun: "property", list: "get_account_summaries", tag: "google_account",
    merged: { get_account_summaries: { flat: true } }, uses: {},
  },
};

/** Outils qui modifient quelque chose : jamais avec un compte choisi faute de mieux. */
const WRITES = /(^|_)(submit|delete|remove|add|manage)(_|$)/;

const MAX_TARGET = 2048; // un site ou une propriété plus long n'est pas cherché

// --- Manifeste ----------------------------------------------------------------------------------

function inside(root, path) {
  const rel = relative(root, path);
  return rel !== "" && rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel);
}

/** Chemin de l'identifiant, null s'il n'existe pas (ou est vide). Lève une erreur s'il sort de dataDir. */
function credentialPath(dataDir, file) {
  const outside = () => new Error("chemin d'identifiant hors de DATA_DIR");
  if (typeof file !== "string" || !file || isAbsolute(file)) throw outside();
  const path = resolve(dataDir, file);
  if (!inside(resolve(dataDir), path)) throw outside();
  let real;
  try {
    real = realpathSync(path);
  } catch {
    return null;
  }
  if (!inside(realpathSync(dataDir), real)) throw outside(); // lien symbolique
  const stat = statSync(real);
  return stat.isFile() && stat.size > 0 ? path : null;
}

/** Comptes par moteur { google: [...], bing: [...] }, ou null si un seul compte suffit (pas de routage). */
export function loadAccounts(dataDir, router) {
  let raw;
  try {
    raw = readFileSync(join(dataDir, "accounts.json"), "utf8");
  } catch (err) {
    if (err.code === "ENOENT") return null;
    throw err;
  }
  let manifest;
  try {
    manifest = JSON.parse(raw);
  } catch {
    throw new Error("JSON invalide");
  }
  if (!manifest || typeof manifest !== "object" || Array.isArray(manifest)) throw new Error("objet JSON attendu");
  const accounts = {};
  const labels = new Set();
  for (const engine of Object.keys(ENGINE_NAMES)) {
    const entries = manifest[engine] ?? [];
    if (!Array.isArray(entries)) throw new Error(`« ${engine} » n'est pas une liste`);
    accounts[engine] = [];
    for (const entry of entries) {
      const label = typeof entry?.label === "string" ? entry.label.trim() : "";
      if (!label) throw new Error("compte sans libellé");
      if (labels.has(label.toLowerCase())) throw new Error("libellé en double");
      labels.add(label.toLowerCase());
      const path = credentialPath(dataDir, entry.file);
      if (path) accounts[engine].push({ engine, label, path, index: accounts[engine].length });
    }
  }
  const used = Object.fromEntries(ROUTERS[router].engines.map((e) => [e, accounts[e]]));
  return Object.values(used).some((list) => list.length > 1) ? used : null;
}

/** Environnement d'un profil : ses identifiants et aucun autre (le dossier personnel est ajouté par mux.mjs). */
export function profileEnv({ google, bing }, base = process.env) {
  const env = { ...base };
  for (const name of ["GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLIENT_EMAIL", "GOOGLE_PRIVATE_KEY", "BING_API_KEY"]) delete env[name];
  if (google) env.GOOGLE_APPLICATION_CREDENTIALS = google.path;
  if (bing) env.BING_API_KEY = readFileSync(bing.path, "utf8").trim();
  return env;
}

// --- Correspondance site ou propriété -> compte ----------------------------------------------------

function asciiHost(host) {
  try {
    return new URL(`http://${host}`).hostname; // minuscules, sans port, punycode
  } catch {
    return host.toLowerCase();
  }
}

/** Texte d'une cible ; vide si elle est inutilisable. */
const targetText = (value) => {
  const text = typeof value === "string" || typeof value === "number" ? String(value) : "";
  return text.length > MAX_TARGET ? "" : text.trim();
};

/** Sans les c finaux. Pas de regex : /\/+$/ est quadratique sur une longue suite de / au milieu du texte. */
function trimEnd(text, c) {
  let end = text.length;
  while (end && text[end - 1] === c) end--;
  return text.slice(0, end);
}

/** Forme comparable d'une propriété : schéma et hôte en minuscules, casse du chemin gardée, sans / final. */
export function parseSite(site) {
  const text = targetText(site);
  const domain = /^sc-domain:\s*([^/]*)/i.exec(text);
  if (domain) {
    const host = asciiHost(domain[1]);
    return { kind: "domain", host, path: "", key: `sc-domain:${host}` };
  }
  const [, scheme, authority, rest] = /^(?:([a-z][a-z0-9+.-]*):\/\/)?([^/?#]*)(.*)$/is.exec(text);
  const host = authority ? asciiHost(authority) : "";
  const port = /:\d+$/.exec(authority)?.[0] ?? "";
  const path = trimEnd(rest, "/");
  return { kind: scheme ? "url" : "bare", host, path, key: `${scheme ? `${scheme.toLowerCase()}://` : ""}${host}${port}${path}` };
}

/** Proximité [rang, départage] entre le site demandé et une propriété du catalogue ; null si aucune. */
function siteRank(target, prop) {
  if (prop.key === target.key) return [5, 0];
  const sameHost = prop.host === target.host;
  if (prop.kind === "domain") {
    if (sameHost) return [4, 0];
    return target.host.endsWith(`.${prop.host}`) ? [2, prop.host.length] : null; // domaine parent le plus proche
  }
  if (!sameHost) return null;
  // Demande sans URL précise (example.com, ou sc-domain: côté Bing) : la racine du même hôte convient.
  if (target.kind !== "url") return [3, prop.path ? 0 : 1];
  return [1, target.key.startsWith(`${prop.key}/`) ? prop.key.length : 0];
}

const LEVELS = { siteOwner: 3, siteFullUser: 2, siteRestrictedUser: 1 };

const siteIndex = {
  parse: parseSite,
  valid: (target) => target.host !== "",
  // Google : { siteUrl, permissionLevel } ; Bing : { Url, IsVerified }
  read: (entry) => {
    const url = entry?.siteUrl ?? entry?.Url;
    if (typeof url !== "string") return [];
    const verified = entry.permissionLevel !== "siteUnverifiedUser" && entry.IsVerified !== false;
    const prop = parseSite(url);
    // Bing n'a pas de niveau : toute propriété validée y vaut le plus haut.
    const level = entry.siteUrl === undefined ? LEVELS.siteOwner : LEVELS[entry.permissionLevel] ?? 0;
    return prop.host ? [{ ...prop, verified: verified ? 1 : 0, level, bing: entry.siteUrl === undefined }] : [];
  },
  score: (target, prop) => {
    const rank = siteRank(target, prop);
    return rank && [prop.verified, ...rank, prop.level];
  },
  /** Aucune autre propriété ne conviendrait mieux, à part la même avec plus de droits. */
  exact: (target, prop) => prop.verified === 1 && (prop.key === target.key ||
    (target.kind !== "url" && prop.host === target.host && (prop.kind === "domain" || (prop.bing && !prop.path)))),
  best: (prop) => prop.level === LEVELS.siteOwner,
};

/** 123, "123" ou "properties/123" -> "123". */
export function propertyKey(value) {
  const digits = targetText(value).replace(/^properties\//, "");
  return /^\d+$/.test(digits) ? digits.replace(/^0+(?=\d)/, "") : "";
}

const propertyIndex = {
  parse: propertyKey,
  valid: (target) => target !== "",
  read: (entry) => (Array.isArray(entry?.property_summaries) ? entry.property_summaries : [])
    .map((p) => propertyKey(p?.property)).filter(Boolean),
  score: (target, prop) => (prop === target ? [1] : null),
  exact: () => true,
  best: () => true,
};

const greater = (a, b) => {
  for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return a[i] > b[i];
  return false; // à égalité, l'ordre du manifeste l'emporte
};

/** La promesse, ou un rejet dès que le signal est interrompu (la tâche partagée, elle, continue). */
export function abortable(promise, signal) {
  if (!signal) return promise;
  return new Promise((ok, fail) => {
    const onAbort = () => fail(signal.reason);
    if (signal.aborted) onAbort();
    else signal.addEventListener("abort", onAbort, { once: true });
    promise.then(ok, fail).finally(() => signal.removeEventListener("abort", onAbort));
  });
}

// --- Processus par profil ------------------------------------------------------------------------

/**
 * Un processus par profil, `max` au plus : au-delà, le profil inactif le moins récemment utilisé est
 * arrêté (jamais un profil occupé ou en cours de lancement, ni le profil principal) ; si tous sont
 * occupés, la requête attend. create(profile, { pinned, after, onSettled }) rend un Backend.
 */
export class ProfilePool {
  #slots = new Map(); // clé -> { backend, lastUsed, pinned }
  #waiters = new Set();
  #clock = 0;

  constructor({ max, create, primary }) {
    this.max = Math.max(2, max); // le profil principal et un autre
    this.create = create;
    this.primaryKey = this.#key(primary);
    this.#add(primary);
  }

  #key = (profile) => `${profile.google?.path ?? ""}|${profile.bing?.path ?? ""}`;

  #add(profile, after) {
    const key = this.#key(profile);
    const pinned = key === this.primaryKey;
    const backend = this.create(profile, { pinned, after, onSettled: () => this.#wake() });
    const slot = { pinned, lastUsed: ++this.#clock, backend };
    this.#slots.set(key, slot);
    return slot;
  }

  #wake() {
    const waiters = [...this.#waiters];
    this.#waiters.clear();
    for (const wake of waiters) wake();
  }

  /** Le profil principal est le premier. */
  backends() {
    return [...this.#slots.values()].map((slot) => slot.backend);
  }

  async #reserve(profile, signal) {
    for (;;) {
      signal?.throwIfAborted();
      let slot = this.#slots.get(this.#key(profile));
      if (!slot) {
        let after;
        if (this.#slots.size >= this.max) {
          const [victim] = [...this.#slots]
            .filter(([, s]) => !s.pinned && !s.backend.inflight && !s.backend.starting)
            .sort(([, a], [, b]) => a.lastUsed - b.lastUsed);
          if (!victim) {
            await abortable(new Promise((wake) => this.#waiters.add(wake)), signal);
            continue;
          }
          this.#slots.delete(victim[0]);
          after = victim[1].backend.retire(); // le remplaçant démarre une fois l'ancien arrêté
        }
        slot = this.#add(profile, after);
      }
      slot.backend.inflight++; // réservé dès maintenant : il ne peut plus être arrêté
      return slot;
    }
  }

  async run(profile, signal, task) {
    const slot = await this.#reserve(profile, signal);
    try {
      return await task(slot.backend);
    } finally {
      slot.backend.inflight--;
      slot.lastUsed = ++this.#clock;
      this.#wake();
    }
  }
}

// --- Catalogue des sites et propriétés de chaque compte ----------------------------------------------

/**
 * fetch(account) rend les entrées brutes d'un compte. Un échec n'est pas retenu comme une liste vide :
 * le compte est redemandé à une recherche suivante, au plus une fois par minIntervalMs.
 *
 * Une recherche n'attend une lecture que lookupWaitMs au plus (la lecture continue en arrière-plan), et
 * pas du tout celle d'un compte qui a déjà dépassé ce délai. Un site introuvable, ou trouvé seulement
 * par approximation, fait relire les comptes une fois, puis plus avant missMs.
 */
export class Catalog {
  #states = new Map(); // compte -> { items, at, error, attempted, started, pending, slow }
  #asked = new Map(); // moteur et cible sans correspondance exacte -> première demande

  constructor({ accounts, index, fetch, minIntervalMs, lookupWaitMs = 5000, missMs = 15 * 60_000, maxAgeMs = 60 * 60_000 }) {
    Object.assign(this, { accounts, index, fetch, minIntervalMs, lookupWaitMs, missMs, maxAgeMs });
    for (const account of Object.values(accounts).flat()) {
      this.#states.set(account, { items: [], at: 0, error: null, attempted: 0, started: 0, pending: null, slow: false });
    }
  }

  store(account, entries) {
    Object.assign(this.#states.get(account), { items: entries.flatMap(this.index.read), at: Date.now(), error: null, slow: false });
  }

  /** Lecture ratée : le dernier contenu connu est gardé. */
  fail(account, err) {
    this.#states.get(account).error = String(err?.message ?? err);
  }

  /** Pourquoi la liste d'un compte est inconnue ou périmée ; null si elle a été lue, ou jamais demandée. */
  problem(account) {
    const state = this.#states.get(account);
    return state.error ?? (state.at || !state.started ? null : "no answer yet");
  }

  /** Relit un compte ; les demandes simultanées partagent le même appel. */
  #refresh(account) {
    const state = this.#states.get(account);
    if (state.pending || Date.now() - state.attempted < this.minIntervalMs) return;
    state.started = Date.now();
    state.pending = Promise.resolve()
      .then(() => this.fetch(account))
      .then((entries) => this.store(account, entries), (err) => {
        this.fail(account, err);
        state.slow = Date.now() - state.started >= this.lookupWaitMs;
      })
      .finally(() => {
        state.pending = null;
        state.attempted = Date.now();
      });
  }

  #best(engine, target) {
    let best = null;
    for (const account of this.accounts[engine]) {
      for (const prop of this.#states.get(account).items) {
        const score = this.index.score(target, prop);
        if (score && (!best || greater(score, best.score))) best = { score, account, prop };
      }
    }
    return best;
  }

  /** La meilleure correspondance, une fois ces comptes relus ou dès qu'aucun ne peut faire mieux. */
  async #readThenBest(engine, target, accounts, signal) {
    for (const account of accounts) this.#refresh(account);
    const states = accounts.map((account) => this.#states.get(account));
    for (;;) {
      const best = this.#best(engine, target);
      if (best && this.index.exact(target, best.prop) && this.index.best(best.prop)) return best;
      const left = (state) => state.started + this.lookupWaitMs - Date.now();
      const waiting = states.filter((state) => state.pending && !state.slow && left(state) > 0);
      if (!waiting.length) return best;
      let timer;
      const timeout = new Promise((done) => { timer = setTimeout(done, Math.min(...waiting.map(left))); });
      try {
        await abortable(Promise.race([timeout, ...waiting.map((state) => state.pending)]), signal);
      } finally {
        clearTimeout(timer);
      }
    }
  }

  /** Date de la première demande de cette cible, oubliée après missMs. */
  #firstAsked(key) {
    const known = this.#asked.get(key);
    if (known && Date.now() - known < this.missMs) return known;
    this.#asked.delete(key);
    this.#asked.set(key, Date.now());
    if (this.#asked.size > 1000) this.#asked.delete(this.#asked.keys().next().value);
    return this.#asked.get(key);
  }

  /** Le compte qui a ce site ou cette propriété, ou undefined. cachedOnly : sans interroger les comptes. */
  async find(engine, value, { signal, cachedOnly = false } = {}) {
    const target = this.index.parse(value);
    if (!this.index.valid(target)) return undefined;
    if (cachedOnly) return this.#best(engine, target)?.account;
    const accounts = this.accounts[engine];
    const at = (account) => this.#states.get(account).at;
    // Comptes jamais lus.
    let hit = await this.#readThenBest(engine, target, accounts.filter((a) => !at(a) && !this.#states.get(a).attempted), signal);
    if (!hit || !this.index.exact(target, hit.prop)) {
      // Le site a pu être ajouté depuis, dans un autre compte s'il s'agit d'un domaine parent.
      const asked = this.#firstAsked(`${engine} ${target.key ?? target}`);
      hit = await this.#readThenBest(engine, target, accounts.filter((a) => at(a) < asked), signal);
    }
    for (const a of accounts) if (Date.now() - at(a) > this.maxAgeMs) this.#refresh(a); // en arrière-plan
    return hit?.account;
  }
}

// --- Réponses des outils ------------------------------------------------------------------------------

const textOf = (result) => (result?.content ?? []).filter((c) => c?.type === "text").map((c) => c.text).join("\n");
const jsonResult = (value, extra = {}) => ({ content: [{ type: "text", text: JSON.stringify(value, null, 2) }], ...extra });
const errorResult = (text) => ({ content: [{ type: "text", text }], isError: true });

/** Première valeur JSON d'un texte : search-console-mcp ajoute parfois un avis de mise à jour après. */
export function firstJson(text) {
  try {
    return JSON.parse(text);
  } catch { /* suite */ }
  let depth = 0, quoted = false;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quoted) {
      if (c === "\\") i++;
      else if (c === '"') quoted = false;
    } else if (c === '"') quoted = true;
    else if (c === "{" || c === "[") depth++;
    else if ((c === "}" || c === "]") && --depth === 0) return JSON.parse(text.slice(0, i + 1));
  }
  throw new SyntaxError("no JSON value");
}

/** Les entrées d'une réponse, par moteur ou non (flat) ; lève l'erreur que le serveur y signale. */
export function readEntries({ flat = false }, engine, result) {
  const text = textOf(result);
  let data;
  try {
    data = firstJson(text);
  } catch {
    throw new Error(text || "empty answer");
  }
  if (!flat && !result.isError) data = data?.[engine];
  if (Array.isArray(data) && !result.isError) return data;
  throw new Error(typeof data?.error === "string" ? data.error : text);
}

/** Texte d'origine extérieure repris dans une note : une ligne, courte. */
const brief = (value, max = 100) => {
  const text = String(value).slice(0, max * 4).replace(/\s+/g, " ").trim();
  return text.length > max ? `${text.slice(0, max)}...` : text;
};

// --- Routage --------------------------------------------------------------------------------------------

/**
 * pool : ProfilePool ; send(backend, request, resultSchema, extra) relaie une requête à un processus ;
 * callSchema et toolsSchema : schémas d'une réponse tools/call et tools/list.
 */
export class AccountRouter {
  #tools = new Map(); // nom -> définition donnée par le serveur

  constructor({ router, accounts, pool, send, callSchema, toolsSchema, requestTimeoutMs, minRefreshMs, debug = () => {} }) {
    Object.assign(this, { router, spec: ROUTERS[router], accounts, pool, send, callSchema, toolsSchema, requestTimeoutMs, debug });
    this.all = Object.values(accounts).flat();
    this.listTimeoutMs = Math.min(45_000, requestTimeoutMs); // un compte bloqué ne retient pas les autres
    this.catalog = new Catalog({
      accounts, minIntervalMs: minRefreshMs, index: router === "gsc" ? siteIndex : propertyIndex,
      fetch: (account) => this.#fetchEntries(account, this.spec.list, {}),
    });
  }

  static primary = (accounts) => Object.fromEntries(Object.entries(accounts).map(([engine, list]) => [engine, list[0]]));

  /** Profil de base d'un compte : l'autre moteur vient du compte de même rang, sinon du premier. */
  #baseProfile(account) {
    const paired = Object.entries(this.accounts).map(([engine, list]) => [engine, list[account.index] ?? list[0]]);
    return { ...Object.fromEntries(paired), [account.engine]: account };
  }

  /** Lit les schémas des outils, dont dépend le routage : à appeler avant la première requête. */
  async loadTools() {
    await this.handle({ method: "tools/list" }, { signal: new AbortController().signal }, this.toolsSchema);
  }

  async handle(request, extra, resultSchema) {
    if (request.method === "tools/call") return this.#callTool(request, extra);
    const answer = await this.#relay(AccountRouter.primary(this.accounts), request, extra, resultSchema);
    if (request.method !== "tools/list") return answer;
    for (const tool of answer.tools) this.#tools.set(tool.name, tool);
    return { ...answer, tools: answer.tools.map((t) => this.#describe(t)) };
  }

  #relay(profile, request, extra, resultSchema) {
    // Seule l'attente d'un processus libre est bornée ici ; send() gère le délai de la requête.
    const signal = AbortSignal.any([extra.signal, AbortSignal.timeout(this.requestTimeoutMs)]);
    return this.pool.run(profile, signal, (backend) => this.send(backend, request, resultSchema, extra));
  }

  // --- Ce que fait un outil, d'après son schéma

  #param = (name, param) => this.#tools.get(name)?.inputSchema?.properties?.[param];

  /** Moteurs dont un appel utilise le compte. */
  #engines(name, args) {
    const known = Object.hasOwn(this.spec.uses, name) ? this.spec.uses[name] : undefined;
    const uses = typeof known === "function" ? known(args) : known;
    if (uses) return uses;
    const { engines } = this.spec;
    const byDefault = /\(default: (\w+)\)/.exec(this.#param(name, "engine")?.description ?? "")?.[1];
    const engine = args.engine ?? byDefault;
    return engines.includes(engine) ? [engine] : engines;
  }

  /** L'appel nomme un site ou une propriété. */
  #hasTarget = (args) => args[this.spec.target] !== undefined && args[this.spec.target] !== null && args[this.spec.target] !== "";

  /** La fusion à faire si l'appel couvre tous les comptes, sinon null. */
  #merge(name, args) {
    const merge = Object.hasOwn(this.spec.merged, name) ? this.spec.merged[name] : null;
    return merge?.unlessTarget && this.#hasTarget(args) ? null : merge;
  }

  /** accounts_manage et ses anciens noms (accounts_list, accounts_remove...) : ils écrivent une configuration locale au processus. */
  #managesAccounts = (name) => this.router === "gsc" && name.startsWith("accounts_");

  #labels = (accounts) => accounts.map((a) => a.label).join(", ");
  #byEngine = (engines) => engines.filter((e) => this.accounts[e].length)
    .map((e) => `${ENGINE_NAMES[e]}: ${this.#labels(this.accounts[e])}`).join("; ");

  /** Définition d'un outil, avec l'argument `account`. */
  #describe(tool) {
    const { outputSchema, ...rest } = tool;
    const { name } = tool;
    const { target, tag, uses } = this.spec;
    const params = tool.inputSchema?.properties ?? {};
    const always = Array.isArray(uses[name]) && uses[name].some((e) => this.accounts[e].length) ? uses[name] : this.spec.engines;
    const accounts = always.flatMap((e) => this.accounts[e]);
    const first = always.map((e) => this.accounts[e][0]?.label).filter(Boolean).join(" and ");
    const merge = Object.hasOwn(this.spec.merged, name) ? this.spec.merged[name] : null;
    const optional = !tool.inputSchema?.required?.includes(target);
    const unused = this.#managesAccounts(name) || uses[name]?.length === 0;
    let usage;
    if (unused) usage = "Not used by this tool.";
    else if (merge?.unlessTarget) usage = `Linked account to use. Omit to select it from ${target}, or to cover all linked accounts without ${target}.`;
    else if (merge) usage = "Linked account to use. Omit to cover all linked accounts.";
    else if (params[target]) usage = `Linked account to use. Omit to select it from ${target}${optional ? ` (without ${target}: ${first})` : ""}.`;
    else usage = `Linked account to use. Omit to use ${first}.`;
    if (params.engine) usage += " When engine is omitted, only this account's engine is used.";
    if (!unused) usage += ` ${this.#byEngine(always)}.`;
    const note = merge && `${merge.unlessTarget ? `Without ${target}, covers` : "Covers"} all linked accounts; ` +
      `"${tag}" in each entry is the linked account it comes from.`;
    return {
      ...rest,
      ...(note ? { description: `${tool.description ?? ""} ${note}`.trim() } : {}),
      inputSchema: {
        ...tool.inputSchema,
        properties: { ...params, account: { type: "string", enum: accounts.map((a) => a.label), description: usage } },
      },
      // Les réponses composées ici n'ont pas de structuredContent.
      ...(outputSchema && !merge && !this.#managesAccounts(name) ? { outputSchema } : {}),
    };
  }

  // --- Appels

  async #callTool(request, extra) {
    const { name } = request.params;
    const { account: label, ...args } = request.params.arguments ?? {};
    let chosen;
    if (label !== undefined && label !== null && label !== "") {
      const wanted = typeof label === "string" ? label.trim().toLowerCase() : "";
      chosen = this.all.find((a) => a.label.toLowerCase() === wanted);
      if (!chosen) return errorResult(`Unknown account. Linked accounts: ${this.#labels(this.all)}.`);
    }
    if (this.#managesAccounts(name)) return this.#manageAccounts(name, args);
    if (chosen) {
      if (args.engine === undefined && this.#param(name, "engine")) args.engine = chosen.engine;
      const others = this.spec.engines.filter((e) => e !== chosen.engine);
      if (others.includes(args.engine)) return this.#mismatch(chosen, `engine is "${args.engine}"`, [args.engine], "Omit engine, or choose");
      const engines = this.#engines(name, args);
      if (engines.length && !engines.includes(chosen.engine)) {
        return this.#mismatch(chosen, `this ${name} call only works with ${ENGINE_NAMES[engines[0]]}`, engines, "Choose");
      }
    }
    const merge = this.#merge(name, args);
    if (merge) {
      const targets = chosen ? [chosen] : this.#engines(name, args).flatMap((e) => this.accounts[e]);
      if (targets.length) return this.#mergeAnswers(name, merge, targets, args, extra);
      // Moteur sans compte : le serveur répond lui-même.
    }
    const { profile, guesses } = await this.#resolve(name, args, chosen, extra.signal);
    if (guesses.length && WRITES.test(name) && this.#hasTarget(args)) return this.#refuseWrite(name, guesses, args);
    this.debug(`${name} -> ${this.#labels(Object.values(profile).filter(Boolean))}`);
    const routed = request.params.arguments ? { ...request, params: { ...request.params, arguments: args } } : request;
    const result = await this.#relay(profile, routed, extra, this.callSchema);
    if (!guesses.length) return result;
    const note = guesses.map((engine) => this.#fallbackNote(engine, args)).join("\n");
    return { ...result, content: [...(result.content ?? []), { type: "text", text: note }] };
  }

  #mismatch = (chosen, why, engines, advice) => errorResult(
    `"${chosen.label}" is a ${ENGINE_NAMES[chosen.engine]} account, but ${why}. ${advice} one of: ${this.#byEngine(engines) || "none linked"}.`);

  #manageAccounts(name, args) {
    if (name === "accounts_list" || (name === "accounts_manage" && args.action === "list")) {
      return jsonResult(this.all.map((a) => ({ account: a.label, engine: a.engine, primary: a.index === 0 })));
    }
    return errorResult("Accounts are managed by the owner on the /setup page of this server.");
  }

  /**
   * Chaque moteur séparément : compte demandé, sinon celui qui a le site ou la propriété, sinon le premier.
   * guesses : moteurs utilisés dont le compte a été pris faute de mieux, parmi plusieurs.
   */
  async #resolve(name, args, chosen, signal) {
    const { engines, target } = this.spec;
    const used = this.#engines(name, args);
    if (!used.length) return { profile: AccountRouter.primary(this.accounts), guesses: [] };
    const found = {};
    await Promise.all(engines.map(async (engine) => {
      const list = this.accounts[engine];
      if (chosen?.engine === engine) found[engine] = chosen;
      else if (list.length === 1) found[engine] = list[0];
      else if (list.length && this.#hasTarget(args)) {
        found[engine] = await this.catalog.find(engine, args[target], { signal, cachedOnly: !used.includes(engine) });
      }
    }));
    const guesses = used.filter((engine) => !found[engine] && this.accounts[engine].length);
    // Moteur inutilisé et compte inconnu : autant prendre le profil de base du moteur demandé.
    if (used.length === 1 && found[used[0]]) {
      const base = this.#baseProfile(found[used[0]]);
      for (const engine of engines) found[engine] ??= base[engine];
    }
    return { profile: Object.fromEntries(engines.map((engine) => [engine, found[engine] ?? this.accounts[engine][0]])), guesses };
  }

  // --- Compte pris faute de mieux : toujours dit

  /** « no linked Bing account has ... », ou les comptes dont la liste n'a pas pu être lue. */
  #whyUnknown(engine, args) {
    const { noun, target } = this.spec;
    const wanted = `the ${noun} "${brief(typeof args[target] === "object" ? JSON.stringify(args[target]) : args[target])}"`;
    const unread = this.accounts[engine].map((a) => [a, this.catalog.problem(a)]).filter(([, problem]) => problem !== null);
    if (!unread.length) return `no linked ${ENGINE_NAMES[engine]} account has ${wanted}`;
    return `${unread.map(([a, problem]) => `the ${ENGINE_NAMES[engine]} account ${a.label} could not be read (${brief(problem)})`).join(", ")}, ` +
      (unread.length < this.accounts[engine].length ? `and no other one has ${wanted}` : `so the one that has ${wanted} is unknown`);
  }

  #fallbackNote(engine, args) {
    const [first, ...others] = this.accounts[engine];
    const why = this.#hasTarget(args) ? `${this.#whyUnknown(engine, args)}. ` : "";
    return `Note: ${why}${why ? "The" : "the"} ${ENGINE_NAMES[engine]} part of this answer comes from ${first.label}. ` +
      `To use another account, pass account: ${this.#labels(others)}.`;
  }

  #refuseWrite(name, guesses, args) {
    const why = guesses.map((engine) => this.#whyUnknown(engine, args)).join("; ");
    // L'autre moteur de l'appel, dont le compte est sûr : il peut être demandé seul.
    const [sure] = this.#engines(name, args).filter((e) => !guesses.includes(e) && this.accounts[e].length);
    const other = sure && this.#param(name, "engine") ? `, or engine: "${sure}" to leave ${ENGINE_NAMES[guesses[0]]} out` : "";
    return errorResult(`Nothing was changed: ${why}. Pass account to choose one (${this.#byEngine(guesses)})${other}.`);
  }

  // --- Réponses de plusieurs comptes

  /** Les entrées d'un compte pour un outil fusionné. */
  async #fetchEntries(account, name, args, clientSignal) {
    // Délai et annulation détachés dès la réponse : le SDK annulerait sinon une requête déjà terminée.
    const ctl = new AbortController();
    const { signal } = ctl;
    const onCancel = () => ctl.abort(clientSignal.reason);
    if (clientSignal?.aborted) onCancel();
    clientSignal?.addEventListener("abort", onCancel, { once: true });
    const limit = name === this.spec.list ? this.listTimeoutMs : this.requestTimeoutMs;
    const timer = setTimeout(() => ctl.abort(new Error(`no answer after ${Math.round(limit / 1000)} s`)), limit);
    const params = { name, arguments: this.#param(name, "engine") ? { ...args, engine: account.engine } : args };
    try {
      const result = await this.pool.run(this.#baseProfile(account), signal, (backend) =>
        this.send(backend, { method: "tools/call", params }, this.callSchema, { signal }));
      return readEntries(this.spec.merged[name], account.engine, result);
    } catch (err) {
      const error = signal.aborted ? signal.reason : err;
      this.debug(`${name} : échec pour ${account.label} : ${error?.message ?? error}`);
      throw error;
    } finally {
      clearTimeout(timer);
      clientSignal?.removeEventListener("abort", onCancel);
    }
  }

  async #mergeAnswers(name, { flat }, targets, args, extra) {
    const { tag, list } = this.spec;
    const progressToken = extra._meta?.progressToken;
    let done = 0;
    const answers = await Promise.all(targets.map(async (account) => {
      let answer;
      try {
        answer = { entries: await this.#fetchEntries(account, name, args, extra.signal) };
        if (name === list) this.catalog.store(account, answer.entries);
      } catch (err) {
        answer = { entries: [], error: String(err?.message ?? err) };
        if (name === list && !extra.signal.aborted) this.catalog.fail(account, err);
      }
      // Une seule progression, en comptes terminés : celles des processus se contrediraient.
      if (progressToken !== undefined) {
        extra.sendNotification({ method: "notifications/progress",
          params: { progressToken, progress: ++done, total: targets.length } }).catch(() => {});
      }
      return { account, ...answer };
    }));
    extra.signal.throwIfAborted();
    const errors = answers.filter((a) => a.error !== undefined).map(({ account, error }) =>
      ({ [tag]: account.label, ...(this.router === "gsc" ? { engine: account.engine } : {}), error }));
    const tagged = (engine) => answers.filter((a) => a.account.engine === engine).flatMap(({ account, entries }) =>
      entries.filter((entry) => (entry?.engine ?? engine) === engine).map((entry) => ({ ...entry, [tag]: account.label })));
    const status = errors.length === targets.length ? { isError: true } : {};
    const engines = [...new Set(targets.map((a) => a.engine))];
    if (!flat) {
      const merged = Object.fromEntries(engines.map((e) => [e, bySeverity(tagged(e))]));
      return jsonResult({ ...merged, ...(errors.length ? { errors } : {}) }, status);
    }
    // Une liste le reste, les erreurs suivent dans un second bloc.
    const result = jsonResult(engines.flatMap(tagged), status);
    if (errors.length) result.content.push({ type: "text", text: JSON.stringify({ errors }, null, 2) });
    return result;
  }
}

/** Bilans de site_health_check : les plus graves d'abord, comme dans une réponse simple. */
const SEVERITY = { critical: 0, warning: 1, healthy: 2 };
const bySeverity = (entries) => [...entries].sort((a, b) => (SEVERITY[a.status] ?? 0) - (SEVERITY[b.status] ?? 0));
