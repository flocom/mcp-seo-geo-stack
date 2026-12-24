# mcp-seo-geo-stack

🇬🇧 English: [README.md](README.md)

Connecteur Claude **privé** pour **Google Search Console**, **Bing Webmaster Tools** et **Google Analytics 4**. Il tourne entièrement dans Docker sur un serveur **Oracle ARM** (linux/arm64) et il est publié par un **tunnel Cloudflare**. Aucun port n'est ouvert sur le serveur. **Cloudflare Access** en protège l'accès, et seul votre compte Google passe. Vous pouvez y relier plusieurs comptes Google et plusieurs clés Bing, tous utilisables par les deux mêmes connecteurs (voir [Plusieurs comptes Google et clés Bing](#plusieurs-comptes-google-et-clés-bing)). Un troisième connecteur, facultatif, lit et gère vos campagnes [Google Ads](#google-ads-facultatif).

- `.env` minimal : le jeton du tunnel et deux identifiants Cloudflare Access non secrets (domaine de l'équipe, AUD de l'application).
- L'identité est **vérifiée par signature**, pas par un simple en-tête : chaque requête vers `/setup` et vers les serveurs MCP doit porter un jeton Cloudflare Access (JWT) dont la signature RS256, l'émetteur, l'audience et l'expiration sont contrôlés. Une route publiée par erreur sans Access n'expose rien.
- Le client OAuth Google et les clés Bing se saisissent sur la page web `/setup`. Ils sont stockés dans un volume Docker persistant.
- La connexion Google se fait dans le navigateur, sur le serveur publié. Il n'y a aucun fichier JSON d'identifiants à préparer ni à copier.
- Google Ads est désactivé tant que vous ne l'activez pas sur `/setup`. Chaque changement est présenté en aperçu et demande votre accord.
- Mises à jour automatiques de bout en bout : Renovate fusionne seul ses PR quand tous les tests passent, sauf celles d'AdLoop (Google Ads), qui attendent votre relecture, et le service `updater` les applique sur le serveur en quelques minutes.

## Architecture

```
Claude ──HTTPS──▶ Cloudflare Access (OAuth géré + DCR, politique = votre adresse)
                      │
                      ▼  tunnel (sortant uniquement)
                 cloudflared ──┬──▶ setup:8080   /setup, /setup/callback        (vérifie le JWT Access)
                               └──▶ gate:8080    /gsc-bing/mcp, /ga4/mcp, /google-ads/mcp   (vérifie le JWT Access)
                                       │  réseau interne « backend » uniquement
                                       ├──▶ gsc-bing:8000    (search-console-mcp 2.1.4 via mux, quelques processus partagés)
                                       ├──▶ ga4:8000         (analytics-mcp 1.1.0 via mux, quelques processus partagés)
                                       │  réseau « ads », séparé
                                       └──▶ google-ads:8000  (facultatif : AdLoop 0.64.3 via mux, un seul processus)

volume seo-data (/data) : setup.json (client OAuth, comptes), google/authorized_user.json (refresh token du propriétaire), bing_api_key
                          autres comptes : google/accounts/<id>.json, bing_keys/<id>, accounts.json (liste des comptes, sans secret)
                          si Google Ads est activé : google_ads.json (budget quotidien maximal, sans secret)
volume ads-log (/var/log/google-ads) : changes.jsonl (journal des changements Google Ads)
```

| Service | Rôle |
|---|---|
| `setup` | Page de configuration et flux OAuth web (redirection vers `https://<domaine>/setup/callback`). Écrit dans le volume. Peut ajouter au tunnel les routes absentes. Python, bibliothèque standard uniquement. |
| `gate` | Seul accès aux serveurs MCP. Vérifie le JWT Cloudflare Access de chaque requête, ne laisse passer que le propriétaire (le premier compte Google lié dans `/setup`), puis relaie la requête en continu vers `gsc-bing`, `ga4` ou `google-ads`. Python, bibliothèque standard uniquement. |
| `gsc-bing` | Paquet npm `search-console-mcp`, exposé en Streamable HTTP par `mux`, le multiplexeur du dépôt (`services/mux`). |
| `ga4` | Serveur officiel de Google, paquet PyPI `analytics-mcp`, exposé en Streamable HTTP par `mux`. |
| `google-ads` | Facultatif. Paquet PyPI [`adloop`](https://pypi.org/project/adloop/) et accès au reste de l'API Google Ads écrit dans ce dépôt (`services/google-ads/ads_server`), exposés en Streamable HTTP par `mux`. Ne fait rien tant que Google Ads n'est pas activé sur `/setup`. |
| `cloudflared` | Tunnel sortant vers Cloudflare. |
| `updater` | Mises à jour automatiques : interroge le dépôt GitHub toutes les 5 minutes, avance le clone du serveur, reconstruit ou télécharge les images et ne redémarre que ce qui a changé. |

### Choix techniques vérifiés dans le code des paquets

- **search-console-mcp 2.1.4** : son `setup` natif ouvre un serveur sur `127.0.0.1`, ce qui est inutilisable sans écran. Le paquet lit en revanche `GOOGLE_APPLICATION_CREDENTIALS` et passe ce chemin à `google.auth.GoogleAuth({ keyFilename })`. Or google-auth-library accepte un fichier de type **`authorized_user`** (client_id, client_secret, refresh_token). Le paquet lit aussi la clé Bing dans `BING_API_KEY`. Il n'a **pas de dépendance au trousseau** : les appels à `@napi-rs/keyring` sont enveloppés dans des `try/catch`, et le paquet se rabat sur la configuration ou l'environnement. Son fichier de configuration chiffré (`~/.search-console-mcp-config.enc`, clé dérivée du machine-id) n'est pas utilisé ici.
- **analytics-mcp 1.1.0** propose bien un mode `--transport http --oauth`, multi-tenant, avec un serveur d'autorisation OAuth 2.1 qui relaie Google. **Il n'est pas retenu**, pour deux raisons :
  1. il exige son propre jeton Bearer dans `Authorization`, alors que ce même en-tête sert déjà à Cloudflare Access (Managed OAuth). Les deux couches OAuth s'excluent ;
  2. ses clients DCR, ses codes et ses jetons sont gardés **en mémoire** : chaque redémarrage forcerait une nouvelle autorisation, et il faudrait un second consentement Google.
  
  Le service tourne donc en **stdio** avec `google.auth.default()`, qui lit le **même** fichier `authorized_user` que gsc-bing. Vous donnez **un seul consentement** par compte Google pour les deux scopes `webmasters.readonly` et `analytics.readonly`.
- **Plusieurs comptes** : les deux paquets n'ont pas à le savoir. `mux` lit la liste des comptes écrite par `/setup` (`accounts.json`, sans secret), lance un processus par compte avec les identifiants de ce compte dans son environnement, et trouve quel compte possède un site ou une propriété en interrogeant les outils `sites_list` et `get_account_summaries` des serveurs eux-mêmes.
- **mux** (`services/mux/mux.mjs`) remplace supergateway 4.2.2, dont le mode stateful lançait un processus serveur MCP par session (~180 Mo chacun, gardé 30 minutes) et épuisait la mémoire du serveur sous la charge. mux lance 2 processus serveur MCP stdio par service (`MUX_BACKENDS`), ou un par compte utilisé quand plusieurs sont liés (`MUX_MAX_PROFILES`), et donne à chaque session Streamable HTTP son propre objet `Server` du SDK MCP, qui relaie les requêtes au processus le moins chargé, ou à celui du compte choisi, avec progression, annulation et délai maximal. C'est possible parce que search-console-mcp et analytics-mcp sont sans état côté client : les identifiants sont ceux du processus, et il n'y a aucune requête du serveur vers le client (sampling, roots, elicitation). Un processus qui plante est relancé à la requête suivante sans fermer les sessions, et une session inconnue de mux (après un redémarrage, par exemple) est rétablie sous son propre identifiant. Les données MCP ne sont jamais écrites dans les logs : mux n'en journalise aucune et ignore la sortie d'erreur des serveurs MCP, sauf avec `MUX_DEBUG=1`.
- **AdLoop 0.64.3** : `ads_server` lui donne les identifiants du compte choisi pour chaque appel, et ajoute les outils génériques à son propre circuit d'aperçu, d'essai et de validation. Il tourne en mode serveur, qui refuse les chemins de fichiers locaux.
- **Redémarrage automatique** : après chaque modification sur `/setup`, l'app incrémente `/data/.version`. Le lanceur commun (`services/common/entrypoint.sh`) voit le changement, arrête le serveur MCP, et Docker relance le conteneur, qui relit les identifiants. Aucun accès au socket Docker n'est nécessaire pour cela.
- Les conteneurs tournent en non-root (uid 10001), en lecture seule, sans capabilities. Les services MCP montent le volume `seo-data` en lecture seule, et ne sont joignables que par `gate`, sur des réseaux Docker séparés. `google-ads` a le sien, car il télécharge les URL publiques qu'on lui donne (images, pages de destination) : il ne peut pas joindre les autres services et refuse les adresses privées.

### Connexions simultanées et mémoire

Avant, `supergateway` (mode stateful) lançait un processus serveur MCP par session HTTP (~180 Mo chacun pour `search-console-mcp`) et le gardait 30 minutes. Une rafale de connexions pouvait épuiser la mémoire du serveur et faire tomber `cloudflared` avec le reste (erreur Cloudflare `1033`).

Désormais, `gsc-bing` et `ga4` font tourner `mux` (`services/mux/mux.mjs`, Node, dont la seule dépendance est `@modelcontextprotocol/sdk` 1.32.2, fixée dans `services/mux/package.json`). Avec un seul compte Google et une seule clé Bing, il lance `MUX_BACKENDS` (2 par défaut) processus serveur MCP stdio partagés par service et sert autant de sessions Streamable HTTP qu'il faut par-dessus. Une session ne coûte que quelques Ko : c'est un objet `Server` du SDK qui relaie `tools/list`, `tools/call`, les prompts, les ressources et la complétion au processus le moins chargé, avec progression, annulation et délai maximal. Ce partage est sûr parce que `search-console-mcp` et `analytics-mcp` sont sans état côté client : les identifiants sont attachés à un processus, pas à une session, et les serveurs n'envoient aucune requête au client. Avec [plusieurs comptes](#plusieurs-comptes-google-et-clés-bing), `mux` fait tourner à la place un processus par compte, lancé à la demande et toujours partagé par toutes les sessions. Un processus qui plante est relancé à la requête suivante, et les sessions ouvertes continuent. Mesuré avec un seul compte : 50 sessions simultanées (`initialize` + `tools/list` + `tools/call`) ont toutes abouti en 1 s environ, avec ~500 Mo de RSS au total, contre ~9 Go avec un processus par session. La pile tient 50 connexions simultanées et plus.

`google-ads` passe aussi par `mux`, mais toujours avec un seul processus, partagé par toutes les sessions et tous les comptes : les changements en attente sont dans sa mémoire.

Les chemins MCP et les points de santé (`/gsc-bing/healthz`, `/ga4/healthz`, et `/google-ads/healthz` une fois Google Ads activé) ne changent pas. Les réglages se font dans `.env` (voir `.env.example`) :

| Variable | Défaut | Effet |
|---|---|---|
| `GATE_MAX_SESSIONS` | `100` | Sessions par serveur MCP acceptées par `gate`. Au-delà, la session inactive utilisée le moins récemment est fermée, puis rétablie si son client revient ; une session occupée ne l'est jamais. Si toutes sont occupées : `503` avec `Retry-After`. |
| `GATE_UPSTREAM_WAIT` | `30` | Secondes pendant lesquelles une requête attend un service MCP qui redémarre, avant `502`. |
| `MUX_BACKENDS` | `2` | Processus serveur MCP partagés par service (`gsc-bing`, `ga4`). Sans effet quand plusieurs comptes sont liés. |
| `MUX_MAX_PROFILES` | `6` | Avec plusieurs comptes : processus par service (`gsc-bing`, `ga4`), un par compte utilisé (minimum 2). Au-delà, le processus inactif utilisé le moins récemment est arrêté, puis relancé quand son compte est de nouveau demandé. Un processus occupé, ou celui du compte principal, n'est jamais arrêté. |
| `MUX_MAX_SESSIONS` | `200` | Sessions gardées ouvertes par `mux` ; au-delà, la plus ancienne inactive est fermée, puis rétablie si son client revient. |
| `MUX_SESSION_IDLE_MS` | `0` (jamais) | Libère la mémoire d'une session sans requête pendant ce délai, en millisecondes. Son client peut quand même revenir. |
| `MUX_REQUEST_TIMEOUT_MS` | `300000` (5 min) | Durée maximale d'une requête relayée, remise à zéro à chaque progression. |
| `MUX_DEBUG` | désactivé | `1` recopie la sortie d'erreur des serveurs MCP dans les logs. Désactivé par défaut pour que les données MCP (vos données SEO) n'arrivent jamais dans les logs Docker. |
| `MCP_MEM_LIMIT` | `1536m` | Plafond mémoire (`mem_limit`) de chaque conteneur MCP (`gsc-bing`, `ga4`, `google-ads`). À relever si vous relevez `MUX_MAX_PROFILES`. |

Les réglages `ADS_*` sont décrits dans [Google Ads](#google-ads-facultatif).

### Des connexions qui n'expirent pas

Sur ce serveur, une session MCP n'expire jamais :

- elle n'est pas fermée pour inactivité, même si Claude reste longtemps silencieux ;
- si le serveur ne connaît plus une session (service redémarré après un changement sur `/setup` ou une mise à jour, session fermée pour rester sous un plafond), elle est rétablie sous le même identifiant à la requête suivante, sans que le client s'en aperçoive. C'est sûr : une session ne contient aucune donnée propre (seule exception : les changements Google Ads en attente de validation, qui sont perdus), et `gate` vérifie le JWT Access à chaque requête. Seule une session terminée par le client lui-même reste fermée ;
- pendant le redémarrage d'un service, `gate` fait patienter les nouvelles requêtes jusqu'à `GATE_UPSTREAM_WAIT` secondes au lieu de répondre `502` aussitôt. Un appel déjà en cours a 6 secondes pour finir, puis reçoit une erreur claire (« server is restarting ») : Claude n'a qu'à réessayer ;
- les flux ouverts reçoivent un petit signal toutes les 25 secondes, pour que Cloudflare ne les coupe pas.

Deux connexions extérieures à ce serveur ont leur propre durée de vie :

- **Cloudflare Access.** L'accès de Claude est renouvelé en arrière-plan jusqu'à la fin de la *Grant session duration* de l'application Access (voir [étape 3](#3-application-cloudflare-access)). Réglez-la aussi longue que possible. Cloudflare ne documente aucune option « n'expire jamais », n'indique pas le maximum et ne dit pas si l'usage du connecteur la prolonge. Quand elle se termine, Claude vous demande de vous reconnecter à Cloudflare ; il n'y a rien à reconfigurer.
- **Google.** Avec l'écran de consentement **« En production »**, un compte lié reste connecté tant que vous ne le révoquez pas et qu'il sert au moins une fois tous les 6 mois. En mode « Test », il dure 7 jours.

---

## 1. Projet Google Cloud (une seule fois)

1. Sur [console.cloud.google.com](https://console.cloud.google.com), créez un projet (ou reprenez-en un).
2. **Activez les API** suivantes : *Google Search Console API*, *Google Analytics Admin API*, *Google Analytics Data API*. Pour Google Ads, voir aussi [ses propres étapes](#google-ads-facultatif).
3. Configurez l'**écran de consentement OAuth** (*Google Auth Platform*) :
   - type d'utilisateur **Externe** ;
   - ajoutez les scopes `…/auth/webmasters.readonly`, `…/auth/analytics.readonly`, `openid` et `email` ;
   - **Statut de publication : « En production »** (*Publish app*). En mode « Test », le refresh token expire au bout de **7 jours**. En production, il reste valable tant qu'il sert au moins une fois tous les 6 mois et n'est pas révoqué. Comme l'application n'est pas vérifiée par Google, l'écran « Google n'a pas validé cette application » s'affichera : cliquez sur *Paramètres avancés → Accéder à …*. Une vérification n'est pas nécessaire pour vos propres comptes.
4. Créez un **ID client OAuth** de type **Application Web** :
   - **URI de redirection autorisé** : `https://seo.example.com/setup/callback`, avec votre domaine (la page `/setup` l'affiche aussi) ;
   - gardez l'ID client et le code secret : vous les saisirez dans `/setup`, jamais dans un fichier.

> Le compte Google qui se connecte doit avoir accès aux propriétés Search Console et GA4 voulues.

## 2. Tunnel Cloudflare

Dans **Cloudflare One / Zero Trust → Networks → Tunnels** :

1. *Create a tunnel* → type **Cloudflared** → nommez-le `mcp-seo-geo-stack`.
2. À l'étape *Install connector*, copiez le **jeton** (la longue chaîne après `--token`). C'est votre `CLOUDFLARE_TUNNEL_TOKEN`.
3. Dans **Public hostnames** (ou *Published application routes*), ajoutez ces routes sur le **même** nom d'hôte, par exemple `seo.example.com`. Le champ *Path* est une expression régulière, et l'ordre des routes compte :

| Hostname | Path | Service |
|---|---|---|
| `seo.example.com` | `^/setup` | `http://setup:8080` |
| `seo.example.com` | `^/gsc-bing/` | `http://gate:8080` |
| `seo.example.com` | `^/ga4/` | `http://gate:8080` |
| `seo.example.com` | `^/google-ads/` (seulement si vous utilisez Google Ads) | `http://gate:8080` |

Les noms `setup` et `gate` sont résolus sur le réseau Docker interne de la stack. Les serveurs MCP ne sont pas joignables par le tunnel : seul `gate` y accède.

Facultatif mais recommandé : dans les réglages de chaque route, section *Access*, activez **Protect with Access** (`originRequest.access.required`) avec le nom de votre équipe et l'AUD de l'application. `cloudflared` rejette alors toute requête sans jeton Access valide avant même qu'elle n'atteigne les conteneurs. Laissez la catch-all par défaut (`http_status:404`).

### Routes ajoutées par /setup

Une fois `/setup` accessible, sa section 5 peut ajouter les autres routes à votre place, par exemple celle de Google Ads. Créez un [jeton API Cloudflare](https://dash.cloudflare.com/profile/api-tokens) personnalisé avec la seule autorisation **Compte → Cloudflare Tunnel → Modifier**, collez-le et cliquez sur **Ajouter les routes**. Les routes existantes ne changent pas, et les nouvelles reprennent leur protection Access. Le jeton sert une fois et n'est pas enregistré : supprimez-le ensuite chez Cloudflare, car il donne accès à tous les tunnels du compte.

## 3. Application Cloudflare Access

1. **Settings → Authentication → Login methods** : ajoutez **Google** comme fournisseur d'identité, ou à défaut *One-time PIN*. Ce qui filtre réellement, c'est la politique sur l'adresse e-mail.
2. **Access → Applications → Add an application → Self-hosted** :
   - **Domaine** : `seo.example.com`, sans chemin. L'application couvre ainsi `/setup` et tous les chemins MCP avec **la même politique** ;
   - **Politique** : *Allow*, règle *Include → Emails →* `votre.adresse@gmail.com` ;
   - **Fournisseur d'identité** : Google ; activez *Instant Auth* s'il est le seul ;
   - dans les réglages de l'application, activez **Managed OAuth** (Access sert alors d'authorization server OAuth pour les clients MCP) et **Dynamic Client Registration**. Si l'interface demande une liste de redirections autorisées, ajoutez celle de Claude, `https://claude.ai/api/mcp/auth_callback`.
3. Faites durer la connexion, pour que Claude ne vous demande pas trop souvent de vous reconnecter :
   - dans *Advanced settings* de l'application, réglages de Managed OAuth, mettez **Grant session duration** à la plus longue valeur acceptée (API : `oauth_configuration.grant.session_duration`). C'est la durée de vie du refresh token remis à Claude : à son terme, il faut se reconnecter ;
   - laissez **Access token lifetime** court (15 minutes par défaut). Claude renouvelle ce jeton tout seul, et Access revérifie votre politique à chaque renouvellement ;
   - portez la **durée de session** de l'application (et de la politique, si elle a la sienne) et la **durée de session globale** (*Access settings*) à **un mois**, le maximum documenté. Elles règlent vos connexions dans le navigateur, `/setup` compris.
4. Notez deux valeurs pour `.env` (ce sont des identifiants, pas des secrets) :
   - `ACCESS_TEAM_DOMAIN` : le domaine de votre équipe, par exemple `mon-equipe.cloudflareaccess.com` (*Settings → Custom pages*, ou le nom d'équipe choisi à l'inscription) ;
   - `ACCESS_AUD` : l'**Application Audience (AUD) Tag**, dans l'onglet *Overview* de l'application.
5. Pour vérifier, ouvrez `https://seo.example.com/setup` en navigation privée : Cloudflare doit vous demander de vous connecter avant d'afficher la page.

> Défense en profondeur : `setup` et `gate` ne font confiance à aucun simple en-tête. Ils vérifient le jeton `Cf-Access-Jwt-Assertion` qu'Access ajoute à chaque requête : signature RS256 avec les clés publiques de votre équipe, émetteur, audience (AUD) et expiration. Sans `ACCESS_TEAM_DOMAIN` ni `ACCESS_AUD`, ils refusent tout. `setup` exige aussi que le premier compte Google connecté soit **le même** que celui authentifié par Access, et révoque le jeton sinon. Ce compte est le propriétaire : une fois qu'il est lié, `gate` refuse tout autre utilisateur Access, et lui seul peut ajouter d'autres comptes.

## 4. Déploiement sur le serveur Oracle ARM

```bash
git clone https://github.com/flocom/mcp-seo-geo-stack.git
```

```bash
cd mcp-seo-geo-stack && cp .env.example .env && chmod 600 .env
```

Remplissez `.env` : le jeton du tunnel (`CLOUDFLARE_TUNNEL_TOKEN=…`), `ACCESS_TEAM_DOMAIN` et `ACCESS_AUD`. Puis :

```bash
docker compose up -d
```

Au premier lancement, les images arm64 sont construites nativement sur le serveur. Pour utiliser plutôt les images publiées sur GHCR par GitHub Actions, ajoutez `IMAGE_PREFIX=ghcr.io/flocom/mcp-seo-geo-stack` dans `.env`, puis :

```bash
docker compose pull && docker compose up -d
```

Tant que `/setup` n'a pas été rempli, `gsc-bing` et `ga4` attendent la configuration, et `google-ads` attend que Google Ads soit activé : c'est normal. Les journaux le montrent :

```bash
docker compose logs -f gsc-bing ga4
```

Ensuite, le serveur se tient à jour seul (voir [Mises à jour](#mises-à-jour)). Laissez le clone sur la branche `main` et ne modifiez pas les fichiers suivis par git sur le serveur : les réglages vont dans `.env`, que git ignore.

## 5. Configuration dans `/setup`

Ouvrez `https://seo.example.com/setup` et authentifiez-vous via Cloudflare Access, puis :

1. **Client OAuth Google** : collez l'ID client et le code secret. L'URI de redirection à déclarer dans Google Cloud est affiché.
2. **Se connecter avec Google** : un seul consentement pour Search Console et Analytics. Cochez toutes les cases. Au retour, la page indique combien de propriétés GSC et GA4 sont accessibles, ou l'erreur exacte (une API non activée, par exemple).
3. **Clé API Bing** : *Bing Webmaster Tools → Paramètres → Accès API → Clé API*. La clé est vérifiée immédiatement auprès de l'API Bing.
4. **Google Ads** (facultatif) : la section apparaît une fois votre compte Google lié. Voir [Google Ads](#google-ads-facultatif).

La section 5 de la page donne les URL des connecteurs pour l'étape suivante. Chaque enregistrement relance automatiquement les services MCP en quelques secondes. Pour relier d'autres comptes, voir [Plusieurs comptes Google et clés Bing](#plusieurs-comptes-google-et-clés-bing).

## 6. Ajouter le connecteur dans Claude

**Réglages Claude → Connecteurs → Ajouter un connecteur personnalisé** :

| Nom | URL |
|---|---|
| SEO – Search Console + Bing | `https://seo.example.com/gsc-bing/mcp` |
| SEO – Google Analytics 4 | `https://seo.example.com/ga4/mcp` |
| Google Ads (seulement s'il est activé) | `https://seo.example.com/google-ads/mcp` |

Claude découvre l'authentification de Cloudflare Access (Managed OAuth + DCR) et ouvre la fenêtre de connexion Cloudflare. Connectez-vous avec votre compte Google autorisé.

### Option : une seule URL via un portail MCP Cloudflare

Cloudflare One propose des **MCP server portals** (*Access → AI controls / MCP servers*). Un portail regroupe plusieurs serveurs MCP derrière une seule URL et une seule politique Access :

1. déclarez chaque serveur avec son URL ci-dessus ;
2. créez un portail, par exemple `mcp.example.com`, qui les inclut, avec la même politique (votre adresse e-mail) ;
3. dans Claude, n'ajoutez qu'un seul connecteur : l'URL du portail.

Le nom exact des menus et la façon dont le portail s'authentifie auprès de serveurs eux-mêmes protégés par Access dépendent de l'état actuel de l'offre Cloudflare. Vérifiez dans la documentation « MCP server portals ». Si le portail n'est pas disponible sur votre compte, gardez les connecteurs séparés ci-dessus.

---

## Plusieurs comptes Google et clés Bing

Une même instance peut utiliser plusieurs comptes Google et plusieurs clés API Bing en même temps, par exemple les vôtres et ceux de vos clients. Les deux connecteurs restent les mêmes dans Claude. Avec un seul compte, rien ne change et il n'y a rien à migrer.

**Ajouter un compte.** Connectez d'abord votre propre compte Google : ce doit être celui de Cloudflare Access. Ensuite, sur `/setup` :

- ajoutez un autre compte Google et connectez-vous avec lui. Il passe par le même consentement Google, avec le même client OAuth. L'écran de consentement doit être **« En production »** ; en mode « Test », chaque adresse supplémentaire doit figurer parmi les **utilisateurs test**, et son jeton expire au bout de 7 jours ;
- ajoutez une autre clé API Bing, avec un libellé facultatif pour la reconnaître.

Tous les comptes Google passent par le même client OAuth : si vous en changez, reconnectez chacun d'eux.

**Quel compte est utilisé.** Dans `gsc-bing` et `ga4` (Google Ads [choisit autrement](#plusieurs-comptes-google-ads)), à chaque appel d'outil, dans cet ordre :

1. le paramètre facultatif `account`, que tous les outils acceptent dès que plusieurs comptes sont liés : l'adresse d'un compte Google ou le libellé d'une clé Bing ;
2. sinon, le compte qui a accès au site Search Console / Bing (`gsc-bing`) ou à la propriété GA4 (`ga4`) de la demande ;
3. sinon, le compte principal (le vôtre), et la réponse le dit. Elle signale aussi un compte illisible, par exemple parce que son accès a été révoqué.

Les outils qui modifient quelque chose (`sitemaps_submit`, `sitemaps_delete`, `sites_manage`, `indexing_submit`) ne se rabattent jamais sur un autre compte : si aucun n'est connu pour le site, ils ne modifient rien et demandent `account`. Dans `gsc-bing`, les outils AdSense et `analytics_advanced` ne désignent aucun site : ils utilisent le compte principal, sauf si vous donnez `account`.

Un site que vous venez d'ajouter dans Google ou Bing peut mettre jusqu'à 15 minutes à être rattaché à son compte si Claude l'avait déjà demandé. Lister vos sites le trouve aussitôt.

Sans `account`, `sites_list`, `get_account_summaries`, `diagnostics`, et `site_health_check` sans site couvrent tous les comptes, et chaque entrée indique le sien. Si un compte échoue, son erreur est signalée et les autres sont quand même listés.

Il est rarement nécessaire de nommer un compte. Quand c'est utile, dites-le dans votre demande :

- « Liste tous mes sites Search Console, sur tous les comptes. »
- « Avec le compte client@example.com, liste les propriétés GA4. »
- « Avec la clé Bing Client X, à quels sites ai-je accès ? »

**Un seul propriétaire.** Lier un compte vous donne accès à ses données ; cela ne donne aucun accès à son titulaire. Cloudflare Access et `gate` ne laissent toujours passer que le propriétaire, et lui seul peut ajouter des comptes. Tout ce que Claude fait par les connecteurs peut lire tous les comptes liés.

**Retirer un compte.** Sur `/setup`, chaque compte Google se déconnecte et se révoque séparément, et chaque clé Bing se supprime séparément. Les autres continuent de fonctionner. Les comptes ne se gèrent que là : `accounts_manage` les liste sans rien modifier.

**Mémoire.** Comptez environ un processus de 150 à 200 Mo par compte utilisé, dans `gsc-bing` comme dans `ga4`, dans la limite de `MUX_MAX_PROFILES` (6 par défaut) par service. Le plafond `MCP_MEM_LIMIT` par défaut (`1536m`) suffit pour 6. Si vous relevez `MUX_MAX_PROFILES`, relevez `MCP_MEM_LIMIT` d'environ 200 Mo par compte supplémentaire, selon la mémoire du serveur. Vous pouvez lier plus de comptes que `MUX_MAX_PROFILES` : la première demande à un compte dont le processus est arrêté attend simplement qu'il démarre. Sur un petit serveur, baissez cette valeur.

## Google Ads (facultatif)

Le service `google-ads` permet à Claude de lire et de modifier vos campagnes Google Ads. Il réunit [AdLoop](https://github.com/kLOsk/adloop) 0.64.3 (licence MIT), qui fournit des outils dédiés avec aperçu, et un accès générique au reste de l'API Google Ads v25, par exemple les campagnes Display et App ou l'application de recommandations. Il a été testé avec une API Google Ads simulée, pas avec un vrai compte : commencez par un petit changement.

### L'activer

1. Activez l'[API Google Ads](https://console.cloud.google.com/apis/library/googleads.googleapis.com) dans le projet Google Cloud de votre client OAuth.
2. Si vos scopes figurent sur la page *Accès aux données* de l'écran de consentement, ajoutez `https://www.googleapis.com/auth/adwords`.
3. Demandez l'accès **Explorer** ou **Basic** sur la [page Google Ads API](https://console.cloud.google.com/google/ads-apis/overview) du projet :

| Accès | Vrais comptes | Opérations par jour | Planification de mots-clés |
|---|---|---|---|
| Test (par défaut) | non, comptes de test seulement | 15 000 | – |
| Explorer | oui | 2 880 | non |
| Basic (après validation de la marque par Google) | oui | 15 000 | oui |

4. Ajoutez la route `^/google-ads/` au tunnel Cloudflare : sur `/setup`, section 5, avec un [jeton API Cloudflare](#routes-ajoutées-par-setup), ou [à la main](#2-tunnel-cloudflare).
5. Sur `/setup`, section 4, choisissez le budget quotidien maximal par campagne et cliquez sur **Activer Google Ads**.
6. Dans la section 2, cliquez sur **Reconnecter** pour chaque compte Google qui sert à Google Ads, et cochez toutes les cases. La section 4 indique ensuite quels comptes ont l'autorisation.
7. Ajoutez le connecteur Google Ads [dans Claude](#6-ajouter-le-connecteur-dans-claude).

### Comment se fait un changement

1. **Aperçu** : Claude prépare le changement et le montre. Rien ne change dans le compte.
2. **Essai à blanc** : Google valide la requête sans l'appliquer. Cette étape est obligatoire ; pour les quelques méthodes que Google ne sait pas valider, seuls le format et les limites ci-dessous sont contrôlés, et l'aperçu le dit.
3. **Accord**, puis **application**. Un changement ne s'applique qu'une fois.

La façon de donner votre accord dépend de l'application :

- **Applications qui affichent les fiches de validation (MCP Apps)** : vous cliquez sur *Test run*, puis sur *Apply*, dans la fiche. Claude ne peut pas appliquer le changement lui-même.
- **Autres applications** : vous répondez dans la conversation, puis Claude appelle `confirm_and_apply`. Le serveur ne peut pas vérifier que vous avez accepté.

> **Ne choisissez jamais « toujours autoriser » pour `confirm_and_apply`.** Sans fiche, la demande d'autorisation de l'application pour cet outil est le seul contrôle humain avant qu'un changement n'atteigne votre compte. C'est vrai partout si vous mettez `ADS_CHAT_APPROVAL=1`.

Les changements en attente sont gardés en mémoire : après un redémarrage (mise à jour, enregistrement sur `/setup`), demandez à Claude de les préparer à nouveau.

### Garde-fous

- **Budget** : un montant supérieur au maximum réglé sur `/setup` est refusé. Ce maximum s'applique à chaque changement, dans la devise du compte Google Ads. Il ne limite ni les enchères, ni le nombre de campagnes, ni les campagnes qui ont déjà un budget plus élevé. Un budget total est comparé au maximum multiplié par la durée de la campagne (30 jours sans dates dans la requête).
- **Nouvelles campagnes** : elles sont créées en pause. Les activer est un autre changement à valider.
- **Facturation, accès des utilisateurs et comptes liés** : aucune modification possible, sauf avec `ADS_ACCOUNT_ADMIN=1`.
- **Recommandations automatiques** : elles peuvent être mises en pause, jamais activées.
- **Chemins de fichiers locaux** : refusés. Les images viennent d'une URL publique ou, dans les applications qui affichent les fiches, d'une fiche d'envoi.

Les essais et les changements appliqués sont inscrits dans un journal, dans le volume `ads-log`. Si le journal ne peut pas être écrit, l'essai échoue et rien n'est appliqué :

```bash
docker compose exec google-ads cat /var/log/google-ads/changes.jsonl
```

### Plusieurs comptes Google Ads

`list_accounts` liste les comptes Google Ads de tous les comptes Google liés, y compris ceux des comptes administrateur (MCC). Les comptes fermés, annulés ou suspendus et les invitations pas encore acceptées viennent en dernier, avec leur `status`. Les autres outils prennent un `customer_id`, et le serveur en déduit la connexion Google et le compte administrateur à utiliser. `customer_id` n'est facultatif que s'il n'y a qu'un seul compte.

### Réglages

Dans `.env`, puis `docker compose up -d` :

| Variable | Défaut | Effet |
|---|---|---|
| `ADS_CHAT_APPROVAL` | `0` | `1` accepte un accord donné dans la conversation, même dans les applications qui affichent les fiches. À utiliser si les fiches n'apparaissent pas. |
| `ADS_ACCOUNT_ADMIN` | `0` | `1` autorise les changements de facturation, d'accès des utilisateurs et de comptes liés. |
| `ADS_TOOLSETS` | `ads,tracking` | Familles d'outils d'AdLoop. `ads:read` retire tous les outils qui préparent un changement. |

### Limites

- Les **campagnes Vidéo** YouTube classiques ne peuvent être ni créées ni modifiées par l'API de Google. Utilisez Demand Gen ou Performance Max.
- L'**envoi de listes de clients** (Customer Match) est refusé par Google aux projets Cloud qui ne s'en servaient pas déjà récemment. Google les renvoie vers son API Data Manager, qui n'est pas incluse ici.
- Les **fichiers locaux** ne peuvent pas être envoyés depuis une application sans fiches.

## Mises à jour

Toutes les mises à jour suivent le même chemin, sans étape manuelle, sauf pour AdLoop (voir plus bas) :

```
PR Renovate ──▶ CI arm64 (lint, flux OAuth, e2e Docker, builds) ──▶ fusion automatique dans main
                                                                         │
              serveur : updater ──▶ git fetch + fast-forward ◀───────────┘ (toutes les 5 minutes)
                                 ──▶ build (ou pull depuis GHCR) ──▶ docker compose up -d
```

- **Versions fixées** : `services/gsc-bing/package.json` et `package-lock.json` (search-console-mcp), `services/mux/package.json` (SDK MCP), `services/ga4/requirements.txt` (analytics-mcp), `services/google-ads/requirements.in` et `requirements.txt` (AdLoop et toutes ses dépendances, avec leurs empreintes), images de base dans les Dockerfile, `cloudflared` dans `docker-compose.yml`. Les images de base sont aussi fixées par digest : même une reconstruction de sécurité en amont arrive sous forme de PR testée.
- **Renovate** (`renovate.json`) ouvre des PR pour npm, PyPI, les images Docker et les actions GitHub, avec une PR dédiée pour chaque serveur MCP, et **les fusionne automatiquement quand tous les tests sont verts**. Un test rouge bloque la fusion : la PR vous attend. Les mises à jour d'AdLoop ne sont **pas fusionnées automatiquement** : elles peuvent avoir un effet sur les dépenses, donc une personne les relit et les fusionne. Une nouvelle version npm ou PyPI n'est proposée qu'après 3 jours, une protection classique contre les paquets compromis. Activez l'app [Renovate](https://github.com/apps/renovate) sur le dépôt.
- **GitHub Actions** (`.github/workflows/build.yml`) construit les six images **linux/arm64 nativement** sur un runner `ubuntu-24.04-arm`, sans QEMU ni multi-arch. Les PR (y compris celles de Renovate) sont construites sans être publiées. Sur `main`, les images sont poussées vers `ghcr.io/flocom/mcp-seo-geo-stack/<service>:latest` et `:sha-xxxxxxx`.
- **Le service `updater`** interroge le dépôt toutes les 5 minutes (`UPDATE_INTERVAL` dans `.env`, en secondes). Quand `main` a avancé, il avance le clone en fast-forward, puis :
  - par défaut, reconstruit les images nativement sur le serveur ;
  - avec `IMAGE_PREFIX=ghcr.io/flocom/mcp-seo-geo-stack` dans `.env`, télécharge les images construites par GitHub Actions pour ce commit précis (`sha-xxxxxxx`), en attendant qu'elles soient publiées ;
  - lance `docker compose up -d`, qui ne redémarre que les services modifiés (updater compris), puis supprime les images inutilisées.

  Le volume de données est conservé. Un commit qui échoue au déploiement laisse la stack en place et il est retenté à la vérification suivante. Pour suivre son activité :

```bash
docker compose logs -f updater
```

- **Sécurité** : l'updater monte le socket Docker, ce qui équivaut à un accès root sur l'hôte : c'est indispensable pour redéployer. Il tourne sur un réseau à part, sans accès aux services MCP, sans autre capability que `SETUID`/`SETGID` (git tourne avec l'uid du propriétaire du clone), et ne déploie que ce qui est fusionné dans `main`. Quiconque peut pousser sur cette branche peut changer ce qui tourne sur votre serveur : protégez-la en conséquence.
- Pour désactiver les mises à jour automatiques : `UPDATE_INTERVAL=0` dans `.env`, puis `docker compose up -d`. Mise à jour manuelle :

```bash
git pull && docker compose up -d --build
```

## Secrets et sauvegarde

- Les secrets se trouvent **uniquement** dans `.env` (le jeton du tunnel ; le domaine d'équipe et l'AUD Access ne sont pas secrets) et dans le volume `mcp-seo-geo-stack_seo-data`. Ces deux emplacements sont exclus de git (`.gitignore`) et du contexte de build (`.dockerignore`), donc jamais copiés dans les images.
- Sauvegarde du volume :

```bash
docker run --rm -v mcp-seo-geo-stack_seo-data:/data:ro -v "$PWD":/out alpine tar czf /out/backup-seo-data.tar.gz -C /data .
```

- **Révocation** : dans `/setup`, compte par compte, ou [myaccount.google.com/permissions](https://myaccount.google.com/permissions).
- **Google Ads** : l'autorisation `adwords`, qui permet des modifications, n'est demandée que si Google Ads est activé. Le désactiver sur `/setup` arrête le service mais ne retire pas l'autorisation chez Google : pour cela, utilisez **Déconnecter et révoquer**, puis reconnectez le compte. Le [journal des changements](#garde-fous) ne contient pas les données de clients envoyées.

## Dépannage

| Symptôme | Piste |
|---|---|
| `502` sur `/gsc-bing/mcp` ou `/ga4/mcp` | Le service attend la configuration : finissez `/setup`, puis consultez `docker compose logs gsc-bing ga4`. |
| `502` sur `/google-ads/mcp` | Google Ads n'est pas activé sur `/setup` (section 4), ou le service est en erreur : consultez `docker compose logs google-ads`. |
| `404` sur `/google-ads/mcp` | Le tunnel n'a pas de route `^/google-ads/` (voir [Routes ajoutées par /setup](#routes-ajoutées-par-setup)). |
| « the Google Ads permission was not granted » | Sur `/setup`, cliquez sur **Reconnecter** pour ce compte et cochez toutes les cases. |
| « only has Test access to the Google Ads API » | Demandez l'accès Explorer ou Basic (voir [L'activer](#lactiver)). |
| « the Google Ads API is not enabled » | Activez-la dans le projet Google Cloud du client OAuth. |
| Les fiches de validation n'apparaissent pas et l'application du changement répond `APPROVE_ON_CARD` | Mettez `ADS_CHAT_APPROVAL=1` dans `.env`, puis `docker compose up -d`. |
| « No pending plan found » | Le service a redémarré, ou le changement a déjà été appliqué. Vérifiez le compte, puis demandez au besoin à Claude de le préparer à nouveau. |
| Claude demande de se reconnecter à Cloudflare | La *Grant session duration* de l'application Access est arrivée à son terme. Allongez-la (voir [étape 3](#3-application-cloudflare-access)), puis reconnectez-vous. |
| `/setup` répond « Accès refusé… jeton Cloudflare Access absent » | La requête n'est pas passée par Access : vérifiez que l'application Access couvre bien le nom d'hôte. |
| `/setup` répond « Cloudflare Access n'est pas configuré » (503), les appels MCP reçoivent `403` | Renseignez `ACCESS_TEAM_DOMAIN` et `ACCESS_AUD` dans `.env`, puis `docker compose up -d`. |
| `403` « jeton destiné à une autre application » | `ACCESS_AUD` ne correspond pas à l'AUD de l'application Access qui protège le nom d'hôte. |
| `/setup` affiche `[email protected]` à la place d'une adresse | L'option Cloudflare *Email Address Obfuscation* a modifié la page. Les versions actuelles l'empêchent (`Cache-Control: no-transform`) ; sur une plus ancienne, mettez à jour ou désactivez l'option dans les réglages de sécurité de la zone. |
| `redirect_uri_mismatch` chez Google | L'URI déclaré dans Google Cloud doit être exactement celui affiché dans `/setup`. |
| « pas de refresh token » | Retirez l'application sur myaccount.google.com/permissions, puis reconnectez-vous. |
| Erreur 403 « API has not been used » | Activez l'API indiquée dans le projet Google Cloud du client OAuth. |
| Google refuse de connecter un compte supplémentaire (`access_denied`) | L'écran de consentement est en mode « Test » et cette adresse n'est pas un utilisateur test : publiez-le en production, ou ajoutez l'adresse aux utilisateurs test. |
| Le jeton expire au bout de 7 jours | L'écran de consentement est resté en mode « Test » : publiez-le en production, puis reconnectez-vous. |
| Outils d'écriture ou d'indexation de search-console-mcp en erreur | Normal : seuls des scopes en lecture seule sont demandés pour Search Console et Analytics. |
| Erreur Cloudflare `1033` (tunnel injoignable), connecteurs qui tombent quand plusieurs requêtes partent en même temps | Le serveur a manqué de mémoire et `cloudflared` est tombé avec le reste. La cause était `supergateway`, qui lançait un processus serveur MCP (~180 Mo) par session. Il est remplacé par `mux`, qui sert toutes les sessions avec quelques processus partagés par service (voir [Connexions simultanées et mémoire](#connexions-simultanées-et-mémoire)) : avec un seul compte, 50 sessions occupent ~500 Mo au total. `gate` accepte `GATE_MAX_SESSIONS` sessions par serveur MCP (100 par défaut) et chaque conteneur MCP a un plafond mémoire (`MCP_MEM_LIMIT`, `1536m` par défaut). Vérifiez que le serveur tourne sur la version actuelle, puis contrôlez avec `docker compose ps`, `docker stats --no-stream` et `sudo dmesg -T \| grep -i oom`. Sur une toute petite instance, baissez `GATE_MAX_SESSIONS`, ainsi que `MUX_BACKENDS` ou, avec plusieurs comptes, `MUX_MAX_PROFILES`. |
| Les mises à jour ne s'appliquent plus | Consultez `docker compose logs updater`. « fast-forward impossible » signifie que des fichiers suivis ont été modifiés sur le serveur ou que la branche a divergé : `git status`, puis `git stash` ou `git reset --hard origin/main`. |

## Arborescence

```
.
├── docker-compose.yml
├── .env.example
├── renovate.json
├── .github/workflows/{build.yml,test.yml}
├── tests/{test_setup_flow.py,test_gate.py,test_gate_sessions.py,test_mux.mjs,test_mux_accounts.mjs,test_entrypoint.sh,test_google_ads.py,fake-mcp-server.mjs,fake-accounts-server.mjs,mcp-smoke.mjs,mcp-load.mjs,e2e.sh,updater-e2e.sh}
└── services/
    ├── common/entrypoint.sh      # attente de la config + redémarrage sur changement
    ├── common/access_jwt.py      # vérification des JWT Cloudflare Access
    ├── setup/{Dockerfile,app.py}
    ├── gate/{Dockerfile,gate.py} # passerelle d'authentification devant les serveurs MCP
    ├── mux/{package.json,mux.mjs,accounts.mjs} # multiplexeur : de nombreuses sessions MCP, quelques processus serveur MCP partagés, choix du compte
    ├── gsc-bing/{Dockerfile,package.json,package-lock.json}
    ├── ga4/{Dockerfile,requirements.txt}
    ├── google-ads/{Dockerfile,requirements.in,requirements.txt}
    ├── google-ads/ads_server/{__main__.py,accounts.py,api.py} # AdLoop avec les comptes de /setup, accès générique à l'API, garde-fous
    └── updater/{Dockerfile,updater.sh}   # mises à jour automatiques
```
