"""The VEX Pay side of the ERPNext app, with no Frappe import.

Everything that decides something comes from the shared Python core (``core/vexpay_core.py``,
copied from ``packages/vexpay/plugin-python-core``): status ranking, what to report, webhook
order, signatures, references, retries and cancels. This module only adapts ERPNext's shapes to
it (Payment Request -> checkout session, checkout session -> observation) and runs a decision
through effects the Frappe layer (``erp.py``) provides. Tests run it without a bench.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Protocol
from urllib.parse import urlparse

from vexpay_erpnext import __version__
from vexpay_erpnext.core import vexpay_core as core

PLUGIN = "vexpay-erpnext"
PREFIX = "erpn_"
GATEWAY = "VEX Pay"
CURRENCIES = ("USD", "VES")
# Checkout sessions are created for this long; one is reused until two minutes before it ends.
SESSION_MINUTES = 60
SESSION_REUSE_MARGIN = timedelta(minutes=2)
# D4: the sweep re-reads attempts quiet for 10 minutes, 50 per run.
STALE_AFTER = timedelta(minutes=10)
SWEEP_BATCH = 50
WEBHOOK_PATH = "/api/method/vexpay_erpnext.api.webhook"
WEBHOOK_EVENTS = ["payment.pending", "payment.completed", "payment.failed", "payment.canceled", "payment.reversed"]
KEY_CHECK_SESSION = "cs_vexpay_erpnext_key_check"


class VexPayError(Exception):
    """A problem to show the user. ``template`` is the translatable English text (the Frappe layer
    passes it through ``_()``), ``args`` fill its ``{0}``, ``{1}``."""

    def __init__(self, template: str, *args: Any):
        super().__init__(template.format(*args))
        self.template = template
        self.args_ = args


# --- ERPNext -> VEX Pay ------------------------------------------------------------------------


def check_currency(currency: Optional[str]) -> str:
    code = (currency or "").strip().upper()
    if code not in CURRENCIES:
        raise VexPayError("Currency {0} is not supported by VEX Pay. Use USD or VES.", currency or "-")
    return code


def site_hash(site: str, install_secret: Optional[str] = None) -> str:
    """Eight hex characters of the site name and this install's secret: two sites on one VEX Pay
    account never share a reference, and neither does a site reinstalled under the same name, whose
    Payment Request numbers start again (VEX Pay would refuse the repeated Idempotency-Key with a 409)."""
    seed = site if not install_secret else f"{site}\n{install_secret}"
    return hashlib.sha256(seed.encode()).hexdigest()[:8]


def attempt_id(site: str, payment_request: str, attempt: int = 1, install_secret: Optional[str] = None) -> str:
    return f"{site_hash(site, install_secret)}_{payment_request}" + (f"-{attempt}" if attempt > 1 else "")


def reference_for(site: str, payment_request: str, attempt: int = 1, install_secret: Optional[str] = None) -> str:
    """D3: ``erpn_<site hash>_<Payment Request name>[-<attempt>]``, built by the core: at most 64
    characters and never truncated, so a name that doesn't fit is refused instead."""
    result = core.build_reference(PREFIX, attempt_id(site, payment_request, attempt, install_secret))
    if "error" in result:
        if result["error"] == "too_long":
            raise VexPayError("Payment Request {0} can't be paid with VEX Pay: its name is too long for a VEX Pay reference. Use a shorter naming series.", payment_request)
        raise VexPayError("Payment Request {0} can't be paid with VEX Pay: its name has characters a VEX Pay reference doesn't allow. Use a naming series with letters, numbers, dots and dashes only.", payment_request)
    return result["reference"]


