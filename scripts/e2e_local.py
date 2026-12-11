"""Steps of scripts/bench-docker.sh's e2e stage, run inside the bench container:

    cd sites && ../env/bin/python /tmp/e2e_local.py <site> <step> [Payment Request]

Talks to the LOCAL VEX Pay at $E2E_API (host.docker.internal only) with the key $E2E_KEY. Not part of
the app (not imported by it, not shipped to a site).
"""

import hashlib
import hmac
import os
import sys
import time
import urllib.request

import frappe

SITE, STEP = sys.argv[1], sys.argv[2]
ARG = sys.argv[3] if len(sys.argv) > 3 else None
API = os.environ.get("E2E_API", "")
KEY = os.environ.get("E2E_KEY", "dev-local-api-key-sandbox")
PORT = os.environ.get("E2E_PORT", "8015")
COMPANY = "_VEX Pay Test USD"

if not API.startswith("http://host.docker.internal:"):
    sys.exit(f"E2E_API must be a local VEX Pay on host.docker.internal, not {API!r}")

frappe.init(site=SITE, sites_path=".")
frappe.connect()
frappe.set_user("Administrator")

from vexpay_erpnext import erp  # noqa: E402
from vexpay_erpnext.tests import test_vex_pay_flow as t  # noqa: E402


def check(cond, msg):
    if not cond:
        print("FAIL:", msg)
        sys.exit(1)


def setup():
    if not frappe.db.get_value("Company", {"name": ["!=", ""]}):
        from vexpay_erpnext.tests.setup import before_tests

        before_tests()  # the setup wizard with test defaults (a company, fiscal year, …)
    t.ensure_company()
    if int(frappe.__version__.split(".")[0]) >= 16:
        # v16 prints the emailed PDF with Chromium, which the frappe/erpnext image doesn't ship: attach HTML.
        frappe.db.set_single_value("Print Settings", "send_print_as_pdf", 0)
    account = frappe.get_doc("Payment Gateway Account", t.gateway_account(COMPANY))
    account.message = "Please click on the link below to make your payment"  # ERPNext's default text
    account.save()
    check("{{ payment_url }}" in account.message, "the gateway account message has no pay link")
    if not frappe.db.exists("Email Account", {"default_outgoing": 1}):
        # The Payment Request email only needs to be queued (we read the link from the queue), so the
        # account points at nothing and its SMTP check is skipped.
        account = frappe.get_doc({"doctype": "Email Account", "email_account_name": "E2E", "email_id": "erp@example.com",
                                  "enable_outgoing": 1, "default_outgoing": 1, "smtp_server": "localhost", "smtp_port": 2525,
                                  "password": "x", "awaiting_password": 0})
        account.flags.ignore_validate = True  # v16 checks the SMTP server on save
        account.insert(ignore_permissions=True)
    # The webhook URL must look public to the app (it skips localhost); erp.localtest.me resolves to
    # 127.0.0.1, so the local VEX Pay reaches the bench through the published port.
    frappe.conf.host_name = f"http://erp.localtest.me:{PORT}"
    frappe.local.conf.host_name = frappe.conf.host_name
    settings = frappe.get_single("VEX Pay Settings")
    settings.api_base_url = API
    # A rerun keeps the company's row (and its endpoint): the key is checked again and the endpoint updated.
    rows = [r for r in settings.accounts if r.company == COMPANY]
    if rows:
        rows[0].api_key = KEY
        rows[0].enabled = 1
    else:
        settings.append("accounts", {"company": COMPANY, "api_key": KEY, "enabled": 1})
    settings.save()
    frappe.db.commit()
    settings.reload()
    row = settings.accounts[0]
    check(row.webhook_endpoint_id, f"no webhook registered (status {row.webhook_status!r})")
    check(erp.row_secret(row, "webhook_secret"), "no webhook secret stored")
    print(f"   settings saved: key checked, webhook {row.webhook_endpoint_id} ({row.webhook_status})")

    # Re-save: the endpoint is updated, not duplicated.
    first = row.webhook_endpoint_id
    settings.save()
    frappe.db.commit()
    settings.reload()
    check(settings.accounts[0].webhook_endpoint_id == first, "re-save registered a second endpoint")

    bad = frappe.get_single("VEX Pay Settings")
    bad.accounts[0].api_key = "vxp_test_not_a_real_key"
    try:
        bad.save()
        check(False, "an invalid key was saved")
    except frappe.ValidationError as err:
        print(f"   invalid key refused: {err}")
    frappe.db.rollback()
    # Back to localhost for the pay and return links (VEX Pay accepts http callbacks on localhost only).
    from frappe.installer import update_site_config

    update_site_config("host_name", f"http://localhost:{PORT}")


def invoice():
    from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request

    si = t.sales_invoice(COMPANY, rate=12.5)
    frappe.db.set_value("Customer", si.customer, "email_id", "cliente@example.com")
    pr = make_payment_request(dt="Sales Invoice", dn=si.name, payment_gateway_account=t.gateway_account(COMPANY),
                              recipient_id="cliente@example.com", submit_doc=1, mute_email=0, return_doc=1)
    frappe.db.commit()
    check(pr.payment_url and "vexpay_erpnext.api.pay" in pr.payment_url, f"payment_url {pr.payment_url!r}")
    print(f"   Sales Invoice {si.name} US$ {si.grand_total}, Payment Request {pr.name} ({pr.status})")
    print(f"PR={pr.name}")


