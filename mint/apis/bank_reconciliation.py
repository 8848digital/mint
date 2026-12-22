import frappe
from frappe import _
import json
import datetime
from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import create_payment_entry_bts, create_journal_entry_bts, subtract_allocations
from erpnext.accounts.party import get_party_account
from erpnext import get_default_cost_center
from frappe.query_builder.functions import Sum
from frappe.query_builder.custom import ConstantColumn
from frappe.utils import flt, sbool

from mint.security import (
    CLEARANCE_DOCTYPES,
    allowed_dimension_fields,
    check_bank_account_access,
    check_bulk_size,
    check_doc_permission,
    get_bank_transaction,
    pick_dimensions,
)

# Journal Entry voucher types Mint may create.
BANK_ENTRY_VOUCHER_TYPES = ("Bank Entry", "Credit Card Entry", "Cash Entry", "Contra Entry", "Journal Entry")

# Journal Entry Account fields a client may set (accounting dimensions are added at run time).
JOURNAL_ENTRY_ROW_FIELDS = ("account", "bank_account", "debit", "credit", "party_type", "party", "cost_center", "project", "user_remark")

# Fields a client must never set when creating a document.
SYSTEM_FIELDS = ("name", "owner", "creation", "modified", "modified_by", "docstatus", "amended_from", "idx", "parent", "parenttype", "parentfield", "__islocal", "__unsaved")

@frappe.whitelist(methods=["POST"])
def clear_clearing_date(voucher_type: str, voucher_name: str):
    """
        Clear the clearing date of a voucher
    """
    if voucher_type not in CLEARANCE_DOCTYPES:
        frappe.throw(_("Clearance date cannot be changed on {0}.").format(voucher_type))

    # Same rule as update_clearance_date: Bank Clearance write plus read access to the voucher.
    # Both checks raise, so a denied request is reported, not silently ignored.
    frappe.has_permission("Bank Clearance", ptype="write", throw=True)
    payment_entry = check_doc_permission(voucher_type, voucher_name, "read")

    # using db_set to trigger notification
    payment_entry.db_set("clearance_date", None)


@frappe.whitelist(methods=["POST"])
def reconcile_vouchers(bank_transaction_name: str | int, vouchers: str, is_new_voucher: bool = False):
    """
        Match vouchers to a bank transaction. The user needs write access to the
        transaction and read access to every voucher.
    """
    # updated clear date of all the vouchers based on the bank transaction
    vouchers = json.loads(vouchers) if isinstance(vouchers, str) else vouchers
    transaction = get_bank_transaction(bank_transaction_name, "write")
    is_new_voucher = sbool(is_new_voucher)

    for voucher in vouchers:
        frappe.has_permission(voucher["payment_doctype"], "read", doc=voucher["payment_name"], throw=True)
    
    # Add the vouchers with zero allocation. Save() will perform the allocations and clearance
    # We are overriding the default behavior of the method to set the reconciliation type
    if 0.0 >= transaction.unallocated_amount:
        frappe.throw(_("Bank Transaction {0} is already fully reconciled").format(transaction.name))
    
    for voucher in vouchers:
        transaction.append(
            "payment_entries",
            {
                "payment_document": voucher["payment_doctype"],
                "payment_entry": voucher["payment_name"],
                "allocated_amount": 0.0,  # Temporary
                "reconciliation_type": "Voucher Created" if is_new_voucher else "Matched",
            },
        )
    transaction.validate_duplicate_references()
    transaction.allocate_payment_entries()
    transaction.update_allocated_amount()
    transaction.set_status()
    transaction.save()
    
    return transaction