def amount_2dp(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        raise VexPayError("The amount to pay is not valid.") from None
    if amount <= 0:
        raise VexPayError("The amount to pay must be greater than zero.")
    return amount


def _callback(url: Optional[str]) -> Optional[str]:
    """VEX Pay accepts https callbacks (http://localhost for test accounts); anything else is left out."""
    if not url:
        return None
    if url.startswith("https://") or url.startswith("http://localhost"):
        return url
    return None


def session_params(*, amount: Any, currency: str, reference: str, description: str,
                   return_url: Optional[str], metadata: Mapping[str, str]) -> Dict[str, Any]:
    """The checkout session for a Payment Request. A VES request is charged as that exact bolívar amount."""
    code = check_currency(currency)
    value = float(amount_2dp(amount))
    params: Dict[str, Any] = {"amountUsd": value} if code == "USD" else {"amountVes": value}
    params.update({
        "reference": reference,
        "description": description[:200],
        "expiresInMinutes": SESSION_MINUTES,
        "metadata": {k: str(v)[:500] for k, v in list(metadata.items())[:20]},
    })
    callback = _callback(return_url)
    if callback:
        params["successUrl"] = callback
        params["cancelUrl"] = callback
    return params


def session_reusable(attempt: Mapping[str, Any], now: datetime) -> bool:
    """An attempt's checkout session can be shown again while it's open and not about to end."""
    if not attempt.get("session_url") or attempt.get("closed") or attempt.get("canceled"):
        return False
    if attempt.get("status") not in (None, "", "PENDING"):
        return False
    expires = attempt.get("session_expires_at")
    return isinstance(expires, datetime) and expires - SESSION_REUSE_MARGIN > now


def session_expiry(now: datetime) -> datetime:
    return now + timedelta(minutes=SESSION_MINUTES)


def pay_link_token(secret: str, payment_request: str) -> str:
    """The token in the emailed pay link, so nobody can open a checkout for a request by guessing its name."""
    return hmac.new(secret.encode(), payment_request.encode(), hashlib.sha256).hexdigest()[:32]


def pay_link_token_ok(secret: str, payment_request: str, token: Optional[str]) -> bool:
    return bool(token) and hmac.compare_digest(pay_link_token(secret, payment_request), str(token))


PAY_LINK_LABEL = "Pay with VEX Pay"


def with_pay_link(message: Optional[str], label: str = PAY_LINK_LABEL) -> str:
    """The Payment Gateway Account's email message, with the pay link added when it has none.

    ERPNext emails a Payment Request with only this message, rendered with ``payment_url``; the form's
    default text ("Please click on the link below…") has no link, so a customer would get an email
    with nothing to click. A message that already uses ``payment_url`` is left as it is."""
    text = (message or "").rstrip()
    if "payment_url" in text:
        return text
    link = f'<p><a href="{{{{ payment_url }}}}">{label}</a></p>'
    return f"{text}\n\n{link}" if text else link


def is_public_url(url: str) -> bool:
    """False for localhost, private networks and .local/.localhost/.test names: VEX Pay can't reach them."""
    host = (urlparse(url).hostname or "").lower()
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".test", ".internal")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." in host
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified)


def make_client(api_key: str, erpnext_version: Optional[str], base_url: Optional[str] = None,
                transport: Optional[core.Transport] = None) -> core.Client:
    """VexPay-Client: sdk ``vexpay-erpnext`` and this app's version, runtime python and its version
    (added by the core), app ``erpnext`` and the ERPNext version."""
    app: Dict[str, str] = {"name": "erpnext"}
    version = clean_version(erpnext_version)
    if version:
        app["version"] = version
    return core.Client(api_key, PLUGIN, __version__, app, base_url or core.DEFAULT_BASE_URL, transport)


def clean_version(version: Optional[str]) -> Optional[str]:
    """ERPNext versions like ``15.45.2`` or ``16.0.0-dev`` pass the header's rule; anything odd is dropped."""
    if not version:
        return None
    try:
        core.assert_app_info({"name": "erpnext", "version": version})
    except ValueError:
        return None
    return version


def key_is_valid(client: core.Client) -> bool:
    """Reads a checkout session that doesn't exist: VEX Pay answers 404 to a valid key and 401 to a bad one."""
    try:
        client.get_checkout_session(KEY_CHECK_SESSION)
    except core.ApiError as err:
        if err.error_class == "authentication":
            return False
        if err.error_class == "not_found":
            return True
        raise
    return True


def register_webhook(client: core.Client, url: str, endpoint_id: Optional[str], idempotency_key: str) -> Dict[str, Any]:
    """Updates this site's endpoint when it exists (re-save: no duplicate), else creates it. The secret
    is returned only on create; None means keep the stored one."""
    if endpoint_id:
        try:
            client.update_webhook_endpoint(endpoint_id, {"url": url, "events": WEBHOOK_EVENTS, "isActive": True})
            return {"endpoint_id": endpoint_id, "secret": None, "created": False}
        except core.ApiError as err:
            if err.error_class != "not_found":
                raise
    created = client.create_webhook_endpoint({"url": url, "events": WEBHOOK_EVENTS}, idempotency_key)
    if not created.get("id") or not created.get("secret"):
        raise VexPayError("VEX Pay did not return the webhook's secret. Save again.")
    return {"endpoint_id": created["id"], "secret": created["secret"], "created": True}


