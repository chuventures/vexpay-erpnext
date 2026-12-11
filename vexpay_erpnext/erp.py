"""The Frappe side: settings rows, Payment Requests, the VEX Pay Payment rows and their locks.

Every decision is made in ``gateway.py`` on the shared core; this module only reads and writes
ERPNext.
"""

from contextlib import contextmanager
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.utils import get_url, now_datetime
from frappe.utils.password import get_decrypted_password

from vexpay_erpnext import gateway as gw
from vexpay_erpnext.core import vexpay_core as core

SETTINGS = "VEX Pay Settings"
ACCOUNT = "VEX Pay Company Account"
PAYMENT = "VEX Pay Payment"
PAYMENT_FIELDS = [
    "name", "reference", "payment_request", "company", "attempt", "status", "reported", "closed",
    "canceled", "follow_up", "session_id", "session_url", "session_expires_at", "payment_id",
    "sync_failures", "next_sync_at", "alerted", "modified",
]
DOCTYPE_LABEL = {"Sales Invoice": "Factura", "Sales Order": "Pedido", "Purchase Invoice": "Factura"}


def throw(err):
    frappe.throw(_(err.template).format(*err.args_), title=_("VEX Pay"))


def erpnext_version():
    try:
        import erpnext

        return erpnext.__version__
    except Exception:
        return None


def is_dummy(value):
    """Frappe shows a saved password as asterisks; that value means 'unchanged'."""
    return bool(value) and set(str(value)) == {"*"}


def row_secret(row, fieldname):
    value = row.get(fieldname)
    if value and not is_dummy(value):
        return value
    if not row.name:
        return None
    return get_decrypted_password(ACCOUNT, row.name, fieldname, raise_exception=False)


def settings():
    return frappe.get_cached_doc(SETTINGS)


def make_client(api_key, base_url=None):
    return gw.make_client(api_key, erpnext_version(), base_url or settings().api_base_url or None)


def account_for(company):
    for row in settings().accounts:
        if row.company == company and row.enabled:
            return row
    return None


def client_for(company):
    row = account_for(company)
    key = row_secret(row, "api_key") if row else None
    return make_client(key) if key else None


def webhook_secret_for(company):
    row = account_for(company)
    return row_secret(row, "webhook_secret") if row else None


def company_of(pr):
    return pr.get("company") or frappe.db.get_value(pr.reference_doctype, pr.reference_name, "company")


# --- Pay link ----------------------------------------------------------------------------------


def link_secret():
    doc = frappe.get_single(SETTINGS)
    return doc.get_password("link_secret", raise_exception=False) or frappe.local.conf.get("secret") or frappe.local.site


def pay_link(payment_request):
    token = gw.pay_link_token(link_secret(), payment_request)
    return get_url("/api/method/vexpay_erpnext.api.pay?" + urlencode({"request": payment_request, "token": token}))


def return_url(payment_request):
    token = gw.pay_link_token(link_secret(), payment_request)
    return get_url("/vexpay_return?" + urlencode({"request": payment_request, "token": token}))


def token_ok(payment_request, token):
    return bool(payment_request) and gw.pay_link_token_ok(link_secret(), payment_request, token)


def checkout_url(payment_request):
    """Creates or reuses the VEX Pay checkout session for a Payment Request and returns where to send
    the customer. Serialized per request with a row lock, so two clicks make one session."""
    frappe.db.sql("select name from `tabPayment Request` where name=%s for update", payment_request)
    pr = frappe.get_doc("Payment Request", payment_request)
    if pr.docstatus != 1 or pr.status in ("Cancelled",):
        raise gw.VexPayError("This payment request is no longer open.")
    if pr.status == "Paid":
        return return_url(payment_request)
    if pr.get("payment_gateway") and pr.payment_gateway != gw.GATEWAY:
        raise gw.VexPayError("This payment request is not set up for VEX Pay.")
    currency = gw.check_currency(pr.currency)
    company = company_of(pr)
    client = client_for(company)
    if client is None:
        raise gw.VexPayError("VEX Pay is not set up for {0}.", company)

    now = now_datetime()
    attempts = frappe.get_all(PAYMENT, filters={"payment_request": payment_request}, fields=PAYMENT_FIELDS,
                              order_by="attempt desc", limit=1)
    latest = attempts[0] if attempts else None
    if latest and (latest.reported == "paid" or latest.status in ("COMPLETED", "UNDERPAID", "REVERSED")):
        return return_url(payment_request)
    if latest and gw.session_reusable(latest, now):
        return latest.session_url

    number = (latest.attempt + 1) if latest else 1
    reference = gw.reference_for(frappe.local.site, payment_request, number, link_secret())
    amount = pr.get("outstanding_amount") or pr.grand_total
    doc = frappe.get_doc({
        "doctype": PAYMENT, "reference": reference, "payment_request": payment_request, "company": company,
        "attempt": number, "amount": amount, "currency": currency, "reported": "none",
        "closed": 0, "canceled": 0, "sync_failures": 0, "alerted": 0,
    }).insert(ignore_permissions=True)
    frappe.db.commit()  # the row exists before VEX Pay is called: a retry after a timeout resumes it

    label = DOCTYPE_LABEL.get(pr.reference_doctype, pr.reference_doctype)
    params = gw.session_params(
        amount=amount, currency=currency, reference=reference,
        description=f"{company} · {label} {pr.reference_name}",
        return_url=return_url(payment_request),
        metadata={"erpnext_payment_request": payment_request, "erpnext_site": gw.site_hash(frappe.local.site, link_secret())},
    )
    session = client.create_checkout_session(params, reference)
    doc.db_set({"session_id": session.get("id"), "session_url": session.get("url"), "session_expires_at": gw.session_expiry(now)})
    frappe.db.commit()
    return session.get("url")


