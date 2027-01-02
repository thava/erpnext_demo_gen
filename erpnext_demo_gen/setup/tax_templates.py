"""Tax templates: the orphaned-row workaround and the not-recoverable tax set-up.

Orphaned rows: Company.on_trash deletes a company's tax templates (Sales/Purchase Taxes
and Charges Templates, Item Tax Templates) with raw SQL, leaving their child rows:

    company deleted         -> its template rows stay behind
    new company, same abbr  -> india_compliance creates templates with the same names
                            -> the old rows reattach: every tax row twice, GST charged twice

So: delete_template_rows before deleting a company, purge_orphans before creating one.
"""

import frappe

TEMPLATE_TABLES = (
	("Sales Taxes and Charges Template", "Sales Taxes and Charges"),
	("Purchase Taxes and Charges Template", "Purchase Taxes and Charges"),
	("Item Tax Template", "Item Tax Template Detail"),
)
ITEM_TAX_ROWS = "add_taxes_from_item_tax_template"  # field of Accounts Settings


def delete_template_rows(company: str):
	"""Before deleting a company: remove the child rows its on_trash would orphan."""
	for parent_doctype, child_doctype in TEMPLATE_TABLES:
		names = frappe.get_all(parent_doctype, filters={"company": company}, pluck="name")
		if names:
			frappe.db.delete(child_doctype, {"parenttype": parent_doctype, "parent": ["in", names]})


def purge_orphans(abbr: str) -> int:
	"""Before creating a company: drop orphaned rows that templates named '... - <abbr>' would adopt."""
	removed = 0
	for parent_doctype, child_doctype in TEMPLATE_TABLES:
		parents = frappe.db.sql_list(
			f"""select distinct c.parent from `tab{child_doctype}` c
			left join `tab{parent_doctype}` t on t.name = c.parent
			where c.parenttype = %s and c.parent like %s and t.name is null""",
			(parent_doctype, f"% - {abbr}"),
		)
		for parent in parents:
			removed += frappe.db.count(child_doctype, {"parenttype": parent_doctype, "parent": parent})
			frappe.db.delete(child_doctype, {"parenttype": parent_doctype, "parent": parent})
	return removed


def get_item_tax_rows() -> list:
	"""Accounts Settings' "Automatically add Taxes and Charges from Item Tax Template".

	The server reads the setting, the desk reads the default of the same name, which is
	missing until somebody changes the setting.
	"""
	return [frappe.db.get_single_value("Accounts Settings", ITEM_TAX_ROWS), frappe.db.get_default(ITEM_TAX_ROWS)]


def set_item_tax_rows(setting, default):
	frappe.db.set_single_value("Accounts Settings", ITEM_TAX_ROWS, setting)
	if default is None:
		frappe.defaults.clear_default(ITEM_TAX_ROWS, parent="__default")
	else:
		frappe.db.set_default(ITEM_TAX_ROWS, default)


def turn_off_item_tax_rows(run):
	"""Let Item Tax Templates only set rates, and not add tax rows of their own.

	The document's tax template picks the accounts, an item's template the rate. With the
	setting on (ERPNext's default), a new document gets the rows of the item templates, and
	the document's own template is ignored:

	    Germany    "19 %" lists 13 accounts for every kind of trade, 7 of them with a rate
	               armchair, 500              7 x 95 = 665 tax instead of 95
	    US         "TX Exempt - Food" lists its accounts with 0
	               paper, 45 and coffee, 14   no tax at all instead of 3.71 on the paper

	India Compliance turns it off for the same reason. It is site-wide, so the previous
	value is recorded and uninstall restores it.
	"""
	if "item_tax_rows" in run.params:
		return  # recorded on a previous attempt
	run.update_params(item_tax_rows=get_item_tax_rows())
	set_item_tax_rows(0, 0)


def change(run, doctype: str, name: str, field: str, value):
	"""Change a field of a record that the demo did not create; uninstall puts the old value back."""
	before = frappe.db.get_value(doctype, name, field)
	if before == value:
		return
	run.update_params(changed_fields=[*(run.params.get("changed_fields") or []), [doctype, name, field, before]])
	frappe.db.set_value(doctype, name, field, value)


