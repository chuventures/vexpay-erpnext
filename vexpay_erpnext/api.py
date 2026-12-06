import time

import frappe
from frappe import _

from vexpay_erpnext import erp
from vexpay_erpnext import gateway as gw
from vexpay_erpnext.core import vexpay_core as core


@frappe.whitelist(allow_guest=True, methods=["POST"])
def webhook():
    """VEX Pay's signed payment.* webhooks. The core decides the answer: bad JSON 400, not ours or
    unknown 200 with no effect, bad signature 401 with no effect, else applied once under a row lock."""
    raw = frappe.request.get_data(as_text=True) or ""
    header = frappe.get_request_header(core.SIGNATURE_HEADER)
    with erp.as_administrator():
        result = gw.handle_webhook(raw, header, erp.webhook_lookup, erp.apply_to, int(time.time()))
    frappe.local.response.http_status_code = result["http"]
    if result["http"] >= 400:
        frappe.db.rollback()
    return result["body"]


@frappe.whitelist(allow_guest=True, methods=["GET"])
def pay(request=None, token=None):
    """The link in the Payment Request email: opens (or reopens) the VEX Pay checkout."""
    if not erp.token_ok(request, token):
        frappe.respond_as_web_page(_("VEX Pay"), _("This payment link is not valid."), http_status_code=404, indicator_color="red")
        return
    try:
        with erp.as_administrator():
            url = erp.checkout_url(request)
    except gw.VexPayError as err:
        frappe.db.rollback()
        frappe.respond_as_web_page(_("VEX Pay"), _(err.template).format(*err.args_), http_status_code=400, indicator_color="red")
        return
    except core.ApiError as err:
        frappe.db.rollback()
        frappe.log_error(title="VEX Pay: checkout not created", message=f"{request}: {err.error_class} {err.message}")
        frappe.respond_as_web_page(_("VEX Pay"), _("The payment page could not be opened. Try again in a few minutes."), http_status_code=502, indicator_color="red")
        return
    frappe.local.response["type"] = "redirect"
    frappe.local.response["location"] = url