def _get_complete_match_candidates(gl_account: str, is_withdrawal: bool, from_date, to_date):
    """
        Bulk-fetch every Payment Entry / Journal Entry that could match a bank
        transaction against `gl_account`, for one transaction direction, in a
        constant number of queries - mirrors erpnext's get_pe_matching_query /
        get_je_matching_query (same filters, same fields), just fetched once per
        (bank account, direction) instead of once per bank transaction.
    """
    payment_type = "Pay" if is_withdrawal else "Receive"
    account_from_to = "paid_from" if is_withdrawal else "paid_to"

    pe = frappe.qb.DocType("Payment Entry")
    pe_query = (
        frappe.qb.from_(pe)
        .select(
            ConstantColumn("Payment Entry").as_("doctype"),
            pe.name,
            pe.base_paid_amount_after_tax.as_("paid_amount"),
            pe.reference_no,
        )
        .where(pe.docstatus == 1)
        .where(pe.payment_type.isin([payment_type, "Internal Transfer"]))
        .where(pe.clearance_date.isnull())
        .where(getattr(pe, account_from_to) == gl_account)
        .where(pe.paid_amount > 0)
    )
    if from_date and to_date:
        pe_query = pe_query.where(pe.posting_date.between(from_date, to_date))

    je = frappe.qb.DocType("Journal Entry")
    jea = frappe.qb.DocType("Journal Entry Account")
    amount_field = "credit_in_account_currency" if is_withdrawal else "debit_in_account_currency"
    je_query = (
        frappe.qb.from_(jea)
        .join(je)
        .on(jea.parent == je.name)
        .select(
            ConstantColumn("Journal Entry").as_("doctype"),
            je.name,
            Sum(getattr(jea, amount_field)).as_("paid_amount"),
            je.cheque_no.as_("reference_no"),
        )
        .where(je.docstatus == 1)
        .where(je.voucher_type != "Opening Entry")
        .where(je.clearance_date.isnull())
        .where(jea.account == gl_account)
        .groupby(je.name)
    )
    if from_date and to_date:
        je_query = je_query.where(je.posting_date.between(from_date, to_date))

    candidates = pe_query.run(as_dict=True) + je_query.run(as_dict=True)
    candidates = [c for c in candidates if (c.get("paid_amount") or 0) > 0]

    return subtract_allocations(gl_account, candidates)


@frappe.whitelist(methods=["POST"])
def auto_reconcile_complete_matches(bank_account: str = None, from_date: str = None, to_date: str = None):
    """
        Auto-reconcile unreconciled Bank Transactions, but only when a voucher is a
        "Complete Match" - the same definition the reconciliation screen already shows
        on each voucher card:

            - the voucher's amount exactly equals the transaction's unallocated amount
            - AND the voucher's reference number exactly equals the transaction's
              reference number OR its description

        A transaction is left untouched (for manual reconciliation) if no voucher is a
        Complete Match, or if more than one voucher is - ambiguous matches are never
        auto-reconciled.

        Candidate vouchers are fetched once per (bank account, withdrawal/deposit)
        combination rather than once per bank transaction, so this scales with the
        number of distinct bank accounts involved rather than the number of
        unreconciled transactions.
    """
    frappe.has_permission("Bank Transaction", "write", throw=True)

    filters = {
        "docstatus": 1,
        "status": "Unreconciled",
        "unallocated_amount": [">", 0.0],
    }

    if bank_account:
        check_bank_account_access(bank_account)
        filters["bank_account"] = bank_account

    if from_date and to_date:
        filters["date"] = ["between", [from_date, to_date]]
    elif from_date:
        filters["date"] = [">=", from_date]
    elif to_date:
        filters["date"] = ["<=", to_date]

    transactions = frappe.get_list(
        "Bank Transaction",
        filters=filters,
        fields=["name", "reference_number", "description", "unallocated_amount", "date", "bank_account", "withdrawal", "deposit"],
        order_by="date asc",
    )

    reconciled = []
    skipped = []

    # Candidate vouchers, keyed by (bank_account, is_withdrawal) - fetched lazily, once per key.
    candidates_by_key = {}

    for transaction in transactions:
        is_withdrawal = (transaction.withdrawal or 0) > 0
        key = (transaction.bank_account, is_withdrawal)

        if key not in candidates_by_key:
            try:
                gl_account = frappe.get_cached_value("Bank Account", transaction.bank_account, "account")
                candidates_by_key[key] = _get_complete_match_candidates(gl_account, is_withdrawal, from_date, to_date)
            except Exception:
                frappe.log_error(title="Mint Auto Reconciliation Error", message=frappe.get_traceback())
                candidates_by_key[key] = []

        complete_matches = [
            voucher for voucher in candidates_by_key[key]
            if voucher.get("paid_amount") == transaction.unallocated_amount
            and voucher.get("reference_no")
            and (
                voucher.get("reference_no") == transaction.reference_number
                or voucher.get("reference_no") == transaction.description
            )
        ]

        if len(complete_matches) == 0:
            skipped.append({
                "bank_transaction": transaction.name,
                "reason": "No Complete Match found",
            })
            continue

        if len(complete_matches) > 1:
            skipped.append({
                "bank_transaction": transaction.name,
                "reason": "Multiple Complete Matches found",
                "candidates": [
                    {"doctype": voucher["doctype"], "name": voucher["name"]}
                    for voucher in complete_matches
                ],
            })
            continue

        match = complete_matches[0]

        try:
            reconcile_vouchers(transaction.name, json.dumps([{
                "payment_doctype": match["doctype"],
                "payment_name": match["name"],
                "amount": match["paid_amount"],
            }]), is_new_voucher=False)

            reconciled.append({
                "bank_transaction": transaction.name,
                "voucher_doctype": match["doctype"],
                "voucher_name": match["name"],
                "amount": match["paid_amount"],
            })

            # This voucher is now used up - zero it out so a later transaction in this
            # same batch can't also treat it as a Complete Match against a stale amount.
            match["paid_amount"] = 0
        except Exception as e:
            frappe.log_error(title="Mint Auto Reconciliation Error", message=frappe.get_traceback())
            skipped.append({
                "bank_transaction": transaction.name,
                "voucher_doctype": match["doctype"],
                "voucher_name": match["name"],
                "reason": str(e),
            })

    return {
        "reconciled": reconciled,
        "skipped": skipped,
        "reconciled_count": len(reconciled),
        "skipped_count": len(skipped),
    }


