"""Pure unit tests for supplier Bank Account fallback in payment proposals."""

import ast
from datetime import date, datetime, timedelta
import re
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

from erpnextswiss.erpnextswiss.iso20022 import resolve_invoice_payment_details


ROOT = Path(__file__).resolve().parents[1]
PAYMENT_PROPOSAL = (
    ROOT
    / "erpnextswiss"
    / "erpnextswiss"
    / "doctype"
    / "payment_proposal"
    / "payment_proposal.py"
)


def load_payment_logic():
    names = {
        "_normalize_bank_identifier",
        "_doc_get",
        "_bank_account_matches_supplier",
        "_resolve_supplier_payment_account",
    }
    tree = ast.parse(PAYMENT_PROPOSAL.read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    proposal = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "PaymentProposal")
    nodes.append(next(node for node in proposal.body if isinstance(node, ast.FunctionDef) and node.name == "on_submit"))
    frappe = NS(db=NS(get_value=Mock()), get_all=Mock())
    namespace = {
        "frappe": frappe,
        "cint": lambda value: int(value or 0),
        "datetime": datetime,
        "getdate": date.fromisoformat,
        "re": re,
        "resolve_invoice_payment_details": resolve_invoice_payment_details,
        "timedelta": timedelta,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(PAYMENT_PROPOSAL), "exec"), namespace)
    return namespace["_resolve_supplier_payment_account"], namespace["on_submit"], frappe


def account(name, iban, *, default=1, company=""):
    return {
        "name": name,
        "iban": iban,
        "bank": "Supplier Bank",
        "party_type": "Supplier",
        "party": "SUP-1",
        "company": company,
        "disabled": 0,
        "is_company_account": 0,
        "is_default": default,
    }


