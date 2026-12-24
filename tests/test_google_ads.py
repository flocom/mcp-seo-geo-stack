#!/usr/bin/env python3
"""Tests services/google-ads against a fake Google Ads API (no network, no real account).

    pip install --require-hashes -r services/google-ads/requirements.txt
    python tests/test_google_ads.py

Two linked Google accounts: owner opens 1111111111 directly and, through the manager 9999999999,
2222222222; client opens 3333333333 and also sees 1111111111 through a manager. Every request must go
out with the right sign-in and manager; every change must pass the preview, the dry run and the guards.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVICE = os.path.join(ROOT, "services", "google-ads")
sys.path.insert(0, SERVICE)
DATA = tempfile.mkdtemp()
AUDIT = os.path.join(DATA, "changes.jsonl")
os.environ.update(DATA_DIR=DATA, ADS_AUDIT_LOG=AUDIT, HOME=tempfile.mkdtemp())
for name in ("ADLOOP_TOOLSETS", "ADS_ACCOUNT_ADMIN", "ADS_CHAT_APPROVAL"):
    os.environ.pop(name, None)


def put(name, value):
    path = os.path.join(DATA, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(value, fh)


def signin(who):
    return {"type": "authorized_user", "client_id": "id", "client_secret": "s3cret", "refresh_token": who}


put("google/authorized_user.json", signin("owner"))
put("google/accounts/0123456789ab.json", signin("client"))
put("google_ads.json", {"max_daily_budget": 20.5})
put("accounts.json", {"google": [
    {"label": "owner@example.com", "file": "google/authorized_user.json"},
    {"label": "client@example.com", "file": "google/accounts/0123456789ab.json"},
    {"label": "outside", "file": "../../etc/passwd"}], "bing": []})

import google.ads.googleads.client as ads_client  # noqa: E402
from google.ads.googleads.v25 import services as S  # noqa: E402
from google.api_core.exceptions import Aborted, InvalidArgument, ServiceUnavailable  # noqa: E402

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    passed, failed = passed + bool(cond), failed + (not cond)
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + ("" if cond else f"  -> {str(detail)[:1500]}"))


# --- Fake Google Ads -----------------------------------------------------------------------------

ACCESS = {"owner": ["1111111111", "9999999999"], "client": ["3333333333", "8888888888", "7777777777", "6666666666"]}
STATUS = {"4444444444": "CANCELED", "6666666666": "CLOSED"}  # the others are ENABLED
LINKED = {"9999999999": [("2222222222", "ACTIVE"), ("1212121212", "ACTIVE"), ("1313131313", "ACTIVE"), ("1414141414", "PENDING")]}
BELOW = {  # root: (id, name, manager, level)
    "1111111111": [("1111111111", "Boutique", False, 0)],
    "9999999999": [("9999999999", "Agence", True, 0), ("2222222222", "Client Lyon", False, 1), ("4444444444", "Ancien client", False, 1),
                   ("6666666666", "Aussi fermé", False, 1)],
    "3333333333": [("3333333333", "Hôtel", False, 0)],
    "8888888888": [("8888888888", "Autre MCC", True, 0), ("1111111111", "Boutique", False, 1)],
}
calls = []           # (sign-in, login_customer_id, service, method, request)
failure = []         # raised by the next real mutate
hung = {}            # sign-in: event it waits for
broken = set()       # sign-ins refused by Google
recommendations = {}
lock = threading.Lock()


class FakeService:
    def __init__(self, client, name):
        self._client, self._name = client, name

    def __getattr__(self, method):
        if method.startswith("_"):
            raise AttributeError(method)

        def call(request=None, **kwargs):
            who, login = self._client.who, self._client.login_customer_id
            with lock:
                calls.append((who, login, self._name, method, request if request is not None else kwargs))
            if who in broken:
                raise RuntimeError("invalid_grant: Token has been expired or revoked.")
            handler = globals().get(f"on_{method}")
            return handler(who, login, request, **kwargs) if handler else types.SimpleNamespace()
        return call


class FakeClient(ads_client.GoogleAdsClient):
    def __init__(self, credentials, **config):
        super().__init__(credentials, **{"developer_token": "none", **config})
        self.who = getattr(credentials, "refresh_token", None)  # AdLoop also builds one without credentials, for the enums

    def get_service(self, name, *args, **kwargs):
        return FakeService(self, name)


def on_list_accessible_customers(who, login, request, **_):
    if who in hung:
        hung[who].wait(20)
    return S.ListAccessibleCustomersResponse(resource_names=[f"customers/{c}" for c in ACCESS[who]])


def on_search(who, login, request, customer_id="", query="", **_):
    customer_id, query = customer_id or request.customer_id, query or request.query
    if query.endswith("FROM customer_client"):
        if customer_id in ("7777777777", "6666666666"):
            raise RuntimeError("[authorization_error=CUSTOMER_NOT_ENABLED] closed account")
        return [S.GoogleAdsRow(customer_client={"id": int(i), "descriptive_name": n, "manager": m, "level": level, "currency_code": "EUR",
                                                  "status": STATUS.get(i, "ENABLED")})
                for i, n, m, level in BELOW[customer_id]]
    if "FROM customer_client_link" in query:
        return [S.GoogleAdsRow(customer_client_link={"client_customer": f"customers/{i}", "status": s}) for i, s in LINKED.get(customer_id, [])]
    if query.endswith("FROM customer"):
        if customer_id == "1313131313":
            raise RuntimeError("[authorization_error=CUSTOMER_NOT_ENABLED] closed account")
        return [S.GoogleAdsRow(customer={"id": int(customer_id), "descriptive_name": "Client oublié", "currency_code": "EUR", "status": "ENABLED"})]
    if "FROM recommendation " in query:
        return [S.GoogleAdsRow(recommendation={"resource_name": n, "type_": t}) for n, t in recommendations.items() if n in query]
    if "FROM campaign" in query:
        return [S.GoogleAdsRow(campaign={"id": 5, "name": f"camp-{customer_id}"})]
    return []


def on_mutate(who, login, request, **_):
    if failure and not request.validate_only:
        raise failure[0]
    return S.MutateGoogleAdsResponse() if request.validate_only else S.MutateGoogleAdsResponse(
        mutate_operation_responses=[{"campaign_result": {"resource_name": "customers/2222222222/campaigns/77"}}])


def on_mutate_campaigns(who, login, request, **_):
    return S.MutateCampaignsResponse()


def on_apply_recommendation(who, login, request, **_):
    return S.ApplyRecommendationResponse(results=[{"resource_name": request.operations[0].resource_name}])


def on_generate_reach_forecast(who, login, request, **_):
    return S.GenerateReachForecastResponse()


def on_add_offline_user_data_job_operations(who, login, request, **_):
    return S.AddOfflineUserDataJobOperationsResponse()


def on_upload_user_data(who, login, request, **_):
    if failure:
        raise failure[0]
    return S.UploadUserDataResponse(received_operations_count=1)


def google_failure(status, trigger=""):
    """GoogleAdsException as the library raises it."""
    from google.ads.googleads.errors import GoogleAdsException
    from google.ads.googleads.v25.errors.types.errors import GoogleAdsFailure
    from grpc import StatusCode
    failure = GoogleAdsFailure(errors=[{"error_code": {"request_error": "INVALID_PAGE_TOKEN"}, "message": f"bad value {trigger}", "trigger": {"string_value": trigger}}])
    call_ = types.SimpleNamespace(code=lambda: StatusCode[status], details=lambda: trigger)
    return GoogleAdsException(call_, call_, failure, "request-id")


ads_client.GoogleAdsClient = FakeClient

from ads_server import __main__ as server, accounts, api  # noqa: E402

server.setup()
from fastmcp import Client  # noqa: E402


def campaign(status="PAUSED", micros=10_000_000, **budget):
    return {"mutate_operations": [
        {"campaign_budget_operation": {"create": {"resource_name": "customers/2222222222/campaignBudgets/-1", "name": "b", "amount_micros": micros, **budget}}},
        {"campaign_operation": {"create": {"name": "Display", "status": status, "advertising_channel_type": "DISPLAY",
                                           "campaign_budget": "customers/2222222222/campaignBudgets/-1"}}}]}


def refused(service, method, request, *, admin=False, budget=20.5, customer="2222222222"):
    """Message of the guard that refuses this request, "" if it is accepted."""
    try:
        name, found, _ = api.lookup(service, method)
        api.check(name, found, api.build(name, found, request, customer)[1], max_daily_budget=budget, admin=admin)
        return ""
    except api.ApiError as exc:
        return str(exc)


async def main():
    async with Client(server.mcp) as mcp:
        async def call(tool, **arguments):
            result = await mcp.call_tool(tool, arguments, raise_on_error=False)
            text = result.content[0].text if result.content else ""
            return {"error": text} if result.is_error else json.loads(text)

        async def draft(service, method, request, customer_id="2222222222", summary="Résumé"):
            return await call("draft_google_ads_api_call", customer_id=customer_id, service=service, method=method,
                              request=request, summary=summary)

        print("== Tools")
        names = {t.name for t in await mcp.list_tools()}
        check("AdLoop and generic tools together", {"draft_campaign", "run_gaql", "confirm_and_apply", "list_accounts", "google_ads_api_reference",
                                                    "google_ads_api_read", "draft_google_ads_api_call"} <= names, names)
        check("other platforms and unusable tools hidden", not {n for n in names if any(w in n for w in ("reddit", "linkedin", "microsoft", "gtm"))}
              and not names & {"health_check", "draft_conversion_tracking_setup"}, names)
        check("a hidden tool cannot be called by name", "error" in await call("list_reddit_accounts"))

        print("== Accounts")
        listed = await call("list_accounts")
        by_id = {a["customer_id"]: a for a in listed["accounts"]}
        check("accounts of every sign-in, manager accounts included",
              {i for i, a in by_id.items() if a["status"] == "ENABLED"} == {"1111111111", "1212121212", "2222222222", "3333333333", "8888888888", "9999999999"} and listed["max_daily_budget"] == 20.5, listed)
        check("inactive accounts listed last with their status, no problem reported", "problems" not in listed and listed["total"] == 11
              and {a["customer_id"]: a["status"] for a in listed["accounts"][6:]} == {"4444444444": "CANCELED", "6666666666": "CLOSED", "7777777777": "NOT_ENABLED",
                                                                                        "1313131313": "NOT_ENABLED", "1414141414": "INVITATION_PENDING"}, listed)
        check("a closed account keeps the name its manager knows", by_id["6666666666"]["name"] == "Aussi fermé", by_id["6666666666"])
        calls.clear()
        closed = await call("run_gaql", customer_id="7777777777", query="SELECT campaign.id FROM campaign")
        check("closed account explained, nothing sent", "closed" in closed.get("error", "") and not calls, (closed, calls))
        check("client missing from the hierarchy found through its link", by_id["1212121212"]["name"] == "Client oublié" and by_id["1212121212"]["through_manager"] == "9999999999", by_id["1212121212"])
        check("pending invitation explained", "accept" in (await call("run_gaql", customer_id="1414141414", query="SELECT campaign.id FROM campaign")).get("error", ""))
        lone = accounts.Directory(lambda: accounts.read_logins(DATA)[:1], lambda login: ([a for a in accounts.explore(login, server.client_for)[0] if a.customer_id not in ("1111111111", "1212121212")], []))
        check("closed accounts do not make customer_id required", lone.only().customer_id == "2222222222")
        check("direct access preferred to a manager", by_id["1111111111"]["google_account"] == "owner@example.com"
              and "through_manager" not in by_id["1111111111"], by_id["1111111111"])
        check("manager named for a managed account", by_id["2222222222"].get("through_manager") == "9999999999", by_id["2222222222"])
        check("search", [a["customer_id"] for a in (await call("list_accounts", search="lyon"))["accounts"]] == ["2222222222"])
        check("manifest entry outside /data ignored", [login.label for login in accounts.read_logins(DATA)] == ["owner@example.com", "client@example.com"])

        for customer, expected in (("222-222-2222", ("owner", "9999999999", "2222222222")), ("3333333333", ("client", "3333333333", "3333333333"))):
            calls.clear()
            result = await call("run_gaql", customer_id=customer, query="SELECT campaign.id, campaign.name FROM campaign")
            sent = calls[-1]
            check(f"{customer}: right sign-in, manager and account", (sent[0], sent[1], sent[4]["customer_id"]) == expected
                  and f"camp-{expected[2]}" in json.dumps(result), (sent, result))
        calls.clear()
        check("unknown account refused before any request", "No linked Google account" in (await call("run_gaql", customer_id="5555555555", query="SELECT campaign.id FROM campaign"))["error"]
              and not [c for c in calls if c[3] == "search" and "FROM campaign" in str(c[4]) and "customer_client" not in str(c[4])], calls)
        check("customer_id required when several accounts", "customer_id is required" in (await call("run_gaql", query="SELECT campaign.id FROM campaign"))["error"])
        check("malformed customer_id refused", "10-digit" in (await call("run_gaql", customer_id="1' OR 1", query="SELECT campaign.id FROM campaign"))["error"])
        many = await asyncio.gather(*(call("run_gaql", customer_id=c, query="SELECT campaign.name FROM campaign") for c in ["2222222222", "3333333333"] * 20))
        check("40 concurrent calls: no mix between accounts", all(f"camp-{c}" in json.dumps(r) for c, r in zip(["2222222222", "3333333333"] * 20, many)), many[:2])

        print("== Generic change: preview, dry run, apply")
        calls.clear()
        plan = await draft("GoogleAdsService", "mutate", campaign())
        check("preview with a plan, nothing sent", plan.get("status") == "PENDING_CONFIRMATION" and not calls, (plan, calls))
        early = await call("confirm_and_apply", plan_id=plan["plan_id"], dry_run=False)
        check("apply refused before the dry run", early.get("status") == "DRY_RUN_REQUIRED" and not [c for c in calls if c[3] == "mutate"], early)
        dry = await call("confirm_and_apply", plan_id=plan["plan_id"], dry_run=True)
        sent = [c for c in calls if c[3] == "mutate"]
        check("dry run validated by Google", dry.get("status") == "DRY_RUN_SUCCESS" and len(sent) == 1 and sent[0][4].validate_only is True, dry)
        done = await call("confirm_and_apply", plan_id=plan["plan_id"], dry_run=False)
        sent = [c for c in calls if c[3] == "mutate"]
        check("applied once, on the right account", done.get("status") == "APPLIED" and len(sent) == 2 and sent[1][4].validate_only is False
              and sent[1][:2] == ("owner", "9999999999") and sent[1][4].customer_id == "2222222222" and "campaigns/77" in json.dumps(done), (done, sent))
        again = await call("confirm_and_apply", plan_id=plan["plan_id"], dry_run=False)
        check("a plan applies only once", "error" in again and len([c for c in calls if c[3] == "mutate"]) == 2, again)
        with open(AUDIT, encoding="utf-8") as fh:
            log = [json.loads(line) for line in fh]
        check("dry run and apply in the change log", [e["result"] for e in log if e["operation"].startswith("api_")] == ["refused_two_phase", "dry_run_success", "success"], log)

        for error, status, kept in ((ServiceUnavailable("connection lost"), "UNKNOWN_OUTCOME", False), (Aborted("?"), "UNKNOWN_OUTCOME", False),
                                    (google_failure("DEADLINE_EXCEEDED"), "UNKNOWN_OUTCOME", False), (google_failure("INVALID_ARGUMENT"), None, True), (InvalidArgument("refused"), None, True)):
            plan = await draft("GoogleAdsService", "mutate", campaign())
            await call("confirm_and_apply", plan_id=plan["plan_id"])
            failure[:] = [error]
            lost = await call("confirm_and_apply", plan_id=plan["plan_id"], dry_run=False)
            failure.clear()
            retry = await call("confirm_and_apply", plan_id=plan["plan_id"], dry_run=False)
            check(f"{type(error).__name__}: the plan {'can' if kept else 'cannot'} be applied again",
                  lost.get("status") == status and "error" in lost and (retry.get("status") == "APPLIED") is kept, (lost, retry))

        up = await draft("campaign", "mutateCampaigns", {"operations": [{"update": {
            "resourceName": "customers/2222222222/campaigns/7", "name": "X", "networkSettings": {"targetSearchNetwork": True}}}]})
        check("update mask filled from the fields present, target shown in full", {
            'operations[0].update_mask = "networkSettings.targetSearchNetwork,name"', 'operations[0].update.name = "X"',
            'operations[0].update.resource_name = "customers/2222222222/campaigns/7"'} <= set(up["changes"]["request"]), up)
        long = await draft("CampaignService", "mutate_campaigns", {"operations": [{"update": {
            "resource_name": "customers/2222222222/campaigns/666", "tracking_url_template": "https://x/" + "a" * 900 + "\u202e", "status": "ENABLED"}}]})
        from adloop.safety.card_view import card_view
        from adloop.safety.preview import get_plan
        shown = json.dumps(card_view(get_plan(long["plan_id"]).changes, operation="api_x"))
        check("the card shows the target, every field and no invisible character", "campaigns/666" in shown and "ENABLED" in shown and shown.count("a" * 350) == 2
              and "u202e" in shown and all(len(line) < 500 for line in long["changes"]["request"]), long)
        many_rows = await draft("CampaignCriterionService", "mutate_campaign_criteria", {"operations": [
            {"create": {"campaign": "customers/2222222222/campaigns/1", "keyword": {"text": f"k{i}", "match_type": "EXACT"}}} for i in range(120)]})
        check("a request too long to review is refused", "split it" in many_rows.get("error", ""), many_rows)

        print("== Methods that Google cannot validate, personal data")
        name = "customers/2222222222/recommendations/abc"
        recommendations.update({name: "KEYWORD", name + "b": "CAMPAIGN_BUDGET", name + "t": "SET_TARGET_CPA", name + "p": "PERFORMANCE_MAX_OPT_IN"})
        other = await draft("RecommendationService", "apply_recommendation", {"operations": [{"resource_name": name + "b", "set_target_cpa": {"campaign_budget_amount_micros": 1}}]})
        dry = await call("confirm_and_apply", plan_id=other["plan_id"])
        check("a budget given in the wrong parameter does not count", dry["status"] == "DRY_RUN_FAILED" and "budget amount" in dry["error"], dry)
        rec = await draft("RecommendationService", "apply_recommendation", {"operations": [{"resource_name": name}]})
        check("double confirmation and warning", rec["requires_double_confirm"] is True and "cannot validate" in rec["warnings"][0], rec)
        dry = await call("confirm_and_apply", plan_id=rec["plan_id"])
        check("its dry run sends nothing", dry["status"] == "DRY_RUN_SUCCESS" and dry["checks"]["validated_by_google"] is False
              and not [c for c in calls if c[3] == "apply_recommendation"], dry)
        check("then applies", (await call("confirm_and_apply", plan_id=rec["plan_id"], dry_run=False)).get("status") == "APPLIED")
        for suffix, words in (("b", "budget amount"), ("t", "budget amount"), ("p", "creates or replaces")):
            rec = await draft("RecommendationService", "apply_recommendation", {"operations": [{"resource_name": name + suffix}]})
            dry = await call("confirm_and_apply", plan_id=rec["plan_id"])
            check(f"budget recommendation without an amount refused ({recommendations[name + suffix]})",
                  dry["status"] == "DRY_RUN_FAILED" and words in dry["error"], dry)
        users = await draft("UserDataService", "upload_user_data", {"customer_match_user_list_metadata": {"user_list": "customers/2222222222/userLists/1"},
                                                                    "operations": [{"create": {"user_identifiers": [{"hashed_email": "SECRETHASH"}]}}]})
        await call("confirm_and_apply", plan_id=users["plan_id"])
        done = await call("confirm_and_apply", plan_id=users["plan_id"], dry_run=False)
        with open(AUDIT, encoding="utf-8") as fh:
            log = fh.read()
        check("customer list sent, absent from the preview and the log", done.get("status") == "APPLIED" and "SECRETHASH" in str(calls[-1][4])
              and "SECRETHASH" not in json.dumps([users, done]) + log, (users, done))

        check("its preview gives the target list and the number of people", {"operations.create.user_identifiers.hashed_email: 1 value(s), not shown",
              "customer_match_user_list_metadata.user_list: customers/2222222222/userLists/1"} <= set(users["changes"]["request"]), users)
        users = await draft("UserDataService", "upload_user_data", {"operations": [{"create": {"user_identifiers": [{"hashed_email": "h"}]}}]})
        await call("confirm_and_apply", plan_id=users["plan_id"])
        failure[:] = [google_failure("INVALID_ARGUMENT", "jane@example.com")]
        bad = await call("confirm_and_apply", plan_id=users["plan_id"], dry_run=False)
        failure.clear()
        with open(AUDIT, encoding="utf-8") as fh:
            log = fh.read()
        check("Google's error on personal data: codes only", "INVALID_PAGE_TOKEN" in bad["error"] and "jane@" not in json.dumps(bad) + log, bad)
        wipe = await draft("OfflineUserDataJobService", "add_offline_user_data_job_operations", {
            "resource_name": "customers/2222222222/offlineUserDataJobs/1", "operations": [{"remove_all": True}]}, summary="Add one customer")
        check("emptying a list is shown and needs a double confirmation", wipe["requires_double_confirm"] is True and "removal" in wipe["warnings"][0]
              and "operations.remove_all: True" in wipe["changes"]["request"], wipe)

        print("== Guards")
        check("budget above the maximum refused at the draft", "above the maximum of 20.50" in (await draft("GoogleAdsService", "mutate", campaign(micros=20_500_001)))["error"])
        check("AdLoop's own tools share the maximum", "20.5" in json.dumps(await call("draft_campaign", customer_id="2222222222", campaign_name="c", daily_budget=21,
              bidding_strategy="MAXIMIZE_CONVERSIONS", geo_target_ids=["2250"], ad_group_name="g", keywords=[])))
        check("file paths refused", "error" in await call("draft_image_assets", customer_id="2222222222", campaign_id="1", image_paths=[DATA + "/google/authorized_user.json"]))
        check("read tool refuses a change", "draft_google_ads_api_call" in (await call("google_ads_api_read", customer_id="2222222222", service="CampaignService",
              method="mutate_campaigns", request={}))["error"])
        read = await call("google_ads_api_read", customer_id="2222222222", service="ReachPlanService", method="generate_reach_forecast", request={"currency_code": "EUR"})
        check("read call", read.get("method") == "generate_reach_forecast", read)

        print("== Approval cards")
        flag = {server.CARDS_META: True}
        arguments = {"customer_id": "2222222222", "service": "GoogleAdsService", "method": "mutate", "request": campaign(), "summary": "Résumé"}
        shown = await mcp.call_tool("draft_google_ads_api_call", arguments, meta=flag)
        card = next((v for v in (shown.meta or {}).values() if isinstance(v, dict) and "code" in v), {})
        check("the card gets its code, the model does not", len(card.get("code", "")) == 32 and card["code"] not in shown.content[0].text, shown)
        step = lambda tool, **kw: mcp.call_tool(tool, {"plan_id": card["plan_id"], **kw}, meta=flag)  # noqa: E731
        applied = lambda: len([c for c in calls if c[3] == "mutate" and not c[4].validate_only])  # noqa: E731
        before = applied()
        check("dry run allowed from the chat", "DRY_RUN_SUCCESS" in (await step("confirm_and_apply")).content[0].text)
        check("apply from the chat refused", "APPROVE_ON_CARD" in (await step("confirm_and_apply", dry_run=False)).content[0].text and applied() == before)
        check("apply with a wrong code refused", "error" in (await step("approve_change", code="0" * 32, action="apply")).content[0].text and applied() == before)
        done = await step("approve_change", code=card["code"], action="apply")
        check("the click applies, on the right account", "APPLIED" in done.content[0].text and applied() == before + 1 and calls[-1][1] == "9999999999", (done, calls[-1]))

        print("== Broken sign-in")
        broken.add("client")
        fresh = accounts.Directory(lambda: accounts.read_logins(DATA), lambda login: accounts.explore(login, server.client_for), max_age=0)
        found, problems = fresh.listing()
        check("the other sign-in still works", {a.customer_id for a in found} == {"1111111111", "2222222222", "9999999999", "4444444444", "6666666666", "1212121212", "1313131313", "1414141414"}, found)
        check("the problem names the account and /setup", problems and problems[0]["google_account"] == "client@example.com" and "/setup" in problems[0]["error"], problems)
        broken.clear()
        fresh.listing()
        broken.add("client")
        check("known accounts kept during an outage", "3333333333" in {a.customer_id for a in fresh.listing()[0]})
        broken.clear()
        reads = []
        repaired = accounts.Directory(lambda: accounts.read_logins(DATA)[:1], lambda login: (reads.append(1), ([], ["down"] if len(reads) == 1 else []))[1], min_interval=0.2)
        early = [repaired.listing()[1], repaired.listing()[1]]
        check("a problem is not read again at once", all(early) and len(reads) == 1, (early, reads))
        time.sleep(0.25)
        check("a problem fixed since is seen without waiting 15 minutes", not repaired.listing()[1] and len(reads) == 2, reads)
        repaired.listing()
        check("without a problem the list is kept", len(reads) == 2, reads)
        hung["client"] = threading.Event()
        slow = threading.Thread(target=fresh.listing)
        slow.start()
        time.sleep(0.2)
        start = time.monotonic()
        known = fresh.find("2222222222").customer_id == "2222222222" and time.monotonic() - start < 1
        hung.pop("client").set()
        slow.join()
        check("a sign-in that does not answer blocks nobody", known)
        from adloop.safety import audit
        healthy = audit.get_audit_sink()
        audit.set_audit_sink(server.AuditLog("/dev/full"))
        plan = await draft("GoogleAdsService", "mutate", campaign())
        dry, before = await call("confirm_and_apply", plan_id=plan["plan_id"]), applied()
        late = await call("confirm_and_apply", plan_id=plan["plan_id"], dry_run=False)
        check("no change without a change log", "error" in dry and applied() == before and late.get("status") != "APPLIED", (dry, late))
        audit.set_audit_sink(healthy)
        check("Analytics tools get a sign-in", "customer_id is required" not in json.dumps(await call("validate_tracking", expected_events=["purchase"], property_id="1")))

    print("== Guards, case by case")
    check("accepted: paused campaign within the maximum", refused("GoogleAdsService", "mutate", campaign(micros=20_500_000)) == "", refused("GoogleAdsService", "mutate", campaign()))
    check("refused: campaign created enabled", "PAUSED" in refused("GoogleAdsService", "mutate", campaign("ENABLED")))
    check("refused: campaign created without a status", "PAUSED" in refused("CampaignService", "mutate_campaigns", {"operations": [{"create": {"name": "x"}}]}))
    check("refused: total budget over 30 days of the maximum", "Total budget" in refused("GoogleAdsService", "mutate", campaign(total_amount_micros=616_000_000)))
    dated = lambda days: {"mutate_operations": [*campaign(total_amount_micros=100_000_000)["mutate_operations"][:1], {"campaign_operation": {"create": {  # noqa: E731
        "name": "x", "status": "PAUSED", "start_date_time": "2027-01-01 00:00:00", "end_date_time": f"2027-01-{days:02} 23:59:59"}}}]}
    check("total budget compared with the campaign's own dates", "over 2 days" in refused("GoogleAdsService", "mutate", dated(2)) and not refused("GoogleAdsService", "mutate", dated(9)))
    check("refused: negative budget", "positive" in refused("GoogleAdsService", "mutate", campaign(micros=-1)))
    for value in (" customers/3333333333/campaigns/1", "//googleads.googleapis.com/customers/3333333333/campaigns/1", "customers/3333333333/campaigns/1"):
        check(f"refused: nested resource of another account ({value[:14]!r})", "another account" in refused("BatchJobService", "add_batch_job_operations", {
            "resource_name": "customers/2222222222/batchJobs/1", "mutate_operations": [{"campaign_operation": {"update": {"resource_name": value, "name": "x"}}}]}))
    check("refused: budget raised by an update", "above" in refused("CampaignBudgetService", "mutate_campaign_budgets", {"operations": [
        {"update": {"resource_name": "customers/2222222222/campaignBudgets/1", "amount_micros": "99000000"}}]}))
    check("refused: budget inside a batch job", "above" in refused("BatchJobService", "add_batch_job_operations", {
        "resource_name": "customers/2222222222/batchJobs/1", "mutate_operations": campaign(micros=99_000_000)["mutate_operations"]}))
    for params in ({"campaign_budget": {"new_budget_amount_micros": 99_000_000}}, {"set_target_cpa": {"target_cpa_micros": 1, "campaign_budget_amount_micros": 99_000_000}},
                   {"move_unused_budget": {"budget_micros_to_move": 1}}):
        check(f"refused: recommendation {next(iter(params))}", "budget" in refused("RecommendationService", "apply_recommendation", {
            "operations": [{"resource_name": "customers/2222222222/recommendations/a", **params}]}).lower())
    for operation in ({"create": {"type": "KEYWORD"}}, {"create": {"type": "KEYWORD", "status": "ENABLED"}},
                      {"update": {"resource_name": "customers/2222222222/recommendationSubscriptions/KEYWORD", "status": "ENABLED"}}):
        check(f"refused: automatic recommendations {json.dumps(operation)[:40]}", "Automatic" in refused("RecommendationSubscriptionService", "mutate_recommendation_subscription", {"operations": [operation]}))
    for service, method in (("CustomerUserAccessService", "mutate_customer_user_access"), ("BillingSetupService", "mutate_billing_setup"),
                            ("CustomerManagerLinkService", "mutate_customer_manager_link"), ("CustomerService", "create_customer_client")):
        check(f"refused unless ADS_ACCOUNT_ADMIN: {service}.{method}", "ADS_ACCOUNT_ADMIN" in refused(service, method, {}) and not refused(service, method, {}, admin=True))
    check("refused: another account in customer_id", "differs" in refused("CampaignService", "mutate_campaigns", {"customer_id": "3333333333"}))
    check("refused: resource of another account", "another account" in refused("ExperimentService", "end_experiment", {"experiment": "customers/3333333333/experiments/1"}))
    check("refused: unknown field", "Invalid request" in refused("CampaignService", "mutate_campaigns", {"operation": []}))
    check("removals counted", api.removes(api.build("GoogleAdsService", "mutate", {"mutate_operations": [
        {"campaign_operation": {"remove": "customers/2222222222/campaigns/1"}}, {"label_operation": {"create": {"name": "x"}}}]}, "2222222222")[1]) == 1)
    check("every write method is known to be a draft", all(api.is_read(m, t) or not m.startswith(api.READS) or "validate_only" in t.meta.fields
                                                           for ms in api.services().values() for m, t in ms.items()))
    mask = api.build("CampaignService", "mutate_campaigns", {"operations": [{"update": {"resource_name": "customers/2222222222/campaigns/1"},
                     "update_mask": ["campaign_budget", "network_settings.target_search_network"]}]}, "2222222222")[1].operations[0].update_mask
    check("update mask accepted as a list", list(mask.paths) == ["campaign_budget", "network_settings.target_search_network"], mask)
    typed = api.build("ConversionActionService", "mutate_conversion_actions", {"operations": [{"update": {
        "resource_name": "customers/2222222222/conversionActions/1", "type": "WEBPAGE"}}]}, "2222222222")[1].operations[0]
    check("field named type (type_ in the library)", list(typed.update_mask.paths) == ["type"], typed)


def stdio(*messages):
    """Real process, as the mux starts it; returns the answers by id."""
    init = {"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    process = subprocess.Popen([sys.executable, "-m", "ads_server"], cwd=DATA, env={**os.environ, "PYTHONPATH": SERVICE},
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    answers = {}
    try:
        for message in (init, {"method": "notifications/initialized"}, *messages):
            process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            process.stdin.flush()
            while "id" in message and message["id"] not in answers:
                answer = json.loads(process.stdout.readline())
                answers[answer.get("id")] = answer.get("result", answer)
    finally:
        process.kill()
        process.wait()
    return answers


def cards_over_stdio():
    print("== Approval cards, real process")
    flag = {"_meta": {server.CARDS_META: True}}
    reference = {"service": "CampaignService"}
    answers = stdio({"id": 1, "method": "tools/list", "params": {}}, {"id": 2, "method": "tools/list", "params": flag},
                    {"id": 3, "method": "tools/call", "params": {"name": "google_ads_api_reference", "arguments": reference, **flag}},
                    {"id": 4, "method": "resources/list", "params": flag})
    names = [{t["name"] for t in answers[i].get("tools", [])} for i in (1, 2)]
    check("card tools offered only to clients that show cards", "approve_change" not in names[0] and "approve_change" in names[1] and len(names[0]) > 100, [len(n) for n in names])
    check("instructions mention this server", "/setup page" in answers[0].get("instructions", ""), answers[0])
    check("tool call with the flag", "mutate_campaigns" in json.dumps(answers[3]), answers[3])
    check("card page served", any(str(r["uri"]).startswith("ui://") for r in answers[4].get("resources", [])), answers[4])


asyncio.run(main())
cards_over_stdio()
print(f"\n{passed}/{passed + failed}")
sys.exit(1 if failed else 0)