@frappe.whitelist(methods=["POST"])
def unreconcile_transaction(transaction_name: str | int):
    """
        Unreconcile an entire bank transaction - so this does not handle individual entries

        If the individual entries in the bank transaction are matched, just remove the payment entries
        Else, cancel the individual entries
    """
    transaction = get_bank_transaction(transaction_name, "write")

    vouchers_to_cancel = []

    for entry in transaction.payment_entries:
        if entry.reconciliation_type == "Voucher Created":
            vouchers_to_cancel.append({
                "doctype": entry.payment_document,
                "name": entry.payment_entry,
            })
            
    transaction.remove_payment_entries()

    for voucher in vouchers_to_cancel:
        frappe.get_doc(voucher["doctype"], voucher["name"]).cancel()

@frappe.whitelist(methods=["POST"])
def undo_reconciliation_action(bank_transaction_id: str | int, voucher_type: str, voucher_id: str | int):
    """
     API to remove a single reconciliation action - for example only undoing one voucher instead of undoing the entire transaction
    """

    bank_transaction = get_bank_transaction(bank_transaction_id, "write")

    # Find the voucher in the bank transaction and depending on the action, either remove it or cancel the voucher
    for entry in bank_transaction.payment_entries:
        if entry.payment_document == voucher_type and entry.payment_entry == voucher_id:
            if entry.reconciliation_type  == "Voucher Created":
                frappe.get_doc(voucher_type, voucher_id).cancel()
            else:
                bank_transaction.remove_payment_entry(entry)
                bank_transaction.save()

    return {
        "success": True,
    }


@frappe.whitelist(methods=["POST"])
def create_bulk_internal_transfer(bank_transaction_names: list[str|int], 
                                  bank_account: str):
    """
        Create an internal transfer for multiple bank transactions
    """
    check_bulk_size(bank_transaction_names)
    output = []

    for bank_transaction_name in bank_transaction_names:
        get_bank_transaction(bank_transaction_name, "write")

        bank_transaction = frappe.db.get_value("Bank Transaction", bank_transaction_name, ["name", "withdrawal", "bank_account", "date", "reference_number", "description"], as_dict=True)

        transaction_account = frappe.get_cached_value("Bank Account", bank_transaction.bank_account, "account")

        is_withdrawal = bank_transaction.withdrawal > 0.0

        if is_withdrawal:
            paid_from = transaction_account
            paid_to = bank_account
        else:
            paid_from = bank_account
            paid_to = transaction_account
        
        reference_no = (bank_transaction.reference_number or bank_transaction.description or '')[:140]
        
        final_transaction = create_internal_transfer(bank_transaction_name=bank_transaction.name,
                                 posting_date=bank_transaction.date,
                                 reference_date=bank_transaction.date,
                                 reference_no=reference_no,
                                 paid_from=paid_from,
                                 paid_to=paid_to,)
        
        output.append(final_transaction)
    
    return output

