"""Company documents for a credit account (Crystal CRM & Customer Account Controls, change 4).

A business that applies for an invoice (credit) account uploads its registration documents
against the account within a deadline. Accounts checks each one (approve, or reject with a
reason that goes back to Sales); an Admin then approves the account and sets its term and limit.
Until then the account is "Pending documents" and trades only on Payment must clear
(credit_control.get_customer_term).

Every upload, check and approval is kept: CAW Customer Document tracks changes, and the account
decisions go to the CAW Account Change Log.
"""
import frappe
from frappe.utils import add_days, cint, date_diff, flt, getdate, nowdate

from crystal_alluminium_works.credit_control import (
    ACCOUNT_TERMS,
    CUSTOM_ON_ACCOUNT,
    MAX_ON_ACCOUNT_DAYS,
    assert_valid_term,
    ADMIN_ROLE,
    PAYMENT_MUST_CLEAR,
    STATUS_ACTIVE,
    STATUS_PENDING_DOCUMENTS,
    _has_accounts_role,
)

REQUIRED = "Required"
REQUIRED_FOR_COMPANIES = "Required for limited companies"
REQUIRED_ABOVE_LIMIT = "Required above the agreed limit"
OPTIONAL = "Optional"

KRA_PIN_CERTIFICATE = "KRA PIN certificate"
DOCUMENT_CHECKLIST = (
    ("Certificate of Incorporation / Business Registration", REQUIRED, ""),
    (KRA_PIN_CERTIFICATE, REQUIRED, "The PIN must match the PIN on the account (used for eTIMS)."),
    ("CR12 (list of directors)", REQUIRED_FOR_COMPANIES, ""),
    ("Directors' ID copies", REQUIRED, ""),
    ("Signed credit application form", REQUIRED, "States the requested term and limit."),
    ("Bank or trade reference", REQUIRED_ABOVE_LIMIT, ""),
    ("Tax compliance certificate", OPTIONAL, "Record the expiry date; a renewal reminder is sent."),
)
DOCUMENT_TYPES = [row[0] for row in DOCUMENT_CHECKLIST]

DOC_PENDING = "Pending review"
DOC_CHECKED = "Checked"
DOC_REJECTED = "Rejected"
DOC_APPROVED = "Approved"

# Expiring documents are reminded this many days before, and on the day.
EXPIRY_REMINDER_DAYS = (30, 7, 0)


def get_document_settings():
    settings = frappe.get_cached_doc("CAW Credit Settings")
    return frappe._dict(
        deadline_days=cint(settings.get("document_deadline_days")) or 7,
        reference_required_above=flt(settings.get("reference_required_above")),
    )


def _is_required(requirement, customer, limit):
    if requirement == REQUIRED:
        return True
    if requirement == REQUIRED_FOR_COMPANIES:
        return customer.customer_type == "Company"
    if requirement == REQUIRED_ABOVE_LIMIT:
        threshold = get_document_settings().reference_required_above
        return bool(threshold) and flt(limit) > threshold
    return False


def _normalize_pin(value):
    from crystal_alluminium_works.customer_handler import normalize_kra_pin

    return normalize_kra_pin(value)


def _checklist(customer_doc, limit=None):
    """The checklist rows for a customer, each with its current document (if any)."""
    docs = {
        row.document_type: row
        for row in frappe.get_all(
            "CAW Customer Document",
            filters={"customer": customer_doc.name},
            fields=["name", "document_type", "file", "status", "expiry_date", "pin_on_document", "notes",
                    "rejection_reason", "uploaded_by", "uploaded_on", "checked_by", "checked_on",
                    "approved_by", "approved_on", "original_received", "original_received_on",
                    "original_received_by"],
        )
    }
    limit = customer_doc.get("custom_requested_limit") if limit is None else limit
    rows = []
    for document_type, requirement, note in DOCUMENT_CHECKLIST:
        rows.append(frappe._dict(
            document_type=document_type,
            requirement=requirement,
            note=note,
            required=_is_required(requirement, customer_doc, limit),
            document=docs.get(document_type),
        ))
    return rows


