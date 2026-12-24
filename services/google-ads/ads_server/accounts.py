"""Comptes Google Ads accessibles avec les connexions Google faites sur /setup.

Une connexion Google peut ouvrir plusieurs comptes Google Ads : directement, ou à travers un compte
administrateur (MCC), dont l'identifiant doit alors accompagner chaque requête (login_customer_id).
Directory lit une fois cette arborescence et répond, pour un compte Google Ads, avec quelle
connexion et quel compte administrateur l'appeler.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable

HIERARCHY = (
    "SELECT customer_client.id, customer_client.descriptive_name, customer_client.currency_code, "
    "customer_client.time_zone, customer_client.manager, customer_client.test_account, customer_client.level, "
    "customer_client.status FROM customer_client"
)
# Un client rattaché à un MCC peut manquer dans customer_client.
LINKS = ("SELECT customer_client_link.client_customer, customer_client_link.status FROM customer_client_link "
         "WHERE customer_client_link.status IN ('ACTIVE', 'PENDING')")
CUSTOMER = ("SELECT customer.id, customer.descriptive_name, customer.currency_code, customer.time_zone, "
            "customer.manager, customer.test_account, customer.status FROM customer")
NOT_ENABLED = "NOT_ENABLED"  # Google refuse toute lecture : compte fermé, annulé, ou jamais terminé
PENDING = "INVITATION_PENDING"  # le client n'a pas encore accepté la demande du MCC
NO_ACCESS = (NOT_ENABLED, PENDING)
TIMEOUT = 20  # secondes, par requête de lecture des comptes
SETUP_HINT = "Open the /setup page of this server, Google Ads section, and reconnect the account with every box ticked."


class AccountError(Exception):
    """Compte introuvable ou inutilisable : le message est destiné au client MCP."""


@dataclass(frozen=True)
class Login:
    """Une connexion Google : libellé (adresse) et fichier « authorized_user »."""

    label: str
    path: str


@dataclass(frozen=True)
class AdsAccount:
    customer_id: str
    login: Login
    login_customer_id: str  # compte par lequel passer : lui-même en accès direct, sinon l'administrateur
    name: str = ""
    currency: str = ""
    time_zone: str = ""
    manager: bool = False
    test: bool = False
    level: int = 0
    status: str = "ENABLED"  # ou CANCELED, SUSPENDED, CLOSED (Google), NOT_ENABLED et PENDING (ci-dessus)

    def public(self) -> dict[str, Any]:
        shown = {"customer_id": self.customer_id, "name": self.name, "currency": self.currency,
                 "time_zone": self.time_zone, "manager": self.manager, "google_account": self.login.label, "status": self.status}
        if self.login_customer_id != self.customer_id:
            shown["through_manager"] = self.login_customer_id
        if self.test:
            shown["test_account"] = True
        return shown


def normalize(customer_id: object) -> str:
    """« 123-456-7890 », 1234567890 ou « customers/1234567890 » -> « 1234567890 » ; lève AccountError."""
    text = str(customer_id).strip().removeprefix("customers/").replace("-", "").replace(" ", "")
    if not re.fullmatch(r"[0-9]{10}", text):
        raise AccountError("customer_id must be a 10-digit Google Ads account number, e.g. 123-456-7890.")
    return text


def read_logins(data_dir: str) -> list[Login]:
    """Connexions présentes, dans l'ordre du manifeste écrit par /setup ; à défaut, la principale."""
    root = os.path.realpath(data_dir)
    try:
        with open(os.path.join(root, "accounts.json"), encoding="utf-8") as fh:
            entries = json.load(fh).get("google") or []
    except (FileNotFoundError, ValueError, AttributeError):
        entries = []
    entries = entries or [{"label": "primary Google account", "file": "google/authorized_user.json"}]
    logins = []
    for entry in entries:
        path = os.path.realpath(os.path.join(root, str(entry.get("file") or "")))
        if path.startswith(root + os.sep) and os.path.isfile(path) and os.path.getsize(path):
            logins.append(Login(str(entry.get("label") or "Google account"), path))
    return logins