@frappe.whitelist(methods=["POST"])
def create_internal_transfer(bank_transaction_name: str|int, 
                             posting_date: str | datetime.date, 
                             reference_date: str | datetime.date, 
                             reference_no: str, 
                             paid_from: str, 
                             paid_to: str,
                             custom_remarks: bool = False,
                             remarks: str = None,
                             mirror_transaction_name: str | int = None,
                             dimensions: dict = None):
    """
    Create an internal transfer payment entry
    """

    bank_transaction = get_bank_transaction(bank_transaction_name, "write")
    if mirror_transaction_name:
        get_bank_transaction(mirror_transaction_name, "write")

    bank_account = frappe.get_cached_value("Bank Account", bank_transaction.bank_account, "account")
    company = frappe.get_cached_value("Account", bank_account, "company")

    is_withdrawal = bank_transaction.withdrawal > 0.0

    pe = frappe.new_doc("Payment Entry")

    pe.company = company
    pe.payment_type = "Internal Transfer"
    pe.posting_date = posting_date
    pe.reference_date = reference_date
    pe.reference_no = reference_no
    pe.custom_remarks = custom_remarks
    pe.paid_amount = bank_transaction.unallocated_amount
    pe.received_amount = bank_transaction.unallocated_amount

    # TODO: Support multi-currency transactions
    pe.target_exchange_rate = 1.0

    if custom_remarks:
        pe.remarks = remarks
    
    # Only accounting dimensions may be set from the client
    pe.update(pick_dimensions(dimensions))

    if is_withdrawal:
         pe.paid_to = paid_to
         pe.paid_from = bank_account
    else:
         pe.paid_from = paid_from
         pe.paid_to = bank_account
    
    pe.insert()
    pe.submit()

    vouchers = json.dumps(
		[
			{
				"payment_doctype": "Payment Entry",
				"payment_name": pe.name,
				"amount": bank_transaction.unallocated_amount,
			}
		]
	)

    transaction_id = reconcile_vouchers(bank_transaction_name, vouchers, is_new_voucher=True)

    if mirror_transaction_name:
        # Reconcile the mirror transaction
        reconcile_vouchers(mirror_transaction_name, vouchers, is_new_voucher=False)

    return {
        "transaction": transaction_id,
        "payment_entry": pe,
    }

@frappe.whitelist(methods=['POST'])
def create_bulk_bank_entry_and_reconcile(bank_transactions: list[str|int], 
                                         account: str):
    """
     Create bank entries for all transactions and reconcile them
    """

    check_bulk_size(bank_transactions)
    output = []

    for bank_transaction in bank_transactions:
        get_bank_transaction(bank_transaction, "write")
        transactions_details = frappe.db.get_value("Bank Transaction", bank_transaction, ["name", "deposit", "withdrawal", "bank_account", "currency", "unallocated_amount", "date", "reference_number", "description"], as_dict=True)

        is_credit_card = frappe.get_cached_value("Bank Account", transactions_details.bank_account, "is_credit_card")

        # Check Number will be limited to 140 characters
        cheque_no = (transactions_details.reference_number or transactions_details.description or '')[:140]

        is_withdrawal = transactions_details.withdrawal > 0.0

        entries = []

        gl_account = frappe.get_cached_value("Bank Account", transactions_details.bank_account, "account")

        if is_withdrawal:
            entries.append({
                "account": gl_account,
                "bank_account": transactions_details.bank_account,
                "credit_in_account_currency": transactions_details.unallocated_amount,
                "credit": transactions_details.unallocated_amount,
                "debit_in_account_currency": 0,
                "debit": 0,
            })

            entries.append({
                "account": account,
                "credit": 0,
                "debit": transactions_details.unallocated_amount,
            })
        else:
            entries.append({
                "account": gl_account,
                "bank_account": transactions_details.bank_account,
                "debit_in_account_currency": transactions_details.unallocated_amount,
                "debit": transactions_details.unallocated_amount,
                "credit_in_account_currency": 0,
                "credit": 0,
            })

            entries.append({
                "account": account,
                "debit": 0,
                "credit": transactions_details.unallocated_amount,
            })

        final_transaction = create_bank_entry_and_reconcile(bank_transaction_name=bank_transaction,
                                        cheque_date=transactions_details.date,
                                        posting_date=transactions_details.date,
                                        cheque_no=cheque_no,
                                        user_remark=transactions_details.description,
                                        entries=entries,
                                        voucher_type=("Credit Card Entry" if is_credit_card else "Bank Entry"))
        
        output.append(final_transaction)
    
    return output



