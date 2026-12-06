app_name = "vexpay_erpnext"
app_title = "VEX Pay"
app_publisher = "Chu Ventures"
app_description = "VEX Pay payment gateway for ERPNext: customers pay Payment Requests on VEX Pay's hosted checkout."
app_email = "soporte@vexpay.app"
app_license = "mit"

# `bench install-app` installs these first and stops, naming the app, when one isn't in the bench.
required_apps = ["payments", "erpnext"]

before_install = "vexpay_erpnext.install.before_install"
after_install = "vexpay_erpnext.install.after_install"
before_uninstall = "vexpay_erpnext.install.before_uninstall"

# `bench run-tests --app vexpay_erpnext` runs only this app's before_tests hooks: complete ERPNext's
# setup wizard (countries, currencies, a company) like the payments app does. Tests only.
before_tests = "erpnext.setup.utils.before_tests"

doc_events = {
    "Payment Request": {
        "on_cancel": "vexpay_erpnext.erp.on_payment_request_cancel",
    },
}

# D4: re-read quiet VEX Pay payments every 10 minutes.
scheduler_events = {
    "cron": {
        "*/10 * * * *": ["vexpay_erpnext.erp.sweep"],
    },
}