def missing_documents(customer_doc, limit=None):
    """Required documents not yet uploaded and checked by Accounts."""
    return [
        row.document_type
        for row in _checklist(customer_doc, limit)
        if row.required and not (row.document and row.document.status in (DOC_CHECKED, DOC_APPROVED))
    ]


def documents_collected(customer_doc, limit=None):
    """Sales has finished step 1: every required document is uploaded (and not rejected). Only
    then is the customer's paperwork Accounts' to approve."""
    return all(
        row.document and row.document.status != DOC_REJECTED
        for row in _checklist(customer_doc, limit)
        if row.required
    )


def _announce():
    """Tell open Account Approvals pages and sidebars to reload, so the stages follow the work as
    it happens."""
    frappe.publish_realtime("caw_approvals_changed", {}, after_commit=True)


def collecting_names():
    """Invoice Customers with no credit yet who have uploaded at least one document but not all the
    required ones: Sales is still collecting, whether or not an application was formally opened."""
    uploaded = set(frappe.get_all("CAW Customer Document", pluck="customer"))
    names = []
    for name in uploaded:
        doc = frappe.get_doc("Customer", name)
        if (
            doc.custom_customer_billing_type == "Invoice Customer"
            and doc.custom_account_status == STATUS_ACTIVE
            and (doc.custom_account_term or PAYMENT_MUST_CLEAR) == PAYMENT_MUST_CLEAR
            and not flt(doc.custom_account_limit)
            and missing_documents(doc)
        ):
            names.append(name)
    return names


def awaiting_admin(customer_doc):
    """An Invoice Customer with no credit whose required documents are all checked, but whose
    application was never formally opened: the paperwork is done, so it is the Admin's to decide."""
    return (
        customer_doc.custom_customer_billing_type == "Invoice Customer"
        and customer_doc.custom_account_status == STATUS_ACTIVE
        and (customer_doc.custom_account_term or PAYMENT_MUST_CLEAR) == PAYMENT_MUST_CLEAR
        and not flt(customer_doc.custom_account_limit)
        and not missing_documents(customer_doc)
    )


def _awaiting_admin_names():
    return [
        name for name in frappe.get_all(
            "Customer",
            filters={"custom_customer_billing_type": "Invoice Customer", "custom_account_status": STATUS_ACTIVE},
            pluck="name",
        )
        if awaiting_admin(frappe.get_doc("Customer", name))
    ]


# ---------------------------------------------------------------------------------------------
# Whitelisted


@frappe.whitelist()
def get_customer_documents(customer):
    frappe.has_permission("Customer", "read", customer, throw=True)
    doc = frappe.get_doc("Customer", customer)
    checklist = _checklist(doc)
    missing = missing_documents(doc)
    due_on = doc.get("custom_documents_due_on")
    return {
        "billing_type": doc.custom_customer_billing_type,
        "status": doc.custom_account_status,
        "pending": doc.custom_account_status == STATUS_PENDING_DOCUMENTS,
        "due_on": due_on,
        "overdue": bool(due_on) and doc.custom_account_status == STATUS_PENDING_DOCUMENTS and getdate(due_on) < getdate(nowdate()) and bool(missing),
        "requested_term": doc.get("custom_requested_term"),
        "requested_limit": doc.get("custom_requested_limit"),
        "started_by": doc.get("custom_application_started_by"),
        "checklist": checklist,
        "missing": missing,
        "complete": not missing,
        "can_upload": bool(frappe.has_permission("Customer", "write", customer)),
        "can_check": _has_accounts_role(),
        "can_approve": ADMIN_ROLE in frappe.get_roles(),
        "terms": ACCOUNT_TERMS,
        "custom_term": CUSTOM_ON_ACCOUNT,
        "max_on_account_days": MAX_ON_ACCOUNT_DAYS,
        "deadline_days": get_document_settings().deadline_days,
    }


