"""Accès générique à l'API Google Ads, pour tout ce qu'AdLoop ne propose pas en outil dédié :
campagnes Display et App, application de recommandations, listes clients, formulaires, etc.

Trois outils : google_ads_api_reference (décrit services, méthodes et champs), google_ads_api_read
(méthodes qui ne modifient rien) et draft_google_ads_api_call (tout le reste). Ce dernier n'appelle
rien : il enregistre un plan dans AdLoop, qui suit le même chemin que les siens (aperçu, essai à
blanc par Google quand la méthode le permet, accord de l'utilisateur, journal).

Garde-fous appliqués à la requête, à la création du plan puis de nouveau avant l'exécution : budget au-dessus
du plafond, campagne créée active, recommandation de budget sans montant, services qui touchent à la
facturation ou aux accès (refusés sauf ADS_ACCOUNT_ADMIN=1).
"""

from __future__ import annotations

import functools
import importlib
import inspect
import json
import pkgutil
import re
import typing
from datetime import date
from typing import Any, Iterator

from google.ads.googleads.errors import GoogleAdsException
from google.api_core.exceptions import GoogleAPICallError
from google.protobuf import json_format
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.message import Message
from grpc import StatusCode

from adloop.ads.client import GOOGLE_ADS_API_VERSION, get_ads_client

PACKAGE = f"google.ads.googleads.{GOOGLE_ADS_API_VERSION}"
DOCS = f"https://developers.google.com/google-ads/api/reference/rpc/{GOOGLE_ADS_API_VERSION}"
PREFIX = "api_"  # famille de plans AdLoop

READS = ("get_", "list_", "suggest_", "generate_", "search_", "fetch_", "quote_")
# Qui voit le compte, qui le paie, à quoi il est relié : rien de cela ne sert à gérer des campagnes.
ADMIN_SERVICES = {
    "AccountBudgetProposalService", "AccountLinkService", "BillingSetupService", "CustomerClientLinkService",
    "CustomerManagerLinkService", "CustomerUserAccessService", "CustomerUserAccessInvitationService", "DataLinkService",
    "IdentityVerificationService", "IncentiveService", "MultiPartyAuthReviewService", "ProductLinkService",
    "ProductLinkInvitationService", "ReservationService", "ThirdPartyAppAnalyticsLinkService",
}
ADMIN_METHODS = {("CustomerService", "create_customer_client")}
# run_gaql fait mieux les recherches ; l'envoi d'une vidéo demande un fichier, qu'un appel MCP ne transporte pas.
ELSEWHERE = {
    ("GoogleAdsService", "search"): "Use run_gaql.",
    ("GoogleAdsService", "search_stream"): "Use run_gaql.",
    ("YouTubeVideoUploadService", "create_you_tube_video_upload"): "Upload the video on YouTube, then create a YOUTUBE_VIDEO asset with its id.",
}
# Données personnelles : jamais dans l'aperçu ni dans le journal.
PRIVATE_SERVICES = {"UserDataService", "OfflineUserDataJobService", "ConversionUploadService", "ConversionAdjustmentUploadService"}
MAX_REQUEST = 1_000_000  # octets, une fois la requête construite
MAX_ANSWER = 60_000      # caractères
MAX_LINES = 300          # champs d'un aperçu : au-delà, personne ne le relit
MAX_CELL = 400           # caractères par ligne : la fiche de validation coupe à 500
READ_TIMEOUT, WRITE_TIMEOUT = 60, 120  # secondes
# Réponses par lesquelles Google refuse sans rien faire. Toute autre erreur laisse un doute.
REFUSED = {StatusCode.INVALID_ARGUMENT, StatusCode.NOT_FOUND, StatusCode.ALREADY_EXISTS, StatusCode.PERMISSION_DENIED,
           StatusCode.UNAUTHENTICATED, StatusCode.FAILED_PRECONDITION, StatusCode.RESOURCE_EXHAUSTED, StatusCode.OUT_OF_RANGE,
           StatusCode.UNIMPLEMENTED}
