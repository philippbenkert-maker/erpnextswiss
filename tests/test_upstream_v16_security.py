import importlib.util
import os
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


ROOT = Path(__file__).parent.parent / "erpnextswiss"


def load_app_module(path, frappe, modules=None):
    spec = importlib.util.spec_from_file_location("upstream_v16_test_module", ROOT / path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"frappe": frappe, **(modules or {})}):
        spec.loader.exec_module(module)
    return module


def fake_frappe():
    frappe = ModuleType("frappe")
    frappe.whitelist = lambda **settings: lambda function: function
    frappe._ = lambda value: value
    frappe.db = Mock()
    frappe.get_doc = Mock()
    frappe.get_list = Mock()
    frappe.get_meta = Mock()
    frappe.has_permission = Mock(return_value=True)
    frappe.DoesNotExistError = type("DoesNotExistError", (Exception,), {})
    return frappe


class TestLookerCompatibility(unittest.TestCase):
    def setUp(self):
        self.frappe = fake_frappe()
        self.frappe.db.exists.side_effect = lambda doctype, name: {"Sales Invoice": name, "User": name}.get(name)
        model = ModuleType("frappe.model")
        readable = {
            "Sales Invoice": ["name", "customer", "posting_date"],
            "Customer": ["name", "customer_group"],
        }
        physical = {
            "Sales Invoice": ["name", "customer", "posting_date", "restricted_field"],
            "Customer": ["name", "customer_group", "territory"],
        }
        model.get_permitted_fields = lambda doctype, **kwargs: readable[doctype]
        self.frappe.get_meta.side_effect = lambda doctype: SimpleNamespace(get_valid_columns=lambda: physical[doctype])
        self.module = load_app_module("erpnextswiss/looker.py", self.frappe, {"frappe.model": model})

    def test_sales_aliases_dates_and_requested_fields_remain_compatible(self):
        self.frappe.get_list.side_effect = [
            [{"name": "INV-1", "customer": "Customer A"}, {"name": "INV-2", "customer": "Customer B"}],
            [{"name": "Customer A", "customer_group": "Wholesale"}],
        ]
        result = self.module.get_data(
            "Sales%20Invoice", "2026-01-01", "2026-01-31", "name,customer_customer_group,customer_territory"
        )
        self.assertEqual(result, [
            {"name": "INV-1", "customer_customer_group": "Wholesale", "customer_territory": None},
            {"name": "INV-2", "customer_customer_group": None, "customer_territory": None},
        ])
        first, second = self.frappe.get_list.call_args_list
        self.assertEqual(first.kwargs["filters"], [
            ["docstatus", "=", 1], ["posting_date", ">=", "2026-01-01"], ["posting_date", "<=", "2026-01-31"],
        ])
        self.assertEqual(first.kwargs["fields"], ["name", "customer"])
        self.assertEqual(second.kwargs["fields"], ["name", "customer_group"])
        self.assertEqual(second.kwargs["filters"], {"name": ["in", ["Customer A", "Customer B"]]})

    def test_protected_doctypes_and_fields_are_rejected_before_listing(self):
        self.assertIn("error", self.module.get_data("%55ser"))
        self.assertIn("error", self.module.get_data("Sales Invoice", fields=["restricted_field"]))
        self.frappe.has_permission.side_effect = lambda _doctype, *, ptype: ptype == "read"
        self.assertIn("error", self.module.get_data("Sales Invoice"))
        self.frappe.get_list.assert_not_called()

    def test_legacy_sales_helper_keeps_its_field_list_signature(self):
        self.frappe.get_list.return_value = [{"name": "INV-1"}]
        self.assertEqual(self.module.get_sales_invoice_data(fields_filter="`name`"), [{"name": "INV-1"}])
        self.assertEqual(self.frappe.get_list.call_args.kwargs["fields"], ["name"])


class TestLinkedDocuments(unittest.TestCase):
    def test_link_lookup_retains_primary_priority_and_returns_only_readable_documents(self):
        frappe = fake_frappe()
        module = load_app_module("scripts/crm_tools.py", frappe)
        address = Mock()
        address.has_permission.return_value = True
        denied = Mock()
        denied.has_permission.return_value = False
        frappe.db.sql.return_value = ["Missing", "Restricted", "Readable"]
        frappe.get_doc.side_effect = [frappe.DoesNotExistError, denied, address]
        self.assertIs(module.get_primary_supplier_address("O'Reilly AG"), address)
        query, values = frappe.db.sql.call_args.args
        self.assertEqual(values, ("Supplier", "O'Reilly AG", "Address"))
        self.assertIn("is_primary_address", query)
        self.assertNotIn("O'Reilly", query)
        self.assertEqual(frappe.db.sql.call_args.kwargs, {"pluck": True})


