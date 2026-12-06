import secrets

import frappe
from frappe import _

from vexpay_erpnext.gateway import GATEWAY


def missing_apps(installed):
    return [app for app in ("payments", "erpnext") if app not in installed]


def before_install():
    # required_apps normally installs these first; this names them if a bench skipped that step.
    missing = missing_apps(frappe.get_installed_apps())
    if missing:
        frappe.throw(
            _("VEX Pay needs the {0} app on this site. Install it first, for example: bench get-app {1} && bench --site {2} install-app {1}").format(
                ", ".join(missing), missing[0], frappe.local.site
            ),
            title=_("Missing app"),
        )


def after_install():
    from payments.utils import create_payment_gateway

    # No controller: payments.utils.get_payment_gateway_controller then returns the
    # "VEX Pay Settings" single, which is the controller (design D1).
    create_payment_gateway(GATEWAY)
    settings = frappe.get_single("VEX Pay Settings")
    if not settings.get_password("link_secret", raise_exception=False):
        settings.link_secret = secrets.token_hex(32)
    settings.flags.ignore_mandatory = True
    settings.flags.skip_vexpay_checks = True
    settings.save(ignore_permissions=True)


def before_uninstall():
    # Past Payment Entries and Payment Requests stay as they are. The gateway record goes only when
    # no Payment Gateway Account points at it (past Payment Requests link to those accounts).
    if frappe.db.exists("Payment Gateway", GATEWAY) and not frappe.db.exists(
        "Payment Gateway Account", {"payment_gateway": GATEWAY}
    ):
        frappe.delete_doc("Payment Gateway", GATEWAY, ignore_permissions=True)
