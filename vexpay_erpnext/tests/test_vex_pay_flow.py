"""Frappe-level tests (run on a bench with ERPNext and payments):

    bench --site <test site> set-config allow_tests true
    bench --site <test site> run-tests --app vexpay_erpnext

VEX Pay is mocked (``erp.make_client`` gets a fake transport). Not run in the monorepo's
``pnpm verify`` (no bench there); the same scenarios run on an in-memory Frappe stand-in in
``tests/test_erp.py``.
"""

import hashlib
import hmac
import json
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe

from vexpay_erpnext import erp
from vexpay_erpnext import gateway as gw

try:  # v16
    from frappe.tests import IntegrationTestCase as TestCase
except ImportError:  # v15
    from frappe.tests.utils import FrappeTestCase as TestCase

COMPANY = "_VEX Pay Test USD"
ABBR = "_VPT"
SECRET = "whsec_test_erpnext"


class FakeVexPay:
    def __init__(self, keys=("vxp_test_good", "vxp_test_other")):
        self.keys = set(keys)
        self.sessions, self.payments, self.endpoints, self.created = {}, {}, {}, []

    def transport(self, method, url, headers, body):
        path = urlparse(url).path
        if headers["x-api-key"] not in self.keys:
            return 401, {}, json.dumps({"message": "Invalid API key"})
        if method == "GET" and path == "/v1/checkout/sessions/" + gw.KEY_CHECK_SESSION:
            return 404, {}, json.dumps({"message": "Not found"})
        if method == "POST" and path == "/v1/webhooks":
            eid = f"we_{len(self.endpoints) + 1}"
            self.endpoints[eid] = json.loads(body)
            return 201, {}, json.dumps({"id": eid, "secret": SECRET})
        if method == "PATCH" and path.startswith("/v1/webhooks/"):
            return 200, {}, json.dumps({"id": path.rsplit("/", 1)[1]})
        if method == "POST" and path == "/v1/checkout/sessions":
            sid = f"cs_{len(self.sessions) + 1}"
            self.created.append(json.loads(body))
            self.sessions[sid] = {"id": sid, "status": "open", "url": f"https://pay.vexpay.app/pay/{sid}", "paymentId": None}
            return 201, {}, json.dumps(self.sessions[sid])
        if method == "GET" and path.startswith("/v1/checkout/sessions/"):
            return 200, {}, json.dumps(self.sessions[path.rsplit("/", 1)[1]])
        if method == "GET" and path.startswith("/v1/payments/"):
            return 200, {}, json.dumps(self.payments[path.rsplit("/", 1)[1]])
        return 500, {}, "{}"

    def client(self, key, base_url=None):
        return gw.make_client(key, erp.erpnext_version(), "https://api.example.test", self.transport)


def venezuela():
    # Frappe's country list names it "Venezuela, Bolivarian Republic of".
    return frappe.db.get_value("Country", {"name": ["like", "Venezuela%"]}, "name")


def ensure_company():
    if not frappe.db.exists("Company", COMPANY):
        frappe.get_doc({"doctype": "Company", "company_name": COMPANY, "abbr": ABBR, "default_currency": "USD",
                        "country": venezuela(), "chart_of_accounts": "Standard"}).insert()
    return COMPANY


def bank_account(company):
    name = frappe.db.get_value("Account", {"company": company, "account_type": "Bank", "is_group": 0}, "name")
    if not name:
        parent = frappe.db.get_value("Account", {"company": company, "account_type": "Bank", "is_group": 1}, "name")
        name = frappe.get_doc({"doctype": "Account", "account_name": "VEX Pay", "company": company, "parent_account": parent,
                               "account_type": "Bank", "account_currency": "USD"}).insert().name
    return name


def gateway_account(company):
    # ERPNext v15+ names the account "<gateway> - <currency> - <company abbr>" from its company field,
    # which defaults to the user's default company when left out.
    filters = {"payment_gateway": gw.GATEWAY, "currency": "USD"}
    doc = {"doctype": "Payment Gateway Account", "payment_gateway": gw.GATEWAY, "payment_account": bank_account(company), "currency": "USD"}
    if frappe.get_meta("Payment Gateway Account").has_field("company"):
        filters["company"] = doc["company"] = company
    else:
        filters["payment_account"] = doc["payment_account"]
    existing = frappe.db.get_value("Payment Gateway Account", filters, "name")
    if existing:
        return existing
    return frappe.get_doc(doc).insert().name


