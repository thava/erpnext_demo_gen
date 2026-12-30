"""Small shims for ERPNext APIs that differ between major versions."""

import importlib
from collections.abc import Callable
from typing import Literal, overload

import frappe


def append_template_taxes(doc):
	"""Append the rows of the document's tax template (taxes_and_charges).

	v16 has AccountsController.append_taxes_from_master; develop (v17) removed it and
	moved the row lookup to erpnext.accounts.services.taxes.
	"""
	if hasattr(doc, "append_taxes_from_master"):
		doc.append_taxes_from_master()
		return
	if not doc.get("taxes_and_charges"):
		return
	# imported by name: the module does not exist on v16, and a static import would be
	# reported as missing by type checkers there
	taxes = importlib.import_module("erpnext.accounts.services.taxes")
	master = doc.meta.get_field("taxes_and_charges").options
	doc.extend("taxes", taxes._get_taxes_and_charges(master, doc.taxes_and_charges) or [])


def get_company_account(company: str, field: str) -> str | None:
	"""A default account of the company, by its v16 field name (such as default_cash_account).

	    v16             a field of Company
	    develop (v17)   a row of Company's table default_accounts; reading the old field
	                    gives None or an SQL error
	"""
	if frappe.get_meta("Company").has_field(field):
		return frappe.db.get_value("Company", company, field)
	accounts = _default_accounts()
	return accounts.get_default_account(company, _purpose(accounts, field))


def set_company_account(company: str, field: str, account: str | None):
	"""Set (or clear, with None) a default account of the company, see get_company_account."""
	if frappe.get_meta("Company").has_field(field):
		frappe.db.set_value("Company", company, field, account)
		return
	accounts = _default_accounts()
	accounts.set_default_account(company, _purpose(accounts, field), account)


def _default_accounts():
	return importlib.import_module("erpnext.accounts.default_accounts")  # by name: not on v16


def _purpose(accounts, field: str) -> str:
	purpose = accounts.get_purpose_by_fieldname(field)
	if not purpose:
		raise ValueError(f"ERPNext has no default account purpose for the Company field {field}")
	return purpose


@overload
def mapper(module: str, name: str, required: Literal[True] = True) -> Callable: ...
@overload
def mapper(module: str, name: str, required: Literal[False]) -> Callable | None: ...
def mapper(module: str, name: str, required: bool = True) -> Callable | None:
	"""A "make X from Y" function, wherever this ERPNext version keeps it.

	    mapper("erpnext...purchase_order.purchase_order", "make_purchase_receipt")

	v16 keeps these in the doctype's own module; develop (v17) moved them to a mapper.py
	next to it. Returns None when not required and found in neither.
	"""
	for path in (module, module.rsplit(".", 1)[0] + ".mapper"):
		try:
			fn = getattr(importlib.import_module(path), name, None)
		except ImportError:
			continue
		if fn:
			return fn
	if required:
		raise ImportError(f"{name} is in neither {module} nor its mapper module")
	return None
	return None
