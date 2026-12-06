from frappe.model.document import Document


class VEXPayPayment(Document):
    """One VEX Pay checkout attempt for a Payment Request, named by its reference (design D3).
    Written only by the app (erp.py), never by hand."""

    pass