def emailed_link(pr):
    """The pay link in the Payment Request's email, read from the Email Queue (the MIME message)."""
    import email
    import re
    from urllib.parse import parse_qs, urlparse

    for raw in frappe.get_all("Email Queue", fields=["message"], order_by="creation desc", limit=20, pluck="message"):
        for part in email.message_from_string(raw).walk():
            if part.get_content_maintype() != "text":
                continue
            text = (part.get_payload(decode=True) or b"").decode(part.get_content_charset() or "utf-8", "replace")
            for found in re.findall(r"https?://[^\s\"'<>()]*vexpay_erpnext\.api\.pay\?[^\s\"'<>()]+", text):
                link = found.replace("&amp;", "&")
                if parse_qs(urlparse(link).query).get("request") == [pr]:
                    print("LINK=" + link)
                    return
    check(False, f"no VEX Pay link for {pr} in the queued emails")


def check_session(pr):
    rows = frappe.get_all(erp.PAYMENT, filters={"payment_request": pr}, fields=["name", "session_id", "currency", "amount"])
    check(len(rows) == 1, f"{len(rows)} VEX Pay Payment rows for {pr}")
    client = erp.client_for(COMPANY)
    session = client.get_checkout_session(rows[0].session_id)
    check(session.get("reference") == rows[0].name, f"session reference {session.get('reference')!r} != {rows[0].name}")
    print(f"   one session {rows[0].session_id}, reference {rows[0].name}, {rows[0].currency} {rows[0].amount}, status {session.get('status')}")


def pe_count(pr_doc):
    return frappe.get_all("Payment Entry Reference", filters={"reference_name": pr_doc.reference_name, "docstatus": 1}, pluck="parent")


def wait_paid(pr):
    for _ in range(90):
        frappe.db.rollback()  # fresh snapshot
        if frappe.db.get_value("Payment Request", pr, "status") == "Paid":
            break
        time.sleep(2)
    doc = frappe.get_doc("Payment Request", pr)
    check(doc.status == "Paid", f"Payment Request {pr} is {doc.status} after 3 minutes")
    entries = pe_count(doc)
    check(len(entries) == 1, f"{len(entries)} Payment Entries")
    outstanding = frappe.db.get_value(doc.reference_doctype, doc.reference_name, "outstanding_amount")
    check(float(outstanding) == 0, f"outstanding {outstanding}")
    row = frappe.get_all(erp.PAYMENT, filters={"payment_request": pr}, fields=["status", "reported", "payment_id"])[0]
    check(row.status == "COMPLETED" and row.reported == "paid", f"VEX Pay Payment row {row}")
    print(f"   {pr} Paid, Payment Entry {entries[0]} submitted, {doc.reference_name} outstanding 0, payment {row.payment_id}")


def replay_webhook(pr):
    """Sends VEX Pay's delivered payload again, signed with this site's webhook secret: still one entry."""
    with open("/tmp/delivery.json") as f:
        body = f.read().strip()
    secret = erp.webhook_secret_for(COMPANY)
    ts = int(time.time())
    sig = f"t={ts},v1=" + hmac.new(secret.encode(), f"{ts}.{body}".encode(), hashlib.sha256).hexdigest()
    from vexpay_erpnext.core import vexpay_core as core

    req = urllib.request.Request(f"http://localhost:{PORT}/api/method/vexpay_erpnext.api.webhook", data=body.encode(),
                                 headers={"content-type": "application/json", core.SIGNATURE_HEADER: sig}, method="POST")
    with urllib.request.urlopen(req) as res:
        status = res.status
    check(status == 200, f"replay answered {status}")
    req = urllib.request.Request(f"http://localhost:{PORT}/api/method/vexpay_erpnext.api.webhook", data=body.encode(),
                                 headers={"content-type": "application/json", core.SIGNATURE_HEADER: sig.replace("v1=", "v1=0")}, method="POST")
    try:
        urllib.request.urlopen(req)
        check(False, "a bad signature was accepted")
    except urllib.error.HTTPError as err:
        check(err.code == 401, f"bad signature answered {err.code}")
    frappe.db.rollback()
    doc = frappe.get_doc("Payment Request", pr)
    entries = pe_count(doc)
    check(len(entries) == 1, f"{len(entries)} Payment Entries after the replay")
    print("   replayed webhook: 200, still one Payment Entry; bad signature: 401")


def endpoint():
    row = [r for r in frappe.get_single("VEX Pay Settings").accounts if r.company == COMPANY][0]
    print("ENDPOINT=" + row.webhook_endpoint_id)


def sweep_paid(pr):
    """The webhook is off: the 10-minute check (erp.sweep) reads the session and pays the request."""
    frappe.db.rollback()
    check(frappe.db.get_value("Payment Request", pr, "status") != "Paid", f"{pr} was paid before the check ran")
    for name in frappe.get_all(erp.PAYMENT, filters={"payment_request": pr}, pluck="name"):
        frappe.db.set_value(erp.PAYMENT, name, "modified", frappe.utils.add_to_date(None, minutes=-11), update_modified=False)
    frappe.db.commit()
    count = erp.sweep()
    frappe.db.commit()
    doc = frappe.get_doc("Payment Request", pr)
    check(doc.status == "Paid", f"{pr} is {doc.status} after the check ({count} read)")
    entries = pe_count(doc)
    check(len(entries) == 1, f"{len(entries)} Payment Entries")
    print(f"   webhook off: the 10-minute check read {count} payment(s) and paid {pr} (Payment Entry {entries[0]})")


def return_link(pr):
    print("RET=" + erp.return_url(pr))


{
    "setup": setup,
    "invoice": invoice,
    "emailed-link": lambda: emailed_link(ARG),
    "check-session": lambda: check_session(ARG),
    "wait-paid": lambda: wait_paid(ARG),
    "replay-webhook": lambda: replay_webhook(ARG),
    "return-link": lambda: return_link(ARG),
    "endpoint": endpoint,
    "sweep-paid": lambda: sweep_paid(ARG),
}[STEP]()
frappe.db.commit()
frappe.destroy()