def payment_request_state(payment_request):
    return frappe.db.get_value("Payment Request", payment_request, ["status", "grand_total", "currency"], as_dict=True)


# --- Following payments ------------------------------------------------------------------------


@contextmanager
def as_administrator():
    previous = frappe.session.user
    frappe.set_user("Administrator")
    try:
        yield
    finally:
        frappe.set_user(previous)


def mark_paid(payment_request):
    """Completes the Payment Request the way ERPNext's own gateways do: on_payment_authorized makes
    and submits the Payment Entry against the invoice or order."""
    pr = frappe.get_doc("Payment Request", payment_request)
    if pr.status == "Paid":
        return
    if pr.docstatus != 1:
        raise frappe.ValidationError(f"Payment Request {payment_request} is not submitted")
    with as_administrator():
        pr.run_method("on_payment_authorized", "Completed")


class PaymentRequestEffects:
    def __init__(self, row):
        self.row = row

    def report(self, target):
        if target == "paid":
            frappe.db.savepoint("vexpay_report")
            try:
                mark_paid(self.row.payment_request)
            except Exception:
                frappe.db.rollback(save_point="vexpay_report")
                raise
        elif target in gw.REPORT_TEXT:
            self.comment(_(gw.REPORT_TEXT[target]))
        # "pending": nothing to show in ERPNext

    def comment(self, text):
        frappe.get_doc("Payment Request", self.row.payment_request).add_comment("Comment", text)

    def alert(self, text):
        frappe.log_error(title=f"VEX Pay: {self.row.reference}", message=text)
        self.comment(_("VEX Pay could not record this payment in ERPNext after several tries. Check the Error Log and record it by hand if needed."))


def webhook_lookup(reference):
    """The core's lookup: locks the row (released when the request commits) and gives its company's secret."""
    if not frappe.db.exists(PAYMENT, reference):
        return None
    row = frappe.db.get_value(PAYMENT, reference, PAYMENT_FIELDS, as_dict=True, for_update=True)
    expires = row.session_expires_at
    return {
        "secret": webhook_secret_for(row.company),
        "stored": gw.stored_state(row),
        "sessionClosed": bool(expires and expires < now_datetime()),
    }


def apply_to(reference, observation, payment=None):
    row = frappe.db.get_value(PAYMENT, reference, PAYMENT_FIELDS, as_dict=True, for_update=True)
    if payment is None and observation.get("underpaid") and observation.get("paymentId"):
        try:
            client = client_for(row.company)
            payment = client.get_payment(observation["paymentId"]) if client else None
        except core.ApiError:
            payment = None
    result = gw.apply_observation(row, observation, PaymentRequestEffects(row), now_datetime(), payment)
    if result["changes"]:
        frappe.db.set_value(PAYMENT, reference, result["changes"])
    return result


def sweep():
    """D4, every 10 minutes: re-read quiet open payments and retry failed updates, 50 of each per run."""
    now = now_datetime()
    stale = frappe.get_all(PAYMENT, filters={"closed": 0, "session_id": ["is", "set"], "modified": ["<", now - gw.STALE_AFTER]},
                           fields=PAYMENT_FIELDS, order_by="modified asc", limit=gw.SWEEP_BATCH)
    due = frappe.get_all(PAYMENT, filters={"next_sync_at": ["<=", now], "sync_failures": ["<", core.MAX_SYNC_FAILURES], "session_id": ["is", "set"]},
                         fields=PAYMENT_FIELDS, order_by="next_sync_at asc", limit=gw.SWEEP_BATCH)
    seen = set()
    for row in stale + due:
        if row.name in seen or not gw.due_for_sweep(row, now):
            continue
        seen.add(row.name)
        try:
            sync_one(row.name)
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            frappe.log_error(title=f"VEX Pay check failed: {row.name}")
            frappe.db.set_value(PAYMENT, row.name, "modified", now_datetime(), update_modified=False)
            frappe.db.commit()
    return len(seen)


def sync_one(reference):
    row = frappe.db.get_value(PAYMENT, reference, PAYMENT_FIELDS, as_dict=True, for_update=True)
    client = client_for(row.company)
    observation = None
    if client is not None and row.session_id:
        session = client.get_checkout_session(row.session_id)
        observation = gw.observation_from_session(client, session)
    if observation:
        result = apply_to(reference, observation, observation.get("payment"))
        if result["changes"]:
            return result
    # Nothing new: bump modified so it isn't re-read on every run.
    frappe.db.set_value(PAYMENT, reference, "modified", now_datetime(), update_modified=False)
    return None


def on_gateway_account_validate(doc, method=None):
    """A VEX Pay Payment Gateway Account's message always carries the pay link (gateway.with_pay_link)."""
    if doc.payment_gateway == gw.GATEWAY:
        doc.message = gw.with_pay_link(doc.message, _(gw.PAY_LINK_LABEL))


def on_payment_request_cancel(doc, method=None):
    for row in frappe.get_all(PAYMENT, filters={"payment_request": doc.name}, fields=PAYMENT_FIELDS):
        if gw.cancel_effect(row) == "cancel":
            frappe.db.set_value(PAYMENT, row.name, "canceled", 1)
