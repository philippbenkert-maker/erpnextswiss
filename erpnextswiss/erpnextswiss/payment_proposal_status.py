"""Canonical Purchase Invoice projection for Payment Proposal and EBICS state."""

from __future__ import unicode_literals

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


STATUS_DRAFT = "Draft proposal"
STATUS_SUBMITTED = "Submitted - not sent"
STATUS_SENDING = "Sending to bank"
STATUS_TRANSMITTED = "Transmitted to bank"
STATUS_AWAITING_VEU = "Awaiting bank VEU"
STATUS_AWAITING_OUTCOME = "Awaiting bank outcome"
STATUS_UNCERTAIN = "Transmission uncertain"
STATUS_MULTIPLE = "Multiple active proposals"

STATUS_OPTIONS = (
    "\n"
    + "\n".join(
        (
            STATUS_DRAFT,
            STATUS_SUBMITTED,
            STATUS_SENDING,
            STATUS_TRANSMITTED,
            STATUS_AWAITING_VEU,
            STATUS_AWAITING_OUTCOME,
            STATUS_UNCERTAIN,
            STATUS_MULTIPLE,
        )
    )
)

TRANSFER_PROJECTION = {
    "Sending": (30, STATUS_SENDING),
    "Transmitted": (40, STATUS_TRANSMITTED),
    "Awaiting bank VEU": (50, STATUS_AWAITING_VEU),
    "Awaiting bank outcome (pre-VEU)": (60, STATUS_AWAITING_OUTCOME),
    "Transmission uncertain": (70, STATUS_UNCERTAIN),
}


PURCHASE_INVOICE_PAYMENT_PROJECTION_FIELDS = {
    "Purchase Invoice": [
        {
            "fieldname": "current_payment_proposal",
            "label": "Payment Proposal",
            "fieldtype": "Link",
            "options": "Payment Proposal",
            "insert_after": "is_proposed",
            "allow_on_submit": 1,
            "read_only": 1,
            "no_copy": 1,
            "in_list_view": 1,
            "in_standard_filter": 1,
            "search_index": 1,
            "print_hide": 1,
            "description": "Active payment proposal selected deterministically from proposal and bank-transfer state.",
        },
        {
            "fieldname": "payment_proposal_status",
            "label": "Payment Proposal Status",
            "fieldtype": "Select",
            "options": STATUS_OPTIONS,
            "insert_after": "current_payment_proposal",
            "allow_on_submit": 1,
            "read_only": 1,
            "no_copy": 1,
            "in_list_view": 1,
            "in_standard_filter": 1,
            "search_index": 1,
            "print_hide": 1,
            "description": "Draft, approval and EBICS transmission state of the active payment proposal.",
        },
    ]
}


def ensure_purchase_invoice_payment_projection_fields():
    create_custom_fields(PURCHASE_INVOICE_PAYMENT_PROJECTION_FIELDS, update=True)


def _row_value(row, key, default=None):
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _active_proposals(purchase_invoice):
    return frappe.db.sql(
        """
        SELECT DISTINCT proposal.name, proposal.docstatus,
                        proposal.ebics_transfer_status,
                        proposal.modified, proposal.creation
          FROM `tabPayment Proposal` proposal
          JOIN `tabPayment Proposal Purchase Invoice` row
            ON row.parent = proposal.name
           AND row.parenttype = 'Payment Proposal'
           AND row.parentfield = 'purchase_invoices'
         WHERE row.purchase_invoice = %s
           AND proposal.docstatus < 2
        """,
        (purchase_invoice,),
        as_dict=True,
    )


def _projection_rank(row):
    transfer_status = _row_value(row, "ebics_transfer_status") or ""
    transfer_priority = TRANSFER_PROJECTION.get(
        transfer_status, (65 if transfer_status else 0, "")
    )[0]
    docstatus = int(_row_value(row, "docstatus", 0) or 0)
    return (
        transfer_priority,
        docstatus,
        str(_row_value(row, "modified") or ""),
        str(_row_value(row, "creation") or ""),
        str(_row_value(row, "name") or ""),
    )