@frappe.whitelist(methods=["POST"])
def start_credit_application(customer, requested_term=None, requested_limit=0):
    """Open a credit application: the account trades on Payment must clear while the documents
    are collected, due within the deadline set in CAW Credit Settings."""
    frappe.has_permission("Customer", "write", customer, throw=True)
    doc = frappe.get_doc("Customer", customer)
    if doc.custom_customer_billing_type != "Invoice Customer":
        frappe.throw("Only an Invoice Customer can apply for credit. Convert the customer first.")
    if doc.custom_account_status == STATUS_PENDING_DOCUMENTS:
        frappe.throw("A credit application is already open for this customer.")
    if requested_term:
        assert_valid_term(requested_term)
    missing = missing_documents(doc)
    if missing:
        frappe.throw("Upload the required documents and have Accounts check them before applying:<br>• " + "<br>• ".join(missing))
    due_on = add_days(nowdate(), get_document_settings().deadline_days)
    doc.custom_account_status = STATUS_PENDING_DOCUMENTS
    doc.custom_account_term = PAYMENT_MUST_CLEAR
    doc.custom_documents_due_on = due_on
    doc.custom_requested_term = requested_term or None
    doc.custom_requested_limit = flt(requested_limit)
    doc.custom_application_started_by = frappe.session.user
    doc.flags.allow_account_change = True
    doc.flags.account_change_reason = (
        f"Credit application opened; documents due {frappe.utils.formatdate(due_on)}"
    )
    doc.save(ignore_permissions=True)
    return get_customer_documents(customer)


@frappe.whitelist(methods=["POST"])
def upload_customer_document(customer, document_type, file, expiry_date=None, pin_on_document=None, notes=None):
    frappe.has_permission("Customer", "write", customer, throw=True)
    if document_type not in DOCUMENT_TYPES:
        frappe.throw("Choose a document from the checklist.")
    if not file:
        frappe.throw("Attach the document.")
    if document_type == KRA_PIN_CERTIFICATE and not (pin_on_document or "").strip():
        frappe.throw("Enter the PIN printed on the certificate.")
    name = frappe.db.get_value("CAW Customer Document", {"customer": customer, "document_type": document_type})
    doc = frappe.get_doc("CAW Customer Document", name) if name else frappe.new_doc("CAW Customer Document")
    if doc.get("status") == DOC_APPROVED and not _has_accounts_role():
        frappe.throw("This document is already approved. Ask Accounts to replace it.")
    doc.update({
        "customer": customer,
        "document_type": document_type,
        "file": file,
        "expiry_date": expiry_date or None,
        "pin_on_document": _normalize_pin(pin_on_document) or None,
        "notes": (notes or "").strip(),
        # A new upload is reviewed afresh.
        "status": DOC_PENDING,
        "rejection_reason": None,
        "checked_by": None,
        "checked_on": None,
        "approved_by": None,
        "approved_on": None,
        "uploaded_by": frappe.session.user,
        "uploaded_on": frappe.utils.now_datetime(),
        "expiry_reminded_on": None,
    })
    doc.save(ignore_permissions=True)
    _announce()
    return doc.name


@frappe.whitelist(methods=["POST"])
def review_customer_document(name, approve, reason=None):
    """Accounts checks a document: accept it, or reject it with the reason Sales will see."""
    if not _has_accounts_role():
        frappe.throw("Only Accounts can check documents.", frappe.PermissionError)
    doc = frappe.get_doc("CAW Customer Document", name)
    if not documents_collected(frappe.get_doc("Customer", doc.customer)):
        frappe.throw("Sales has not yet collected all the required documents for this customer.")
    if cint(approve):
        if doc.document_type == KRA_PIN_CERTIFICATE:
            account_pin = _normalize_pin(frappe.db.get_value("Customer", doc.customer, "tax_id"))
            if not account_pin or account_pin != _normalize_pin(doc.pin_on_document):
                frappe.throw(
                    f"The PIN on the certificate ({doc.pin_on_document or 'none'}) doesn't match the PIN on the "
                    f"account ({account_pin or 'none'}). Use Approve in the Customer Manager to fix the account's PIN, "
                    "correct the PIN on the certificate, or reject it."
                )
        doc.status = DOC_CHECKED
        doc.rejection_reason = None
    else:
        reason = (reason or "").strip()
        if not reason:
            frappe.throw("Give the reason for rejecting it; Sales will see it.")
        doc.status = DOC_REJECTED
        doc.rejection_reason = reason
    doc.checked_by = frappe.session.user
    doc.checked_on = frappe.utils.now_datetime()
    doc.save(ignore_permissions=True)
    _announce()
    return doc.status


