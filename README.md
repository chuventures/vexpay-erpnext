<img src="logo.png" alt="VEX Pay" width="96" height="96">

# VEX Pay for ERPNext

A Frappe app (`vexpay_erpnext`) that adds **VEX Pay** as a payment gateway to ERPNext v15 and v16.
VEX Pay takes payments in Venezuela, in bolívares and USDT. Your customers pay a Payment Request
(the payment link emailed with a Sales Invoice or Sales Order) on VEX Pay's hosted checkout; when
VEX Pay reports the payment, ERPNext records the Payment Entry against the invoice or order.

- Currencies: USD and VES (a VES request is charged as that exact bolívar amount).
- One VEX Pay API key per company.
- The webhook is registered when you save the settings on a public site URL; a check every
  10 minutes follows payments whose webhook didn't arrive.
- Refunds are recorded by hand in ERPNext (the gateway framework has no refund hook).

Version 0.1.0 is a beta: try it with a Test key before you take live payments.

Full guide: **https://docs.vexpay.app/erpnext**

## Requirements

- ERPNext v15 or v16 (Frappe v15 or v16), self-hosted bench.
- Frappe's [`payments`](https://github.com/frappe/payments) app on the same site.
- A VEX Pay account with an API key (a Test key to start).

## Install

```bash
bench get-app payments          # if the bench doesn't have it yet
bench --site <site> install-app payments
bench get-app https://github.com/chuventures/vexpay-erpnext
bench --site <site> install-app vexpay_erpnext
bench restart                   # production benches: load the app and its scheduled check
```

Branches `version-15` and `version-16` follow the latest release for each ERPNext version.

## Setup

1. Open **VEX Pay Settings** and add a row per company with its VEX Pay API key, then save. The key
   is checked and the webhook is registered with VEX Pay.
2. Create a **Payment Gateway Account**: gateway **VEX Pay**, the account where VEX Pay payments are
   recorded, and the currency (USD or VES). One per company and currency. Its **Default Payment
   Request Message** is the email your customer gets; on save the app adds a "Pay with VEX Pay" link
   (`{{ payment_url }}`) when the message has none.
3. Create a Payment Request for a Sales Invoice with that gateway account, open its link and pay
   with the test checkout. The request becomes Paid and its Payment Entry appears.
4. When your VEX Pay account is approved for live payments, replace the Test key with the Live key
   and save again.

## Development

```bash
uv run --with pytest --with requests pytest -q            # pure-Python tests, no bench needed
uvx ruff@0.17.6 check .                                   # lint
bench --site <site> set-config allow_tests true
bench --site <site> run-tests --app vexpay_erpnext        # Frappe tests, on a bench with erpnext and payments
scripts/bench-docker.sh 15                                # or: a fresh ERPNext v15 (or 16) bench in Docker, then the Frappe tests
```

`vexpay_erpnext/core/vexpay_core.py` is VEX Pay's shared Python core and `tests/contract/` the
shared contract fixtures; both are copied in on release and must not be edited here.

## Contributing

This repository is a read-only mirror of VEX Pay's internal repository; each release replaces its
contents. Issues are welcome; pull requests can't be merged here, but we read them.

## License

MIT, see [LICENSE](LICENSE).