class Directory:
    """explore(login) rend (comptes, erreurs) d'une connexion ; appelé au plus une fois par min_interval."""

    def __init__(self, logins: Callable[[], list[Login]],
                 explore: Callable[[Login], tuple[list[AdsAccount], list[str]]],
                 *, max_age: float = 900, min_interval: float = 60) -> None:
        self._logins, self._explore = logins, explore
        self._max_age, self._min_interval = max_age, min_interval
        self._lock = threading.Lock()
        self._accounts: dict[str, AdsAccount] = {}
        self._errors: list[dict[str, str]] = []
        self._read_at = 0.0

    def _refresh(self, older_than: float) -> None:
        """Relit tout si la dernière lecture a plus de older_than secondes. Pendant ce temps, les autres appels
        utilisent la liste précédente ; ils n'attendent que s'il n'y en a pas."""
        if not self._lock.acquire(blocking=not self._accounts):
            return
        try:
            if self._read_at and time.monotonic() - self._read_at < older_than:
                return
            logins = self._logins()
            with ThreadPoolExecutor(max_workers=max(1, min(8, len(logins)))) as pool:
                answers = list(pool.map(self._try, logins))
            accounts: dict[str, AdsAccount] = {}
            errors = []
            for login, (found, problems) in zip(logins, answers):
                errors += [{"google_account": login.label, "error": problem} for problem in problems]
                for account in found:
                    known = accounts.get(account.customer_id)
                    # Un accès qui fonctionne, puis le plus direct ; à égalité, la première connexion.
                    if known is None or (account.status in NO_ACCESS, account.level) < (known.status in NO_ACCESS, known.level):
                        accounts[account.customer_id] = account
            if errors:  # une lecture ratée ne fait pas oublier les comptes déjà connus de cette connexion
                failed, present = {e["google_account"] for e in errors}, {login.label for login in logins}
                for account in self._accounts.values():
                    if account.login.label in failed & present:
                        accounts.setdefault(account.customer_id, account)
            self._accounts, self._errors, self._read_at = accounts, errors, time.monotonic()
        finally:
            self._lock.release()

    def _try(self, login: Login) -> tuple[list[AdsAccount], list[str]]:
        try:
            return self._explore(login)
        except Exception as exc:  # noqa: BLE001 - une connexion en panne ne bloque pas les autres
            return [], [explain(exc)]

    def listing(self) -> tuple[list[AdsAccount], list[dict[str, str]]]:
        self._refresh(self._max_age)
        if self._errors:
            self._refresh(self._min_interval)  # réparé depuis chez Google ou sur /setup ?
        return sorted(self._accounts.values(), key=lambda a: (a.status != "ENABLED", a.name.lower(), a.customer_id)), list(self._errors)

    def find(self, customer_id: object) -> AdsAccount:
        wanted = normalize(customer_id)
        self._refresh(self._max_age)
        if wanted not in self._accounts:
            self._refresh(self._min_interval)  # compte ajouté depuis
        account = self._accounts.get(wanted)
        if account and account.status == NOT_ENABLED:
            raise AccountError(f"The Google Ads account {wanted} is closed, canceled or was never finished: Google refuses any access to it. "
                               f"Its owner ({account.login.label}) can check it at https://ads.google.com.")
        if account and account.status == PENDING:
            raise AccountError(f"The Google Ads account {wanted} has not accepted the link request of the manager account "
                               f"{account.login_customer_id} yet. Its owner must accept it at https://ads.google.com.")
        if account:
            return account
        problems = "".join(f" {e['google_account']}: {e['error']}" for e in self._errors)
        raise AccountError(f"No linked Google account can reach the Google Ads account {wanted}. "
                           f"Call list_accounts to see the ones that are available.{problems}")

    def only(self) -> AdsAccount:
        """Le compte à utiliser quand l'appel n'en nomme aucun : seulement s'il n'y a pas de doute."""
        accounts, errors = self.listing()
        usable = [a for a in accounts if not a.manager and a.status == "ENABLED"]
        if len(usable) == 1:
            return usable[0]
        if not usable:
            problems = "".join(f" {e['google_account']}: {e['error']}" for e in errors)
            raise AccountError(f"No Google Ads account is available.{problems or ' ' + SETUP_HINT}")
        raise AccountError(f"customer_id is required: {len(usable)} Google Ads accounts are linked. "
                           "Call list_accounts, then pass the customer_id of the right one.")