@frappe.whitelist()
def check_certificate_pin(name):
    """Whether a KRA PIN certificate carries the same PIN as the account, so the Approve click can
    offer a way out of a mismatch instead of only an error."""
    if not _has_accounts_role():
        frappe.throw("Only Accounts can check documents.", frappe.PermissionError)
    doc = frappe.get_doc("CAW Customer Document", name)
    if doc.document_type != KRA_PIN_CERTIFICATE:
        return {"match": True}
    account_pin = _normalize_pin(frappe.db.get_value("Customer", doc.customer, "tax_id"))
    certificate_pin = _normalize_pin(doc.pin_on_document)
    return {
        "match": bool(account_pin) and account_pin == certificate_pin,
        "certificate_pin": certificate_pin,
        "account_pin": account_pin,
        "customer": doc.customer,
    }


@frappe.whitelist(methods=["POST"])
def resolve_pin_mismatch(name, resolution, pin=None, reason=None):
    """The three ways out of "the PIN on the certificate doesn't match the account":

    account      the certificate is right: put its PIN on the account (the usual duplicate-PIN
                 rule still applies), then accept the certificate
    certificate  the PIN was mistyped when the certificate was uploaded: correct it to `pin`
                 (read off the file), then accept the certificate if it now matches
    reject       the account's PIN is right and the certificate is the wrong one: reject it with
                 `reason`, which Sales will see
    """
    if not _has_accounts_role():
        frappe.throw("Only Accounts can check documents.", frappe.PermissionError)
    doc = frappe.get_doc("CAW Customer Document", name)
    if doc.document_type != KRA_PIN_CERTIFICATE:
        frappe.throw("This is only for the KRA PIN certificate.")

    if resolution == "reject":
        return review_customer_document(name, 0, reason)

    if resolution == "account":
        certificate_pin = _normalize_pin(doc.pin_on_document)
        if not certificate_pin:
            frappe.throw("The certificate has no PIN recorded. Correct it first.")
        customer = frappe.get_doc("Customer", doc.customer)
        before = _normalize_pin(customer.tax_id)
        customer.tax_id = certificate_pin
        # The Customer validate hook refuses a PIN another customer already has.
        customer.save(ignore_permissions=True)
        customer.add_comment(
            "Comment",
            f"KRA PIN changed from {before or 'none'} to {certificate_pin} by {frappe.session.user} "
            f"while checking KRA PIN certificate {doc.name}.",
        )
    elif resolution == "certificate":
        new_pin = _normalize_pin(pin)
        if not new_pin:
            frappe.throw("Enter the PIN printed on the certificate.")
        doc.pin_on_document = new_pin
        doc.save(ignore_permissions=True)
    else:
        frappe.throw("Choose how to resolve it.")

    # Same check as any approval, so a corrected PIN that still doesn't match is refused.
    return review_customer_document(name, 1)


@frappe.whitelist(methods=["POST"])
def set_original_received(name, received):
    doc = frappe.get_doc("CAW Customer Document", name)
    frappe.has_permission("Customer", "write", doc.customer, throw=True)
    received = cint(received)
    doc.original_received = received
    doc.original_received_on = nowdate() if received else None
    doc.original_received_by = frappe.session.user if received else None
    doc.save(ignore_permissions=True)
    return received


