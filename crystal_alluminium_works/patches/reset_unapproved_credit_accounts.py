import frappe
from frappe.utils import flt

from crystal_alluminium_works.credit_control import PAYMENT_MUST_CLEAR, _log_change
from crystal_alluminium_works.customer_documents import DOC_APPROVED

REASON = "Credit reset: no approved company documents on file"


def execute():
    """Invoice Customers that were given credit terms by the legacy backfill but never had a
    company document approved go back to Payment must clear with no limit, so the Credit Status
    no longer claims an approval that never happened. Status (Active / On hold / Pending
    documents) is left alone. Job cards already open keep the term stamped on them. A customer
    with at least one Approved document is never touched, so a rerun is safe."""
    approved = set(frappe.get_all("CAW Customer Document", filters={"status": DOC_APPROVED}, pluck="customer"))
    rows = frappe.get_all(
        "Customer",
        filters={"custom_customer_billing_type": "Invoice Customer"},
        fields=["name", "custom_account_term", "custom_account_limit"],
    )
    for row in rows:
        if row.name in approved:
            continue
        term, limit = row.custom_account_term, flt(row.custom_account_limit)
        if (term or PAYMENT_MUST_CLEAR) == PAYMENT_MUST_CLEAR and not limit:
            continue
        frappe.db.set_value(
            "Customer", row.name,
            {"custom_account_term": PAYMENT_MUST_CLEAR, "custom_account_limit": 0},
            update_modified=False,
        )
        if term != PAYMENT_MUST_CLEAR:
            _log_change(row.name, "Term", term, PAYMENT_MUST_CLEAR, REASON)
        if limit:
            _log_change(row.name, "Limit", limit, 0, REASON)
