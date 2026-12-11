"""The Frappe glue (erp.py, api.py) on an in-memory Frappe stand-in, with VEX Pay mocked: the spec's
scenarios "Customer pays an invoice", "Duplicate completed event", "Webhook lost", "Unsupported
currency" and a forged webhook. The same scenarios run on a real bench in vexpay_erpnext/tests."""

import hashlib
import hmac
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest

from fake_frappe import Row, World
from vexpay_erpnext import gateway as gw

SECRET = "whsec_acme"


class VexPay:
    def __init__(self):
        self.sessions = {}
        self.payments = {}
        self.created = []

    def transport(self, method, url, headers, body):
        path = url.split("api.example.test", 1)[1]
        if method == "POST" and path == "/v1/checkout/sessions":
            params = json.loads(body)
            sid = f"cs_{len(self.sessions) + 1}"
            self.created.append((params, headers.get("Idempotency-Key")))
            self.sessions[sid] = {"id": sid, "status": "open", "url": f"https://pay.vexpay.app/pay/{sid}", "paymentId": None, "reference": params["reference"]}
            return 201, {}, json.dumps(self.sessions[sid])
        if method == "GET" and path.startswith("/v1/checkout/sessions/"):
            return 200, {}, json.dumps(self.sessions[path.rsplit("/", 1)[1]])
        if method == "GET" and path.startswith("/v1/payments/"):
            return 200, {}, json.dumps(self.payments[path.rsplit("/", 1)[1]])
        return 500, {}, "{}"

    def pay(self, sid, failure_code=None):
        pid = f"p_{sid}"
        self.sessions[sid].update(status="paid", paymentId=pid)
        self.payments[pid] = {"id": pid, "status": "COMPLETED", "usdAmount": 25.0, "vesAmount": 9125.0, **({"failureCode": failure_code} if failure_code else {})}
        return pid


@pytest.fixture
def env():
    world = World()
    world.install()
    from vexpay_erpnext import api, erp

    vexpay = VexPay()
    erp.make_client = lambda key, base_url=None: gw.make_client(key, "15.45.2", "https://api.example.test", vexpay.transport)
    world.accounts.append(Row(name="row1", company="Acme", enabled=1, api_key="*****", webhook_secret="*****"))
    world.passwords[("VEX Pay Company Account", "row1", "api_key")] = "vxp_test_acme"
    world.passwords[("VEX Pay Company Account", "row1", "webhook_secret")] = SECRET
    world.passwords[("VEX Pay Settings", "VEX Pay Settings", "link_secret")] = "link-secret"
    world.tables["Payment Request"] = {
        "ACC-PRQ-2026-00001": Row(name="ACC-PRQ-2026-00001", docstatus=1, status="Initiated", payment_gateway="VEX Pay",
                                  currency="USD", grand_total=25.0, company="Acme", reference_doctype="Sales Invoice",
                                  reference_name="ACC-SINV-2026-00007"),
    }
    yield world, api, erp, vexpay
    world.uninstall()


def open_link(world, api, erp, name="ACC-PRQ-2026-00001"):
    link = urlparse(erp.pay_link(name))
    q = {k: v[0] for k, v in parse_qs(link.query).items()}
    world.frappe.local.response = Row()
    api.pay(**q)
    return world.frappe.local.response


def post_webhook(world, api, reference, status="COMPLETED", secret=SECRET, extra=None):
    body = json.dumps({"event": "payment." + status.lower(), "data": {"paymentId": "p_cs_1", "status": status,
                       "checkoutSession": {"id": "cs_1", "reference": reference}, **(extra or {})}})
    t = 1790000000
    import time as time_module

    sig = hmac.new(secret.encode(), f"{t}.{body}".encode(), hashlib.sha256).hexdigest()
    world.request_body = body
    world.request_headers = {"VexPay-Signature": f"t={t},v1={sig}"}
    original = time_module.time
    time_module.time = lambda: t
    try:
        world.frappe.local.response = Row()
        out = api.webhook()
    finally:
        time_module.time = original
    return world.frappe.local.response.get("http_status_code"), out