@frappe.whitelist(methods=['POST'])
def create_bank_entry_and_reconcile(bank_transaction_name: str | int, 
                                    cheque_date: str | datetime.date,
                                    posting_date: str | datetime.date,
                                    cheque_no: str,
                                    entries: list,
                                    user_remark: str = None,
                                    voucher_type: str = "Bank Entry",
                                    dimensions: dict = None):
    """
        Create a bank entry and reconcile it with the bank transaction
    """
    if voucher_type not in BANK_ENTRY_VOUCHER_TYPES:
        frappe.throw(_("Voucher type {0} is not allowed.").format(voucher_type))

    get_bank_transaction(bank_transaction_name, "write")

    # Create a new journal entry based on the bank transaction
    bank_transaction = frappe.db.get_values(
        "Bank Transaction",
        bank_transaction_name,
        fieldname=["name", "deposit", "withdrawal", "bank_account", "currency", "unallocated_amount"],
        as_dict=True,
    )[0]

    bank_account = frappe.get_cached_value("Bank Account", bank_transaction.bank_account, "account")
    company = frappe.get_cached_value("Account", bank_account, "company")

    default_cost_center = get_default_cost_center(company)

    bank_entry = frappe.get_doc({
        "doctype": "Journal Entry",
        "voucher_type": voucher_type,
        "company": company,
        "cheque_date": cheque_date,
        "posting_date": posting_date,
        "cheque_no": cheque_no,
        "user_remark": user_remark,
    })
    
    entries = clean_journal_entry_rows(entries)
    validate_bank_entry_amount(entries, bank_account, bank_transaction)

    for entry in entries:
        # Check if this account is a Income or Expense Account
        # If it is, and no cost center is added, select the company default cost center
        cost_center = entry.get("cost_center")

        if not cost_center:
            report_type = frappe.get_cached_value("Account", entry["account"], "report_type")
            if report_type == "Profit and Loss":
                # Cost center is required
                cost_center = default_cost_center
        
        bank_entry.append("accounts", {
            "account": entry["account"],
            # TODO: Multi currency support
            "debit_in_account_currency": entry.get("debit"),
            "credit_in_account_currency": entry.get("credit"),
            "debit": entry.get("debit"),
            "credit": entry.get("credit"),
            "party_type": entry.get("party_type") if entry.get("party") else None,
            "party": entry.get("party"),
            "user_remark": entry.get("user_remark"),
            **entry,
            "cost_center": cost_center
        })

    bank_entry.insert()
    bank_entry.submit()

    if bank_transaction.deposit > 0.0:
        paid_amount = bank_transaction.deposit
    else:
        paid_amount = bank_transaction.withdrawal

    transaction = reconcile_vouchers(bank_transaction_name, json.dumps([{
        "payment_doctype": "Journal Entry",
        "payment_name": bank_entry.name,
        "amount": paid_amount,
    }]), is_new_voucher=True)

    return {
        "transaction": transaction,
        "journal_entry": bank_entry,
    }

