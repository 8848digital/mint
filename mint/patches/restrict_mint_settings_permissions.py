"""
Apply the Mint Settings permission change (SEC-012) to sites that have
customized its permissions. Frappe uses Custom DocPerm instead of the DocType
JSON when custom rows exist, so the JSON change alone does not reach them.

- Roles other than System Manager keep read and write on the general settings,
  but lose create, delete, share, email and print.
- Only System Manager can read or write the Google credentials (permlevel 1).
"""

import frappe

GOOGLE_PERMLEVEL = 1
REMOVED_RIGHTS = ("create", "delete", "share", "email", "print", "export", "import", "report", "submit", "cancel", "amend")


def execute():
	"""Restrict the custom Mint Settings permissions, if the site has any."""
	rows = frappe.get_all(
		"Custom DocPerm", filters={"parent": "Mint Settings"}, fields=["name", "role", "permlevel"]
	)
	if not rows:
		return

	for row in rows:
		if row.role == "System Manager":
			continue
		if row.permlevel >= GOOGLE_PERMLEVEL:
			frappe.delete_doc("Custom DocPerm", row.name, ignore_permissions=True, force=True)
			continue
		frappe.db.set_value("Custom DocPerm", row.name, {right: 0 for right in REMOVED_RIGHTS})

	has_google_rule = any(
		row.role == "System Manager" and row.permlevel == GOOGLE_PERMLEVEL for row in rows
	)
	if not has_google_rule:
		frappe.get_doc(
			{
				"doctype": "Custom DocPerm",
				"parent": "Mint Settings",
				"parenttype": "DocType",
				"parentfield": "permissions",
				"role": "System Manager",
				"permlevel": GOOGLE_PERMLEVEL,
				"read": 1,
				"write": 1,
			}
		).insert(ignore_permissions=True)

	frappe.clear_cache(doctype="Mint Settings")