def test_customer_pays_an_invoice_and_a_duplicate_makes_no_second_entry(env):
    world, api, erp, vexpay = env
    res = open_link(world, api, erp)
    assert res["type"] == "redirect" and res["location"] == "https://pay.vexpay.app/pay/cs_1"
    params, idem = vexpay.created[0]
    reference = params["reference"]
    assert reference == "erpn_" + gw.site_hash("erp.example.com", "link-secret") + "_ACC-PRQ-2026-00001" == idem
    assert params["amountUsd"] == 25.0 and params["successUrl"].startswith("https://erp.example.com/vexpay_return?")

    # Opening the link again before paying reuses the session.
    assert open_link(world, api, erp)["location"] == "https://pay.vexpay.app/pay/cs_1"
    assert len(vexpay.created) == 1

    status, body = post_webhook(world, api, reference)
    assert (status, body) == (200, {"received": True})
    assert world.tables["Payment Request"]["ACC-PRQ-2026-00001"]["status"] == "Paid"
    assert len(world.payment_entries) == 1
    assert ("VEX Pay Payment", reference) in world.frappe.db.locks
    assert world.frappe.session.user == "Guest"  # restored after acting as Administrator

    post_webhook(world, api, reference)
    assert len(world.payment_entries) == 1

    # A paid request's link goes to the return page, not to a new checkout.
    assert "vexpay_return" in open_link(world, api, erp)["location"]


def test_forged_webhook_gets_401_and_changes_nothing(env):
    world, api, erp, vexpay = env
    open_link(world, api, erp)
    reference = vexpay.created[0][0]["reference"]
    status, _ = post_webhook(world, api, reference, secret="whsec_someone_else")
    assert status == 401
    assert world.payment_entries == []
    assert world.tables["VEX Pay Payment"][reference].get("status") is None


def test_another_integrations_event_gets_200_and_no_effect(env):
    world, api, erp, _ = env
    status, body = post_webhook(world, api, "tn_123")
    assert (status, body) == (200, {"received": True}) and world.payment_entries == []


def test_webhook_lost_the_scheduled_check_pays_the_request(env):
    world, api, erp, vexpay = env
    open_link(world, api, erp)
    reference = vexpay.created[0][0]["reference"]
    vexpay.pay("cs_1")
    assert erp.sweep() == 0  # not quiet for 10 minutes yet
    world.now += timedelta(minutes=11)
    assert erp.sweep() == 1
    assert world.tables["Payment Request"]["ACC-PRQ-2026-00001"]["status"] == "Paid"
    assert len(world.payment_entries) == 1
    assert world.tables["VEX Pay Payment"][reference]["reported"] == "paid"
    world.now += timedelta(minutes=11)
    erp.sweep()
    assert len(world.payment_entries) == 1


def test_underpaid_leaves_the_request_unpaid_with_a_comment(env):
    world, api, erp, vexpay = env
    open_link(world, api, erp)
    vexpay.pay("cs_1", failure_code="UNDERPAID")
    world.now += timedelta(minutes=11)
    erp.sweep()
    assert world.payment_entries == []
    assert world.tables["Payment Request"]["ACC-PRQ-2026-00001"]["status"] == "Initiated"
    assert "Bs 9,125.00" in world.comments[0][1]


def test_failed_payment_entry_is_retried_on_the_core_schedule(env):
    world, api, erp, vexpay = env
    open_link(world, api, erp)
    reference = vexpay.created[0][0]["reference"]
    world.fail_payment_entry = True
    post_webhook(world, api, reference)
    row = world.tables["VEX Pay Payment"][reference]
    assert row["sync_failures"] == 1 and row["next_sync_at"] == world.now + timedelta(minutes=5)
    world.fail_payment_entry = False
    vexpay.pay("cs_1")
    world.now += timedelta(minutes=5)
    erp.sweep()
    assert len(world.payment_entries) == 1 and row["sync_failures"] == 0


def test_unsupported_currency(env):
    world, api, erp, vexpay = env
    world.tables["Payment Request"]["ACC-PRQ-2026-00001"]["currency"] = "EUR"
    open_link(world, api, erp)
    assert world.pages and world.pages[0][0] == 400 and "not supported" in world.pages[0][1]
    assert vexpay.created == []


def test_bad_link_token(env):
    world, api, erp, vexpay = env
    world.frappe.local.response = Row()
    api.pay(request="ACC-PRQ-2026-00001", token="nope")
    assert world.pages[0][0] == 404 and vexpay.created == []


def test_cancelled_request_marks_its_attempts(env):
    world, api, erp, vexpay = env
    open_link(world, api, erp)
    reference = vexpay.created[0][0]["reference"]
    erp.on_payment_request_cancel(Row(name="ACC-PRQ-2026-00001"))
    assert world.tables["VEX Pay Payment"][reference]["canceled"] == 1