@frappe.whitelist(methods=['POST'])
def create_bulk_payment_entry_and_reconcile(bank_transaction_names: list[str | int], 
                                            party_type: str, 
                                            party: str | int, 
                                            account: str,
                                            mode_of_payment: str | None = None):
    """
        Create a payment entry and reconcile it with the bank transaction
    """

    check_bulk_size(bank_transaction_names)
    check_party_type(party_type)
    output = []

    for bank_transaction_name in bank_transaction_names:
        get_bank_transaction(bank_transaction_name, "write")
        bank_transaction = frappe.db.get_value("Bank Transaction", bank_transaction_name, ["name", "company", "deposit", "withdrawal", "bank_account", "currency", "unallocated_amount", "date", "reference_number", "description"], as_dict=True)

        transaction_account = frappe.get_cached_value("Bank Account", bank_transaction.bank_account, "account")

        is_withdrawal = bank_transaction.withdrawal > 0.0

        if is_withdrawal:
            paid_from = transaction_account
            paid_to = account
        else:
            paid_from = account
            paid_to = transaction_account
        
        payment_entry_doc = frappe.get_doc({
            "doctype": "Payment Entry",
            "payment_type": "Pay" if is_withdrawal else "Receive",
            "bank_account": bank_transaction.bank_account,
            "company": bank_transaction.company,
            "mode_of_payment": mode_of_payment,
            "party_type": party_type,
            "party": party,
            "paid_from": paid_from,
            "paid_to": paid_to,
            "paid_amount": bank_transaction.unallocated_amount,
            "base_paid_amount": bank_transaction.unallocated_amount,
            "received_amount": bank_transaction.unallocated_amount,
            "base_received_amount": bank_transaction.unallocated_amount,
            "target_exchange_rate": 1,
            "source_exchange_rate": 1,
            "reference_date": bank_transaction.date,
            "posting_date": bank_transaction.date,
            "reference_no": (bank_transaction.reference_number or bank_transaction.description or '')[:140],
        })

        payment_entry_doc.insert()
        payment_entry_doc.submit()

        final_transaction = reconcile_vouchers(bank_transaction_name, json.dumps([{
            "payment_doctype": "Payment Entry",
            "payment_name": payment_entry_doc.name,
            "amount": payment_entry_doc.paid_amount,
        }]), is_new_voucher=True)

        output.append({
            "transaction": final_transaction,
            "payment_entry": payment_entry_doc,
        })

    return output

    
@frappe.whitelist(methods=['POST'])
def create_payment_entry_and_reconcile(bank_transaction_name: str | int, 
                                       payment_entry_doc: dict):
    """
        Create a payment entry and reconcile it with the bank transaction
    """
    bank_transaction = get_bank_transaction(bank_transaction_name, "write")

    if isinstance(payment_entry_doc, str):
        payment_entry_doc = frappe.parse_json(payment_entry_doc)

    payment_entry = frappe.get_doc({
        **strip_system_fields(payment_entry_doc),
        "doctype": "Payment Entry",
    })
    enforce_payment_entry_invariants(payment_entry, bank_transaction)
    payment_entry.insert()
    # Amounts are computed during insert, so check them afterwards (the request rolls back on error)
    check_payment_entry_amount(payment_entry, bank_transaction)
    payment_entry.submit()
    transaction = reconcile_vouchers(bank_transaction_name, json.dumps([{
        "payment_doctype": "Payment Entry",
        "payment_name": payment_entry.name,
        "amount": payment_entry.paid_amount,
    }]), is_new_voucher=True)

    return {
        "transaction": transaction,
        "payment_entry": payment_entry,
    }


@frappe.whitelist(methods=['GET'])
def get_account_defaults(account: str):
    """
        Get the default cost center and write off account for an account
    """
    frappe.has_permission("Account", "read", doc=account, throw=True)
    company, report_type = frappe.db.get_value("Account", account, ["company", "report_type"])

    return get_default_cost_center(company) if report_type == "Profit and Loss" else  ""


@frappe.whitelist(methods=["GET"])
def get_party_details(company: str, party_type: str, party: str | int):

    check_party_type(party_type)
    frappe.has_permission("Company", "read", doc=company, throw=True)

    if not frappe.db.exists(party_type, party):
        frappe.throw(_("The selected party does not exist."))

    frappe.has_permission(party_type, "read", doc=party, throw=True)

    party_account = get_party_account(party_type, party, company)
    _party_name = "title" if party_type == "Shareholder" else party_type.lower() + "_name"
    party_name = frappe.db.get_value(party_type, party, _party_name)

    return {
        "party_account": party_account,
        "party_name": party_name,
    }

