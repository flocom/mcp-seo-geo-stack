# mcp-seo-geo-stack — Self-hosted MCP server for Google Search Console, Bing Webmaster Tools & Google Analytics 4 (Claude connector)

**mcp-seo-geo-stack** is a self-hosted, Docker-based [Model Context Protocol (MCP)](https://modelcontextprotocol.io) stack that turns your Google Search Console, Bing Webmaster Tools and Google Analytics 4 data into a **private Claude custom connector**. It runs on an arm64 server (such as Oracle Cloud Ampere), is published through a Cloudflare Tunnel with no open ports, and only your own Google account can use it, enforced by Cloudflare Access. A third, optional connector reads and manages your [Google Ads](#google-ads-optional) campaigns.

🇫🇷 Français : [README.fr.md](README.fr.md)

[![build](https://github.com/flocom/mcp-seo-geo-stack/actions/workflows/build.yml/badge.svg)](https://github.com/flocom/mcp-seo-geo-stack/actions/workflows/build.yml)
[![tests](https://github.com/flocom/mcp-seo-geo-stack/actions/workflows/test.yml/badge.svg)](https://github.com/flocom/mcp-seo-geo-stack/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Platform: linux/arm64](https://img.shields.io/badge/platform-linux%2Farm64-orange.svg)

Ask Claude about your organic search and analytics in plain language. For example: *"Which queries lost clicks in Google and Bing over the last 28 days?"* Claude answers with your live data.

---

## Key features

- **Three data sources, one stack**: Google Search Console API, Bing Webmaster API and the GA4 Data and Admin APIs, all exposed as MCP tools.
- **One Google consent**: a single OAuth sign-in grants `webmasters.readonly` and `analytics.readonly` to both MCP servers. `adwords` is added only if you enable Google Ads.
- **Several accounts at once**: link more Google accounts and Bing API keys on `/setup`, and query them all through the same two connectors (see [Several Google accounts and Bing keys](#several-google-accounts-and-bing-keys)).
- **Google Ads, optional**: reports and campaign changes through a third connector, off until you enable it on `/setup`. Every change is previewed and needs your approval (see [Google Ads](#google-ads-optional)).
- **No files to copy**: you sign in to Google in your browser on the published server. No credentials JSON is prepared on another machine.
- **Minimal `.env`**: the tunnel token plus two non-secret Cloudflare Access identifiers (team domain and application AUD). You enter the Google OAuth client and the Bing API key on a web `/setup` page, and they are stored in a persistent Docker volume.
- **Zero open ports**: traffic goes out through a Cloudflare Tunnel. Cloudflare Access (Managed OAuth and Dynamic Client Registration) lets in only your email address.
- **Signed identity, not a header**: every request to `/setup` and to the MCP servers must carry a Cloudflare Access JWT whose RS256 signature, issuer, audience and expiry are verified. Even a route published without Access by mistake exposes nothing.
- **Native arm64**: images are built natively on the Oracle server or on a GitHub ARM runner. No QEMU, no multi-arch.
- **Hardened**: containers run as non-root, with a read-only filesystem and no Linux capabilities. MCP payloads are not logged.
- **Updates itself**: versions are pinned. Renovate opens a pull request for every npm, PyPI, Docker and Actions update and merges it on its own once the full test suite passes on arm64, except AdLoop (Google Ads), which waits for your review. The `updater` service then deploys the new version on your server within minutes. No SSH, no manual `git pull`.

## Architecture

```
Claude ──HTTPS──▶ Cloudflare Access (Managed OAuth + DCR, policy = your email)
                      │
                      ▼  tunnel (outbound only)
                 cloudflared ──┬──▶ setup:8080   /setup, /setup/callback        (verifies the Access JWT)
                               └──▶ gate:8080    /gsc-bing/mcp, /ga4/mcp, /google-ads/mcp   (verifies the Access JWT)
                                       │  internal "backend" network only
                                       ├──▶ gsc-bing:8000    (search-console-mcp 2.1.4 via mux, a few shared processes)
                                       ├──▶ ga4:8000         (analytics-mcp 1.1.0 via mux, a few shared processes)
                                       │  separate "ads" network
                                       └──▶ google-ads:8000  (optional: AdLoop 0.64.3 via mux, one process)

volume seo-data (/data): setup.json (OAuth client, accounts), google/authorized_user.json (owner's refresh token), bing_api_key
                         more accounts: google/accounts/<id>.json, bing_keys/<id>, accounts.json (list of accounts, no secret)
                         if Google Ads is enabled: google_ads.json (maximum daily budget, no secret)
volume ads-log (/var/log/google-ads): changes.jsonl (log of Google Ads changes)
```

| Service | What it does |
|---|---|
| `setup` | Configuration page and web OAuth flow, with Google redirecting to `https://<domain>/setup/callback`. Writes credentials to the volume. Can add missing routes to the tunnel. Python, standard library only. |
| `gate` | The only way to the MCP servers. Verifies the Cloudflare Access JWT on every request, lets through only the owner (the first Google account linked in `/setup`), then streams the request to `gsc-bing`, `ga4` or `google-ads`. Python, standard library only. |
| `gsc-bing` | The npm package [`search-console-mcp`](https://www.npmjs.com/package/search-console-mcp) (Google Search Console + Bing Webmaster Tools), exposed as Streamable HTTP by `mux`, the in-repo multiplexer (`services/mux`). |
| `ga4` | Google's official GA4 MCP server, the PyPI package [`analytics-mcp`](https://pypi.org/project/analytics-mcp/), exposed as Streamable HTTP by `mux`. |
| `google-ads` | Optional. The PyPI package [`adloop`](https://pypi.org/project/adloop/) and an in-repo access to the rest of the Google Ads API (`services/google-ads/ads_server`), exposed as Streamable HTTP by `mux`. Does nothing until Google Ads is enabled on `/setup`. |
| `cloudflared` | Outbound Cloudflare Tunnel. Nothing listens on the host. |
| `updater` | Automatic updates: checks the GitHub repository every 5 minutes, fast-forwards the server checkout, rebuilds or pulls the images and restarts only what changed. |

## Concurrency and memory

Before, `supergateway` (stateful mode) started one MCP server process per HTTP session (~180 MB each for `search-console-mcp`) and kept it for 30 minutes. A burst of connections could exhaust the server's memory and take `cloudflared` down with it (Cloudflare error `1033`).

Now `gsc-bing` and `ga4` run `mux` (`services/mux/mux.mjs`, Node, whose only dependency is `@modelcontextprotocol/sdk` 1.32.2, pinned in `services/mux/package.json`). With one Google account and one Bing key, it starts `MUX_BACKENDS` (default 2) shared stdio MCP server processes per service and serves any number of Streamable HTTP sessions on top of them. A session costs a few KB: it is an SDK `Server` object that relays `tools/list`, `tools/call`, prompts, resources and completion to the least busy process, with progress notifications, cancellation and a timeout. Sharing is safe because `search-console-mcp` and `analytics-mcp` hold no per-client state: credentials belong to a process, not to a session, and the servers never send requests to the client. With [several accounts](#several-google-accounts-and-bing-keys), `mux` runs one process per account instead, started on demand, still shared by every session. A process that crashes is restarted on the next request, and open sessions survive. Measured with a single account: 50 concurrent sessions (`initialize` + `tools/list` + `tools/call`) all succeeded in about 1 s with ~500 MB RSS in total, versus ~9 GB with one process per session. The stack handles 50+ simultaneous connections.

`google-ads` also runs behind `mux`, but always as a single process, shared by every session and every account, because pending changes live in its memory.

MCP paths and health endpoints (`/gsc-bing/healthz`, `/ga4/healthz`, and `/google-ads/healthz` once Google Ads is enabled) are unchanged. Settings go in `.env` (see `.env.example`):

| Variable | Default | Effect |
|---|---|---|
| `GATE_MAX_SESSIONS` | `100` | Sessions per MCP server allowed by `gate`. Beyond it, the least recently used idle session is closed, and restored if its client comes back; a busy session never is. If all are busy, `503` with `Retry-After`. |
| `GATE_UPSTREAM_WAIT` | `30` | Seconds a request waits for an MCP service that is restarting, before `502`. |
| `MUX_BACKENDS` | `2` | Shared MCP server processes per service (`gsc-bing`, `ga4`). Not used when several accounts are linked. |
| `MUX_MAX_PROFILES` | `6` | With several accounts: processes per service (`gsc-bing`, `ga4`), one per active account (minimum 2). Beyond it, the least recently used idle process is stopped, and started again when its account is needed. A busy process, or the primary account's, is never stopped. |
| `MUX_MAX_SESSIONS` | `200` | Sessions kept open by `mux`; beyond it, the oldest idle one is closed, and restored if its client comes back. |
| `MUX_SESSION_IDLE_MS` | `0` (never) | Free the memory of a session with no request for this many milliseconds. Its client can still come back. |
| `MUX_REQUEST_TIMEOUT_MS` | `300000` (5 min) | Maximum duration of a relayed request, reset on each progress notification. |
| `MUX_DEBUG` | off | `1` copies MCP server stderr to the logs. Off by default so MCP payloads (your SEO data) never reach Docker logs. |
| `MCP_MEM_LIMIT` | `1536m` | Memory limit (`mem_limit`) of each MCP container (`gsc-bing`, `ga4`, `google-ads`). Raise it if you raise `MUX_MAX_PROFILES`. |

The `ADS_*` settings are described in [Google Ads](#google-ads-optional).

### Connections that do not expire

On this server, an MCP session never expires:

- a session is not closed for inactivity, however long Claude stays silent;
- if the server no longer knows a session (a service restarted after a change on `/setup` or an update, or the session was closed to stay under a cap), it is restored under the same identifier at the next request, and the client notices nothing. This is safe: a session holds no data of its own (Google Ads changes still waiting for approval are the exception: they are lost), and `gate` checks the Access JWT on every request. Only a session that the client itself ended stays closed;
- while a service restarts, `gate` holds new requests for up to `GATE_UPSTREAM_WAIT` seconds instead of answering `502` at once. A call that is already running gets 6 seconds to finish, then a clear "server is restarting" error, so Claude can simply try again;
- open streams get a small keepalive every 25 seconds, so that Cloudflare does not cut them.

Two logins outside this server have a lifetime of their own:

- **Cloudflare Access.** Claude's access is renewed in the background until the *Grant session duration* of the Access application ends (see [step 3](#3-cloudflare-access-managed-oauth--dcr)). Set it as long as you can. Cloudflare documents no "never expires" option, does not state the maximum, and does not say whether using the connector extends it. When it ends, Claude asks you to log in to Cloudflare again; nothing has to be reconfigured.
- **Google.** With the consent screen **In production**, a linked account stays connected until you revoke it or leave it unused for 6 months. In "Testing" mode it lasts 7 days.

---

## Setup in 6 steps

### 1. Google Cloud project (one time)

1. In [Google Cloud Console](https://console.cloud.google.com), create or pick a project.
2. **Enable these APIs**: *Google Search Console API*, *Google Analytics Admin API* and *Google Analytics Data API*. For Google Ads, see also [its own steps](#google-ads-optional).
3. Configure the **OAuth consent screen** (Google Auth Platform):
   - user type: **External**;
   - scopes: `…/auth/webmasters.readonly`, `…/auth/analytics.readonly`, `openid` and `email`;
   - **publishing status: "In production"**. In "Testing" mode, refresh tokens expire after **7 days**. The app is unverified, so Google shows a warning: click *Advanced → Go to …*. You don't need verification for your own accounts.
4. Create an **OAuth client ID** of type **Web application**:
   - **Authorized redirect URI**: `https://seo.example.com/setup/callback`, using your own domain. The `/setup` page shows the exact value.
   - Keep the client ID and secret. You will paste them into `/setup`, never into a file.

> The Google account you sign in with must have access to the Search Console and GA4 properties you want.

### 2. Cloudflare Tunnel

In **Cloudflare One / Zero Trust → Networks → Tunnels**:

1. *Create a tunnel* → **Cloudflared** → name it `mcp-seo-geo-stack`.
2. In *Install connector*, copy the **token** (the long string after `--token`). This is your `CLOUDFLARE_TUNNEL_TOKEN`.
3. Under **Public hostnames** (or *Published application routes*), add these routes on the **same** hostname. *Path* is a regular expression, and the order of the routes matters:

| Hostname | Path | Service |
|---|---|---|
| `seo.example.com` | `^/setup` | `http://setup:8080` |
| `seo.example.com` | `^/gsc-bing/` | `http://gate:8080` |
| `seo.example.com` | `^/ga4/` | `http://gate:8080` |
| `seo.example.com` | `^/google-ads/` (only if you use Google Ads) | `http://gate:8080` |

Optional, recommended: in each route's settings, under *Access*, enable **Protect with Access** (`originRequest.access.required`) with your team name and the application AUD. `cloudflared` then rejects requests without a valid Access token before they even reach the containers.

#### Routes added by /setup

Once `/setup` is reachable, its section 5 can add the other routes for you, for example the Google Ads one. Create a custom [Cloudflare API token](https://dash.cloudflare.com/profile/api-tokens) with the single permission **Account → Cloudflare Tunnel → Edit**, paste it and click **Ajouter les routes**. Existing routes do not change, and new ones copy their Access protection. The token is used once and is not stored: delete it at Cloudflare afterwards, because it gives access to every tunnel in the account.

### 3. Cloudflare Access (Managed OAuth + DCR)

1. **Settings → Authentication → Login methods**: add **Google** as the identity provider, or *One-time PIN* as a fallback.
2. **Access → Applications → Add an application → Self-hosted**:
   - **Domain**: `seo.example.com`, with no path, so one policy covers `/setup` and every MCP path;
   - **Policy**: *Allow → Include → Emails →* `you@example.com`;
   - in the application settings, enable **Managed OAuth** (Access acts as the OAuth authorization server for MCP clients) and **Dynamic Client Registration**. If the UI asks for allowed redirect URIs, add Claude's: `https://claude.ai/api/mcp/auth_callback`.
3. Make the login last, so that Claude does not ask you to log in again too often:
   - in the application's *Advanced settings*, under the Managed OAuth settings, set **Grant session duration** to the longest value accepted (API: `oauth_configuration.grant.session_duration`). It is the lifetime of the refresh token given to Claude: when it ends, you have to log in again;
   - leave **Access token lifetime** short (15 minutes by default). Claude renews that token by itself, and Access checks your policy again at each renewal;
   - raise the **session duration** of the application (and of the policy, if it sets its own) and the **global session duration** (*Access settings*) to **one month**, the documented maximum. They govern your browser logins, `/setup` included.
4. Note two values for `.env` (they are identifiers, not secrets):
   - `ACCESS_TEAM_DOMAIN`: your team domain, for example `my-team.cloudflareaccess.com` (*Settings → Custom pages*, or the team name chosen at sign-up);
   - `ACCESS_AUD`: the **Application Audience (AUD) Tag**, on the application's *Overview* tab.
5. To check, open `https://seo.example.com/setup` in a private window. Cloudflare must ask you to log in first.

> Defense in depth: `setup` and `gate` do not trust any plain header. They verify the `Cf-Access-Jwt-Assertion` JWT that Access adds to every request: RS256 signature against your team's public keys, issuer, audience (AUD) and expiry. Without `ACCESS_TEAM_DOMAIN` and `ACCESS_AUD`, they refuse everything. `setup` also requires the first Google account you connect to be **the same** as the one Access authenticated, and revokes the token otherwise. That account is the owner: once it is linked, `gate` refuses every other Access user, and only the owner can add more accounts.

### 4. Deploy on the arm64 server

```bash
git clone https://github.com/flocom/mcp-seo-geo-stack.git
```

```bash
cd mcp-seo-geo-stack && cp .env.example .env && chmod 600 .env
```

Fill in `.env`: the tunnel token (`CLOUDFLARE_TUNNEL_TOKEN=…`), `ACCESS_TEAM_DOMAIN` and `ACCESS_AUD`. Then:

```bash
docker compose up -d
```

On first run, the arm64 images are built natively on the server. To use the images published on GHCR instead, set `IMAGE_PREFIX=ghcr.io/flocom/mcp-seo-geo-stack` in `.env`, then:

```bash
docker compose pull && docker compose up -d
```

Until `/setup` is completed, `gsc-bing` and `ga4` wait for configuration, and `google-ads` waits until Google Ads is enabled. This is expected.

From now on, the server keeps itself up to date: see [Automatic updates](#automatic-updates). Keep the clone on the `main` branch and do not edit tracked files on the server (settings go in `.env`, which git ignores).

### 5. Configure on the `/setup` page

Open `https://seo.example.com/setup`:

1. **Google OAuth client**: paste the client ID and secret. The page shows the redirect URI to declare in Google Cloud.
2. **Sign in with Google**: one consent covers Search Console and Analytics. Tick every box. When you come back, the page shows how many GSC and GA4 properties are reachable, or the exact error.
3. **Bing API key**: *Bing Webmaster Tools → Settings → API access → API Key*. The key is checked immediately against the Bing API.
4. **Google Ads** (optional): appears once your Google account is linked. See [Google Ads](#google-ads-optional).

Section 5 of the page lists the connector URLs for the next step. Each save restarts the MCP services within a few seconds. To link more accounts, see [Several Google accounts and Bing keys](#several-google-accounts-and-bing-keys).

### 6. Add the custom connector in Claude

**Claude settings → Connectors → Add custom connector**:

| Name | URL |
|---|---|
| SEO – Search Console + Bing | `https://seo.example.com/gsc-bing/mcp` |
| SEO – Google Analytics 4 | `https://seo.example.com/ga4/mcp` |
| Google Ads (only if enabled) | `https://seo.example.com/google-ads/mcp` |

Claude discovers Cloudflare Access authentication through Managed OAuth and DCR, and opens the Cloudflare login. Sign in with your authorized Google account.

#### Optional: a single URL with a Cloudflare MCP server portal

Cloudflare One offers **MCP server portals**, which group several MCP servers behind one URL and one Access policy:

1. declare each server;
2. create a portal (for example `mcp.example.com`) with the same email policy;
3. add only the portal URL in Claude.

The exact menu names, and how a portal authenticates to servers that are themselves protected by Access, depend on Cloudflare's current offering. Check the "MCP server portals" documentation. If portals are not available on your account, keep the separate connectors above.

---

## Several Google accounts and Bing keys

One instance can use several Google accounts and several Bing API keys at the same time, for example yours and those of your clients. The two connectors in Claude stay the same. With a single account, nothing changes and there is nothing to migrate.

**Add an account.** Connect your own Google account first: it must be the one you use for Cloudflare Access. Then, on `/setup`:

- add another Google account and sign in with it. It goes through the same Google consent, with the same OAuth client. The consent screen must be **In production**; in "Testing" mode, each additional address must be listed as a **test user**, and its token expires after 7 days;
- add another Bing API key, with an optional label to recognize it.

All Google accounts use the same OAuth client: if you change it, reconnect each of them.

**Which account is used.** In `gsc-bing` and `ga4` (Google Ads [chooses differently](#several-google-ads-accounts)), for each tool call, in this order:

1. the optional `account` parameter, which every tool accepts once several accounts are linked: the email address of a Google account, or the label of a Bing key;
2. otherwise, the account that has access to the Search Console / Bing site (`gsc-bing`) or the GA4 property (`ga4`) in the request;
3. otherwise, the primary account (yours), and the answer says so. It also says when an account could not be read, for example because its access was revoked.

Tools that change something (`sitemaps_submit`, `sitemaps_delete`, `sites_manage`, `indexing_submit`) never fall back: if no account is known for the site, they change nothing and ask for `account`. In `gsc-bing`, the AdSense tools and `analytics_advanced` name no site, so they use the primary account unless you give `account`.

A site you just added in Google or Bing can take up to 15 minutes to be matched to its account if Claude already asked for it. Listing your sites finds it at once.

Without `account`, `sites_list`, `get_account_summaries`, `diagnostics`, and `site_health_check` without a site cover every account, and each entry names its account. If one account fails, its error is reported and the others are still listed.

You rarely need to name an account. When you do, say it in your prompt:

- "List all my Search Console sites, across every account."
- "With the client@example.com account, list the GA4 properties."
- "Using the Bing key labeled Client X, which sites do I have access to?"

**One owner.** Linking an account gives its data to you, not access to its holder: Cloudflare Access and `gate` still let in only the owner, who alone can add accounts. Everything Claude does through the connectors can read all the linked accounts.

**Remove an account.** On `/setup`, each Google account can be disconnected and revoked on its own, and each Bing key deleted on its own. The others keep working. Accounts are managed only there: `accounts_manage` lists them but changes nothing.

**Memory.** Expect roughly one process of 150-200 MB per active account in each of `gsc-bing` and `ga4`, up to `MUX_MAX_PROFILES` (default 6) per service. The default `MCP_MEM_LIMIT` (`1536m`) leaves room for 6. If you raise `MUX_MAX_PROFILES`, raise `MCP_MEM_LIMIT` by about 200 MB per extra account, within what the server has. You can link more accounts than `MUX_MAX_PROFILES`: the first request to an account whose process is stopped just waits for it to start. On a small server, lower it.

## Google Ads (optional)

The `google-ads` service lets Claude read and change your Google Ads campaigns. It combines [AdLoop](https://github.com/kLOsk/adloop) 0.64.3 (MIT license), which provides dedicated tools with previews, and generic access to the rest of the Google Ads API v25, for example Display and App campaigns or applying recommendations. It has been tested against a simulated Google Ads API, not against a real account: start with a small change.

### Enable it

1. Enable the [Google Ads API](https://console.cloud.google.com/apis/library/googleads.googleapis.com) in the Google Cloud project of your OAuth client.
2. If your scopes are listed on the consent screen's *Data access* page, add `https://www.googleapis.com/auth/adwords`.
3. Apply for **Explorer** or **Basic** access on the project's [Google Ads API page](https://console.cloud.google.com/google/ads-apis/overview):

| Access | Real accounts | Operations a day | Keyword planning |
|---|---|---|---|
| Test (default) | no, test accounts only | 15,000 | – |
| Explorer | yes | 2,880 | no |
| Basic (after Google's brand verification) | yes | 15,000 | yes |

4. Add the `^/google-ads/` route to the Cloudflare Tunnel: on `/setup`, section 5, with a [Cloudflare API token](#routes-added-by-setup), or [by hand](#2-cloudflare-tunnel).
5. On `/setup`, section 4, choose the maximum daily budget per campaign and click **Activer Google Ads**.
6. In section 2, click **Reconnecter** for each Google account used for Google Ads, and tick every box. Section 4 then shows which accounts have the permission.
7. Add the Google Ads connector [in Claude](#6-add-the-custom-connector-in-claude).

### How a change is made

1. **Preview**: Claude drafts the change and shows it. Nothing changes in the account.
2. **Dry run**: Google validates the request without applying it. This step is mandatory; for the few methods that Google cannot validate, only the format and the limits below are checked, and the preview says so.
3. **Approval**, then **apply**. A change is applied only once.

How you approve depends on the app:

- **Apps that show approval cards (MCP Apps)**: you click *Test run*, then *Apply*, on the card. Claude cannot apply the change itself.
- **Other apps**: you answer in the chat, then Claude calls `confirm_and_apply`. The server cannot check that you agreed.

> **Never choose "always allow" for `confirm_and_apply`.** Without cards, the app's permission prompt for this tool is the only human check before a change reaches your account. The same applies everywhere if you set `ADS_CHAT_APPROVAL=1`.

Pending changes are kept in memory: after a restart (an update, a save on `/setup`), ask Claude to draft them again.

### Guards

- **Budget**: an amount above the maximum set on `/setup` is refused. The maximum applies to each change, in the currency of the Google Ads account. It does not limit bids, the number of campaigns, or campaigns that already have a larger budget. A total budget is compared with the maximum multiplied by the campaign's duration (30 days when the request has no dates).
- **New campaigns** are created paused. Enabling them is another change to approve.
- **Billing, user access and linked accounts** cannot be changed, unless `ADS_ACCOUNT_ADMIN=1`.
- **Automatic recommendations** can be paused, never turned on.
- **Local file paths** are refused. Images come from a public URL or, in apps that show cards, from an upload card.

Dry runs and applied changes are written to a log in the `ads-log` volume. If the log cannot be written, the dry run fails and nothing is applied:

```bash
docker compose exec google-ads cat /var/log/google-ads/changes.jsonl
```

### Several Google Ads accounts

`list_accounts` lists the Google Ads accounts of every linked Google account, including those under manager accounts (MCC). Closed, canceled or suspended accounts and invitations not accepted yet come last, with their `status`. The other tools take a `customer_id`, and the server picks the Google sign-in and the manager account that open it. `customer_id` is optional only when there is a single account.

### Settings

In `.env`, then `docker compose up -d`:

| Variable | Default | Effect |
|---|---|---|
| `ADS_CHAT_APPROVAL` | `0` | `1` accepts an approval given in the chat even in apps that show cards. Use it if the cards do not appear. |
| `ADS_ACCOUNT_ADMIN` | `0` | `1` allows changes to billing, user access and linked accounts. |
| `ADS_TOOLSETS` | `ads,tracking` | AdLoop tool families. `ads:read` removes every tool that drafts a change. |

### Limits

- Classic YouTube **Video campaigns** cannot be created or changed through Google's API. Use Demand Gen or Performance Max.
- **Customer list uploads** (Customer Match) are refused by Google for Cloud projects that did not already use them recently. Google directs them to its Data Manager API, which is not included here.
- **Local files** cannot be uploaded in an app without cards.

## Example prompts

- "Which queries lost clicks in Google and Bing over the last 28 days?"
- "Compare GA4 sessions vs Search Console clicks for /blog over the last quarter."
- "Find striking-distance keywords (positions 8–20) with high impressions on example.com."
- "Are any of my pages cannibalizing each other in Google Search?"
- "Which queries look like AI / conversational searches? (GEO insights)"
- "Inspect the indexing status of https://example.com/pricing on Google and Bing."
- "Run a GA4 report of key events by landing page for the last 30 days."
- "Which Google Ads search terms spent money without converting last month? Draft the negative keywords."

## MCP tools exposed

**gsc-bing** (`/gsc-bing/mcp`, search-console-mcp): `get_started`, `sites_list`, `sitemaps_list`, `sitemaps_submit`, `sitemaps_delete`, `analytics_query`, `analytics_compare`, `analytics_anomalies`, `genai_query_insights`, `inspection_inspect`, `pagespeed_analyze`, `seo_audit`, `seo_keywords_research`, `schema_validate`, `site_health_check`, `compare_engines`, `diagnostics`, `indexing_submit`, `indexing_status`, and more.

**ga4** (`/ga4/mcp`, analytics-mcp): `get_account_summaries`, `get_property_details`, `list_google_ads_links`, `list_property_annotations`, `list_key_events`, `get_custom_dimensions_and_metrics`, `run_report`, `run_realtime_report`, `run_funnel_report`, `run_conversions_report`.

With [several accounts](#several-google-accounts-and-bing-keys), every tool of these two servers also takes an optional `account` parameter. Only read-only scopes are requested for them: write and indexing tools return an authorization error, which is expected.

**google-ads** (`/google-ads/mcp`, optional): more than 100 tools, including `list_accounts`, `run_gaql`, `get_campaign_performance`, `get_search_terms`, `draft_campaign`, `draft_pmax_campaign`, `draft_demand_gen_ad`, `update_campaign`, `pause_entity`, `confirm_and_apply`, and for the rest of the API `google_ads_api_reference`, `google_ads_api_read` and `draft_google_ads_api_call`.

## Security model

- **Network**: no published ports. `cloudflared` only reaches `setup` and `gate`. The MCP servers sit on separate internal networks that only `gate` can reach. `google-ads` has its own, because it fetches the public URLs given to it (images, landing pages): it cannot reach the other services, and refuses private addresses.
- **Identity**: Cloudflare Access protects every path, with a single-email policy. `setup` and `gate` independently verify the signed Access JWT (signature, issuer, AUD, expiry) on every request, so a forged header, a token from another team or application, or an expired token is refused, even if a route were published without Access. Once the first Google account is linked, only that email, the owner's, gets through `gate`. Additional Google accounts are data sources: they give their holders no access, and only the owner can add them.
- **Secrets**: they live only in `.env` (tunnel token; the Access team domain and AUD are not secret) and in the `mcp-seo-geo-stack_seo-data` volume (one file per account), with files at mode `0600`. Secrets are excluded from git (`.gitignore`) and from the build context (`.dockerignore`), so they never end up in an image.
- **Containers**: non-root (uid 10001), `read_only`, `cap_drop: ALL`, `no-new-privileges`. MCP services mount the volume read-only.
- **Logs**: `mux` never logs MCP payloads (your SEO data), and it drops the MCP servers' stderr unless `MUX_DEBUG=1`, so none of it reaches Docker logs. Google Ads changes are recorded in their own [log](#guards), without the customer data they upload.
- **OAuth**: PKCE, a random `state`, a CSRF token on every form (requests coming from another site, sibling subdomains included, are refused), and revocation of each account from `/setup`. The `adwords` permission, which allows changes, is requested only while Google Ads is enabled. Disabling it on `/setup` stops the service but does not withdraw the permission at Google: for that, use **Déconnecter et révoquer**, then reconnect the account.
- **Updater**: it mounts the Docker socket, which is equivalent to root on the host, so that it can redeploy the stack. It runs on its own network with no access to the MCP services, without capabilities other than `SETUID`/`SETGID` (to run git as the owner of the checkout), and it only deploys what is merged into the repository's `main` branch. Anyone who can push to that branch can change what runs on your server: protect it accordingly, or set `UPDATE_INTERVAL=0` to turn automatic updates off.

## Automatic updates

Every update follows the same path, with no manual step except for AdLoop (see below):

```
Renovate PR ──▶ CI on arm64 (lint, OAuth flow, Docker e2e, image builds) ──▶ auto-merge into main
                                                                                 │
                         server: updater ──▶ git fetch + fast-forward ◀──────────┘ (every 5 minutes)
                                          ──▶ build (or pull from GHCR) ──▶ docker compose up -d
```

- **Pinned versions** live in `services/gsc-bing/package.json` and `package-lock.json`, `services/mux/package.json` and `package-lock.json`, `services/ga4/requirements.txt`, `services/google-ads/requirements.in` and `requirements.txt` (every dependency, with hashes), the Dockerfiles, and the `cloudflared` image tag. Base images are also pinned by digest, so even an upstream security rebuild arrives as a tested pull request.
- **Renovate** (`renovate.json`) opens pull requests for npm, PyPI, Docker and GitHub Actions, with a dedicated PR for each MCP server, and **merges them automatically once every check is green**. A red check blocks the merge, and the PR waits for you. AdLoop updates are **not merged automatically**: they can affect spending, so a person reviews and merges them. New npm and PyPI releases must be 3 days old before they are proposed, a common guard against compromised packages. Install the [Renovate GitHub app](https://github.com/apps/renovate) on your repository (or fork) to turn this on.
- **GitHub Actions** (`build.yml`) builds the six images **natively on `ubuntu-24.04-arm`** and pushes them to `ghcr.io/flocom/mcp-seo-geo-stack/<service>` with the tags `latest` and `sha-<commit>`. Pull requests are built but not published.
- **The `updater` service** on the server checks the repository every 5 minutes (`UPDATE_INTERVAL` in `.env`, in seconds). When `main` has moved, it fast-forwards the checkout, then:
  - by default, rebuilds the images natively on the server;
  - with `IMAGE_PREFIX=ghcr.io/flocom/mcp-seo-geo-stack` in `.env`, pulls the images built by GitHub Actions for that exact commit (`sha-<commit>`), and waits until they are published;
  - runs `docker compose up -d`, which restarts only the services that changed, including the updater itself, and removes unused images.

  The data volume is kept. A commit that fails to deploy leaves the running stack untouched and is retried at the next check. Follow it with:

```bash
docker compose logs -f updater
```

To turn automatic updates off, set `UPDATE_INTERVAL=0` in `.env`, then run `docker compose up -d`. To update by hand instead:

```bash
git pull && docker compose up -d --build
```

## Testing

| Test | What it checks | Command |
|---|---|---|
| `tests/test_setup_flow.py` | The full `/setup` OAuth flow against a mock Google: Access JWT verification (forged header, foreign key, expired, wrong audience or issuer, `alg: none`, tampered payload), CSRF, PKCE, state, account matching, additional Google accounts and Bing keys, enabling and disabling Google Ads, file permissions, revocation | `python3 tests/test_setup_flow.py` |
| `tests/test_gate.py` | The gate against a fake MCP server: no request gets through without a valid JWT, JWT and cookies not forwarded, linked-account lock, SSE streaming, request held while the MCP server restarts | `python3 tests/test_gate.py` |
| `tests/test_gate_sessions.py` | Session cap: least recently used idle session closed first and restored when its client returns, busy sessions never closed, `503` when all are busy | `python3 tests/test_gate_sessions.py` |
| `tests/test_mux.mjs` | The multiplexer: 50 concurrent sessions served by 2 shared processes, progress relayed, cancellation, crash and restart, sessions restored after a restart or an eviction, keepalive on open streams, session cap, approval-card support passed on to the server | `cd services/mux && npm ci && node ../../tests/test_mux.mjs` |
| `tests/test_mux_accounts.mjs` | The multiplexer with several accounts, against a fake MCP server: `account` parameter, choice by site or GA4 property, merged lists, limit on the number of processes | `cd services/mux && npm ci && node ../../tests/test_mux_accounts.mjs` |
| `tests/test_google_ads.py` | The Google Ads server against a fake Google Ads API: account and manager selection, preview, dry run, apply, change log, guards, approval cards | `pip install --require-hashes -r services/google-ads/requirements.txt && python tests/test_google_ads.py` (Python 3.13) |
| `tests/test_entrypoint.sh` | The launcher of the MCP services: waits for a Google account or a Bing key (primary or additional), or for Google Ads to be enabled, then exports the credentials | `bash tests/test_entrypoint.sh` |
| `tests/mcp-smoke.mjs` | MCP over Streamable HTTP: `initialize`, `tools/list`, and an optional `tools/call` | `node tests/mcp-smoke.mjs <url>` |
| `tests/e2e.sh` | The full Docker stack on an arm64 runner: images, wait-for-config, credential reload, the MCP endpoints, sessions surviving a restart, a second Google account and Bing key, Google Ads enabled then disabled | `bash tests/e2e.sh` |
| `tests/updater-e2e.sh` | Automatic updates against a local git origin: new commit deployed (updater included), data kept, broken commit harmless, no root-owned files | `bash tests/updater-e2e.sh` |

The `test.yml` workflow runs all of them on every push and pull request.

## Backup

```bash
docker run --rm -v mcp-seo-geo-stack_seo-data:/data:ro -v "$PWD":/out alpine tar czf /out/backup-seo-data.tar.gz -C /data .
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `502` on `/gsc-bing/mcp` or `/ga4/mcp` | The service is waiting for configuration. Complete `/setup`, then check `docker compose logs gsc-bing ga4`. |
| `502` on `/google-ads/mcp` | Google Ads is not enabled on `/setup` (section 4), or the service is failing: check `docker compose logs google-ads`. |
| `404` on `/google-ads/mcp` | The tunnel has no `^/google-ads/` route (see [Routes added by /setup](#routes-added-by-setup)). |
| "the Google Ads permission was not granted" | On `/setup`, click **Reconnecter** for that account and tick every box. |
| "only has Test access to the Google Ads API" | Apply for Explorer or Basic access (see [Enable it](#enable-it)). |
| "the Google Ads API is not enabled" | Enable it in the Google Cloud project of the OAuth client. |
| Approval cards do not appear, and applying answers `APPROVE_ON_CARD` | Set `ADS_CHAT_APPROVAL=1` in `.env`, then `docker compose up -d`. |
| "No pending plan found" | The service restarted, or the change was already applied. Check the account, then ask Claude to draft it again if needed. |
| Claude asks to log in to Cloudflare again | The *Grant session duration* of the Access application has ended. Raise it (see [step 3](#3-cloudflare-access-managed-oauth--dcr)), then log in. |
| `/setup` says "Accès refusé … jeton Cloudflare Access absent" | The request bypassed Access. Make sure the Access application covers the hostname. |
| `/setup` says "Cloudflare Access n'est pas configuré" (503), MCP calls get `403` | Set `ACCESS_TEAM_DOMAIN` and `ACCESS_AUD` in `.env`, then `docker compose up -d`. |
| `403` "jeton destiné à une autre application" | `ACCESS_AUD` does not match the AUD tag of the Access application that protects the hostname. |
| `/setup` shows `[email protected]` instead of an address | Cloudflare's *Email Address Obfuscation* rewrote the page. Current versions prevent it (`Cache-Control: no-transform`); on an older one, update, or turn the option off in the zone's security settings. |
| `redirect_uri_mismatch` from Google | The URI in Google Cloud must exactly match the one shown in `/setup`. |
| "No refresh token" | Remove the app at myaccount.google.com/permissions, then reconnect. |
| `403 API has not been used` | Enable that API in the OAuth client's Google Cloud project. |
| Google refuses to connect an additional account (`access_denied`) | The consent screen is in "Testing" and that address is not a test user. Publish it to production, or add the address to the test users. |
| Token expires after 7 days | The consent screen is still in "Testing". Publish it to production and reconnect. |
| Cloudflare error `1033` (tunnel unreachable), connectors drop when several requests run at once | The server ran out of memory and took `cloudflared` down. This came from `supergateway`, which started one MCP server process (~180 MB) per session. It is replaced by `mux`, which serves every session from a few shared processes per service (see [Concurrency and memory](#concurrency-and-memory)): with one account, 50 sessions use ~500 MB in total. `gate` allows `GATE_MAX_SESSIONS` (default 100) sessions per MCP server and each MCP container has a memory limit (`MCP_MEM_LIMIT`, default `1536m`). Make sure the server runs the current version, then check with `docker compose ps`, `docker stats --no-stream` and `sudo dmesg -T \| grep -i oom`. On a very small instance, lower `GATE_MAX_SESSIONS`, and `MUX_BACKENDS` or, with several accounts, `MUX_MAX_PROFILES`. |
| Updates are no longer applied | Check `docker compose logs updater`. "fast-forward impossible" means tracked files were edited on the server or the branch diverged: run `git status`, then `git stash` or `git reset --hard origin/main`. |

## FAQ

### How do I connect Google Search Console to Claude?
Deploy this stack, sign in to Google on the `/setup` page, then add `https://<your-domain>/gsc-bing/mcp` as a custom connector in Claude's settings. Claude can then query your Search Console performance, sitemaps, URL inspection and SEO audits.

### Can I use Bing Webmaster Tools with an MCP server?
Yes. The `gsc-bing` service wraps `search-console-mcp`, which supports the Bing Webmaster API. Paste your Bing API key in `/setup`, and the tools will cover Google and Bing side by side, for example `compare_engines`.

### How do I connect Google Analytics 4 (GA4) to Claude?
Add `https://<your-domain>/ga4/mcp` as a second connector. It runs Google's official `analytics-mcp` server with the same Google sign-in, so there is no second consent.

### Can I connect several Google accounts or Bing keys at the same time?
Yes. Add them on `/setup`. The same two connectors then cover all of them, and the right account is picked from the site or GA4 property you ask about. See [Several Google accounts and Bing keys](#several-google-accounts-and-bing-keys).

### Can Claude manage my Google Ads campaigns?
Yes, if you enable it. Each change goes through a preview, a dry run and your approval, and budgets above your maximum are refused. See [Google Ads](#google-ads-optional).

### Does it work on Oracle Cloud Free Tier ARM (Ampere A1)?
Yes. It was designed for it. Everything is `linux/arm64` and built natively. The stack is light with one account: a few hundred MB of memory for each MCP service. Each additional active account adds a process to it (see [Several Google accounts and Bing keys](#several-google-accounts-and-bing-keys)).

### Is my data sent to a third party?
Your data flows directly between your server and the Google and Bing APIs, and between Claude and your server through Cloudflare. Credentials never leave your Docker volume. The MCP gateways log none of it.

### Why not use analytics-mcp's built-in OAuth mode?
`analytics-mcp` 1.1.0 has a multi-tenant HTTP mode with its own OAuth server. However, it needs its own Bearer token in the `Authorization` header, which conflicts with Cloudflare Access Managed OAuth, and it keeps clients and tokens in memory, so every restart would force a new authorization. Running it over stdio with a shared `authorized_user` credential gives one consent per Google account and survives restarts.

### Will the Google refresh token expire?
Not if the OAuth consent screen is **In production**. It stays valid until you revoke it or leave it unused for 6 months. In "Testing" mode it expires after 7 days.

### How does the server stay up to date?
Renovate opens a pull request for each new version of the MCP servers, the base images, `cloudflared` and the GitHub Actions. It merges the pull request automatically once the tests pass on arm64. The `updater` service on your server notices the new commit within 5 minutes and redeploys only what changed. The only updates you have to merge yourself are those of AdLoop.

### Does it help with GEO (Generative Engine Optimization)?
The `genai_query_insights` tool flags queries that look like AI-assisted or conversational searches in Google and Bing data. Combined with GA4 reports, it helps you track how your site performs in AI-driven search.

## Technical notes (verified in the packages' source code)

- **search-console-mcp 2.1.4**: its built-in `setup` starts a server on `127.0.0.1`, which is unusable on a headless server. It does read `GOOGLE_APPLICATION_CREDENTIALS` and passes it to `google.auth.GoogleAuth({ keyFilename })`, and google-auth-library accepts an **`authorized_user`** file (client_id, client_secret, refresh_token). It reads `BING_API_KEY` for Bing. Calls to `@napi-rs/keyring` sit inside `try/catch`, so there is **no hard dependency on an OS keychain**. Its encrypted config file (`~/.search-console-mcp-config.enc`) is not used here.
- **analytics-mcp 1.1.0**: in stdio mode it uses `google.auth.default()`, which loads the **same** `authorized_user` file.
- **Several accounts**: neither package has to know about them. `mux` reads the list of accounts written by `/setup` (`accounts.json`, no secret in it), starts one process per account with that account's credentials in its environment, and finds which account holds a site or a property by asking the servers' own `sites_list` and `get_account_summaries` tools.
- **AdLoop 0.64.3**: `ads_server` supplies the credentials of the account chosen for each call, and adds the generic tools to AdLoop's own plan, dry run and approval flow. It runs in server mode, which refuses local file paths.
- **Automatic reload**: after each change, `/setup` bumps `/data/.version`. The shared launcher (`services/common/entrypoint.sh`) sees it, stops the MCP server, and Docker restarts the container (`restart: unless-stopped`). No Docker socket is needed for this.
- **mux** (`services/mux/mux.mjs`) replaces supergateway 4.2.2, whose stateful mode started one MCP child process per session (~180 MB each, kept 30 minutes) and exhausted the server's memory under load. mux starts 2 stdio MCP server processes per service (`MUX_BACKENDS`), or one per active account when several are linked (`MUX_MAX_PROFILES`), and gives each Streamable HTTP session its own MCP SDK `Server` object, which relays requests to the least busy process, or to that of the chosen account, with progress, cancellation and a timeout. This works because search-console-mcp and analytics-mcp are stateless per client: credentials are set per process, and there are no server-to-client requests (sampling, roots, elicitation). A crashed process is restarted on the next request without closing sessions, and a session unknown to mux (after a restart, for example) is restored under its own identifier.

## Project layout

```
.
├── docker-compose.yml
├── .env.example
├── renovate.json
├── .github/workflows/{build.yml,test.yml}
├── tests/{test_setup_flow.py,test_gate.py,test_gate_sessions.py,test_mux.mjs,test_mux_accounts.mjs,test_entrypoint.sh,test_google_ads.py,fake-mcp-server.mjs,fake-accounts-server.mjs,mcp-smoke.mjs,mcp-load.mjs,e2e.sh,updater-e2e.sh}
└── services/
    ├── common/entrypoint.sh      # wait for config + restart on change
    ├── common/access_jwt.py      # Cloudflare Access JWT verification
    ├── setup/{Dockerfile,app.py}
    ├── gate/{Dockerfile,gate.py} # auth gateway in front of the MCP servers
    ├── mux/{package.json,mux.mjs,accounts.mjs} # multiplexer: many MCP sessions, a few shared MCP server processes, account routing
    ├── gsc-bing/{Dockerfile,package.json,package-lock.json}
    ├── ga4/{Dockerfile,requirements.txt}
    ├── google-ads/{Dockerfile,requirements.in,requirements.txt}
    ├── google-ads/ads_server/{__main__.py,accounts.py,api.py} # AdLoop on the /setup accounts, generic API access, guards
    └── updater/{Dockerfile,updater.sh}   # automatic updates
```

## License

[MIT](LICENSE) © 2026 flocom
