import ast
import csv
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import MagicMock, patch
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load_projection():
    """Load the pure projection helpers without requiring a Frappe install."""
    path = ROOT / "erpnextswiss/erpnextswiss/payment_proposal_status.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    tree.body = [
        node for node in tree.body
        if not isinstance(node, (ast.Import, ast.ImportFrom))
    ]
    module = ModuleType("payment_proposal_status_test_subject")
    module.__dict__.update(
        frappe=MagicMock(),
        _=lambda value: value,
        create_custom_fields=MagicMock(),
    )
    exec(compile(tree, str(path), "exec"), module.__dict__)
    return module


def load_payment_proposal_cancel_guard():
    """Load the real cancellation hook while excluding unrelated Frappe imports."""
    path = ROOT / "erpnextswiss/erpnextswiss/doctype/payment_proposal/payment_proposal.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    source_class = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "PaymentProposal"
    )
    cancel_hook = next(
        node for node in source_class.body
        if isinstance(node, ast.FunctionDef) and node.name == "before_cancel"
    )
    subject_class = ast.ClassDef(
        name="PaymentProposal", bases=[], keywords=[],
        body=[cancel_hook], decorator_list=[],
    )
    subject = ast.fix_missing_locations(ast.Module(body=[subject_class], type_ignores=[]))
    frappe = MagicMock()
    namespace = {"frappe": frappe, "_": lambda value: value}
    exec(compile(subject, str(path), "exec"), namespace)
    return NS(PaymentProposal=namespace["PaymentProposal"], frappe=frappe)


projection = load_projection()
payment_proposal = load_payment_proposal_cancel_guard()


def proposal(name, docstatus=0, transfer_status="", modified="2026-12-11 10:00:00"):
    return {
        "name": name,
        "docstatus": docstatus,
        "ebics_transfer_status": transfer_status,
        "modified": modified,
        "creation": modified,
    }


class PaymentProposalProjectionTests(unittest.TestCase):
    def test_status_projection_distinguishes_draft_submit_and_every_bank_state(self):
        cases = (
            (proposal("P1"), projection.STATUS_DRAFT),
            (proposal("P1", docstatus=1), projection.STATUS_SUBMITTED),
            (proposal("P1", 1, "Sending"), projection.STATUS_SENDING),
            (proposal("P1", 1, "Transmitted"), projection.STATUS_TRANSMITTED),
            (proposal("P1", 1, "Awaiting bank VEU"), projection.STATUS_AWAITING_VEU),
            (proposal("P1", 1, "Awaiting bank outcome (pre-VEU)"), projection.STATUS_AWAITING_OUTCOME),
            (proposal("P1", 1, "Transmission uncertain"), projection.STATUS_UNCERTAIN),
            (proposal("P1", 1, "Unexpected future bank state"), projection.STATUS_UNCERTAIN),
        )
        for row, expected in cases:
            with self.subTest(expected=expected):
                strongest, status = projection._projected_status([row])
                self.assertEqual(strongest["name"], "P1")
                self.assertEqual(status, expected)

    def test_multiple_active_proposals_are_visible_and_strongest_link_is_deterministic(self):
        rows = [
            proposal("DRAFT", modified="2026-12-11 12:00:00"),
            proposal("SENT", 1, "Transmitted", modified="2026-12-11 11:00:00"),
            proposal("UNCERTAIN", 1, "Transmission uncertain", modified="2026-12-11 10:00:00"),
        ]
        strongest, status = projection._projected_status(rows)
        self.assertEqual(status, projection.STATUS_MULTIPLE)
        self.assertEqual(strongest["name"], "UNCERTAIN")

    def test_sync_sets_and_clears_legacy_flag_and_projection_without_touching_modified(self):
        meta = NS(has_field=lambda field: field in {"current_payment_proposal", "payment_proposal_status"})
        with patch.object(projection.frappe.db, "exists", return_value=True), \
                patch.object(projection.frappe, "get_meta", return_value=meta), \
                patch.object(projection, "_active_proposals", return_value=[proposal("P1", 1)]), \
                patch.object(projection.frappe.db, "set_value") as set_value:
            result = projection.sync_purchase_invoice_payment_status("PINV-1")
        self.assertEqual(result["current_payment_proposal"], "P1")
        set_value.assert_called_once_with(
            "Purchase Invoice",
            "PINV-1",
            {
                "is_proposed": 1,
                "current_payment_proposal": "P1",
                "payment_proposal_status": projection.STATUS_SUBMITTED,
            },
            update_modified=False,
        )

        with patch.object(projection.frappe.db, "exists", return_value=True), \
                patch.object(projection.frappe, "get_meta", return_value=meta), \
                patch.object(projection, "_active_proposals", return_value=[]), \
                patch.object(projection.frappe.db, "set_value") as set_value:
            projection.sync_purchase_invoice_payment_status("PINV-1")
        set_value.assert_called_once_with(
            "Purchase Invoice",
            "PINV-1",
            {"is_proposed": 0, "current_payment_proposal": None, "payment_proposal_status": ""},
            update_modified=False,
        )

    def test_removed_child_is_reprojected_from_before_save_document(self):
        previous = NS(purchase_invoices=[NS(purchase_invoice="REMOVED")])
        doc = NS(
            purchase_invoices=[NS(purchase_invoice="CURRENT")],
            get_doc_before_save=lambda: previous,
        )
        with patch.object(projection, "sync_purchase_invoice_payment_status", side_effect=lambda name: name) as sync:
            self.assertEqual(projection.sync_payment_proposal_projection(doc), ["CURRENT", "REMOVED"])
        self.assertEqual([call.args[0] for call in sync.call_args_list], ["CURRENT", "REMOVED"])

    def test_duplicate_active_proposal_is_blocked_after_locking_invoice(self):
        doc = NS(name="P2", purchase_invoices=[NS(purchase_invoice="PINV-1")])
        with patch.object(projection.frappe.db, "sql", side_effect=[[("PINV-1",)], [("P1",)]]), \
                patch.object(projection.frappe, "throw", side_effect=ValueError) as throw:
            with self.assertRaises(ValueError):
                projection.assert_no_other_active_payment_proposal(doc)
        self.assertIn("P1", str(throw.call_args.args[0]))

    def test_projection_fields_are_read_only_filterable_and_migration_safe(self):
        fields = projection.PURCHASE_INVOICE_PAYMENT_PROJECTION_FIELDS["Purchase Invoice"]
        self.assertEqual({field["fieldname"] for field in fields}, {
            "current_payment_proposal", "payment_proposal_status"
        })
        for field in fields:
            self.assertEqual(field["allow_on_submit"], 1)
            self.assertEqual(field["read_only"], 1)
            self.assertEqual(field["no_copy"], 1)
            self.assertEqual(field["in_list_view"], 1)
            self.assertEqual(field["in_standard_filter"], 1)


