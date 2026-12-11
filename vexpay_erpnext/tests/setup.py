"""`before_tests` hook (tests only): completes the setup wizard on a fresh test site.

`bench run-tests --app vexpay_erpnext` runs only this app's `before_tests` hooks. ERPNext v15 has
`erpnext.setup.utils.before_tests` for this; v16 removed it (its own suites bootstrap their data when
`erpnext.tests.utils` is imported), so the app completes the wizard itself, the way v15's hook does,
through Frappe's `setup_complete`, which both versions have.
"""

import frappe
from frappe.utils import now_datetime


def before_tests():
    frappe.clear_cache()
    if not frappe.db.a_row_exists("Company"):
        from frappe.desk.page.setup_wizard.setup_wizard import setup_complete

        year = now_datetime().year
        setup_complete({
            "currency": "USD",
            "full_name": "Test User",
            "company_name": "Wind Power LLC",
            "timezone": "America/Caracas",
            "company_abbr": "WP",
            "industry": "Manufacturing",
            "country": "United States",
            "fy_start_date": f"{year}-01-01",
            "fy_end_date": f"{year}-12-31",
            "language": "english",
            "company_tagline": "Testing",
            "email": "test@example.com",
            "password": "test",
            "chart_of_accounts": "Standard",
        })
    frappe.db.commit()
