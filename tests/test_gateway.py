import json
from datetime import datetime, timedelta

import pytest

from vexpay_erpnext import __version__
from vexpay_erpnext import gateway as gw
from vexpay_erpnext.core import vexpay_core as core

NOW = datetime(2026, 12, 5, 12, 0, 0)


def transport_with(answers):
    """answers: list of (status, body) returned in order; records every request."""
    sent = []

    def transport(method, url, headers, body):
        sent.append({"method": method, "url": url, "headers": headers, "body": json.loads(body) if body else None})
        status, payload = answers.pop(0)
        return status, {}, json.dumps(payload)

    return transport, sent


def test_vexpay_client_header_names_the_app_and_erpnext_version():
    transport, sent = transport_with([(200, {"id": "p_1"})])
    gw.make_client("vxp_test_k", "15.45.2", "https://api.example.test", transport).get_payment("p_1")
    header = json.loads(sent[0]["headers"]["VexPay-Client"])
    assert header["sdk"] == "vexpay-erpnext"
    assert header["sdkVersion"] == __version__
    assert header["runtime"] == "python"
    assert header["app"] == {"name": "erpnext", "version": "15.45.2"}


def test_an_odd_erpnext_version_is_dropped_not_fatal():
    client = gw.make_client("k", "version 16 beta", "https://api.example.test", transport_with([])[0])
    assert json.loads(client.client_header)["app"] == {"name": "erpnext"}


@pytest.mark.parametrize("currency", ["EUR", "", None, "COP"])
def test_unsupported_currency(currency):
    with pytest.raises(gw.VexPayError, match="not supported"):
        gw.check_currency(currency)


def test_usd_and_ves_are_accepted():
    assert gw.check_currency("usd") == "USD"
    assert gw.check_currency("VES") == "VES"


def test_reference_is_site_hash_plus_request_and_never_truncated():
    ref = gw.reference_for("erp.example.com", "ACC-PRQ-2026-00001")
    assert ref == "erpn_" + gw.site_hash("erp.example.com") + "_ACC-PRQ-2026-00001"
    assert gw.reference_for("erp.example.com", "ACC-PRQ-2026-00001", 2).endswith("-00001-2")
    assert gw.reference_for("a.example.com", "X") != gw.reference_for("b.example.com", "X")
    with pytest.raises(gw.VexPayError, match="too long"):
        gw.reference_for("erp.example.com", "P" * 60)
    with pytest.raises(gw.VexPayError, match="characters"):
        gw.reference_for("erp.example.com", "PR 0001/2026")


def test_session_params_usd_and_exact_ves():
    usd = gw.session_params(amount="25.5", currency="USD", reference="erpn_x_1", description="Co · Factura 1",
                            return_url="https://erp.example.com/vexpay_return?x=1", metadata={"a": "b"})
    assert usd["amountUsd"] == 25.5 and "amountVes" not in usd
    assert usd["successUrl"] == usd["cancelUrl"] == "https://erp.example.com/vexpay_return?x=1"
    assert usd["expiresInMinutes"] == gw.SESSION_MINUTES
    ves = gw.session_params(amount=1234.565, currency="VES", reference="erpn_x_1", description="d",
                            return_url="http://erp.lan/x", metadata={})
    assert ves["amountVes"] == 1234.57 and "amountUsd" not in ves
    assert "successUrl" not in ves  # not https: left out rather than refused
    with pytest.raises(gw.VexPayError):
        gw.session_params(amount=0, currency="USD", reference="r", description="d", return_url=None, metadata={})


def test_session_is_reused_while_open():
    open_row = {"session_url": "https://pay/x", "status": None, "closed": 0, "canceled": 0, "session_expires_at": NOW + timedelta(minutes=30)}
    assert gw.session_reusable(open_row, NOW)
    assert not gw.session_reusable({**open_row, "session_expires_at": NOW + timedelta(minutes=1)}, NOW)
    assert not gw.session_reusable({**open_row, "status": "CANCELED"}, NOW)
    assert not gw.session_reusable({**open_row, "closed": 1}, NOW)
    assert not gw.session_reusable({**open_row, "session_url": None}, NOW)