@frappe.whitelist(methods=["POST"])
def approve_credit_account(customer, term, limit, reason=None):
    """Admin's final approval: the documents are complete and checked, so the account opens on the
    agreed term and limit."""
    if ADMIN_ROLE not in frappe.get_roles():
        frappe.throw("Only an Admin (System Manager) can approve a credit account.", frappe.PermissionError)
    assert_valid_term(term)
    doc = frappe.get_doc("Customer", customer)
    if doc.custom_account_status != STATUS_PENDING_DOCUMENTS and not awaiting_admin(doc):
        frappe.throw("This customer has no open credit application.")
    missing = missing_documents(doc, limit=limit)
    if missing:
        frappe.throw("These documents still need to be uploaded and checked by Accounts:<br>• " + "<br>• ".join(missing))

    now = frappe.utils.now_datetime()
    for row in frappe.get_all("CAW Customer Document", filters={"customer": customer, "status": DOC_CHECKED}, pluck="name"):
        frappe.db.set_value("CAW Customer Document", row, {"status": DOC_APPROVED, "approved_by": frappe.session.user, "approved_on": now})

    doc.custom_account_term = term
    doc.custom_account_limit = flt(limit)
    doc.custom_account_status = STATUS_ACTIVE
    doc.flags.allow_account_change = True
    doc.flags.account_change_reason = (reason or "").strip() or "Credit account approved; documents complete"
    doc.save(ignore_permissions=True)
    _announce()
    return get_customer_documents(customer)


@frappe.whitelist()
def get_awaiting_approval_count():
    """For the sidebar badge: customers needing a decision from Accounts or an Admin — an application
    whose documents are all checked, documents waiting to be checked, or a one-time override request.
    Zero for anyone who can't act on them."""
    if not _has_accounts_role():
        return 0
    customers = {
        name for name in set(frappe.get_all("CAW Customer Document", filters={"status": DOC_PENDING}, pluck="customer"))
        if documents_collected(frappe.get_doc("Customer", name))
    }
    customers |= set(frappe.get_all("CAW Credit Approval", filters={"status": "Pending"}, pluck="customer"))
    for name in frappe.get_all("Customer", filters={"custom_account_status": STATUS_PENDING_DOCUMENTS}, pluck="name"):
        if not missing_documents(frappe.get_doc("Customer", name)):
            customers.add(name)
    customers |= set(_awaiting_admin_names())
    return len(customers)


def _application_card(doc, is_admin):
    """One open credit application, with what an Admin needs to decide it: the request, where the
    documents stand, and what the customer already owes and has bought."""
    from crystal_alluminium_works.credit_control import get_account_summary

    checklist = _checklist(doc)
    missing = missing_documents(doc)
    today = getdate(nowdate())
    due_on = doc.get("custom_documents_due_on")

    documents, with_accounts, with_sales = [], 0, 0
    pin_ok = None
    for row in checklist:
        d = row.document
        if not row.required and not d:
            continue
        state = d.status if d else "Not uploaded"
        if row.required and state == DOC_PENDING:
            with_accounts += 1
        elif row.required and state in ("Not uploaded", DOC_REJECTED):
            with_sales += 1
        if row.document_type == KRA_PIN_CERTIFICATE and d:
            pin_ok = bool(d.pin_on_document) and _normalize_pin(d.pin_on_document) == _normalize_pin(doc.tax_id)
        documents.append({
            "document_type": row.document_type, "required": bool(row.required), "status": state,
            "file": d.file if d else None, "expiry_date": d.expiry_date if d else None,
            "pin_on_document": d.pin_on_document if d else None,
            "checked_by": d.checked_by if d else None, "checked_on": d.checked_on if d else None,
            "rejection_reason": d.rejection_reason if d else None,
            "original_received": bool(d and d.original_received),
        })

    if not missing:
        stage = "ready"
    elif with_accounts:
        stage = "accounts"
    else:
        stage = "sales"

    try:
        summary = get_account_summary(doc.name)
    except Exception:
        summary = {}
    billed = frappe.db.sql(
        "select coalesce(sum(grand_total), 0), count(*) from `tabSales Invoice` where customer=%s and docstatus=1",
        doc.name,
    )[0]
    return {
        "customer": doc.name,
        "customer_name": doc.customer_name,
        "tax_id": doc.tax_id,
        "entity_type": doc.customer_type,
        "introduced_by": doc.get("custom_introduced_by"),
        "started_by": doc.get("custom_application_started_by"),
        "customer_since": doc.creation,
        "due_on": due_on,
        "late": bool(due_on) and getdate(due_on) < today and bool(missing),
        "requested_term": doc.get("custom_requested_term"),
        "requested_limit": flt(doc.get("custom_requested_limit")),
        "stage": stage,
        "missing": missing,
        "required_total": len([r for r in checklist if r.required]),
        "pin_ok": pin_ok,
        "documents": documents,
        "outstanding": flt(summary.get("used")),
        "overdue": flt(summary.get("overdue")),
        "billed_total": flt(billed[0]),
        "billed_count": cint(billed[1]),
    }