def save_accounts(rows: list, site_url: str, client_for_key: Callable[[str], core.Client],
                  idempotency_suffix: str) -> list:
    """VEX Pay Settings on save, over plain dicts (one per company row):
    ``{company, api_key, key_changed, enabled, webhook_endpoint_id, webhook_secret}``.

    Refuses a company twice and an invalid key (raises VexPayError, nothing is saved). On a public
    site URL registers or updates the webhook for every enabled row; two rows with the same key
    share one endpoint. On localhost and private URLs nothing is registered and each row says why.
    Returns the messages to show; updates the rows in place."""
    seen = set()
    for row in rows:
        if row["company"] in seen:
            raise VexPayError("{0} appears twice. Use one row per company.", row["company"])
        seen.add(row["company"])

    public = is_public_url(site_url)
    url = site_url.rstrip("/") + WEBHOOK_PATH
    shared: Dict[str, Dict[str, Any]] = {}
    messages = []
    for row in rows:
        if not row.get("api_key"):
            raise VexPayError("Add the VEX Pay API key for {0}.", row["company"])
        if not row.get("enabled"):
            row["webhook_status"] = "Disabled"
            continue
        client = client_for_key(row["api_key"])
        if row.get("key_changed"):
            if not key_is_valid(client):
                raise VexPayError("The VEX Pay API key for {0} is not valid. Copy it again from your VEX Pay dashboard.", row["company"])
            if row.get("webhook_endpoint_id") and not row.get("webhook_secret"):
                row["webhook_endpoint_id"] = None
        if not public:
            row["webhook_status"] = "Not registered (site URL not public)"
            continue
        if row["api_key"] in shared:
            row["webhook_endpoint_id"] = shared[row["api_key"]]["endpoint_id"]
            row["webhook_secret"] = shared[row["api_key"]]["secret"]
            row["webhook_status"] = "Registered"
            continue
        endpoint_id = row.get("webhook_endpoint_id") if row.get("webhook_secret") else None
        result = register_webhook(client, url, endpoint_id, f"erpn_wh_{site_hash(site_url)}_{idempotency_suffix}_{len(shared)}")
        row["webhook_endpoint_id"] = result["endpoint_id"]
        if result["secret"]:
            row["webhook_secret"] = result["secret"]
        row["webhook_status"] = "Registered"
        shared[row["api_key"]] = {"endpoint_id": row["webhook_endpoint_id"], "secret": row["webhook_secret"]}
    if not public and any(r.get("enabled") for r in rows):
        messages.append(("This site's URL ({0}) can't be reached from the internet, so the VEX Pay webhook was not registered. "
                         "Payments are still followed by the check that runs every 10 minutes. Save again once the site has a public URL.", site_url))
    return messages


# --- VEX Pay -> ERPNext ------------------------------------------------------------------------


