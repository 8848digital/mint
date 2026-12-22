import frappe
from frappe import _

from mint.security import CLEARANCE_DOCTYPES, check_doc_permission


@frappe.whitelist(methods=["POST"])
def update_clearance_date(payment_document: str, payment_entry: str, account: str, clearance_date: str | None):
    """
    Update the clearance date of a voucher

    Only vouchers that carry a clearance date can be changed. As in ERPNext's
    Bank Clearance tool, the right to change clearance dates comes from Bank
    Clearance write access; the user must also be able to read the voucher, so
    vouchers of other companies or accounts stay out of reach.
    """

    if not clearance_date:
        clearance_date = None

    # Check for permissions
    frappe.has_permission("Bank Clearance", ptype="write", throw=True)

    if payment_document not in CLEARANCE_DOCTYPES:
        frappe.throw(_("Clearance date cannot be changed on {0}.").format(payment_document))

    voucher = check_doc_permission(payment_document, payment_entry, "read")

    if payment_document == "Sales Invoice":
        # The clearance date of a POS invoice is kept on its payment rows
        for payment in voucher.get("payments", []):
            if payment.account == account and payment.amount > 0:
                payment.db_set("clearance_date", clearance_date)
    else:
        voucher.db_set("clearance_date", clearance_date)