# Recommandations qui créent une campagne avec les réglages de Google, active et sans aperçu du budget.
CREATING_RECOMMENDATIONS = ("PERFORMANCE_MAX_OPT_IN", "UPGRADE_", "MIGRATE_", "SHOPPING_MIGRATE_")
# Recommandations qui changent un budget, avec le montant proposé par Google si la requête n'en donne pas.
BUDGET_RECOMMENDATIONS = {"TARGET_CPA_OPT_IN", "TARGET_ROAS_OPT_IN", "SET_TARGET_CPA", "SET_TARGET_ROAS",
                          "FORECASTING_SET_TARGET_CPA", "FORECASTING_SET_TARGET_ROAS", "USE_BROAD_MATCH_KEYWORD"}
TOTAL_BUDGET_DAYS = 30   # sans dates dans la requête, un budget total est comparé au plafond quotidien sur cette durée


class ApiError(ValueError):
    """Requête refusée : le message est destiné au client MCP."""


# --- Catalogue des services ----------------------------------------------------------------------

def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


@functools.cache
def services() -> dict[str, dict[str, type]]:
    """{ service: { méthode: classe (proto-plus) de sa requête } }, lu dans la bibliothèque google-ads."""
    root = importlib.import_module(f"{PACKAGE}.services.services")
    found: dict[str, dict[str, type]] = {}
    for module in pkgutil.iter_modules(root.__path__):
        members = vars(importlib.import_module(f"{root.__name__}.{module.name}"))
        for name, client in members.items():
            if not (inspect.isclass(client) and name.endswith("ServiceClient")):
                continue
            methods = {}
            for method, function in vars(client).items():
                if method.startswith("_") or not inspect.isfunction(function):
                    continue
                if "request" in inspect.signature(function).parameters:
                    hint = typing.get_type_hints(function)["request"]
                    methods[method] = next(t for t in _flatten(hint) if hasattr(t, "pb"))
            found[name.removesuffix("Client")] = methods
    return found


def _flatten(hint: Any) -> Iterator[Any]:
    args = typing.get_args(hint)
    if not args:
        yield hint
    for arg in args:
        yield from _flatten(arg)


