# -*- coding: utf-8 -*-
#
# crm_tools.py
#
# Copyright (C) libracore, 2017-2024
# https://www.libracore.com or https://github.com/libracore
#

import frappe
from frappe import _

def _first_readable_link(owner_type, owner, doctype, primary=False):
    primary_field = {"Address": "is_primary_address", "Contact": "is_primary_contact"}[doctype]
    primary_order = f"d.`{primary_field}` DESC, " if primary else ""
    links = frappe.db.sql(
        f"""SELECT d.name
        FROM `tabDynamic Link` l
        INNER JOIN `tab{doctype}` d ON d.name = l.parent
        WHERE l.link_doctype = %s AND l.link_name = %s AND l.parenttype = %s
        ORDER BY {primary_order}l.idx, l.name""",
        (owner_type, owner, doctype),
        pluck=True,
    )
    for name in links:
        try:
            document = frappe.get_doc(doctype, name)
        except frappe.DoesNotExistError:
            continue
        if document.has_permission("read"):
            return document
    return None


@frappe.whitelist()
def get_customer_address(customer):
    return _first_readable_link("Customer", customer, "Address")


@frappe.whitelist()
def get_primary_customer_address(customer):
    return _first_readable_link("Customer", customer, "Address", primary=True)


@frappe.whitelist()
def get_primary_customer_contact(customer):
    return _first_readable_link("Customer", customer, "Contact", primary=True)


@frappe.whitelist()
def get_customer_contact(customer):
    return _first_readable_link("Customer", customer, "Contact")


@frappe.whitelist()
def get_supplier_address(supplier):
    return _first_readable_link("Supplier", supplier, "Address")


@frappe.whitelist()
def get_primary_supplier_address(supplier):
    return _first_readable_link("Supplier", supplier, "Address", primary=True)


@frappe.whitelist()
def get_primary_supplier_contact(supplier):
    return _first_readable_link("Supplier", supplier, "Contact", primary=True)


@frappe.whitelist()
def get_primary_company_address(company):
    return _first_readable_link("Company", company, "Address", primary=True)


@frappe.whitelist(methods=["POST"])
def update_contact_first_and_last_name(contact, firstname, lastname):
    contact = frappe.get_doc("Contact", contact)
    contact.check_permission("write")
    contact.first_name = firstname
    contact.last_name = lastname
    contact.save()
	
@frappe.whitelist(methods=["POST"])
def change_customer_without_impact_on_price(dt, record, customer, address=None, contact=None):
    if dt not in ("Quotation", "Sales Order"):
        frappe.throw(_("Customer changes are only supported for quotations and sales orders."))

    transaction = frappe.get_doc(dt, record)
    transaction.check_permission("write")
    customer_doc = frappe.get_doc("Customer", customer)
    customer_doc.check_permission("read")

    updates = {
        "customer_name": customer_doc.customer_name,
    }
    if dt == "Quotation":
        updates["party_name"] = customer_doc.name
    else:
        updates["customer"] = customer_doc.name

    if address:
        address_doc = frappe.get_doc("Address", address)
        address_doc.check_permission("read")
        updates["customer_address"] = address_doc.name
    if contact:
        contact_doc = frappe.get_doc("Contact", contact)
        contact_doc.check_permission("read")
        updates["contact_person"] = contact_doc.name

    transaction.db_set(updates)
    return transaction.name
