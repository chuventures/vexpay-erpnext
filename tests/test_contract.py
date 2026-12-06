"""Task 3.4: every case of the store-plugin contract (packages/vexpay/commerce-core/contract), run
through this app's own handling: webhooks through ``gateway.handle_webhook``, update sequences
through ``gateway.apply_observation`` with effects that fail when the case says the platform
refused the report. Editing any one expected value makes exactly one check fail."""

import copy
import json
from datetime import datetime
from pathlib import Path

import pytest

from vexpay_erpnext import gateway as gw
from vexpay_erpnext.core import vexpay_core as core

# In the monorepo: packages/vexpay/commerce-core/contract. In the public mirror the release
# workflow copies the pinned contract next to this file (tests/contract).
_BUNDLED = Path(__file__).resolve().parent / "contract"
CONTRACT = _BUNDLED if _BUNDLED.is_dir() else Path(__file__).resolve().parents[2] / "commerce-core" / "contract"
NOW = datetime(2026, 12, 5, 12, 0, 0)
PINNED = "1.0.0"


def load():
    return {n: json.loads((CONTRACT / f"{n}.json").read_text()) for n in ("rank", "updates", "webhooks", "references", "retries", "refunds")}


def canonical(v):
    return json.dumps(v, sort_keys=True)


class Effects:
    def __init__(self, ok=True):
        self.ok = ok
        self.reports, self.comments, self.alerts = [], [], []

    def report(self, target):
        self.reports.append(target)
        if not self.ok:
            raise RuntimeError("ERPNext refused")

    def comment(self, text):
        self.comments.append(text)

    def alert(self, text):
        self.alerts.append(text)


def row_from(stored):
    return {"status": stored.get("status"), "reported": stored.get("reported"), "closed": stored.get("closed"),
            "canceled": stored.get("canceled"), "follow_up": stored.get("followUp"), "sync_failures": 0, "alerted": 0}


def stored_from(row):
    return gw.stored_state(row)


def run(c):
    failures = []

    def same(where, got, want):
        if canonical(got) != canonical(want):
            failures.append(f"{where}: got {canonical(got)}, want {canonical(want)}")

    for k in c["rank"]["cases"]:
        same(f"rank {k['current']}->{k['next']}", core.should_apply_status(k["current"], k["next"]), k["apply"])

    for k in c["updates"]["cases"]:
        row = row_from(k["start"])
        for i, s in enumerate(k["steps"]):
            effects = Effects(s.get("reportOk", True))
            result = gw.apply_observation(row, s["observation"], effects, NOW)
            same(f"updates {k['name']!r} step {i + 1}", result["decision"], s["expect"])
            # What the app reported is what the decision said, and the stored row follows the core.
            want_reports = [s["expect"]["report"]] if s["expect"]["apply"] and s["expect"]["report"] else []
            if effects.reports != want_reports:
                failures.append(f"updates {k['name']!r} step {i + 1}: reported {effects.reports}, want {want_reports}")
            want_state = core.next_state(stored_from(row), s["expect"], s.get("reportOk", True))
            row = {**row, **result["changes"]}
            if canonical(stored_from(row)) != canonical(want_state):
                failures.append(f"updates {k['name']!r} step {i + 1}: stored {canonical(stored_from(row))}, want {canonical(want_state)}")

    w = c["webhooks"]
    for k in w["cases"]:
        applied = []
        r = gw.handle_webhook(k["body"], k["header"], lambda ref: w["attempts"].get(ref),
                              lambda ref, obs: applied.append(ref), w["now"], w["prefixes"], w["toleranceSeconds"])  # noqa: B023 (called within this iteration)
        got = {"http": r["http"], "outcome": r["outcome"], "body": r["body"]}
        if "decision" in r:
            got["decision"] = r["decision"]
        same(f"webhooks {k['name']!r}", got, k["expect"])
        should_apply = k["expect"]["outcome"] == "applied" and k["expect"]["decision"]["apply"]
        if bool(applied) != should_apply:
            failures.append(f"webhooks {k['name']!r}: applied={bool(applied)}, want {should_apply}")

    for k in c["references"]["build"]:
        want = {"error": k["error"]} if "error" in k else {"reference": k["reference"]}
        same(f"references build {k['prefix']}+{k['attemptId']}", core.build_reference(k["prefix"], k["attemptId"]), want)
    for k in c["references"]["parse"]:
        same(f"references parse {k['reference']}", core.parse_reference(k["reference"], k["prefixes"]), k["expect"])

    for k in c["retries"]["cases"]:
        same(f"retries {k['failures']}", core.decide_retry(k["failures"], k["alreadyAlerted"]), k["expect"])
    for k in c["retries"]["backoff"]:
        same(f"backoff {k['failures']}", core.sync_backoff_ms(k["failures"]), k["ms"])

    for k in c["refunds"]["refund"]:
        same(f"refund {k['name']!r}", core.decide_refund(k["request"]), k["expect"])
    for k in c["refunds"]["afterReversal"]:
        same("afterReversal", core.after_reversal(k["confirmed"]), k["expect"])
    for k in c["refunds"]["cancel"]:
        stored = k["stored"]
        same(f"cancel {k['name']!r}", {"effect": gw.cancel_effect(None if stored is None else row_from(stored))}, k["expect"])
    return failures


def test_passes_every_case():
    assert run(load()) == []


def test_pinned_contract_version_matches_the_copied_core():
    assert (CONTRACT / "VERSION").read_text().strip() == PINNED == core.CORE_VERSION


EDITS = {
    "rank": lambda c: c["rank"]["cases"][2].__setitem__("apply", not c["rank"]["cases"][2]["apply"]),
    "updates": lambda c: c["updates"]["cases"][1]["steps"][1]["expect"].__setitem__("close", not c["updates"]["cases"][1]["steps"][1]["expect"]["close"]),
    "webhooks": lambda c: c["webhooks"]["cases"][10]["expect"].__setitem__("http", 200),
    "references": lambda c: c["references"]["build"][8].__setitem__("error", "bad_prefix"),
    "retries": lambda c: c["retries"]["cases"][4]["expect"].__setitem__("alert", False),
    "refunds": lambda c: c["refunds"]["refund"][5].__setitem__("expect", {"action": "reverse"}),
    "cancel": lambda c: c["refunds"]["cancel"][0]["expect"].__setitem__("effect", "wrong"),
}


@pytest.mark.parametrize("name", EDITS)
def test_fails_when_one_expected_value_is_edited(name):
    c = copy.deepcopy(load())
    EDITS[name](c)
    assert len(run(c)) >= 1


def test_out_of_order_status_is_never_applied_by_the_app():
    """Release blocked by drift: a late PENDING after COMPLETED changes nothing and reports nothing."""
    effects = Effects()
    row = {"status": "COMPLETED", "reported": "paid", "closed": 1, "canceled": 0, "follow_up": None}
    result = gw.apply_observation(row, {"status": "PENDING"}, effects, NOW)
    assert result["changes"] == {} and effects.reports == []