class SupplierPaymentAccountTests(unittest.TestCase):
    def setUp(self):
        self.resolve, self.on_submit, self.frappe = load_payment_logic()

    def test_legacy_supplier_iban_remains_authoritative(self):
        value = self.resolve(
            {"name": "SUP-1", "iban": "CH93 0076 2011 6238 5295 7"},
            "Example AG",
        )
        self.assertEqual(value, ("CH9300762011623852957", None))
        self.frappe.get_all.assert_not_called()
        self.frappe.db.get_value.assert_not_called()

    def test_supplier_company_bank_account_does_not_select_payee_account(self):
        supplier_account = account("SUP-1 CHF", "CH93 0076 2011 6238 5295 7", company="Example AG")
        self.frappe.get_all.return_value = [supplier_account]
        value = self.resolve(
            {"name": "SUP-1", "iban": "", "default_bank_account": "Company CHF"},
            "Example AG",
        )
        self.assertEqual(value, ("CH9300762011623852957", supplier_account))
        self.frappe.db.get_value.assert_not_called()

    def test_one_active_default_account_is_safe_fallback(self):
        default = account("SUP-1 CHF", "CH93 0076 2011 6238 5295 7")
        other = account("SUP-1 Other", "CH56 0483 5012 3456 7800 9", default=0)
        self.frappe.get_all.return_value = [other, default]
        value = self.resolve(
            {"name": "SUP-1", "iban": "", "default_bank_account": ""},
            "Example AG",
        )
        self.assertEqual(value, ("CH9300762011623852957", default))

    def test_a_single_active_account_without_a_default_is_used(self):
        sole = account("SUP-1 CHF", "CH93 0076 2011 6238 5295 7", default=0)
        self.frappe.get_all.return_value = [sole]
        self.assertEqual(self.resolve({"name": "SUP-1"}, "Example AG"), ("CH9300762011623852957", sole))

    def test_default_account_with_missing_iban_requires_correction(self):
        self.frappe.get_all.return_value = [
            account("SUP-1 Default", ""),
            account("SUP-1 Other", "CH56 0483 5012 3456 7800 9", default=0),
        ]
        self.assertEqual(self.resolve({"name": "SUP-1"}, "Example AG"), (None, None))

    def test_two_default_accounts_are_ambiguous_even_with_valid_ibans(self):
        self.frappe.get_all.return_value = [
            account("SUP-1 A", "CH93 0076 2011 6238 5295 7"),
            account("SUP-1 B", "CH56 0483 5012 3456 7800 9"),
        ]
        self.assertEqual(
            self.resolve(
                {"name": "SUP-1", "iban": "", "default_bank_account": ""},
                "Example AG",
            ),
            (None, None),
        )

    def test_foreign_or_company_account_is_not_accepted(self):
        wrong_party = account("OTHER", "CH93 0076 2011 6238 5295 7")
        wrong_party["party"] = "OTHER"
        company_account = account("SUP-1 OWN", "CH56 0483 5012 3456 7800 9")
        company_account["is_company_account"] = 1
        wrong_company = account("SUP-1 Other Company", "CH56 0483 5012 3456 7800 9", company="Other AG")
        disabled = account("SUP-1 Disabled", "CH56 0483 5012 3456 7800 9")
        disabled["disabled"] = 1
        self.frappe.get_all.return_value = [wrong_party, company_account, wrong_company, disabled]
        self.assertEqual(
            self.resolve(
                {"name": "SUP-1", "iban": "", "default_bank_account": ""},
                "Example AG",
            ),
            (None, None),
        )

    def test_submission_keeps_each_payment_route_and_execution_details_together(self):
        fallback_iban = "CH9300762011623852957"
        invoice_iban = "CH5604835012345678009"
        supplier = NS(
            name="SUP-1", supplier_name="Example Supplier", iban="", bic="BASECHZZXXX",
            esr_participation_number="", default_payment_method="IBAN",
        )
        self.frappe.get_all.return_value = [account("SUP-1 CHF", fallback_iban)]
        self.frappe.db.get_value.return_value = "TESTCHZZXXX"
        self.frappe.get_value = Mock(return_value="CHF")
        address = NS(address_line1="Example Street", pincode="0000", city="Example City", country="Switzerland")
        docs = {("Supplier", "SUP-1"): supplier, ("Address", "SUP-ADDRESS"): address}
        today = date.today()
        rows = []
        for name, iban, currency, amount, due_in_days, discount_in_days in (
            ("INV-1", "", "CHF", 100, 15, None),
            ("INV-2", invoice_iban, "CHF", 200, 2, -1),
            ("INV-3", "", "EUR", 300, 3, None),
            ("INV-4", "", "CHF", 400, 20, 5),
        ):
            docs[("Purchase Invoice", name)] = NS(
                iban=iban, company="Example AG", supplier_address="SUP-ADDRESS", save=Mock()
            )
            discount_date = today + timedelta(days=discount_in_days) if discount_in_days is not None else None
            rows.append(NS(
                supplier="SUP-1", purchase_invoice=name, currency=currency, amount=amount,
                external_reference=name, payment_type="IBAN",
                due_date=(today + timedelta(days=due_in_days)).isoformat(),
                skonto_date=discount_date.isoformat() if discount_date else None,
                skonto_amount=amount - 10, esr_reference="", esr_participation_number="",
            ))
        self.frappe.get_doc = Mock(side_effect=lambda doctype, name: docs[(doctype, name)])
        proposal = NS(
            purchase_invoices=rows, expenses=[], salaries=[], date=today.isoformat(),
            individual_payments=0, use_intermediate=0, pay_from_account="Payer",
            add_payment=Mock(), save=Mock(),
        )

        self.on_submit(proposal)

        payments = {
            row.kwargs["reference"]: (
                row.kwargs["iban"], row.kwargs["bic"], row.kwargs["currency"], row.kwargs["amount"],
                row.kwargs["execution_date"].date(),
            )
            for row in proposal.add_payment.call_args_list
        }
        self.assertEqual(payments, {
            "INV-2": (invoice_iban, "BASECHZZXXX", "CHF", 200, today + timedelta(days=2)),
            "INV-3": (fallback_iban, "TESTCHZZXXX", "EUR", 300, today + timedelta(days=3)),
            "INV-1 INV-4": (fallback_iban, "TESTCHZZXXX", "CHF", 490, today + timedelta(days=5)),
        })
        self.assertEqual(proposal.total, 990)
        self.assertTrue(all(call.args == ("Bank", "Supplier Bank", "swift_number")
                            for call in self.frappe.db.get_value.call_args_list))


if __name__ == "__main__":
    unittest.main()