APPROVALS_PAGE_LENGTH = 30
APPROVAL_TABS = ("sales", "docs", "ready")


def _approval_stage(doc):
    """Where an open application sits, without building its card (no account summary, no invoice
    totals): "sales" (Sales still collecting), "accounts" (every document uploaded, Accounts has
    some to check) or "ready" (all checked, an Admin decides). Same rules as _application_card."""
    missing = missing_documents(doc)
    if not missing:
        return "ready", False
    with_accounts = False
    for row in _checklist(doc):
        d = row.document
        if row.required and d and d.status == DOC_PENDING:
            with_accounts = True
            break
    due_on = doc.get("custom_documents_due_on")
    late = bool(due_on) and getdate(due_on) < getdate(nowdate())
    return ("accounts" if with_accounts else "sales"), late


def _approval_buckets():
    """Names of the open applications by tab, in display order, plus how many Sales ones are late.
    The three tab counts come from here; only the rows on screen are built into cards."""
    names = frappe.get_all(
        "Customer", filters={"custom_account_status": STATUS_PENDING_DOCUMENTS},
        pluck="name", order_by="custom_documents_due_on asc",
    ) + _awaiting_admin_names() + collecting_names()
    buckets = {"sales": [], "ready": []}
    late = 0
    for name in names:
        stage, is_late = _approval_stage(frappe.get_doc("Customer", name))
        if stage == "ready":
            buckets["ready"].append(name)
        else:
            # "accounts" applications are still listed with Sales in the Step 1 view (the Step 2
            # view is the document queue), exactly as the page always grouped them.
            buckets["sales"].append(name)
            late += 1 if is_late else 0
    return buckets, late


