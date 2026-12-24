# -*- coding: utf-8 -*-
# Copyright (c) 2018, libracore (https://www.libracore.com) and Contributors
# See license.txt
from __future__ import unicode_literals

import frappe
import unittest
from unittest.mock import MagicMock, patch
from datetime import date, datetime, timezone

from erpnextswiss.erpnextswiss.doctype.payment_proposal.payment_proposal import (
	PaymentProposal,
	_normalize_payment_date,
	_resolve_supplier_payment_account,
)

from erpnextswiss.erpnextswiss.iso20022 import (
	create_message_id,
	create_payment_file_name,
	is_qr_iban,
	is_valid_qr_reference,
	resolve_invoice_payment_details,
)

class TestPaymentProposal(unittest.TestCase):
	def test_single_active_ebics_connection_is_available_without_statement(self):
		proposal = PaymentProposal({
			'doctype': 'Payment Proposal', 'company': 'KT Wärmesysteme AG',
			'pay_from_account': 'AKB EUR',
		})
		proposal.check_permission = MagicMock()
		account = frappe._dict(company='KT Wärmesysteme AG', iban='CH5900761649749632003')
		with patch.object(frappe.db, 'get_value', return_value=account), \
			patch.object(frappe.db, 'sql', return_value=[{'name': 'AKB', 'require_veu': 1}]) as sql:
			result = proposal.has_active_ebics_connection()
		self.assertEqual(result, {'name': 'AKB', 'require_veu': True})
		sql.assert_called_once()

	def test_multiple_ebics_connections_without_statement_are_ambiguous(self):
		proposal = PaymentProposal({
			'doctype': 'Payment Proposal', 'company': 'KT Wärmesysteme AG',
			'pay_from_account': 'AKB EUR',
		})
		proposal.check_permission = MagicMock()
		account = frappe._dict(company='KT Wärmesysteme AG', iban='CH5900761649749632003')
		with patch.object(frappe.db, 'get_value', return_value=account), \
			patch.object(frappe.db, 'sql', side_effect=[
				[{'name': 'AKB', 'require_veu': 1}, {'name': 'OTHER', 'require_veu': 0}],
				[],
			]):
			self.assertEqual(proposal.has_active_ebics_connection(), 0)

	def test_payment_date_accepts_date_objects_and_strings(self):
		today = date(2026, 9, 26)
		self.assertEqual(
			_normalize_payment_date(date(2026, 9, 28), today),
			datetime(2026, 9, 28),
		)
		self.assertEqual(
			_normalize_payment_date("2026-09-28", today),
			datetime(2026, 9, 28),
		)
		self.assertEqual(
			_normalize_payment_date(datetime(2026, 9, 28, 14, 30), today),
			datetime(2026, 9, 28, 14, 30),
		)
		self.assertEqual(
			_normalize_payment_date(date(2026, 9, 25), today),
			datetime(2026, 9, 26),
		)

	def test_supplier_iban_precedes_normalized_bank_accounts(self):
		supplier = frappe._dict(name="SUP-1", iban="CH93 0076 2011 6238 5295 7")
		with patch.object(frappe, "get_all") as get_all:
			self.assertEqual(
				_resolve_supplier_payment_account(supplier, "Example AG"),
				("CH9300762011623852957", None),
			)
		get_all.assert_not_called()

	def test_company_bank_account_does_not_override_supplier_bank_account(self):
		supplier = frappe._dict(name="SUP-1", iban="", default_bank_account="Company CHF")
		account = frappe._dict(
			name="SUP-1 CHF", iban="CH93 0076 2011 6238 5295 7",
			party_type="Supplier", party="SUP-1", company="Example AG",
			disabled=0, is_company_account=0, is_default=1,
		)
		with patch.object(frappe, "get_all", return_value=[account]), patch.object(frappe.db, "get_value") as get_value:
			self.assertEqual(
				_resolve_supplier_payment_account(supplier, "Example AG"),
				("CH9300762011623852957", account),
			)
		get_value.assert_not_called()

	def test_single_active_default_supplier_bank_account_is_used(self):
		supplier = frappe._dict(name="SUP-1", iban="", default_bank_account="")
		account = frappe._dict(
			name="SUP-1 CHF", iban="CH93 0076 2011 6238 5295 7",
			party_type="Supplier", party="SUP-1", company="",
			disabled=0, is_company_account=0, is_default=1,
		)
		with patch.object(frappe, "get_all", return_value=[account]):
			self.assertEqual(
				_resolve_supplier_payment_account(supplier, "Example AG"),
				("CH9300762011623852957", account),
			)

	def test_ambiguous_supplier_bank_accounts_are_never_guessed(self):
		supplier = frappe._dict(name="SUP-1", iban="", default_bank_account="")
		accounts = [
			frappe._dict(
				name="SUP-1 A", iban="CH93 0076 2011 6238 5295 7",
				party_type="Supplier", party="SUP-1", company="",
				disabled=0, is_company_account=0, is_default=1,
			),
			frappe._dict(
				name="SUP-1 B", iban="CH56 0483 5012 3456 7800 9",
				party_type="Supplier", party="SUP-1", company="",
				disabled=0, is_company_account=0, is_default=1,
			),
		]
		with patch.object(frappe, "get_all", return_value=accounts):
			self.assertEqual(_resolve_supplier_payment_account(supplier, "Example AG"), (None, None))

	def test_message_id_is_unique_and_swift_safe(self):
		first = create_message_id()
		second = create_message_id()

		self.assertNotEqual(first, second)
		self.assertRegex(first, r"^MSG-[0-9]{20}-[0-9A-F]{8}$")
		self.assertLessEqual(len(first), 35)

	def test_message_id_and_file_name_are_reproducible(self):
		message_id = create_message_id(
			now=datetime(2026, 7, 23, 7, 1, 15, 123456, tzinfo=timezone.utc),
			entropy="a1b2c3d4",
		)

		self.assertEqual(message_id, "MSG-20260723070115123456-A1B2C3D4")
		self.assertEqual(
			create_payment_file_name(message_id),
			"payments_MSG-20260723070115123456-A1B2C3D4.xml",
		)

	def test_qr_iban_detection(self):
		self.assertTrue(is_qr_iban("CH98 3000 5248 2100 1701 C"))
		self.assertFalse(is_qr_iban("CH86 0076 1649 7496 3200 2"))
		self.assertFalse(is_qr_iban("DE89370400440532013000"))

	def test_qr_reference_validation(self):
		self.assertTrue(is_valid_qr_reference("00 17010 00000 00000 00012 02132"))
		self.assertFalse(is_valid_qr_reference("001701000000000000001202131"))
		self.assertFalse(is_valid_qr_reference("120213"))

	def test_invoice_iban_overrides_supplier_default(self):
		self.assertEqual(
			resolve_invoice_payment_details(
				"CH86 0076 1649 7496 3200 2",
				"CH98 3000 5248 2100 1701 C",
				"CH98 3000 5248 2100 1701 C",
				"ESR",
			),
			("IBAN", "CH8600761649749632002", None),
		)

	def test_invoice_qr_iban_uses_esr_payment_details(self):
		qr_iban = "CH98 3000 5248 2100 1701 C"
		self.assertEqual(
			resolve_invoice_payment_details(qr_iban, "", "", "IBAN"),
			("ESR", "CH983000524821001701C", "CH983000524821001701C"),
		)
