import frappe
from frappe import _

from vexpay_erpnext import erp

no_cache = 1


def get_context(context):
    """Where VEX Pay sends the customer back. It only shows the request's state: the payment is
    recorded by the webhook or the scheduled check, never by this page."""
    request = frappe.form_dict.get("request")
    context.no_cache = 1
    context.title = _("Payment")
    state = erp.payment_request_state(request) if erp.token_ok(request, frappe.form_dict.get("token")) else None
    if not state:
        context.state = "unknown"
        context.message = _("We couldn't find this payment request.")
    elif state.status == "Paid":
        context.state = "paid"
        context.message = _("Payment received. Thank you!")
    else:
        context.state = "waiting"
        context.message = _("If you already paid, VEX Pay is confirming your payment. This page will show it once it is recorded; you can close it.")
    return context