def leaf(doctype):
    return frappe.db.get_value(doctype, {"is_group": 0}, "name")


def ensure_customer():
    name = "_VEX Pay Test Customer"
    if not frappe.db.exists("Customer", name):
        frappe.get_doc({"doctype": "Customer", "customer_name": name, "customer_group": leaf("Customer Group"),
                        "territory": leaf("Territory")}).insert()
    return name


def ensure_item():
    code = "_VEX Pay Test Service"
    if not frappe.db.exists("Item", code):
        frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code, "item_group": leaf("Item Group"),
                        "stock_uom": "Nos", "is_stock_item": 0}).insert()
    return code


def sales_invoice(company, rate=25):
    # Built here rather than with ERPNext's create_sales_invoice test helper, whose defaults
    # ("_Test Item", "_Test Warehouse - _TC"…) need ERPNext's own test records.
    income = frappe.db.get_value("Account", {"company": company, "root_type": "Income", "is_group": 0}, "name")
    receivable = frappe.db.get_value("Account", {"company": company, "account_type": "Receivable", "is_group": 0}, "name")
    cost_center = frappe.db.get_value("Company", company, "cost_center")
    si = frappe.get_doc({"doctype": "Sales Invoice", "company": company, "customer": ensure_customer(), "currency": "USD",
                         "conversion_rate": 1, "debit_to": receivable, "cost_center": cost_center,
                         "items": [{"item_code": ensure_item(), "qty": 1, "rate": rate, "income_account": income,
                                    "cost_center": cost_center}]})
    si.insert()
    si.submit()
    return si


def sign(body, secret=SECRET):
    t = int(time.time())
    return f"t={t},v1=" + hmac.new(secret.encode(), f"{t}.{body}".encode(), hashlib.sha256).hexdigest()