def observation_from_session(client: core.Client, session: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """What a checkout session (and its payment) says now, as a contract observation, or None while
    nothing happened. Same reading as the Tiendanube sweep: paid -> COMPLETED (UNDERPAID flagged) or
    REVERSED, expired/canceled -> EXPIRED, processing -> PENDING."""
    status = session.get("status")
    payment_id = session.get("paymentId")
    if status == "paid" and payment_id:
        payment = client.get_payment(payment_id)
        if payment.get("status") == "REVERSED":
            return {"status": "REVERSED", "paymentId": payment_id, "payment": payment}
        obs: Dict[str, Any] = {"status": "COMPLETED", "paymentId": payment_id, "payment": payment}
        if payment.get("failureCode") == "UNDERPAID":
            obs["underpaid"] = True
        return obs
    if status in ("expired", "canceled"):
        return {"status": "EXPIRED", "sessionClosed": True, "paymentId": payment_id}
    if status == "processing" and payment_id:
        return {"status": "PENDING", "paymentId": payment_id}
    return None


def contract_observation(obs: Mapping[str, Any]) -> Dict[str, Any]:
    """Only the keys the contract knows."""
    return {k: obs[k] for k in ("status", "underpaid", "sessionClosed", "cancelReason") if k in obs}


def stored_state(attempt: Mapping[str, Any]) -> Dict[str, Any]:
    """A VEX Pay Payment row as the contract's stored attempt."""
    return {
        "status": attempt.get("status") or None,
        "reported": attempt.get("reported") or "none",
        "closed": bool(attempt.get("closed")),
        "canceled": bool(attempt.get("canceled")),
        "followUp": attempt.get("follow_up") or None,
    }


class Effects(Protocol):
    """What applying a decision does in ERPNext (``erp.py``), or in a test."""

    def report(self, target: str) -> None:
        """paid -> complete the Payment Request (ERPNext makes the Payment Entry); failed, refunded -> a
        comment. Raise to say the report didn't go through: it is retried by the core's schedule."""

    def comment(self, text: str) -> None: ...

    def alert(self, text: str) -> None: ...


def follow_up_text(follow_up: str, payment: Optional[Mapping[str, Any]] = None) -> str:
    """Comments never name a bank or a processor."""
    if follow_up == "underpaid":
        received = _received(payment)
        return ("VEX Pay received less than the amount of this request"
                + (f" ({received})" if received else "")
                + ". The request stays unpaid; contact your customer for the difference or refund what arrived.")
    if follow_up == "paid_after_cancel":
        return ("VEX Pay received a payment for this request after it was cancelled. "
                "Check it and record the payment or refund it by hand.")
    return f"VEX Pay flagged this payment for review ({follow_up})."


REPORT_TEXT = {
    "failed": "The VEX Pay checkout for this request ended without a payment. The customer can open the payment link again.",
    "refunded": "VEX Pay reports this payment as refunded. Record the refund in ERPNext by hand (see the VEX Pay docs).",
}


def _received(payment: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not payment:
        return None
    parts = []
    if payment.get("vesAmount") is not None:
        parts.append(f"Bs {Decimal(str(payment['vesAmount'])):,.2f}")
    if payment.get("usdAmount") is not None:
        parts.append(f"US$ {Decimal(str(payment['usdAmount'])):,.2f}")
    return " / ".join(parts) or None


def apply_observation(attempt: Mapping[str, Any], observation: Mapping[str, Any], effects: Effects,
                      now: datetime, payment: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Runs one observation through the core and the effects. Returns the decision and the row's
    changes (empty when nothing changes). A failed report never raises: it is counted and retried."""
    stored = stored_state(attempt)
    decision = core.decide_update(stored, contract_observation(observation))
    if not decision["apply"]:
        return {"decision": decision, "changes": {}}

    report_ok = True
    error: Optional[str] = None
    if decision["report"] is not None:
        try:
            effects.report(decision["report"])
        except Exception as err:  # the platform refused: retried by the core's schedule
            report_ok = False
            error = str(err)[:500] or err.__class__.__name__

    state = core.next_state(stored, decision, report_ok)
    changes: Dict[str, Any] = {
        "status": state["status"],
        "reported": state["reported"],
        "closed": 1 if state["closed"] else 0,
        "follow_up": state["followUp"],
    }
    if observation.get("paymentId"):
        changes["payment_id"] = observation["paymentId"]

    if decision["followUp"] and decision["followUp"] != stored["followUp"]:
        effects.comment(follow_up_text(decision["followUp"], payment))

    if not report_ok:
        failures = int(attempt.get("sync_failures") or 0) + 1
        retry = core.decide_retry(failures, bool(attempt.get("alerted")))
        changes["sync_failures"] = failures
        changes["last_error"] = error
        changes["next_sync_at"] = now + timedelta(milliseconds=retry["retryInMs"]) if retry["retryInMs"] is not None else None
        if retry["alert"]:
            changes["alerted"] = 1
            effects.alert(f"VEX Pay couldn't update ERPNext after {failures} tries: {error}")
    elif decision["report"] is not None:
        changes["sync_failures"] = 0
        changes["next_sync_at"] = None
        changes["last_error"] = None
    return {"decision": decision, "changes": changes}


def handle_webhook(raw_body: str, header: Optional[str],
                   lookup: Callable[[str], Optional[Mapping[str, Any]]],
                   apply: Optional[Callable[[str, Dict[str, Any]], None]],
                   now: int, prefixes: Iterable[str] = (PREFIX,),
                   tolerance_seconds: int = core.DEFAULT_TOLERANCE_SECONDS) -> Dict[str, Any]:
    """The app's webhook handling: the core decides the answer (400 / 200 ignored / 401 / applied);
    only an applied event reaches ``apply(reference, observation)``, which runs ``apply_observation``
    on the locked row. ``lookup`` gives the core the row's secret and stored state."""
    result = core.decide_webhook(raw_body, header, lookup, prefixes, now, tolerance_seconds)
    if result["outcome"] == "applied" and apply is not None and result["decision"]["apply"]:
        observation = dict(result["observation"])
        payment_id = _payment_id(raw_body)
        if payment_id:
            observation["paymentId"] = payment_id
        apply(result["reference"], observation)
    return result


def _payment_id(raw_body: str) -> Optional[str]:
    import json

    try:
        data = json.loads(raw_body).get("data") or {}
    except (ValueError, AttributeError):
        return None
    value = data.get("paymentId") if isinstance(data, dict) else None
    return value if isinstance(value, str) else None


def due_for_sweep(attempt: Mapping[str, Any], now: datetime) -> bool:
    """D4: open and quiet for 10 minutes, or a failed report whose retry is due."""
    if not attempt.get("session_id"):
        return False
    if not attempt.get("closed") and isinstance(attempt.get("modified"), datetime):
        if attempt["modified"] < now - STALE_AFTER:
            return True
    nxt = attempt.get("next_sync_at")
    return (isinstance(nxt, datetime) and nxt <= now
            and int(attempt.get("sync_failures") or 0) < core.MAX_SYNC_FAILURES)


def cancel_effect(attempt: Optional[Mapping[str, Any]]) -> str:
    """The Payment Request was cancelled in ERPNext: ``cancel`` or ``none`` (core.decide_cancel)."""
    return core.decide_cancel(None if attempt is None else stored_state(attempt))["effect"]
