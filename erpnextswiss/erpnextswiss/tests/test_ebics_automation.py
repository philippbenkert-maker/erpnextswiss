"""Offline safety regressions for the scheduled AKB retrieval and exact match."""

from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import ANY, MagicMock, call, patch

import frappe

from erpnextswiss.erpnextswiss import ebics_automation as automation
from erpnextswiss.patches.v1_34_7 import enable_unreferenced_exact_bank_reconciliation as enable_patch
from erpnextswiss.erpnextswiss.tests.test_bank_file_admission import xml
from erpnextswiss.scripts.bank_file_admission import BankFileError
from erpnextswiss.scripts.bank_camt_preview import prepare_camt_archive


class TestEbicsAutomation(TestCase):
    def test_unreferenced_exact_reconciliation_is_enabled_by_default(self):
        schema_path = (Path(automation.__file__).parent / "doctype" / "ebics_connection"
                       / "ebics_connection.json")
        fields = {row["fieldname"]: row for row in json.loads(
            schema_path.read_text(encoding="utf-8"))["fields"] if row.get("fieldname")}
        self.assertEqual(fields["auto_reconcile_unreferenced_exact_matches"]["default"], "1")

    def test_migration_enables_unreferenced_exact_reconciliation_for_existing_connections(self):
        db = MagicMock()
        db.has_column.return_value = True
        with (patch.object(enable_patch.frappe, "db", db),
              patch.object(enable_patch.frappe, "get_all", return_value=["AKB", "TEST"])):
            enable_patch.execute()
        self.assertEqual(db.set_value.call_args_list, [
            (("ebics Connection", "AKB", enable_patch.FIELDNAME, 1),
             {"update_modified": False}),
            (("ebics Connection", "TEST", enable_patch.FIELDNAME, 1),
             {"update_modified": False}),
        ])

        db.reset_mock()
        db.has_column.return_value = False
        with (patch.object(enable_patch.frappe, "db", db),
              patch.object(enable_patch.frappe, "get_all") as get_all):
            enable_patch.execute()
        get_all.assert_not_called()
        db.set_value.assert_not_called()

    def test_payload_is_deterministic_and_keeps_xml_bytes(self):
        one = automation._archive_bytes({"z": b"<Document>one</Document>", "a": "<Document>two</Document>"})
        two = automation._archive_bytes({"a": "<Document>two</Document>", "z": b"<Document>one</Document>"})
        self.assertEqual(one, two)
        archive = automation._zip_from_receipt(one)
        from zipfile import ZipFile
        from io import BytesIO
        with ZipFile(BytesIO(archive)) as zipped:
            self.assertEqual(zipped.namelist(), ["statement-000.xml", "statement-001.xml"])
            self.assertEqual(zipped.read("statement-000.xml"), b"<Document>two</Document>")

    def test_file_filter_keeps_only_new_xml_from_a_mixed_bank_delivery(self):
        old, new = xml(), xml().replace(b"statement-1", b"statement-2")
        payload = automation._archive_bytes({"old.xml": old, "new.xml": new})
        archive = automation._zip_from_receipt(payload, included_hashes={sha256(new).hexdigest()})
        from zipfile import ZipFile
        from io import BytesIO
        with ZipFile(BytesIO(archive)) as zipped:
            self.assertEqual(len(zipped.namelist()), 1)
            self.assertEqual(zipped.read(zipped.namelist()[0]), new)

    def test_account_binding_must_be_explicit_and_current(self):
        connection = MagicMock()
        connection.name = "AKB"
        connection.company = "KT Wärmesysteme AG"
        with patch.object(automation, "get_site_config", return_value={}):
            with self.assertRaises(BankFileError):
                automation._accounts(connection)
        account = frappe._dict(name="BANK", company=connection.company, account_type="Bank",
                               disabled=0, is_group=0, iban="CH123", account_currency="CHF")
        config = {"ebics_auto_accounts": {"version": 1, "bindings": {"AKB": ["BANK"]}}}
        with (patch.object(automation, "get_site_config", return_value=config),
              patch.object(automation.frappe, "get_doc", return_value=account)):
            self.assertEqual(automation._accounts(connection), ["BANK"])

    def test_non_utf8_xml_fails_before_bank_receipt(self):
        with self.assertRaises(UnicodeDecodeError):
            automation._archive_bytes({"a": b"\xff"})

    def test_sdk_xml_roundtrips_through_strict_camt_admission(self):
        content = xml(entries=True)
        receipt = automation._archive_bytes({"bank-export.xml": content})
        archive, statements = prepare_camt_archive(automation._zip_from_receipt(receipt), automation.PROFILE)
        self.assertEqual(archive.files[0].content, content)
        self.assertEqual(len(statements), 1)

    def _credit_batch_fixture(self):
        def detail(bank_ref, amount, invoice_number, party, debtor=None):
            scor = automation.get_scor_reference(invoice_number.replace("-", ""))
            return f"""<TxDtls><Refs><AcctSvcrRef>{bank_ref}</AcctSvcrRef></Refs>
                <Amt Ccy="CHF">{amount}</Amt>
                <RltdPties><Dbtr><Pty><Nm>{debtor or party}</Nm></Pty></Dbtr>
                <UltmtDbtr><Pty><Nm>{party}</Nm></Pty></UltmtDbtr></RltdPties>
                <RmtInf><Strd><CdtrRefInf><Tp><CdOrPrtry><Cd>SCOR</Cd></CdOrPrtry></Tp>
                <Ref>{scor}</Ref></CdtrRefInf></Strd></RmtInf></TxDtls>"""

        first = detail("BANK-101", "21.05", "SI-1001", "Customer One")
        second = detail("BANK-102", "32.95", "SI-1002", "Customer Two", debtor="Third Party")
        entry = {
            "detail_count": 2, "amount": "54.00", "credit_debit": "CRDT", "issues": [],
            "booking_date": "2026-11-12", "xml": f"<Ntry><NtryDtls>{first}{second}</NtryDtls></Ntry>",
        }
        statement = {"currency": "CHF", "balance_check": "matched", "account": "Bank - T"}
        return statement, entry

    def test_credit_batch_reads_detail_reference_and_ultimate_debtor(self):
        statement, entry = self._credit_batch_fixture()
        details = automation._credit_batch_details(statement, entry)
        self.assertEqual(
            [(party, amount, bank_ref) for party, amount, bank_ref, *_ in details],
            [("Customer One", Decimal("21.05"), "BANK-101"),
             ("Customer Two", Decimal("32.95"), "BANK-102")],
        )
        self.assertTrue(automation._batch_reference_matches(
            frappe._dict(name="SI-1002"), details[1][3], details[1][4]))
        self.assertFalse(automation._batch_reference_matches(
            frappe._dict(name="SI-1001"), details[1][3], details[1][4]))

    def test_credit_batch_rejects_incomplete_ambiguous_or_inexact_bank_details(self):
        statement, entry = self._credit_batch_fixture()
        for changes in (
            {"amount": "54.01"}, {"credit_debit": "DBIT"}, {"detail_count": 3},
            {"issues": ["return_requires_review"]},
            {"xml": entry["xml"].replace("BANK-102", "bank-101")},
            {"xml": entry["xml"].replace("BANK-102", "")},
            {"xml": entry["xml"].replace('Ccy="CHF">32.95', 'Ccy="EUR">32.95')},
            {"xml": entry["xml"].replace("32.95", "32.951")},
            {"xml": entry["xml"].replace("<Cd>SCOR</Cd>", "<Cd>UNSUPPORTED</Cd>")},
        ):
            with self.subTest(changes=list(changes)):
                self.assertIsNone(automation._credit_batch_details(statement, {**entry, **changes}))
        self.assertIsNone(automation._credit_batch_details(
            {**statement, "balance_check": "mismatch"}, entry))

    def _credit_batch_invoices(self):
        def invoice(name, party, value):
            return frappe._dict(
                name=name, docstatus=1, is_return=0, company="Test", currency="CHF",
                customer=party, customer_name=party, posting_date=date(2026, 11, 10),
                outstanding_amount=value, rounded_total=value, debit_to="Debtors - T",
            )
        return {n.name: n for n in (
            invoice("SI-1001", "Customer One", 21.05),
            invoice("SI-1002", "Customer Two", 32.95),
        )}

    def test_credit_batch_books_each_exact_invoice_and_links_once(self):
        statement, entry = self._credit_batch_fixture()
        invoices = self._credit_batch_invoices()
        connection = frappe._dict(company="Test")
        bank = MagicMock(bank_account="AKB", payment_entries=[], unallocated_amount=54)
        bank.name = "BT-1"
        ledger = {}

        def draft_payment(_, invoice, **kwargs):
            inv = invoices[invoice]
            value = inv.outstanding_amount
            pay = MagicMock(
                docstatus=0, payment_type="Receive", company=inv.company, party=inv.customer,
                paid_from=inv.debit_to, paid_to=statement["account"], unallocated_amount=0,
                paid_amount=value, received_amount=value, difference_amount=0, deductions=[],
                paid_from_account_currency="CHF", paid_to_account_currency="CHF",
                source_exchange_rate=1, target_exchange_rate=1,
                references=[frappe._dict(reference_doctype="Sales Invoice", reference_name=invoice,
                                        allocated_amount=value)],
            )
            pay.name = "PE-" + invoice
            ledger[pay.name] = pay
            return pay

        def save(**kwargs):
            bank.status = "Reconciled"
            bank.unallocated_amount = 0
            bank.payment_entries = [
                frappe._dict(payment_document="Payment Entry", payment_entry=name, allocated_amount=pe.paid_amount)
                for name, pe in ledger.items()
            ]

        bank.save.side_effect = save
        with (patch.object(frappe, "db", MagicMock()) as db,
              patch.object(frappe, "get_all", side_effect=[["SI-1001"], ["SI-1002"]]),
              patch.object(frappe, "get_doc", side_effect=lambda _dt, name, **kw: invoices[name]),
              patch.object(automation, "_verified_bank_transaction", return_value=bank),
              patch("erpnext.accounts.doctype.payment_entry.payment_entry.get_payment_entry", side_effect=draft_payment)):
            db.get_value.return_value = "CHF"
            db.exists.return_value = None
            self.assertTrue(automation._book_credit_batch(connection, statement, entry, "EBICS-1", "BT-1"))
            self.assertFalse(automation._book_credit_batch(connection, statement, entry, "EBICS-1", "BT-1"))
        self.assertEqual(len(ledger), 2)
        for payment in ledger.values():
            payment.insert.assert_called_once()
            payment.submit.assert_called_once()
        bank.add_payment_entries.assert_called_once_with(
            [{"payment_doctype": "Payment Entry", "payment_name": name} for name in ledger],
            is_new_voucher=True,
        )

    def test_credit_batch_leaves_all_unbooked_for_missing_or_ambiguous_invoice_or_existing_payment(self):
        statement, entry = self._credit_batch_fixture()
        invoices = self._credit_batch_invoices()
        invoices["SI1002"] = frappe._dict({**invoices["SI-1002"], "name": "SI1002"})
        entry["entry_reference"] = "BANK-BATCH-1"
        for names, existing in (([], None), (["SI-1002", "SI1002"], None),
                                (["SI-1002"], "Payment Entry"), (["SI-1002"], "GL Entry")):
            bank = MagicMock(payment_entries=[], unallocated_amount=54)
            with (self.subTest(names=names, existing=existing),
                  patch.object(frappe, "db", MagicMock()) as db,
                  patch.object(frappe, "get_all", side_effect=[["SI-1001"], names]),
                  patch.object(frappe, "get_doc", side_effect=lambda _dt, name, **kw: invoices[name]),
                  patch.object(automation, "_verified_bank_transaction", return_value=bank),
                  patch("erpnext.accounts.doctype.payment_entry.payment_entry.get_payment_entry") as create):
                db.get_value.return_value = "CHF"
                db.exists.side_effect = lambda doctype, _filters: "EXISTING" if doctype == existing else None
                self.assertFalse(automation._book_credit_batch(
                    frappe._dict(company="Test"), statement, entry, "EBICS-1", "BT-1"))
                create.assert_not_called()
                bank.add_payment_entries.assert_not_called()
                if existing:
                    references = next(args[1]["reference_no"] for args, _ in db.exists.call_args_list
                                      if args[0] == "Payment Entry")
                    self.assertEqual(references, ("in", ["BANK-101", "BANK-102", "BANK-BATCH-1"]))

    def test_credit_batch_rolls_back_booking_savepoint_on_error(self):
        statement, entry = self._credit_batch_fixture()
        record = MagicMock(ack_state="Confirmed", profile=automation.PROFILE, booked_count=0)
        record.name = "EBICS-1"
        statement["entries"] = [entry]
        movement = {"state": "created", "identity": "EBICS-MOV-1", "entry_sha256": "a" * 64,
                    "bank_transaction": "BT-1"}
        with (patch.object(automation, "_verify_receipt", return_value=b"payload"),
              patch.object(automation, "_new_hashes_for_record", return_value={"hash"}),
              patch.object(automation, "_preview", return_value={"statements": [statement]}),
              patch.object(automation, "_mirror_bank_entry", return_value=movement),
              patch.object(automation, "_bank_transaction_is_reconciled", return_value=False),
              patch.object(automation, "_book_exact_match") as single,
              patch.object(automation, "_book_credit_batch", side_effect=BankFileError) as batch,
              patch.object(frappe, "db", MagicMock()) as db,
              patch.object(frappe, "log_error")):
            self.assertEqual(automation._process_confirmed_download("connection", record), 1)
        batch.assert_called_once_with("connection", statement, entry, "EBICS-1", "BT-1")
        single.assert_not_called()
        db.savepoint.assert_called_once_with("ebics_entry_booking")
        db.rollback.assert_called_once_with(save_point="ebics_entry_booking")
        db.commit.assert_not_called()
        self.assertEqual(record.db_set.call_args.args[0]["processing_state"], "Review")

    def test_exact_match_rejects_unbalanced_statement(self):
        statement, entry = self._candidate()
        statement["balance_check"] = "mismatch"
        self.assertIsNone(automation._strict_invoice_candidate(MagicMock(), statement, entry))

    def test_exact_match_rejects_unverified_bank_reference(self):
        statement, entry = self._candidate()
        entry["candidates"][0]["unique_reference"] = "fabricated-reference"
        self.assertIsNone(automation._strict_invoice_candidate(MagicMock(), statement, entry))

    def test_exact_match_rejects_multiple_candidates(self):
        statement, entry = self._candidate()
        entry["candidates"].append(dict(entry["candidates"][0]))
        self.assertIsNone(automation._strict_invoice_candidate(MagicMock(), statement, entry))

    def test_fractional_cent_is_not_rounded_into_an_auto_booking(self):
        statement, entry = self._candidate()
        entry["amount"] = "100.001"
        self.assertIsNone(automation._strict_invoice_candidate(MagicMock(), statement, entry))

    def test_invoice_reference_must_be_a_complete_token(self):
        self.assertTrue(automation._reference_mentions("SINV-1", "Payment for SINV-1 / thanks"))
        self.assertFalse(automation._reference_mentions("SINV-1", "Payment for SINV-12"))

    def test_exact_match_rejects_foreign_company(self):
        statement, entry = self._candidate()
        connection = MagicMock(company="KT Wärmesysteme AG")
        invoice = frappe._dict(name="SINV-1", docstatus=1, company="Another company",
                               customer="CUST-1", outstanding_amount=100, currency="CHF")
        with patch.object(automation.frappe, "get_doc", return_value=invoice):
            self.assertIsNone(automation._strict_invoice_candidate(connection, statement, entry))

    def test_exact_match_accepts_one_matching_open_invoice(self):
        statement, entry = self._candidate()
        connection = MagicMock(company="KT Wärmesysteme AG")
        invoice = self._invoice()
        with patch.object(automation.frappe, "get_doc", return_value=invoice):
            accepted = automation._strict_invoice_candidate(connection, statement, entry)
        self.assertEqual(accepted[1], "Sales Invoice")
        self.assertEqual(accepted[2].name, "SINV-1")

    def test_exact_match_accepts_explicit_multi_invoice_payment(self):
        statement, entry = self._multi_invoice_candidate()
        connection = MagicMock(company="KT Wärmesysteme AG")
        invoices = self._multi_invoices()
        with patch.object(automation.frappe, "get_doc", side_effect=invoices):
            accepted = automation._strict_invoice_candidates(connection, statement, entry)
        self.assertEqual(accepted[1], "Purchase Invoice")
        self.assertEqual([invoice.name for invoice in accepted[2]],
                         ["ACC-PINV-2026-00084", "ACC-PINV-2026-00085"])
        self.assertEqual(accepted[3], Decimal("551.80"))

    def test_multi_invoice_match_requires_every_reference_and_exact_sum(self):
        statement, entry = self._multi_invoice_candidate()
        connection = MagicMock(company="KT Wärmesysteme AG")
        entry["candidates"][0]["transaction_reference"] = "26-395-000083"
        with patch.object(automation.frappe, "get_doc", side_effect=self._multi_invoices()):
            self.assertIsNone(automation._strict_invoice_candidates(connection, statement, entry))

        statement, entry = self._multi_invoice_candidate()
        entry["amount"] = entry["candidates"][0]["amount"] = 551.79
        with patch.object(automation.frappe, "get_doc", side_effect=self._multi_invoices()):
            self.assertIsNone(automation._strict_invoice_candidates(connection, statement, entry))

    def test_unreferenced_purchase_payment_accepts_one_unique_open_invoice_set(self):
        statement, entry = self._unreferenced_purchase_candidate(119.20)
        connection = frappe._dict(
            company="KT Wärmesysteme AG",
            auto_reconcile_unreferenced_exact_matches=1,
        )
        invoices = self._unreferenced_purchase_invoices()
        with (patch.object(automation.frappe, "get_all", side_effect=[
                  [frappe._dict(name="SUP-1", supplier_name="Supplier AG")],
                  [frappe._dict(name=row.name, outstanding_amount=row.outstanding_amount, is_return=0)
                   for row in invoices],
              ]) as get_all,
              patch.object(automation.frappe, "get_doc", side_effect=invoices)):
            accepted = automation._strict_invoice_candidates(connection, statement, entry)
        self.assertEqual([invoice.name for invoice in accepted[2]], ["PINV-1", "PINV-2"])
        self.assertEqual(accepted[0]["invoice_match_basis"], "unique_open_amount_set")
        invoice_filters = get_all.call_args_list[1].kwargs["filters"]
        self.assertIn(["posting_date", "<=", "2026-12-02"], invoice_filters)

    def test_exact_payment_term_requires_one_fully_open_schedule_row(self):
        invoice = frappe._dict(
            payment_terms_template="Net 30",
            payment_schedule=[frappe._dict(payment_term="Net 30", outstanding=119.20)],
        )
        with patch.object(automation.frappe, "db", MagicMock()) as db:
            db.get_value.return_value = 1
            self.assertEqual(
                automation._exact_payment_term(invoice, Decimal("119.20")), "Net 30")

            invoice.payment_schedule.insert(
                0, frappe._dict(payment_term="Deposit", outstanding=0))
            self.assertEqual(
                automation._exact_payment_term(invoice, Decimal("119.20")), "Net 30")

            invoice.payment_schedule.append(
                frappe._dict(payment_term="Net 60", outstanding=1))
            self.assertIsNone(
                automation._exact_payment_term(invoice, Decimal("120.20")))

            invoice.payment_schedule = [
                frappe._dict(payment_term="Net 30", outstanding=100)]
            self.assertIsNone(
                automation._exact_payment_term(invoice, Decimal("119.20")))

            db.get_value.return_value = 0
            self.assertEqual(
                automation._exact_payment_term(invoice, Decimal("119.20")), "")

    def test_unreferenced_purchase_payment_rejects_ambiguous_exact_combinations(self):
        statement, entry = self._unreferenced_purchase_candidate(100)
        connection = frappe._dict(
            company="KT Wärmesysteme AG",
            auto_reconcile_unreferenced_exact_matches=1,
        )
        rows = [
            frappe._dict(name="PINV-100", outstanding_amount=100, is_return=0),
            frappe._dict(name="PINV-40", outstanding_amount=40, is_return=0),
            frappe._dict(name="PINV-60", outstanding_amount=60, is_return=0),
        ]
        with patch.object(automation.frappe, "get_all", side_effect=[
                [frappe._dict(name="SUP-1", supplier_name="Supplier AG")], rows]):
            self.assertIsNone(automation._strict_invoice_candidates(connection, statement, entry))

    def test_unreferenced_purchase_payment_rejects_equal_single_invoices(self):
        statement, entry = self._unreferenced_purchase_candidate(100)
        connection = frappe._dict(
            company="KT Wärmesysteme AG",
            auto_reconcile_unreferenced_exact_matches=1,
        )
        rows = [
            frappe._dict(name="PINV-A", outstanding_amount=100, is_return=0),
            frappe._dict(name="PINV-B", outstanding_amount=100, is_return=0),
        ]
        with patch.object(automation.frappe, "get_all", side_effect=[
                [frappe._dict(name="SUP-1", supplier_name="Supplier AG")], rows]):
            self.assertIsNone(automation._strict_invoice_candidates(connection, statement, entry))

    def test_unreferenced_purchase_payment_uses_exact_decimal_cents(self):
        statement, entry = self._unreferenced_purchase_candidate(4.35)
        connection = frappe._dict(
            company="KT Wärmesysteme AG",
            auto_reconcile_unreferenced_exact_matches=1,
        )
        query_invoice = frappe._dict(name="PINV-ROUND", outstanding_amount=4.35, is_return=0)
        invoice = frappe._dict(
            name="PINV-ROUND", docstatus=1, company="KT Wärmesysteme AG",
            supplier="SUP-1", outstanding_amount=4.35, currency="CHF",
            posting_date="2026-12-02", is_return=0, bill_no="ROUND-1",
            esr_reference=None, esr_reference_number=None, reference_number_full=None,
        )
        with (patch.object(automation.frappe, "get_all", side_effect=[
                  [frappe._dict(name="SUP-1", supplier_name="Supplier AG")], [query_invoice]]),
              patch.object(automation.frappe, "get_doc", return_value=invoice)):
            accepted = automation._strict_invoice_candidates(connection, statement, entry)
        self.assertEqual(accepted[3], Decimal("4.35"))

    def test_unreferenced_purchase_payment_accepts_one_unique_three_invoice_set(self):
        statement, entry = self._unreferenced_purchase_candidate(120)
        connection = frappe._dict(
            company="KT Wärmesysteme AG",
            auto_reconcile_unreferenced_exact_matches=1,
        )
        query_rows = [
            frappe._dict(name="PINV-30", outstanding_amount=30, is_return=0),
            frappe._dict(name="PINV-40", outstanding_amount=40, is_return=0),
            frappe._dict(name="PINV-50", outstanding_amount=50, is_return=0),
        ]
        invoices = [frappe._dict(
            name=row.name, docstatus=1, company="KT Wärmesysteme AG", supplier="SUP-1",
            outstanding_amount=row.outstanding_amount, currency="CHF",
            posting_date="2026-12-01", is_return=0, bill_no=row.name,
            esr_reference=None, esr_reference_number=None, reference_number_full=None,
        ) for row in query_rows]
        with (patch.object(automation.frappe, "get_all", side_effect=[
                  [frappe._dict(name="SUP-1", supplier_name="Supplier AG")], query_rows]),
              patch.object(automation.frappe, "get_doc", side_effect=invoices)):
            accepted = automation._strict_invoice_candidates(connection, statement, entry)
        self.assertEqual([row.name for row in accepted[2]], ["PINV-30", "PINV-40", "PINV-50"])

    def test_unreferenced_purchase_payment_rejects_more_than_twenty_open_invoices(self):
        statement, entry = self._unreferenced_purchase_candidate(119.20)
        connection = frappe._dict(
            company="KT Wärmesysteme AG",
            auto_reconcile_unreferenced_exact_matches=1,
        )
        rows = [frappe._dict(name=f"PINV-{index}", outstanding_amount=1, is_return=0)
                for index in range(21)]
        with (patch.object(automation.frappe, "get_all", side_effect=[
                  [frappe._dict(name="SUP-1", supplier_name="Supplier AG")], rows]),
              patch.object(automation.frappe, "get_doc") as get_doc):
            self.assertIsNone(automation._strict_invoice_candidates(connection, statement, entry))
        get_doc.assert_not_called()

    def test_unreferenced_purchase_payment_rechecks_future_and_return_invoice_under_lock(self):
        statement, entry = self._unreferenced_purchase_candidate(119.20)
        connection = frappe._dict(
            company="KT Wärmesysteme AG",
            auto_reconcile_unreferenced_exact_matches=1,
        )
        query_rows = [
            frappe._dict(name="PINV-1", outstanding_amount=60.20, is_return=0),
            frappe._dict(name="PINV-2", outstanding_amount=59.00, is_return=0),
        ]
        invoices = self._unreferenced_purchase_invoices()
        invoices[1].posting_date = "2026-12-03"
        with (patch.object(automation.frappe, "get_all", side_effect=[
                  [frappe._dict(name="SUP-1", supplier_name="Supplier AG")], query_rows]),
              patch.object(automation.frappe, "get_doc", side_effect=invoices) as get_doc):
            self.assertIsNone(automation._strict_invoice_candidates(connection, statement, entry))
        self.assertTrue(all(call.kwargs == {"for_update": True}
                            for call in get_doc.call_args_list))

        invoices = self._unreferenced_purchase_invoices()
        invoices[1].is_return = 1
        with (patch.object(automation.frappe, "get_all", side_effect=[
                  [frappe._dict(name="SUP-1", supplier_name="Supplier AG")], query_rows]),
              patch.object(automation.frappe, "get_doc", side_effect=invoices)):
            self.assertIsNone(automation._strict_invoice_candidates(connection, statement, entry))

    def test_unreferenced_purchase_payment_rejects_partial_credit_and_advance_shapes(self):
        connection = frappe._dict(
            company="KT Wärmesysteme AG",
            auto_reconcile_unreferenced_exact_matches=1,
        )
        statement, entry = self._unreferenced_purchase_candidate(100)
        rows = [frappe._dict(name="PINV-120", outstanding_amount=120, is_return=0)]
        with patch.object(automation.frappe, "get_all", side_effect=[
                [frappe._dict(name="SUP-1", supplier_name="Supplier AG")], rows]):
            self.assertIsNone(automation._strict_invoice_candidates(connection, statement, entry))

        statement, entry = self._unreferenced_purchase_candidate(100)
        entry["credit_debit"] = entry["candidates"][0]["credit_debit"] = "CRDT"
        with patch.object(automation.frappe, "get_all") as get_all:
            self.assertIsNone(automation._strict_invoice_candidates(connection, statement, entry))
        get_all.assert_not_called()

        statement, entry = self._unreferenced_purchase_candidate(100)
        with patch.object(automation.frappe, "get_all", side_effect=[
                [frappe._dict(name="SUP-1", supplier_name="Supplier AG")], []]):
            self.assertIsNone(automation._strict_invoice_candidates(connection, statement, entry))

    def test_unreferenced_purchase_payment_requires_opt_in_and_exact_supplier_identity(self):
        statement, entry = self._unreferenced_purchase_candidate(119.20)
        disabled = frappe._dict(company="KT Wärmesysteme AG",
                                auto_reconcile_unreferenced_exact_matches=0)
        with patch.object(automation.frappe, "get_all") as get_all:
            self.assertIsNone(automation._strict_invoice_candidates(disabled, statement, entry))
        get_all.assert_not_called()

        enabled = frappe._dict(company="KT Wärmesysteme AG",
                               auto_reconcile_unreferenced_exact_matches=1)
        with patch.object(automation.frappe, "get_all", return_value=[
                frappe._dict(name="OTHER-SUPPLIER", supplier_name="Supplier AG")]):
            self.assertIsNone(automation._strict_invoice_candidates(enabled, statement, entry))

    def test_unreferenced_purchase_payment_rejects_competing_submitted_payment(self):
        statement, entry = self._unreferenced_purchase_candidate(119.20)
        statement["account"] = "AKB bank account"
        candidate = entry["candidates"][0]
        connection = frappe._dict(company="KT Wärmesysteme AG")
        existing = frappe._dict(
            paid_amount=119.20,
            received_amount=119.20,
            paid_from_account_currency="CHF",
            paid_to_account_currency="CHF",
        )
        with patch.object(automation.frappe, "get_all", return_value=[existing]) as get_all:
            self.assertTrue(automation._has_competing_submitted_payment(
                connection, statement, candidate, Decimal("119.20")))
        filters = get_all.call_args.kwargs["filters"]
        self.assertEqual(filters["party"], "SUP-1")
        self.assertEqual(filters["posting_date"],
                         ("between", ["2026-11-29", "2026-12-05"]))

        other_currency = frappe._dict(
            paid_amount=119.20,
            received_amount=119.20,
            paid_from_account_currency="EUR",
            paid_to_account_currency="EUR",
        )
        with patch.object(automation.frappe, "get_all", return_value=[other_currency]):
            self.assertFalse(automation._has_competing_submitted_payment(
                connection, statement, candidate, Decimal("119.20")))

        statement["currency"] = "EUR"
        foreign_payment = frappe._dict(
            paid_amount=119.20,
            received_amount=109.17,
            paid_from_account_currency="EUR",
            paid_to_account_currency="CHF",
        )
        with patch.object(automation.frappe, "get_all", return_value=[foreign_payment]):
            self.assertTrue(automation._has_competing_submitted_payment(
                connection, statement, candidate, Decimal("119.20")))

    def test_exact_payment_exchange_rates_require_a_positive_foreign_rate(self):
        cached_values = {
            ("Company", "KT Wärmesysteme AG", "default_currency"): "CHF",
            ("Account", "BANK-EUR", "account_currency"): "EUR",
            ("Account", "PAYABLE-CHF", "account_currency"): "CHF",
        }
        with (patch.object(automation.frappe, "get_cached_value",
                           side_effect=lambda *args: cached_values[args]),
              patch("erpnext.setup.utils.get_exchange_rate", return_value=0)):
            self.assertIsNone(automation._exact_payment_exchange_rates(
                "KT Wärmesysteme AG", "BANK-EUR", "PAYABLE-CHF", "2026-11-27"))

        with (patch.object(automation.frappe, "get_cached_value",
                           side_effect=lambda *args: cached_values[args]),
              patch("erpnext.setup.utils.get_exchange_rate", return_value=0.92) as rate):
            self.assertEqual(automation._exact_payment_exchange_rates(
                "KT Wärmesysteme AG", "BANK-EUR", "PAYABLE-CHF", "2026-11-27"),
                (Decimal("0.92"), Decimal("1")))
        rate.assert_called_once_with(
            from_currency="EUR", to_currency="CHF", transaction_date="2026-11-27")

    def test_native_exchange_difference_uses_only_the_configured_account(self):
        payment = MagicMock(difference_amount=3.25, deductions=[])

        def append(_table, row):
            payment.deductions = [frappe._dict(row)]

        def save(**_kwargs):
            payment.difference_amount = 0

        payment.append.side_effect = append
        payment.save.side_effect = save
        values = ["EXCHANGE-ACCOUNT", "MAIN-COST-CENTER", frappe._dict(
            company="KT Wärmesysteme AG", is_group=0, disabled=0)]
        with patch.object(automation.frappe, "get_cached_value", side_effect=values):
            result = automation._apply_native_exchange_difference(
                payment, "KT Wärmesysteme AG", foreign_currency=True)
        self.assertEqual(result["amount"], Decimal("3.25"))
        payment.append.assert_called_once_with("deductions", {
            "account": "EXCHANGE-ACCOUNT",
            "cost_center": "MAIN-COST-CENTER",
            "amount": 3.25,
        })
        payment.save.assert_called_once_with(ignore_permissions=True)

        payment = MagicMock(difference_amount=0.01, deductions=[])
        with self.assertRaises(BankFileError):
            automation._apply_native_exchange_difference(
                payment, "KT Wärmesysteme AG", foreign_currency=False)
        payment.append.assert_not_called()

    def test_new_payment_is_linked_to_the_verified_bank_transaction(self):
        statement, entry = self._unreferenced_purchase_candidate(119.20)
        statement["account"] = "AKB bank account"
        connection = frappe._dict(company="KT Wärmesysteme AG")
        payment = frappe._dict(name="ACC-PAY-1")
        transaction = MagicMock()
        transaction.docstatus = 1
        transaction.company = connection.company
        transaction.bank_account = "BANK-ACCOUNT-1"
        transaction.payment_entries = []
        transaction.get.side_effect = lambda key, default=None: {
            automation._MOVEMENT_SOURCE_FIELD: "EBICS-1"
        }.get(key, default)

        def save(**kwargs):
            transaction.status = "Reconciled"
            transaction.unallocated_amount = 0
            transaction.payment_entries = [frappe._dict(
                payment_document="Payment Entry", payment_entry=payment.name,
                allocated_amount=119.20)]

        transaction.save.side_effect = save
        with (patch.object(automation.frappe, "get_doc", return_value=transaction),
              patch.object(automation.frappe, "get_all", return_value=[]),
              patch.object(automation, "_statement_bank_account", return_value="BANK-ACCOUNT-1"),
              patch.object(automation, "_movement_shape_matches", return_value=True)):
            automation._link_payment_to_bank_transaction(
                connection, statement, entry, "EBICS-1", "ACC-BTN-1", payment,
                Decimal("119.20"))
        transaction.add_payment_entries.assert_called_once_with(
            [{"payment_doctype": "Payment Entry", "payment_name": payment.name}],
            is_new_voucher=True,
        )
        transaction.save.assert_called_once_with(ignore_permissions=True)

    def test_existing_bank_transaction_allocation_blocks_automatic_link(self):
        statement, entry = self._unreferenced_purchase_candidate(119.20)
        statement["account"] = "AKB bank account"
        connection = frappe._dict(company="KT Wärmesysteme AG")
        transaction = MagicMock(
            docstatus=1,
            company=connection.company,
            bank_account="BANK-ACCOUNT-1",
            payment_entries=[frappe._dict(payment_document="Payment Entry")],
        )
        transaction.get.side_effect = lambda key, default=None: {
            automation._MOVEMENT_SOURCE_FIELD: "EBICS-1"
        }.get(key, default)
        with (patch.object(automation.frappe, "get_doc", return_value=transaction),
              patch.object(automation, "_statement_bank_account", return_value="BANK-ACCOUNT-1"),
              patch.object(automation, "_movement_shape_matches", return_value=True)):
            with self.assertRaises(BankFileError):
                automation._link_payment_to_bank_transaction(
                    connection, statement, entry, "EBICS-1", "ACC-BTN-1",
                    frappe._dict(name="ACC-PAY-1"), Decimal("119.20"))
        transaction.add_payment_entries.assert_not_called()

    def test_exact_existing_bank_transaction_link_is_idempotent(self):
        statement, entry = self._unreferenced_purchase_candidate(119.20)
        statement["account"] = "AKB bank account"
        connection = frappe._dict(company="KT Wärmesysteme AG")
        payment = frappe._dict(name="ACC-PAY-1")
        transaction = MagicMock(
            docstatus=1, company=connection.company, bank_account="BANK-ACCOUNT-1",
            status="Reconciled", unallocated_amount=0,
            payment_entries=[frappe._dict(
                payment_document="Payment Entry", payment_entry=payment.name,
                allocated_amount=119.20)],
        )
        transaction.get.side_effect = lambda key, default=None: {
            automation._MOVEMENT_SOURCE_FIELD: "EBICS-1"
        }.get(key, default)
        with (patch.object(automation.frappe, "get_doc", return_value=transaction),
              patch.object(automation, "_statement_bank_account", return_value="BANK-ACCOUNT-1"),
              patch.object(automation, "_movement_shape_matches", return_value=True)):
            self.assertFalse(automation._link_payment_to_bank_transaction(
                connection, statement, entry, "EBICS-1", "ACC-BTN-1", payment,
                Decimal("119.20")))
        transaction.add_payment_entries.assert_not_called()
        transaction.save.assert_not_called()

    def test_inferred_match_submits_payment_and_reconciles_native_bank_transaction(self):
        statement, entry = self._unreferenced_purchase_candidate(119.20)
        statement["account"] = "AKB bank account"
        connection = frappe._dict(company="KT Wärmesysteme AG")
        candidate = dict(
            entry["candidates"][0],
            invoice_match_basis="unique_open_amount_set",
            invoice_payment_terms={"PINV-1": "Net 30"},
        )
        invoices = self._unreferenced_purchase_invoices()
        payment = MagicMock(
            docstatus=0, company=connection.company, party="SUP-1",
            paid_amount=119.20, received_amount=119.20, difference_amount=0,
            unallocated_amount=0, deductions=[], references=[
                frappe._dict(reference_doctype="Purchase Invoice", reference_name="PINV-1",
                             allocated_amount=60.20),
                frappe._dict(reference_doctype="Purchase Invoice", reference_name="PINV-2",
                             allocated_amount=59.00),
            ],
        )
        payment.name = "ACC-PAY-1"
        transaction = MagicMock(
            docstatus=1, company=connection.company, bank_account="BANK-ACCOUNT-1",
            payment_entries=[],
        )
        transaction.get.side_effect = lambda key, default=None: {
            automation._MOVEMENT_SOURCE_FIELD: "EBICS-1"
        }.get(key, default)

        def save_transaction(**kwargs):
            transaction.status = "Reconciled"
            transaction.unallocated_amount = 0
            transaction.payment_entries = [frappe._dict(
                payment_document="Payment Entry", payment_entry=payment.name,
                allocated_amount=119.20)]

        transaction.save.side_effect = save_transaction

        def get_doc(doctype, name, **kwargs):
            return payment if doctype == "Payment Entry" else transaction

        with (patch.object(automation, "_strict_invoice_candidates", return_value=(
                  candidate, "Purchase Invoice", invoices, Decimal("119.20"))),
              patch.object(automation, "_has_competing_submitted_payment", return_value=False),
              patch.object(automation, "_exact_payment_exchange_rates",
                           return_value=(Decimal("1"), Decimal("1"))),
              patch.object(automation.frappe, "db", MagicMock()) as db,
              patch.object(automation.frappe, "get_doc", side_effect=get_doc),
              patch.object(automation.frappe, "get_all", return_value=[]),
              patch.object(automation, "_statement_bank_account", return_value="BANK-ACCOUNT-1"),
              patch.object(automation, "_movement_shape_matches", return_value=True),
              patch("erpnextswiss.erpnextswiss.page.bank_wizard.bank_wizard.get_default_accounts",
                    return_value={"payable_account": "AP"}),
              patch("erpnextswiss.erpnextswiss.page.bank_wizard.bank_wizard.make_payment_entry",
                    return_value={"payment_entry": payment.name}) as make_payment):
            db.exists.return_value = False
            self.assertTrue(automation._book_exact_match(
                connection, statement, entry, "EBICS-1", "ACC-BTN-1"))
        db.exists.assert_called_once()
        payment.submit.assert_called_once_with()
        transaction.add_payment_entries.assert_called_once()
        transaction.save.assert_called_once_with(ignore_permissions=True)
        self.assertEqual(
            make_payment.call_args.kwargs["payment_terms"], "{'PINV-1': 'Net 30'}")
        self.assertEqual(make_payment.call_args.kwargs["source_exchange_rate"], 1.0)
        self.assertEqual(make_payment.call_args.kwargs["target_exchange_rate"], 1.0)

    def test_inferred_match_never_books_without_verified_native_bank_transaction(self):
        statement, entry = self._unreferenced_purchase_candidate(119.20)
        candidate = dict(entry["candidates"][0], invoice_match_basis="unique_open_amount_set")
        invoice = self._unreferenced_purchase_invoices()[0]
        with (patch.object(automation, "_strict_invoice_candidates", return_value=(
                  candidate, "Purchase Invoice", [invoice], Decimal("119.20"))),
              patch.object(automation.frappe, "db", MagicMock()) as db):
            self.assertFalse(automation._book_exact_match(
                frappe._dict(company="KT Wärmesysteme AG"), statement, entry, "EBICS-1", None))
        db.exists.assert_not_called()

    def test_auto_booking_never_submits_a_difference(self):
        statement, entry = self._candidate()
        statement["account"] = "AKB bank account"
        connection = MagicMock(company="KT Wärmesysteme AG")
        invoice = self._invoice()
        payment = MagicMock()
        payment.docstatus = 0
        payment.company = connection.company
        payment.party = "CUST-1"
        payment.paid_amount = 100
        payment.received_amount = 100
        payment.difference_amount = 0.01
        payment.unallocated_amount = 0
        payment.deductions = []
        payment.references = [frappe._dict(reference_doctype="Sales Invoice", reference_name="SINV-1",
                                           allocated_amount=100)]
        with (patch.object(automation.frappe, "get_doc", side_effect=[invoice, payment]),
              patch.object(automation.frappe.db, "exists", return_value=False),
              patch.object(automation, "_exact_payment_exchange_rates",
                           return_value=(Decimal("1"), Decimal("1"))),
              patch("erpnextswiss.erpnextswiss.page.bank_wizard.bank_wizard.get_default_accounts",
                    return_value={"receivable_account": "AR"}),
              patch("erpnextswiss.erpnextswiss.page.bank_wizard.bank_wizard.make_payment_entry",
                    return_value={"payment_entry": "PAY-1"}) as make_payment):
            with self.assertRaises(BankFileError):
                automation._book_exact_match(connection, statement, entry, "EBICS-1")
        self.assertFalse(make_payment.call_args.kwargs["auto_submit"])
        payment.submit.assert_not_called()

    def test_auto_booking_submits_one_exact_payment(self):
        statement, entry = self._candidate()
        statement["account"] = "AKB bank account"
        connection = MagicMock(company="KT Wärmesysteme AG")
        invoice = self._invoice()
        payment = MagicMock()
        payment.docstatus = 0
        payment.company = connection.company
        payment.party = "CUST-1"
        payment.paid_amount = 100
        payment.received_amount = 100
        payment.difference_amount = 0
        payment.unallocated_amount = 0
        payment.deductions = []
        payment.references = [frappe._dict(reference_doctype="Sales Invoice", reference_name="SINV-1",
                                           allocated_amount=100)]
        with (patch.object(automation.frappe, "get_doc", side_effect=[invoice, payment]),
              patch.object(automation.frappe.db, "exists", return_value=False),
              patch.object(automation, "_exact_payment_exchange_rates",
                           return_value=(Decimal("1"), Decimal("1"))),
              patch.object(automation.frappe.db, "commit") as commit,
              patch("erpnextswiss.erpnextswiss.page.bank_wizard.bank_wizard.get_default_accounts",
                    return_value={"receivable_account": "AR"}),
              patch("erpnextswiss.erpnextswiss.page.bank_wizard.bank_wizard.make_payment_entry",
                    return_value={"payment_entry": "PAY-1"}) as make_payment):
            self.assertTrue(automation._book_exact_match(connection, statement, entry, "EBICS-1"))
        self.assertFalse(make_payment.call_args.kwargs["auto_submit"])
        self.assertEqual(make_payment.call_args.kwargs["paid_to"], "AKB bank account")
        payment.submit.assert_called_once()
        commit.assert_not_called()

    def test_auto_booking_submits_one_payment_for_two_exact_invoices(self):
        statement, entry = self._multi_invoice_candidate()
        statement["account"] = "AKB EUR bank account"
        connection = MagicMock(company="KT Wärmesysteme AG")
        invoices = self._multi_invoices()
        payment = MagicMock()
        payment.docstatus = 0
        payment.company = connection.company
        payment.party = "Kronoterm d.o.o."
        payment.paid_amount = 551.80
        payment.received_amount = 551.80
        payment.difference_amount = 0
        payment.unallocated_amount = 0
        payment.deductions = []
        payment.references = [
            frappe._dict(reference_doctype="Purchase Invoice",
                         reference_name="ACC-PINV-2026-00084", allocated_amount=254),
            frappe._dict(reference_doctype="Purchase Invoice",
                         reference_name="ACC-PINV-2026-00085", allocated_amount=297.80),
        ]
        with (patch.object(automation.frappe, "get_doc", side_effect=[*invoices, payment]),
              patch.object(automation.frappe.db, "exists", return_value=False),
              patch.object(automation, "_exact_payment_exchange_rates",
                           return_value=(Decimal("1"), Decimal("1"))),
              patch.object(automation.frappe.db, "commit") as commit,
              patch("erpnextswiss.erpnextswiss.page.bank_wizard.bank_wizard.get_default_accounts",
                    return_value={"payable_account": "AP"}),
              patch("erpnextswiss.erpnextswiss.page.bank_wizard.bank_wizard.make_payment_entry",
                    return_value={"payment_entry": "ACC-PAY-2026-00084"}) as make_payment):
            self.assertTrue(automation._book_exact_match(connection, statement, entry, "EBICS-1"))
        self.assertEqual(make_payment.call_args.kwargs["paid_from"], "AKB EUR bank account")
        self.assertEqual(make_payment.call_args.kwargs["references"],
                         repr(["ACC-PINV-2026-00084", "ACC-PINV-2026-00085"]))
        payment.submit.assert_called_once()
        commit.assert_not_called()

    def test_replayed_entry_never_creates_a_second_payment(self):
        statement, entry = self._candidate()
        statement["account"] = "AKB bank account"
        connection = MagicMock(company="KT Wärmesysteme AG")
        with (patch.object(automation.frappe, "get_doc", return_value=self._invoice()),
              patch.object(automation.frappe.db, "exists", return_value="PAY-EXISTING"),
              patch("erpnextswiss.erpnextswiss.page.bank_wizard.bank_wizard.make_payment_entry") as make_payment):
            self.assertFalse(automation._book_exact_match(connection, statement, entry, "EBICS-1"))
        make_payment.assert_not_called()

    def test_archive_is_committed_before_ebics_acknowledgement(self):
        connection = MagicMock()
        connection.name = "AKB"
        connection.company = "KT Wärmesysteme AG"
        connection.scope, connection.statement_btf_version = "CH", "08"
        client = connection.get_client.return_value
        client.BTD.return_value = {"bank.xml": "<Document/>"}
        client.last_trans_id = "BANK-TXN-123"
        record = MagicMock(name="EBICS-record")
        events = []
        record.insert.side_effect = lambda **kw: events.append("insert") or record
        record.name = "EBICS-test"
        with (patch.object(automation, "_pending_receipt", return_value=None),
              patch.object(automation.frappe.db, "exists", return_value=False),
              patch.object(automation, "_preview", return_value={"statements": []}),
              patch.object(automation, "_known_files", return_value={}),
              patch.object(automation.frappe, "get_doc", side_effect=[record, record]),
              patch.object(automation.frappe.db, "commit", side_effect=lambda: events.append("commit")),
              patch.object(automation, "_verify_receipt", side_effect=lambda doc: events.append("readback")),
              patch.object(automation, "_acknowledge", side_effect=lambda conn, doc, **kw: events.append("ack"))):
            automation._download_pending(connection, date(2026, 9, 29))
        self.assertEqual(events, ["insert", "commit", "readback", "ack"])
        # The AKB current-pending request must not contain Start/End DateRange.
        self.assertEqual(len(client.BTD.call_args.args), 1)
        self.assertEqual(client.BTD.call_args.kwargs, {})

    def test_akb_legacy_statement_profile_uses_version_04_without_date_range(self):
        connection = MagicMock(name="AKB", company="KT Wärmesysteme AG")
        connection.name = "AKB"
        connection.scope, connection.statement_btf_version = "CH", "04"
        client = connection.get_client.return_value
        client.BTD.return_value = {"bank.xml": xml("camt.053.001.04")}
        client.last_trans_id = "BANK-TXN-LEGACY"
        record = MagicMock()
        record.name = "EBICS-LEGACY"
        record.insert.return_value = record
        created = []

        def get_doc(value, *args):
            if isinstance(value, dict):
                created.append(value)
            return record

        with (patch.object(automation, "_pending_receipt", return_value=None),
              patch.object(automation.frappe.db, "exists", return_value=False),
              patch.object(automation, "_preview", return_value={"statements": []}) as preview,
              patch.object(automation, "_known_files", return_value={}),
              patch.object(automation.frappe, "get_doc", side_effect=get_doc),
              patch.object(automation.frappe.db, "commit"),
              patch.object(automation, "_verify_receipt"),
              patch.object(automation, "_acknowledge") as acknowledge):
            automation._download_pending(connection, date(2026, 9, 29))
        self.assertEqual(client.BTD.call_args.args[0].version, "04")
        self.assertEqual(len(client.BTD.call_args.args), 1)
        self.assertEqual(client.BTD.call_args.kwargs, {})
        self.assertEqual(created[0]["profile"], "camt.053.001.04")
        self.assertEqual(preview.call_args.kwargs["profile"], "camt.053.001.04")
        acknowledge.assert_called_once()

    def test_pending_receipt_is_replayed_without_second_download(self):
        connection = MagicMock()
        connection.name = "AKB"
        pending = MagicMock(requested_date="2026-09-28")
        events = []
        with (patch.object(automation, "_pending_receipt", return_value=pending),
              patch.object(automation, "_acknowledge", side_effect=lambda c, d, **kw: events.append("ack"))):
            automation._download_pending(connection, date(2026, 9, 29))
        self.assertEqual(events, ["ack"])
        connection.get_client.assert_not_called()

    def test_bank_receipt_is_confirmed_only_after_readback(self):
        connection = MagicMock()
        client = MagicMock()
        record = MagicMock(ack_state="Pending", bank_transaction_id="BANK-TXN-123")
        events = []
        client.confirm_download.side_effect = lambda **kw: events.append("bank_ack")
        record.db_set.side_effect = lambda *args, **kw: events.append("erp_ack")
        with patch.object(automation, "_verify_receipt", side_effect=lambda doc: events.append("readback")):
            automation._acknowledge(connection, record, client=client)
        self.assertEqual(events, ["readback", "bank_ack", "erp_ack"])
        connection.get_client.assert_not_called()

    def test_no_bank_data_does_not_claim_a_historical_day_was_synced(self):
        connection = MagicMock()
        connection.name = "AKB"
        connection.scope, connection.statement_btf_version = "CH", "08"
        connection.get_client.return_value.BTD.side_effect = Exception("EBICS_NO_DOWNLOAD_DATA_AVAILABLE")
        with patch.object(automation, "_pending_receipt", return_value=None):
            self.assertIsNone(automation._download_pending(connection, date(2026, 9, 29)))
        self.assertEqual(len(connection.get_client.return_value.BTD.call_args.args), 1)
        connection.save.assert_not_called()
        connection.get_client.return_value.confirm_download.assert_not_called()

    def test_python_reader_commits_and_reads_back_before_bank_receipt(self):
        events = []
        connection = MagicMock(name="AKB")
        connection.name = "AKB"
        connection.scope, connection.statement_btf_version = "CH", "08"
        record = MagicMock()
        record.name, record.bank_transaction_id = "EBICS-TEST", "A" * 32
        record.insert.return_value = record
        archive = automation._zip_from_receipt(automation._archive_bytes({"bank.xml": xml()}))
        def download(persist):
            persist(record.bank_transaction_id, archive)
            events.append("bank_ack")
            return record.bank_transaction_id
        reader = MagicMock()
        reader.download.side_effect = download
        record.db_set.side_effect = lambda *a, **kw: events.append("confirmed")
        with (patch.object(automation.frappe, "get_doc", return_value=record),
              patch.object(automation.frappe.db, "exists", return_value=False),
              patch.object(automation.frappe.db, "commit", side_effect=lambda: events.append("commit")),
              patch.object(automation, "_preview", return_value={}),
              patch.object(automation, "_verify_receipt", side_effect=lambda doc: events.append("readback"))):
            self.assertIs(automation._download_python(connection, date(2026, 11, 6), {}, reader), record)
        self.assertEqual(events, ["commit", "readback", "bank_ack", "confirmed"])
        connection.get_client.assert_not_called()

    def test_python_reader_failed_bank_reply_leaves_receipt_pending(self):
        connection = MagicMock(scope="CH", statement_btf_version="08")
        connection.name = "AKB"
        record = MagicMock()
        record.insert.return_value = record
        archive = automation._zip_from_receipt(automation._archive_bytes({"bank.xml": xml()}))
        def download(persist):
            persist("A" * 32, archive)
            raise BankFileError("lost reply")
        reader = MagicMock()
        reader.download.side_effect = download
        with (patch.object(automation.frappe, "get_doc", return_value=record),
              patch.object(automation.frappe.db, "exists", return_value=False),
              patch.object(automation, "_preview", return_value={}),
              patch.object(automation, "_verify_receipt")):
            with self.assertRaises(BankFileError):
                automation._download_python(connection, date(2026, 11, 6), {}, reader)
        record.db_set.assert_not_called()

    def test_python_reader_rejects_no_data_after_persistence(self):
        connection = MagicMock(scope="CH", statement_btf_version="08")
        connection.name = "AKB"
        record = MagicMock()
        record.insert.return_value = record
        archive = automation._zip_from_receipt(automation._archive_bytes({"bank.xml": xml()}))
        reader = MagicMock()
        reader.download.side_effect = lambda persist: (persist("A" * 32, archive), None)[1]
        with (patch.object(automation.frappe, "get_doc", return_value=record),
              patch.object(automation.frappe.db, "exists", return_value=False),
              patch.object(automation, "_preview", return_value={}),
              patch.object(automation, "_verify_receipt")):
            with self.assertRaises(BankFileError):
                automation._download_python(connection, date(2026, 11, 6), {}, reader)
        record.db_set.assert_not_called()

    def test_python_reader_refuses_malformed_archive_before_storage(self):
        connection = MagicMock(scope="CH", statement_btf_version="08")
        reader = MagicMock()
        reader.download.side_effect = lambda persist: persist("A" * 32, b"not zip")
        with patch.object(automation.frappe, "get_doc") as get_doc:
            with self.assertRaises(BankFileError):
                automation._download_python(connection, date(2026, 11, 6), {}, reader)
        get_doc.assert_not_called()

    def test_unknown_provider_is_not_silently_downgraded(self):
        with patch.object(automation, "get_site_config", return_value={"ebics_statement_reader": "typo"}):
            with self.assertRaises(BankFileError): automation._configured_reader(MagicMock())

    def test_current_sync_fetches_multiple_bank_files_for_same_day(self):
        connection = MagicMock()
        connection.name = "AKB"
        connection.enable_sync = 1
        connection.activated = 1
        connection.ebics_version = "H005"
        connection.scope = "CH"
        connection.statement_btf_version = "08"
        first = MagicMock(name="FIRST")
        second = MagicMock(name="SECOND")

        with (patch.object(automation.frappe, "cache"),
              patch.object(automation.frappe, "get_doc", return_value=connection),
              patch.object(automation.frappe, "get_all", return_value=[]) as waiting,
              patch.object(automation.frappe.utils, "getdate", return_value=date(2026, 9, 29)),
              patch.object(automation, "_pending_receipt", return_value=None),
              patch.object(automation, "_known_files", return_value={}),
              patch.object(automation, "_download_pending", side_effect=[first, second, None]) as download,
              patch.object(automation, "_process_download") as process):
            result = automation.sync_connection("AKB")
        self.assertEqual(result, {"status": "ok", "downloads_fetched": 2})
        self.assertEqual(waiting.call_args.kwargs['order_by'], 'modified asc, creation asc')
        self.assertEqual(waiting.call_args.kwargs['filters']['processing_state'], ('in', ['Pending', 'Review']))
        self.assertEqual(download.call_count, 3)
        self.assertTrue(all(call.args[:2] == (connection, date(2026, 9, 29))
                            for call in download.call_args_list))
        self.assertEqual([call.args[1] for call in process.call_args_list], [first, second])

    def test_current_sync_replays_older_pending_receipt_first(self):
        connection = MagicMock()
        connection.name = "AKB"
        connection.enable_sync = 1
        connection.activated = 1
        connection.ebics_version = "H005"
        connection.scope = "CH"
        connection.statement_btf_version = "08"
        pending = MagicMock(requested_date="2026-09-20", processing_state="Pending")

        def getdate(value=None):
            return date(2026, 9, 30) if value is None else (value if isinstance(value, date)
                                                             else date.fromisoformat(value))

        with (patch.object(automation.frappe, "cache"),
              patch.object(automation.frappe, "get_doc", return_value=connection),
              patch.object(automation.frappe, "get_all", return_value=[]),
              patch.object(automation.frappe.utils, "getdate", side_effect=getdate),
              patch.object(automation, "_pending_receipt", return_value=pending),
              patch.object(automation, "_known_files", return_value={}),
              patch.object(automation, "_download_pending", side_effect=[pending, None]) as download,
              patch.object(automation, "_process_download") as process):
            automation.sync_connection("AKB")
        self.assertEqual(download.call_args_list[0].args, (connection, date(2026, 9, 20)))
        self.assertEqual(download.call_args_list[1].args[:2], (connection, date(2026, 9, 30)))
        process.assert_called_once_with(connection, pending)

    def test_repeated_bank_transaction_id_is_rejected_before_ack(self):
        connection = MagicMock(name="AKB")
        connection.name = "AKB"
        connection.scope, connection.statement_btf_version = "CH", "08"
        connection.get_client.return_value.BTD.return_value = {"bank.xml": "<Document/>"}
        connection.get_client.return_value.last_trans_id = "BANK-TXN-123"
        with (patch.object(automation, "_pending_receipt", return_value=None),
              patch.object(automation, "_preview", return_value={"statements": []}),
              patch.object(automation.frappe.db, "exists", return_value=True)):
            with self.assertRaisesRegex(BankFileError, "already archived"):
                automation._download_pending(connection, date(2026, 9, 29))
        connection.get_client.return_value.confirm_download.assert_not_called()

    def test_old_single_files_make_first_combined_delivery_a_duplicate(self):
        old, second = xml(), xml().replace(b"statement-1", b"statement-2")
        known = {sha256(old).hexdigest(): "EBICS-OLD-1",
                 sha256(second).hexdigest(): "EBICS-OLD-2"}
        metadata, new_hashes = automation._classify_files(
            automation._archive_bytes({"one.xml": old, "two.xml": second}), known)
        self.assertEqual(new_hashes, [])
        self.assertEqual(json.loads(metadata["duplicate_sources_json"]), known)
        self.assertIsNone(metadata["duplicate_of"])  # Two original receipts, not one.

    def test_mixed_delivery_archives_every_file_but_only_new_file_is_bookable(self):
        old, new = xml(), xml().replace(b"statement-1", b"statement-2")
        old_hash, new_hash = sha256(old).hexdigest(), sha256(new).hexdigest()
        connection = MagicMock(name="AKB", company="KT Wärmesysteme AG")
        connection.name = "AKB"
        connection.scope, connection.statement_btf_version = "CH", "08"
        client = connection.get_client.return_value
        client.BTD.return_value = {"old.xml": old, "new.xml": new}
        client.last_trans_id = "BANK-TXN-MIXED"
        record = MagicMock()
        record.name = "EBICS-MIXED"
        record.insert.return_value = record
        created = []

        def get_doc(value, *args):
            if isinstance(value, dict):
                created.append(value)
            return record

        known = {old_hash: "EBICS-OLD"}
        with (patch.object(automation, "_pending_receipt", return_value=None),
              patch.object(automation.frappe.db, "exists", return_value=False),
              patch.object(automation, "_preview", return_value={"statements": []}),
              patch.object(automation.frappe, "get_doc", side_effect=get_doc),
              patch.object(automation.frappe.db, "commit"),
              patch.object(automation, "_verify_receipt"),
              patch.object(automation, "_acknowledge") as ack):
            automation._download_pending(connection, date(2026, 9, 29), known)
        self.assertEqual(json.loads(created[0]["new_file_hashes_json"]), [new_hash])
        self.assertEqual(json.loads(created[0]["duplicate_sources_json"]), {old_hash: "EBICS-OLD"})
        self.assertEqual(created[0]["processing_state"], "Pending")
        self.assertEqual(known[new_hash], "EBICS-MIXED")
        ack.assert_called_once()

    def test_repeat_with_new_transaction_id_is_archived_before_ack(self):
        connection = MagicMock(name="AKB", company="KT Wärmesysteme AG")
        connection.name = "AKB"
        connection.scope, connection.statement_btf_version = "CH", "08"
        old = xml()
        old_hash = sha256(old).hexdigest()
        record = MagicMock()
        record.name = "EBICS-REPEATED"
        record.insert.return_value = record
        record.processing_state = "Duplicate"
        record.duplicate_of = "EBICS-OLD"
        events = []
        record.insert.side_effect = lambda **kw: events.append("insert") or record
        client = connection.get_client.return_value
        client.BTD.return_value = {"repeated.xml": old}
        client.last_trans_id = "BANK-NEW-TRANSACTION-ID"
        created = []
        def get_doc(value, *args):
            if isinstance(value, dict):
                created.append(value)
            return record
        with (patch.object(automation.frappe, "get_doc", side_effect=get_doc),
              patch.object(automation.frappe.db, "exists", return_value=False),
              patch.object(automation.frappe.db, "commit", side_effect=lambda: events.append("commit")),
              patch.object(automation, "_pending_receipt", return_value=None),
              patch.object(automation, "_preview", return_value={"statements": []}),
              patch.object(automation, "_verify_receipt", side_effect=lambda doc: events.append("readback")),
              patch.object(automation, "_acknowledge", side_effect=lambda *a, **kw: events.append("ack"))):
            automation._download_pending(connection, date(2026, 9, 29), {old_hash: "EBICS-OLD"})
        self.assertEqual(created[0]["processing_state"], "Duplicate")
        self.assertEqual(json.loads(created[0]["new_file_hashes_json"]), [])
        self.assertEqual(events, ["insert", "commit", "readback", "ack"])
        client.BTD.assert_called_once()

    def test_two_identical_duplicate_payloads_stop_current_run(self):
        connection = MagicMock(name="AKB", company="KT Wärmesysteme AG")
        connection.name = "AKB"
        connection.enable_sync = connection.activated = 1
        connection.ebics_version, connection.scope, connection.statement_btf_version = "H005", "CH", "08"
        duplicate_one = MagicMock(processing_state="Duplicate", payload_sha256="same-sha")
        duplicate_two = MagicMock(processing_state="Duplicate", payload_sha256="same-sha")
        fresh = MagicMock(processing_state="Pending")
        with (patch.object(automation.frappe, "cache"),
              patch.object(automation.frappe, "get_doc", return_value=connection),
              patch.object(automation.frappe, "get_all", return_value=[]),
              patch.object(automation.frappe.utils, "getdate", return_value=date(2026, 9, 29)),
              patch.object(automation, "_pending_receipt", return_value=None),
              patch.object(automation, "_known_files", return_value={}),
              patch.object(automation, "_download_pending", side_effect=[duplicate_one, duplicate_two, fresh]) as download,
              patch.object(automation, "_process_download") as process):
            result = automation.sync_connection("AKB")
        self.assertEqual(result, {"status": "repeated_duplicate", "downloads_fetched": 0,
                                  "duplicate_receipts": 2})
        self.assertEqual(download.call_count, 2)
        process.assert_not_called()

    def test_one_old_duplicate_does_not_block_a_later_new_file(self):
        connection = MagicMock(name="AKB", company="KT Wärmesysteme AG")
        connection.name = "AKB"
        connection.enable_sync = connection.activated = 1
        connection.ebics_version, connection.scope, connection.statement_btf_version = "H005", "CH", "08"
        duplicate = MagicMock(processing_state="Duplicate", payload_sha256="old-sha")
        fresh = MagicMock(processing_state="Pending")
        with (patch.object(automation.frappe, "cache"),
              patch.object(automation.frappe, "get_doc", return_value=connection),
              patch.object(automation.frappe, "get_all", return_value=[]),
              patch.object(automation.frappe.utils, "getdate", return_value=date(2026, 9, 29)),
              patch.object(automation, "_pending_receipt", return_value=None),
              patch.object(automation, "_known_files", return_value={}),
              patch.object(automation, "_download_pending", side_effect=[duplicate, fresh, None]) as download,
              patch.object(automation, "_process_download") as process):
            result = automation.sync_connection("AKB")
        self.assertEqual(result, {"status": "ok", "downloads_fetched": 1, "duplicate_receipts": 1})
        self.assertEqual(download.call_count, 3)
        process.assert_called_once_with(connection, fresh)

    def test_next_run_can_process_a_new_file_after_prior_duplicate(self):
        connection = MagicMock(name="AKB", company="KT Wärmesysteme AG")
        connection.name = "AKB"
        connection.enable_sync = connection.activated = 1
        connection.ebics_version, connection.scope, connection.statement_btf_version = "H005", "CH", "08"
        fresh = MagicMock(processing_state="Pending")
        with (patch.object(automation.frappe, "cache"),
              patch.object(automation.frappe, "get_doc", return_value=connection),
              patch.object(automation.frappe, "get_all", return_value=[]),
              patch.object(automation.frappe.utils, "getdate", return_value=date(2026, 9, 30)),
              patch.object(automation, "_pending_receipt", return_value=None),
              patch.object(automation, "_known_files", return_value={}),
              patch.object(automation, "_download_pending", side_effect=[fresh, None]) as download,
              patch.object(automation, "_process_download") as process):
            result = automation.sync_connection("AKB")
        self.assertEqual(result, {"status": "ok", "downloads_fetched": 1})
        self.assertEqual(download.call_count, 2)
        process.assert_called_once_with(connection, fresh)

    def test_download_limit_is_visible_as_incomplete(self):
        connection = MagicMock(name="AKB", company="KT Wärmesysteme AG")
        connection.name = "AKB"
        connection.enable_sync = connection.activated = 1
        connection.ebics_version, connection.scope, connection.statement_btf_version = "H005", "CH", "08"
        fresh = MagicMock(processing_state="Pending")
        with (patch.object(automation, "MAX_DOWNLOADS_PER_RUN", 2),
              patch.object(automation.frappe, "cache"),
              patch.object(automation.frappe, "get_doc", return_value=connection),
              patch.object(automation.frappe, "get_all", return_value=[]),
              patch.object(automation.frappe.utils, "getdate", return_value=date(2026, 9, 30)),
              patch.object(automation, "_pending_receipt", return_value=None),
              patch.object(automation, "_known_files", return_value={}),
              patch.object(automation, "_download_pending", side_effect=[fresh, fresh]) as download,
              patch.object(automation, "_process_download")):
            result = automation.sync_connection("AKB")
        self.assertEqual(result, {"status": "limit_reached", "downloads_fetched": 2})
        self.assertEqual(download.call_count, 2)

    def test_accounting_preview_receives_only_new_file_hashes(self):
        old, new = xml(), xml().replace(b"statement-1", b"statement-2")
        payload = automation._archive_bytes({"old.xml": old, "new.xml": new})
        new_hash = sha256(new).hexdigest()
        record = MagicMock(ack_state="Confirmed", new_file_hashes_json=json.dumps([new_hash]))
        record.payload_json = payload.decode()
        record.payload_bytes = len(payload)
        record.payload_sha256 = sha256(payload).hexdigest()
        with patch.object(automation, "_preview", return_value={"statements": []}) as preview:
            self.assertEqual(automation._process_download(MagicMock(), record), {"booked": 0, "review": 0})
        self.assertEqual(preview.call_args.kwargs["included_hashes"], [new_hash])

    def test_historical_reconciliation_is_read_only_by_default(self):
        old, second = xml(), xml().replace(b"statement-1", b"statement-2")
        payloads = [automation._archive_bytes({"one.xml": old}),
                    automation._archive_bytes({"two.xml": second}),
                    automation._archive_bytes({"one.xml": old, "two.xml": second})]
        records = {}
        for index, payload in enumerate(payloads):
            row = MagicMock()
            row.name = f"EBICS-{index}"
            row.payload_json = payload.decode()
            row.payload_bytes = len(payload)
            row.payload_sha256 = sha256(payload).hexdigest()
            row.processing_state = "Review"
            row.booked_count = 0
            row.get.return_value = None
            records[row.name] = row
        connection = MagicMock(name="AKB")
        connection.name = "AKB"
        with (patch.object(automation.frappe, "cache"),
              patch.object(automation.frappe, "get_doc", side_effect=lambda *args: connection if args[0] == "ebics Connection" else records[args[1]]),
              patch.object(automation.frappe, "get_all", return_value=list(records))):
            result = automation.reconcile_historical_receipts("AKB")
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["duplicate_receipts"], 1)
        self.assertEqual(result["receipts_checked"], 3)
        for record in records.values():
            record.db_set.assert_not_called()

    def test_historical_reconciliation_second_apply_is_idempotent(self):
        old, second = xml(), xml().replace(b"statement-1", b"statement-2")
        payloads = [automation._archive_bytes({"one.xml": old}),
                    automation._archive_bytes({"two.xml": second}),
                    automation._archive_bytes({"one.xml": old, "two.xml": second})]
        records = {}
        for index, payload in enumerate(payloads):
            row = MagicMock()
            row.name = f"EBICS-{index}"
            row.payload_json = payload.decode()
            row.payload_bytes = len(payload)
            row.payload_sha256 = sha256(payload).hexdigest()
            row.processing_state = "Review"
            row.booked_count = 0
            for key in ("file_hashes_json", "new_file_hashes_json", "duplicate_sources_json", "duplicate_of"):
                setattr(row, key, None)
            row.get.side_effect = lambda key, doc=row: getattr(doc, key, None)
            row.db_set.side_effect = lambda updates, commit=False, doc=row: [setattr(doc, key, value)
                                                                             for key, value in updates.items()]
            records[row.name] = row
        connection = MagicMock(name="AKB")
        connection.name = "AKB"
        with (patch.object(automation.frappe, "cache"),
              patch.object(automation.frappe, "get_doc", side_effect=lambda *args: connection if args[0] == "ebics Connection" else records[args[1]]),
              patch.object(automation.frappe, "get_all", return_value=list(records)),
              patch.object(automation.frappe.db, "commit") as commit):
            first = automation.reconcile_historical_receipts("AKB", apply=True)
            second_run = automation.reconcile_historical_receipts("AKB", apply=True)
            dry_run = automation.reconcile_historical_receipts("AKB")
        self.assertEqual(first["receipts_changed"], 3)
        self.assertEqual(first["duplicate_receipts"], 1)
        self.assertEqual(second_run["receipts_changed"], 0)
        self.assertEqual(dry_run["receipts_changed"], 0)
        self.assertEqual(records["EBICS-2"].processing_state, "Duplicate")
        self.assertEqual(commit.call_count, 2)
        for record in records.values():
            record.delete.assert_not_called()

    @staticmethod
    def _candidate():
        candidate = {"amount": 100, "matched_amount": 100, "currency": "CHF",
                     "credit_debit": "CRDT", "date": "2026-09-28", "unique_reference": "BANK-REF-1",
                     "invoice_matches": ["SINV-1"], "party_match": "CUST-1",
                     "transaction_reference": "SINV-1"}
        statement = {"balance_check": "matched", "currency": "CHF"}
        entry = {"issues": [], "detail_count": 1, "candidates": [candidate], "amount": "100.00",
                 "credit_debit": "CRDT", "booking_date": "2026-09-28", "reference": "BANK-REF-1",
                 "entry_reference": None}
        return statement, entry

    def test_single_detail_bank_reference_and_group_suffix_are_accepted(self):
        statement, entry = self._candidate()
        invoice = self._invoice()
        with patch.object(automation.frappe, 'get_doc', return_value=invoice):
            for reference in ['BANK-REF-1-1', 'DETAIL-123']:
                entry['bank_detail_references'] = ['DETAIL-123']
                entry['candidates'][0]['unique_reference'] = reference
                self.assertIsNotNone(automation._strict_invoice_candidate(
                    MagicMock(company=invoice.company), statement, entry))
            entry['candidates'][0]['unique_reference'] = 'BANK-REF-1-2'
            self.assertIsNone(automation._strict_invoice_candidate(
                MagicMock(company=invoice.company), statement, entry))

    @staticmethod
    def _discount_invoice():
        invoice = TestEbicsAutomation._invoice()
        invoice.update(grand_total=100, conversion_rate=1, posting_date='2026-09-20',
                       payment_schedule=[frappe._dict(payment_term='2 percent 10 days',
                           outstanding=100, paid_amount=0, discounted_amount=0,
                           discount_type='Percentage', discount=2, discount_date='2026-09-30')])
        return invoice

    def test_discount_exact_deadline_and_decimal_rounding(self):
        invoice = self._discount_invoice()
        self.assertEqual(automation._contract_discount(invoice, Decimal('98'), '2026-09-30'), Decimal('2'))
        invoice.grand_total = invoice.outstanding_amount = 12345.67
        invoice.payment_schedule[0].outstanding = 12345.67
        self.assertEqual(automation._contract_discount(invoice, Decimal('12098.76'), '2026-09-30'), Decimal('246.91'))

    def test_discount_rejects_unexplained_difference_late_partial_supplier_or_used_term(self):
        for key, value in [('discount_date', '2026-09-27'), ('paid_amount', 1),
                           ('discounted_amount', 1), ('outstanding', 99),
                           ('discount', -2), ('discount', 'NaN'), ('discount_type', 'Unknown')]:
            invoice = self._discount_invoice()
            invoice.payment_schedule[0][key] = value
            self.assertIsNone(automation._contract_discount(invoice, Decimal('98'), '2026-09-28'))
        for key, value in [('supplier', 'Supplier'), ('conversion_rate', 1.1),
                           ('grand_total', 101), ('is_return', 1), ('posting_date', '2026-09-29')]:
            invoice = self._discount_invoice()
            invoice[key] = value
            self.assertIsNone(automation._contract_discount(invoice, Decimal('98'), '2026-09-28'))
        invoice = self._discount_invoice()
        self.assertIsNone(automation._contract_discount(invoice, Decimal('97.99'), '2026-09-28'))
        invoice.payment_schedule.append(invoice.payment_schedule[0].copy())
        self.assertIsNone(automation._contract_discount(invoice, Decimal('98'), '2026-09-28'))

    def test_discount_match_still_requires_strong_invoice_reference(self):
        statement, entry = self._candidate()
        entry['amount'] = '98.00'
        entry['candidates'][0]['amount'] = 98
        invoice = self._discount_invoice()
        with patch.object(automation.frappe, 'get_doc', return_value=invoice):
            self.assertIsNotNone(automation._strict_invoice_candidate(MagicMock(company=invoice.company), statement, entry))
            entry['candidates'][0]['transaction_reference'] = 'Thanks for your service'
            self.assertIsNone(automation._strict_invoice_candidate(MagicMock(company=invoice.company), statement, entry))

    def test_account_number_is_not_a_unique_bank_payment_reference(self):
        statement, entry = self._candidate()
        statement['iban'] = entry['reference']
        self.assertIsNone(automation._strict_invoice_candidate(MagicMock(), statement, entry))

    def test_non_finite_money_is_not_accepted(self):
        for value in ['NaN', 'Infinity', '-Infinity']:
            self.assertIsNone(automation._money(value))

    @staticmethod
    def _movement_entry(reference='BANK-MOVEMENT-1', amount='100.00'):
        statement = {
            'account': '1021 - Bank EUR', 'currency': 'EUR', 'iban': 'CH1',
            'file_sha256': 'f' * 64, 'statement_id': 'STATEMENT-1',
            'statement_index': 0,
        }
        entry = {
            'index': 0, 'issues': [], 'status': 'BOOK', 'amount': amount,
            'credit_debit': 'DBIT', 'booking_date': '2026-11-17',
            'value_date': '2026-11-17', 'detail_count': 1,
            'reference': 'ENTRY-REF', 'entry_reference': None,
            'bank_reference_ids': {'uetr': [reference]},
            'bank_detail_references': [reference], 'candidates': [],
            'xml': '<Ntry><Amt Ccy="EUR">{0}</Amt></Ntry>'.format(amount),
        }
        return statement, entry

    def test_movement_identity_is_stable_across_053_054_and_changed_content_conflicts(self):
        connection = MagicMock(company='KT Wärmesysteme AG')
        statement, entry = self._movement_entry()
        bank_account = frappe._dict(name='Firmenkonto EUR', company=connection.company)
        with patch.object(automation.frappe.db, 'get_values', side_effect=[
                [bank_account], [], [], [], [], [], [bank_account], [], [], [], [], []]):
            first = automation._movement_plan(connection, statement, entry)
            second = automation._movement_plan(connection, statement, dict(entry))
        self.assertEqual(first['state'], 'create')
        self.assertEqual(first['identity'], second['identity'])
        self.assertEqual(first['fingerprint'], second['fingerprint'])

        changed = dict(entry, amount='101.00')
        self.assertEqual(
            automation._movement_identity(connection, statement, first['kind'], first['reference']),
            first['identity'])
        self.assertNotEqual(
            automation._movement_fingerprint(connection, statement, changed,
                                             first['kind'], first['reference']),
            first['fingerprint'])

    def test_legacy_bank_transaction_is_adopted_only_by_exact_reference(self):
        connection = MagicMock(company='KT Wärmesysteme AG')
        statement, entry = self._movement_entry(reference='BANK-REF-1')
        bank_account = frappe._dict(name='Firmenkonto EUR', company=connection.company)
        legacy = frappe._dict(
            name='ACC-BTN-2026-00001', docstatus=1, date='2026-11-17',
            company=connection.company, bank_account=bank_account.name, currency='EUR', deposit=0, withdrawal=100,
            transaction_id='BANK-REF-1', reference_number=None,
            custom_ebics_movement_id=None, custom_ebics_movement_fingerprint=None)
        with patch.object(automation.frappe.db, 'get_values', side_effect=[[bank_account], [], [], [], [], [legacy]]):
            self.assertEqual(automation._movement_plan(connection, statement, entry)['state'], 'adopt')

        legacy.transaction_id = 'ANOTHER-REAL-MOVEMENT'
        with patch.object(automation.frappe.db, 'get_values', side_effect=[[bank_account], [], [], [], [], [legacy]]):
            result = automation._movement_plan(connection, statement, entry)
        self.assertEqual(result['state'], 'review')
        self.assertEqual(result['reason'], 'legacy_bank_transaction_conflict')

    def test_native_movement_creation_submits_no_payment_or_gl_allocation(self):
        connection = MagicMock(company='KT Wärmesysteme AG')
        statement, entry = self._movement_entry()
        plan = {
            'state': 'create', 'identity': 'EBICS-MOV-' + 'a' * 64,
            'fingerprint': 'b' * 64, 'reference': 'BANK-MOVEMENT-1',
            'bank_account': 'Firmenkonto EUR', 'description': 'Bank movement',
            'party': {}, 'entry_sha256': 'c' * 64, 'aliases': ['EBICS-MOV-' + 'a' * 64],
        }
        values = {}
        transaction = MagicMock()
        transaction.name = 'ACC-BTN-2026-00099'
        transaction.docstatus = 0
        transaction.payment_entries = []
        transaction.insert.return_value = transaction

        def get_value(key, default=None):
            if key == automation._MOVEMENT_ID_FIELD:
                return plan['identity']
            if key == automation._MOVEMENT_FINGERPRINT_FIELD:
                return plan['fingerprint']
            return values.get(key, default)

        transaction.get.side_effect = get_value
        transaction.submit.side_effect = lambda: setattr(transaction, 'docstatus', 1)
        with (patch.object(automation.frappe, 'get_doc', side_effect=lambda payload: (
                values.update(payload) or transaction)),
              patch.object(automation.frappe.db, 'savepoint'),
              patch.object(automation.frappe.db, 'rollback'),
              patch.object(automation, '_statement_bank_account', return_value=plan['bank_account']),
              patch.object(automation, '_movement_plan', return_value=plan) as recheck,
              patch.object(automation, '_claim_movement_aliases') as claim):
            result = automation._apply_movement_plan(
                connection, statement, entry, 'EBICS-DOWNLOAD-1', plan)
        recheck.assert_called_once_with(connection, statement, entry, current=True)
        claim.assert_called_once_with(connection, statement, 'EBICS-DOWNLOAD-1', transaction, plan)
        self.assertEqual(result['state'], 'created')
        transaction.insert.assert_called_once_with(ignore_permissions=True)
        transaction.submit.assert_called_once_with()
        self.assertNotIn('payment_entries', values)
        self.assertNotIn('status', values)
        self.assertEqual(values['withdrawal'], 100.0)
        self.assertEqual(values['deposit'], 0)

    def test_historical_movement_backfill_is_dry_run_and_fail_closed(self):
        connection = MagicMock(name='AKB')
        connection.name = 'AKB'
        clean_plan = {
            'receipts_checked': 4, 'entries_checked': 5, 'created': 5,
            'adopted': 0, 'existing': 0, 'review': 0, 'review_reasons': {},
        }
        review_plan = {**clean_plan, 'created': 4, 'review': 1,
                       'review_reasons': {'legacy_bank_transaction_conflict': 1}}
        with (patch.object(automation.frappe, 'only_for') as only_for,
              patch.object(automation.frappe, 'cache'),
              patch.object(automation.frappe, 'get_doc', return_value=connection),
              patch.object(automation, '_accounts'),
              patch.object(automation, '_historical_movement_pass', return_value=clean_plan) as run,
              patch.object(automation.frappe.db, 'commit') as commit):
            result = automation.mirror_historical_bank_movements('AKB')
        self.assertEqual(result['status'], 'dry_run')
        only_for.assert_called_once_with(('Accounts Manager', 'System Manager'))
        connection.check_permission.assert_called_once_with('read')
        run.assert_called_once_with(connection, apply=False)
        commit.assert_not_called()

        with (patch.object(automation.frappe, 'only_for'),
              patch.object(automation.frappe, 'cache'),
              patch.object(automation.frappe, 'get_doc', return_value=connection),
              patch.object(automation, '_accounts'),
              patch.object(automation, '_historical_movement_pass', return_value=review_plan) as run,
              patch.object(automation.frappe.db, 'commit') as commit):
            result = automation.mirror_historical_bank_movements('AKB', apply=True)
        self.assertEqual(result['status'], 'review_required')
        self.assertEqual(run.call_count, 1)
        commit.assert_not_called()

    def test_scoped_historical_movements_preserve_other_account_rows(self):
        connection = frappe._dict(name='AKB')
        record = MagicMock()
        record.name = 'DOWNLOAD-1'
        record.profile = automation.PROFILE
        record.payload_sha256 = 'b' * 64
        previous = {
            'file_sha256': 'a' * 64, 'statement_index': 1, 'entry_index': 1,
            'bank_transaction': 'CHF-EXISTING',
        }
        record.movement_map_json = json.dumps([previous])
        statements = [
            {'account': 'CHF', 'file_sha256': 'a' * 64, 'statement_index': 1,
             'entries': [{'index': 1}]},
            {'account': 'EUR', 'file_sha256': 'a' * 64, 'statement_index': 2,
             'entries': [{'index': 1}]},
        ]
        result = {'state': 'would_create', 'entry_sha256': 'c' * 64, 'identity': 'id'}
        with (patch.object(automation.frappe, 'get_all', return_value=[record.name]),
              patch.object(automation.frappe, 'get_doc', return_value=record),
              patch.object(automation, '_verify_receipt'),
              patch.object(automation, '_new_hashes_for_record'),
              patch.object(automation, '_preview', return_value={'statements': statements}),
              patch.object(automation, '_mirror_bank_entry', return_value=result) as mirror):
            dry = automation._historical_movement_pass(connection, apply=False, ledger_account='EUR')
            self.assertEqual(dry['entries_checked'], 1)
            self.assertEqual(dry['created'], 1)
            self.assertRegex(dry['plan_sha256'], r'^[0-9a-f]{64}$')
            self.assertEqual(mirror.call_args.args[1]['account'], 'EUR')
            mirror.assert_called_once()
            record.db_set.assert_not_called()
            mirror.return_value = {**result, 'state': 'created', 'bank_transaction': 'EUR-NEW'}
            applied = automation._historical_movement_pass(connection, apply=True, ledger_account='EUR')
        self.assertEqual(applied['created'], 1)
        updates = record.db_set.call_args.args[0]
        self.assertEqual(updates['mirrored_count'], 2)
        history = json.loads(updates['movement_map_json'])
        self.assertEqual(history[0], previous)
        self.assertEqual(history[1]['bank_transaction'], 'EUR-NEW')

    def test_scoped_historical_apply_requires_the_same_plan(self):
        connection = MagicMock()
        connection.name = 'AKB'
        connection.company = 'Test Company'
        account = MagicMock()
        account.name = 'EUR-BANK'
        account.company = connection.company
        account.account = 'EUR-LEDGER'
        account.is_company_account = 1
        account.disabled = 0
        digest = 'a' * 64
        dry = {'plan_sha256': digest, 'review': 0}
        with (patch.object(automation.frappe, 'only_for'),
              patch.object(automation.frappe, 'cache'),
              patch.object(automation.frappe, 'get_doc', side_effect=[connection, account]),
              patch.object(automation, '_accounts', return_value=[account.account]),
              patch.object(automation, '_statement_bank_account', return_value=account.name),
              patch.object(automation, '_historical_movement_pass', return_value=dry) as run,
              patch.object(automation.frappe.db, 'commit') as commit):
            with self.assertRaises(ValueError):
                automation.mirror_historical_bank_movements('AKB', apply=True, bank_account=account.name)
            result = automation.mirror_historical_bank_movements(
                'AKB', apply=True, bank_account=account.name, expected_plan_sha256='b' * 64)
            self.assertEqual(result['status'], 'plan_changed')
            run.assert_called_once_with(connection, apply=False, ledger_account=account.account)
            commit.assert_not_called()

    def test_download_targeted_apply_rechecks_and_applies_the_exact_plan(self):
        connection = MagicMock(name="connection")
        connection.name = "AKB"
        digest = "a" * 64
        dry = {
            "plan_sha256": digest, "review": 0,
            "receipts_checked": 2, "entries_checked": 3,
            "created": 1, "adopted": 0, "existing": 2,
            "payments_to_link": 1, "payments_linked": 0,
        }
        applied = {**dry, "payments_linked": 1}
        with (patch.object(automation.frappe, "only_for"),
              patch.object(automation.frappe, "cache"),
              patch.object(automation.frappe, "get_doc", return_value=connection),
              patch.object(automation, "_accounts"),
              patch.object(automation, "_historical_movement_pass",
                           side_effect=[dry, applied]) as run,
              patch.object(automation.frappe.db, "commit") as commit):
            result = automation.mirror_historical_bank_movements(
                "AKB", apply=True,
                download_names=["DOWNLOAD-2", "DOWNLOAD-1"],
                expected_plan_sha256=digest,
            )
        self.assertEqual(result["status"], "applied")
        self.assertEqual(run.call_args_list, [
            call(
                connection, apply=False,
                download_names=("DOWNLOAD-1", "DOWNLOAD-2")),
            call(
                connection, apply=True,
                download_names=("DOWNLOAD-1", "DOWNLOAD-2")),
        ])
        commit.assert_called_once_with()

    def test_only_posted_exact_bank_payment_resolves_suppressed_candidate(self):
        statement, entry = self._candidate()
        statement['account'] = 'BANK'
        payment = frappe._dict(name='ACC-PAY-1', paid_amount=100, received_amount=100,
            paid_from_account_currency='CHF', paid_to_account_currency='CHF')
        with patch.object(automation.frappe, 'get_all', return_value=[payment]) as lookup:
            self.assertTrue(automation._already_booked_entry(MagicMock(), statement, entry))
            self.assertEqual(lookup.call_args.kwargs['filters']['docstatus'], 1)
            payment.received_amount = 99
            self.assertFalse(automation._already_booked_entry(MagicMock(), statement, entry))
        with patch.object(automation.frappe, 'get_all', return_value=[]):
            self.assertFalse(automation._already_booked_entry(MagicMock(), statement, entry))

    def test_cross_export_reference_resolves_exactly_one_paid_purchase_invoice(self):
        cases = [
            ('1592469660', 'K 1 180 533 / RNUH', 'Kantonales Steueramt Aargau', '63.60'),
            ('1592469678', '11794472', 'Coop Pronto AG', '184.85'),
        ]
        for identity, invoice_reference, supplier, amount in cases:
            with self.subTest(identity=identity):
                statement = {'account': 'BANK', 'currency': 'CHF', 'iban': 'CH1'}
                entry = {
                    'issues': [], 'detail_count': 1, 'amount': amount, 'credit_debit': 'DBIT',
                    'booking_date': '2026-11-02', 'reference': f'O/{identity}',
                    'entry_reference': None, 'bank_detail_references': [],
                    'candidates': [{
                        'amount': float(amount), 'currency': 'CHF', 'credit_debit': 'DBIT',
                        'date': '2026-11-02', 'party_match': supplier,
                        'transaction_reference': invoice_reference,
                        'unique_reference': f'O/{identity}-1', 'invoice_matches': None,
                        'matched_amount': 0,
                    }],
                }
                row = frappe._dict(
                    name=f'ACC-PAY-{identity}', paid_amount=amount, received_amount=amount,
                    paid_from_account_currency='CHF', paid_to_account_currency='CHF',
                    party_type='Supplier', party=supplier,
                    remarks=f'Zahlung via E-Banking {identity}; {invoice_reference}')
                payment = frappe._dict(row)
                payment.update(docstatus=1, company='KT Wärmesysteme AG', payment_type='Pay',
                    paid_from='BANK', posting_date='2026-11-02', references=[frappe._dict(
                    reference_doctype='Purchase Invoice', reference_name=f'PINV-{identity}',
                    allocated_amount=amount)])
                invoice = frappe._dict(
                    name=f'PINV-{identity}', docstatus=1, company='KT Wärmesysteme AG',
                    supplier=supplier, currency='CHF', outstanding_amount=0,
                    bill_no=invoice_reference, esr_reference=None,
                    esr_reference_number=None, reference_number_full=None)

                def get_doc(doctype, name):
                    return payment if doctype == 'Payment Entry' else invoice

                with (patch.object(automation.frappe, 'get_all', side_effect=[[], [row]]),
                      patch.object(automation.frappe, 'get_doc', side_effect=get_doc)):
                    self.assertTrue(automation._already_booked_entry(
                        MagicMock(company='KT Wärmesysteme AG'), statement, entry))

    def test_cross_export_reference_resolves_one_paid_multi_invoice_payment(self):
        statement, entry = self._multi_invoice_candidate()
        statement.update(account="AKB EUR bank account", iban="CH1")
        entry.update(reference="O/1597514938", bank_detail_references=[])
        entry["candidates"][0].update(unique_reference="O/1597514938-1")
        row = frappe._dict(
            name="ACC-PAY-2026-00084", paid_amount=551.80, received_amount=551.80,
            paid_from_account_currency="EUR", paid_to_account_currency="EUR",
            party_type="Supplier", party="Kronoterm d.o.o.",
            remarks="Zahlung via E-Banking 1597514938; 26-395-000083 26-395-000094")
        payment = frappe._dict(row)
        payment.update(docstatus=1, company="KT Wärmesysteme AG", payment_type="Pay",
                       paid_from="AKB EUR bank account", posting_date="2026-11-17",
                       references=[
                           frappe._dict(reference_doctype="Purchase Invoice",
                                        reference_name="ACC-PINV-2026-00084", allocated_amount=254),
                           frappe._dict(reference_doctype="Purchase Invoice",
                                        reference_name="ACC-PINV-2026-00085", allocated_amount=297.80),
                       ])
        invoices = self._multi_invoices(outstanding=0)

        def get_doc(doctype, name):
            if doctype == "Payment Entry":
                return payment
            return invoices[0] if name == invoices[0].name else invoices[1]

        with (patch.object(automation.frappe, "get_all", side_effect=[[], [row]]),
              patch.object(automation.frappe, "get_doc", side_effect=get_doc)):
            self.assertTrue(automation._already_booked_entry(
                MagicMock(company="KT Wärmesysteme AG"), statement, entry))

    def test_cross_export_match_fails_closed_without_labelled_identity_or_paid_invoice(self):
        statement = {'account': 'BANK', 'currency': 'CHF', 'iban': 'CH1'}
        entry = {
            'issues': [], 'detail_count': 1, 'amount': '63.60', 'credit_debit': 'DBIT',
            'booking_date': '2026-11-02', 'reference': 'O/1592469660',
            'entry_reference': None, 'candidates': [{
                'amount': 63.60, 'currency': 'CHF', 'credit_debit': 'DBIT',
                'date': '2026-11-02', 'party_match': 'Kantonales Steueramt Aargau',
                'transaction_reference': 'K 1 180 533 / RNUH',
            }],
        }
        row = frappe._dict(
            name='ACC-PAY-2026-00070', paid_amount=63.60, received_amount=63.60,
            paid_from_account_currency='CHF', paid_to_account_currency='CHF',
            party_type='Supplier', party='Kantonales Steueramt Aargau',
            remarks='Eine andere Nummer 1592469660')
        with patch.object(automation.frappe, 'get_all', side_effect=[[], [row]]):
            self.assertFalse(automation._already_booked_entry(
                MagicMock(company='KT Wärmesysteme AG'), statement, entry))

        row.remarks = 'E-Banking 1592469660'
        payment = frappe._dict(row)
        payment.update(docstatus=1, company='KT Wärmesysteme AG', payment_type='Pay',
            paid_from='BANK', posting_date='2026-11-02', references=[frappe._dict(
            reference_doctype='Purchase Invoice', reference_name='ACC-PINV-2026-00017',
            allocated_amount=63.60)])
        invoice = frappe._dict(
            name='ACC-PINV-2026-00017', docstatus=1, company='KT Wärmesysteme AG',
            supplier='Kantonales Steueramt Aargau', currency='CHF', outstanding_amount=1,
            bill_no='K 1 180 533 / RNUH', esr_reference=None,
            esr_reference_number=None, reference_number_full=None)
        with (patch.object(automation.frappe, 'get_all', side_effect=[[], [row]]),
              patch.object(automation.frappe, 'get_doc', side_effect=[payment, invoice])):
            self.assertFalse(automation._already_booked_entry(
                MagicMock(company='KT Wärmesysteme AG'), statement, entry))

    def test_processing_links_proven_existing_payment_without_recreating_it(self):
        entry = {'issues': [], 'candidates': [{'party_match': 'SUPPLIER'}]}
        record = MagicMock(
            ack_state='Confirmed', new_file_hashes_json=json.dumps(['digest']),
            profile=automation.PROFILE, booked_count=2)
        record.name = 'EBICS-1'
        with (patch.object(automation, '_verify_receipt', return_value=b'payload'),
              patch.object(automation, '_preview', return_value={
                  'statements': [{'entries': [entry]}]}),
              patch.object(automation, '_mirror_bank_entry', return_value={
                  'state': 'created', 'identity': 'EBICS-MOV-1',
                  'entry_sha256': 'a' * 64, 'bank_transaction': 'ACC-BTN-1'}),
              patch.object(automation, '_bank_transaction_is_reconciled', return_value=False),
              patch.object(automation, '_existing_booked_payment_name',
                           return_value='ACC-PAY-1') as existing,
              patch.object(automation, '_link_existing_payment_to_bank_transaction') as link,
              patch.object(automation, '_book_exact_match') as book):
            result = automation._process_download(MagicMock(), record)
        self.assertEqual(result, {'booked': 0, 'review': 0})
        existing.assert_called_once()
        link.assert_called_once_with(
            ANY, ANY, entry,
            'EBICS-1', 'ACC-BTN-1', 'ACC-PAY-1')
        book.assert_not_called()
        self.assertEqual(record.booked_count, 2)
        update = record.db_set.call_args.args[0]
        self.assertNotIn("booked_count", update)
        self.assertEqual(update["review_count"], 0)
        self.assertEqual(update["mirrored_count"], 1)
        self.assertEqual(json.loads(update["movement_map_json"])[0]["bank_transaction"], "ACC-BTN-1")
        self.assertEqual(update["processing_state"], "Completed")
        self.assertTrue(record.db_set.call_args.kwargs["commit"])

    def test_receipt_count_and_payment_commit_before_finalization(self):
        entry = {"issues": []}
        record = MagicMock(ack_state="Confirmed", new_file_hashes_json='["hash"]',
                           profile=automation.PROFILE,
                           booked_count=2)
        record.name = "EBICS-1"
        calls = MagicMock()
        record.db_set = calls.finalize
        calls.finalize.side_effect = [InterruptedError, None]
        calls.book.return_value = True
        movement = {"state": "created", "identity": "EBICS-MOV-1",
                    "entry_sha256": "a" * 64, "bank_transaction": "ACC-BTN-1"}
        with (patch.object(automation, "_verify_receipt", return_value=b"payload"),
              patch.object(automation, "_preview", return_value={"statements": [{"entries": [entry]}]}),
              patch.object(automation, "_mirror_bank_entry",
                           side_effect=[movement, {**movement, "state": "existing"}]),
              patch.object(automation, "_bank_transaction_is_reconciled",
                           side_effect=[False, True]),
              patch.object(automation, "_existing_booked_payment_name", return_value=None),
              patch.object(automation, "_book_exact_match", calls.book),
              patch.object(automation.frappe.db, "savepoint"),
              patch.object(automation.frappe.db, "set_value", calls.count),
              patch.object(automation.frappe.db, "commit", calls.commit)):
            with self.assertRaises(InterruptedError):
                automation._process_download(MagicMock(), record)
            replay = automation._process_download(MagicMock(), record)
        self.assertEqual([call[0] for call in calls.mock_calls], ["book", "count", "commit", "finalize", "finalize"])
        self.assertEqual(calls.book.call_args.args[3:], ("EBICS-1", "ACC-BTN-1"))
        calls.count.assert_called_once_with("EBICS Download", "EBICS-1", "booked_count", 3, update_modified=False)
        self.assertEqual(record.booked_count, 3)
        self.assertEqual(replay, {"booked": 0, "review": 0})
        update = calls.finalize.call_args.args[0]
        self.assertNotIn("booked_count", update)
        self.assertEqual(update["mirrored_count"], 1)
        self.assertEqual(json.loads(update["movement_map_json"])[0]["bank_transaction"], "ACC-BTN-1")

    def test_native_movement_party_treats_legacy_placeholder_as_optional(self):
        self.assertEqual(automation._movement_party({"candidates": [
            {"party_name": "???", "party_iban": "???"}]}), {})
        self.assertEqual(automation._movement_party({"candidates": [
            {"party_name": "Test Company", "party_iban": "???"}]}), {"bank_party_name": "Test Company"})
        self.assertEqual(automation._movement_party({"candidates": [
            {"party_name": "Test Company", "party_iban": "CH9300762011623852957"}]}),
            {"bank_party_name": "Test Company", "bank_party_iban": "CH9300762011623852957"})

    def test_receipt_conflict_reloads_durable_progress_before_retry(self):
        old = MagicMock(booked_count=2)
        old.name = "EBICS-1"
        fresh = MagicMock(booked_count=3)
        with (patch.object(automation, "_process_confirmed_download",
                           side_effect=[frappe.QueryDeadlockError(), 2]) as process,
              patch.object(frappe.db, "rollback") as rollback,
              patch.object(frappe, "get_doc", return_value=fresh) as reload):
            result = automation._process_download("connection", old)
        self.assertEqual(result, {"booked": 1, "review": 2})
        self.assertEqual([row.args for row in process.call_args_list],
                         [("connection", old), ("connection", fresh)])
        rollback.assert_called_once_with()
        reload.assert_called_once_with("EBICS Download", "EBICS-1")

    def test_failed_receipt_progress_write_rolls_back_the_payment(self):
        entry = {"issues": []}
        record = MagicMock(ack_state="Confirmed", new_file_hashes_json='["hash"]',
                           profile=automation.PROFILE,
                           booked_count=0)
        record.name = "EBICS-1"
        movement = {"state": "created", "identity": "EBICS-MOV-1",
                    "entry_sha256": "a" * 64, "bank_transaction": "ACC-BTN-1"}
        with (patch.object(automation, "_verify_receipt", return_value=b"payload"),
              patch.object(automation, "_preview", return_value={"statements": [{"entries": [entry]}]}),
              patch.object(automation, "_mirror_bank_entry", return_value=movement),
              patch.object(automation, "_bank_transaction_is_reconciled", return_value=False),
              patch.object(automation, "_existing_booked_payment_name", return_value=None),
              patch.object(automation, "_book_exact_match", return_value=True),
              patch.object(automation.frappe.db, "savepoint") as savepoint,
              patch.object(automation.frappe.db, "set_value", side_effect=RuntimeError),
              patch.object(automation.frappe.db, "commit") as commit,
              patch.object(automation.frappe.db, "rollback") as rollback,
              patch.object(automation.frappe, "log_error")):
            result = automation._process_download(MagicMock(), record)
        self.assertEqual(result, {"booked": 0, "review": 1})
        rollback.assert_called_once_with(save_point=savepoint.call_args.args[0])
        commit.assert_not_called()
        self.assertEqual(record.booked_count, 0)
        update = record.db_set.call_args.args[0]
        self.assertNotIn("booked_count", update)
        self.assertEqual(update["review_count"], 1)
        self.assertEqual(update["mirrored_count"], 1)
        self.assertEqual(update["processing_state"], "Review")
        self.assertTrue(record.db_set.call_args.kwargs["commit"])

    def test_targeted_historical_backfill_plans_and_links_existing_payment(self):
        connection = frappe._dict(name="AKB")
        record = MagicMock(
            profile=automation.PROFILE,
            payload_sha256="b" * 64, movement_map_json="[]")
        record.name = "DOWNLOAD-1"
        statement = {
            "account": "CHF", "currency": "CHF", "file_sha256": "a" * 64,
            "statement_index": 0, "entries": [{
                "index": 0, "issues": [], "detail_count": 1, "amount": "100.00",
                "credit_debit": "CRDT", "booking_date": "2026-12-01",
            }],
        }
        dry_movement = {
            "state": "would_create", "identity": "EBICS-MOV-1",
            "entry_sha256": "c" * 64,
        }
        with (patch.object(automation.frappe, "get_all", return_value=[record.name]),
              patch.object(automation.frappe, "get_doc", return_value=record),
              patch.object(automation, "_verify_receipt"),
              patch.object(automation, "_new_hashes_for_record"),
              patch.object(automation, "_preview", return_value={"statements": [statement]}),
              patch.object(automation, "_mirror_bank_entry", return_value=dry_movement),
              patch.object(automation, "_existing_booked_payment_name", return_value="ACC-PAY-1")):
            dry = automation._historical_movement_pass(
                connection, apply=False, download_names=(record.name,))
        self.assertEqual(dry["payments_to_link"], 1)
        self.assertEqual(dry["payments_linked"], 0)
        self.assertRegex(dry["plan_sha256"], r"^[0-9a-f]{64}$")

        applied_movement = {
            **dry_movement, "state": "created", "bank_transaction": "ACC-BTN-1",
        }
        with (patch.object(automation.frappe, "get_all", return_value=[record.name]),
              patch.object(automation.frappe, "get_doc", return_value=record),
              patch.object(automation, "_verify_receipt"),
              patch.object(automation, "_new_hashes_for_record"),
              patch.object(automation, "_preview", return_value={"statements": [statement]}),
              patch.object(automation, "_mirror_bank_entry", return_value=applied_movement),
              patch.object(automation, "_existing_booked_payment_name", return_value="ACC-PAY-1"),
              patch.object(automation, "_bank_transaction_is_reconciled", return_value=False),
              patch.object(automation, "_link_existing_payment_to_bank_transaction",
                           return_value=True) as link):
            applied = automation._historical_movement_pass(
                connection, apply=True, download_names=(record.name,))
        self.assertEqual(applied["payments_to_link"], 1)
        self.assertEqual(applied["payments_linked"], 1)
        link.assert_called_once_with(
            connection, statement, statement["entries"][0], record.name,
            "ACC-BTN-1", "ACC-PAY-1")

    @staticmethod
    def _invoice():
        return frappe._dict(name="SINV-1", docstatus=1, company="KT Wärmesysteme AG",
                            customer="CUST-1", outstanding_amount=100, currency="CHF",
                            bill_no=None, esr_reference=None, esr_reference_number=None,
                            reference_number_full=None)

    @staticmethod
    def _multi_invoice_candidate():
        candidate = {
            "amount": 551.80, "matched_amount": 551.80, "currency": "EUR",
            "credit_debit": "DBIT", "date": "2026-11-17", "unique_reference": "BANK-REF-2",
            "invoice_matches": ["ACC-PINV-2026-00084", "ACC-PINV-2026-00085"],
            "party_match": "Kronoterm d.o.o.",
            "transaction_reference": "26-395-000083 / 26-395-000094",
        }
        statement = {"balance_check": "matched", "currency": "EUR"}
        entry = {
            "issues": [], "detail_count": 1, "candidates": [candidate], "amount": "551.80",
            "credit_debit": "DBIT", "booking_date": "2026-11-17", "reference": "BANK-REF-2",
            "entry_reference": None,
        }
        return statement, entry

    @staticmethod
    def _multi_invoices(outstanding=None):
        first = 254 if outstanding is None else outstanding
        second = 297.80 if outstanding is None else outstanding
        return [
            frappe._dict(name="ACC-PINV-2026-00084", docstatus=1,
                         company="KT Wärmesysteme AG", supplier="Kronoterm d.o.o.",
                         outstanding_amount=first, currency="EUR", bill_no="26-395-000083",
                         esr_reference=None, esr_reference_number=None, reference_number_full=None),
            frappe._dict(name="ACC-PINV-2026-00085", docstatus=1,
                         company="KT Wärmesysteme AG", supplier="Kronoterm d.o.o.",
                         outstanding_amount=second, currency="EUR", bill_no="26-395-000094",
                         esr_reference=None, esr_reference_number=None, reference_number_full=None),
        ]

    @staticmethod
    def _unreferenced_purchase_candidate(amount):
        candidate = {
            "amount": amount,
            "matched_amount": 0.0,
            "currency": "CHF",
            "credit_debit": "DBIT",
            "date": "2026-12-02",
            "unique_reference": "BANK-REF-3",
            "invoice_matches": None,
            "party_match": "SUP-1",
            "party_name": "Supplier AG",
            "transaction_reference": "opaque-bank-reference",
            "expense_matches": None,
        }
        statement = {"balance_check": "matched", "currency": "CHF"}
        entry = {
            "issues": [],
            "detail_count": 1,
            "candidates": [candidate],
            "amount": str(amount),
            "credit_debit": "DBIT",
            "booking_date": "2026-12-02",
            "reference": "BANK-REF-3",
            "entry_reference": None,
        }
        return statement, entry

    @staticmethod
    def _unreferenced_purchase_invoices():
        return [
            frappe._dict(name="PINV-1", docstatus=1, company="KT Wärmesysteme AG",
                         supplier="SUP-1", outstanding_amount=60.20, currency="CHF",
                         posting_date="2026-12-01", is_return=0,
                         bill_no="INV-1", esr_reference=None,
                         esr_reference_number=None, reference_number_full=None),
            frappe._dict(name="PINV-2", docstatus=1, company="KT Wärmesysteme AG",
                         supplier="SUP-1", outstanding_amount=59.00, currency="CHF",
                         posting_date="2026-12-02", is_return=0,
                         bill_no="INV-2", esr_reference=None,
                         esr_reference_number=None, reference_number_full=None),
        ]