class TestQrSupplierLookup(unittest.TestCase):
    def setUp(self):
        self.frappe = fake_frappe()
        self.frappe.get_all = Mock(return_value=[])
        self.frappe.get_value = Mock(return_value="Switzerland")
        self.frappe.get_cached_value = Mock(return_value="Synthetic invoice item")
        tax = Mock()
        tax.get.return_value = []
        tax.taxes = []
        self.frappe.get_doc.return_value = tax
        utils = ModuleType("frappe.utils")
        utils.flt = float
        pillow = ModuleType("PIL")
        pillow.Image = Mock()
        self.module = load_app_module(
            "erpnextswiss/zugferd/qr_reader.py",
            self.frappe,
            {
                "frappe.utils": utils,
                "fitz": ModuleType("fitz"),
                "PIL": pillow,
                "cv2": ModuleType("cv2"),
                "numpy": ModuleType("numpy"),
            },
        )
        self.module.find_tax_from_supplier = Mock(return_value="NO-VAT")
        self.module.find_item_from_supplier = Mock(return_value="TEST-ITEM")

    def assert_iban_query(self, call, column, iban):
        sql, values = call.args
        self.assertIn(f"REPLACE(`{column}`", sql)
        self.assertIn("= %s", sql)
        self.assertNotIn(iban, sql)
        self.assertEqual(values, (iban,))
        self.assertEqual(call.kwargs, {"as_dict": True})

    def swiss_qr(self, iban):
        lines = [""] * 32
        for position, value in {
            0: "SPC", 3: iban, 5: "Synthetic Swiss Supplier", 7: "8000 Zurich",
            8: "8000", 9: "Zurich", 10: "CH", 18: "120.00", 19: "CHF", 28: "TestReference",
        }.items():
            lines[position] = value
        return "\n".join(lines)

    def test_swiss_supplier_iban_takes_priority_with_bound_value(self):
        iban = "CH9300762011623852957"
        self.frappe.db.sql.return_value = [{"name": "SUPPLIER-IBAN", "tax_id": "TEST-ID"}]

        invoice = self.module.get_content_from_qr(
            [self.swiss_qr(iban)], "NO-VAT", "TEST-ITEM", "Test Company"
        )

        self.assertEqual(invoice["supplier"], "SUPPLIER-IBAN")
        self.assertEqual(invoice["supplier_taxid"], "TEST-ID")
        self.assertEqual(invoice["grand_total"], 120.0)
        self.frappe.db.sql.assert_called_once()
        self.assert_iban_query(self.frappe.db.sql.call_args, "iban", iban)

    def test_swiss_qr_iban_fallback_preserves_query_order(self):
        iban = "CH4431999123000889012"
        self.frappe.db.sql.side_effect = [[], [{"name": "SUPPLIER-QR-IBAN", "tax_id": "TEST-QR-ID"}]]

        invoice = self.module.get_content_from_qr(
            [self.swiss_qr(iban)], "NO-VAT", "TEST-ITEM", "Test Company"
        )

        self.assertEqual(invoice["supplier"], "SUPPLIER-QR-IBAN")
        first, fallback = self.frappe.db.sql.call_args_list
        self.assert_iban_query(first, "iban", iban)
        self.assert_iban_query(fallback, "esr_participation_number", iban)

    def test_eu_qr_binds_iban_and_still_falls_back_to_supplier_name(self):
        iban = "DE89370400440532013000"
        self.frappe.db.sql.return_value = []
        self.frappe.get_all.return_value = [{"name": "SUPPLIER-EU"}]
        code = "\n".join(
            ["BCD", "002", "1", "SCT", "", "Synthetic EU Supplier", iban, "EUR25.00", "", "", "Ref"]
        )

        invoice = self.module.get_content_from_qr([code], "NO-VAT", "TEST-ITEM", "Test Company")

        self.assertEqual(invoice["supplier"], "SUPPLIER-EU")
        self.assertEqual(invoice["currency"], "EUR")
        self.assertEqual(invoice["grand_total"], 25.0)
        self.frappe.get_all.assert_called_once_with(
            "Supplier", filters={"supplier_name": "Synthetic EU Supplier"}, fields=["name"]
        )
        self.frappe.db.sql.assert_called_once()
        self.assert_iban_query(self.frappe.db.sql.call_args, "iban", iban)


