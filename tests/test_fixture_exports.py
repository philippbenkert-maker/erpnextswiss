import ast
import hashlib
import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1] / "erpnextswiss"


class FixtureExportTests(unittest.TestCase):
    def test_supplier_payment_fields_are_versioned_for_migration(self):
        customization = json.loads(
            (ROOT / "erpnextswiss" / "custom" / "supplier.json").read_text(encoding="utf-8")
        )
        self.assertEqual(customization["doctype"], "Supplier")
        self.assertEqual(customization["sync_on_migrate"], 1)
        fields = {field["fieldname"] for field in customization["custom_fields"]}
        self.assertTrue({
            "iban",
            "bic",
            "esr_participation_number",
            "default_payment_method",
        }.issubset(fields))

    def test_purchase_invoice_payment_projection_imports_after_legacy_anchor(self):
        fields = json.loads(
            (ROOT / "fixtures" / "custom_field.json").read_text(encoding="utf-8")
        )
        names = [field["name"] for field in fields]
        self.assertLess(
            names.index("Purchase Invoice-is_proposed"),
            names.index("Purchase Invoice-current_payment_proposal"),
        )
        self.assertLess(
            names.index("Purchase Invoice-current_payment_proposal"),
            names.index("Purchase Invoice-payment_proposal_status"),
        )
        by_name = {field["name"]: field for field in fields}
        self.assertEqual(
            by_name["Purchase Invoice-current_payment_proposal"]["insert_after"],
            "is_proposed",
        )
        self.assertEqual(
            by_name["Purchase Invoice-payment_proposal_status"]["insert_after"],
            "current_payment_proposal",
        )

    def test_split_preserves_every_existing_field_definition(self):
        fields = []
        for file in (ROOT / "fixtures").glob("*.json"):
            fields.extend(json.loads(file.read_text(encoding="utf-8")))
        canonical = json.dumps(sorted(fields, key=lambda row: row["name"]),
                               sort_keys=True, separators=(",", ":"))
        self.assertEqual(len(fields), 47)
        # Semantic snapshot including supplier-payment and EBICS movement fields.
        self.assertEqual(hashlib.sha256(canonical.encode()).hexdigest(),
                         "20e7d915156fb221cccf730fdf2b228d91bb05b4bdb8af4b942792f39e3f91f2")

    def test_native_export_filters_match_exact_files_and_isolate_optional_targets(self):
        tree = ast.parse((ROOT / "hooks.py").read_text(encoding="utf-8"))
        config = next(ast.literal_eval(node.value) for node in tree.body
                      if isinstance(node, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == "fixtures" for target in node.targets))
        exported = set()
        files = set()
        for entry in config:
            self.assertEqual(entry["dt"], "Custom Field")
            self.assertEqual(set(entry), {"dt", "filters"} | ({"prefix"} if entry.get("prefix") else set()))
            self.assertEqual(len(entry["filters"]), 1)
            self.assertEqual(entry["filters"][0][:2], ["name", "in"])
            names = entry["filters"][0][2]
            self.assertEqual(len(names), len(set(names)))
            self.assertFalse(exported.intersection(names))
            exported.update(names)
            filename = (entry["prefix"] + "_" if entry.get("prefix") else "") + "custom_field.json"
            files.add(filename)
            rows = json.loads((ROOT / "fixtures" / filename).read_text(encoding="utf-8"))
            self.assertEqual(set(names), {row["name"] for row in rows})
            if filename == "hr_custom_field.json":
                self.assertEqual({row["dt"] for row in rows}, {"Expense Claim"})
            else:
                self.assertNotIn("Expense Claim", {row["dt"] for row in rows})
        self.assertEqual(files, {file.name for file in (ROOT / "fixtures").glob("*.json")})
        self.assertEqual(len(exported), 47)
