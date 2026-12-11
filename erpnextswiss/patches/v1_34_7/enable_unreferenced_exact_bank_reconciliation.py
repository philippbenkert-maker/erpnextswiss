"""Enable the fail-closed exact bank reconciliation for existing connections."""

import frappe


FIELDNAME = "auto_reconcile_unreferenced_exact_matches"


def execute():
    if not frappe.db.has_column("ebics Connection", FIELDNAME):
        return
    for name in frappe.get_all("ebics Connection", pluck="name"):
        frappe.db.set_value(
            "ebics Connection",
            name,
            FIELDNAME,
            1,
            update_modified=False,
        )
