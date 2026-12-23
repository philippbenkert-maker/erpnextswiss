"""Desk endpoints for a reviewed SVA Aargau annual declaration."""

import json
import re
from collections import defaultdict
from datetime import date

import frappe
from frappe import _
from frappe.utils import nowdate
from frappe.utils.response import as_raw

from . import sva_aargau_xlsx as xlsx


def _scope(company, year):
    frappe.only_for("HR Manager")
    if not frappe.has_permission("Salary Slip", "read") or not frappe.has_permission("Employee", "read"):
        frappe.throw(_("Payroll and employee read permissions are required."), frappe.PermissionError)
    if not isinstance(company, str) or not company.strip():
        frappe.throw(_("Select a company for the annual declaration."))
    company_doc = frappe.get_doc("Company", company)
    company_doc.check_permission("read")
    if not re.fullmatch(r"[0-9]{4}", str(year)) or not 2023 <= int(year) <= int(nowdate()[:4]):
        frappe.throw(_("Enter a realisation year from 2023 through the current year."))
    return company_doc, int(year)


def _salary_employees(company, year):
    filters = {"company": company, "docstatus": 1, "posting_date": ["between", [f"{year}-01-01", f"{year}-12-31"]]}
    slips = frappe.get_list("Salary Slip", filters=filters, fields=["name", "employee"], limit_page_length=0)
    # A partial set under Salary Slip User Permissions must not become a company declaration.
    if len(slips) != frappe.db.count("Salary Slip", filters):
        frappe.throw(_("Full access to the company's submitted salary slips for this year is required."),
                     frappe.PermissionError)
    return {slip.employee for slip in slips}


def _employees(company, employee_ids):
    if not employee_ids:
        return {}
    records = frappe.get_list(
        "Employee",
        filters={"company": company, "name": ["in", sorted(employee_ids)]},
        fields=["name", "employee_name", "first_name", "middle_name", "last_name", "gender",
                "date_of_birth", "date_of_joining", "relieving_date", "social_security_number"],
        limit_page_length=0,
    )
    if {row.name for row in records} != employee_ids:
        frappe.throw(_("All listed employees must be readable and belong to the selected company."),
                     frappe.PermissionError)
    return {row.name: row for row in records}


@frappe.whitelist(methods=["GET"])
def prepare(company, year):
    company_doc, year = _scope(company, year)
    employees = _employees(company_doc.name, _salary_employees(company_doc.name, year))
    first, last = date(year, 1, 1), date(year, 12, 31)
    rows = []
    for record in sorted(employees.values(), key=lambda row: (row.employee_name, row.name)):
        start = max(first, record.date_of_joining or first)
        end = min(last, record.relieving_date or last)
        rows.append({
            "employee": record.name,
            "period_from": start.isoformat() if start <= end else None,
            "period_to": end.isoformat() if start <= end else None,
            "left_employment": int(start <= end and end == record.relieving_date),
        })
    return rows


def _checked_drafts(data, required_employees):
    if not isinstance(data, str) or len(data) > 4 * 1024 * 1024:
        frappe.throw(_("Invalid annual declaration rows."))
    try:
        drafts = json.loads(data)
    except (ValueError, RecursionError):
        frappe.throw(_("Invalid annual declaration rows."))
    if not isinstance(drafts, list) or not 0 < len(drafts) <= xlsx.MAX_ROWS:
        frappe.throw(_("Provide at least one annual declaration row."))
    by_employee = defaultdict(list)
    for index, row in enumerate(drafts, 1):
        if not isinstance(row, dict) or not isinstance(row.get("employee"), str) or not row["employee"].strip():
            frappe.throw(_("Select an employee in row {0}.").format(index))
        by_employee[row["employee"]].append((index, row))
    if required_employees - by_employee.keys():
        frappe.throw(_("Include every employee suggested from submitted salary slips, or explicitly mark them as out of scope."))
    return by_employee


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError
    return date.fromisoformat(value)