@frappe.whitelist(methods=["GET"])
def search_for_transfer_transaction(transaction_id: str | int):
    """
    When users try to create a transfer, we could help them by searching for the mirror transaction.

    So for a withdrawal of 1000, we could search for a deposit of 1000 on the same date.

    If the mirror transaction is found, we return the bank account and account details.
    """
    get_bank_transaction(transaction_id, "read")
    company, withdrawal, deposit, date, bank_account = frappe.db.get_value("Bank Transaction", transaction_id, ["company", "withdrawal", "deposit", "date", "bank_account"])

    
    days = frappe.db.get_single_value("Mint Settings", "transfer_match_days")

    if not days:
        days = 4

    min_date = frappe.utils.add_days(date, -days)
    max_date = frappe.utils.add_days(date, days)
    mirror_tx = frappe.db.get_list("Bank Transaction", filters={
        "company": company,
        "date": ["between", [min_date, max_date]],
        "withdrawal": deposit,
        "bank_account": ["!=", bank_account],
        "deposit": withdrawal,
        "docstatus": 1,
        "status": "Unreconciled",
    }, fields=["name", "bank_account", "reference_number", "date", "description", "withdrawal", "deposit", "currency"])

    if len(mirror_tx) == 1:
        return {
            "name": mirror_tx[0].name,
            "reference_number": mirror_tx[0].reference_number,
            "description": mirror_tx[0].description,
            "currency": mirror_tx[0].currency,
            "withdrawal": mirror_tx[0].withdrawal,
            "deposit": mirror_tx[0].deposit,
            "date": mirror_tx[0].date,
            "bank_account": mirror_tx[0].bank_account,
            "account": frappe.get_cached_value("Bank Account", mirror_tx[0].bank_account, "account"),
        }

    return None


def check_party_type(party_type: str):
    """
    Throw unless party_type is a Party Type (Customer, Supplier, Employee, ...).
    """
    if not party_type or not frappe.db.exists("Party Type", party_type):
        frappe.throw(_("{0} is not a valid party type.").format(party_type))


def strip_system_fields(doc: dict) -> dict:
    """
    Remove fields that only the server may set, also from child table rows.
    """
    clean = {key: value for key, value in doc.items() if key not in SYSTEM_FIELDS}
    for key, value in clean.items():
        if isinstance(value, list):
            clean[key] = [strip_system_fields(row) if isinstance(row, dict) else row for row in value]
    return clean


def enforce_payment_entry_invariants(payment_entry, bank_transaction):
    """
    A Payment Entry made from a bank transaction must use the transaction's
    company, bank account and direction, and cannot be larger than the
    transaction's unallocated amount.
    """
    gl_account = frappe.get_cached_value("Bank Account", bank_transaction.bank_account, "account")
    is_withdrawal = flt(bank_transaction.withdrawal) > 0

    payment_entry.company = bank_transaction.company
    payment_entry.bank_account = bank_transaction.bank_account
    payment_entry.payment_type = "Pay" if is_withdrawal else "Receive"

    check_party_type(payment_entry.party_type)

    bank_side_account = payment_entry.paid_from if is_withdrawal else payment_entry.paid_to
    if bank_side_account != gl_account:
        frappe.throw(_("The payment must use the bank account {0}.").format(gl_account))


def check_payment_entry_amount(payment_entry, bank_transaction):
    """
    The amount paid from or received into the bank cannot be larger than the
    transaction's unallocated amount.
    """
    if payment_entry.payment_type == "Pay":
        check_amount_within_transaction(payment_entry.paid_amount, bank_transaction)
    else:
        check_amount_within_transaction(payment_entry.received_amount, bank_transaction)


def clean_journal_entry_rows(entries: list) -> list[dict]:
    """
    Keep only the Journal Entry Account fields a client may set.
    """
    if isinstance(entries, str):
        entries = frappe.parse_json(entries)

    allowed = set(JOURNAL_ENTRY_ROW_FIELDS) | allowed_dimension_fields()
    return [{key: value for key, value in entry.items() if key in allowed} for entry in entries]


def validate_bank_entry_amount(entries: list[dict], gl_account: str, bank_transaction):
    """
    The net amount posted to the bank's GL account must go in the transaction's
    direction and must not be larger than its unallocated amount.
    """
    net_debit = sum(
        flt(entry.get("debit")) - flt(entry.get("credit"))
        for entry in entries
        if entry.get("account") == gl_account
    )
    bank_amount = -net_debit if flt(bank_transaction.withdrawal) > 0 else net_debit

    if bank_amount <= 0:
        frappe.throw(_("The entry must post the transaction amount to the bank account {0}.").format(gl_account))

    check_amount_within_transaction(bank_amount, bank_transaction)


def check_amount_within_transaction(amount: float, bank_transaction):
    """
    Throw if amount is larger than the transaction's unallocated amount.
    """
    unallocated = flt(bank_transaction.unallocated_amount, 2)
    if flt(amount, 2) > unallocated:
        frappe.throw(
            _("The amount {0} is more than the unallocated amount {1} of the bank transaction.").format(
                flt(amount, 2), unallocated
            )
        )