@frappe.whitelist()
def get_approvals_overview(tab=None, page=1, page_length=APPROVALS_PAGE_LENGTH):
    """Everything the Account Approvals page shows: the open credit applications by stage (with
    Sales, with Accounts, waiting for an Admin), the documents Accounts has to check, and how many
    one-time overrides are waiting.

    The page lazy-loads one tab at a time: pass `tab` ("sales", "docs", "ready" or "auto" for the
    first step with work waiting) and get the three tab counts plus one page of that tab's rows,
    30 by default. Cards and document rows are built for that page only. Without `tab` everything
    comes back at once (the old shape)."""
    if not _has_accounts_role():
        frappe.throw("Only Accounts can see account approvals.", frappe.PermissionError)
    is_admin = ADMIN_ROLE in frappe.get_roles()
    common = {
        "is_admin": is_admin,
        "overrides_pending": frappe.db.count("CAW Credit Approval", {"status": "Pending"}),
        "terms": ACCOUNT_TERMS,
        "custom_term": CUSTOM_ON_ACCOUNT,
        "max_on_account_days": MAX_ON_ACCOUNT_DAYS,
    }

    if tab:
        page = max(cint(page) or 1, 1)
        page_length = min(max(cint(page_length) or APPROVALS_PAGE_LENGTH, 1), 100)
        buckets, late = _approval_buckets()
        documents = [row for row in _pending_documents()]
        counts = {"sales": len(buckets["sales"]), "docs": len(documents), "ready": len(buckets["ready"]), "late": late}
        if tab not in APPROVAL_TABS:
            tab = next((t for t in ("ready", "docs", "sales") if counts[t]), "ready")
        start = (page - 1) * page_length
        if tab == "docs":
            rows = documents[start:start + page_length]
            for row in rows:
                account_pin = frappe.db.get_value("Customer", row["customer"], "tax_id")
                row["account_pin"] = account_pin
                row["pin_match"] = (
                    None if row["document_type"] != KRA_PIN_CERTIFICATE
                    else bool(row.get("pin_on_document")) and _normalize_pin(row["pin_on_document"]) == _normalize_pin(account_pin)
                )
            total = len(documents)
        else:
            names = buckets[tab][start:start + page_length]
            rows = [_application_card(frappe.get_doc("Customer", name), is_admin) for name in names]
            total = len(buckets[tab])
        return dict(common, tab=tab, counts=counts, rows=rows, page=page, page_length=page_length,
                    total_count=total, has_next=start + len(rows) < total)

    applications = [
        _application_card(frappe.get_doc("Customer", name), is_admin)
        for name in frappe.get_all(
            "Customer", filters={"custom_account_status": STATUS_PENDING_DOCUMENTS},
            pluck="name", order_by="custom_documents_due_on asc",
        )
    ] + [
        _application_card(frappe.get_doc("Customer", name), is_admin)
        for name in _awaiting_admin_names() + collecting_names()
    ]
    documents = _pending_documents()
    for row in documents:
        account_pin = frappe.db.get_value("Customer", row["customer"], "tax_id")
        row["account_pin"] = account_pin
        row["pin_match"] = (
            None if row["document_type"] != KRA_PIN_CERTIFICATE
            else bool(row.get("pin_on_document")) and _normalize_pin(row["pin_on_document"]) == _normalize_pin(account_pin)
        )
    return dict(common, applications=applications, documents=documents)


def _pending_documents():
    """Uploaded documents waiting for Accounts, for customers whose required set Sales has fully
    collected (step 2 opens only then), oldest upload first."""
    return get_document_queue()["documents"]


@frappe.whitelist(methods=["POST"])
def decline_credit_application(customer, reason):
    """Admin turns an application down: the account goes back to a plain Active account on Payment
    must clear. The documents stay on file and Sales can apply again."""
    if ADMIN_ROLE not in frappe.get_roles():
        frappe.throw("Only an Admin (System Manager) can decline a credit application.", frappe.PermissionError)
    reason = (reason or "").strip()
    if not reason:
        frappe.throw("Give a reason for declining the application.")
    doc = frappe.get_doc("Customer", customer)
    if doc.custom_account_status != STATUS_PENDING_DOCUMENTS and not awaiting_admin(doc):
        frappe.throw("This customer has no open credit application.")
    doc.custom_account_status = STATUS_ACTIVE
    doc.custom_account_term = PAYMENT_MUST_CLEAR
    doc.custom_documents_due_on = None
    doc.custom_requested_term = None
    doc.custom_requested_limit = 0
    doc.flags.allow_account_change = True
    doc.flags.account_change_reason = f"Credit application declined: {reason}"
    doc.save(ignore_permissions=True)
    doc.add_comment("Comment", f"Credit application declined by {frappe.session.user}: {reason}")
    _announce()
    return True


