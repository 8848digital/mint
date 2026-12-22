"""
Shared permission and input checks for the Mint API endpoints.
"""

import frappe
from frappe import _

# Upper bounds for work done in one web request.
MAX_BULK_ITEMS = 500
MAX_STATEMENT_FILE_SIZE = 5 * 1024 * 1024  # 5 MB
MAX_STATEMENT_ROWS = 5000

# Vouchers that carry a clearance_date that Mint may change.
CLEARANCE_DOCTYPES = (
	"Payment Entry",
	"Journal Entry",
	"Sales Invoice",
	"Purchase Invoice",
	"Expense Claim",
)

# Mint Settings fields that hold the Google credentials (permlevel 1).
GOOGLE_SETTINGS_PERMLEVEL = 1


def check_doc_permission(doctype: str, name: str | int, ptype: str = "read"):
	"""
	Throw a PermissionError unless the user has `ptype` access to the document.
	Also throws DoesNotExistError when the document does not exist.
	"""
	doc = frappe.get_doc(doctype, name)
	doc.check_permission(ptype)
	return doc


def check_bank_account_access(bank_account: str, ptype: str = "read"):
	"""
	Throw unless the user can access the Bank Account and read Bank Transactions.
	"""
	frappe.has_permission("Bank Account", ptype, doc=bank_account, throw=True)
	frappe.has_permission("Bank Transaction", "read", throw=True)


def get_bank_transaction(name: str | int, ptype: str = "write"):
	"""
	Load a Bank Transaction after checking that the user has `ptype` access to it.
	"""
	return check_doc_permission("Bank Transaction", name, ptype)


def check_bulk_size(items: list | None):
	"""
	Reject bulk requests with more than MAX_BULK_ITEMS entries.
	"""
	if items and len(items) > MAX_BULK_ITEMS:
		frappe.throw(
			_("You can process at most {0} transactions at a time.").format(MAX_BULK_ITEMS),
			title=_("Too Many Transactions"),
		)


def get_readable_file(file_url: str):
	"""
	Return the File document for `file_url` if the user can read it.
	Used before any file content is parsed or sent to an external service.
	"""
	if not file_url:
		frappe.throw(_("Please attach a file."))

	file_name = frappe.db.get_value("File", {"file_url": file_url}, "name")
	if not file_name:
		frappe.throw(_("File not found."), frappe.DoesNotExistError)

	file_doc = frappe.get_doc("File", file_name)
	file_doc.check_permission("read")

	if file_doc.file_size and file_doc.file_size > MAX_STATEMENT_FILE_SIZE:
		frappe.throw(
			_("The file is too large. The maximum size is {0} MB.").format(
				MAX_STATEMENT_FILE_SIZE // (1024 * 1024)
			),
			title=_("File Too Large"),
		)

	return file_doc


def check_google_settings_access():
	"""
	Throw unless the user can change the Google credentials in Mint Settings.
	Only roles with write access at GOOGLE_SETTINGS_PERMLEVEL may use them.
	"""
	frappe.has_permission("Mint Settings", "write", throw=True)

	settings = frappe.get_single("Mint Settings")
	if GOOGLE_SETTINGS_PERMLEVEL not in settings.get_permlevel_access("write"):
		frappe.throw(
			_("You are not permitted to use the Google Document AI settings."),
			frappe.PermissionError,
		)


def allowed_dimension_fields() -> set[str]:
	"""
	Return the accounting dimension fieldnames a client may set on a voucher.
	"""
	from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
		get_accounting_dimensions,
	)

	return {"cost_center", "project", *get_accounting_dimensions()}


def pick_dimensions(dimensions: dict | None) -> dict:
	"""
	Keep only the accounting dimension keys from a client dictionary.
	"""
	if not dimensions:
		return {}

	if isinstance(dimensions, str):
		dimensions = frappe.parse_json(dimensions)

	allowed = allowed_dimension_fields()
	return {key: value for key, value in dimensions.items() if key in allowed}