class PurchaseInvoiceClientContractTests(unittest.TestCase):
    def test_list_and_form_use_projection_instead_of_claiming_is_proposed_was_sent(self):
        list_source = (ROOT / "erpnextswiss/public/js/purchase_invoice_list.js").read_text(encoding="utf-8")
        form_source = (ROOT / "erpnextswiss/public/js/purchase_invoice.js").read_text(encoding="utf-8")
        self.assertIn('"current_payment_proposal", "payment_proposal_status"', list_source)
        self.assertIn("const nativeIndicator = nativeSettings.get_indicator", list_source)
        self.assertIn("return nativeIndicator.call(this, doc)", list_source)
        self.assertNotIn('return [__(doc.payment_proposal_status)', list_source)
        self.assertIn("frm.doc.current_payment_proposal", form_source)
        self.assertNotIn("This document has been transmitted to the bank for payment", form_source)
        self.assertIn("Payment proposal status needs refresh", form_source)

    def test_payment_process_labels_and_values_have_context_free_german_translations(self):
        translation_path = ROOT / "erpnextswiss/translations/de.csv"
        with translation_path.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
        context_free_rows = [row for row in rows if len(row) == 2]
        expected = {
            "Draft proposal": "Entwurf",
            "Submitted - not sent": "Freigegeben – noch nicht gesendet",
            "Sending to bank": "Übermittlung läuft",
            "Transmitted to bank": "An Bank übermittelt",
            "Awaiting bank VEU": "VEU-Freigabe ausstehend",
            "Awaiting bank outcome": "Bankbestätigung ausstehend",
            "Transmission uncertain": "Übermittlungsstatus unklar – Bank prüfen",
            "Multiple active proposals": "Mehrere aktive Zahlungsvorschläge – prüfen",
            "Payment proposal status needs refresh": "Status des Zahlungsvorschlags muss aktualisiert werden",
        }
        for source, translated in expected.items():
            with self.subTest(source=source):
                matches = [row[1] for row in context_free_rows if row[0] == source]
                self.assertEqual(matches, [translated])

        purchase_invoice_context = {
            row[0]: row[1]
            for row in rows
            if len(row) == 3 and row[2] == "DocType: Purchase Invoice"
        }
        self.assertEqual(purchase_invoice_context["Payment Proposal"], "Zahlungsvorschlag")
        self.assertEqual(purchase_invoice_context["Payment Proposal Status"], "Zahlungsprozess")

    def test_transmitted_or_attempted_proposal_cannot_be_cancelled_and_reoffered(self):
        transmitted = NS(get=lambda field: "Transmitted" if field == "ebics_transfer_status" else None)
        with patch.object(payment_proposal.frappe, "throw", side_effect=ValueError):
            with self.assertRaises(ValueError):
                payment_proposal.PaymentProposal.before_cancel(transmitted)
        unsent = NS(get=lambda field: "")
        payment_proposal.PaymentProposal.before_cancel(unsent)


if __name__ == "__main__":
    unittest.main()