def test_pay_link_token():
    token = gw.pay_link_token("s3cret", "ACC-PRQ-1")
    assert gw.pay_link_token_ok("s3cret", "ACC-PRQ-1", token)
    assert not gw.pay_link_token_ok("s3cret", "ACC-PRQ-2", token)
    assert not gw.pay_link_token_ok("s3cret", "ACC-PRQ-1", None)


@pytest.mark.parametrize("url,public", [
    ("https://erp.example.com", True), ("http://localhost:8000", False), ("http://127.0.0.1", False),
    ("http://site1.localhost:8000", False), ("http://192.168.1.5", False), ("https://erp.local", False),
    ("http://10.0.0.2:8000", False), ("https://203.0.113.9", False), ("https://8.8.8.8", True),
])
def test_public_url(url, public):
    assert gw.is_public_url(url) is public


def test_key_check_404_valid_401_invalid():
    ok = gw.make_client("k", None, "https://api.example.test", transport_with([(404, {"message": "Not found"})])[0])
    bad = gw.make_client("k", None, "https://api.example.test", transport_with([(401, {"message": "Invalid API key"})])[0])
    assert gw.key_is_valid(ok) is True
    assert gw.key_is_valid(bad) is False
    down = gw.make_client("k", None, "https://api.example.test", transport_with([(503, {"message": "down"})])[0])
    with pytest.raises(core.ApiError):
        gw.key_is_valid(down)


def test_observation_from_session():
    def client(payment):
        return gw.make_client("k", None, "https://api.example.test", transport_with([(200, payment)])[0])

    paid = gw.observation_from_session(client({"status": "COMPLETED"}), {"status": "paid", "paymentId": "p1"})
    assert gw.contract_observation(paid) == {"status": "COMPLETED"} and paid["paymentId"] == "p1"
    under = gw.observation_from_session(client({"status": "COMPLETED", "failureCode": "UNDERPAID"}), {"status": "paid", "paymentId": "p1"})
    assert gw.contract_observation(under) == {"status": "COMPLETED", "underpaid": True}
    rev = gw.observation_from_session(client({"status": "REVERSED"}), {"status": "paid", "paymentId": "p1"})
    assert gw.contract_observation(rev) == {"status": "REVERSED"}
    none = gw.make_client("k", None, "https://api.example.test", transport_with([])[0])
    assert gw.contract_observation(gw.observation_from_session(none, {"status": "expired"})) == {"status": "EXPIRED", "sessionClosed": True}
    assert gw.observation_from_session(none, {"status": "open"}) is None
    assert gw.observation_from_session(none, {"status": "processing"}) is None


class Effects:
    def __init__(self, fail=False):
        self.fail, self.reports, self.comments, self.alerts = fail, [], [], []

    def report(self, target):
        self.reports.append(target)
        if self.fail:
            raise RuntimeError("Payment Entry could not be made: account missing")

    def comment(self, text):
        self.comments.append(text)

    def alert(self, text):
        self.alerts.append(text)


OPEN = {"status": None, "reported": "none", "closed": 0, "canceled": 0, "follow_up": None, "sync_failures": 0, "alerted": 0}


def test_completed_reports_paid_once():
    e = Effects()
    first = gw.apply_observation(OPEN, {"status": "COMPLETED", "paymentId": "p1"}, e, NOW)
    assert e.reports == ["paid"]
    row = {**OPEN, **first["changes"]}
    assert row["reported"] == "paid" and row["closed"] == 1 and row["payment_id"] == "p1"
    second = gw.apply_observation(row, {"status": "COMPLETED"}, e, NOW)
    assert e.reports == ["paid"]  # duplicate completed event: no second Payment Entry
    assert second["changes"]["reported"] == "paid"