def explain(exc: Exception) -> str:
    """Message court pour les refus courants de Google, sinon celui de Google."""
    from adloop.ads.write import _extract_error_message

    text = _extract_error_message(exc)
    lower = text.lower()
    if "insufficient authentication scopes" in lower or "access_token_scope_insufficient" in lower:
        return f"the Google Ads permission was not granted. {SETUP_HINT}"
    if "invalid_grant" in lower:
        return f"the Google sign-in has expired or was revoked. {SETUP_HINT}"
    if "invalid_client" in lower or "deleted_client" in lower:
        return "the OAuth client saved on /setup no longer exists at Google, or its secret changed. Save it again on the /setup page."
    if "not_approved" in lower or "only approved for use with test accounts" in lower:
        return ("the Google Cloud project only has Test access to the Google Ads API. Apply for Explorer or Basic access: "
                "https://console.cloud.google.com/google/ads-apis/overview")
    if "service_disabled" in lower or "has not been used in project" in lower:
        return ("the Google Ads API is not enabled in the Google Cloud project: "
                "https://console.cloud.google.com/apis/library/googleads.googleapis.com")
    if "not_ads_user" in lower:
        return "this Google account has no Google Ads account."
    return text[:500]


def explore(login: Login, client_for: Callable[[Login, str], Any]) -> tuple[list[AdsAccount], list[str]]:
    """Tous les comptes d'une connexion, même fermés : ceux ouverts directement, et ce qu'administrent les MCC."""
    from google.ads.googleads.v25.enums.types.customer_status import CustomerStatusEnum
    from google.ads.googleads.v25.enums.types.manager_link_status import ManagerLinkStatusEnum

    names = client_for(login, "").get_service("CustomerService").list_accessible_customers(timeout=TIMEOUT).resource_names
    roots = [name.split("/", 1)[1] for name in names]

    def search(root: str, customer_id: str, query: str) -> list[Any]:
        return list(client_for(login, root).get_service("GoogleAdsService").search(customer_id=customer_id, query=query, timeout=TIMEOUT))

    def account(root: str, c: Any, level: int) -> AdsAccount:
        return AdsAccount(str(c.id), login, root, c.descriptive_name, c.currency_code, c.time_zone, bool(c.manager),
                          bool(c.test_account), level, CustomerStatusEnum.CustomerStatus(c.status).name)

    def linked(root: str, customer_id: str) -> tuple[list[AdsAccount], list[str]]:
        """Un client rattaché que la hiérarchie ne donne pas : lu directement."""
        try:
            return [account(root, row.customer, 1) for row in search(root, customer_id, CUSTOMER)], []
        except Exception as exc:  # noqa: BLE001
            reason = explain(exc)
            if "CUSTOMER_NOT_ENABLED" in reason:
                return [AdsAccount(customer_id, login, root, level=1, status=NOT_ENABLED)], []
            return [], [f"account {customer_id}: {reason}"]

    def below(root: str) -> tuple[list[AdsAccount], list[str]]:
        try:
            clients = [row.customer_client for row in search(root, root, HIERARCHY)]
        except Exception as exc:  # noqa: BLE001
            reason = explain(exc)
            if "CUSTOMER_NOT_ENABLED" in reason:
                return [AdsAccount(root, login, root, status=NOT_ENABLED)], []
            return [], [f"account {root}: {reason}"]
        found, problems = [account(root, c, int(c.level)) for c in clients], []
        if any(a.manager and a.customer_id == root for a in found):
            try:
                links = [row.customer_client_link for row in search(root, root, LINKS)]
            except Exception as exc:  # noqa: BLE001
                return found, [f"clients of the manager account {root}: {explain(exc)}"]
            known = {a.customer_id for a in found}
            for link in links:
                client = link.client_customer.rsplit("/", 1)[-1]
                if client in known:
                    continue
                known.add(client)
                if ManagerLinkStatusEnum.ManagerLinkStatus(link.status).name == "PENDING":
                    found.append(AdsAccount(client, login, root, level=1, status=PENDING))
                else:
                    more, trouble = linked(root, client)
                    found, problems = found + more, problems + trouble
        return found, problems

    if not roots:
        return [], ["this Google account has no Google Ads account."]
    with ThreadPoolExecutor(max_workers=min(8, len(roots))) as pool:
        answers = list(pool.map(below, roots))
    return [a for found, _ in answers for a in found], [problem for _, problems in answers for problem in problems]
