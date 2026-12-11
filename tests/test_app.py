import json
import sys
from pathlib import Path

import pytest

from fake_frappe import Throw, World

APP = Path(__file__).resolve().parents[1] / "vexpay_erpnext"


def test_hooks_require_payments_and_run_the_check_every_10_minutes():
    from vexpay_erpnext import hooks

    assert hooks.required_apps == ["payments", "erpnext"]
    assert hooks.scheduler_events == {"cron": {"*/10 * * * *": ["vexpay_erpnext.erp.sweep"]}}
    assert hooks.doc_events["Payment Request"]["on_cancel"] == "vexpay_erpnext.erp.on_payment_request_cancel"
    assert hooks.doc_events["Payment Gateway Account"]["validate"] == "vexpay_erpnext.erp.on_gateway_account_validate"
    # erpnext.setup.utils.before_tests is gone in v16; the app's own hook works on v15 and v16.
    assert hooks.before_tests == "vexpay_erpnext.tests.setup.before_tests"


def test_install_stops_and_names_the_missing_app():
    world = World()
    world.install()
    sys.modules.pop("vexpay_erpnext.install", None)
    try:
        from vexpay_erpnext import install

        world.frappe.get_installed_apps = lambda: ["frappe", "erpnext"]
        with pytest.raises(Throw, match="payments"):
            install.before_install()
        world.frappe.get_installed_apps = lambda: ["frappe", "erpnext", "payments"]
        install.before_install()
    finally:
        sys.modules.pop("vexpay_erpnext.install", None)
        world.uninstall()


def test_doctypes_are_in_the_vex_pay_module_with_secrets_in_password_fields():
    doctypes = {p.stem: json.loads(p.read_text()) for p in (APP / "vex_pay" / "doctype").glob("*/*.json")}
    assert set(doctypes) == {"vex_pay_settings", "vex_pay_company_account", "vex_pay_payment"}
    for d in doctypes.values():
        assert d["module"] == "VEX Pay"
    fields = {f["fieldname"]: f for f in doctypes["vex_pay_company_account"]["fields"]}
    assert fields["api_key"]["fieldtype"] == fields["webhook_secret"]["fieldtype"] == "Password"
    assert doctypes["vex_pay_settings"]["issingle"] == 1
    assert doctypes["vex_pay_payment"]["autoname"] == "field:reference"
    assert (APP / "modules.txt").read_text().strip() == "VEX Pay"


def test_the_core_copy_is_the_shared_one():
    manifest = json.loads((APP / "core" / ".vexpay-core.json").read_text())
    assert manifest["language"] == "python" and manifest["files"] == ["vexpay_core.py"]