class TestVexPay(TestCase):
    def setUp(self):
        self.vexpay = FakeVexPay()
        self.patch = patch.object(erp, "make_client", self.vexpay.client)
        self.patch.start()
        self.company = ensure_company()
        settings = frappe.get_single("VEX Pay Settings")
        settings.accounts = []
        settings.append("accounts", {"company": self.company, "api_key": "vxp_test_good", "enabled": 1})
        with patch("vexpay_erpnext.vex_pay.doctype.vex_pay_settings.vex_pay_settings.get_url", return_value="https://erp.example.com"):
            settings.save()
        frappe.clear_document_cache("VEX Pay Settings", "VEX Pay Settings")

    def tearDown(self):
        self.patch.stop()
        frappe.db.rollback()

    def test_gateway_record_exists_after_install(self):
        self.assertTrue(frappe.db.exists("Payment Gateway", "VEX Pay"))
        controller = __import__("payments.utils", fromlist=["get_payment_gateway_controller"]).get_payment_gateway_controller("VEX Pay")
        self.assertEqual(controller.doctype, "VEX Pay Settings")

    def test_invalid_key(self):
        settings = frappe.get_single("VEX Pay Settings")
        settings.accounts[0].api_key = "vxp_test_wrong"
        with self.assertRaises(frappe.ValidationError):
            settings.save()

    def test_webhook_registered_once_and_updated_on_resave(self):
        self.assertEqual(len(self.vexpay.endpoints), 1)
        settings = frappe.get_single("VEX Pay Settings")
        with patch("vexpay_erpnext.vex_pay.doctype.vex_pay_settings.vex_pay_settings.get_url", return_value="https://erp.example.com"):
            settings.save()
        self.assertEqual(len(self.vexpay.endpoints), 1)
        self.assertEqual(erp.webhook_secret_for(self.company), SECRET)

    def test_localhost_does_not_register(self):
        settings = frappe.get_single("VEX Pay Settings")
        settings.accounts[0].api_key = "vxp_test_other"
        settings.accounts[0].webhook_endpoint_id = None
        with patch("vexpay_erpnext.vex_pay.doctype.vex_pay_settings.vex_pay_settings.get_url", return_value="http://localhost:8000"):
            settings.save()
        self.assertEqual(len(self.vexpay.endpoints), 1)

    def test_two_companies(self):
        other = "_VEX Pay Test USD 2"
        if not frappe.db.exists("Company", other):
            frappe.get_doc({"doctype": "Company", "company_name": other, "abbr": "_VP2", "default_currency": "USD",
                            "country": venezuela(), "chart_of_accounts": "Standard"}).insert()
        settings = frappe.get_single("VEX Pay Settings")
        settings.append("accounts", {"company": other, "api_key": "vxp_test_other", "enabled": 1})
        with patch("vexpay_erpnext.vex_pay.doctype.vex_pay_settings.vex_pay_settings.get_url", return_value="https://erp.example.com"):
            settings.save()
        frappe.clear_document_cache("VEX Pay Settings", "VEX Pay Settings")
        self.assertEqual(erp.row_secret(erp.account_for(self.company), "api_key"), "vxp_test_good")
        self.assertEqual(erp.row_secret(erp.account_for(other), "api_key"), "vxp_test_other")

    def test_unsupported_currency(self):
        with self.assertRaises(frappe.ValidationError):
            frappe.get_single("VEX Pay Settings").validate_transaction_currency("EUR")

    def _payment_request(self):
        from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request

        si = sales_invoice(self.company)
        pr = make_payment_request(dt="Sales Invoice", dn=si.name, payment_gateway_account=gateway_account(self.company),
                                  submit_doc=1, mute_email=1, return_doc=1)
        return si, pr

    def test_emailed_message_carries_the_pay_link(self):
        # ERPNext's default gateway message has no link; the app adds it, so the email can be paid.
        account = frappe.get_doc("Payment Gateway Account", gateway_account(self.company))
        account.message = "Please click on the link below to make your payment"
        account.save()
        self.assertIn("{{ payment_url }}", account.message)
        _si, pr = self._payment_request()
        pr.set_payment_request_url()  # what a submit that sends the email does first (muted here)
        self.assertIn(erp.pay_link(pr.name), pr.get_message())

    def _open_link(self, pr):
        q = {k: v[0] for k, v in parse_qs(urlparse(erp.pay_link(pr.name)).query).items()}
        self.assertTrue(erp.token_ok(q["request"], q["token"]))
        return erp.checkout_url(pr.name)

    def _webhook(self, reference, status="COMPLETED"):
        body = json.dumps({"event": "payment.completed", "data": {"paymentId": "p_1", "status": status,
                           "checkoutSession": {"id": "cs_1", "reference": reference}}})
        return gw.handle_webhook(body, sign(body), erp.webhook_lookup, erp.apply_to, int(time.time()))

    def test_customer_pays_an_invoice_and_duplicate_makes_one_entry(self):
        si, pr = self._payment_request()
        url = self._open_link(pr)
        self.assertEqual(url, self._open_link(pr))  # reused
        self.assertEqual(len(self.vexpay.created), 1)
        reference = self.vexpay.created[0]["reference"]
        self.assertTrue(reference.startswith("erpn_"))
        self.assertEqual(self._webhook(reference)["http"], 200)
        self._webhook(reference)
        pr.reload()
        si.reload()
        self.assertEqual(pr.status, "Paid")
        self.assertEqual(si.outstanding_amount, 0)
        refs = frappe.get_all("Payment Entry Reference", filters={"reference_name": si.name, "docstatus": 1}, pluck="parent")
        self.assertEqual(len(refs), 1)

    def test_webhook_lost(self):
        si, pr = self._payment_request()
        self._open_link(pr)
        reference = self.vexpay.created[0]["reference"]
        self.vexpay.sessions["cs_1"].update(status="paid", paymentId="p_1")
        self.vexpay.payments["p_1"] = {"id": "p_1", "status": "COMPLETED"}
        frappe.db.set_value(erp.PAYMENT, reference, "modified", frappe.utils.add_to_date(None, minutes=-11), update_modified=False)
        erp.sweep()
        pr.reload()
        self.assertEqual(pr.status, "Paid")