def _projected_status(rows):
    if not rows:
        return None, ""
    strongest = max(rows, key=_projection_rank)
    if len(rows) > 1:
        return strongest, STATUS_MULTIPLE
    transfer_status = _row_value(strongest, "ebics_transfer_status") or ""
    if transfer_status in TRANSFER_PROJECTION:
        return strongest, TRANSFER_PROJECTION[transfer_status][1]
    if transfer_status:
        return strongest, STATUS_UNCERTAIN
    if int(_row_value(strongest, "docstatus", 0) or 0) == 1:
        return strongest, STATUS_SUBMITTED
    return strongest, STATUS_DRAFT


def sync_purchase_invoice_payment_status(purchase_invoice):
    if not purchase_invoice or not frappe.db.exists("Purchase Invoice", purchase_invoice):
        return None

    rows = _active_proposals(purchase_invoice)
    strongest, status = _projected_status(rows)
    values = {"is_proposed": 1 if rows else 0}
    meta = frappe.get_meta("Purchase Invoice")
    if meta.has_field("current_payment_proposal"):
        values["current_payment_proposal"] = _row_value(strongest, "name") if strongest else None
    if meta.has_field("payment_proposal_status"):
        values["payment_proposal_status"] = status
    frappe.db.set_value("Purchase Invoice", purchase_invoice, values, update_modified=False)
    return {
        "purchase_invoice": purchase_invoice,
        "active_proposal_count": len(rows),
        "current_payment_proposal": _row_value(strongest, "name") if strongest else None,
        "payment_proposal_status": status,
    }


def _purchase_invoice_names(doc):
    return {
        _row_value(row, "purchase_invoice")
        for row in (_row_value(doc, "purchase_invoices", []) or [])
        if _row_value(row, "purchase_invoice")
    }


def sync_payment_proposal_projection(doc, method=None):
    affected = _purchase_invoice_names(doc)
    try:
        previous = doc.get_doc_before_save()
    except Exception:
        previous = None
    if previous:
        affected.update(_purchase_invoice_names(previous))
    return [sync_purchase_invoice_payment_status(name) for name in sorted(affected)]


def assert_no_other_active_payment_proposal(doc):
    invoice_names = sorted(_purchase_invoice_names(doc))
    for invoice_name in invoice_names:
        locked = frappe.db.sql(
            "SELECT name FROM `tabPurchase Invoice` WHERE name=%s FOR UPDATE",
            (invoice_name,),
        )
        if not locked:
            frappe.throw(_("Purchase Invoice {0} does not exist.").format(invoice_name))
        other = frappe.db.sql(
            """
            SELECT DISTINCT proposal.name
              FROM `tabPayment Proposal` proposal
              JOIN `tabPayment Proposal Purchase Invoice` row
                ON row.parent = proposal.name
               AND row.parenttype = 'Payment Proposal'
               AND row.parentfield = 'purchase_invoices'
             WHERE row.purchase_invoice = %s
               AND proposal.docstatus < 2
               AND proposal.name != %s
             ORDER BY proposal.name
             LIMIT 1
            """,
            (invoice_name, doc.name or ""),
        )
        if other:
            frappe.throw(
                _("Purchase Invoice {0} is already included in active Payment Proposal {1}.").format(
                    invoice_name, other[0][0]
                )
            )


def backfill_purchase_invoice_payment_status():
    ensure_purchase_invoice_payment_projection_fields()
    invoice_names = frappe.db.sql_list(
        """
        SELECT name
          FROM `tabPurchase Invoice`
         WHERE COALESCE(is_proposed, 0) = 1
            OR COALESCE(current_payment_proposal, '') != ''
            OR COALESCE(payment_proposal_status, '') != ''
        UNION
        SELECT DISTINCT row.purchase_invoice
          FROM `tabPayment Proposal Purchase Invoice` row
          JOIN `tabPayment Proposal` proposal ON proposal.name = row.parent
         WHERE proposal.docstatus < 2
           AND row.parenttype = 'Payment Proposal'
           AND row.parentfield = 'purchase_invoices'
           AND COALESCE(row.purchase_invoice, '') != ''
        """
    )
    return [sync_purchase_invoice_payment_status(name) for name in sorted(invoice_names)]