class TestAccountingQueries(unittest.TestCase):
    def test_chart_of_accounts_deletes_only_the_selected_company_accounts(self):
        frappe = fake_frappe()
        frappe.db.sql.side_effect = [[SimpleNamespace(name="Owner's equity - KT")], []]
        utils = ModuleType("frappe.utils")
        utils.get_bench_path = Mock()
        module = load_app_module(
            "erpnextswiss/coa_import/coa_importer.py",
            frappe,
            {"frappe.utils": utils, "pandas": ModuleType("pandas")},
        )
        module.delete_old_accounts("O'Reilly AG")
        select, delete = frappe.db.sql.call_args_list
        self.assertEqual(select.args[1], ("O'Reilly AG",))
        self.assertEqual(delete.args[1], ("Owner's equity - KT", "O'Reilly AG"))
        self.assertIn("AND `company` = %s", delete.args[0])
        frappe.db.commit.assert_called_once_with()

    def test_abacus_preview_keeps_its_existing_result_and_binds_both_dates(self):
        frappe = fake_frappe()
        frappe.throw = Mock()
        frappe.db.sql.return_value = [{"name": "INV-0001", "amount": 19}]
        module = load_app_module(
            "erpnextswiss/page/abacus_export/abacus_export.py", frappe, {"six": ModuleType("six")}
        )
        rows = module.get_transactions("2026-11-01", "2026-11-30")
        self.assertEqual(rows, [{"name": "INV-0001", "amount": 19}])
        query, values = frappe.db.sql.call_args.args
        self.assertEqual(values, {"start_date": "2026-11-01", "end_date": "2026-11-30"})
        self.assertNotIn("2026-", query)
        self.assertEqual(query.count("%(start_date)s"), 2)
        self.assertEqual(query.count("%(end_date)s"), 2)


class TestEbicsActivation(unittest.TestCase):
    def setUp(self):
        self.frappe = fake_frappe()
        document = ModuleType("frappe.model.document")
        document.Document = object
        file_manager = ModuleType("frappe.utils.file_manager")
        file_manager.save_file = Mock()
        password = ModuleType("frappe.utils.password")
        password.get_decrypted_password = Mock()
        utils = ModuleType("frappe.utils")
        utils.cint = int
        self.module = load_app_module(
            "erpnextswiss/doctype/ebics_connection/ebics_connection.py",
            self.frappe,
            {
                "frappe.model.document": document, "frappe.utils.file_manager": file_manager,
                "frappe.utils.password": password, "frappe.utils": utils, "fintech": None,
            },
        )
        self.operation = self.module.ebicsConnection()
        self.operation.name = "EBICS-1"
        self.frappe.throw = Mock(side_effect=ValueError("stale step"))

    def test_signature_uses_saved_connection_and_posts_only_after_access_and_stage_check(self):
        self.operation.get_client = Mock(side_effect=AssertionError("must not use browser state"))
        saved = Mock()
        saved._activation_stage.return_value = 2
        self.frappe.get_doc.return_value = saved
        self.operation.send_signature()
        self.frappe.get_doc.assert_called_once_with("ebics Connection", "EBICS-1", for_update=True)
        saved.check_permission.assert_called_once_with("write")
        saved.get_client.return_value.INI.assert_called_once_with()
        self.operation.get_client.assert_not_called()
        self.assertEqual(saved.ini_sent, 1)

    def test_stale_action_never_contacts_bank(self):
        saved = Mock()
        saved._activation_stage.return_value = 3
        self.frappe.get_doc.return_value = saved
        with self.assertRaisesRegex(ValueError, "stale step"):
            self.operation.send_signature()
        saved.get_client.assert_not_called()
        self.frappe.db.commit.assert_not_called()

    def test_existing_activation_flags_keep_their_stage_order(self):
        connection = self.operation
        flags = ("ini_sent", "hia_sent", "ini_letter_created", "hpb_downloaded", "activated")
        state = {}
        connection.get = state.get
        connection.get_keys_file_name = Mock(return_value="ebics.keys")
        for field in ("host_id", "url", "partner_id", "user_id"):
            setattr(connection, field, "configured")
        connection.key_password = None
        self.assertEqual(connection._activation_stage(), 0)
        connection.key_password = "configured"
        with patch.object(os.path, "exists", return_value=False):
            self.assertEqual(connection._activation_stage(), 1)
        with patch.object(os.path, "exists", return_value=True):
            for stage, flag in enumerate(flags, start=2):
                self.assertEqual(connection._activation_stage(), stage)
                state[flag] = 1
            self.assertEqual(connection._activation_stage(), 7)
