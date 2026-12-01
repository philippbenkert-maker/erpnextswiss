# Copyright (c) 2024, libracore and contributors
# For license information, please see license.txt
#
# Data provider for Google Looker Studio / libracore looker connector
#
from urllib.parse import unquote

import frappe
from frappe.model import get_permitted_fields

SENSITIVE_DOCTYPES = {
    "User", "DocPerm", "Custom DocPerm", "User Permission", "Error Log", "Single",
    "Role", "DocType", "GL Entry", "Stock Ledger Entry", "Email Account", "Email Domain",
}

SALES_DATE_FIELDS = {
    "Sales Order": "transaction_date",
    "Delivery Note": "posting_date",
    "Sales Invoice": "posting_date",
}

CUSTOMER_FIELDS = {
    "customer_customer_group": "customer_group",
    "customer_territory": "territory",
}


def _readable_columns(doctype):
    meta = frappe.get_meta(doctype)
    permitted = set(get_permitted_fields(doctype, permission_type="read", ignore_virtual=True))
    return [field for field in meta.get_valid_columns() if field in permitted]


@frappe.whitelist()
def get_data(doctype, from_date=None, to_date=None, fields=None):
    doctype = frappe.db.exists("DocType", unquote(doctype))
    if not doctype:
        return {"error": "Unknown DocType"}
    if doctype in SENSITIVE_DOCTYPES:
        return {"error": "Access to sensitive doctype blocked."}
    if not frappe.has_permission(doctype, ptype="read") or not has_report_permission(doctype):
        return {"error": "No permission based on role model (report)"}

    base_fields = _readable_columns(doctype)
    date_field = SALES_DATE_FIELDS.get(doctype)
    aliases = CUSTOMER_FIELDS if date_field and "customer" in base_fields else {}
    allowed = set(base_fields) | aliases.keys()
    if isinstance(fields, str):
        fields = [field.strip() for field in fields.split(",")] if fields else None
    if fields and not isinstance(fields, (list, tuple)):
        return {"error": "Expected a list of fields"}
    requested = list(dict.fromkeys(fields)) if fields and all(isinstance(field, str) for field in fields) else None
    if fields and (requested is None or any(field not in allowed for field in requested)):
        return {"error": f"Invalid or unreadable field on {doctype}"}
    requested = requested or [*base_fields, *aliases]

    filters = []
    if date_field:
        filters.append(["docstatus", "=", 1])
        if from_date:
            filters.append([date_field, ">=", from_date])
        if to_date:
            filters.append([date_field, "<=", to_date])
    customer_aliases = {field: aliases[field] for field in requested if field in aliases}
    columns = [field for field in requested if field not in customer_aliases]
    if customer_aliases and "customer" not in columns:
        columns.append("customer")
    rows = frappe.get_list(doctype, fields=columns, filters=filters, limit_page_length=0)
    if customer_aliases:
        customers = _get_customers(rows, customer_aliases)
        for row in rows:
            customer = customers.get(row.get("customer"), {})
            row.update({alias: customer.get(field) for alias, field in customer_aliases.items()})
            if "customer" not in requested:
                row.pop("customer", None)
    return rows


def _get_customers(rows, aliases):
    names = sorted({row["customer"] for row in rows if row.get("customer")})
    if not names or not frappe.has_permission("Customer", ptype="read"):
        return {}
    permitted = set(_readable_columns("Customer"))
    fields = ["name", *(field for field in aliases.values() if field in permitted)]
    if len(fields) == 1:
        return {}
    customers = frappe.get_list(
        "Customer", fields=fields, filters={"name": ["in", names]}, limit_page_length=0
    )
    return {customer["name"]: customer for customer in customers}


def get_report_permissions(doctype):
    return sorted({permission.role for permission in frappe.get_meta(doctype).permissions if permission.report})


def has_report_permission(doctype):
    return frappe.has_permission(doctype, ptype="report")


def _legacy_fields(fields_filter):
    if fields_filter == "*":
        return None
    return [field.strip().removeprefix("`").removesuffix("`") for field in fields_filter.split(",")]


def get_sales_order_data(from_date=None, to_date=None, fields_filter="*"):
    return get_data("Sales Order", from_date, to_date, _legacy_fields(fields_filter))


def get_delivery_note_data(from_date=None, to_date=None, fields_filter="*"):
    return get_data("Delivery Note", from_date, to_date, _legacy_fields(fields_filter))


def get_sales_invoice_data(from_date=None, to_date=None, fields_filter="*"):
    return get_data("Sales Invoice", from_date, to_date, _legacy_fields(fields_filter))