@frappe.whitelist()
def get_document_queue():
    """For the Account Approvals page: documents waiting for Accounts, and applications whose
    documents are complete and waiting for an Admin."""
    if not _has_accounts_role():
        frappe.throw("Only Accounts can see the document queue.", frappe.PermissionError)
    documents = frappe.get_all(
        "CAW Customer Document",
        filters={"status": DOC_PENDING},
        fields=["name", "customer", "customer_name", "document_type", "file", "uploaded_by", "uploaded_on",
                "expiry_date", "pin_on_document"],
        order_by="uploaded_on asc",
    )
    # Step 2 opens for a customer only once Sales has collected every required document.
    collected = {}
    documents = [
        row for row in documents
        if collected.setdefault(row.customer, documents_collected(frappe.get_doc("Customer", row.customer)))
    ]
    applications = []
    today = getdate(nowdate())
    for customer in frappe.get_all(
        "Customer",
        filters={"custom_account_status": STATUS_PENDING_DOCUMENTS},
        fields=["name"],
        order_by="custom_documents_due_on asc",
    ):
        doc = frappe.get_doc("Customer", customer.name)
        missing = missing_documents(doc)
        applications.append({
            "customer": doc.name,
            "customer_name": doc.customer_name,
            "due_on": doc.get("custom_documents_due_on"),
            "late": bool(doc.get("custom_documents_due_on")) and getdate(doc.custom_documents_due_on) < today and bool(missing),
            "requested_term": doc.get("custom_requested_term"),
            "requested_limit": doc.get("custom_requested_limit"),
            "missing": missing,
            "complete": not missing,
        })
    return {"documents": documents, "applications": applications, "is_admin": ADMIN_ROLE in frappe.get_roles()}


# ---------------------------------------------------------------------------------------------
# Scheduler (hooks.py → daily)


def _accounts_managers():
    return [
        row[0]
        for row in frappe.db.sql(
            """SELECT DISTINCT hr.parent FROM `tabHas Role` hr JOIN `tabUser` u ON u.name = hr.parent
               WHERE hr.role = 'Accounts Manager' AND hr.parenttype = 'User' AND u.enabled = 1
                 AND u.name != 'Guest'"""
        )
    ]


def _notify(users, subject, html, link):
    for user in set(filter(None, users)):
        frappe.get_doc({
            "doctype": "Notification Log",
            "for_user": user,
            "type": "Alert",
            "subject": subject,
            "email_content": html,
            "link": link,
        }).insert(ignore_permissions=True)


def send_document_reminders():
    """Daily: applications past their document deadline (to Accounts and whoever opened them), and
    documents about to expire (to Accounts)."""
    today = getdate(nowdate())
    accounts = _accounts_managers()

    for customer in frappe.get_all(
        "Customer",
        filters={"custom_account_status": STATUS_PENDING_DOCUMENTS, "custom_documents_due_on": ["<", today]},
        pluck="name",
    ):
        doc = frappe.get_doc("Customer", customer)
        missing = missing_documents(doc)
        if not missing:
            continue
        items = "".join(f"<li>{frappe.utils.escape_html(m)}</li>" for m in missing)
        _notify(
            accounts + [doc.get("custom_application_started_by")],
            f"{doc.customer_name}: credit documents overdue since {frappe.utils.formatdate(doc.custom_documents_due_on)}",
            f"<p>Still missing or not yet checked:</p><ul>{items}</ul><p>The account stays on Payment must clear.</p>",
            f"/desk/customer-manager/{doc.name}",
        )

    for row in frappe.get_all(
        "CAW Customer Document",
        filters={"expiry_date": ["is", "set"], "status": ["in", [DOC_CHECKED, DOC_APPROVED]]},
        fields=["name", "customer", "customer_name", "document_type", "expiry_date", "expiry_reminded_on"],
    ):
        days_left = date_diff(row.expiry_date, today)
        if days_left not in EXPIRY_REMINDER_DAYS or (row.expiry_reminded_on and getdate(row.expiry_reminded_on) == today):
            continue
        when = "today" if days_left == 0 else f"in {days_left} days"
        _notify(
            accounts,
            f"{row.customer_name}: {row.document_type} expires {when}",
            f"<p>{frappe.utils.escape_html(row.document_type)} for {frappe.utils.escape_html(row.customer_name)} "
            f"expires on {frappe.utils.formatdate(row.expiry_date)}. Ask the customer for the renewed one.</p>",
            f"/desk/customer-manager/{row.customer}",
        )
        frappe.db.set_value("CAW Customer Document", row.name, "expiry_reminded_on", today, update_modified=False)