def restore_changed(run):
	"""Undo every change(), the last one first. Records deleted in the meantime are skipped."""
	for doctype, name, field, before in reversed(run.params.get("changed_fields") or []):
		if frappe.db.exists(doctype, name):
			frappe.db.set_value(doctype, name, field, before)


def ensure_group_item_tax(run, group: str, item_tax_template: str):
	"""Give an item group an Item Tax Template; ERPNext uses it for all items below without their own."""
	doc = frappe.get_doc("Item Group", group)
	if not any(row.item_tax_template == item_tax_template for row in doc.taxes):
		doc.append("taxes", {"item_tax_template": item_tax_template})
		doc.save(ignore_permissions=True)
		run.update_params(group_item_tax=[group, item_tax_template])


def remove_group_item_tax(run):
	group, item_tax_template = run.params.get("group_item_tax") or (None, None)
	if group and frappe.db.exists("Item Group", group):
		doc = frappe.get_doc("Item Group", group)
		doc.taxes = [row for row in doc.taxes if row.item_tax_template != item_tax_template]
		doc.save(ignore_permissions=True)


def make_default(run, doctype: str, name: str, company: str):
	"""Make a tax template the company's default, which a new document starts with."""
	for other in frappe.get_all(doctype, filters={"company": company, "is_default": 1, "name": ["!=", name]}, pluck="name"):
		change(run, doctype, other, "is_default", 0)
	change(run, doctype, name, "is_default", 1)


def gst_fields(doc, rate: float = 0):
	"""Fill india_compliance's GST fields on an Item Tax Template, whatever the country.

	india_compliance validates every Item Tax Template on the site, not only Indian ones:

	    Indian company      "Taxable" at its GST rate
	    any other company   "Non-GST", which needs no rate
	"""
	if not doc.meta.has_field("gst_treatment"):
		return
	if frappe.get_cached_value("Company", doc.company, "country") == "India":
		doc.update({"gst_treatment": "Taxable", "gst_rate": rate})
	else:
		doc.update({"gst_treatment": "Non-GST", "gst_rate": 0})


def ensure_no_tax_suppliers(run, company: str, tax_category: str, empty_template: str):
	"""Leave the tax off the bills of suppliers that charge none.

	    supplier     Tax Category, for example "Charges No VAT" (set by writers.builders.supplier)
	    Tax Rule     this Tax Category -> the empty purchase template
	    new bill     no tax; for all other suppliers the company's default template counts
	"""
	if not frappe.db.exists("Tax Category", tax_category):
		run.ensure(
			"setup:no-tax-suppliers:tax-category",
			lambda: frappe.get_doc({"doctype": "Tax Category", "title": tax_category}).insert(ignore_permissions=True),
		)
	run.ensure(
		"setup:no-tax-suppliers:tax-rule",
		lambda: frappe.get_doc(
			{
				"doctype": "Tax Rule",
				"company": company,
				"tax_type": "Purchase",
				"tax_category": tax_category,
				"purchase_tax_template": empty_template,
				"priority": 1,
			}
		).insert(ignore_permissions=True),
	)
	run.update_params(no_tax_category=tax_category)