def _declaration_rows(by_employee, employees, year):
    rows = []
    periods_by_identity = defaultdict(list)
    identities = {}
    for employee, drafts in by_employee.items():
        record = employees[employee]
        for index, row in drafts:
            if row.get("out_of_scope") in (1, "1"):
                if len(drafts) != 1 or any(row.get(field) not in (None, "") for field in ("ahv_wage", "alv_wage", "fak_paid")):
                    frappe.throw(_("Use one row without wage amounts for the out-of-scope employee in row {0}.").format(index))
                continue

            try:
                start, end = _date(row.get("period_from")), _date(row.get("period_to"))
                if start > end or start.year != end.year or not 2023 <= start.year <= year:
                    raise ValueError
            except ValueError:
                frappe.throw(_("Enter a valid employment period in row {0}. Both dates must be in one year, from 2023 through the realisation year.").format(index))
            try:
                ahv_wage, alv_wage, fak_paid = (xlsx.amount(row.get(field)) for field in ("ahv_wage", "alv_wage", "fak_paid"))
            except ValueError:
                frappe.throw(_("Enter non-negative CHF amounts with up to two decimals for AHV, ALV and family allowances in row {0}. Enter 0 where applicable.").format(index))
            try:
                number = xlsx.ahv_number(record.get("social_security_number"))
            except ValueError:
                frappe.throw(_("Correct the AHV number in the employee record for row {0}.").format(index))
            first_names = " ".join(name.strip() for name in (record.first_name, record.middle_name) if name and name.strip())
            last_name = (record.last_name or "").strip()
            gender = {"female": "F", "male": "M", "weiblich": "F", "männlich": "M"}.get(
                (record.gender or "").strip().lower()
            )
            birth = record.date_of_birth
            if (
                not first_names or not last_name or re.search(r"[,\x00-\x1f\ud800-\udfff\ufffe\uffff]", first_names + last_name)
                or not gender or not birth or not date(1900, 1, 1) <= birth < start
            ):
                frappe.throw(_("Check the employee's surname, given names, date of birth and gender (Female/Male) in row {0}.").format(index))
            canton, language = row.get("canton"), row.get("language")
            if canton not in xlsx.CANTONS or language not in xlsx.LANGUAGES:
                frappe.throw(_("Select the work canton and the insured person's language in row {0}.").format(index))
            if identities.setdefault(number, employee) != employee:
                frappe.throw(_("The AHV number in row {0} also belongs to another employee record.").format(index))
            periods_by_identity[number, canton].append((start, end, index))
            rows.append((
                number, f"{last_name}, {first_names}", birth, gender, canton, start, end,
                "x" if row.get("left_employment") in (1, "1") else None,
                ahv_wage, "x" if row.get("waives_allowance") in (1, "1") else None,
                alv_wage, None, fak_paid, year, language,
            ))

    for periods in periods_by_identity.values():
        periods.sort()
        for previous, current in zip(periods, periods[1:]):
            if current[0] <= previous[1]:
                frappe.throw(_("Employment periods in rows {0} and {1} overlap for the same employee and work canton.").format(
                    previous[2], current[2]))
    if not rows:
        frappe.throw(_("The declaration has no reportable rows."))
    return rows


@frappe.whitelist(methods=["POST"])
def download(company, year, account, rows, confirmed=None):
    company_doc, year = _scope(company, year)
    if confirmed != "1":
        frappe.throw(_("Confirm the reconciliation of the full annual declaration and the absence of FAK contribution exemptions."))
    if re.search(r"[\x00-\x1f\ud800-\udfff\ufffe\uffff]", company_doc.company_name):
        frappe.throw(_("The company name contains characters that cannot be exported to AKISLohn."))
    if not isinstance(account, str) or not re.fullmatch(r"[0-9][0-9 ./-]{0,29}", account.strip()):
        frappe.throw(_("Enter the account number (AbrNr) from the SVA Aargau annual declaration."))

    original = frappe.request.files.get("template")
    content = original.stream.read(xlsx.MAX_TEMPLATE_BYTES + 1) if original else b""
    if not xlsx.validate_template(content):
        frappe.throw(_("Select the unmodified SVA Aargau AKISLohn original (Lohnmeldedatei.xlsx)."))

    drafts = _checked_drafts(rows, _salary_employees(company_doc.name, year))
    employees = _employees(company_doc.name, set(drafts))
    declarations = _declaration_rows(drafts, employees, year)
    content = xlsx.write_workbook(content, company_doc.company_name, account.strip(), declarations)
    frappe.response.filename = f"SVA-Aargau-Lohnmeldung-{year}.xlsx"
    frappe.response.filecontent = content
    frappe.response.content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    response = as_raw()
    response.headers["Cache-Control"] = "private, no-store"
    return response