def lookup(service: str, method: str) -> tuple[str, str, type]:
    """Nom exact du service et de la méthode (casse et tirets bas indifférents), et type de la requête."""
    def key(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", text.lower())

    by_key = {key(name): name for name in services()}
    name = by_key.get(key(service)) or by_key.get(key(service) + "service")
    if not name:
        raise ApiError(f"Unknown service {service[:80]!r}. Call google_ads_api_reference without arguments for the list.")
    methods = services()[name]
    found = {key(m): m for m in methods}.get(key(method))
    if not found:
        raise ApiError(f"{name} has no method {method[:80]!r}. Available: {', '.join(methods)}.")
    return name, found, methods[found]


def is_read(method: str, request_type: type) -> bool:
    return method.startswith(READS) and "validate_only" not in request_type.meta.fields


def refusal(service: str, method: str, *, admin: bool) -> str | None:
    """Pourquoi cette méthode n'est pas proposée ici ; None si elle l'est."""
    if (service, method) in ELSEWHERE:
        return ELSEWHERE[service, method]
    if admin or is_read(method, services()[service][method]):
        return None
    if service in ADMIN_SERVICES or (service, method) in ADMIN_METHODS:
        return ("Disabled on this server: it changes billing, access or linked accounts. "
                "The owner can allow it with ADS_ACCOUNT_ADMIN=1 in the server's .env file.")
    return None


# --- Description des types ------------------------------------------------------------------------

def find_type(name: str) -> type:
    for module in ("resources", "common", "services", "services.types", "enums"):
        found = getattr(importlib.import_module(f"{PACKAGE}.{module}"), name, None)
        if inspect.isclass(found) and hasattr(found, "pb"):
            return found
    raise ApiError(f"Unknown type {name[:80]!r}. Type names are case-sensitive, e.g. Campaign, AdGroupAd, ResponsiveDisplayAdInfo.")


_SCALARS = {FieldDescriptor.TYPE_STRING: "string", FieldDescriptor.TYPE_BOOL: "bool", FieldDescriptor.TYPE_BYTES: "base64 bytes",
            FieldDescriptor.TYPE_DOUBLE: "number", FieldDescriptor.TYPE_FLOAT: "number"}


def _field(field: FieldDescriptor) -> str:
    if field.message_type is not None:
        kind = field.message_type.name if field.message_type.full_name.startswith("google.ads.") else field.message_type.full_name
    elif field.enum_type is not None:
        values = [v.name for v in field.enum_type.values if v.name not in ("UNSPECIFIED", "UNKNOWN")]
        kind = "enum: " + " | ".join(values[:40]) + (f" | ... ({len(values)})" if len(values) > 40 else "")
    else:
        kind = _SCALARS.get(field.type, "integer")
    if field.is_repeated:
        kind = f"list of {kind}"
    group = field.containing_oneof
    return kind + (f" (one of {group.name})" if group is not None and len(group.fields) > 1 else "")


def describe(message: type) -> dict[str, str]:
    return {f.name.rstrip("_"): _field(f) for f in message.pb(message()).DESCRIPTOR.fields}


# --- Construction de la requête ---------------------------------------------------------------------

def _camel(path: str) -> str:
    return re.sub(r"_([a-z0-9])", lambda m: m[1].upper(), re.sub(r"_(?=\.|$)", "", path))


def _masks(value: Any) -> Any:
    """Les masques de champs sont acceptés en liste ou en texte, avec ou sans tirets bas ; protobuf veut "a.b,cD"."""
    if isinstance(value, list):
        return [_masks(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for name, item in value.items():
        if name in ("update_mask", "updateMask"):
            paths = item.get("paths", []) if isinstance(item, dict) else item
            paths = paths.split(",") if isinstance(paths, str) else paths
            if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
                raise ApiError("update_mask must be a list of field paths, e.g. [\"name\", \"network_settings.target_search_network\"].")
            out[name] = ",".join(_camel(p.strip()) for p in paths)
        else:
            out[name] = _masks(item)
    return out


def walk(message: Message) -> Iterator[Message]:
    """Le message et tous ceux qu'il contient."""
    yield message
    for field, value in message.ListFields():
        if field.message_type is None:
            continue
        if field.message_type.GetOptions().map_entry:
            values = [v for v in value.values() if isinstance(v, Message)]
        else:
            values = value if field.is_repeated else [value]
        for item in values:
            yield from walk(item)


def _set_paths(message: Message, prefix: str = "") -> Iterator[str]:
    """Chemins des champs présents, pour un masque de mise à jour."""
    for field, value in message.ListFields():
        path = prefix + field.name.rstrip("_")  # "type_" : nom interne de la bibliothèque, "type" pour l'API
        if field.message_type is not None and not field.is_repeated and value.ListFields():
            yield from _set_paths(value, path + ".")
        elif path != "resource_name":
            yield path


def build(service: str, method: str, request: dict, customer_id: str) -> tuple[type, Message]:
    """La requête protobuf, rattachée au compte demandé et à aucun autre."""
    _, _, request_type = lookup(service, method)
    if not isinstance(request, dict):
        raise ApiError("request must be a JSON object.")
    message = request_type.pb(request_type())
    try:
        json_format.ParseDict(_masks(request), message)
    except (json_format.ParseError, RecursionError, TypeError, ValueError) as exc:
        if isinstance(exc, ApiError):
            raise
        raise ApiError(f"Invalid request for {service}.{method}: {str(exc)[:600]} "
                       "Call google_ads_api_reference for the fields.") from None
    if message.ByteSize() > MAX_REQUEST:
        raise ApiError("The request is too large (1 MB at most).")
    fields = message.DESCRIPTOR.fields_by_name
    if "customer_id" in fields:
        if message.customer_id.replace("-", "") not in ("", customer_id):
            raise ApiError("request.customer_id differs from the customer_id argument.")
        message.customer_id = customer_id
    # Ce que la requête modifie doit être dans ce compte. Ses autres champs peuvent citer ce qu'un compte
    # administrateur partage (listes, conversions, stratégies d'enchères).
    for item in walk(message):
        for field, value in item.ListFields():
            target = field.name in ("resource_name", "remove") or (item is message and "customer_id" not in fields)
            if field.type != FieldDescriptor.TYPE_STRING or not target:
                continue
            for text in value if field.is_repeated else [value]:
                if "customers/" in text and not re.fullmatch(rf"customers/{customer_id}(/[^/\s]+)*", text):
                    raise ApiError(f"{field.name} {text[:100]!r} belongs to another account than customer_id.")
    for item in walk(message):
        names = item.DESCRIPTOR.fields_by_name
        if "update_mask" in names and "update" in names and item.HasField("update") and not item.update_mask.paths:
            item.update_mask.paths.extend(_set_paths(item.update))
    return request_type, message


# --- Garde-fous ------------------------------------------------------------------------------------

def removes(message: Message) -> int:
    return sum(1 for m in walk(message) if "remove" in m.DESCRIPTOR.fields_by_name and m.DESCRIPTOR.name.endswith("Operation")
               and m.WhichOneof("operation") in ("remove", "remove_all"))


def lines(value: Any, path: str = "") -> Iterator[str]:
    """Une ligne « chemin = valeur » par champ. La fiche de validation d'AdLoop retire des champs imbriqués
    (resource_name) et coupe les longs textes ; elle affiche ces lignes en entier."""
    if isinstance(value, dict) and value:
        for name, item in value.items():
            yield from lines(item, f"{path}.{name}" if path else name)
    elif isinstance(value, list) and value:
        for index, item in enumerate(value):
            yield from lines(item, f"{path}[{index}]")
    else:
        text = json.dumps(value, ensure_ascii=False)
        text = "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in text)  # aucun caractère invisible
        parts = [text[i:i + MAX_CELL] for i in range(0, len(text), MAX_CELL)]
        for index, part in enumerate(parts, 1):
            yield f"{path} = {part}" if len(parts) == 1 else f"{path} ({index}/{len(parts)}) = {part}"


def summarize(message: Message) -> list[str]:
    """Aperçu sans donnée personnelle : par champ, le nombre de valeurs ; en clair, seulement les options,
    les ressources visées et les nombres."""
    found: dict[str, list[tuple[FieldDescriptor, Any]]] = {}

    def visit(item: Message, path: str) -> None:
        for field, value in item.ListFields():
            name = f"{path}.{field.name}" if path else field.name
            for one in value if field.is_repeated else [value]:
                if isinstance(one, Message):
                    found.setdefault(name + (" (each)" if field.is_repeated else ""), []).append((field, None))
                    visit(one, name)
                else:
                    found.setdefault(name, []).append((field, one))

    visit(message, "")
    out = []
    for name, values in found.items():
        field, shown = values[0][0], set()
        for _, value in values:
            if field.enum_type is not None:
                shown.add(field.enum_type.values_by_number[value].name if value in field.enum_type.values_by_number else str(value))
            elif isinstance(value, bool) or (isinstance(value, str) and re.fullmatch(r"customers/[0-9]+/[A-Za-z]+/[0-9~]+", value)):
                shown.add(str(value))
        if field.message_type is not None:
            out.append(f"{name}: {len(values)}")
        elif shown:
            out.append(f"{name}: {', '.join(sorted(shown)[:10])}" + (f" and {len(shown) - 10} more" if len(shown) > 10 else ""))
        else:
            out.append(f"{name}: {len(values)} value(s), not shown")
    return out


def campaign_days(message: Message) -> int:
    """Durée de la plus courte campagne de la requête, si toutes ont leurs dates ; sinon TOTAL_BUDGET_DAYS."""
    days = []
    for item in walk(message):
        if item.DESCRIPTOR.name == "Campaign":
            try:
                start, end = (date.fromisoformat(getattr(item, f"{side}_date_time")[:10]) for side in ("start", "end"))
            except (AttributeError, ValueError):
                return TOTAL_BUDGET_DAYS
            days.append((end - start).days + 1)
    return max(1, min(days)) if days else TOTAL_BUDGET_DAYS


def check(service: str, method: str, message: Message, *, max_daily_budget: float, admin: bool) -> None:
    """Lève ApiError si la requête dépasse ce que le propriétaire autorise."""
    if (reason := refusal(service, method, admin=admin)) is not None:
        raise ApiError(f"{service}.{method}: {reason}")
    limit = round(max_daily_budget * 1_000_000)
    for item in walk(message):
        kind = item.DESCRIPTOR.name
        for field, value in item.ListFields():
            if field.name == "budget_micros_to_move":
                raise ApiError("Moving a budget sets an amount that cannot be checked beforehand: change both budgets with update_campaign.")
            # amount_micros d'un CampaignBudget, new_budget_amount_micros d'une recommandation, etc.
            if not field.name.endswith("amount_micros") or (kind != "CampaignBudget" and "budget" not in field.name):
                continue
            total = field.name.startswith("total_")
            days = campaign_days(message) if total else 1
            allowed = limit * days
            if value <= 0:
                raise ApiError(f"{field.name} must be a positive amount.")
            if value > allowed:
                raise ApiError(
                    f"{'Total' if total else 'Daily'} budget {value / 1e6:.2f} is above the maximum of {allowed / 1e6:.2f} set on the /setup page"
                    + (f" ({max_daily_budget:g} a day over {days} days)." if total else "."))
        if kind == "CampaignOperation" and item.WhichOneof("operation") == "create" and _status(item.create) != "PAUSED":
            raise ApiError('New campaigns must be created with "status": "PAUSED"; enable them afterwards with enable_entity.')
        if kind == "RecommendationSubscriptionOperation":
            operation = item.WhichOneof("operation")
            status = _status(getattr(item, operation)) if operation else ""
            if status == "ENABLED" or (operation == "create" and status != "PAUSED"):
                raise ApiError("Automatic recommendations let Google change the account without a preview. "
                               "Turn them on in the Google Ads interface if you want them.")


def _status(message: Message) -> str:
    return message.DESCRIPTOR.fields_by_name["status"].enum_type.values_by_number[message.status].name


def check_recommendations(client: Any, customer_id: str, message: Message) -> None:
    """Appliquée sans montant, une recommandation de budget prendrait celui de Google : le montant est exigé."""
    if message.DESCRIPTOR.name != "ApplyRecommendationRequest":
        return
    names = [op.resource_name for op in message.operations]
    if not all(re.fullmatch(rf"customers/{customer_id}/recommendations/[A-Za-z0-9_=-]+", name) for name in names):
        raise ApiError(f"resource_name must look like customers/{customer_id}/recommendations/<id>.")
    quoted = ", ".join(f"'{name}'" for name in names)
    rows = client.get_service("GoogleAdsService").search(
        customer_id=customer_id, timeout=READ_TIMEOUT,
        query=f"SELECT recommendation.resource_name, recommendation.type FROM recommendation WHERE recommendation.resource_name IN ({quoted})")
    types = {row.recommendation.resource_name: row.recommendation.type_.name for row in rows}
    for operation in message.operations:
        kind = types.get(operation.resource_name)
        if kind is None:
            raise ApiError(f"Recommendation {operation.resource_name} no longer exists.")
        if kind.startswith(CREATING_RECOMMENDATIONS) or kind in ("UNKNOWN", "UNSPECIFIED"):
            raise ApiError(f"{kind} creates or replaces campaigns with settings that cannot be checked beforehand. "
                           "Create the campaign with draft_campaign, or apply it in the Google Ads interface.")
        if "BUDGET" not in kind and kind not in BUDGET_RECOMMENDATIONS:
            continue
        # check() a déjà comparé au plafond tout montant présent.
        parameters = "campaign_budget" if "BUDGET" in kind else kind.lower()
        given = getattr(operation, parameters) if operation.HasField(parameters) else None
        if given is None or not any("budget" in field.name for field, _ in given.ListFields()):
            raise ApiError(f"{kind} can change a daily budget: pass the budget amount in {parameters} so that it is checked "
                           "against the maximum.")


# --- Exécution ---------------------------------------------------------------------------------------

def answer(response: Any) -> dict:
    """Réponse de Google en JSON ; seule la première page d'une liste."""
    if hasattr(response, "pages"):
        response = next(iter(response.pages), None)
    if response is None:
        return {}
    if hasattr(type(response), "pb"):
        response = type(response).pb(response)
    if not isinstance(response, Message):  # opération longue
        operation = getattr(response, "operation", None)
        return {"operation": getattr(operation, "name", "") or "started"}
    return json_format.MessageToDict(response, preserving_proto_field_name=True)


def _problems(response: Any) -> str:
    """Erreurs d'une réponse partielle (partial_failure), vide s'il n'y en a pas."""
    error = getattr(response, "partial_failure_error", None)
    return (error.message or f"code {error.code}") if error is not None and getattr(error, "code", 0) else ""


def refused_by_google(exc: Exception) -> bool:
    if isinstance(exc, GoogleAdsException):
        return exc.error.code() in REFUSED
    return isinstance(exc, GoogleAPICallError) and exc.grpc_status_code in REFUSED


def codes_only(exc: Exception) -> str:
    """Codes d'erreur de Google : son message peut répéter une adresse ou un numéro envoyé."""
    codes = []
    if isinstance(exc, GoogleAdsException) and exc.failure:
        for error in exc.failure.errors:
            code = type(error).pb(error).error_code
            kind = code.WhichOneof("error_code")
            if kind:
                values = code.DESCRIPTOR.fields_by_name[kind].enum_type.values_by_number
                number = getattr(code, kind)
                codes.append(f"{kind}={values[number].name if number in values else number}")
    return ", ".join(dict.fromkeys(codes)) or type(exc).__name__


def _prepare(config: Any, plan: Any, admin: bool) -> tuple[Any, type, Message]:
    payload = plan.apply_payload()
    service, method, request_type = lookup(payload["service"], payload["method"])
    _, message = build(service, method, plan.apply_only_payload["request"], plan.customer_id)
    check(service, method, message, max_daily_budget=config.safety.max_daily_budget, admin=admin)
    client = get_ads_client(config)
    check_recommendations(client, plan.customer_id, message)
    return getattr(client.get_service(service), method), request_type, message


def register(*, admin: bool) -> None:
    """Ajoute la famille de plans et les trois outils au serveur d'AdLoop."""
    from adloop.ads.write import _extract_error_message
    from adloop.runtime import current_config
    from adloop.safety.extensions import register_plan_family
    from adloop.safety.outcomes import PartialApplyError
    from adloop.safety.preview import ChangePlan, store_plan
    from adloop.server import _READONLY, _WRITE, _safe, _tool

    def preflight(config: Any, plan: Any) -> dict:
        call, request_type, message = _prepare(config, plan, admin)
        if "validate_only" not in message.DESCRIPTOR.fields_by_name:
            return {"validated_by_google": False,
                    "warning": "Google cannot validate this method without running it. Only the format and the safety limits were checked."}
        message.validate_only = True
        private = plan.changes["service"] in PRIVATE_SERVICES
        try:
            problem = _problems(call(request=request_type.wrap(message), timeout=WRITE_TIMEOUT))
        except Exception as exc:
            if private:
                raise ApiError(f"Google refused the request: {codes_only(exc)}") from None
            raise
        if problem:
            raise ApiError("Google refused some rows." if private else problem)
        return {"validated_by_google": True}

    def apply(config: Any, plan: Any) -> dict:
        call, request_type, message = _prepare(config, plan, admin)
        if "validate_only" in message.DESCRIPTOR.fields_by_name:
            message.validate_only = False
        private = plan.changes["service"] in PRIVATE_SERVICES
        try:
            response = call(request=request_type.wrap(message), timeout=WRITE_TIMEOUT)
            result = answer(response)
        except Exception as exc:  # noqa: BLE001
            reason = codes_only(exc) if private else _extract_error_message(exc)
            if refused_by_google(exc):  # rien n'a changé, le plan reste utilisable
                raise ApiError(f"Google refused the request: {reason}") from None
            # Réponse perdue : rejouer le plan pourrait doubler le changement.
            raise PartialApplyError(f"No usable answer from Google, the change may have been made: {reason}", unknown=True) from None
        problem = _problems(response)
        if private:  # la réponse répète les données envoyées
            result = {"answered": True}
        if problem:
            result["partial_failure"] = "Google refused part of the request and applied the rest" + ("." if private else f": {problem}")
        return result

    register_plan_family(PREFIX, label="Google Ads", preflight=preflight, apply=apply)

    @_tool(title="Google Ads API reference", annotations=_READONLY, tags={"ads"})
    @_safe
    def google_ads_api_reference(service: str = "", method: str = "", type: str = "") -> dict:
        """Look up the Google Ads API: its services, the fields of a request, or the fields of any type.

        Use it before google_ads_api_read or draft_google_ads_api_call. Without arguments: every
        service and method. With service and method: the fields of the request. With type: the fields
        of a message, e.g. Campaign or ResponsiveDisplayAdInfo; look up nested types one by one.

        Args:
            service: Service name, e.g. "CampaignService".
            method: Method name, e.g. "mutate_campaigns".
            type: Message type name, case-sensitive.
        """
        if type:
            return {"type": type, "fields": describe(find_type(type)), "documentation": f"{DOCS}/{type}"}
        if not service:
            catalog: dict[str, dict[str, list[str]]] = {"read": {}, "draft": {}, "disabled": {}}
            for name, methods in services().items():
                for m, request_type in methods.items():
                    group = "disabled" if refusal(name, m, admin=admin) else "read" if is_read(m, request_type) else "draft"
                    catalog[group].setdefault(name, []).append(m)
            return {"api_version": GOOGLE_ADS_API_VERSION, **catalog,
                    "note": "read: google_ads_api_read. draft: draft_google_ads_api_call. GoogleAdsService.mutate takes several "
                            "resource types in one all-or-nothing request, linked by temporary negative ids "
                            "(customers/123/campaignBudgets/-1). Video campaigns cannot be created through the API: use Demand Gen."}
        if not method:
            by_key = {name.lower(): name for name in services()}
            name = by_key.get(service.lower()) or by_key.get(service.lower() + "service")
            if not name:
                raise ApiError(f"Unknown service {service[:80]!r}.")
            return {"service": name, "methods": list(services()[name]), "documentation": f"{DOCS}/{name}"}
        name, found, request_type = lookup(service, method)
        reason = refusal(name, found, admin=admin)
        operations = {}
        for field in request_type.pb(request_type()).DESCRIPTOR.fields:
            if field.message_type is not None and field.message_type.name.endswith("Operation"):
                operations[field.message_type.name] = {f.name.rstrip("_"): _field(f) for f in field.message_type.fields}
        return {"service": name, "method": found, "tool": "google_ads_api_read" if is_read(found, request_type) else "draft_google_ads_api_call",
                **({"disabled": reason} if reason else {}),
                "request": describe(request_type), **operations,
                "validated_before_apply": "validate_only" in request_type.meta.fields, "documentation": f"{DOCS}/{name}"}

    @_tool(title="Read from the Google Ads API", annotations=_READONLY, tags={"ads"})
    @_safe
    def google_ads_api_read(customer_id: str, service: str, method: str, request: dict[str, Any] | None = None) -> dict:
        """Call a Google Ads API method that changes nothing: reach and keyword forecasts, audience insights,
        benchmarks, invoices, suggestions. For reports and settings, run_gaql is simpler.

        Args:
            customer_id: Google Ads account number (10 digits).
            service: Service name, e.g. "ReachPlanService".
            method: Method name, e.g. "generate_reach_forecast".
            request: Request fields as JSON, without customer_id. Next pages: page_token from next_page_token.
        """
        name, found, request_type = lookup(service, method)
        if (name, found) in ELSEWHERE:
            raise ApiError(ELSEWHERE[name, found])
        if not is_read(found, request_type):
            raise ApiError(f"{name}.{found} can change the account: use draft_google_ads_api_call.")
        _, message = build(name, found, request or {}, customer_id)
        client = get_ads_client(current_config())
        result = answer(getattr(client.get_service(name), found)(request=request_type.wrap(message), timeout=READ_TIMEOUT))
        size = len(json.dumps(result))
        if size > MAX_ANSWER:
            return {"error": f"The answer is too long ({size} characters). Narrow the request, or set page_size if it has one."}
        return {"service": name, "method": found, "response": result}

    @_tool(title="Draft any Google Ads API change", annotations=_WRITE, tags={"ads"})
    @_safe
    def draft_google_ads_api_call(customer_id: str, service: str, method: str, request: dict[str, Any], summary: str) -> dict:
        """Draft a change through any Google Ads API method, for what the dedicated draft_* and update_* tools do
        not cover: Display and App campaigns, applying recommendations, lead forms, customer lists, placements,
        portfolio settings. Prefer the dedicated tool when there is one. Returns a PREVIEW; nothing changes
        until confirm_and_apply. Read google_ads_api_reference first for the exact fields.

        New campaigns must have "status": "PAUSED". Budgets above the maximum set on /setup are refused.
        Amounts ending in _micros are millionths of the account currency.

        Args:
            customer_id: Google Ads account number (10 digits).
            service: Service name, e.g. "GoogleAdsService".
            method: Method name, e.g. "mutate".
            request: Request fields as JSON, without customer_id or validate_only. An update without
                update_mask changes the fields that are present; list a field in update_mask to clear it.
            summary: One or two plain sentences for the user: what will change, on which campaign, with which amounts.
        """
        config = current_config()
        name, found, request_type = lookup(service, method)
        if is_read(found, request_type):
            raise ApiError(f"{name}.{found} changes nothing: use google_ads_api_read.")
        _, message = build(name, found, request, customer_id)
        check(name, found, message, max_daily_budget=config.safety.max_daily_budget, admin=admin)
        validated = "validate_only" in request_type.meta.fields
        clean = json_format.MessageToDict(message, preserving_proto_field_name=True)
        clean.pop("validate_only", None)
        shown = summarize(message) if name in PRIVATE_SERVICES else list(lines(clean))
        if len(shown) > MAX_LINES:
            raise ApiError(f"This request sets {len(shown)} fields, too many to review at once ({MAX_LINES} at most): split it into several drafts.")
        gone = removes(message) + (found.startswith("remove_"))
        warnings = []
        if gone:
            warnings.append(f"{gone} removal(s): this cannot be undone.")
        if not validated:
            warnings.append("Google cannot validate this method before running it.")
        if any(line.partition(" = ")[0].endswith("total_amount_micros") for line in shown):
            warnings.append("Total budget: it can be spent faster than the daily maximum, over the campaign's dates.")
        plan = ChangePlan(
            operation=f"{PREFIX}{_snake(name.removesuffix('Service'))}_{found}", entity_type=name.removesuffix("Service"),
            customer_id=customer_id, changes={"summary": summary[:1000], "service": name, "method": found, "request": shown},
            requires_double_confirm=bool(gone or not validated), apply_only_payload={"request": clean},
        )
        store_plan(plan)
        return {**plan.to_preview(), **({"warnings": warnings} if warnings else {}),
                "check": "Compare the request with the summary before asking the user to approve it."}