def ensure_not_recoverable(
	run,
	company: str,
	*,
	account_name: str,
	parents: tuple[str, ...],
	purchase_title: str,
	description: str,
	default_rate: float,
	no_tax_title: str,
	no_tax_category: str | None = None,
	item_templates: dict | None = None,
) -> dict:
	"""Accounts and templates for a business not registered for tax (--unregistered).

	A registered supplier still charges the tax, but the buyer cannot recover it. Neither
	ERPNext nor the country apps model this; a real user sets it up by hand:

	    account   a "not recoverable" expense account, never the recoverable input-tax ones
	    purchase  one template, one row on that account, "Valuation and Total":
	              stock items      -> the tax goes into their cost (stock value, then COGS)
	              non-stock items  -> ERPNext makes the row "Total" (nothing to value), so
	                                  the tax is an expense when bought
	    items     optional Item Tax Templates {key: (title, rate)} for items with a rate of
	              their own (India's GST slabs, Germany's 7 %)
	    no tax    empty sales and purchase templates; picking one stops ERPNext from applying
	              the company's default

	A document that a user types gets the right template without choosing one:

	    sale                              company default: the empty sales template
	    bill                              company default: the purchase template above
	    bill, supplier charges no tax     the empty purchase template (ensure_no_tax_suppliers)

	Everything goes through the registry, so uninstall removes it.

	Returns the names: account, purchase, items {key: name}, no_tax_sales, no_tax_purchase.
	"""

	def create_account():
		parent = None
		for name in parents:
			parent = frappe.db.get_value("Account", {"company": company, "account_name": name, "is_group": 1})
			if parent:
				break
		parent = parent or frappe.db.get_value(
			"Account", {"company": company, "root_type": "Expense", "is_group": 1}, order_by="lft asc"
		)
		return frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": account_name,
				"company": company,
				"parent_account": parent,
				"account_type": "Expense Account",
				"root_type": "Expense",
			}
		).insert(ignore_permissions=True)

	out = {"account": run.ensure("setup:not-recoverable:account", create_account)}

	def create_purchase_template():
		return frappe.get_doc(
			{
				"doctype": "Purchase Taxes and Charges Template",
				"title": purchase_title,
				"company": company,
				"taxes": [
					{
						"category": "Valuation and Total",
						"add_deduct_tax": "Add",
						"charge_type": "On Net Total",
						"account_head": out["account"],
						"description": description,
						"rate": default_rate,  # an item's own rate comes from its Item Tax Template
					}
				],
			}
		).insert(ignore_permissions=True)

	out["purchase"] = run.ensure("setup:not-recoverable:purchase-template", create_purchase_template)

	out["items"] = {}
	for key, (title, rate) in (item_templates or {}).items():

		def create_item_template(title=title, rate=rate):
			doc = frappe.get_doc(
				{
					"doctype": "Item Tax Template",
					"title": title,
					"company": company,
					"taxes": [{"tax_type": out["account"], "tax_rate": rate}],
				}
			)
			gst_fields(doc, rate)
			return doc.insert(ignore_permissions=True)

		out["items"][key] = run.ensure(f"setup:not-recoverable:item-tax:{key}", create_item_template)

	for doctype, key in (("Sales Taxes and Charges Template", "no_tax_sales"), ("Purchase Taxes and Charges Template", "no_tax_purchase")):
		out[key] = run.ensure(
			f"setup:not-recoverable:{key}",
			lambda doctype=doctype: frappe.get_doc({"doctype": doctype, "title": no_tax_title, "company": company}).insert(
				ignore_permissions=True
			),
		)
	make_default(run, "Sales Taxes and Charges Template", out["no_tax_sales"], company)
	make_default(run, "Purchase Taxes and Charges Template", out["purchase"], company)

	if no_tax_category:
		ensure_no_tax_suppliers(run, company, no_tax_category, out["no_tax_purchase"])
	run.update_params(not_recoverable=out)
	return out


def ensure_no_itc_templates(run, company: str) -> dict:
	"""India's not-recoverable set-up (--unregistered).

	    account     "GST Not Recoverable"
	    template    "Input GST (not recoverable)"; "No GST (not registered)" for sales and for
	                suppliers that are not registered either
	    items       "GST 5% (not recoverable)" etc., at the item's full GST rate

	The CGST/SGST/IGST split is not kept: one template covers in-state and out-of-state.
	"""
	from erpnext_demo_gen.locales.india import GST_RATES

	return ensure_not_recoverable(
		run,
		company,
		account_name="GST Not Recoverable",
		parents=("Indirect Expenses",),
		purchase_title="Input GST (not recoverable)",
		description="GST paid, not recoverable (no ITC)",
		default_rate=18,
		no_tax_title="No GST (not registered)",
		no_tax_category="Charges No GST",
		item_templates={f"{rate:g}": (f"GST {rate:g}% (not recoverable)", rate) for rate in GST_RATES},
	)
