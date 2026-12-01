import unittest
from uuid import uuid4

import frappe

from erpnextswiss.erpnextswiss import looker
from erpnextswiss.erpnextswiss.report.account_sheets import account_sheets
from erpnextswiss.erpnextswiss.report.account_sheets_with_tax_codes import account_sheets_with_tax_codes
from erpnextswiss.scripts.crm_tools import get_primary_supplier_address


class TestUpstreamV16Native(unittest.TestCase):
    def setUp(self):
        self.user = frappe.session.user
        self.savepoint = "upstream_" + uuid4().hex
        frappe.set_user("Administrator")
        frappe.db.savepoint(self.savepoint)
        self.addCleanup(self.rollback_test)

    def rollback_test(self):
        try:
            frappe.db.rollback(save_point=self.savepoint)
        finally:
            frappe.set_user(self.user)

    def test_looker_uses_the_native_query_with_permission_and_no_page_cap(self):
        expected = frappe.get_all("Country", fields=["name", "code"])
        self.assertGreater(len(expected), 20)
        self.assertCountEqual(
            [(row.name, row.code) for row in expected],
            [(row["name"], row["code"]) for row in looker.get_data("Country", fields="name,code")],
        )
        self.assertIn("error", looker.get_data("%55ser", fields="name"))

    def test_supplier_address_lookup_binds_the_name_in_native_sql(self):
        supplier = "O'Reilly " + uuid4().hex
        address_name = "Upstream test " + uuid4().hex
        frappe.get_doc({
            "doctype": "Address", "name": address_name, "address_title": address_name,
            "address_type": "Billing", "address_line1": "Teststrasse 1", "city": "Bern",
            "country": "Switzerland", "is_primary_address": 1,
        }).db_insert()
        frappe.get_doc({
            "doctype": "Dynamic Link", "name": uuid4().hex, "parenttype": "Address",
            "parent": address_name, "parentfield": "links", "link_doctype": "Supplier", "link_name": supplier,
            "idx": 1,
        }).db_insert()
        self.assertEqual(get_primary_supplier_address(supplier).name, address_name)

    def test_ledger_reports_keep_their_company_and_optional_filters(self):
        filters = frappe._dict({
            "company": "O'Reilly " + uuid4().hex, "from_date": "2026-01-01", "to_date": "2026-01-31",
            "from_account": "1000", "to_account": "9999", "cost_center": "Company's test cost center",
        })
        for report in (account_sheets, account_sheets_with_tax_codes):
            with self.subTest(report=report.__name__):
                self.assertEqual(report.get_data(filters), [])
