"""A small in-memory stand-in for the parts of Frappe that erp.py and api.py use, so their glue
runs without a bench. It is not Frappe: the Frappe tests in vexpay_erpnext/tests run on a bench."""

import sys
import types
from datetime import datetime


class Row(dict):
    __getattr__ = dict.get

    def __setattr__(self, key, value):
        self[key] = value


class Throw(Exception):
    pass


class PaymentRequest(Row):
    def __init__(self, world, **kw):
        super().__init__(**kw)
        object.__setattr__(self, "world", world)

    def run_method(self, method, *args):
        assert method == "on_payment_authorized" and args == ("Completed",)
        assert self.world.frappe.session.user == "Administrator"
        if self.world.fail_payment_entry:
            raise Throw("Account missing")
        # ERPNext's set_as_paid: makes and submits the Payment Entry, which marks the request Paid.
        self.world.payment_entries.append({"payment_request": self["name"], "amount": self["grand_total"]})
        self["status"] = "Paid"
        self.world.tables["Payment Request"][self["name"]]["status"] = "Paid"

    def add_comment(self, kind, text):
        self.world.comments.append((self["name"], text))


class DB:
    def __init__(self, world):
        self.world = world
        self.locks = []
        self.commits = 0

    def _table(self, doctype):
        return self.world.tables.setdefault(doctype, {})

    def exists(self, doctype, name):
        if isinstance(name, dict):
            return any(all(r.get(k) == v for k, v in name.items()) for r in self._table(doctype).values())
        return name in self._table(doctype)

    def get_value(self, doctype, name, fields, as_dict=False, for_update=False):
        row = self._table(doctype).get(name)
        if row is None:
            return None
        if for_update:
            self.locks.append((doctype, name))
        if isinstance(fields, (list, tuple)):
            out = Row({f: row.get(f) for f in fields})
            return out if as_dict else tuple(out.values())
        return row.get(fields)

    def set_value(self, doctype, name, field, value=None, update_modified=True):
        row = self._table(doctype)[name]
        row.update(field if isinstance(field, dict) else {field: value})
        if update_modified and not (isinstance(field, str) and field == "modified"):
            row["modified"] = self.world.now

    def get_all(self, doctype, filters=None, fields=None, order_by=None, limit=None, pluck=None):
        rows = [r for r in self._table(doctype).values() if self._match(r, filters or {})]
        if order_by:
            key, _, direction = order_by.partition(" ")
            rows.sort(key=lambda r: (r.get(key) is None, r.get(key)), reverse=direction.strip() == "desc")
        rows = rows[:limit] if limit else rows
        if pluck:
            return [r[pluck] for r in rows]
        return [Row({f: r.get(f) for f in fields}) if fields else Row(r) for r in rows]

    @staticmethod
    def _match(row, filters):
        for key, cond in filters.items():
            value = row.get(key)
            if isinstance(cond, list):
                op, arg = cond
                if op == "is":
                    if (arg == "set") != bool(value):
                        return False
                elif op == "<" and (value is None or not value < arg):
                    return False
                elif op == "<=" and (value is None or not value <= arg):
                    return False
            elif value != cond:
                return False
        return True

    def sql(self, query, *args):
        if "for update" in query:
            self.locks.append(("sql", args))
        return []

    def commit(self):
        self.commits += 1

    def rollback(self, save_point=None):
        pass

    def savepoint(self, name):
        pass


class World:
    def __init__(self):
        self.now = datetime(2026, 12, 5, 12, 0, 0)
        self.tables = {}
        self.passwords = {}
        self.payment_entries = []
        self.comments = []
        self.errors = []
        self.pages = []
        self.fail_payment_entry = False
        self.request_body = ""
        self.request_headers = {}
        self.accounts = []
        self.frappe = self._build()

    def _build(self):
        world = self
        frappe = types.ModuleType("frappe")
        frappe.db = DB(world)
        frappe.session = Row(user="Guest")
        frappe.local = types.SimpleNamespace(site="erp.example.com", response=Row(), conf={})
        frappe.form_dict = Row()
        frappe.flags = Row()
        frappe._ = lambda text: text
        frappe.ValidationError = Throw
        frappe.PermissionError = Throw

        def throw(msg, title=None, **kw):
            raise Throw(msg)

        frappe.throw = throw
        frappe.set_user = lambda user: frappe.session.__setitem__("user", user)
        frappe.log_error = lambda title=None, message=None, **kw: world.errors.append((title, message))
        frappe.whitelist = lambda **kw: (lambda fn: fn)
        frappe.request = types.SimpleNamespace(get_data=lambda as_text=False: world.request_body)
        frappe.get_request_header = lambda name: world.request_headers.get(name)
        frappe.respond_as_web_page = lambda title, html, http_status_code=None, **kw: world.pages.append((http_status_code, html))
        frappe.generate_hash = lambda length=10: "h" * length

        settings = Row(api_base_url="https://api.example.test", accounts=world.accounts)
        settings.get_password = lambda field, raise_exception=True: world.passwords.get(("VEX Pay Settings", "VEX Pay Settings", field))
        frappe.get_cached_doc = lambda doctype: settings
        frappe.get_single = lambda doctype: settings

        def get_doc(doctype, name=None):
            if isinstance(doctype, dict):
                data = Row(doctype)
                doc = Row(data)

                def insert(ignore_permissions=False):
                    data.setdefault("name", data.get("reference"))
                    data["modified"] = world.now
                    world.tables.setdefault(data["doctype"], {})[data["name"]] = data
                    doc.update(data)
                    return doc

                def db_set(values):
                    frappe.db.set_value(data["doctype"], data["name"], values)

                doc.insert = insert
                doc.db_set = db_set
                return doc
            if doctype == "Payment Request":
                return PaymentRequest(world, **world.tables["Payment Request"][name])
            raise KeyError(doctype)

        frappe.get_doc = get_doc
        frappe.get_all = frappe.db.get_all

        utils = types.ModuleType("frappe.utils")
        utils.get_url = lambda path="": "https://erp.example.com" + (path or "")
        utils.now_datetime = lambda: world.now
        password = types.ModuleType("frappe.utils.password")
        password.get_decrypted_password = lambda doctype, name, field, raise_exception=True: world.passwords.get((doctype, name, field))
        model = types.ModuleType("frappe.model")
        document = types.ModuleType("frappe.model.document")
        document.Document = Row
        frappe.utils = utils
        frappe.model = model
        self.modules = {"frappe": frappe, "frappe.utils": utils, "frappe.utils.password": password,
                        "frappe.model": model, "frappe.model.document": document}
        return frappe

    def install(self):
        self._forget_app_modules()
        sys.modules.update(self.modules)

    @staticmethod
    def _forget_app_modules():
        package = sys.modules.get("vexpay_erpnext")
        for name in ("erp", "api"):
            sys.modules.pop(f"vexpay_erpnext.{name}", None)
            if package is not None and hasattr(package, name):
                delattr(package, name)

    def uninstall(self):
        for name in self.modules:
            sys.modules.pop(name, None)
        self._forget_app_modules()