def test_underpaid_comments_and_does_not_pay():
    e = Effects()
    out = gw.apply_observation(OPEN, {"status": "COMPLETED", "underpaid": True}, e, NOW, {"usdAmount": 20, "vesAmount": 7300.5})
    assert e.reports == []
    assert out["changes"]["follow_up"] == "underpaid" and out["changes"]["status"] == "UNDERPAID"
    assert "Bs 7,300.50" in e.comments[0] and "US$ 20.00" in e.comments[0]


@pytest.mark.parametrize("text", [gw.follow_up_text("underpaid", {"usdAmount": 1}), gw.follow_up_text("paid_after_cancel"), *gw.REPORT_TEXT.values()])
def test_comments_name_no_bank_or_processor(text):
    lowered = text.lower()
    for word in ("banco", "bank", "r4", "bnc", "sofitasa", "mercantil", "banesco", "0xprocessing", "wava", "processor"):
        assert word not in lowered


def test_failed_report_is_retried_by_the_core_schedule_then_alerted_once():
    e = Effects(fail=True)
    row = dict(OPEN)
    for i in range(1, core.MAX_SYNC_FAILURES + 1):
        out = gw.apply_observation(row, {"status": "COMPLETED"}, e, NOW)
        row = {**row, **out["changes"]}
        assert row["sync_failures"] == i and row["reported"] == "none"
    assert row["next_sync_at"] is None and len(e.alerts) == 1
    out = gw.apply_observation({**row, "sync_failures": 0}, {"status": "COMPLETED"}, Effects(), NOW)
    assert out["changes"]["reported"] == "paid" and out["changes"]["sync_failures"] == 0


def test_first_retry_after_five_minutes():
    out = gw.apply_observation(OPEN, {"status": "COMPLETED"}, Effects(fail=True), NOW)
    assert out["changes"]["next_sync_at"] == NOW + timedelta(minutes=5)


def test_due_for_sweep():
    base = {"session_id": "cs_1", "closed": 0, "modified": NOW - timedelta(minutes=11), "sync_failures": 0, "next_sync_at": None}
    assert gw.due_for_sweep(base, NOW)
    assert not gw.due_for_sweep({**base, "modified": NOW - timedelta(minutes=5)}, NOW)
    assert not gw.due_for_sweep({**base, "closed": 1}, NOW)
    assert gw.due_for_sweep({**base, "closed": 1, "next_sync_at": NOW - timedelta(seconds=1), "sync_failures": 2}, NOW)
    assert not gw.due_for_sweep({**base, "closed": 1, "next_sync_at": NOW, "sync_failures": core.MAX_SYNC_FAILURES}, NOW)
    assert not gw.due_for_sweep({**base, "session_id": None}, NOW)


def test_cancel_effect():
    assert gw.cancel_effect(OPEN) == "cancel"
    assert gw.cancel_effect({**OPEN, "canceled": 1}) == "none"
    assert gw.cancel_effect(None) == "none"


def test_gateway_account_message_gets_the_pay_link_once():
    default = "Please click on the link below to make your payment"
    with_link = gw.with_pay_link(default)
    assert with_link.startswith(default)
    assert '<a href="{{ payment_url }}">Pay with VEX Pay</a>' in with_link
    assert gw.with_pay_link(with_link) == with_link
    assert gw.with_pay_link(None, "Pagar con VEX Pay") == '<p><a href="{{ payment_url }}">Pagar con VEX Pay</a></p>'
    own = 'Hola {{ doc.customer }}: <a href="{{ payment_url }}">paga aquí</a>'
    assert gw.with_pay_link(own) == own


def test_a_reinstalled_site_with_the_same_name_gets_new_references():
    # Its Payment Request numbers start again; the same reference would be a reused Idempotency-Key (409).
    first = gw.reference_for("erp.example.com", "ACC-PRQ-2026-00001", 1, "secret-of-install-1")
    again = gw.reference_for("erp.example.com", "ACC-PRQ-2026-00001", 1, "secret-of-install-2")
    assert first != again and first.startswith("erpn_") and again.endswith("_ACC-PRQ-2026-00001")
    assert gw.reference_for("erp.example.com", "ACC-PRQ-2026-00001", 1, "secret-of-install-1") == first
