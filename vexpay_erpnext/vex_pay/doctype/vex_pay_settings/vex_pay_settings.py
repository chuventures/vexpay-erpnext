import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import get_url

from vexpay_erpnext import erp
from vexpay_erpnext import gateway as gw
from vexpay_erpnext.core import vexpay_core as core


class VEXPaySettings(Document):
    """Settings and, for the payments app, the gateway controller (design D1):
    ``payments.utils.get_payment_gateway_controller("VEX Pay")`` returns this single."""

    supported_currencies = list(gw.CURRENCIES)

    def validate(self):
        if self.flags.skip_vexpay_checks:
            return
        rows = []
        for row in self.accounts:
            plain = row.api_key if row.api_key and not erp.is_dummy(row.api_key) else None
            rows.append({
                "row": row,
                "company": row.company,
                "api_key": plain or erp.row_secret(row, "api_key"),
                "key_changed": bool(plain),
                "enabled": bool(row.enabled),
                "webhook_endpoint_id": row.webhook_endpoint_id,
                "webhook_secret": erp.row_secret(row, "webhook_secret"),
            })
            rows[-1]["stored_secret"] = rows[-1]["webhook_secret"]
        try:
            messages = gw.save_accounts(
                rows, get_url(), lambda key: erp.make_client(key, self.api_base_url or None),
                frappe.generate_hash(length=8),
            )
        except gw.VexPayError as err:
            erp.throw(err)
        except core.ApiError as err:
            frappe.throw(_("VEX Pay could not be reached to check the settings ({0}). Try again.").format(err.error_class), title=_("VEX Pay"))
        for r in rows:
            row = r["row"]
            row.webhook_endpoint_id = r.get("webhook_endpoint_id")
            row.webhook_status = _(r.get("webhook_status") or "")
            if r.get("webhook_secret") and r["webhook_secret"] != r["stored_secret"]:
                # Frappe stores Password fields encrypted when the document is saved.
                row.webhook_secret = r["webhook_secret"]
        for template, *args in messages:
            frappe.msgprint(_(template).format(*args), title=_("VEX Pay"), indicator="orange")

    def on_update(self):
        frappe.clear_document_cache(self.doctype, self.name)

    # --- payments app controller ---------------------------------------------------------------

    def validate_transaction_currency(self, currency):
        try:
            gw.check_currency(currency)
        except gw.VexPayError as err:
            erp.throw(err)

    def get_payment_url(self, **kwargs):
        """A link on this site that opens VEX Pay's hosted checkout when the customer clicks it, so the
        emailed link outlives a checkout session. The session is created (or reused) on the click."""
        return erp.pay_link(kwargs.get("reference_docname") or kwargs.get("order_id"))
