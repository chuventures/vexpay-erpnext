"""Task 2.1/2.2 logic: key validation, one row per company, webhook registration on save."""

import json

import pytest

from vexpay_erpnext import gateway as gw

SITE = "https://erp.example.com"


class FakeVexPay:
    """Tenants by API key; records calls."""

    def __init__(self, keys):
        self.keys = set(keys)
        self.endpoints = {}
        self.calls = []

    def client(self, key):
        def transport(method, url, headers, body):
            path = url.split("api.example.test", 1)[1]
            self.calls.append((method, path, headers["x-api-key"]))
            if headers["x-api-key"] not in self.keys:
                return 401, {}, json.dumps({"message": "Invalid API key"})
            if method == "GET" and path.startswith("/v1/checkout/sessions/"):
                return 404, {}, json.dumps({"message": "Not found"})
            if method == "POST" and path == "/v1/webhooks":
                eid = f"we_{len(self.endpoints) + 1}"
                self.endpoints[eid] = {"tenant": headers["x-api-key"], **json.loads(body)}
                return 201, {}, json.dumps({"id": eid, "secret": f"whsec_{eid}"})
            if method == "PATCH" and path.startswith("/v1/webhooks/"):
                eid = path.rsplit("/", 1)[1]
                if self.endpoints.get(eid, {}).get("tenant") != headers["x-api-key"]:
                    return 404, {}, json.dumps({"message": "Not found"})
                self.endpoints[eid].update(json.loads(body))
                return 200, {}, json.dumps({"id": eid})
            return 500, {}, "{}"

        return gw.make_client(key, "16.0.0", "https://api.example.test", transport)


def row(company, key, **kw):
    return {"company": company, "api_key": key, "key_changed": True, "enabled": True,
            "webhook_endpoint_id": None, "webhook_secret": None, **kw}


def test_invalid_key_is_refused():
    vp = FakeVexPay({"good"})
    with pytest.raises(gw.VexPayError, match="not valid"):
        gw.save_accounts([row("Acme", "bad")], SITE, vp.client, "s1")
    assert vp.endpoints == {}


def test_two_companies_each_get_their_own_endpoint():
    vp = FakeVexPay({"key_a", "key_b"})
    rows = [row("Acme", "key_a"), row("Beta", "key_b")]
    assert gw.save_accounts(rows, SITE, vp.client, "s1") == []
    assert [r["webhook_endpoint_id"] for r in rows] == ["we_1", "we_2"]
    assert [r["webhook_secret"] for r in rows] == ["whsec_we_1", "whsec_we_2"]
    assert vp.endpoints["we_1"]["tenant"] == "key_a" and vp.endpoints["we_2"]["tenant"] == "key_b"
    assert vp.endpoints["we_1"]["url"] == SITE + "/api/method/vexpay_erpnext.api.webhook"
    assert vp.endpoints["we_1"]["events"] == gw.WEBHOOK_EVENTS


def test_resave_updates_instead_of_duplicating():
    vp = FakeVexPay({"key_a"})
    rows = [row("Acme", "key_a")]
    gw.save_accounts(rows, SITE, vp.client, "s1")
    rows[0]["key_changed"] = False
    gw.save_accounts(rows, SITE, vp.client, "s2")
    assert list(vp.endpoints) == ["we_1"]
    assert rows[0]["webhook_secret"] == "whsec_we_1"
    assert ("PATCH", "/v1/webhooks/we_1", "key_a") in vp.calls
    assert vp.endpoints["we_1"]["isActive"] is True


def test_new_key_for_another_account_creates_a_new_endpoint():
    vp = FakeVexPay({"key_a", "key_b"})
    rows = [row("Acme", "key_a")]
    gw.save_accounts(rows, SITE, vp.client, "s1")
    rows[0].update(api_key="key_b", key_changed=True)
    gw.save_accounts(rows, SITE, vp.client, "s2")
    assert rows[0]["webhook_endpoint_id"] == "we_2" and rows[0]["webhook_secret"] == "whsec_we_2"


def test_localhost_skips_registration_with_a_message():
    vp = FakeVexPay({"key_a"})
    rows = [row("Acme", "key_a")]
    messages = gw.save_accounts(rows, "http://localhost:8000", vp.client, "s1")
    assert vp.endpoints == {}
    assert rows[0]["webhook_status"].startswith("Not registered")
    assert len(messages) == 1 and "10 minutes" in messages[0][0]
    assert ("GET", "/v1/checkout/sessions/" + gw.KEY_CHECK_SESSION, "key_a") in vp.calls  # key still checked


def test_same_company_twice_is_refused():
    with pytest.raises(gw.VexPayError, match="twice"):
        gw.save_accounts([row("Acme", "a"), row("Acme", "b")], SITE, FakeVexPay({"a", "b"}).client, "s1")


def test_two_companies_on_one_account_share_one_endpoint():
    vp = FakeVexPay({"key_a"})
    rows = [row("Acme", "key_a"), row("Acme Store", "key_a")]
    gw.save_accounts(rows, SITE, vp.client, "s1")
    assert list(vp.endpoints) == ["we_1"]
    assert rows[1]["webhook_secret"] == rows[0]["webhook_secret"]


def test_disabled_row_is_not_checked_or_registered():
    vp = FakeVexPay(set())
    rows = [row("Acme", "whatever", enabled=False)]
    gw.save_accounts(rows, SITE, vp.client, "s1")
    assert vp.calls == []
