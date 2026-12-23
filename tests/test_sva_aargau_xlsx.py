"""Annual SVA export contract. Set SVA_AARGAU_ORIGINAL to test the portal original."""

import importlib
import io
import json
import os
import sys
import unittest
import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

from erpnextswiss.erpnextswiss.report.annual_salary_sheet import sva_aargau_xlsx as xlsx


NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
MODULE = "erpnextswiss.erpnextswiss.report.annual_salary_sheet.sva_aargau"


def draft(**changes):
    return {
        "employee": "TEST-001", "period_from": "2025-07-01", "period_to": "2025-12-31",
        "canton": "AG", "language": "D", "ahv_wage": "88'234.56", "alv_wage": "74100",
        "fak_paid": "1200,25", "left_employment": 1, "waives_allowance": 1,
        **changes,
    }


class TestSvaExport(unittest.TestCase):
    def setUp(self):
        self.frappe = MagicMock()
        self.frappe._ = lambda message: message
        self.frappe.throw.side_effect = lambda message, *_: self.fail_with_validation_error(message)
        self.frappe.whitelist.side_effect = lambda **_: lambda fn: fn
        self.frappe.request.files = {}
        self.frappe.response = SimpleNamespace()
        self.company = SimpleNamespace(name="TEST CO", company_name="Muster & Partner AG", check_permission=MagicMock())
        self.frappe.get_doc.return_value = self.company
        self.employee = MagicMock()
        self.employee.name = "TEST-001"
        self.employee.employee_name = "Müller, Élise M."
        self.employee.first_name = "Élise"
        self.employee.middle_name = "M."
        self.employee.last_name = "Müller"
        self.employee.gender = "Female"
        self.employee.date_of_birth = date(1961, 2, 14)
        self.employee.date_of_joining = date(2023, 1, 1)
        self.employee.relieving_date = date(2025, 12, 31)
        self.employee.get.return_value = "7560000000019"
        self.frappe.get_list.side_effect = self.get_list
        self.frappe.db.count.return_value = 1
        utils = SimpleNamespace(nowdate=lambda: "2026-12-31")
        binary = SimpleNamespace(as_raw=lambda: SimpleNamespace(data=self.frappe.response.filecontent, headers={}))
        with patch.dict(sys.modules, {"frappe": self.frappe, "frappe.utils": utils, "frappe.utils.response": binary}):
            self.export = importlib.import_module(MODULE)
        self.addCleanup(sys.modules.pop, MODULE, None)

    @staticmethod
    def fail_with_validation_error(message):
        raise ValueError(message)

    def get_list(self, doctype, **_):
        if doctype == "Salary Slip":
            return [SimpleNamespace(employee="TEST-001")]
        return [self.employee]

    def declaration(self, *rows, year=2025):
        drafts = self.export._checked_drafts(json.dumps(rows), {"TEST-001"})
        return self.export._declaration_rows(drafts, {"TEST-001": self.employee}, year)

    def test_ahv_checksum_and_amounts(self):
        self.assertEqual(xlsx.ahv_number("7560000000019"), "756.0000.0000.19")
        for invalid in ("756.0000.0000.11", "7560.000000010", "123.45.678.901", None):
            with self.subTest(number=invalid), self.assertRaises(ValueError):
                xlsx.ahv_number(invalid)
        for invalid in ("NaN", "1.001", "-1", "1e2", "1,000", "", 0):
            with self.subTest(amount=invalid), self.assertRaises(ValueError):
                xlsx.amount(invalid)
        self.assertEqual(xlsx.amount("14’800.15"), Decimal("14800.15"))
        self.assertEqual(xlsx.amount("0"), Decimal(0))

    def test_keeps_approved_bases_separate_and_column_l_blank(self):
        row, = self.declaration(draft(), year=2026)
        self.assertEqual(row, (
            "756.0000.0000.19", "Müller, Élise M.", date(1961, 2, 14), "F", "AG",
            date(2025, 7, 1), date(2025, 12, 31), "x", Decimal("88234.56"), "x",
            Decimal("74100"), None, Decimal("1200.25"), 2026, "D",
        ))

    def test_rejects_unconfirmed_or_incomplete_data(self):
        for changes in (
            {"period_from": "2022-12-31", "period_to": "2022-12-31"},
            {"period_from": "2025-01-01", "period_to": "2026-01-01"},
            {"fak_paid": ""}, {"alv_wage": None}, {"canton": "DE"}, {"language": "DE"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.declaration(draft(**changes))
        with self.assertRaisesRegex(ValueError, "overlap"):
            self.declaration(draft(), draft(period_from="2025-08-30"))
        with self.assertRaisesRegex(ValueError, "Include every employee"):
            self.export._checked_drafts(json.dumps([draft(employee="TEST-002")]), {"TEST-001"})
        with self.assertRaisesRegex(ValueError, "no reportable rows"):
            self.declaration(draft(out_of_scope=1, ahv_wage="", alv_wage="", fak_paid=""))
        with self.assertRaisesRegex(ValueError, "Confirm the reconciliation"):
            self.export.download("TEST CO", "2025", "01234", "[]")

    def test_only_company_with_full_payroll_visibility_is_eligible(self):
        suggested, = self.export.prepare("TEST CO", "2025")
        self.assertEqual(suggested, {
            "employee": "TEST-001", "period_from": "2025-01-01", "period_to": "2025-12-31", "left_employment": 1,
        })
        self.frappe.only_for.assert_called_with("HR Manager")
        self.company.check_permission.assert_called_with("read")
        self.assertEqual(self.frappe.db.count.call_args.args[1]["docstatus"], 1)
        self.frappe.db.count.return_value = 2
        with self.assertRaisesRegex(ValueError, "Full access"):
            self.export.prepare("TEST CO", "2025")
        self.frappe.db.count.return_value = 1
        with self.assertRaisesRegex(ValueError, "belong to the selected company"):
            self.export._employees("TEST CO", {"TEST-002"})

    @unittest.skipUnless(os.environ.get("SVA_AARGAU_ORIGINAL"), "set SVA_AARGAU_ORIGINAL to test the unmodified workbook")
    def test_endpoint_preserves_original_package_and_round_trips_rows(self):
        template = Path(os.environ["SVA_AARGAU_ORIGINAL"]).read_bytes()
        self.assertTrue(xlsx.validate_template(template))
        self.assertFalse(xlsx.validate_template(template + b"changed"))
        self.frappe.request.files = {"template": SimpleNamespace(stream=io.BytesIO(template))}
        response = self.export.download("TEST CO", "2025", "01234", json.dumps([draft()]), "1")
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        one_row = self.declaration(draft())[0]
        long_workbook = xlsx.write_workbook(template, "=2+3", "01234", [one_row] * 9)
        for data, count, company in ((response.data, 1, "Muster & Partner AG"), (long_workbook, 9, "=2+3")):
            with self.subTest(count=count), ZipFile(io.BytesIO(template)) as source, ZipFile(io.BytesIO(data)) as result:
                self.assertIsNone(result.testzip())
                self.assertEqual(source.namelist(), result.namelist())
                for name in source.namelist():
                    if name not in (xlsx.STRINGS, xlsx.SHEET):
                        self.assertEqual(source.read(name), result.read(name), name)
                strings = ET.fromstring(result.read(xlsx.STRINGS)).findall("s:si", NS)
                original = ET.fromstring(source.read(xlsx.SHEET))
                sheet = ET.fromstring(result.read(xlsx.SHEET))
                cells = {cell.get("r"): cell for cell in sheet.findall(".//s:c", NS)}

                def value(ref):
                    cell = cells[ref]
                    raw = cell.findtext("s:v", namespaces=NS)
                    return "".join(strings[int(raw)].itertext()) if cell.get("t") == "s" else raw

                self.assertEqual(value("B2"), company)
                self.assertEqual(value("B3"), "01234")
                self.assertEqual(value("A9"), "756.0000.0000.19")
                self.assertEqual(value("B9"), "Müller, Élise M.")
                self.assertEqual(value("H9"), "x")
                self.assertEqual(value("I9"), "88234.56")
                self.assertEqual(value("J9"), "x")
                self.assertEqual(value("K9"), "74100")
                self.assertNotIn("L9", cells)
                self.assertEqual(value("M9"), "1200.25")
                self.assertEqual(value("N9"), "2025")
                self.assertEqual(value("O9"), "D")
                self.assertEqual(value("F2"), str(count))
                self.assertEqual(Decimal(value("I2")), Decimal("88234.56") * count)
                self.assertEqual(cells["F2"].findtext("s:f", namespaces=NS), "COUNT(I9:I65533)")
                self.assertEqual(cells["I2"].findtext("s:f", namespaces=NS), "SUM(I9:I65533)")
                self.assertIsNone(cells["B2"].find("s:f", NS))
                for tag in ("mergeCells", "cols", "sheetProtection", "legacyDrawing"):
                    self.assertEqual(ET.tostring(original.find("s:" + tag, NS)), ET.tostring(sheet.find("s:" + tag, NS)))
                for ref in ("A5", "L5", "L8", "O8"):
                    self.assertEqual(cells[ref].findtext("s:v", namespaces=NS),
                                     original.findtext(f".//s:c[@r='{ref}']/s:v", namespaces=NS))
                if count > 1:
                    self.assertEqual(sheet.find("s:dimension", NS).get("ref"), "A1:O17")
                    self.assertEqual(value("K17"), "74100")
