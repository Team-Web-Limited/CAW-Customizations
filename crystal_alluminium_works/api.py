import frappe
import json
import os
import re
from frappe.model.rename_doc import rename_doc
from frappe.utils import cint, flt
from erpnext.accounts.party import get_party_account
from crystal_alluminium_works.pricing_engine import (
    CEILING_BOARD_ITEM_CODES,
    CEILING_COMPONENTS,
    DEFAULT_GLASS_HOLE_TYPE,
    DEFAULT_GLASS_NOTCH_TYPE,
    DEFAULT_GLASS_POLISH_TYPE,
    GLASS_HOLE_RATE_TYPES,
    GLASS_NOTCH_RATE_TYPES,
    GLASS_POLISH_RATE_TYPES,
    GLASS_SERVICE_ITEM_DEFS,
    ensure_glass_service_items,
    ensure_ceiling_component_items,
    get_glass_service_rate,
    get_ceiling_whole_piece_qty,
    get_item_rate,
)
from crystal_alluminium_works.create_custom_fields import GLASS_SALE_MODE_OPTIONS, ITEM_GLASS_TYPE_OPTIONS
from crystal_alluminium_works.setup_glass_sheet_config import run_setup as setup_glass_sheet_config
from crystal_alluminium_works.setup_ceiling_config import create_doctype as setup_ceiling_configuration_doctype

GLASS_TYPE_OPTIONS = ["Ordinary", "Laminated", "Ready Laminated", "Toughened"]
ALUMINIUM_PRODUCT_CODE = "A01"
GLASS_CATEGORY_TO_TYPE = {
    "Ordinary Glass": "Ordinary",
    "Laminated Glass": "Laminated",
    "Ready Laminated Glass": "Ready Laminated",
    "Toughened Glass": "Toughened",
}
GLASS_TYPE_TO_PRODUCT_CODE = {
    "Ordinary": "OG",
    "Laminated": "LG",
    "Ready Laminated": "RLG",
    "Toughened": "TG",
}
CATEGORY_PRODUCT_CODES = {
    "Fittings": "F01",
    "Ceiling": "C01",
    "Rubber": "R01",
    "Silicone": "S01",
}
PRICE_TYPE_TO_PRICE_LIST = {
    "retail": "Retail",
    "wholesale": "Wholesale",
    "special": "Special",
}
ALUMINIUM_BUILDER_PRICE_LIST_MAP = {
    "Normal Price": "Retail",
    "Mill Finished Price": "Wholesale",
    "Special Price": "Special",
    "Retail": "Retail",
    "Wholesale": "Wholesale",
    "Special": "Special",
}
STANDARD_GLASS_INTERVAL_SET = "Standard Glass"
TOUGHENED_GLASS_INTERVAL_SET = "Toughened Glass"
VAT_RATE = 0.16
# Real tax template applied to every Sales Invoice created going forward (see
# _apply_vat_template). Item rates are ex-VAT, so this grosses grand_total up to what
# the Job Card and Payments already track, and books the 16% to VAT - CA instead of
# leaving it as the purely visual print-format markup older invoices rely on.
SALES_VAT_TEMPLATE = "Kenya Tax - CAW"
ALUMINIUM_PRICE_FACTOR = 1.07
SHARED_GLASS_SHEET_CONFIG_TYPE = "Ordinary"
# Permanent, non-editable glass sheet size: 1 x 1 = 1 SFT. Used as a fixed unit
# reference (e.g. for per-SFT pricing paths) and must always exist for every
# glass type, regardless of what the user edits in the Glass Sheet Sizes modal.
FIXED_GLASS_SHEET_SIZE = "1 x 1"
FIXED_GLASS_SHEET_SFT = 1
JOB_CARD_CURRENCY_PRECISION = 2

# A Job Card's payment_option holds the actual Mode of Payment the customer paid by, so the
# deposit account is derivable from Mode of Payment Account (no separate field). It is not
# restricted by customer type: whichever method was captured when the payment was recorded is
# what the Job Card shows. Billing Type (not the payment method) decides cash vs invoice, and
# create_job_card_from_quotation rejects a payment mode that contradicts it.
JOB_CARD_PAYMENT_OPTIONS = ["Cash", "Paybill", "Cheque", "PESALINK", "Bank Transfer i.e RTGS, TT"]

# record_customer_payment only demands a Reference for these — Mpesa (Paybill), PESALINK,
# Cash etc. don't leave/need a paper reference. Mirrored in caw_payment_dialog.js.
REFERENCE_REQUIRED_PAYMENT_METHODS = ["Bank Transfer i.e RTGS, TT", "Cheque"]

# How long after a payment was KEYED IN (Payments.creation, not the user-entered posting date)
# it stays correctable — see correct_payment. Short on purpose: a correction rewrites the
# ledger, so it is for fixing a fresh mis-keying at the counter, not for reopening old books.
# System Manager is exempt as a break-glass path. Mirrored in caw_payment_dialog.js.
PAYMENT_CORRECTION_WINDOW_HOURS = 24

# Who may correct a payment at all. Sales User is included deliberately: the cashier who
# mis-keyed the figure is the one who notices, and every real safety constraint is enforced by
# get_payment_correction_eligibility rather than by withholding the button. Note Sales User has
# neither `delete` on Payments nor `cancel` on Payment Entry, which is exactly why the whole
# flow runs server-side under ignore_permissions.
PAYMENT_CORRECTION_ROLES = {"Sales User", "Accounts Manager", "System Manager"}


def _mark_quotation_as_converted(quotation_name):
    if quotation_name and frappe.db.exists("Quotation", quotation_name):
        frappe.db.set_value("Quotation", quotation_name, "status", "Converted", update_modified=False)


def backfill_converted_quotation_statuses():
    quotation_names = frappe.get_all(
        "CAW Job Card",
        filters={"quotation": ["is", "set"]},
        pluck="quotation",
        limit_page_length=0,
    )

    if not quotation_names:
        return 0

    quotation_names = list(dict.fromkeys(filter(None, quotation_names)))
    updated = 0

    for quotation_name in quotation_names:
        status, docstatus = frappe.db.get_value("Quotation", quotation_name, ["status", "docstatus"]) or (None, None)
        if docstatus != 1 or status != "Open":
            continue

        _mark_quotation_as_converted(quotation_name)
        updated += 1

    return updated


def _round_job_card_amount(value):
    return frappe.utils.flt(value or 0, JOB_CARD_CURRENCY_PRECISION)


# Customers pay quotations to the whole shilling — 33,900 against 33,900.49 — so a shortfall
# of cents alone settles the Job Card rather than leaving it Partial forever. Strictly below
# one shilling: KES 1.00 short still owes. Nothing is booked for the cents here; the Sales
# Invoice already debits the customer its ERPNext Rounded Total (the difference posting to the
# company's Round Off account), and its item/VAT lines — what eTIMS reports — are untouched.
PAYMENT_SETTLEMENT_TOLERANCE = 1


def _settled_balance(balance):
    """A job card balance with a sub-shilling remainder treated as settled (0)."""
    balance = _round_job_card_amount(max(flt(balance), 0))
    return 0.0 if balance < PAYMENT_SETTLEMENT_TOLERANCE else balance


def _job_card_balance(quotation_amount, paid):
    return _settled_balance(_round_job_card_amount(quotation_amount) - _round_job_card_amount(paid))


def _is_job_card_settled(quotation_amount, paid):
    return _round_job_card_amount(quotation_amount) > 0 and _job_card_balance(quotation_amount, paid) == 0


def _job_card_payment_status(quotation_amount, paid):
    """Where one job card stands against its own quotation total: nothing received yet
    (Pending), something but not all of it (Partial), or fully settled (Paid). Shown per
    allocation row in the Create Payment modal so the user can see, before allocating,
    which job cards have already been part-paid."""
    quotation_amount = _round_job_card_amount(quotation_amount)
    paid = _round_job_card_amount(paid)
    if _is_job_card_settled(quotation_amount, paid):
        return "Paid"
    if paid > 0.0001:
        return "Partial"
    return "Pending"


def _get_job_card_outstanding_balance(job_card, quotation_amount):
    quotation_amount = _round_job_card_amount(quotation_amount)
    if not job_card or job_card.get("__islocal"):
        return quotation_amount

    balance_amount = _round_job_card_amount(
        job_card.balance_amount if job_card.balance_amount is not None else quotation_amount
    )
    payment_amount = _round_job_card_amount(job_card.payment_amount)

    if balance_amount <= 0 and payment_amount < quotation_amount:
        return _round_job_card_amount(quotation_amount - payment_amount)

    return balance_amount


def _get_quotation_display_total(quotation_doc):
    subtotal = _round_job_card_amount(getattr(quotation_doc, "grand_total", 0) or 0)
    explicit_tax = _round_job_card_amount(getattr(quotation_doc, "total_taxes_and_charges", 0) or 0)
    tax_amount = explicit_tax or (subtotal * VAT_RATE)
    return _round_job_card_amount(subtotal + tax_amount)


def _resolve_quotation_chain(quotation_name):
    """Return every Quotation revision name in the amended_from chain, root first.

    Frappe names amendments <original>-1, -2 ... and links each new draft to the
    cancelled doc it came from via amended_from. The Job Card keeps its original name
    but its `quotation` link re-points to the latest revision, so any lookup that used
    to filter on a single quotation name must instead consider the whole chain."""
    if not quotation_name or not frappe.db.exists("Quotation", quotation_name):
        return []

    # Walk up to the root (oldest revision).
    root = quotation_name
    seen = {root}
    while True:
        parent = frappe.db.get_value("Quotation", root, "amended_from")
        if parent and parent not in seen and frappe.db.exists("Quotation", parent):
            seen.add(parent)
            root = parent
        else:
            break

    # Walk down collecting successors (amendments are linear: one per cancelled doc).
    chain = [root]
    cursor = root
    while True:
        successor = frappe.db.get_value("Quotation", {"amended_from": cursor}, "name")
        if not successor or successor in chain:
            break
        chain.append(successor)
        cursor = successor
    return chain


def _earliest_quotation_creation(chain):
    """Creation timestamp of the oldest revision in a quotation's amendment chain."""
    creations = [frappe.db.get_value("Quotation", name, "creation") for name in chain]
    creations = [creation for creation in creations if creation]
    return min(creations) if creations else None


def _resolve_job_card_for_quotation(quotation_name):
    """Find the single owning, still-live Job Card across a quotation's amendment chain.

    Job Cards keep a link to their Quotation (and were once named after it, JOB-CARD-<quotation>),
    so a quotation number reissued after the original was deleted would otherwise
    inherit the deleted quotation's Job Card — along with its amounts and payment history. A
    Job Card created before the quotation cannot document it, so it is ignored here rather
    than silently adopted.

    A Cancelled Job Card is excluded too: cancelling it without a refund (see cancel_job_card)
    is meant to undo the whole commitment, cancelling the Quotation back to an editable Draft
    right along with it (see confirm_and_cancel_job_card on the client) — so the next Job Card
    created against that Quotation's next submission must be a fresh one, not a resurrection of
    the dead one under the same number."""
    chain = _resolve_quotation_chain(quotation_name) or ([quotation_name] if quotation_name else [])
    if not chain:
        return None
    filters = {"quotation": ["in", chain], "status": ["!=", "Cancelled"]}
    earliest_created = _earliest_quotation_creation(chain)
    if earliest_created:
        filters["creation"] = [">=", earliest_created]
    return frappe.db.get_value(
        "CAW Job Card",
        filters,
        "name",
        order_by="creation asc",
    )


def _job_card_quotation_amendment_pending(job_card):
    """True while a quotation amendment is mid-flight: the newest revision in the chain
    is not an active (submitted) Quotation — i.e. the original was cancelled and either
    not yet amended, or the amendment draft hasn't been submitted."""
    chain = _resolve_quotation_chain(job_card.quotation if job_card else None)
    if not chain:
        return False
    return frappe.db.get_value("Quotation", chain[-1], "docstatus") != 1


def _is_release_reversed(invoice_name):
    """True when this cancelled invoice's release was undone (undo_partial_release): the goods
    never left, so there is nothing to amend. Guarded so the freeze check keeps working on a
    site that hasn't migrated the custom field yet."""
    if not invoice_name or not frappe.get_meta("Sales Invoice").has_field("custom_release_reversed"):
        return False
    return bool(frappe.db.get_value("Sales Invoice", invoice_name, "custom_release_reversed"))


def _job_card_invoices_awaiting_amendment(job_card):
    """This Job Card's cancelled Sales Invoices that have no active (submitted) replacement
    amendment yet. Invoices whose release was undone are a finished reversal, not a pending
    amendment, so they never count.

    Only this Job Card's own invoices count: a cancelled invoice left behind by an earlier,
    since-cancelled Job Card on the same quotation chain must not freeze its replacement."""
    if not job_card:
        return []
    chain = _resolve_quotation_chain(job_card.quotation) or [job_card.quotation]
    cancelled = frappe.get_all(
        "Sales Invoice",
        filters={"custom_source_quotation": ["in", chain], "docstatus": 2},
        or_filters=[
            ["custom_source_job_card", "=", job_card.name],
            ["custom_source_job_card", "is", "not set"],
        ],
        pluck="name",
    )
    pending = []
    for name in cancelled:
        if _is_release_reversed(name):
            continue
        successor = frappe.db.get_value(
            "Sales Invoice", {"amended_from": name}, ["name", "docstatus"], as_dict=True
        )
        if not successor or successor.docstatus != 1:
            pending.append(name)
    return pending


def _job_card_invoice_amendment_pending(job_card):
    """True while a job-card Sales Invoice has been cancelled and has no active
    (submitted) replacement amendment yet."""
    return bool(_job_card_invoices_awaiting_amendment(job_card))


def _job_card_frozen_reason(job_card):
    """Why this Job Card is frozen for money/release/edit actions, or None if it isn't.

    Split out of _assert_job_card_not_frozen so eligibility checks that need to *report*
    every blocking reason at once (get_payment_correction_eligibility) can collect this
    alongside their own, instead of aborting on the first throw."""
    if job_card.status == "Cancelled":
        return "This Job Card is cancelled. No further payments, invoices or releases can be recorded against it."
    if _job_card_quotation_amendment_pending(job_card):
        return (
            "This Job Card has a pending Quotation amendment. Submit or discard the amended "
            "Quotation before recording further payments, invoices or releases."
        )
    awaiting = _job_card_invoices_awaiting_amendment(job_card)
    if awaiting:
        invoices = ", ".join(awaiting)
        return (
            f"This Job Card has a cancelled Sales Invoice ({invoices}) awaiting amendment. If the "
            "goods were delivered, amend and submit the invoice. If the release was a mistake and "
            f"nothing left the yard, use Undo Release on {invoices} in the Sales Invoice Manager. "
            "Payments, invoices and releases are paused until then."
        )
    return None


def _assert_job_card_not_frozen(job_card):
    """Block money/release/edit actions while a quotation or invoice amendment is pending,
    or once the Job Card itself has been cancelled."""
    reason = _job_card_frozen_reason(job_card)
    if reason:
        frappe.throw(reason)


def _write_job_card_amendment_event(job_card, change_type, amount_paid=0, note=None):
    """Write a CAW Job Card History audit row for an amendment lifecycle event.

    The automatic history in CAWJobCard only logs positive payment deltas, so amendment
    events (which may carry a zero or negative amount) are written explicitly here."""
    if not frappe.db.exists("DocType", "CAW Job Card History"):
        return
    snapshot = {
        "quotation": job_card.quotation,
        "customer": job_card.customer,
        "customer_name": job_card.customer_name,
        "payment_mode": job_card.payment_mode,
        "payment_option": job_card.payment_option,
        "customer_pin": job_card.customer_pin,
        "phone_number": job_card.phone_number,
        "quotation_amount": job_card.quotation_amount,
        "payment_amount": job_card.payment_amount,
        "balance_amount": job_card.balance_amount,
        "status": job_card.status,
    }
    history = frappe.new_doc("CAW Job Card History")
    history.job_card = job_card.name
    history.changed_by = frappe.session.user
    history.change_type = change_type
    history.amount_paid = _round_job_card_amount(amount_paid)
    history.note = note
    history.snapshot_json = json.dumps(snapshot, default=str, indent=2)
    for fieldname, value in snapshot.items():
        history.set(fieldname, value)
    history.flags.ignore_permissions = True
    history.insert(ignore_permissions=True)


@frappe.whitelist()
def get_mode_of_payment_account_info(payment_method, company=None, payment_type=None):
    """The account a payment by this method lands in (see _mode_of_payment_deposit_account): a
    received cheque goes to Cheques in Hand, a cheque refund still comes off the bank."""
    if not payment_method or not frappe.db.exists("Mode of Payment", payment_method):
        return {}

    company = company or _get_default_company()
    mode_of_payment_type = frappe.db.get_value("Mode of Payment", payment_method, "type")

    default_account = None
    if company:
        default_account = frappe.db.get_value(
            "Mode of Payment Account",
            {"parent": payment_method, "company": company},
            "default_account",
        )

    from crystal_alluminium_works.cheque_register import get_cheques_in_hand_account, is_cheque_receipt

    if is_cheque_receipt(payment_method, payment_type == "Refund"):
        default_account = get_cheques_in_hand_account(company)
    account_type = frappe.db.get_value("Account", default_account, "account_type") if default_account else None

    return {
        "mode_of_payment_type": mode_of_payment_type,
        "default_account": default_account,
        "account_type": account_type,
    }


def _mode_of_payment_deposit_account(payment_method, is_refund=False):
    """The account a payment by `payment_method` lands in: its Mode of Payment Account — except a
    received cheque, which sits in Cheques in Hand until it clears (cheque_register.py).

    Deposit To is read-only in every payment form and only ever meant to be this, so the value
    a form sends is never trusted. Create Job Card looked it up again on every method change
    without discarding stale answers, and Cash payments posted to I & M or Paybill while the
    Job Card itself read Cash (1-8 Oct 2026)."""
    from crystal_alluminium_works.cheque_register import get_cheques_in_hand_account, is_cheque_receipt

    if is_cheque_receipt(payment_method, is_refund):
        return get_cheques_in_hand_account()
    return _mode_of_payment_account(payment_method)


def _mode_of_payment_account(payment_method):
    """The Mode of Payment Account itself — for a cheque, the bank it is paid into."""
    company = _get_default_company()
    account = company and frappe.db.get_value(
        "Mode of Payment Account", {"parent": payment_method, "company": company}, "default_account"
    )
    if not account:
        frappe.throw(
            f"No deposit account is configured for {payment_method}. "
            "Set one on its Mode of Payment Account for this company."
        )
    return account


def _force_invoice_paid_display(invoice):
    """Force a partial/full job-card invoice's paid/outstanding/status fields to read
    as fully settled, without creating a Payment Entry or POS payment row — so this
    has zero additional GL impact beyond the invoice's own submission entries. The
    Job Card, not this invoice, is the system's real record of what's been collected
    against the released items; this only keeps the invoice's own display fields from
    showing the released value as outstanding."""
    frappe.db.set_value(
        "Sales Invoice",
        invoice.name,
        {
            "paid_amount": invoice.grand_total,
            "outstanding_amount": 0,
            "status": "Paid",
        },
        update_modified=False,
    )


def _submit_and_settle_job_card_sales_invoice(invoice, job_card, preserve_payment=False, skip_payment_settlement=False):
    """Every payment against this Job Card — deposit at creation, top-up on edit, or via
    the Payments page — already posts its own real, submitted Payment Entry at the
    moment it's collected (see record_customer_payment / _post_customer_payment_entry).
    So this invoice must never embed a POS payment or post any GL beyond its own
    Sales/Debtors/VAT lines; doing so would double-book cash that already hit Cash/Bank
    at collection time. Every fresh job-card invoice, full or partial, is instead
    cosmetically forced to read as settled via _force_invoice_paid_display once
    submitted — a display-only field write with zero further GL impact. The Job Card,
    not this invoice, is this app's real record of what's been collected.

    preserve_payment=True is for amended invoices: whatever `payments` row (mode of
    payment + account) frappe.copy_doc carried over verbatim from the cancelled
    original — which, for an old pre-this-fix invoice, may be a real POS-embedded
    payment — is left untouched and simply resubmitted; it must NOT be re-derived from
    job_card.payment_option here, since that field is a coarse category (Cash/Paybill/
    Cheque/Bank) that can silently swap out the specific Mode of Payment actually used.

    skip_payment_settlement is accepted for call-site compatibility but no longer
    changes behaviour — every non-amendment path now force-displays paid regardless."""
    invoice.update_stock = 0
    invoice.set_posting_time = 1
    invoice.flags.ignore_permissions = True
    invoice.flags.ignore_mandatory = True

    if invoice.docstatus == 0:
        invoice.submit()
        if not preserve_payment:
            _force_invoice_paid_display(invoice)

    invoice.reload()
    return invoice


def _crystal_body_to_pdf(body, title, doctype="", name="", print_format="", pdf_options=None):
    """Wrap a rendered Crystal print body in the desk print view and render it with wkhtmltopdf.

    The print view's /assets/ stylesheets are inlined first — wkhtmltopdf can't fetch them —
    so Bootstrap's grid/utility classes used by the Crystal templates still apply.
    """
    from bs4 import BeautifulSoup
    from frappe.utils.jinja_globals import is_rtl
    from frappe.utils.pdf import get_pdf
    from frappe.www.printview import get_print_style

    html = frappe.get_template("www/printview.html").render(
        {
            "body": body,
            "print_style": get_print_style(),
            "comment": frappe.session.user,
            "title": title,
            "lang": frappe.local.lang,
            "layout_direction": "rtl" if is_rtl() else "ltr",
            "doctype": doctype,
            "name": name,
            "key": "",
            "print_format": print_format,
            "letterhead": "",
            "no_letterhead": 1,
            "pdf_generator": "wkhtmltopdf",
        }
    )

    soup = BeautifulSoup(html, "html5lib")
    for stylesheet in soup.find_all("link", rel=lambda rel: rel and "stylesheet" in rel):
        href = (stylesheet.get("href") or "").split("?", 1)[0]
        if not href.startswith("/assets/"):
            continue

        css_path = os.path.join(frappe.local.sites_path, href.lstrip("/"))
        if not os.path.exists(css_path):
            continue

        style = soup.new_tag("style")
        style.string = frappe.read_file(css_path)
        stylesheet.replace_with(style)

    return get_pdf(str(soup), options=pdf_options or {
        "load-error-handling": "ignore",
        "load-media-error-handling": "ignore",
        "zoom": "0.75",
    })


def _download_crystal_pdf(doctype, name, print_format_name, ref_label, terms, render_context=None, filename_suffix=""):
    from crystal_alluminium_works.create_print_format import (
        build_crystal_job_card_print_format_html,
        build_crystal_payment_receipt_print_format_html,
        build_crystal_print_format_html,
        embed_letterhead_image,
    )
    from crystal_alluminium_works.print_format_config import get_print_format_context
    from frappe.translate import print_language
    from frappe.utils import cstr, strip_html
    from frappe.www.printview import validate_print_permission

    doc = frappe.get_doc(doctype, name)
    validate_print_permission(doc)

    pdf_options = {
        "load-error-handling": "ignore",
        "load-media-error-handling": "ignore",
        "zoom": "0.75",
    }
    context = get_print_format_context(print_format_name)
    if print_format_name == "Crystal Job Card":
        template_html = build_crystal_job_card_print_format_html()
    elif print_format_name == "Crystal Payment Receipt":
        template_html = build_crystal_payment_receipt_print_format_html()
    else:
        template_html = build_crystal_print_format_html(
            ref_label=context.get("ref_label") or ref_label,
            terms=context.get("terms") or terms,
            payment_details=context.get("payment_details") or "",
        )

    # Embed the letterhead inline as a data URI. wkhtmltopdf cannot fetch the
    # /assets/ image URL during PDF generation (ContentNotFoundError), which left
    # the logo blank here even though the stored print formats already embed it.
    template_html = embed_letterhead_image(template_html)

    with print_language(doc.get("language") or frappe.local.lang):
        body = frappe.render_template(template_html, {"doc": doc, **(render_context or {})})
        pdf_file = _crystal_body_to_pdf(
            body, strip_html(cstr(doc.get_title() or doc.name)), doctype, name, print_format_name, pdf_options
        )

    frappe.local.response.filename = f"{name.replace(' ', '-').replace('/', '-')}{filename_suffix}.pdf"
    frappe.local.response.filecontent = pdf_file
    frappe.local.response.type = "pdf"


@frappe.whitelist()
def download_crystal_quotation_pdf(name):
    _download_crystal_pdf(
        "Quotation",
        name,
        "Crystal Quotation",
        "Quotation Reference",
        "",
    )


@frappe.whitelist()
def download_crystal_sales_invoice_pdf(name):
    # A return (is_return) is a credit note — it gets its own format instead of reading as an invoice.
    is_return = frappe.db.get_value("Sales Invoice", name, "is_return")
    _download_crystal_pdf(
        "Sales Invoice",
        name,
        "Crystal Credit Note" if is_return else "Crystal Sales Invoice",
        "Credit Note Number" if is_return else "Invoice Number",
        "",
    )


# Section groups shared with the Crystal Job Card print template and the
# job_card_detail page's Download picker. Long orders are downloaded one
# group at a time so the workshop gets shorter sheets per item type.
# Fittings, Rubber, Silicone and uncategorised items all go under Accessories.
JOB_CARD_PDF_SECTIONS = (
    "Glass",
    "Aluminium",
    "Accessories",
    "Ceiling",
)


@frappe.whitelist()
def download_crystal_job_card_pdf(name, section=None, item_code=None):
    """`item_code` narrows the Glass section to one glass item, for glass processed at a
    different site from the rest of the order."""
    if section and section not in JOB_CARD_PDF_SECTIONS:
        frappe.throw(frappe._("Unknown Job Card section: {0}").format(section))
    if item_code and section != "Glass":
        frappe.throw(frappe._("An item can only be picked within the Glass section."))

    suffix = f"-{section}-{item_code}" if item_code else (f"-{section}" if section else "")
    _download_crystal_pdf(
        "CAW Job Card",
        name,
        "Crystal Job Card",
        "Job Card No",
        "",
        render_context={"section_filter": section or "", "item_filter": item_code or ""},
        filename_suffix=suffix.replace(" ", "-").replace("/", "-"),
    )


def _dimension_value_only(value_mm, dimension_uom=None):
    """Same conversion as _mm_to_dimension_display, but returns a bare number
    (no unit suffix) for exports where the column header already says the unit
    and Excel should treat the cell as a number, not text."""
    value_mm = flt(value_mm or 0)
    if not value_mm:
        return "-"
    if _normalize_glass_dimension_uom(dimension_uom) == "inches":
        return flt(value_mm / 25.4, 2)
    return flt(value_mm, 0)


def _is_cut_size_glass(row):
    """Glass cut to the customer's measurements (sale mode Resized) — the only lines
    the workshop cut-list is for. Full Sheet / Sheet glass leaves the store uncut."""
    return (
        not row.get("custom_auto_generated")
        and (row.get("custom_product_category") or "") == "Glass"
        and (row.get("custom_glass_sale_mode") or "Resized") == "Resized"
    )


def _build_layout_rows(items):
    """Cut-list rows for the workshop floor: Code/Item/No/Width/Height/Pcs for each
    cut-size glass line (see _is_cut_size_glass) — aluminium, fittings, ceiling and
    sheet glass carry no cut measurements, so they are left out. Width/Height are
    exported as bare numbers (no "mm"/inch-mark suffix) so they read as plain glass
    sizes in the spreadsheet."""
    rows = [["Code", "Item", "No", "Width", "Height", "Pcs"]]
    for row in items:
        if not _is_cut_size_glass(row):
            continue

        rows.append([
            row.item_code or "",
            row.item_name or row.item_code or "",
            row.custom_numbering or "-",
            _dimension_value_only(row.custom_width_mm, row.get("custom_dimension_uom")),
            _dimension_value_only(row.custom_height_mm, row.get("custom_dimension_uom")),
            flt(row.qty or 0, 2),
        ])

    return rows


def _pdf_short_uom(value):
    """Same abbreviations as short_uom in the Crystal Job Card print template."""
    normalized = (value or "").strip().lower()
    return {
        "square foot": "sft",
        "square meter": "sqm",
        "meter": "len",
        "metre": "len",
        "len": "len",
        "running foot": "rft",
        "rft": "rft",
        "nos": "nos",
    }.get(normalized, value or "-")


def _pdf_dimension(value_mm, dimension_uom=None):
    """format_dimension from the Crystal Job Card print template: "495mm" or 19.49"."""
    value_mm = flt(value_mm or 0)
    if not value_mm:
        return "-"
    if (dimension_uom or "").lower() == "inches":
        return f'{flt(value_mm / 25.4, 2)}"'
    return f"{value_mm:.0f}mm"


def _build_job_card_layout_rows(items):
    """Mirror of the Job Card PDF's "Glass Items — Cut Size" table (create_print_format.py):
    same columns, same rows (every non-Sheet glass line), rows grouped by glass item in
    order of first appearance with a Subtotal per group when there is more than one, and a
    Total row. The xlsx omits the UOM column and unit suffixes (bare numbers) — a
    deliberate difference from the PDF."""
    rows = [
        row for row in items
        if not row.get("custom_auto_generated")
        and (row.get("custom_product_category") or "") == "Glass"
        and row.get("custom_glass_sale_mode") != "Sheet"
    ]

    codes = []
    for row in rows:
        if (row.item_code or "") not in codes:
            codes.append(row.item_code or "")
    show_subtotals = len(codes) > 1
    if show_subtotals:
        rows = [row for code in codes for row in rows if (row.item_code or "") == code]

    out = [[
        "Code", "Item", "No", "Width", "Height", "Pcs", "Qty",
        "Polish Sides (W/H)", "Holes", "Notches",
    ]]
    totals = {"pcs": 0, "qty": 0, "holes": 0, "notches": 0}
    group = dict(totals)

    for index, row in enumerate(rows):
        pieces = row.qty or 0
        if row.custom_glass_sale_mode == "Full Sheet":
            qty = row.qty or 0
            uom = "Nos"
        else:
            qty = (row.custom_area_sqft or 0) * (row.qty or 0)
            uom = row.uom or "Square Foot"

        width_sides = cint(row.custom_polish_width_sides or 0)
        height_sides = cint(row.custom_polish_height_sides or 0)
        if not width_sides and not height_sides and cint(row.custom_polishing or 0):
            width_sides = height_sides = 2
        polish_parts = []
        if width_sides > 0:
            polish_parts.append(f"{width_sides}W")
        if height_sides > 0:
            polish_parts.append(f"{height_sides}H")

        # custom_holes is per piece; the layout shows (and totals) the holes actually drilled.
        holes = cint(row.custom_holes or 0) * cint(flt(row.qty or 0))
        notches = cint(row.custom_notches or 0) * cint(flt(row.qty or 0))
        for bucket in (totals, group):
            bucket["pcs"] += flt(pieces, 2)
            bucket["qty"] += flt(qty, 3)
            bucket["holes"] += holes
            bucket["notches"] += notches

        out.append([
            row.item_code or "",
            row.item_name or row.item_code or "",
            row.custom_numbering or "-",
            _dimension_value_only(row.custom_width_mm, row.get("custom_dimension_uom")),
            _dimension_value_only(row.custom_height_mm, row.get("custom_dimension_uom")),
            flt(pieces, 2),
            flt(qty, 3),
            " + ".join(polish_parts) if polish_parts else "-",
            holes if holes > 0 else "-",
            notches if notches > 0 else "-",
        ])

        is_group_end = index == len(rows) - 1 or (rows[index + 1].item_code or "") != (row.item_code or "")
        if show_subtotals and is_group_end:
            out.append([
                "Subtotal", "", "", "", "", flt(group["pcs"], 2), flt(group["qty"], 3),
                "", group["holes"], group["notches"],
            ])
            group = dict.fromkeys(group, 0)

    if rows:
        out.append([
            "Total" if show_subtotals else "", "", "", "", "", flt(totals["pcs"], 2), flt(totals["qty"], 3),
            "", totals["holes"], totals["notches"],
        ])
    return out


@frappe.whitelist(methods=["GET"])
def export_job_card_layout(name):
    job_card = frappe.get_doc("CAW Job Card", name)
    quotation = frappe.get_doc("Quotation", job_card.quotation) if job_card.quotation else None
    print_items = quotation.items if quotation else []

    filename = f"{name.replace(' ', '-').replace('/', '-')}-layout"
    return _stream_xlsx_file(filename, _build_job_card_layout_rows(print_items))


@frappe.whitelist(methods=["GET"])
def export_quotation_layout(name):
    quotation = frappe.get_doc("Quotation", name)

    filename = f"{name.replace(' ', '-').replace('/', '-')}-layout"
    return _stream_xlsx_file(filename, _build_layout_rows(quotation.items))


@frappe.whitelist()
def download_crystal_payment_receipt_pdf(name):
    history = frappe.get_doc("CAW Job Card History", name)
    if flt(history.amount_paid) <= 0:
        frappe.throw("This entry has no payment to issue a receipt for.")

    job_card_status = frappe.db.get_value("CAW Job Card", history.job_card, "status")
    if job_card_status == "Cancelled":
        frappe.throw("Cannot print a receipt for a cancelled Job Card.")

    if not history.receipt_no:
        from frappe.model.naming import make_autoname

        # Atomic, gap-free counter via frappe's Series mechanism — first receipt
        # printed gets RCT-00001, next RCT-00002, regardless of insertion order.
        history.db_set("receipt_no", make_autoname("RCT-.#####"), update_modified=False)

    _download_crystal_pdf(
        "CAW Job Card History",
        name,
        "Crystal Payment Receipt",
        "Receipt No",
        "",
    )


def _dimension_range_has_field(fieldname):
    return frappe.db.has_column("Dimension Range", fieldname)


def _doc_has_field(doctype, fieldname):
    return frappe.get_meta(doctype).has_field(fieldname)


def _ensure_aluminium_color_storage():
    _ensure_aluminium_color_doctype()
    if _doc_has_field("Quotation Item", "custom_aluminium_color"):
        return

    from crystal_alluminium_works.create_custom_fields import add_custom_fields
    add_custom_fields()
    for doctype in ("Quotation Item", "Sales Order Item", "Sales Invoice Item"):
        frappe.clear_cache(doctype=doctype)


def _ensure_aluminium_pricing_storage():
    required_fields = (
        "custom_aluminium_rate_per_kg",
        "custom_aluminium_weight_per_length",
    )
    if all(_item_has_field(fieldname) for fieldname in required_fields):
        return

    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

    create_custom_fields({
        "Item": [
            {
                "fieldname": "custom_aluminium_rate_per_kg",
                "label": "Aluminium Rate Per Kg",
                "fieldtype": "Currency",
                "default": 0,
                "insert_after": "custom_product_code",
                "depends_on": "eval:doc.item_group=='Aluminium'",
            },
            {
                "fieldname": "custom_aluminium_weight_per_length",
                "label": "Aluminium Weight Per Length",
                "fieldtype": "Float",
                "default": 0,
                "insert_after": "custom_aluminium_rate_per_kg",
                "depends_on": "eval:doc.item_group=='Aluminium'",
            },
        ]
    })
    frappe.clear_cache(doctype="Item")


def _ensure_glass_sheet_config_storage():
    setup_glass_sheet_config()


def _ensure_ceiling_configuration_storage():
    setup_ceiling_configuration_doctype()


def _ensure_glass_sale_mode_options():
    from crystal_alluminium_works.create_custom_fields import add_custom_fields

    for doctype in ("Quotation Item", "Sales Order Item", "Sales Invoice Item"):
        custom_field_name = frappe.db.exists("Custom Field", {"dt": doctype, "fieldname": "custom_glass_sale_mode"})
        if not custom_field_name:
            continue

        current_options = frappe.db.get_value("Custom Field", custom_field_name, "options") or ""
        if current_options == GLASS_SALE_MODE_OPTIONS:
            continue

        custom_field = frappe.get_doc("Custom Field", custom_field_name)
        custom_field.options = GLASS_SALE_MODE_OPTIONS
        custom_field.save(ignore_permissions=True)
        frappe.clear_cache(doctype=doctype)

    required_sheet_fields = ("custom_sheet_size", "custom_sheet_sft", "custom_sheet_pcs")
    if not all(_doc_has_field("Quotation Item", fieldname) for fieldname in required_sheet_fields):
        add_custom_fields()
        for doctype in ("Quotation Item", "Sales Order Item", "Sales Invoice Item"):
            frappe.clear_cache(doctype=doctype)


def _get_shared_glass_sheet_type():
    return SHARED_GLASS_SHEET_CONFIG_TYPE


def _is_cutoff_sheet(sheet):
    """A JC Operations sheet row recorded as 'Cutoffs': the company used unmeasured
    scrap/off-cuts to build a new product, so it is logged against the fixed 1 x 1
    size for traceability but intentionally never deducts stock (pcs is N/A)."""
    return bool((sheet or {}).get("is_cutoff"))


CUTOFF_SHEET_SIZE = "1 x 1"


def _is_skip_sheet(sheet):
    """JC Operations marker for Sheet-mode glass sold as a whole sheet from stock: nothing was
    cut, so nothing is deducted at JC Operations and the release deducts the sold size."""
    return bool((sheet or {}).get("skip"))


def _real_sheets(sheets):
    """A row's JC Operations entries without the Skip marker."""
    return [sheet for sheet in (sheets or []) if not _is_skip_sheet(sheet)]


def _normalize_cutoff_sheets(consumption):
    """The 1 x 1 size exists only as the Cutoffs placeholder. A sheet row recorded against it
    as a real item (e.g. "RGL7, 1 x 1, 1 pc") would deduct a token 1 sft instead of the sheet
    actually cut, so any 1 x 1 row is stored as Cutoffs: no pcs, nothing deducted. The JC
    Operations modal already links the two fields; this covers older pages and direct calls."""
    for sheets in (consumption or {}).values():
        for sheet in sheets or []:
            if str(sheet.get("size") or "").replace(" ", "").lower() == CUTOFF_SHEET_SIZE.replace(" ", ""):
                sheet.update({"item_consumed": "Cutoffs", "size": CUTOFF_SHEET_SIZE, "pcs": None, "is_cutoff": 1})
    return consumption


def _collapse_cutoff_deductions(rows):
    """Fold JC Operations' Cutoffs placeholders into one count per item for Stock Deducted.

    When one code is split over several Quotation rows, JC Operations hands the real sheets to
    the first row and marks every other row covered with a "Cutoffs" placeholder so stock is
    deducted once (jc_allocate_ledger_to_rows in job_card_detail.js). Listed row by row, a
    81-row order showed one real deduction followed by 80 identical "Cutoffs / Saved" rows.
    Now the count rides on the item's real row (cutoff_rows); an item logged purely as
    Cutoffs collapses to a single row carrying the count instead."""
    cutoff_counts = {}
    has_real = set()
    for row in rows:
        code = row.get("quotation_item_code")
        if row.get("is_cutoff"):
            cutoff_counts[code] = cutoff_counts.get(code, 0) + 1
        else:
            has_real.add(code)

    collapsed, noted = [], set()
    for row in rows:
        code = row.get("quotation_item_code")
        if code not in cutoff_counts or code in noted:
            if not row.get("is_cutoff"):
                collapsed.append(row)
            continue
        if row.get("is_cutoff") and code in has_real:
            continue  # its count is carried by the real row
        collapsed.append(dict(row, cutoff_rows=cutoff_counts[code]))
        noted.add(code)
    return collapsed


def _consumed_sheet_row(sheet, default_item=None):
    """One JC Operations sheet entry as plain fields, for the Stock Deducted sheets modal."""
    if _is_cutoff_sheet(sheet):
        return {"item_consumed": "Cutoffs", "size": "", "pcs": None, "is_cutoff": 1}
    return {
        "item_consumed": sheet.get("item_consumed") or default_item or "",
        "size": sheet.get("size") or "",
        "pcs": frappe.utils.flt(sheet.get("pcs")),
        "is_cutoff": 0,
    }


def _is_toughened_piece_entry(sheet, default_item=None):
    """A JC Operations entry for toughened glass, which is received and sold by the piece, not
    in sheet sizes: no size, just pcs. Decided by the consumed item being Toughened, so an
    ordinary glass entry that is missing its size is still treated as incomplete."""
    if _is_cutoff_sheet(sheet) or (sheet.get("size") or "").strip():
        return False
    item = sheet.get("item_consumed") or default_item
    return bool(item) and frappe.get_cached_value("Item", item, "custom_glass_type") == "Toughened"


def _consumed_sheet_qty(sheet, configs, default_item=None):
    """Stock quantity one JC Operations entry takes out: sft per sheet x pcs for sized glass, and
    the piece count itself for toughened glass (its stock is held in pieces). Cutoffs and
    anything with neither a known size nor a toughened item take nothing."""
    pcs = frappe.utils.flt(sheet.get("pcs"))
    if _is_toughened_piece_entry(sheet, default_item):
        return pcs
    size = sheet.get("size")
    sft_per_sheet = next((frappe.utils.flt(c.get("sft")) for c in configs if c.get("size") == size), 0)
    return sft_per_sheet * pcs


def _format_consumed_sheet(sheet):
    """Human-readable label for one JC Operations sheet entry, used in the
    Stock Deduction preview/history tables."""
    if _is_cutoff_sheet(sheet):
        return "Cutoffs"
    if not (sheet.get("size") or "").strip():
        return f"{frappe.utils.flt(sheet.get('pcs')):.0f} pcs"
    return f"{sheet.get('size')} ({frappe.utils.flt(sheet.get('pcs')):.0f} pcs)"


def _ensure_fixed_glass_sheet_size(glass_type):
    """Guarantee the permanent 1 x 1 = 1 SFT size exists for a glass type.
    This size is not user-editable/deletable from the Glass Sheet Sizes modal."""
    if frappe.db.exists("Glass Sheet Config", {"glass_type": glass_type, "size": FIXED_GLASS_SHEET_SIZE}):
        return

    frappe.get_doc({
        "doctype": "Glass Sheet Config",
        "glass_type": glass_type,
        "size": FIXED_GLASS_SHEET_SIZE,
        "sft": FIXED_GLASS_SHEET_SFT,
    }).insert(ignore_permissions=True)


def _ensure_glass_type_options():
    """Keep the Item custom glass type field aligned with supported values."""
    custom_field_name = frappe.db.exists("Custom Field", {"dt": "Item", "fieldname": "custom_glass_type"})
    if not custom_field_name:
        return

    options = "\n".join(GLASS_TYPE_OPTIONS)
    current_options = frappe.db.get_value("Custom Field", custom_field_name, "options") or ""
    if current_options == options:
        return

    custom_field = frappe.get_doc("Custom Field", custom_field_name)
    custom_field.options = options
    custom_field.save(ignore_permissions=True)
    frappe.clear_cache(doctype="Item")


def _item_has_field(fieldname):
    return frappe.get_meta("Item").has_field(fieldname)


# "Owners Good": the customer's own aluminium brought in for a service such as painting. One
# universal Aluminium item with no stored price — the Quotation Builder lets any sales user key
# its Rate/Kg and Weight/Length per row. Non-stock, since we never hold it.
# Mirrored as QB_MANUAL_PRICE_ALUMINIUM_ITEMS in quotation_builder.js.
OWNERS_GOOD_ITEM_CODE = "G85"

# "Miscellaneous": one non-stock wildcard item for selling anything that isn't in the item
# master. The Quotation Builder's + Miscellaneous button takes a free description and a
# VAT-inclusive price per unit; the description becomes the row's item name so it prints.
# Mirrored as QB_MISCELLANEOUS_ITEM_CODE in quotation_builder.js.
MISCELLANEOUS_ITEM_CODE = "A58"
MISCELLANEOUS_ITEM_GROUP = "Miscellaneous"

# "Services": work sold on its own, with no material — e.g. polishing, drilling, notching or
# sandblasting glass the customer brings in. The Builder's + Services button offers these and
# A58 (still saved as Miscellaneous), priced from the Glass Pricing Settings service rates
# (editable per row): polishing per running foot, holes and notches per piece, sandblasting per
# square foot. Rows carry this category so no glass pricing, stock deduction or JC Operations
# touches them. Mirrored as QB_SERVICES_CATEGORY / QB_*_ITEM_CODE in quotation_builder.js.
SERVICES_CATEGORY = "Services"
POLISHING_SERVICE_ITEM_CODE = "Glass Polishing"
HOLE_SERVICE_ITEM_CODE = "Glass Hole Drilling"
NOTCH_SERVICE_ITEM_CODE = "Glass Notching"
SANDBLAST_SERVICE_ITEM_CODE = "Glass Sandblasting"
SERVICE_ITEM_CODES = (
    POLISHING_SERVICE_ITEM_CODE,
    HOLE_SERVICE_ITEM_CODE,
    NOTCH_SERVICE_ITEM_CODE,
    SANDBLAST_SERVICE_ITEM_CODE,
)
SANDBLAST_SERVICE_TYPES = ("Full", "Half")


@frappe.whitelist()
def get_glass_service_rates():
    """VAT-inclusive glass service rates as Manage Items sets them (Global Glass Service Rates):
    polish per running foot and hole/notch per piece, each by type, and sandblast per square
    foot. A type with no rate of its own falls back to the legacy single rate, as glass does."""
    settings = frappe.get_single("Glass Pricing Settings")

    def typed_rates(rate_types, fallback_fieldname):
        rates = {}
        for service_type, fieldname in rate_types.items():
            rate = settings.get(fieldname)
            if rate is None or rate == "":
                rate = settings.get(fallback_fieldname)
            rates[service_type] = flt(rate or 0)
        return rates

    return {
        "polish": typed_rates(GLASS_POLISH_RATE_TYPES, "polishing_rate"),
        "hole": typed_rates(GLASS_HOLE_RATE_TYPES, "hole_rate"),
        "notch": typed_rates(GLASS_NOTCH_RATE_TYPES, "notch_rate"),
        "sandblast": flt(settings.get("sandblast_rate") or 0),
    }


def _stock_rows_only(rows):
    """Drop rows whose item isn't a stock item (e.g. Owners Good) — ERPNext rejects them on a
    Stock Entry, and there is no stock of them to move anyway."""
    item_codes = list({r["item_code"] for r in rows})
    stock_items = set(frappe.get_all(
        "Item", filters={"name": ["in", item_codes], "is_stock_item": 1}, pluck="name"
    )) if item_codes else set()
    return [r for r in rows if r["item_code"] in stock_items]


def _ensure_glass_type_storage():
    if not _item_has_field("custom_glass_type"):
        from crystal_alluminium_works.create_custom_fields import add_item_custom_fields
        add_item_custom_fields()

    custom_field_name = frappe.db.exists("Custom Field", {"dt": "Item", "fieldname": "custom_glass_type"})
    if not custom_field_name:
        return

    current_options = frappe.db.get_value("Custom Field", custom_field_name, "options") or ""
    if current_options == ITEM_GLASS_TYPE_OPTIONS:
        return

    custom_field = frappe.get_doc("Custom Field", custom_field_name)
    custom_field.options = ITEM_GLASS_TYPE_OPTIONS
    custom_field.save(ignore_permissions=True)
    frappe.clear_cache(doctype="Item")


def _ensure_product_code_storage():
    if not _item_has_field("custom_product_code"):
        from crystal_alluminium_works.create_custom_fields import add_item_custom_fields
        add_item_custom_fields()


def _infer_glass_type(item_code=None, item_name=None, fallback=None):
    if fallback in GLASS_TYPE_OPTIONS:
        return fallback
    source = f"{item_code or ''} {item_name or ''}".lower()
    if "ready laminated" in source:
        return "Ready Laminated"
    if "toughened" in source:
        return "Toughened"
    if "laminated" in source:
        return "Laminated"
    return "Ordinary"


def _infer_product_code(item_group=None, item_code=None, item_name=None, glass_type=None, fallback=None):
    if fallback:
        return fallback

    item_group = (item_group or "").strip()
    if item_group == "Glass":
        if _is_glass_service_item(item_name):
            return None
        return GLASS_TYPE_TO_PRODUCT_CODE.get(_infer_glass_type(item_code, item_name, glass_type))
    if item_group == "Aluminium":
        return ALUMINIUM_PRODUCT_CODE
    return CATEGORY_PRODUCT_CODES.get(item_group)


def _get_aluminium_price_factor():
    """The global Normal->Mill Finished/Special ratio, falling back to the built-in
    default when the setting is missing or zeroed out."""
    try:
        factor = flt(frappe.db.get_single_value("Aluminium Pricing Settings", "price_factor"))
    except Exception:
        factor = 0

    return factor if factor > 0 else ALUMINIUM_PRICE_FACTOR


@frappe.whitelist()
def get_aluminium_price_factor():
    return _get_aluminium_price_factor()


@frappe.whitelist()
def save_aluminium_price_factor(price_factor):
    frappe.only_for(ITEM_ADMIN_ROLES)
    factor = flt(price_factor)
    if factor <= 0:
        frappe.throw("Aluminium price ratio must be greater than zero.")

    settings = frappe.get_single("Aluminium Pricing Settings")
    settings.price_factor = factor
    settings.save(ignore_permissions=True)
    return factor


def _get_aluminium_price_components(rate_per_kg=0, weight_per_length=0, price_factor=None):
    factor = flt(price_factor) if price_factor else _get_aluminium_price_factor()
    normal_price = flt(rate_per_kg) * flt(weight_per_length)
    mill_finished_price = normal_price / factor if factor else normal_price
    special_price = normal_price * factor
    return {
        "normal_price": flt(normal_price),
        "mill_finished_price": flt(mill_finished_price),
        "special_price": flt(special_price),
    }


def _normalize_aluminium_type(value, fallback=None):
    # Aluminium is no longer split into colored vs non-colored variants.
    return None


def _is_glass_service_item(item_name):
    item_name = (item_name or "").strip().lower()
    return any(keyword in item_name for keyword in (
        "polishing",
        "drilling",
        "sandblasting",
        "hole",
        "notching",
        "notch",
    )) 


def _invoice_uses_visual_vat(doc):
    return flt(getattr(doc, "total_taxes_and_charges", 0) or 0) == 0


def _apply_vat_template(invoice):
    """Attach the real Kenya VAT template to a new Sales Invoice before insert(), so its
    own validate() calculates and books the 16% instead of it staying a print-format-only
    markup. Every other place that treats total_taxes_and_charges == 0 as "gross this up
    visually" (_invoice_uses_visual_vat, get_customer_outstanding, the PSOA statement)
    already falls back to the document's real total once this is set — no other code
    needs to change for a newly-created invoice to read correctly everywhere."""
    from erpnext.controllers.accounts_controller import get_taxes_and_charges

    invoice.taxes_and_charges = SALES_VAT_TEMPLATE
    invoice.set("taxes", get_taxes_and_charges("Sales Taxes and Charges Template", SALES_VAT_TEMPLATE))


def _get_invoice_display_amount(amount, doc):
    amount = flt(amount)
    return amount * (1 + VAT_RATE) if _invoice_uses_visual_vat(doc) else amount


def _get_product_code(category, glass_type=None, aluminium_type=None, item_name=None):
    storage_category = _get_storage_category(category)

    if storage_category == "Glass":
        if _is_glass_service_item(item_name):
            return None
        return GLASS_TYPE_TO_PRODUCT_CODE.get(_get_glass_type_for_category(category, glass_type))

    if storage_category == "Aluminium":
        return ALUMINIUM_PRODUCT_CODE

    return CATEGORY_PRODUCT_CODES.get(storage_category)


def _normalize_price_type(value):
    normalized = (value or "").strip().lower()
    return PRICE_TYPE_TO_PRICE_LIST.get(normalized)


def _get_selling_rate(item_code, price_list):
    item_price = frappe.db.get_value(
        "Item Price",
        {"item_code": item_code, "price_list": price_list, "selling": 1},
        "price_list_rate"
    )
    return frappe.utils.flt(item_price or frappe.get_cached_value("Item", item_code, "standard_rate") or 0.0)


def _get_builder_price_list(category, price_list):
    if category == "Aluminium":
        return ALUMINIUM_BUILDER_PRICE_LIST_MAP.get(price_list or "", "Retail")
    if category == "Ceiling":
        normalized = (price_list or "").strip().lower()
        return "Wholesale" if normalized == "wholesale" else "Retail"
    return price_list or "Retail"


def _get_item_price_rate(item_code, price_list):
    return frappe.utils.flt(
        frappe.db.get_value(
            "Item Price",
            {"item_code": item_code, "price_list": price_list, "selling": 1},
            "price_list_rate"
        ) or 0
    )


def _get_single_config_docname(doctype, item_code, original_item_code=None):
    config_name = frappe.db.get_value(doctype, {"parent_item": item_code}, "name")
    if config_name:
        return config_name

    if original_item_code and original_item_code != item_code and frappe.db.exists(doctype, original_item_code):
        return original_item_code

    return None


def _get_builder_item_by_product_code(product_code, allowed_groups=None):
    product_code = (product_code or "").strip().upper()
    if not product_code:
        frappe.throw("Product code is required for import.")

    allowed_groups = allowed_groups or ["Glass", "Aluminium"]
    has_product_code_field = _item_has_field("custom_product_code")
    filters = {"item_group": ["in", allowed_groups]}
    if has_product_code_field:
        filters["custom_product_code"] = product_code
    item_fields = ["name", "item_code", "item_name", "stock_uom", "item_group"]
    if _item_has_field("custom_glass_type"):
        item_fields.append("custom_glass_type")
    if has_product_code_field:
        item_fields.append("custom_product_code")
    items = frappe.get_all(
        "Item",
        filters=filters,
        fields=item_fields,
    )
    items = [
        item for item in items
        if not (item.get("item_group") == "Glass" and _is_glass_service_item(item.get("item_name")))
    ]
    for item in items:
        item.custom_glass_type = _infer_glass_type(item.item_code, item.item_name, item.get("custom_glass_type"))
        item.custom_product_code = _infer_product_code(
            item.item_group,
            item.item_code,
            item.item_name,
            item.custom_glass_type,
            item.get("custom_product_code"),
        )

    if not has_product_code_field:
        items = [item for item in items if (item.custom_product_code or "").strip().upper() == product_code]

    if not items:
        group_label = " or ".join(allowed_groups)
        frappe.throw(f"No {group_label} item was found for product code {product_code}.")
    if len(items) > 1:
        names = ", ".join(item.item_code for item in items)
        frappe.throw(f"Product code {product_code} matches multiple items: {names}.")

    return items[0]


def _get_builder_item_by_item_code(item_code, product_code=None, allowed_groups=None):
    item_code = (item_code or "").strip()
    if not item_code:
        frappe.throw("Item code is required for this import row.")

    item_fields = ["name", "item_code", "item_name", "stock_uom", "item_group"]
    if _item_has_field("custom_product_code"):
        item_fields.append("custom_product_code")
    if _item_has_field("custom_glass_type"):
        item_fields.append("custom_glass_type")

    item = frappe.db.get_value("Item", item_code, item_fields, as_dict=True)
    if not item:
        frappe.throw(f"No item was found for item code {item_code}.")

    item.custom_glass_type = _infer_glass_type(item.item_code, item.item_name, item.get("custom_glass_type"))
    item.custom_product_code = _infer_product_code(
        item.item_group,
        item.item_code,
        item.item_name,
        item.custom_glass_type,
        item.get("custom_product_code"),
    )

    if allowed_groups and item.item_group not in allowed_groups:
        group_label = ", ".join(allowed_groups)
        frappe.throw(f"Item code {item_code} must belong to one of: {group_label}.")

    expected_product_code = (product_code or "").strip().upper()
    if expected_product_code and (item.custom_product_code or "").strip().upper() != expected_product_code:
        frappe.throw(f"Item code {item_code} does not match product code {expected_product_code}.")

    return item


def _get_builder_aluminium_item(item_code, product_code=None):
    expected_product_code = (product_code or "").strip().upper()
    if expected_product_code and not expected_product_code.startswith("A"):
        frappe.throw(f"Product code {expected_product_code} is not valid for an aluminium row.")

    return _get_builder_item_by_item_code(item_code, expected_product_code, ["Aluminium"])


def _ensure_uom_exists(uom_name):
    """Create the UOM master on demand so item saves don't fail on missing setup."""
    uom_name = (uom_name or "").strip()
    if not uom_name or frappe.db.exists("UOM", uom_name):
        return

    frappe.get_doc({
        "doctype": "UOM",
        "uom_name": uom_name,
    }).insert(ignore_permissions=True)


def _ensure_item_group_exists(group_name):
    """Create catalog item groups on demand for new manage-items tabs."""
    group_name = (group_name or "").strip()
    if not group_name or frappe.db.exists("Item Group", group_name):
        return

    frappe.get_doc({
        "doctype": "Item Group",
        "item_group_name": group_name,
        "parent_item_group": "All Item Groups",
        "is_group": 0,
    }).insert(ignore_permissions=True)


def _ensure_price_list_exists(price_list):
    """Create selling price lists lazily so item price saves do not get skipped."""
    price_list = (price_list or "").strip()
    if not price_list or frappe.db.exists("Price List", price_list):
        return

    frappe.get_doc({
        "doctype": "Price List",
        "price_list_name": price_list,
        "buying": 0,
        "selling": 1,
        "currency": frappe.defaults.get_global_default("currency") or "KES",
    }).insert(ignore_permissions=True)


def _ensure_aluminium_color_doctype():
    if frappe.db.exists("DocType", "Aluminium Color"):
        return

    doc = frappe.get_doc({
        "doctype": "DocType",
        "name": "Aluminium Color",
        "module": "Crystal Alluminium Works",
        "custom": 0,
        "editable_grid": 1,
        "autoname": "field:color_name",
        "fields": [
            {"fieldname": "color_name", "fieldtype": "Data", "label": "Color", "reqd": 1, "in_list_view": 1, "unique": 1}
        ],
        "permissions": [{"role": "System Manager", "read": 1, "write": 1, "create": 1, "delete": 1}]
    })
    doc.insert(ignore_permissions=True)
    frappe.db.commit()
    frappe.clear_cache(doctype="Aluminium Color")


def _ensure_item_has_default_uom(item, uom_name):
    """Keep the item's conversion table aligned with its stock UOM."""
    uom_name = (uom_name or "").strip()
    if not uom_name:
        return

    current_uoms = [row.uom for row in item.get("uoms") or []]
    if uom_name not in current_uoms:
        item.append("uoms", {"uom": uom_name, "conversion_factor": 1})


def _get_category_uom(category):
    """Return the canonical UOM name used by ERPNext seed data and transactions."""
    if category == "Aluminium":
        return "Nos"
    if category in GLASS_CATEGORY_TO_TYPE or category == "Glass":
        return "Square Foot"
    if category == "Ceiling":
        return "Square Meter"
    return "Nos"


def _get_storage_category(category):
    """Map UI-facing categories to the stored ERPNext item group."""
    return "Glass" if category in GLASS_CATEGORY_TO_TYPE else category


def _get_glass_type_for_category(category, fallback=None):
    """Resolve the glass type represented by a UI category."""
    if category in GLASS_CATEGORY_TO_TYPE:
        return GLASS_CATEGORY_TO_TYPE[category]
    if fallback in GLASS_TYPE_OPTIONS:
        return fallback
    return "Ordinary"


def _get_default_company():
    """Resolve a usable company for transactions created outside standard forms."""
    company = (
        frappe.defaults.get_user_default("Company")
        or frappe.defaults.get_global_default("company")
        or frappe.db.get_single_value("Global Defaults", "default_company")
    )
    if company:
        return company

    enabled_companies = frappe.get_all("Company", filters={"disabled": 0}, pluck="name", limit=2)
    if len(enabled_companies) == 1:
        return enabled_companies[0]

    frappe.throw("Please specify Company.")


def _get_interval_set_for_glass_type(glass_type):
    glass_type = (glass_type or "").strip()
    if glass_type == "Toughened":
        return TOUGHENED_GLASS_INTERVAL_SET
    return STANDARD_GLASS_INTERVAL_SET


def _normalize_import_header(value):
    header = str(value or "").strip().lower().replace(" ", "_")
    if header == "item_code":
        return "code"
    return header


def _is_empty_import_row(row):
    return not any(str(cell or "").strip() for cell in row)


def _get_import_cell(row, index):
    if index is None or index < 0:
        return None
    return row[index] if index < len(row) else None


def _clean_import_text(value):
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value or "").strip()


def _stream_xlsx_file(filename, rows):
    """Send an xlsx straight to the browser without leaving a File record behind."""
    from frappe.utils.xlsxutils import make_xlsx

    xlsx_file = make_xlsx(rows, filename)
    frappe.response["filename"] = f"{filename}.xlsx"
    frappe.response["filecontent"] = xlsx_file.getvalue()
    frappe.response["content_type"] = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    frappe.response["type"] = "binary"


def _normalize_builder_sheet_header(value):
    header = str(value or "").strip().lower().replace("(", "").replace(")", "")
    header = header.replace("/", " ").replace("-", " ").replace(".", " ")
    return "_".join(part for part in header.split() if part)


@frappe.whitelist()
def get_sales_orders_page(search=None, status=None, customer=None, from_date=None, to_date=None, page=1, page_length=20):
    page = max(int(page or 1), 1)
    page_length = min(max(int(page_length or 20), 1), 100)
    start = (page - 1) * page_length

    filters = {}
    if status and status != "All":
        filters["status"] = status
    if customer:
        filters["customer"] = customer
    if from_date:
        filters["transaction_date"] = [">=", from_date]
    if to_date:
        if "transaction_date" in filters and isinstance(filters["transaction_date"], list):
            filters["transaction_date"] = ["between", [from_date, to_date]]
        else:
            filters["transaction_date"] = ["<=", to_date]

    or_filters = None
    if search:
        search = search.strip()
        if search:
            like = f"%{search}%"
            or_filters = [
                ["Sales Order", "name", "like", like],
                ["Sales Order", "customer", "like", like],
                ["Sales Order", "customer_name", "like", like],
                ["Sales Order", "po_no", "like", like],
            ]

    fields = [
        "name",
        "customer",
        "customer_name",
        "transaction_date",
        "delivery_date",
        "grand_total",
        "currency",
        "status",
        "docstatus",
        "creation",
    ]

    rows = frappe.get_list(
        "Sales Order",
        filters=filters,
        or_filters=or_filters,
        fields=fields,
        order_by="creation desc",
        start=start,
        page_length=page_length,
    )

    count_result = frappe.get_all(
        "Sales Order",
        filters=filters,
        or_filters=or_filters,
        fields=[{"COUNT": "name", "as": "total_count"}],
    )
    total_count = (count_result[0].total_count if count_result else 0) or 0

    return {
        "rows": rows,
        "page": page,
        "page_length": page_length,
        "total_count": total_count,
        "has_next": start + len(rows) < total_count,
    }


@frappe.whitelist()
def get_quotations_page(search=None, status=None, customer=None, from_date=None, to_date=None, page=1, page_length=20):
    page = max(int(page or 1), 1)
    page_length = min(max(int(page_length or 20), 1), 100)
    start = (page - 1) * page_length

    filters = {}
    if status and status != "All":
        filters["status"] = status
    if customer:
        filters["party_name"] = customer
    if from_date:
        filters["transaction_date"] = [">=", from_date]
    if to_date:
        if "transaction_date" in filters and isinstance(filters["transaction_date"], list):
            filters["transaction_date"] = ["between", [from_date, to_date]]
        else:
            filters["transaction_date"] = ["<=", to_date]

    or_filters = None
    if search:
        search = search.strip()
        if search:
            like = f"%{search}%"
            or_filters = [
                ["Quotation", "name", "like", like],
                ["Quotation", "party_name", "like", like],
                ["Quotation", "customer_name", "like", like],
                ["Quotation", "order_type", "like", like],
                # Cash quotations all share the same party (Cash Customer), so
                # phone number is what actually lets staff find a walk-in's past
                # quotations again.
                ["Quotation", "custom_customer_phone", "like", like],
                # Billed to an organisation: found by the organisation or its contact.
                ["Quotation", "custom_bill_to_name", "like", like],
                ["Quotation", "custom_contact_name", "like", like],
            ]

    fields = [
        "name",
        "party_name",
        "customer_name",
        "custom_customer_name",
        "custom_bill_to_name",
        "transaction_date",
        "valid_till",
        "grand_total",
        "total_taxes_and_charges",
        "currency",
        "status",
        "docstatus",
        "creation",
    ]

    rows = frappe.get_list(
        "Quotation",
        filters=filters,
        or_filters=or_filters,
        fields=fields,
        order_by="creation desc",
        start=start,
        page_length=page_length,
    )

    # The list only needs to know Cash vs Invoice, plus the right display name -
    # the walk-in's own name for Cash (party_name is always the shared Cash
    # Customer record so it carries no per-walk-in identity), the linked
    # Customer's name for Invoice.
    # Cash vs Invoice by the quotation's Job Card when it has one (a converted customer's invoiced
    # cash sales stay cash), otherwise by the customer's billing type: walk-ins on the shared
    # record and the Cash Customers registered for them both count as Cash.
    cash_parties = _cash_customer_names({row.get("party_name") for row in rows})
    job_card_modes = {
        jc.quotation: jc.payment_mode
        for jc in frappe.get_all(
            "CAW Job Card",
            filters={"quotation": ["in", [row.name for row in rows] or [""]], "status": ["!=", "Cancelled"]},
            fields=["quotation", "payment_mode"],
        )
    }
    for row in rows:
        mode = job_card_modes.get(row.name)
        is_cash = mode == "Cash Customer" if mode else row.get("party_name") in cash_parties
        row["customer_type"] = "Cash" if is_cash else "Invoice"
        # Quotations carry no tax row — VAT (16%) is added on top for display, as on the
        # printed quotation. A quotation that does have a tax row already includes it.
        row["display_total"] = flt(
            row.get("grand_total") if flt(row.get("total_taxes_and_charges"))
            else flt(row.get("grand_total")) * (1 + VAT_RATE),
            2,
        )
        row["display_name"] = (
            row.get("custom_bill_to_name") or row.get("custom_customer_name") or row.get("customer_name") or row.get("party_name")
            if is_cash
            else (row.get("customer_name") or row.get("party_name"))
        )

    count_result = frappe.get_all(
        "Quotation",
        filters=filters,
        or_filters=or_filters,
        fields=[{"COUNT": "name", "as": "total_count"}],
    )
    total_count = (count_result[0].total_count if count_result else 0) or 0

    return {
        "rows": rows,
        "page": page,
        "page_length": page_length,
        "total_count": total_count,
        "has_next": start + len(rows) < total_count,
    }


def _get_job_card_balance_status(job_card):
    """The company treats the Job Card's own balance as the real payment source of
    truth — a Sales Invoice is deliberately allowed to show "Paid" once generated
    so warehouse staff can use it to release goods, even though the customer may
    still owe money against the Job Card itself. Returns None when there's no
    Job Card to check (so callers can fall back to the invoice's own status)."""
    if not job_card:
        return None
    if _settled_balance(job_card.balance_amount) == 0:
        return "Paid"
    if flt(job_card.payment_amount) > 0.01:
        return "Partly Paid"
    return "Unpaid"


def _attach_job_card_balance_status(rows):
    """Looks Job Cards up by their quotation link in one batch query rather than one
    Job Card fetch per invoice row."""
    quotations = {r.custom_source_quotation for r in rows if r.get("custom_source_quotation")}
    job_cards_by_quotation = {}
    if quotations:
        job_cards = frappe.get_all(
            "CAW Job Card",
            filters={"quotation": ["in", list(quotations)]},
            fields=["quotation", "payment_amount", "balance_amount"],
        )
        job_cards_by_quotation = {jc.quotation: jc for jc in job_cards}

    for row in rows:
        job_card = job_cards_by_quotation.get(row.get("custom_source_quotation"))
        row["job_card_balance_status"] = _get_job_card_balance_status(job_card)
        row["job_card_balance"] = _settled_balance(job_card.balance_amount) if job_card else None


@frappe.whitelist()
def get_sales_invoices_page(search=None, status=None, customer=None, from_date=None, to_date=None, page=1, page_length=20, payment_mode=None):
    page = max(int(page or 1), 1)
    page_length = min(max(int(page_length or 20), 1), 100)
    start = (page - 1) * page_length

    filters, or_filters = _get_sales_invoice_list_filters(search, status, customer, from_date, to_date, payment_mode)
    rows = frappe.get_list(
        "Sales Invoice",
        filters=filters,
        or_filters=or_filters,
        fields=SALES_INVOICE_LIST_FIELDS,
        order_by="creation desc",
        start=start,
        page_length=page_length,
    )

    _attach_job_card_balance_status(rows)

    count_result = frappe.get_all(
        "Sales Invoice",
        filters=filters,
        or_filters=or_filters,
        fields=[{"COUNT": "name", "as": "total_count"}],
    )
    total_count = (count_result[0].total_count if count_result else 0) or 0

    # Totals cover every invoice the filters match, not just this page.
    total_amount, total_balance = _sales_invoice_list_totals(
        frappe.get_list(
            "Sales Invoice",
            filters=filters,
            or_filters=or_filters,
            fields=["grand_total", "total_taxes_and_charges", "outstanding_amount", "docstatus"],
            page_length=0,
        )
    )

    return {
        "rows": rows,
        "page": page,
        "page_length": page_length,
        "total_count": total_count,
        "has_next": start + len(rows) < total_count,
        "total_amount": total_amount,
        "total_balance": total_balance,
    }


def _sales_invoice_list_totals(rows):
    """Amount / Balance totals for the Invoices and Cash Sales lists and their Download,
    as shown on screen: 16% visual VAT added where the invoice has no tax row. Sets
    display_amount / display_balance on each row. Cancelled invoices are listed but not counted."""
    total_amount = total_balance = 0
    for row in rows:
        vat_multiplier = 1 + VAT_RATE if not flt(row.total_taxes_and_charges) else 1
        row.display_amount = flt(row.grand_total) * vat_multiplier
        row.display_balance = flt(row.outstanding_amount) * vat_multiplier
        if row.docstatus != 2:
            total_amount += row.display_amount
            total_balance += row.display_balance
    return total_amount, total_balance


SALES_INVOICE_LIST_FIELDS = [
    "name",
    "customer",
    "customer_name",
    "custom_customer_name",
    "posting_date",
    "due_date",
    "grand_total",
    "total_taxes_and_charges",
    "outstanding_amount",
    "currency",
    "status",
    "docstatus",
    "custom_source_quotation",
    "custom_price_adjustment_type",
    "custom_price_adjustment_percent",
    "update_stock",
    "creation",
    "customer.tax_id as pin",
]


def _get_sales_invoice_list_filters(search=None, status=None, customer=None, from_date=None, to_date=None, payment_mode=None):
    """The Invoices page's filters, shared by its list and its Download."""
    filters = {}
    if status and status != "All":
        filters["status"] = status
    else:
        # "All" means every live invoice; cancelled ones only show under Status = Cancelled.
        filters["docstatus"] = ["!=", 2]
    if customer:
        filters["customer"] = customer
    if from_date:
        filters["posting_date"] = [">=", from_date]
    if to_date:
        if "posting_date" in filters and isinstance(filters["posting_date"], list):
            filters["posting_date"] = ["between", [from_date, to_date]]
        else:
            filters["posting_date"] = ["<=", to_date]

    if payment_mode:
        # Cash vs Cheque is the Job Card's own payment_mode (Cash Customer / Invoice
        # Customer) — not a Payment Entry against the invoice, since payments are
        # recorded against the Job Card, never against the Sales Invoice itself.
        job_card_payment_mode = {"Cash": "Cash Customer", "Cheque": "Invoice Customer"}.get(payment_mode)
        if job_card_payment_mode:
            matching_quotations = frappe.get_all(
                "CAW Job Card",
                filters={"payment_mode": job_card_payment_mode, "quotation": ["is", "set"]},
                pluck="quotation",
            )
            filters["custom_source_quotation"] = ["in", matching_quotations] if matching_quotations else ["=", ""]

    or_filters = None
    if search:
        search = search.strip()
        if search:
            like = f"%{search}%"
            or_filters = [
                ["Sales Invoice", "name", "like", like],
                ["Sales Invoice", "customer", "like", like],
                ["Sales Invoice", "customer_name", "like", like],
                ["Sales Invoice", "custom_source_quotation", "like", like],
                ["Sales Invoice", "remarks", "like", like],
            ]

    return filters, or_filters


@frappe.whitelist()
def download_sales_invoices_pdf(search=None, status=None, from_date=None, to_date=None, payment_mode=None):
    """The Invoices (payment_mode "Cheque") or Cash Sales ("Cash") page's current filter results
    as a Crystal-styled PDF (letterhead and table styling of the Crystal Quotation). Streamed,
    not saved as a File. Mirrors the on-screen list: 16% visual VAT added where the invoice has
    no tax row; Invoices show PIN, Balance and the Job Card's balance status, Cash Sales the
    invoice's own status and no PIN/Balance columns."""
    from frappe.utils import flt, formatdate, now_datetime
    from crystal_alluminium_works.create_print_format import (
        build_crystal_invoice_list_html,
        embed_letterhead_image,
    )

    filters, or_filters = _get_sales_invoice_list_filters(search, status, None, from_date, to_date, payment_mode)
    rows = frappe.get_list(
        "Sales Invoice",
        filters=filters,
        or_filters=or_filters,
        fields=SALES_INVOICE_LIST_FIELDS,
        order_by="posting_date asc, name asc",
        page_length=0,
    )
    _attach_job_card_balance_status(rows)
    is_cash = payment_mode == "Cash"
    title = "Cash Sales" if is_cash else "Invoices"

    total_amount, total_balance = _sales_invoice_list_totals(rows)
    for row in rows:
        row.display_status = row.status if is_cash else (row.get("job_card_balance_status") or row.status)

    if from_date and to_date:
        period = f"{formatdate(from_date)} to {formatdate(to_date)}"
    elif from_date:
        period = f"From {formatdate(from_date)}"
    elif to_date:
        period = f"Up to {formatdate(to_date)}"
    else:
        period = "All dates"

    body = frappe.render_template(
        embed_letterhead_image(build_crystal_invoice_list_html()),
        {
            "rows": rows,
            "title": title,
            "show_pin_and_balance": not is_cash,
            "period": period,
            "search": (search or "").strip(),
            "total_amount": total_amount,
            "total_balance": total_balance,
            "generated_on": now_datetime(),
        },
    )
    pdf_file = _crystal_body_to_pdf(body, title)

    date_part = "_".join(d for d in (from_date, to_date) if d) or formatdate(now_datetime(), "yyyy-MM-dd")
    frappe.local.response.filename = f"{title.replace(' ', '_')}_{date_part}.pdf"
    frappe.local.response.filecontent = pdf_file
    frappe.local.response.type = "pdf"


# Walk-ins have no Customer record of their own — every cash sale is billed to the one shared
# Cash Customer, with the person's name/phone/PIN stamped on each Quotation. Customer Manager
# lists them alongside real customers under a key of their own ("walk-in:<name>|<phone>"),
# since names repeat and the phone is what tells two apart.
WALKIN_CUSTOMER_KEY_PREFIX = "walk-in:"


def _walkin_customer_key(name, phone):
    return f"{WALKIN_CUSTOMER_KEY_PREFIX}{(name or '').strip()}|{(phone or '').strip()}"


def _parse_walkin_customer_key(key):
    key = (key or "").strip()
    if not key.startswith(WALKIN_CUSTOMER_KEY_PREFIX):
        return None
    name, _, phone = key[len(WALKIN_CUSTOMER_KEY_PREFIX):].partition("|")
    return frappe._dict(name=name.strip(), phone=phone.strip())


@frappe.whitelist()
def get_customer_manager_customers(search=None, customer_type="all", page=1, page_length=30,
                                   account_status=None, introduced_by=None):
    search = (search or "").strip()
    account_status = (account_status or "").strip()
    introduced_by = (introduced_by or "").strip()
    customer_type = (customer_type or "all").strip().lower()
    page = max(frappe.utils.cint(page or 1), 1)
    page_length = min(max(frappe.utils.cint(page_length or 30), 1), 100)
    offset = (page - 1) * page_length

    customer_conditions = []
    walkin_conditions = [
        "party_name = %(shared_customer)s",
        "IFNULL(TRIM(custom_customer_name), '') != ''",
    ]
    params = {
        "limit": page_length + 1,
        "offset": offset,
        "shared_customer": SHARED_CASH_CUSTOMER_NAME,
        "walkin_prefix": WALKIN_CUSTOMER_KEY_PREFIX,
    }

    if search:
        params["search"] = f"%{search}%"
        customer_conditions.append("(name LIKE %(search)s OR customer_name LIKE %(search)s OR IFNULL(tax_id, '') LIKE %(search)s OR IFNULL(mobile_no, '') LIKE %(search)s)")
        walkin_conditions.append(
            "(custom_customer_name LIKE %(search)s OR IFNULL(custom_customer_phone, '') LIKE %(search)s OR IFNULL(custom_customer_pin, '') LIKE %(search)s)"
        )

    if customer_type == "invoice":
        customer_conditions.append("custom_customer_billing_type = 'Invoice Customer'")
    elif customer_type == "cash":
        customer_conditions.append("custom_customer_billing_type = 'Cash Customer'")
    # Account status and introducing sales person live on Customer records; walk-ins have neither.
    if account_status:
        customer_conditions.append("IFNULL(custom_account_status, 'Active') = %(account_status)s")
        params["account_status"] = account_status
    if introduced_by:
        customer_conditions.append("custom_introduced_by = %(introduced_by)s")
        params["introduced_by"] = introduced_by
    include_walkins = customer_type in ("cash", "all") and not account_status and not introduced_by

    customer_where = f"WHERE {' AND '.join(customer_conditions)}" if customer_conditions else ""
    union_sql = f"""
        SELECT
            name,
            customer_name,
            tax_id,
            COALESCE(NULLIF(TRIM(mobile_no), ''), '') AS phone_number,
            custom_customer_billing_type AS customer_type,
            custom_account_term AS account_term,
            custom_account_limit AS account_limit,
            IFNULL(custom_account_status, 'Active') AS account_status,
            (SELECT COUNT(*) FROM `tabCAW Credit Approval` ca WHERE ca.customer = `tabCustomer`.name AND ca.status = 'Pending') AS pending_requests,
            custom_introduced_by AS introduced_by,
            creation,
            0 AS is_walkin
        FROM `tabCustomer`
        {customer_where}
    """
    if include_walkins:
        # One row per walk-in (name + phone), with the PIN from their latest quotation.
        union_sql += f"""
        UNION ALL
        SELECT
            CONCAT(%(walkin_prefix)s, TRIM(custom_customer_name), '|', IFNULL(TRIM(custom_customer_phone), '')) AS name,
            TRIM(custom_customer_name) AS customer_name,
            SUBSTRING_INDEX(GROUP_CONCAT(NULLIF(TRIM(custom_customer_pin), '') ORDER BY creation DESC SEPARATOR '\\n'), '\\n', 1) AS tax_id,
            IFNULL(TRIM(custom_customer_phone), '') AS phone_number,
            'Cash Customer' AS customer_type,
            'Payment must clear' AS account_term,
            0 AS account_limit,
            'Active' AS account_status,
            0 AS pending_requests,
            NULL AS introduced_by,
            MAX(creation) AS creation,
            1 AS is_walkin
        FROM `tabQuotation`
        WHERE {' AND '.join(walkin_conditions)}
        GROUP BY TRIM(custom_customer_name), IFNULL(TRIM(custom_customer_phone), '')
        """

    total_count = frappe.db.sql(f"SELECT COUNT(*) FROM ({union_sql}) AS customers", params)[0][0]
    rows = frappe.db.sql(
        f"""
        SELECT * FROM ({union_sql}) AS customers
        ORDER BY creation DESC
        LIMIT %(limit)s OFFSET %(offset)s
        """,
        params,
        as_dict=True,
    )

    # The status wording comes from the account itself (credit_control.derive_status_label): an
    # application whose documents are all checked reads "Pending approval", not "Pending documents".
    from crystal_alluminium_works.credit_control import STATUS_PENDING_DOCUMENTS, derive_status_label, get_exposure
    from crystal_alluminium_works.customer_documents import missing_documents

    for row in rows[:page_length]:
        documents_complete = None
        if not row.get("is_walkin") and row.get("account_status") == STATUS_PENDING_DOCUMENTS:
            documents_complete = not missing_documents(frappe.get_doc("Customer", row["name"]))
        overdue = 0
        if (not row.get("is_walkin") and row.get("account_status") == "Active"
                and row.get("customer_type") == "Invoice Customer"
                and (row.get("account_term") or "Payment must clear") == "Payment must clear"
                and not flt(row.get("account_limit"))):
            # A reset account can still owe from when it was on credit; say so.
            overdue = get_exposure(row["name"]).get("overdue")
        row["status_label"], row["status_tone"] = derive_status_label(
            row.get("account_status"), row.get("customer_type"), row.get("account_term"),
            row.get("account_limit"), documents_complete, overdue,
        )

    return {
        "rows": rows[:page_length],
        "has_more": len(rows) > page_length,
        "page": page,
        "page_length": page_length,
        "total_count": total_count,
    }


def get_walkin_records(key):
    """Names of one walk-in's records on the shared Cash Customer: their quotations (stamped with
    their name and phone), the job cards and invoices made from those, and the payments carrying
    their phone or tied to those quotations / job cards. Shared by Customer Manager's detail view
    and the walk-in Statement of Account."""
    walkin = _parse_walkin_customer_key(key)
    if not walkin or not walkin.name:
        frappe.throw("Not a walk-in customer.")

    quotation_filters = {"party_name": SHARED_CASH_CUSTOMER_NAME, "custom_customer_name": walkin.name}
    quotation_filters["custom_customer_phone"] = walkin.phone if walkin.phone else ["in", ["", None]]
    quotations = frappe.get_all(
        "Quotation", filters=quotation_filters, fields=["name", "custom_customer_pin"],
        order_by="creation desc", limit_page_length=0,
    )
    quotation_names = [q.name for q in quotations]
    if not quotation_names:
        frappe.throw(f"No quotations found for walk-in {walkin.name}.")

    job_card_names = frappe.get_all(
        "CAW Job Card",
        filters={"customer": SHARED_CASH_CUSTOMER_NAME, "quotation": ["in", quotation_names]},
        pluck="name",
    )

    invoice_or_filters = [["custom_source_quotation", "in", quotation_names]]
    if job_card_names:
        invoice_or_filters.append(["custom_source_job_card", "in", job_card_names])
    invoice_names = frappe.get_all(
        "Sales Invoice", filters={"customer": SHARED_CASH_CUSTOMER_NAME}, or_filters=invoice_or_filters, pluck="name"
    )

    payment_names = set()
    if walkin.phone:
        payment_names |= set(frappe.get_all(
            "Payments", filters={"customer": SHARED_CASH_CUSTOMER_NAME, "customer_phone": walkin.phone}, pluck="name"))
    payment_names |= set(frappe.get_all(
        "Payments", filters={"customer": SHARED_CASH_CUSTOMER_NAME, "quotation": ["in", quotation_names]}, pluck="name"))
    if job_card_names:
        payment_names |= set(frappe.get_all(
            "Payments", filters={"customer": SHARED_CASH_CUSTOMER_NAME, "job_card": ["in", job_card_names]}, pluck="name"))
        payment_names |= {
            int(parent) if str(parent).isdigit() else parent
            for parent in frappe.get_all(
                "Payment Job Card Allocation",
                filters={"parenttype": "Payments", "job_card": ["in", job_card_names]},
                pluck="parent",
            )
        }

    return frappe._dict(
        key=_walkin_customer_key(walkin.name, walkin.phone),
        name=walkin.name,
        phone=walkin.phone,
        pin=next((q.custom_customer_pin for q in quotations if (q.custom_customer_pin or "").strip()), ""),
        quotations=quotation_names,
        job_cards=job_card_names,
        invoices=invoice_names,
        payments=list(payment_names),
    )


@frappe.whitelist()
def get_walkin_customer_detail(key):
    """Everything Customer Manager's detail view shows, for one walk-in (see get_walkin_records)."""
    records = get_walkin_records(key)

    quotations = frappe.get_all(
        "Quotation",
        filters={"name": ["in", records.quotations]},
        fields=["name", "transaction_date", "valid_till", "status", "currency", "grand_total", "rounded_total",
                "total_taxes_and_charges", "docstatus", "creation"],
        order_by="transaction_date desc, creation desc",
        limit_page_length=0,
    )
    job_cards = frappe.get_all(
        "CAW Job Card",
        filters={"name": ["in", records.job_cards or [""]]},
        fields=["name", "quotation", "payment_mode", "payment_option", "quotation_amount", "payment_amount",
                "balance_amount", "status", "creation", "modified"],
        order_by="creation desc",
        limit_page_length=0,
    )
    invoices = frappe.get_list(
        "Sales Invoice",
        filters={"name": ["in", records.invoices or [""]]},
        fields=SALES_INVOICE_LIST_FIELDS,
        order_by="creation desc",
        limit_page_length=0,
    )
    _attach_job_card_balance_status(invoices)

    payments = []
    if records.payments:
        payments = frappe.get_all(
            "Payments",
            # Superseded (corrected or voided) rows left out, as in get_customer_payments.
            filters={"name": ["in", records.payments], "is_corrected": 0},
            fields=["name", "amount", "date", "payment_method", "deposit_to", "reference", "job_card", "payment_type", "creation"],
            order_by="date desc, creation desc",
            limit_page_length=0,
        )
        allocations = {}
        for row in frappe.get_all(
            "Payment Job Card Allocation",
            filters={"parenttype": "Payments", "parent": ["in", [str(p.name) for p in payments]]},
            fields=["parent", "job_card", "amount"],
            limit_page_length=0,
        ):
            allocations.setdefault(str(row.parent), []).append({"job_card": row.job_card, "amount": row.amount})
        for payment in payments:
            payment["allocations"] = allocations.get(str(payment.name), [])

    return {
        "customer": {
            "name": records.key,
            "customer_name": records.name,
            "custom_customer_billing_type": "Cash Customer",
            "customer_type": "Walk-in",
            "tax_id": records.pin,
            "mobile_no": records.phone,
            "is_walkin": 1,
        },
        "invoices": invoices,
        "quotations": quotations,
        "job_cards": job_cards,
        "payments": payments,
    }


def _get_customer_registration_default(doctype, preferred_name):
    if preferred_name and frappe.db.exists(doctype, preferred_name):
        is_group = frappe.db.get_value(doctype, preferred_name, "is_group")
        if not is_group:
            return preferred_name

    return frappe.db.get_value(doctype, {"is_group": 0}, "name", order_by="creation asc")


@frappe.whitelist()
def get_customer_registration_defaults():
    return {
        "customer_group": _get_customer_registration_default(
            "Customer Group",
            frappe.db.get_single_value("Selling Settings", "customer_group") or "Commercial",
        ),
        "territory": _get_customer_registration_default(
            "Territory",
            frappe.db.get_single_value("Selling Settings", "territory") or "Kenya",
        ),
        "country": frappe.defaults.get_global_default("country") or "Kenya",
    }


# What keeps a Customer from being deleted, in the words Customer Manager shows. Cancelled
# documents don't block (Frappe's own delete check ignores them too).
CUSTOMER_DELETE_BLOCKERS = (
    ("Quotation", {"quotation_to": "Customer", "party_name": "{customer}", "docstatus": ["<", 2]}),
    ("CAW Job Card", {"customer": "{customer}", "status": ["!=", "Cancelled"]}),
    ("Sales Order", {"customer": "{customer}", "docstatus": ["<", 2]}),
    ("Sales Invoice", {"customer": "{customer}", "docstatus": ["<", 2]}),
    ("Delivery Note", {"customer": "{customer}", "docstatus": ["<", 2]}),
    ("Payments", {"customer": "{customer}"}),
    ("Payment Entry", {"party_type": "Customer", "party": "{customer}", "docstatus": ["<", 2]}),
    ("GL Entry", {"party_type": "Customer", "party": "{customer}", "is_cancelled": 0}),
)


CUSTOMER_DELETE_LABELS = {
    "CAW Job Card": ("Job Card", "Job Cards"),
    "Payments": ("Payment", "Payments"),
    "Payment Entry": ("accounting Payment Entry", "accounting Payment Entries"),
    "GL Entry": ("accounting ledger entry", "accounting ledger entries"),
}


def _customer_delete_blockers(customer):
    """[{"label", "count", "examples"}] for everything that stops this Customer being deleted.
    The known business documents are listed by name; anything else Frappe's own delete would
    refuse on is found by trying the delete and rolling it back."""
    if customer == SHARED_CASH_CUSTOMER_NAME:
        return [{"label": "The shared Cash Customer record holds every older walk-in's quotations, invoices and payments", "count": 0, "examples": []}]

    blockers = []
    for doctype, filters in CUSTOMER_DELETE_BLOCKERS:
        if not frappe.db.exists("DocType", doctype):
            continue
        filters = {k: (customer if v == "{customer}" else v) for k, v in filters.items()}
        count = frappe.db.count(doctype, filters)
        if not count:
            continue
        examples = [] if doctype == "GL Entry" else frappe.get_all(
            doctype, filters=filters, pluck="name", order_by="creation desc", limit_page_length=5
        )
        singular, plural = CUSTOMER_DELETE_LABELS.get(doctype, (doctype, f"{doctype}s"))
        label = singular if count == 1 else plural
        blockers.append({"label": label, "doctype": doctype, "count": count, "examples": [str(e) for e in examples]})

    if not blockers:
        frappe.db.savepoint("customer_delete_check")
        try:
            frappe.delete_doc("Customer", customer)
        except Exception as e:
            blockers.append({"label": frappe.utils.strip_html(str(e)) or "Frappe refused the delete", "count": 0, "examples": []})
        finally:
            frappe.db.rollback(save_point="customer_delete_check")
            frappe.clear_messages()
    return blockers


@frappe.whitelist()
def get_customer_delete_blockers(customer):
    """Customer Manager's Delete Customer: why this customer can't be deleted (empty = it can)."""
    frappe.has_permission("Customer", "delete", customer, throw=True)
    if not frappe.db.exists("Customer", customer):
        frappe.throw("Customer not found.")
    return _customer_delete_blockers(customer)


@frappe.whitelist(methods=["POST"])
def delete_customer(customer):
    """Delete a Customer that nothing depends on (see _customer_delete_blockers). Its contacts
    and addresses go with it (ERPNext's Customer.on_trash)."""
    frappe.has_permission("Customer", "delete", customer, throw=True)
    if not frappe.db.exists("Customer", customer):
        frappe.throw("Customer not found.")
    blockers = _customer_delete_blockers(customer)
    if blockers:
        frappe.throw(
            "This customer can't be deleted: "
            + "; ".join(f"{b['count']} {b['label']}" if b["count"] else b["label"] for b in blockers),
            title="Customer in use",
        )
    frappe.delete_doc("Customer", customer)
    return {"deleted": customer}


@frappe.whitelist(methods=["POST"])
def delete_customers(customers):
    """Customer Manager's bulk delete: deletes each customer nothing depends on and reports the
    rest with their reasons. One customer's refusal never stops the others."""
    frappe.has_permission("Customer", "delete", throw=True)
    customers = json.loads(customers) if isinstance(customers, str) else (customers or [])
    deleted, blocked = [], []
    for customer in dict.fromkeys(c for c in customers if c):
        if not frappe.db.exists("Customer", customer):
            continue
        customer_name = frappe.db.get_value("Customer", customer, "customer_name") or customer
        if not frappe.has_permission("Customer", "delete", customer):
            blocked.append({"customer": customer, "customer_name": customer_name,
                            "blockers": [{"label": "You don't have permission to delete it", "count": 0, "examples": []}]})
            continue
        blockers = _customer_delete_blockers(customer)
        if blockers:
            blocked.append({"customer": customer, "customer_name": customer_name, "blockers": blockers})
            continue
        frappe.db.savepoint("bulk_customer_delete")
        try:
            frappe.delete_doc("Customer", customer)
            deleted.append({"customer": customer, "customer_name": customer_name})
        except Exception as e:
            frappe.db.rollback(save_point="bulk_customer_delete")
            frappe.clear_messages()
            blocked.append({"customer": customer, "customer_name": customer_name,
                            "blockers": [{"label": frappe.utils.strip_html(str(e)) or "Delete failed", "count": 0, "examples": []}]})
    return {"deleted": deleted, "blocked": blocked}


@frappe.whitelist()
def update_customer_details(customer, customer_name, customer_billing_type, mobile_no=None, tax_id=None, email_id=None):
    """Customer Manager's Edit Customer: the same details Register captures, on an existing Customer.

    Only the Customer record changes. Quotations, job cards and invoices keep the name and PIN
    they were issued with (each stores its own copy), so past documents are untouched; anything
    created from now on picks the new details up. The phone and email live on the customer's
    primary Contact (Customer.mobile_no / email_id are read-only mirrors of it), so they are
    written there. A PIN or mobile number already on another customer is refused."""
    from crystal_alluminium_works.customer_handler import assert_unique_customer_phone

    if not frappe.has_permission("Customer", "write"):
        frappe.throw("You do not have permission to edit Customers.", frappe.PermissionError)
    if not customer or not frappe.db.exists("Customer", customer):
        frappe.throw("Please select a valid customer.")
    if customer == SHARED_CASH_CUSTOMER_NAME:
        frappe.throw("The shared Cash Customer record holds every walk-in and can't be edited here.")

    customer_name = (customer_name or "").strip()
    if not customer_name:
        frappe.throw("Customer Name is required.")
    customer_billing_type = (customer_billing_type or "").strip()
    if customer_billing_type not in {"Invoice Customer", "Cash Customer"}:
        frappe.throw("Customer Type must be Invoice Customer or Cash Customer.")
    mobile_no = re.sub(r"[\s-]", "", mobile_no or "")
    if not mobile_no:
        frappe.throw("Mobile Number is required.")
    if not re.fullmatch(r"\d{10}", mobile_no):
        frappe.throw("Mobile Number must be exactly 10 digits.")
    tax_id = (tax_id or "").strip()
    if customer_billing_type == "Invoice Customer" and not tax_id:
        frappe.throw("KRA PIN is required for Invoice Customers.")
    email_id = (email_id or "").strip()

    doc = frappe.get_doc("Customer", customer)
    # Fixed here for everyone: Cash → Invoice goes through Convert to Invoice Customer, which moves the
    # Job Cards and deposits too (see customer_handler._assert_billing_type_unchanged).
    if doc.custom_customer_billing_type and customer_billing_type != doc.custom_customer_billing_type:
        frappe.throw(
            "Customer Type can't be changed in Edit Customer. To bill a Cash Customer on invoice "
            "terms, use <b>Convert to Invoice Customer</b> on their Customer Manager page.",
            title="Customer Type can't be changed here",
        )
    phone_changed = (doc.mobile_no or "") != mobile_no
    email_changed = (doc.email_id or "") != email_id
    if phone_changed:
        assert_unique_customer_phone(mobile_no, exclude=doc.name)

    doc.customer_name = customer_name
    doc.custom_customer_billing_type = customer_billing_type
    doc.tax_id = tax_id  # a PIN on another customer is refused by customer_handler.validate
    doc.save()

    if phone_changed or email_changed:
        if doc.customer_primary_contact and frappe.db.exists("Contact", doc.customer_primary_contact):
            contact = frappe.get_doc("Contact", doc.customer_primary_contact)
            if phone_changed:
                row = next((p for p in contact.phone_nos if p.is_primary_mobile_no), None)
                if row:
                    row.phone = mobile_no
                else:
                    contact.add_phone(mobile_no, is_primary_mobile_no=True)
            if email_changed:
                row = next((e for e in contact.email_ids if e.is_primary), None)
                if email_id and row:
                    row.email_id = email_id
                elif email_id:
                    contact.add_email(email_id, is_primary=True)
                elif row:
                    contact.remove(row)
            contact.flags.ignore_permissions = True
            contact.save()
        else:
            doc.mobile_no = mobile_no
            doc.email_id = email_id
            doc.create_primary_contact()
        doc.db_set({"mobile_no": mobile_no, "email_id": email_id})

    return {
        "name": doc.name,
        "customer_name": doc.customer_name,
        "customer_billing_type": doc.custom_customer_billing_type,
    }


@frappe.whitelist()
def register_customer(
    customer_name,
    customer_billing_type,
    customer_type="Company",
    customer_group=None,
    territory=None,
    tax_id=None,
    mobile_no=None,
    email_id=None,
    first_name=None,
    last_name=None,
    address_line1=None,
    address_line2=None,
    city=None,
    state=None,
    pincode=None,
    country=None,
    customer_details=None,
    introduced_by=None,
):
    if not frappe.has_permission("Customer", "create"):
        frappe.throw("You do not have permission to create Customers.", frappe.PermissionError)

    customer_name = (customer_name or "").strip()
    if not customer_name:
        frappe.throw("Customer Name is required.")

    customer_billing_type = (customer_billing_type or "").strip()
    if customer_billing_type not in {"Invoice Customer", "Cash Customer"}:
        frappe.throw("Customer Type must be Invoice Customer or Cash Customer.")

    # Same rule as the Quotation Builder's cash phone number.
    mobile_no = re.sub(r"[\s-]", "", mobile_no or "")
    if not mobile_no:
        frappe.throw("Mobile Number is required.")
    if not re.fullmatch(r"\d{10}", mobile_no):
        frappe.throw("Mobile Number must be exactly 10 digits.")

    # The Quotation Builder only lists invoice customers that have a PIN, so one registered
    # without it could never be quoted. (Duplicate PINs are refused by customer_handler.)
    tax_id = (tax_id or "").strip()
    if customer_billing_type == "Invoice Customer" and not tax_id:
        frappe.throw("KRA PIN is required for Invoice Customers.")

    customer_type = (customer_type or "Company").strip()
    if customer_type not in {"Company", "Individual", "Partnership"}:
        frappe.throw("Entity Type must be Company, Individual, or Partnership.")

    defaults = get_customer_registration_defaults()
    customer_group = (customer_group or defaults.get("customer_group") or "").strip()
    territory = (territory or defaults.get("territory") or "").strip()
    if not customer_group or not frappe.db.exists("Customer Group", {"name": customer_group, "is_group": 0}):
        frappe.throw("Please select a valid Customer Group.")
    if not territory or not frappe.db.exists("Territory", {"name": territory, "is_group": 0}):
        frappe.throw("Please select a valid Territory.")

    # Country is pre-filled in the dialog, so it must not by itself mean that
    # the user intended to create an Address record.
    address_values = [address_line1, address_line2, city, state, pincode]
    if any((value or "").strip() for value in address_values):
        if not (address_line1 or "").strip():
            frappe.throw("Address Line 1 is required when capturing an address.")
        if not (city or "").strip():
            frappe.throw("City is required when capturing an address.")
        if not (country or "").strip():
            frappe.throw("Country is required when capturing an address.")

    doc = frappe.get_doc(
        {
            "doctype": "Customer",
            "customer_name": customer_name,
            "customer_type": customer_type,
            "custom_customer_billing_type": customer_billing_type,
            "customer_group": customer_group,
            "territory": territory,
            "tax_id": (tax_id or "").strip(),
            "mobile_no": (mobile_no or "").strip(),
            "email_id": (email_id or "").strip(),
            "first_name": (first_name or "").strip(),
            "last_name": (last_name or "").strip(),
            "address_line1": (address_line1 or "").strip(),
            "address_line2": (address_line2 or "").strip(),
            "city": (city or "").strip(),
            "state": (state or "").strip(),
            "pincode": (pincode or "").strip(),
            "country": (country or "").strip(),
            "customer_details": (customer_details or "").strip(),
        }
    )
    # The sales person who brought the business in (credit_control.py), set when the account opens.
    introduced_by = (introduced_by or "").strip()
    if introduced_by:
        if not frappe.db.exists("Sales Person", introduced_by):
            frappe.throw(f"Sales Person {frappe.bold(introduced_by)} not found.")
        doc.custom_introduced_by = introduced_by
    doc.insert()

    return {
        "name": doc.name,
        "customer_name": doc.customer_name,
        "customer_billing_type": doc.custom_customer_billing_type,
    }


# Manage Items' create / edit / delete / import / export actions: System Manager, and the Sales
# Admin role (sales staff trusted with the item catalogue — see patches/add_sales_admin_role).
ITEM_ADMIN_ROLES = ["System Manager", "Sales Admin"]

SHARED_CASH_CUSTOMER_NAME = "Cash Customer"

# Marks a Customer search row (get_customer_names) that matched a walk-in's name rather than a
# Customer record of its own. caw_payment_dialog.js reads this prefix back off the row to
# relabel it with the walk-in's name alone, so keep the two in sync.
WALKIN_DESCRIPTION_PREFIX = "Walk-in: "


def get_or_create_shared_cash_customer():
    """Return the single shared walk-in Cash Customer record, creating it on first use.

    Quotation Builder's cash-mode flow no longer creates a new Customer per walk-in
    sale — every cash quotation is billed against this one record, and the specific
    customer's phone number / KRA PIN are captured on the Quotation itself instead
    (see create_quotation_from_builder)."""
    if frappe.db.exists("Customer", SHARED_CASH_CUSTOMER_NAME):
        return frappe.get_doc("Customer", SHARED_CASH_CUSTOMER_NAME)

    defaults = get_customer_registration_defaults()
    doc = frappe.get_doc(
        {
            "doctype": "Customer",
            "customer_name": SHARED_CASH_CUSTOMER_NAME,
            "customer_type": "Individual",
            "custom_customer_billing_type": "Cash Customer",
            "customer_group": defaults.get("customer_group"),
            "territory": defaults.get("territory"),
        }
    )
    doc.flags.ignore_mandatory = True
    doc.insert(ignore_permissions=True)
    return doc


@frappe.whitelist()
def get_shared_cash_customer():
    doc = get_or_create_shared_cash_customer()
    return {"name": doc.name, "customer_name": doc.customer_name}


@frappe.whitelist()
def search_cash_customer_history(txt=None, limit=8):
    """Return recently-seen walk-in cash customers matching ``txt`` so the
    Builder can auto-fill a returning customer's phone number / KRA PIN.

    Cash quotations don't get their own Customer record (see
    get_or_create_shared_cash_customer), so this is the only place a past
    walk-in's contact details live — stamped per-quotation as free text on
    custom_customer_name / custom_customer_phone / custom_customer_pin.
    Matching is by name text only, so it's a convenience lookup, not an
    identity match — two different people sharing a name will collide.
    """
    txt = (txt or "").strip()
    limit = max(frappe.utils.cint(limit or 8), 1)
    if not txt or len(txt) < 2:
        return []

    # Registered Cash Customers first (every walk-in now gets one on their first quotation),
    # then walk-ins still only on the shared record's quotations.
    rows = frappe.db.sql(
        """
        SELECT customer_name, mobile_no AS phone_number, tax_id AS customer_pin, modified
        FROM `tabCustomer`
        WHERE custom_customer_billing_type = 'Cash Customer'
            AND name != %(shared_customer)s
            AND disabled = 0
            AND (customer_name LIKE %(txt)s OR IFNULL(mobile_no, '') LIKE %(txt)s)
        ORDER BY modified DESC
        LIMIT 50
        """,
        {"shared_customer": SHARED_CASH_CUSTOMER_NAME, "txt": f"%{txt}%"},
        as_dict=True,
    ) + frappe.db.sql(
        """
        SELECT
            custom_customer_name AS customer_name,
            custom_customer_phone AS phone_number,
            custom_customer_pin AS customer_pin,
            modified
        FROM `tabQuotation`
        WHERE party_name = %(shared_customer)s
            AND IFNULL(TRIM(custom_customer_name), '') != ''
            AND custom_customer_name LIKE %(txt)s
        ORDER BY modified DESC
        LIMIT 200
        """,
        {
            "shared_customer": SHARED_CASH_CUSTOMER_NAME,
            "txt": f"%{txt}%",
        },
        as_dict=True,
    )

    # Walk-ins converted to an organisation (convert_customer_to_organisation) are billed on
    # invoice terms now — leave them out so staff don't start another cash quote for them.
    seen = {
        ((row.name or "").strip().lower(), (row.phone or "").strip())
        for row in frappe.db.sql(
            """
            SELECT DISTINCT custom_customer_name AS name, custom_customer_phone AS phone
            FROM `tabQuotation`
            WHERE party_name = %(shared_customer)s AND IFNULL(custom_converted_to_customer, '') != ''
            """,
            {"shared_customer": SHARED_CASH_CUSTOMER_NAME},
            as_dict=True,
        )
    }
    # Dedupe by name + phone, keeping the most recent sighting (rows are
    # already ordered by modified DESC) so a changed PIN/phone wins.
    matches = []
    for row in rows:
        key = ((row.customer_name or "").strip().lower(), (row.phone_number or "").strip())
        if key in seen:
            continue
        seen.add(key)
        matches.append(
            {
                "customer_name": row.customer_name,
                "phone_number": row.phone_number or "",
                "customer_pin": row.customer_pin or "",
            }
        )
        if len(matches) >= limit:
            break

    return matches


@frappe.whitelist()
def search_builder_items(doctype, txt, searchfield, start, page_len, filters):
    """Item link search for the Quotation Builder: the standard Item search, with each
    result's stock balance in the description so the dropdown shows what is in stock
    before an item is picked."""
    from frappe.desk.search import search_widget

    results = search_widget(
        "Item", txt, None, searchfield=searchfield or None,
        start=start, page_length=page_len, filters=filters,
    )
    codes = [row[0] for row in results]
    if not codes:
        return []

    # Same per-category rules as the item dialog's Current Stock Balance box: standard
    # glass as sheet counts per size, everything else as qty in its stock UOM.
    balances = get_items_stock_balances(codes)

    out = []
    for row in results:
        parts = [b["balance"] for b in balances.get(row[0], [])]
        out.append((row[0], row[1] if len(row) > 1 else "", "Bal: " + (" | ".join(parts) if parts else "none")))
    return out


@frappe.whitelist()
def search_builder_customers(doctype, txt, searchfield, start, page_len, filters):
    txt = (txt or "").strip()
    filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
    payment_mode = (filters.get("payment_mode") or "invoice").strip().lower()
    page_len = max(frappe.utils.cint(page_len or 20), 1)
    start = max(frappe.utils.cint(start or 0), 0)

    conditions = []
    params = {
        "start": start,
        "page_len": page_len,
    }

    if txt:
        params["txt"] = f"%{txt}%"
        # Phone and Customer Details too: an organisation converted from a walk-in carries its
        # contact there ("Contact: <name>, <phone>"), so the messenger's name or phone finds it.
        conditions.append(
            "(name LIKE %(txt)s OR customer_name LIKE %(txt)s OR IFNULL(tax_id, '') LIKE %(txt)s"
            " OR IFNULL(mobile_no, '') LIKE %(txt)s OR IFNULL(customer_details, '') LIKE %(txt)s)"
        )

    if payment_mode == "cash":
        conditions.append("IFNULL(TRIM(tax_id), '') = ''")
    else:
        conditions.append("IFNULL(TRIM(tax_id), '') != ''")

    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    return frappe.db.sql(
        f"""
        SELECT
            name,
            customer_name
        FROM `tabCustomer`
        {where_sql}
        ORDER BY
            CASE
                WHEN name = %(txt_exact)s THEN 0
                WHEN customer_name = %(txt_exact)s THEN 1
                ELSE 2
            END,
            creation DESC
        LIMIT %(start)s, %(page_len)s
        """,
        {
            **params,
            "txt_exact": txt,
        },
    )


KRA_PIN_PATTERN = r"[A-Z]\d{9}[A-Z]"


def _is_cash_quotation(quotation_doc):
    """A cash quotation carries its walk-in's phone and bills the shared or own Cash Customer."""
    return bool((quotation_doc.get("custom_customer_phone") or "").strip()) and bool(
        _cash_customer_names([quotation_doc.party_name])
    )


def _quotation_walkin_identity(quotation_doc):
    """The name and PIN the walk-in themselves would be printed under, with no Bill To — the
    same defaults the Create Job Card modal fills in."""
    from crystal_alluminium_works.customer_handler import normalize_kra_pin

    customer = frappe.db.get_value(
        "Customer", quotation_doc.party_name, ["customer_name", "tax_id"], as_dict=True
    ) or frappe._dict()
    name = (quotation_doc.get("custom_customer_name") or customer.customer_name or "").strip()
    pin = normalize_kra_pin(quotation_doc.get("custom_customer_pin") or customer.tax_id)
    return name, pin


def _quotation_is_invoiced(quotation_name):
    """Any live Sales Invoice across the quotation's amendment chain or from its Job Card."""
    chain = _resolve_quotation_chain(quotation_name) or [quotation_name]
    or_filters = [["custom_source_quotation", "in", chain]]
    job_card = _resolve_job_card_for_quotation(quotation_name)
    if job_card:
        or_filters.append(["custom_source_job_card", "=", job_card])
    return bool(frappe.get_all(
        "Sales Invoice", filters={"docstatus": ["!=", 2]}, or_filters=or_filters, limit_page_length=1
    ))


def _apply_quotation_bill_to(quotation_doc, bill_to_name, bill_to_pin, job_card=None):
    """Store the Bill To on the quotation (blank both to bill the walk-in again) and mirror the
    printed name/PIN onto its Job Card. The invoice copies them from the quotation when it's made
    (make_sales_invoice_from_quotation), so this is refused once any invoice exists — changing
    the buyer on an issued invoice takes a credit note, not an edit."""
    if bill_to_pin and not re.fullmatch(KRA_PIN_PATTERN, bill_to_pin):
        frappe.throw(f"KRA PIN {frappe.bold(bill_to_pin)} is not valid. Expected e.g. P051209779U.")
    if bill_to_pin and not bill_to_name:
        frappe.throw("Enter the organisation's name for this KRA PIN.")
    if _quotation_is_invoiced(quotation_doc.name):
        frappe.throw(
            "This quotation has already been invoiced, so who it is billed to can no longer change. "
            "Issue a credit note and re-invoice to bill someone else.",
            title="Already Invoiced",
        )

    quotation_doc.db_set({"custom_bill_to_name": bill_to_name, "custom_bill_to_pin": bill_to_pin})

    # A Job Card being saved by the caller already carries the values; otherwise mirror them.
    job_card_name = None if job_card else _resolve_job_card_for_quotation(quotation_doc.name)
    if job_card_name:
        walkin_name, walkin_pin = _quotation_walkin_identity(quotation_doc)
        frappe.db.set_value("CAW Job Card", job_card_name, {
            "customer_name": bill_to_name or walkin_name,
            "customer_pin": bill_to_pin if bill_to_name else walkin_pin,
        })


def _clean_phone(value, label):
    phone = re.sub(r"[\s-]", "", value or "")
    if phone and not re.fullmatch(r"\d{10}", phone):
        frappe.throw(f"{label} must be exactly 10 digits, e.g. 0712345678.")
    return phone


@frappe.whitelist()
def set_quotation_bill_to(quotation, bill_to_name=None, bill_to_pin=None, bill_to_phone=None,
                          contact_name=None, contact_phone=None, register_invoice_customer=0):
    """Quotation Manager's Bill to Organisation: the organisation replaces the cash customer on
    the quotation, its Job Card, the invoice and their prints and lists; the walk-in who asked for
    it becomes the Contact (name / phone, editable). Telephone is the organisation's own number and
    falls back to the contact's. The walk-in's identity fields, deposits and payments are left as
    they are. Blank name and PIN bill the walk-in again.

    This touches this quotation only. It never registers the organisation or converts the walk-in,
    so the same person can be billed to a different organisation on each quotation. Turning a
    customer into an Invoice Customer is Customer Manager's Convert to Invoice Customer.
    register_invoice_customer is accepted and ignored, for pages still open from before."""
    from crystal_alluminium_works.customer_handler import normalize_kra_pin

    quotation_doc = frappe.get_doc("Quotation", quotation)
    quotation_doc.check_permission("write")
    if quotation_doc.docstatus == 2:
        frappe.throw("This quotation is cancelled.")
    if not _is_cash_quotation(quotation_doc):
        frappe.throw("Only cash quotations can be billed to an organisation. Invoice customers are billed under their own Customer record.")

    bill_to_name = " ".join((bill_to_name or "").split())
    bill_to_pin = normalize_kra_pin(bill_to_pin)
    if bill_to_name and not bill_to_pin:
        frappe.throw("The organisation's KRA PIN is required.")

    if bill_to_name:
        contact_name = " ".join((contact_name or "").split()) or (quotation_doc.get("custom_customer_name") or "").strip()
        contact_phone = _clean_phone(contact_phone, "Contact Phone") or (quotation_doc.get("custom_customer_phone") or "").strip()
        bill_to_phone = _clean_phone(bill_to_phone, "Telephone") or contact_phone
    else:
        bill_to_phone = contact_name = contact_phone = ""

    _apply_quotation_bill_to(quotation_doc, bill_to_name, bill_to_pin)
    quotation_doc.db_set({
        "custom_bill_to_phone": bill_to_phone,
        "custom_contact_name": contact_name,
        "custom_contact_phone": contact_phone,
    })

    return {"bill_to_name": bill_to_name, "bill_to_pin": bill_to_pin}


def _add_customer_contact_note(customer, contact_name, contact_phone):
    """Record the contact person on a Customer's Customer Details, once per name/phone."""
    contact = ", ".join(part for part in ((contact_name or "").strip(), (contact_phone or "").strip()) if part)
    if not customer or not contact:
        return
    line = f"Contact: {contact}"
    details = frappe.db.get_value("Customer", customer, "customer_details") or ""
    if line.lower() in details.lower():
        return
    frappe.db.set_value("Customer", customer, "customer_details", (details.rstrip() + "\n" + line).strip(), update_modified=False)


def _register_bill_to_invoice_customer(name, pin, phone):
    """An Invoice Customer for the organisation, so its next quotation is raised to it on invoice
    terms. A Customer already holding this KRA PIN is reused: left as it is when it already bills
    on invoice, converted when it is a Cash Customer — its uninvoiced Job Cards along with it."""
    from crystal_alluminium_works.customer_handler import normalize_kra_pin

    existing = frappe.db.sql(
        """SELECT name, customer_name, custom_customer_billing_type FROM `tabCustomer`
           WHERE UPPER(REPLACE(TRIM(IFNULL(tax_id, '')), ' ', '')) = %(pin)s AND name != %(shared)s
           ORDER BY creation LIMIT 1""",
        {"pin": normalize_kra_pin(pin), "shared": SHARED_CASH_CUSTOMER_NAME},
        as_dict=True,
    )
    if existing:
        customer = existing[0]
        if customer.custom_customer_billing_type == "Invoice Customer":
            return {"customer": customer.name, "action": "exists",
                    "message": f"{customer.customer_name} is already an Invoice Customer."}
        # Its work not yet invoiced goes to invoice terms with it; invoiced cash sales stay cash.
        _, job_cards = _split_invoiced_job_cards(_live_cash_job_cards(customer.name))
        _assert_job_cards_can_go_invoice(job_cards)
        doc = frappe.get_doc("Customer", customer.name)
        doc.custom_customer_billing_type = "Invoice Customer"
        doc.flags.allow_billing_type_change = True
        doc.save()
        _move_job_cards_to_invoice_terms(job_cards, doc.customer_name)
        return {"customer": doc.name, "action": "converted",
                "message": f"{doc.customer_name} converted from Cash to Invoice Customer."}

    if not phone:
        frappe.throw("Enter the organisation's telephone to register it as an Invoice Customer.")
    result = register_customer(
        customer_name=name, customer_billing_type="Invoice Customer", customer_type="Company",
        tax_id=pin, mobile_no=phone,
    )
    return {"customer": result["name"], "action": "registered",
            "message": f"{result['customer_name']} registered as an Invoice Customer."}


def _live_cash_job_cards(customer):
    """A customer's Job Cards still on cash terms (not cancelled)."""
    return frappe.get_all(
        "CAW Job Card",
        filters={"customer": customer, "payment_mode": "Cash Customer", "status": ["!=", "Cancelled"]},
        pluck="name",
    )


def _split_invoiced_job_cards(job_card_names):
    """(invoiced, not invoiced) of these Job Cards. An invoiced cash sale stays a cash sale when
    its customer is converted — its invoices stay on Cash Sales and its money stays cash — so only
    the work not yet invoiced goes to invoice terms."""
    invoiced, open_ = [], []
    for name in job_card_names:
        quotation = frappe.db.get_value("CAW Job Card", name, "quotation")
        (invoiced if quotation and _quotation_is_invoiced(quotation) else open_).append(name)
    return invoiced, open_


def _assert_job_cards_can_go_invoice(job_card_names):
    """On invoice terms a Job Card's paid amount is recomputed from the Payments allocated to it
    (_sync_job_card_balance_from_payments). A cash card can show more paid than that: Create Job
    Card saves the card, then records the payment in a second call, and when that call fails the
    card reads paid with no Payments row and no Payment Entry behind it. Converting such a card
    would wipe the payment off it, so it is refused until the payment is recorded."""
    short = []
    for name in job_card_names:
        paid = _round_job_card_amount(frappe.db.get_value("CAW Job Card", name, "payment_amount"))
        on_file = _round_job_card_amount(max(_get_job_card_allocated_payments(name), 0))
        if paid - on_file >= PAYMENT_SETTLEMENT_TOLERANCE:
            short.append(
                f"{name}: shows {frappe.utils.fmt_money(paid)} paid, but only "
                f"{frappe.utils.fmt_money(on_file)} is recorded on the Payments page"
            )
    if short:
        frappe.throw(
            "These Job Cards show money paid that was never recorded as a payment, so it would be "
            "lost on invoice terms. Record the missing payment against each on the Payments page, "
            "then convert again:<br>• " + "<br>• ".join(short),
            title="Payments missing",
        )


def _move_job_cards_to_invoice_terms(job_card_names, organisation_name, customer=None):
    """Put not-yet-invoiced Job Cards on invoice terms: their invoices will take the invoice series,
    list on the Invoices page and print as Invoices, and money is taken on the Payments page, where
    what is already paid on them now counts as an Invoice Customer's. `customer` also moves them to that
    Customer (a walk-in's work on the shared Cash Customer). Paid amounts are recomputed from the
    Payments on file, which _assert_job_cards_can_go_invoice has checked cover them."""
    for name in job_card_names:
        values = {"payment_mode": "Invoice Customer"}
        if customer:
            values.update(customer=customer, customer_name=organisation_name)
        frappe.db.set_value("CAW Job Card", name, values)
        _sync_job_card_balance_from_payments(name)
        _write_job_card_amendment_event(
            frappe.get_doc("CAW Job Card", name), "Converted to Invoice",
            note=f"Customer converted to Invoice Customer {organisation_name} (Convert to Invoice Customer).",
        )


def _move_payment_to_customer(payment_name, customer):
    """Re-post a walk-in's payment under the organisation's Customer, so it counts as an Invoice
    Customer's money (Payments page, day totals, statement) instead of a cash sale's. The Payments
    row keeps its amount, date, method, account, allocations and M-Pesa link; its Payment Entry is
    cancelled and an identical one posted to the new party, so Cash/Bank is untouched and only
    the Debtors party changes."""
    doc = frappe.get_doc("Payments", payment_name)
    if doc.is_corrected or doc.customer == customer:
        return False
    if _forex_tracked_deposit_account(doc.deposit_to):
        frappe.throw(
            f"Payment {doc.name} went to {doc.deposit_to}, a foreign-currency account whose FIFO cost "
            "ledger cannot be re-posted, so it can't be moved to the organisation."
        )
    old_entry = doc.payment_entry
    new_entry = old_entry
    if old_entry and frappe.db.get_value("Payment Entry", old_entry, "docstatus") == 1:
        pe = frappe.get_doc("Payment Entry", old_entry)
        pe.flags.ignore_permissions = True
        pe.cancel()
        new_entry = _post_customer_payment_entry(
            customer, doc.amount, doc.date, doc.payment_method, doc.deposit_to, doc.reference,
            is_refund=doc.payment_type == "Refund", payments_doc_name=doc.name,
        )
    frappe.db.set_value("Payments", doc.name, {"customer": customer, "payment_entry": new_entry}, update_modified=False)
    doc.add_comment(
        "Comment",
        f"Moved from {doc.customer} to {customer} when the walk-in was converted to an Invoice Customer"
        + (f"; Payment Entry {old_entry} cancelled and re-posted as {new_entry}." if new_entry != old_entry else "."),
    )
    return True


def _customer_manager_quotation_names(customer):
    """A Customer Manager entry's quotations: a walk-in's (name + phone on the shared Cash
    Customer, see get_walkin_records) or a registered customer's own."""
    if _parse_walkin_customer_key(customer):
        return get_walkin_records(customer).quotations
    if customer == SHARED_CASH_CUSTOMER_NAME:
        frappe.throw("Open the walk-in from the list — the shared Cash Customer holds many people's quotations.")
    return frappe.get_all("Quotation", filters={"quotation_to": "Customer", "party_name": customer}, pluck="name")


@frappe.whitelist()
def convert_customer_to_organisation(customer, organisation_name, kra_pin, telephone=None,
                                     contact_name=None, contact_phone=None):
    """Customer Manager's Convert to Invoice Customer: a cash customer becomes an organisation billed on
    invoice terms.

    * The customer is an Invoice Customer: a Cash Customer record is converted in place (name,
      KRA PIN, telephone); a walk-in, who has no record of their own, gets one registered (or the
      Customer already holding this KRA PIN is reused). This is the only way a Billing Type
      changes (customer_handler._assert_billing_type_unchanged).
    * Work not yet invoiced goes to invoice terms: its Job Cards switch to Invoice Customer (their
      invoices take the invoice series, list on the Invoices page and print as Invoices) and the
      deposits and payments on them count as an Invoice Customer's, not cash sales. A walk-in's
      uninvoiced quotations, Job Cards and payments move to the organisation's record.
    * Cash sales already invoiced stay cash sales — on the Cash Sales page, printed as Cash Sales,
      their money counted as cash (a walk-in's stay billed to the shared Cash Customer).
    * Other past quotations take the organisation's name, each keeping the KRA PIN and telephone
      it already had. The walk-in stays the Contact.

    Refused when an uninvoiced Job Card shows money paid that was never recorded as a payment
    (_assert_job_cards_can_go_invoice).

    First-time customers start straight on invoice terms instead: when every live quotation is
    still a Draft with no Job Card, deposit, payment or invoice, those drafts move to the
    organisation as invoice quotations (_start_as_invoice_customer) rather than being billed to it
    as cash sales."""
    from crystal_alluminium_works.customer_handler import normalize_kra_pin

    frappe.has_permission("Customer", "write", throw=True)
    frappe.has_permission("Quotation", "write", throw=True)
    organisation_name = " ".join((organisation_name or "").split())
    kra_pin = normalize_kra_pin(kra_pin)
    telephone = _clean_phone(telephone, "Telephone")
    if not organisation_name:
        frappe.throw("Organisation Name is required.")
    if not re.fullmatch(KRA_PIN_PATTERN, kra_pin or ""):
        frappe.throw(f"KRA PIN {frappe.bold(kra_pin or '(blank)')} is not valid. Expected e.g. P051209779U.")

    walkin = _parse_walkin_customer_key(customer)
    # Collected before the customer is converted: afterwards a record's quotations no longer read
    # as cash quotations (_is_cash_quotation checks the party's billing type).
    cash_quotations = [
        quotation for quotation in (frappe.get_doc("Quotation", name) for name in _customer_manager_quotation_names(customer))
        if quotation.docstatus != 2 and _is_cash_quotation(quotation)
    ]

    if _customer_has_only_drafts(customer, walkin, cash_quotations):
        return _start_as_invoice_customer(
            customer, walkin, cash_quotations, organisation_name, kra_pin, telephone, contact_name, contact_phone,
        )

    # Work already invoiced stays a cash sale: its invoices stay on Cash Sales and print as Cash
    # Sales, and the money paid for it stays cash (for a walk-in, on the shared Cash Customer the
    # invoice is billed to). Only work not yet invoiced goes to invoice terms.
    walkin_records = get_walkin_records(customer) if walkin else None
    invoiced_quotations = {q.name for q in cash_quotations if _quotation_is_invoiced(q.name)}
    if walkin:
        cash_job_cards = frappe.get_all(
            "CAW Job Card",
            filters={"name": ["in", walkin_records.job_cards or [""]], "payment_mode": "Cash Customer",
                     "status": ["!=", "Cancelled"]},
            pluck="name",
        )
    else:
        cash_job_cards = _live_cash_job_cards(customer)
    invoiced_job_cards, open_job_cards = _split_invoiced_job_cards(cash_job_cards)
    _assert_job_cards_can_go_invoice(open_job_cards)

    # 1. The customer: an Invoice Customer from here on.
    if walkin:
        contact_name = " ".join((contact_name or "").split()) or walkin.name
        contact_phone = _clean_phone(contact_phone, "Contact Phone") or walkin.phone
        registered = _register_bill_to_invoice_customer(organisation_name, kra_pin, telephone or contact_phone)
    else:
        doc = frappe.get_doc("Customer", customer)
        if doc.custom_customer_billing_type == "Invoice Customer":
            frappe.throw(f"{frappe.bold(doc.customer_name)} is already an Invoice Customer.")
        contact_name = " ".join((contact_name or "").split()) or doc.customer_name
        contact_phone = _clean_phone(contact_phone, "Contact Phone") or (doc.mobile_no or "")
        doc.customer_name = organisation_name
        doc.customer_type = "Company"
        doc.tax_id = kra_pin
        if telephone:
            doc.mobile_no = telephone
        doc.custom_customer_billing_type = "Invoice Customer"
        doc.flags.allow_billing_type_change = True
        doc.save()
        registered = {"customer": doc.name, "action": "converted",
                      "message": f"{organisation_name} is now an Invoice Customer."}
    target = registered["customer"]

    # The contact on the organisation's record, so searching the messenger's name or phone in the
    # Quotation Builder finds it (search_builder_customers looks in Customer Details).
    _add_customer_contact_note(target, contact_name, contact_phone)

    # 2. Uninvoiced Job Cards on invoice terms. A walk-in's move to the organisation's record too.
    _move_job_cards_to_invoice_terms(open_job_cards, organisation_name, customer=target if walkin else None)

    # 3. A walk-in's deposits and payments for work not yet invoiced move to the organisation, so
    # they stop counting as cash sales; a payment for an invoiced cash sale stays with it. (A Cash
    # Customer record converted in place keeps its payments; they count as cash or invoice money
    # by the Job Card they paid for — see _cash_payment_names.)
    moved_payments = []
    if walkin:
        staying_cards = set(invoiced_job_cards)
        for payment in walkin_records.payments:
            row = frappe.db.get_value("Payments", payment, ["job_card", "quotation"], as_dict=True)
            cards = set(frappe.get_all(
                "Payment Job Card Allocation", filters={"parenttype": "Payments", "parent": str(payment)}, pluck="job_card",
            ))
            if row.job_card:
                cards.add(row.job_card)
            if cards & staying_cards or (row.quotation and row.quotation in invoiced_quotations):
                continue
            if _move_payment_to_customer(payment, target):
                moved_payments.append(str(payment))

    # 4. Past quotations. A walk-in's uninvoiced ones move to the organisation as invoice
    # quotations; the rest take the organisation's name, keeping their PIN and telephone.
    renamed = []
    for quotation in cash_quotations:
        name = quotation.name
        if walkin and name not in invoiced_quotations:
            _move_quotation_to_invoice_customer(quotation, target, contact_name, contact_phone)
            renamed.append(name)
            continue
        quotation.db_set({
            "custom_bill_to_name": organisation_name,
            "custom_bill_to_pin": quotation.get("custom_bill_to_pin") or quotation.get("custom_customer_pin") or "",
            "custom_bill_to_phone": quotation.get("custom_bill_to_phone") or quotation.get("custom_customer_phone") or "",
            "custom_contact_name": quotation.get("custom_contact_name") or contact_name,
            "custom_contact_phone": quotation.get("custom_contact_phone") or contact_phone,
            "custom_converted_to_customer": target,
        })
        job_card = _resolve_job_card_for_quotation(name)
        if job_card:
            frappe.db.set_value("CAW Job Card", job_card, "customer_name", organisation_name)
        renamed.append(name)

    return {"mode": "bill_to", "registered": registered, "quotations": renamed,
            "job_cards": open_job_cards, "kept_cash": invoiced_job_cards, "payments": moved_payments}


def _customer_has_only_drafts(customer, walkin, quotations):
    """Nothing has happened yet that ties this customer to cash terms: every live quotation is a
    Draft, with no Job Card, invoice, deposit or other payment behind it."""
    for quotation in quotations:
        if quotation.docstatus != 0 or _resolve_job_card_for_quotation(quotation.name) or _quotation_is_invoiced(quotation.name):
            return False
    names = [q.name for q in quotations]
    if names and frappe.db.exists("Payments", {"quotation": ["in", names]}):
        return False
    if walkin:
        if walkin.phone and frappe.db.exists("Payments", {"customer": SHARED_CASH_CUSTOMER_NAME, "customer_phone": walkin.phone}):
            return False
    elif frappe.db.exists("Payments", {"customer": customer}) or frappe.db.exists("CAW Job Card", {"customer": customer, "status": ["!=", "Cancelled"]}):
        return False
    return True


# A quotation's Contact Person and addresses belong to its customer: ERPNext refuses to submit one
# whose Contact Person is linked to another party ("Contact Person does not belong to ..."). Cleared
# whenever a quotation changes customer (QTN-2026-60454 kept a walk-in's contact after its customer
# was switched to Hebatullah Brothers Ltd. in the Builder). The walk-in is kept in custom_contact_*.
CLEARED_PARTY_CONTACT = {
    field: None
    for field in ("contact_person", "contact_display", "contact_mobile", "contact_email",
                  "customer_address", "address_display", "shipping_address_name", "shipping_address")
}


def _move_quotation_to_invoice_customer(quotation, customer, contact_name, contact_phone):
    """A Draft cash quotation becomes an invoice quotation of `customer`. Items, prices and totals
    are left untouched (no re-save, so nothing is re-priced); the walk-in's cash details and any
    Bill To are cleared — they would otherwise print in place of the customer — and the walk-in
    is kept as the Contact."""
    details = frappe.db.get_value("Customer", customer, ["customer_name", "tax_id"], as_dict=True)
    quotation.db_set({
        "quotation_to": "Customer",
        "party_name": customer,
        "customer_name": details.customer_name,
        "custom_customer_tax_id": details.tax_id,
        "custom_customer_name": None,
        "custom_customer_phone": None,
        "custom_customer_pin": None,
        "custom_bill_to_name": None,
        "custom_bill_to_pin": None,
        "custom_bill_to_phone": None,
        "custom_contact_name": contact_name,
        "custom_contact_phone": contact_phone,
        "custom_converted_to_customer": customer,
        **CLEARED_PARTY_CONTACT,
    })


def _start_as_invoice_customer(customer, walkin, quotations, organisation_name, kra_pin, telephone,
                               contact_name, contact_phone):
    """convert_customer_to_organisation for a first-time customer (see _customer_has_only_drafts):
    the organisation becomes an Invoice Customer and the drafts move to it.

    A Cash Customer record is itself converted and renamed to the organisation (rename_doc carries
    its drafts along) — unless another Customer already holds this KRA PIN, which is then used and
    the record is left as it is. A walk-in, who has no record, gets the organisation registered."""
    from crystal_alluminium_works.customer_handler import normalize_kra_pin

    if walkin:
        contact_name = " ".join((contact_name or "").split()) or walkin.name
        contact_phone = _clean_phone(contact_phone, "Contact Phone") or walkin.phone
        target = _register_bill_to_invoice_customer(organisation_name, kra_pin, telephone or contact_phone)["customer"]
    else:
        doc = frappe.get_doc("Customer", customer)
        if doc.custom_customer_billing_type == "Invoice Customer":
            frappe.throw(f"{frappe.bold(doc.customer_name)} is already an Invoice Customer.")
        contact_name = " ".join((contact_name or "").split()) or doc.customer_name
        contact_phone = _clean_phone(contact_phone, "Contact Phone") or (doc.mobile_no or "")
        holder = frappe.db.sql(
            """SELECT name FROM `tabCustomer`
               WHERE UPPER(REPLACE(TRIM(IFNULL(tax_id, '')), ' ', '')) = %(pin)s AND name NOT IN (%(shared)s, %(this)s)
               ORDER BY creation LIMIT 1""",
            {"pin": normalize_kra_pin(kra_pin), "shared": SHARED_CASH_CUSTOMER_NAME, "this": doc.name},
        )
        if holder:
            target = _register_bill_to_invoice_customer(organisation_name, kra_pin, telephone)["customer"]
        else:
            doc.customer_name = organisation_name
            doc.customer_type = "Company"
            doc.tax_id = kra_pin
            if telephone:
                doc.mobile_no = telephone
            doc.custom_customer_billing_type = "Invoice Customer"
            doc.flags.allow_billing_type_change = True
            doc.save()
            target = doc.name
            if organisation_name != doc.name and not frappe.db.exists("Customer", organisation_name):
                target = frappe.rename_doc("Customer", doc.name, organisation_name, force=True)

    _add_customer_contact_note(target, contact_name, contact_phone)
    moved = []
    for quotation in quotations:
        quotation.reload()  # a rename above re-pointed party_name
        _move_quotation_to_invoice_customer(quotation, target, contact_name, contact_phone)
        moved.append(quotation.name)

    target_name = frappe.db.get_value("Customer", target, "customer_name") or target
    return {
        "mode": "invoice_start",
        "registered": {"customer": target, "action": "invoice_start",
                       "message": f"{target_name} starts as an Invoice Customer."},
        "quotations": moved,
    }


def _sync_quotation_bill_to_from_job_card(quotation_doc, customer_doc, payment_mode, job_card,
                                          previous_name, previous_pin):
    """The Job Card modals' Customer Name / PIN are what the invoice should carry, but the
    invoice copies them from the quotation — so a cash Job Card saved under a name or PIN other
    than the walk-in's own sets the quotation's Bill To (and saving the walk-in's own clears it)."""
    from crystal_alluminium_works.customer_handler import normalize_kra_pin

    if payment_mode != "Cash Customer" or customer_doc.name != quotation_doc.party_name:
        return
    if not _is_cash_quotation(quotation_doc):
        return

    walkin_name, walkin_pin = _quotation_walkin_identity(quotation_doc)
    name = " ".join((job_card.customer_name or "").split()) or walkin_name
    pin = normalize_kra_pin(job_card.customer_pin)
    if name.lower() == walkin_name.lower() and pin == walkin_pin:
        name, pin = "", ""

    current = ((quotation_doc.get("custom_bill_to_name") or "").strip(), normalize_kra_pin(quotation_doc.get("custom_bill_to_pin")))
    if name.lower() == current[0].lower() and pin == current[1]:
        return
    if _quotation_is_invoiced(quotation_doc.name):
        # A card whose name already differed from the quotation before Bill To existed must still
        # take payments; refuse only an actual edit of the name/PIN in this save.
        edited = (job_card.customer_name or "").strip() != (previous_name or "").strip() or pin != normalize_kra_pin(previous_pin)
        if job_card.get("__islocal") or not edited:
            return
    _apply_quotation_bill_to(quotation_doc, name, pin, job_card=job_card)


@frappe.whitelist()
def create_job_card_from_quotation(quotation, customer, customer_name=None, payment_mode=None,
                                   payment_option=None, customer_pin=None, phone_number=None, quotation_amount=0,
                                   payment_amount=0, balance_amount=None):
    if not quotation or not frappe.db.exists("Quotation", quotation):
        frappe.throw("Please select a valid Quotation.")
    if not customer or not frappe.db.exists("Customer", customer):
        frappe.throw("Please select a valid Customer.")

    quotation_doc = frappe.get_doc("Quotation", quotation)
    customer_doc = frappe.get_doc("Customer", customer)
    payment_mode = "Cash Customer" if (payment_mode or "").strip().lower() in ("cash", "cash customer") else "Invoice Customer"
    # The customer's Billing Type decides cash vs invoice. The Job Card's mode decides which page
    # its invoice lists on (Invoices / Cash Sales) while the Billing Type picks the invoice series
    # (sales_invoice_handler), so a mismatch puts a cash-numbered invoice on the Invoices page.
    billing_type = customer_doc.get("custom_customer_billing_type")
    # A Job Card keeps the terms it was created on: a cash sale already invoiced when its customer
    # was converted to invoice terms stays cash (convert_customer_to_organisation), and still takes
    # cash top-ups here.
    existing_card = _resolve_job_card_for_quotation(quotation_doc.name)
    keeps_own_terms = bool(existing_card) and frappe.db.get_value("CAW Job Card", existing_card, "payment_mode") == payment_mode
    if billing_type in ("Cash Customer", "Invoice Customer") and billing_type != payment_mode and not keeps_own_terms:
        frappe.throw(
            f"{frappe.bold(customer_doc.customer_name or customer_doc.name)} is registered as a "
            f"{billing_type}, so this Job Card must use Payment Mode {frappe.bold(billing_type)}. "
            "Change the customer's Billing Type first if they should be billed differently.",
            title="Payment Mode doesn't match Billing Type",
        )
    payment_option = (payment_option or "").strip()
    if payment_option.lower() == "bank":  # legacy coarse value → real Mode of Payment
        payment_option = "Bank Transfer i.e RTGS, TT"
    if payment_option not in JOB_CARD_PAYMENT_OPTIONS:
        payment_option = JOB_CARD_PAYMENT_OPTIONS[0]
    quotation_amount = _round_job_card_amount(quotation_amount or _get_quotation_display_total(quotation_doc) or 0)
    payment_amount = _round_job_card_amount(payment_amount)
    # Resolve across the amendment chain so an amended quotation still finds and reuses
    # the original Job Card (its name stays stable; only its `quotation` link re-points).
    existing_job_card = _resolve_job_card_for_quotation(quotation_doc.name)

    # Job Cards are numbered by their own series (JC-2026-00001), independent of the quotation.
    if existing_job_card:
        job_card = frappe.get_doc("CAW Job Card", existing_job_card)
    else:
        job_card = frappe.new_doc("CAW Job Card")
        job_card.quotation = quotation_doc.name
        job_card.status = "Draft"

    if not job_card.get("__islocal"):
        _assert_job_card_not_frozen(job_card)

    # Swap charges (invoice items swapped for dearer ones, swap_invoice_items) are owed on top of
    # the quotation. The modal sends either the quotation total or the card's own amount (which
    # already carries them), so rebuild it from the quotation rather than trust either.
    swap_charges = _round_job_card_amount(job_card.get("swap_charges") or 0)
    if swap_charges:
        quotation_amount = _round_job_card_amount(_get_quotation_display_total(quotation_doc) + swap_charges)

    # Create/Edit Job Card is where a Cash Customer's payment_amount/balance_amount (and Payment
    # History) changes, besides Payments-page allocations (_apply_cash_job_card_receipt).
    # Invoices — partial or full — only ever track released items, never payments, for
    # either customer type, so this must stay open for
    # further deposits even after a Sales Invoice already exists; otherwise a cash customer
    # who hadn't fully paid before their first release could never reach a zero balance.
    #
    # Invoice customers' money is recorded through the Payments page instead (see
    # record_customer_payment / _sync_job_card_balance_from_payments) — never through this
    # endpoint, and never through an invoice.
    if not job_card.get("__islocal") and payment_amount > 0 and payment_mode != "Cash Customer":
        frappe.throw("Payments for invoice customers are recorded on the Payments page, not the Job Card.")

    outstanding = _get_job_card_outstanding_balance(job_card, quotation_amount)
    # Paid-to-date from the exact outstanding, so a card settled a few cents short keeps its
    # real receipts; only what's left to collect drops the cents.
    paid_to_date = 0 if job_card.get("__islocal") else _round_job_card_amount(quotation_amount - outstanding)
    payment_limit = _settled_balance(outstanding)

    # Money may already be on file for this customer as unallocated credit — a deposit taken
    # against this quotation before the Job Card existed, or any other General Payment never
    # pinned to a job card. Apply it here instead of asking staff to collect it twice — for
    # both customer types now: an invoice customer never pays *through* this endpoint (their
    # payment_amount/balance still come only from real Payments-page allocations, kept in sync
    # by _sync_job_card_balance_from_payments), but their existing advance is real money too and
    # staff still need to see, upfront, what it actually leaves to invoice — so it gets applied
    # here exactly like a cash customer's, via the same _draw_advance_pool draw-down below.
    #
    # The pool is customer-wide, the same scope Save Payment draws on (_apply_customer_advance
    # / get_customer_unallocated_credit), so the "Customer advance" figure the Create Job Card
    # modal shows is the figure that actually gets spent.
    #
    # Scoped to this walk-in's own phone_number when the shared Cash Customer record is in
    # play (see _get_customer_credit_payments) — otherwise this would spend whichever unrelated
    # walk-in's deposit happened to be oldest on the shared record's Payments.
    customer_credit, credit_payments = _get_customer_credit_payments(
        customer=customer_doc.name, customer_phone=phone_number or None
    )
    available_credit = _round_job_card_amount(customer_credit)
    credit_to_apply = min(available_credit, max(payment_limit - payment_amount, 0))

    # Spend this quotation's own deposit before any other credit. It's the same pot of money
    # either way, but a deposit taken against this quotation is what staff expect to see land
    # on its Job Card — and it's what the stranded-credit warning below reports on.
    credit_pool = _order_credit_pool_quotation_first(credit_payments, quotation_doc.name)
    quotation_credit = min(
        _round_job_card_amount(get_quotation_deposit_credit(quotation_doc.name).get("credit") or 0),
        available_credit,
    )

    if payment_amount < 0:
        frappe.throw("Payment amount cannot be less than zero.")
    if job_card.get("__islocal") and payment_mode == "Cash Customer":
        if payment_amount <= 0 and credit_to_apply <= 0:
            frappe.throw("Please enter a payment amount to create a job card for a cash customer.")
    if payment_amount > payment_limit:
        frappe.throw(f"Payment amount cannot exceed the current balance amount of {frappe.utils.fmt_money(payment_limit)}.")

    total_payment_amount = _round_job_card_amount(payment_amount + credit_to_apply)
    balance_amount = _settled_balance(payment_limit - total_payment_amount)
    paid_amount = _round_job_card_amount(paid_to_date + total_payment_amount)

    previous_customer_name, previous_customer_pin = job_card.customer_name, job_card.customer_pin
    job_card.quotation = quotation_doc.name
    job_card.customer = customer_doc.name
    job_card.customer_name = customer_name or customer_doc.customer_name or customer_doc.name
    job_card.payment_mode = payment_mode
    job_card.payment_option = payment_option
    job_card.customer_pin = customer_pin if customer_pin is not None else (customer_doc.get("tax_id") or "")
    job_card.phone_number = phone_number if phone_number is not None else (customer_doc.get("mobile_no") or customer_doc.get("phone") or customer_doc.get("primary_mobile_no") or "")
    job_card.quotation_amount = quotation_amount
    job_card.payment_amount = paid_amount
    job_card.balance_amount = balance_amount

    # Payment History shows how this save's money was really paid: the new payment's method
    # and the methods of whatever advance it draws, e.g. "Cash + Paybill (advance)". A cash
    # Job Card funded by advance alone took no payment here, so its payment_option says
    # "Advance" rather than whichever method the modal happened to default to.
    advance_methods = _advance_methods_drawn(credit_pool, credit_to_apply)
    history_parts = [payment_option] if payment_amount > 0.0001 else []
    if advance_methods:
        history_parts.append(f"{' / '.join(advance_methods)} (advance)")
    if history_parts:
        job_card.flags.history_payment_option = " + ".join(history_parts)
    if payment_amount <= 0.0001 and credit_to_apply > 0.0001:
        # Funded by advance alone: show the method the advance was actually paid by.
        job_card.payment_option = advance_methods[0] if len(advance_methods) == 1 else "Advance"

    is_new_job_card = bool(job_card.get("__islocal"))

    # Account controls (credit_control.py): an account on hold takes no new work, and an On account
    # customer's new or enlarged job card must fit within the account limit. Only the increase
    # counts — the card's existing balance is already part of what the customer owes.
    from crystal_alluminium_works.credit_control import (
        CHECKPOINT_JOB_CARD,
        PAYMENT_MUST_CLEAR,
        assert_credit_ok,
        get_customer_term,
    )

    previous_amount = 0 if is_new_job_card else _round_job_card_amount(
        frappe.db.get_value("CAW Job Card", job_card.name, "quotation_amount")
    )
    if is_new_job_card or quotation_amount > previous_amount:
        assert_credit_ok(
            customer_doc.name,
            CHECKPOINT_JOB_CARD,
            extra_amount=quotation_amount - previous_amount,
            quotation=quotation_doc.name,
            job_card=None if is_new_job_card else job_card.name,
        )
    if is_new_job_card or not job_card.get("account_term"):
        job_card.account_term = get_customer_term(customer_doc.name) if payment_mode == "Invoice Customer" else PAYMENT_MUST_CLEAR

    _sync_quotation_bill_to_from_job_card(
        quotation_doc, customer_doc, payment_mode, job_card, previous_customer_name, previous_customer_pin
    )

    if is_new_job_card:
        job_card.insert(ignore_permissions=True)
    else:
        job_card.save(ignore_permissions=True)

    if credit_to_apply > 0.0001:
        # paid_amount above already counts this draw.
        _draw_advance_pool(credit_pool, job_card.name, credit_to_apply, apply_to_cash_cards=False)

    # credit_to_apply is capped at what this Job Card can absorb, so a deposit bigger than the
    # quotation leaves a remainder behind. It stays as the customer's advance (visible on
    # Customer Manager) rather than going missing — but this is the moment it becomes stranded,
    # so name it instead of letting staff discover it later.
    #
    # Reported on this quotation's own deposit, not on the whole customer-wide pool: unrelated
    # credit sitting on the customer isn't news, and warning about it on every Job Card would
    # train staff to dismiss the message that does matter. Since the deposit is drawn first
    # (see credit_pool), whatever it didn't cover is exactly what's left stranded of it.
    deposit_applied = min(quotation_credit, credit_to_apply)
    stranded_credit = _round_job_card_amount(quotation_credit - deposit_applied)
    if stranded_credit > 0.0001:
        frappe.msgprint(
            f"{frappe.utils.fmt_money(deposit_applied)} of the deposit went to this Job Card. "
            f"The remaining {frappe.utils.fmt_money(stranded_credit)} stays as "
            f"{job_card.customer_name or job_card.customer}'s credit — refund it, or leave it "
            "to fund another job.",
            title="Deposit is more than this Job Card needs",
            indicator="orange",
        )

    _mark_quotation_as_converted(quotation_doc.name)

    return job_card.name


def _advance_methods_drawn(pool, amount_to_apply):
    """Payment methods of the advance Payments that _draw_advance_pool will draw on for
    amount_to_apply (same order, nothing mutated), deduplicated in draw order."""
    remaining = flt(amount_to_apply)
    names = []
    for row in pool:
        if remaining <= 0.0001:
            break
        take = min(flt(row["unallocated"]), remaining)
        if take > 0.0001:
            names.append(row["name"])
            remaining -= take
    if not names:
        return []
    # Payments.name is an int; pool rows may carry it as a str.
    method_by_payment = {
        str(name): method
        for name, method in frappe.get_all(
            "Payments", filters={"name": ["in", names]}, fields=["name", "payment_method"], as_list=True
        )
    }
    methods = []
    for name in names:
        method = method_by_payment.get(str(name)) or "Advance"
        if method not in methods:
            methods.append(method)
    return methods


def _draw_advance_pool(pool, job_card_name, amount_to_apply, apply_to_cash_cards=True):
    """Allocate amount_to_apply of unallocated advance from `pool` (an oldest-first list of
    {"name", "unallocated"} Payments rows, mutated in place as it's drawn down) onto
    job_card_name — pinning it exactly as staff would by hand via Set Payment Allocations,
    but adding to each payment's existing allocations rather than replacing them, since a
    deposit could in principle already be partly split across other job cards."""
    remaining = flt(amount_to_apply)
    for row in pool:
        if remaining <= 0.0001:
            break
        take = min(flt(row["unallocated"]), remaining)
        if take <= 0.0001:
            continue
        payment_doc = frappe.get_doc("Payments", row["name"])
        existing = [{"job_card": alloc.job_card, "amount": flt(alloc.amount)} for alloc in (payment_doc.allocations or [])]
        _set_payment_allocations(
            row["name"], json.dumps(existing + [{"job_card": job_card_name, "amount": take}]),
            apply_to_cash_cards=apply_to_cash_cards,
        )
        row["unallocated"] = flt(row["unallocated"]) - take
        remaining -= take


def _order_credit_pool_quotation_first(credit_payments, quotation):
    """Copy of a `_get_customer_credit_payments` pool reordered so Payments tagged to
    `quotation` (its whole amendment chain) come first, each group still oldest-first.

    Both groups are the same customer-wide credit and spend identically; the ordering just
    decides which rows get pinned to the Job Card when only part of the pool is drawn, and a
    deposit taken against this quotation is the one staff expect to see land on it. Values are
    taken from the single customer-wide computation, never merged with a separately-computed
    quotation-scoped list, so refund netting can't be counted under two different scopes."""
    quotation_chain = _resolve_quotation_chain(quotation) or [quotation]
    tagged = {
        str(name)
        for name in frappe.get_all("Payments", filters={"quotation": ["in", quotation_chain]}, pluck="name")
    }
    pool = [dict(row) for row in credit_payments]
    # Stable sort — oldest-first ordering survives inside each group.
    pool.sort(key=lambda row: 0 if str(row["name"]) in tagged else 1)
    return pool


def _apply_customer_advance(customer, cleaned_allocations, customer_phone=None):
    """Draw down this customer's existing unallocated advance/credit (oldest Payments first,
    customer-wide — same scope as get_customer_unallocated_credit) against the given job-card
    allocation rows before any new money is collected. The Create Payment dialog's own
    "Customer advance" note shows staff this same figure live, so Save Payment honours it
    instead of quietly asking for money that's already on file.

    `customer_phone` narrows this to one Cash Customer walk-in — see
    _get_customer_credit_payments — so this can't draw down a different walk-in's deposit just
    because they share the one Cash Customer record.

    Returns (remaining_allocations, advance_applied): remaining_allocations holds only the
    shortfall still needing a fresh Payments/Payment Entry for each row (a row fully covered
    by advance is dropped); advance_applied is how much of the existing credit was used."""
    credit, advance_payments = _get_customer_credit_payments(customer=customer, customer_phone=customer_phone)
    pool = [dict(row) for row in advance_payments]
    remaining_credit = flt(credit)
    remaining_rows = []
    advance_applied = 0

    for row in cleaned_allocations:
        need = flt(row["amount"])
        take = min(remaining_credit, need)
        if take > 0.0001:
            _draw_advance_pool(pool, row["job_card"], take)
            remaining_credit -= take
            advance_applied += take
            need -= take
        need = _round_job_card_amount(need)
        if need > 0.0001:
            remaining_rows.append({"job_card": row["job_card"], "amount": need})

    return remaining_rows, _round_job_card_amount(advance_applied)


@frappe.whitelist()
def get_job_cards_page(search=None, status=None, page=1, page_length=30):
    page = max(frappe.utils.cint(page or 1), 1)
    page_length = min(max(frappe.utils.cint(page_length or 30), 1), 100)
    start = (page - 1) * page_length

    filters = {}
    if status and status != "All":
        filters["status"] = status

    or_filters = None
    search = (search or "").strip()
    if search:
        like = f"%{search}%"
        or_filters = [
            ["CAW Job Card", "name", "like", like],
            ["CAW Job Card", "quotation", "like", like],
            ["CAW Job Card", "customer", "like", like],
            ["CAW Job Card", "customer_name", "like", like],
        ]

    rows = frappe.get_list(
        "CAW Job Card",
        filters=filters,
        or_filters=or_filters,
        fields=[
            "name",
            "quotation",
            "customer",
            "customer_name",
            "payment_mode",
            "payment_option",
            "quotation_amount",
            "payment_amount",
            "balance_amount",
            "status",
            "creation",
        ],
        order_by="creation desc",
        start=start,
        page_length=page_length,
    )

    count_result = frappe.get_all(
        "CAW Job Card",
        filters=filters,
        or_filters=or_filters,
        fields=[{"COUNT": "name", "as": "total_count"}],
    )
    total_count = (count_result[0].total_count if count_result else 0) or 0

    return {
        "rows": rows,
        "page": page,
        "page_length": page_length,
        "total_count": total_count,
        "has_next": start + len(rows) < total_count,
    }


@frappe.whitelist()
def get_job_card_detail(name):
    if not name or not frappe.db.exists("CAW Job Card", name):
        frappe.throw("Please select a valid Job Card.")

    job_card = frappe.get_doc("CAW Job Card", name)
    quotation = None
    if job_card.quotation and frappe.db.exists("Quotation", job_card.quotation):
        quotation = frappe.get_doc("Quotation", job_card.quotation)
    pending_jc_rows = _rows_pending_jc_operations(job_card, quotation) if quotation else []

    # Show payment events (amount_paid > 0) plus amendment lifecycle events, which may
    # carry a zero or negative amount. Every change_type written by
    # _write_job_card_amendment_event must be listed here — a correction or a deleted payment
    # that reduced the paid figure carries a NEGATIVE amount_paid, so without its type on this
    # list it would be filed in history and then never shown, which is precisely the case an
    # audit trail exists for.
    history = frappe.get_all(
        "CAW Job Card History",
        filters={"job_card": job_card.name},
        or_filters=[
            ["amount_paid", ">", 0],
            ["change_type", "in", ["Quotation Amended", "Invoice Cancelled", "Invoice Amended",
                                   "Refunded", "Cancelled", "Payment Corrected", "Payment Deleted"]],
        ],
        fields=[
            "name",
            "change_type",
            "changed_by",
            "creation",
            "payment_mode",
            "payment_option",
            "amount_paid",
            "payment_amount",
            "balance_amount",
            "status",
            "note",
        ],
        order_by="creation desc",
        limit_page_length=0,
    )

    sales_invoices = []
    if job_card.quotation:
        quotation_chain = _resolve_quotation_chain(job_card.quotation) or [job_card.quotation]
        sales_invoices = frappe.get_all(
            "Sales Invoice",
            filters={"custom_source_quotation": ["in", quotation_chain]},
            fields=["name", "status", "docstatus", "amended_from", "custom_is_partial"],
            order_by="creation desc",
            limit_page_length=0,
        )

    released_items = frappe.get_all(
        "CAW Job Card Release",
        filters={"job_card": job_card.name},
        fields=[
            "name",
            "sales_invoice",
            "quotation_item",
            "item_code",
            "item_name",
            "category",
            "qty_released",
            "uom",
            "amount",
            "is_partial",
            "changed_by",
            "creation",
        ],
        order_by="creation desc",
        limit_page_length=0,
    )

    if released_items and quotation:
        full_qty_by_row = {
            row.name: _get_partial_row_native_full(row) for row in quotation.items
        }
        # Running balance per item: full qty minus cumulative qty released so far,
        # walked oldest-to-newest since `qty_released` on each entry is per-event, not cumulative.
        cumulative_by_row = {}
        for entry in sorted(released_items, key=lambda e: e.creation):
            row_name = entry.quotation_item
            full_qty = full_qty_by_row.get(row_name)
            if full_qty is None:
                entry["balance_qty"] = None
                continue
            cumulative_by_row[row_name] = cumulative_by_row.get(row_name, 0) + flt(entry.qty_released)
            entry["balance_qty"] = full_qty - cumulative_by_row[row_name]

    stock_deductions = []
    import json

    # 1. Fetch "Saved" (planned but not yet deducted) sheets from job_card.custom_sheet_consumption_json
    if job_card.custom_sheet_consumption_json:
        try:
            saved_data = json.loads(job_card.custom_sheet_consumption_json)
            # Map quotation_item to item_code/uom
            item_map = {item.name: item for item in quotation.items} if quotation else {}
            for row_name, sheets in saved_data.items():
                item = item_map.get(row_name)
                sheets = _real_sheets(sheets)
                if not item or not sheets:
                    continue
                
                is_laminated = frappe.db.get_value("Item", item.item_code, "custom_glass_type") == "Laminated"
                repack_entry_name = ""
                repack_posting_date = ""
                repack_posting_time = ""
                
                if is_laminated:
                    se_doc = frappe.db.get_value(
                        "Stock Entry",
                        {"remarks": ["like", f"%Repacked for CAW Job Card: {job_card.name} Row: {row_name}%"], "docstatus": 1},
                        ["name", "posting_date", "posting_time"], as_dict=True
                    )
                else:
                    se_doc = frappe.db.get_value(
                        "Stock Entry",
                        {"remarks": ["like", f"%Deducted for CAW Job Card: {job_card.name} Row: {row_name}%"], "docstatus": 1},
                        ["name", "posting_date", "posting_time"], as_dict=True
                    )
                
                if se_doc:
                    repack_entry_name = se_doc.name
                    repack_posting_date = str(se_doc.posting_date)
                    repack_posting_time = str(se_doc.posting_time)

                # Group sheets by item_consumed
                sheets_by_item = {}
                for sheet in sheets:
                    itm = sheet.get("item_consumed") or item.item_code
                    if itm not in sheets_by_item:
                        sheets_by_item[itm] = []
                    sheets_by_item[itm].append(sheet)

                configs = frappe.cache().get_value("glass_sheet_configs") or []
                if not configs:
                    configs = get_glass_sheet_configs()

                for itm, itm_sheets in sheets_by_item.items():
                    sft_release_qty = 0
                    sheets_str = ", ".join([_format_consumed_sheet(s) for s in itm_sheets])
                    for sheet in itm_sheets:
                        sft_release_qty += _consumed_sheet_qty(sheet, configs, itm)
                    is_piece_item = any(_is_toughened_piece_entry(s, itm) for s in itm_sheets)

                    stock_deductions.append({
                        "name": repack_entry_name,
                        "posting_date": repack_posting_date,
                        "posting_time": repack_posting_time,
                        "saved_on": str(job_card.modified),
                        "quotation_item_code": item.item_code,
                        "quotation_item_name": item.item_name or item.item_code,
                        "item_code": itm,
                        "qty": sft_release_qty,
                        "uom": "Pcs" if is_piece_item else "SFT",
                        "sheets_consumed": sheets_str,
                        "sheets": [_consumed_sheet_row(s, itm) for s in itm_sheets],
                        "status": "Deducted" if repack_entry_name else "Saved",
                        "category": "Glass",
                        "is_cutoff": all(_is_cutoff_sheet(s) for s in itm_sheets),
                    })
        except Exception:
            pass
        stock_deductions = _collapse_cutoff_deductions(stock_deductions)

    # 2. Fetch "Deducted" items from Stock Entries, across every product category
    # Build a lookup: deducted item_code → quotation item_code/name/category via CAW Job Card Release
    job_card_releases = frappe.get_all(
        "CAW Job Card Release",
        filters={"job_card": job_card.name},
        fields=["item_code", "item_name", "category"],
        limit_page_length=0,
    )
    # Map deducted item_code → quotation item (first match wins)
    release_map = {}
    for rel_row in job_card_releases:
        if rel_row.item_code and rel_row.item_code not in release_map:
            release_map[rel_row.item_code] = {
                "quotation_item_code": rel_row.item_code,
                "quotation_item_name": rel_row.item_name or rel_row.item_code,
                "category": rel_row.category or "",
            }
    entries = frappe.get_all(
        "Stock Entry",
        filters=[
            ["remarks", "like", f"%Deducted for CAW Job Card: {name}%"],
            ["remarks", "not like", "%Row:%"],
            ["docstatus", "=", 1]
        ],
        fields=["name", "posting_date", "posting_time"]
    )
    for entry in entries:
        st_items = frappe.get_all(
            "Stock Entry Detail",
            filters={"parent": entry.name},
            fields=["item_code", "qty", "uom", "description"]
        )
        for item in st_items:
            sheets_str = ""
            sheets_rows = []
            if item.description and "Sheets Consumed: " in item.description:
                idx = item.description.find("Sheets Consumed: ") + len("Sheets Consumed: ")
                raw_json = item.description[idx:].strip()
                if "\n" in raw_json:
                    raw_json = raw_json.split("\n")[0].strip()
                try:
                    sheets_data = json.loads(raw_json)
                    if isinstance(sheets_data, list):
                        sheets_str = ", ".join([_format_consumed_sheet(s) for s in sheets_data])
                        sheets_rows = [_consumed_sheet_row(s, item.item_code) for s in sheets_data]
                    else:
                        sheets_str = raw_json
                except Exception:
                    sheets_str = raw_json

            rel = release_map.get(item.item_code, {})
            stock_deductions.append({
                "name": entry.name,
                "posting_date": str(entry.posting_date),
                "posting_time": str(entry.posting_time),
                "saved_on": "",
                "quotation_item_code": rel.get("quotation_item_code", item.item_code),
                "quotation_item_name": rel.get("quotation_item_name", ""),
                "item_code": item.item_code,
                "qty": frappe.utils.flt(item.qty),
                "uom": item.uom or "",
                "sheets_consumed": sheets_str,
                "sheets": sheets_rows,
                "status": "Deducted",
                "category": rel.get("category", ""),
            })

    return {
        "job_card": {
            "name": job_card.name,
            "quotation": job_card.quotation,
            "customer": job_card.customer,
            "customer_name": job_card.customer_name,
            "payment_mode": job_card.payment_mode,
            "payment_option": job_card.payment_option,
            "customer_pin": job_card.customer_pin,
            "phone_number": job_card.phone_number,
            "quotation_amount": job_card.quotation_amount,
            "payment_amount": job_card.payment_amount,
            "balance_amount": job_card.balance_amount,
            "status": job_card.status,
            "creation": job_card.creation,
            "modified": job_card.modified,
            "custom_sheet_consumption_json": job_card.custom_sheet_consumption_json,
            # Account term the job runs on, and why Accounts changed it for this job (credit_control.py).
            "account_term": job_card.account_term,
            "term_override_reason": job_card.term_override_reason,
            # Rows the Partial Invoice dialog must hold at 0 until JC Operations is done.
            "jc_operations_pending_rows": [row.name for row in pending_jc_rows],
            # The Sheet-mode ones among them, which "Skip all sheets" can clear in one go.
            "jc_operations_pending_sheet_rows": [row.name for row in pending_jc_rows if _is_tracked_sheet_row(row)],
        },
        "quotation": {
            "name": quotation.name,
            "transaction_date": quotation.transaction_date,
            "valid_till": quotation.valid_till,
            "status": quotation.status,
            "currency": quotation.currency,
            "grand_total": quotation.grand_total,
            "rounded_total": quotation.rounded_total,
            "has_releasable_items": _quotation_has_releasable_items(quotation),
            # Something can go out on a Partial Invoice right now, i.e. a releasable row that
            # isn't waiting on JC Operations.
            "has_releasable_items_ready": _quotation_has_releasable_items(
                quotation, exclude_rows={row.name for row in pending_jc_rows}
            ),
            "items": [
                {
                    "name": item.name,
                    "item_code": item.item_code,
                    "item_name": item.item_name,
                    "qty": item.qty,
                    "uom": item.uom,
                    "custom_product_category": item.custom_product_category,
                    "custom_glass_sale_mode": item.custom_glass_sale_mode,
                    "custom_numbering": item.custom_numbering,
                    "custom_glass_type": frappe.db.get_value("Item", item.item_code, "custom_glass_type")
                }
                for item in quotation.items
            ]
        } if quotation else None,
        "history": history,
        "sales_invoices": sales_invoices,
        "released_items": released_items,
        "stock_deductions": stock_deductions,
        "quotation_amendment_pending": _job_card_quotation_amendment_pending(job_card),
        "invoice_amendment_pending": _job_card_invoice_amendment_pending(job_card),
        "invoices_awaiting_amendment": _job_card_invoices_awaiting_amendment(job_card),
    }


@frappe.whitelist()
def get_job_card_cancel_eligibility(job_card_name):
    if not job_card_name or not frappe.db.exists("CAW Job Card", job_card_name):
        return {"can_cancel": False, "reasons": ["Job Card not found."], "needs_refund": False, "refund_amount": 0}

    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    reasons = []

    if job_card.status == "Cancelled":
        reasons.append("This Job Card is already cancelled.")

    if job_card.quotation:
        quotation_chain = _resolve_quotation_chain(job_card.quotation) or [job_card.quotation]
        if frappe.db.exists(
            "Sales Invoice", {"custom_source_quotation": ["in", quotation_chain], "docstatus": 1}
        ):
            reasons.append("A Sales Invoice has already been raised from this Job Card.")

    if frappe.db.exists("CAW Job Card Release", {"job_card": job_card.name}):
        reasons.append("Items have already been released against this Job Card.")

    if frappe.db.exists(
        "Stock Entry",
        [["remarks", "like", f"%for CAW Job Card: {job_card.name}%"], ["docstatus", "=", 1]],
    ):
        reasons.append("Stock has already been deducted for this Job Card.")

    reasons = list(dict.fromkeys(reasons))
    refund_amount = _round_job_card_amount(job_card.payment_amount)
    needs_refund = refund_amount > 0
    return {
        # A recorded payment is no longer a hard block — it's surfaced to the caller
        # (needs_refund/refund_amount) so the UI can offer a choice: cancel and refund it,
        # or cancel and leave it recorded, the same way amending a Quotation leaves its
        # deposit sitting rather than forcing a refund up front.
        "can_cancel": not reasons,
        "reasons": reasons,
        "needs_refund": needs_refund,
        "refund_amount": refund_amount,
    }


def _release_job_card_payment_allocations(job_card_name):
    """Free every real Payments allocation pinned to job_card_name back to the customer's
    unallocated advance/credit, and return the total released.

    Covers both explicit `Payment Job Card Allocation` rows (an invoice customer's own
    payment, or a cash customer's deposit drawn from the advance pool via
    _draw_advance_pool) and legacy single-field Payments (job_card set directly, no
    allocation rows) — see _get_job_card_allocated_payments for the same two shapes.
    Reused for cancelling a Job Card without a refund, so that money doesn't get stranded,
    unusable, against a Job Card that will never be fulfilled — it becomes ordinary
    unallocated advance/credit instead, visible and spendable on the customer's next
    quotation/job card exactly like any other deposit (see _get_customer_credit_payments).

    A raw amount typed straight into Create/Edit Job Card by a Cash Customer has no
    Payments doc behind it at all, so there's nothing here to release for it.

    Refund-type Payments are skipped entirely: a Refund's own allocation row records which
    job card it paid back, already netted out of the credit pool by
    _get_customer_credit_payments — unpinning it here would misrepresent already-refunded
    money as fresh spendable credit."""
    released_total = 0

    allocation_rows = frappe.get_all(
        "Payment Job Card Allocation",
        filters={"job_card": job_card_name, "parenttype": "Payments"},
        fields=["parent"],
    )
    payments_with_allocations = {str(row.parent) for row in allocation_rows}
    for payment_name in payments_with_allocations:
        payment_doc = frappe.get_doc("Payments", payment_name)
        if payment_doc.payment_type == "Refund":
            continue
        remaining = []
        for row in payment_doc.allocations or []:
            if row.job_card == job_card_name:
                released_total += flt(row.amount)
            else:
                remaining.append({"job_card": row.job_card, "amount": flt(row.amount)})
        # The card is being cancelled; its own paid figure stays as the record of what it took.
        _set_payment_allocations(payment_name, json.dumps(remaining), apply_to_cash_cards=False)

    # Legacy single-field payments: the whole payment was implicitly "allocated" to the one
    # job card named directly on it, with no allocation rows at all.
    legacy_payments = frappe.get_all(
        "Payments",
        filters={
            "job_card": job_card_name,
            "name": ["not in", list(payments_with_allocations) or [""]],
            "payment_type": ["!=", "Refund"],
            "is_corrected": 0,
        },
        fields=["name", "amount"],
    )
    for payment in legacy_payments:
        released_total += flt(payment.amount)
        _set_payment_allocations(payment.name, "[]", apply_to_cash_cards=False)

    return _round_job_card_amount(released_total)


@frappe.whitelist()
def cancel_job_card(job_card_name):
    """Cancel a Job Card without demanding a refund first. Any money actually collected
    through the Payments page — an invoice customer's own payment, or a cash customer's
    deposit drawn from their advance pool — is released back to the customer's unallocated
    advance/credit rather than left stranded against a dead Job Card; see
    _release_job_card_payment_allocations. A raw amount typed straight into Create/Edit Job
    Card by a Cash Customer has no Payments doc behind it, so it simply lapses with the
    cancellation — the same way Amend Quotation leaves a cancelled Quotation's own numbers
    behind rather than reversing them.

    A caller wanting the money refunded to the customer instead records a refund first (see
    open_job_card_refund_modal on the client) and then calls this."""
    eligibility = get_job_card_cancel_eligibility(job_card_name)
    if eligibility["reasons"]:
        frappe.throw("Cannot cancel this Job Card: " + " ".join(eligibility["reasons"]))

    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    refund_amount = eligibility["refund_amount"]
    job_card.status = "Cancelled"
    job_card.flags.ignore_permissions = True
    job_card.save(ignore_permissions=True)

    released = _release_job_card_payment_allocations(job_card.name)
    lapsed = _round_job_card_amount(refund_amount - released)

    note_parts = []
    if released > 0.0001:
        note_parts.append(
            f"{frappe.utils.fmt_money(released)} released back to "
            f"{job_card.customer_name or job_card.customer}'s unallocated advance/credit."
        )
    if lapsed > 0.0001:
        note_parts.append(
            f"{frappe.utils.fmt_money(lapsed)} had no Payments record behind it and lapsed "
            "with the cancellation."
        )
    _write_job_card_amendment_event(job_card, "Cancelled", note=" ".join(note_parts) or None)

    if released > 0.0001:
        frappe.msgprint(
            f"{frappe.utils.fmt_money(released)} has been released back to "
            f"{job_card.customer_name or job_card.customer}'s advance/credit and can be "
            "applied to another Quotation or Job Card.",
            title="Payment Released to Advance",
            indicator="blue",
        )
    return job_card.name


def _cash_customer_names(customers):
    """Which of these Customers are cash customers: the shared walk-in record, plus every
    Customer of billing type Cash Customer (walk-ins are registered as those now)."""
    customers = [c for c in (customers or []) if c]
    if not customers:
        return set()
    names = set(frappe.get_all(
        "Customer",
        filters={"name": ["in", customers], "custom_customer_billing_type": "Cash Customer"},
        pluck="name",
    ))
    if SHARED_CASH_CUSTOMER_NAME in customers:
        names.add(SHARED_CASH_CUSTOMER_NAME)
    return names


def _resolve_cash_customer(phone, name, pin):
    """The Cash Customer a cash-mode quotation is billed to — every walk-in is a registered
    customer of type Cash Customer, registered here in the background on their first quotation.

    Found by phone (one customer per mobile number), then by KRA PIN; otherwise a new Cash
    Customer is registered with the typed name (the phone number when none was typed), phone and
    PIN. A typed name or PIN that differs from the matched record is refused, the same way
    _assert_cash_customer_phone_identity guards the quotation history, so one person can't fork in
    two; a PIN typed for a record that has none is added to it. A phone or PIN belonging to an
    Invoice Customer is refused — they are quoted as invoice customers."""
    from crystal_alluminium_works.customer_handler import normalize_kra_pin, normalize_phone

    name = (name or "").strip()
    pin = normalize_kra_pin(pin)

    match = frappe.db.sql(
        """
        SELECT name FROM `tabCustomer`
        WHERE REPLACE(REPLACE(REPLACE(IFNULL(mobile_no, ''), ' ', ''), '-', ''), '+', '') = %(phone)s
          AND name != %(shared)s
        ORDER BY creation LIMIT 1
        """,
        {"phone": normalize_phone(phone), "shared": SHARED_CASH_CUSTOMER_NAME},
    )
    matched_by = "phone"
    if not match and pin:
        match = frappe.db.sql(
            """
            SELECT name FROM `tabCustomer`
            WHERE UPPER(REPLACE(TRIM(IFNULL(tax_id, '')), ' ', '')) = %(pin)s AND name != %(shared)s
            ORDER BY creation LIMIT 1
            """,
            {"pin": pin, "shared": SHARED_CASH_CUSTOMER_NAME},
        )
        matched_by = "KRA PIN"

    if match:
        customer = frappe.get_doc("Customer", match[0][0])
        label = phone if matched_by == "phone" else pin
        if customer.custom_customer_billing_type != "Cash Customer":
            frappe.throw(
                f"{matched_by} {frappe.bold(label)} belongs to invoice customer "
                f"{frappe.bold(customer.customer_name)} — quote them as an Invoice Customer instead."
            )
        if matched_by == "phone":
            if name and name.lower() != (customer.customer_name or "").strip().lower():
                frappe.throw(
                    f"Phone Number {phone} is already registered to {frappe.bold(customer.customer_name)}. "
                    "Use that name, or correct the customer in Customer Manager."
                )
            on_file_pin = normalize_kra_pin(customer.tax_id)
            if pin and on_file_pin and pin != on_file_pin:
                frappe.throw(
                    f"Phone Number {phone} is registered under KRA PIN {frappe.bold(on_file_pin)}. "
                    "Use that PIN, or correct the customer in Customer Manager."
                )
            if pin and not on_file_pin:
                customer.tax_id = pin  # a PIN on another customer is refused by customer_handler
                customer.save(ignore_permissions=True)
        return customer.name

    defaults = get_customer_registration_defaults()
    customer = frappe.get_doc({
        "doctype": "Customer",
        "customer_name": name or phone,
        "customer_type": "Individual",
        "custom_customer_billing_type": "Cash Customer",
        "customer_group": defaults.get("customer_group"),
        "territory": defaults.get("territory"),
        "tax_id": pin,
        "mobile_no": phone,
    })
    customer.insert(ignore_permissions=True)
    return customer.name


def _assert_cash_customer_phone_identity(phone, name, pin, exclude_quotation=None):
    """A walk-in's phone number is the identity key for cash-mode quotations —
    the same number should always resolve back to the same person. This
    doesn't stop a returning customer from reusing their number (see
    search_cash_customer_history for the auto-fill flow that's meant to
    handle that); it only blocks a *different* name/PIN being stamped
    against a phone number that's already on file for someone else, which
    would otherwise silently fork one person's history in two.
    """
    rows = frappe.db.sql(
        """
        SELECT name, custom_customer_name AS customer_name, custom_customer_pin AS customer_pin
        FROM `tabQuotation`
        WHERE custom_customer_phone = %(phone)s
        ORDER BY modified DESC
        """,
        {"phone": phone},
        as_dict=True,
    )

    submitted_name = (name or "").strip()
    submitted_pin = (pin or "").strip()

    for row in rows:
        if exclude_quotation and row.name == exclude_quotation:
            continue
        on_file_name = (row.customer_name or "").strip()
        on_file_pin = (row.customer_pin or "").strip()

        if submitted_name and on_file_name and submitted_name.lower() != on_file_name.lower():
            frappe.throw(
                f"Phone Number {phone} is already on file for '{on_file_name}' "
                f"(from {row.name}). Please use that name, or search customer "
                f"history to reuse the existing record."
            )
        if submitted_pin and on_file_pin and submitted_pin.upper() != on_file_pin.upper():
            frappe.throw(
                f"Phone Number {phone} is already on file under KRA PIN '{on_file_pin}' "
                f"(from {row.name}). Please use that PIN, or search customer "
                f"history to reuse the existing record."
            )
        # One matching prior record is enough to confirm identity — stop here
        # rather than comparing against every historical row for this phone.
        break


@frappe.whitelist()
def create_quotation_from_builder(
    customer,
    items,
    quotation_name=None,
    price_adjustment_type=None,
    price_adjustment_percent=None,
    payment_mode=None,
    customer_phone=None,
    customer_name=None,
    customer_pin=None,
):
    return _save_quotation_from_builder(
        customer, items, quotation_name, price_adjustment_type, price_adjustment_percent,
        payment_mode, customer_phone, customer_name, customer_pin,
    ).name


@frappe.whitelist()
def preview_quotation_from_builder(
    customer,
    items,
    quotation_name=None,
    price_adjustment_type=None,
    price_adjustment_percent=None,
    payment_mode=None,
    customer_phone=None,
    customer_name=None,
    customer_pin=None,
):
    """What Generate Quotation would save, without keeping it — for the Builder's Review tab.

    The Review tab's own sums can't see what the validate hooks add (glass polishing/holes/
    notches/sandblasting rows, ceiling components, the server's area rounding), so its total
    drifted from the Quotation Manager's. This runs the very same save and rolls it back, and
    returns the saved figures for the Review tab to total the way the Quotation Manager does.
    Returns {"error": ...} instead of throwing, so an incomplete Builder just keeps its own sums.
    """
    try:
        quo = _save_quotation_from_builder(
            customer, items, quotation_name, price_adjustment_type, price_adjustment_percent,
            payment_mode, customer_phone, customer_name, customer_pin,
        )
        result = {
            "grand_total": flt(quo.grand_total),
            "total_taxes_and_charges": flt(quo.total_taxes_and_charges),
            # Rows priced by the Builder (the +/- % applies to these), vs server service rows.
            "manual_amount": sum(flt(row.amount) for row in quo.items if not row.get("custom_auto_generated")),
        }
    except Exception as e:
        frappe.clear_messages()
        result = {"error": frappe.utils.strip_html(str(e)) or "Could not price the quotation."}
    finally:
        frappe.db.rollback()
    return result


def _save_quotation_from_builder(
    customer,
    items,
    quotation_name=None,
    price_adjustment_type=None,
    price_adjustment_percent=None,
    payment_mode=None,
    customer_phone=None,
    customer_name=None,
    customer_pin=None,
):
    """
    Creates or updates a Draft Quotation from the Quotation Builder payload.
    Items is a JSON string of the builder's item list.
    Each item carries its own price_list for per-item pricing.
    The standard on_validate hook in quotation_handler.py will
    auto-generate glass service rows when the quotation is saved.

    If quotation_name is provided, the existing quotation is updated
    instead of creating a new one (used by the "Edit in Builder" flow).

    price_adjustment_type/percent record the Builder's global +/- % rate
    adjustment so re-opening the quotation via "Edit in Builder" restores
    the same mode and percentage instead of losing it.

    payment_mode is the Builder's normalized 'cash' / 'invoice' selection.
    For cash sales the customer picker is skipped entirely — every cash
    quotation is billed against the single shared Cash Customer record, and
    customer_phone (mandatory) / customer_name (optional) / customer_pin
    (optional) are stamped on the quotation itself so the specific walk-in
    can still be identified.
    """
    items = json.loads(items) if isinstance(items, str) else items

    if not items:
        frappe.throw("Please add at least one item.")

    is_cash = str(payment_mode or "").strip().lower() == "cash"
    customer_phone = (customer_phone or "").strip()
    customer_name = (customer_name or "").strip()
    customer_pin = (customer_pin or "").strip()
    if is_cash:
        if not customer_phone:
            frappe.throw("Phone Number is required for Cash Customer quotations.")
        if not re.fullmatch(r"\d{10}", customer_phone):
            frappe.throw("Phone Number must be exactly 10 digits.")
        _assert_cash_customer_phone_identity(
            customer_phone, customer_name, customer_pin, exclude_quotation=quotation_name
        )
        # Resolve server-side rather than trusting the client's customer value: the walk-in's
        # own Cash Customer record, found by phone then PIN, or registered from what was typed.
        customer = _resolve_cash_customer(customer_phone, customer_name, customer_pin)

    if any(item.get("category") == "Aluminium" for item in items):
        _ensure_aluminium_color_storage()
    if any(item.get("category") == "Glass" for item in items):
        _ensure_glass_sale_mode_options()
    
    # Use the first item's selected selling price as the quotation-level default.
    default_price_list = _get_builder_price_list(
        items[0].get("category", ""),
        items[0].get("price_list", "Retail"),
    ) if items else "Retail"
    company = _get_default_company()

    if quotation_name:
        # ── Update existing quotation ──
        quo = frappe.get_doc("Quotation", quotation_name)
        if quo.docstatus != 0:
            frappe.throw("Only Draft quotations can be edited via the Builder.")
        if quo.party_name != customer:
            quo.update(CLEARED_PARTY_CONTACT)
        quo.party_name = customer
        quo.company = quo.company or company
        quo.selling_price_list = default_price_list
        quo.items = []  # Clear existing items — they'll be rebuilt below
    else:
        # ── Create new quotation ──
        quo = frappe.get_doc({
            "doctype": "Quotation",
            "quotation_to": "Customer",
            "party_name": customer,
            "company": company,
            "selling_price_list": default_price_list,
            "items": []
        })

    quo.custom_price_adjustment_type = price_adjustment_type or ""
    quo.custom_price_adjustment_percent = frappe.utils.flt(price_adjustment_percent or 0)
    if is_cash:
        quo.custom_customer_phone = customer_phone
        quo.custom_customer_name = customer_name
        quo.custom_customer_pin = customer_pin

    for item in items:
        category = item.get("category", "")
        if category == "Ceiling":
            enforced_price_list = "Wholesale" if item.get("ceiling_mode") == "bundle" else "Retail"
            row_price_list = _get_builder_price_list(category, enforced_price_list)
        else:
            row_price_list = _get_builder_price_list(category, item.get("price_list"))
        row_data = {
            "item_code": item.get("item_code"),
            "qty": item.get("qty", 1),
            "rate": frappe.utils.flt(item.get("rate", 0)) / 1.16,
            "custom_price_list": row_price_list,
            "custom_product_category": category,
        }

        if item.get("description"):
            row_data["description"] = item.get("description")

        if category == MISCELLANEOUS_ITEM_GROUP:
            description = (item.get("description") or "").strip()
            if not description:
                frappe.throw("Enter a description for the Miscellaneous item.")
            if frappe.utils.flt(item.get("rate")) <= 0:
                frappe.throw(f"Enter a price for the Miscellaneous item '{description}'.")
            row_data["item_code"] = MISCELLANEOUS_ITEM_CODE
            row_data["item_name"] = description[:140]

        if category == SERVICES_CATEGORY:
            if item.get("item_code") not in SERVICE_ITEM_CODES:
                frappe.throw(f"'{item.get('item_code')}' is not a service item.")
            description = (item.get("description") or "").strip() or item.get("item_code")
            if frappe.utils.flt(item.get("qty")) <= 0:
                frappe.throw(f"Enter the quantity for '{description}'.")
            if frappe.utils.flt(item.get("rate")) <= 0:
                frappe.throw(f"Enter a price for '{description}'.")
            row_data["item_name"] = description[:140]
            service_item_code = item.get("item_code")
            if service_item_code == POLISHING_SERVICE_ITEM_CODE:
                row_data["custom_polish_type"] = item.get("polish_type") or DEFAULT_GLASS_POLISH_TYPE
            elif service_item_code == HOLE_SERVICE_ITEM_CODE:
                row_data["custom_hole_type"] = item.get("hole_type") or DEFAULT_GLASS_HOLE_TYPE
            elif service_item_code == NOTCH_SERVICE_ITEM_CODE:
                row_data["custom_notch_type"] = item.get("notch_type") or DEFAULT_GLASS_NOTCH_TYPE
            elif service_item_code == SANDBLAST_SERVICE_ITEM_CODE:
                sandblast_type = item.get("sandblast_type")
                row_data["custom_sandblast_type"] = sandblast_type if sandblast_type in SANDBLAST_SERVICE_TYPES else "Full"

        # Glass-specific custom fields
        if item.get("category") == "Glass":
            sale_mode = item.get("sale_mode", "Resized")
            sandblast = item.get("sandblast_type", "")
            polish_width_sides = frappe.utils.cint(item.get("polish_width_sides", 0))
            polish_height_sides = frappe.utils.cint(item.get("polish_height_sides", 0))
            
            row_data.update({
                "custom_product_category": "Glass",
                "custom_glass_sale_mode": sale_mode,
                "custom_dimension_uom": _normalize_glass_dimension_uom(item.get("dimension_uom")),
                "custom_width_mm": item.get("width_mm", 0),
                "custom_height_mm": item.get("height_mm", 0),
                "custom_base_width_ft": item.get("base_width_ft", 0),
                "custom_base_height_ft": item.get("base_height_ft", 0),
                "custom_width_ft": item.get("width_ft", 0),
                "custom_height_ft": item.get("height_ft", 0),
                "custom_width_allowance": item.get("width_allowance", 0),
                "custom_height_allowance": item.get("height_allowance", 0),
                "custom_area_sqft": 0 if sale_mode == "Sheet" else item.get("area_sqft", 0),
                "custom_perimeter_rft": item.get("perimeter_rft", 0),
                "custom_polishing": 1 if (
                    item.get("polishing") in [1, True, "1", "Yes"] or
                    polish_width_sides > 0 or polish_height_sides > 0
                ) else 0,
                "custom_polish_width_sides": polish_width_sides,
                "custom_polish_height_sides": polish_height_sides,
                "custom_polish_type": item.get("polish_type") or DEFAULT_GLASS_POLISH_TYPE,
                "custom_holes": frappe.utils.cint(item.get("holes", 0)),
                "custom_hole_type": item.get("hole_type") or DEFAULT_GLASS_HOLE_TYPE,
                "custom_notches": frappe.utils.cint(item.get("notches", 0)),
                "custom_notch_type": item.get("notch_type") or DEFAULT_GLASS_NOTCH_TYPE,
                "custom_sandblast_type": "" if sandblast == "None" else sandblast,
                "custom_numbering": item.get("numbering", ""),
                "custom_sheet_size": item.get("sheet_size", "") if sale_mode == "Sheet" else "",
                "custom_sheet_sft": frappe.utils.flt(item.get("sheet_sft", 0)) if sale_mode == "Sheet" else 0,
                "custom_sheet_pcs": frappe.utils.flt(item.get("pcs", 0)) if sale_mode == "Sheet" else 0,
            })
            row_data["qty"] = item.get("qty", 1.0)
        elif category == "Aluminium":
            # Aluminium is sold per whole piece (stock_uom Nos). qty (pieces) is the
            # single source of truth; mirror it into custom_aluminium_metres for any
            # external consumer (no longer used for pricing/display math).
            row_data["custom_aluminium_metres"] = frappe.utils.flt(row_data.get("qty") or 0)
            row_data["custom_aluminium_color"] = item.get("aluminium_color") or None
            # Kept on the row so a manually priced item (Owners Good) reopens in the Builder with
            # the Rate/Kg and Weight/Length that were keyed in, not the Item's (empty) values.
            row_data["custom_aluminium_rate_per_kg"] = frappe.utils.flt(item.get("aluminium_rate_per_kg") or 0)
            row_data["custom_aluminium_weight_per_length"] = frappe.utils.flt(item.get("aluminium_weight_per_length") or 0)
        elif category == "Ceiling":
            if item.get("ceiling_mode") == "bundle":
                square_metres = frappe.utils.flt(item.get("quantity", item.get("square_metres", 100)) or 100)
                row_data.update({
                    "qty": 1,
                    "rate": square_metres * frappe.utils.flt(item.get("rate", 0)),
                    "custom_ceiling_sq_m": square_metres,
                })
            else:
                row_data.update({
                    "qty": item.get("qty", 1),
                    "custom_ceiling_sq_m": 0,
                })

        quo.append("items", row_data)
    
    quo.flags.ignore_mandatory = True
    quo.set_missing_values()

    if quotation_name:
        quo.save(ignore_permissions=True)
    else:
        quo.insert(ignore_permissions=True)

    return quo

@frappe.whitelist()
def submit_quotation(name):
    ensure_glass_service_items()
    quotation = frappe.get_doc("Quotation", name)
    quotation.submit()
    return quotation.name


@frappe.whitelist()
def make_sales_order_from_quotation(source_name):
    from erpnext.selling.doctype.quotation.quotation import _make_sales_order
    ensure_glass_service_items()
    source_doc = frappe.get_doc("Quotation", source_name)
    so = _make_sales_order(source_name, ignore_permissions=True)
    
    if not so.items:
        frappe.throw("A Sales Order has already been fully created for this Quotation.")

    _copy_aluminium_color_between_rows(source_doc.items, so.items)
        
    so.skip_delivery_note = 1
    so.flags.ignore_permissions = True
    so.flags.ignore_mandatory = True
    so.insert()
    so.submit()
    return so.name


def _get_partial_row_native_full(row):
    """Return a quotation/invoice row's quantity in the unit the user releases it
    in: pieces for piece-based items, metres/sq-m/sheet-pcs for qty-based items.
    Mirrors the JS get_job_card_row_quantities logic so the modal and server agree."""
    category = getattr(row, "custom_product_category", "") or ""
    if category == "Aluminium":
        # Sold per whole piece; qty is the releasable unit.
        return flt(row.qty)
    if category == "Glass" and getattr(row, "custom_glass_sale_mode", "") == "Sheet":
        return flt(getattr(row, "custom_sheet_pcs", 0)) or flt(row.qty)
    if category == "Ceiling" and flt(getattr(row, "custom_ceiling_sq_m", 0)) > 0:
        return flt(getattr(row, "custom_ceiling_sq_m", 0))
    return flt(row.qty)


def _get_glass_row_sft_qty(row):
    """True Square Foot quantity for a Glass quotation/invoice row, regardless of
    sale mode. Unlike _get_partial_row_native_full (which returns the *piece* count
    for Sheet mode, since that's the unit the user releases in), this always returns
    the SFT total, which is what stock (Repack/Material Issue) must move in."""
    if getattr(row, "custom_glass_sale_mode", "") == "Sheet":
        return flt(getattr(row, "custom_sheet_sft", 0)) * flt(getattr(row, "custom_sheet_pcs", 0))
    return flt(row.qty)


def _native_release_qty_to_sft(row, native_qty):
    """Convert a release-event quantity (in the native unit _record_job_card_item_releases
    receives, e.g. sheet pieces for Sheet-mode Glass) into SFT for stock deduction."""
    sale_mode = getattr(row, "custom_glass_sale_mode", "")
    if sale_mode == "Sheet":
        return flt(native_qty) * flt(getattr(row, "custom_sheet_sft", 0))
    elif sale_mode in ("Custom", "Resized"):
        return flt(native_qty) * flt(getattr(row, "custom_area_sqft", 0))
    return flt(native_qty)


def _create_glass_deduction_stock_entry(glass_item, sft_qty, warehouse, company, job_card_name, sheet_remarks=None, invoice_sft=None, sales_invoice=None):
    """Deduct Glass stock (via Material Issue) for one Job Card release event."""
    entry = frappe.new_doc("Stock Entry")
    entry.stock_entry_type = "Material Issue"
    entry.company = company
    entry.remarks = f"Deducted for CAW Job Card: {job_card_name}"
    if sales_invoice:
        entry.custom_sales_invoice = sales_invoice
    item_dict = {
        "item_code": glass_item,
        "s_warehouse": warehouse,
        "qty": round(flt(sft_qty), 4),
    }
    
    desc_lines = []
    if sheet_remarks:
        desc_lines.append(f"Sheets Consumed: {sheet_remarks}")
    if invoice_sft is not None:
        desc_lines.append(f"Invoice SFT: {round(flt(invoice_sft), 4)}")
        
    if desc_lines:
        item_dict["description"] = "\n".join(desc_lines)
        
    entry.append("items", item_dict)
    entry.flags.ignore_permissions = True
    entry.insert()
    entry.submit()
    return entry.name


def _create_glass_deduction_stock_entry_for_row(glass_item, sft_qty, warehouse, company, job_card_name, row_name, sheet_remarks=None, invoice_sft=None):
    """Deduct Glass stock (via Material Issue) immediately for a specific Job Card row."""
    entry = frappe.new_doc("Stock Entry")
    entry.stock_entry_type = "Material Issue"
    entry.company = company
    entry.remarks = f"Deducted for CAW Job Card: {job_card_name} Row: {row_name}"
    item_dict = {
        "item_code": glass_item,
        "s_warehouse": warehouse,
        "qty": round(flt(sft_qty), 4),
    }
    
    desc_lines = []
    if sheet_remarks:
        desc_lines.append(f"Sheets Consumed: {sheet_remarks}")
    if invoice_sft is not None:
        desc_lines.append(f"Invoice SFT: {round(flt(invoice_sft), 4)}")
        
    if desc_lines:
        item_dict["description"] = "\n".join(desc_lines)
        
    entry.append("items", item_dict)
    entry.flags.ignore_permissions = True
    entry.insert()
    entry.submit()
    return entry.name


def _create_multi_item_deduction_stock_entry(items_to_deduct, company, job_card_name, sales_invoice=None):
    """Deduct multiple stock items (via a single Material Issue Stock Entry) for a Job Card release event."""
    items_to_deduct = _stock_rows_only(items_to_deduct)
    if not items_to_deduct:
        return None
    entry = frappe.new_doc("Stock Entry")
    entry.stock_entry_type = "Material Issue"
    entry.company = company
    entry.remarks = f"Deducted for CAW Job Card: {job_card_name}"
    if sales_invoice:
        entry.custom_sales_invoice = sales_invoice
    for item in items_to_deduct:
        entry.append("items", {
            "item_code": item["item_code"],
            "s_warehouse": item["s_warehouse"],
            "qty": round(flt(item["qty"]), 4),
            # These deductions exist to keep stock quantity accurate for cheap
            # hardware (ceiling grid pieces, aluminium offcuts, etc.) that have never
            # been costed via a purchase — this app's Job Card, not stock valuation,
            # is the real source of truth for what a job actually cost/collected, so
            # don't block the deduction on a Valuation Rate these items don't have.
            "allow_zero_valuation_rate": 1,
        })
    entry.flags.ignore_permissions = True
    entry.insert()
    entry.submit()
    return entry.name


def _create_non_glass_deduction_stock_entry(item_code, qty, warehouse, company, job_card_name, sales_invoice=None):
    """Deduct stock (via Material Issue) for non-glass items (Aluminium, Fittings, Rubber, Silicone)."""
    return _create_multi_item_deduction_stock_entry(
        [{"item_code": item_code, "s_warehouse": warehouse, "qty": qty}],
        company,
        job_card_name,
        sales_invoice=sales_invoice,
    )


def _quotation_has_releasable_items(quotation, exclude_rows=None):
    """True if any parent row still has something to release on a partial invoice
    (native-unit remaining qty, including ceiling bundle rows via their sq m).
    exclude_rows: row names to ignore (e.g. glass still waiting on JC Operations)."""
    for row in quotation.items:
        if getattr(row, "custom_auto_generated", 0):
            continue
        if exclude_rows and row.name in exclude_rows:
            continue
        remaining = _get_partial_row_native_full(row) - flt(getattr(row, "custom_collected_qty", 0))
        if remaining > 0.0001:
            return True
    return False


def _scale_partial_invoice_row(row, ratio):
    """Scale a row's driving quantities by ratio so its amount, generated service
    rows and printed table all reflect the released portion. rate is left intact —
    amount = qty * rate then scales linearly, and on_validate rebuilds services."""
    row.qty = flt(row.qty) * ratio
    for field in ("custom_aluminium_metres", "custom_ceiling_sq_m", "custom_sheet_pcs"):
        if flt(getattr(row, field, 0)):
            setattr(row, field, flt(getattr(row, field)) * ratio)


def _parse_releases(releases):
    """Normalise the releases payload into {quotation_item_name: release_qty_or_dict}."""
    if not releases:
        return {}
    if isinstance(releases, str):
        releases = json.loads(releases)
    parsed = {}
    if isinstance(releases, dict):
        items = releases.items()
    else:
        items = ((entry.get("row"), entry.get("qty")) for entry in releases)
    for name, value in items:
        if isinstance(value, dict):
            qty = flt(value.get("qty"))
            if name and qty > 0:
                parsed[name] = value
        else:
            qty = flt(value)
            if name and qty > 0:
                parsed[name] = qty
    return parsed


def _is_ceiling_bundle_row(row):
    return (getattr(row, "custom_product_category", "") or "") == "Ceiling" and flt(getattr(row, "custom_ceiling_sq_m", 0)) > 0


def _get_ceiling_snapshot(quotation_item_row):
    """Full per-component piece breakdown for a ceiling bundle row. Uses the frozen
    custom_ceiling_snapshot_json if already set (so it never drifts once releasing has
    started), otherwise derives it from the row's sq m via the standard ratios."""
    frozen = getattr(quotation_item_row, "custom_ceiling_snapshot_json", None)
    if frozen:
        try:
            data = frappe.parse_json(frozen)
            if data:
                return {k: frappe.utils.cint(v) for k, v in data.items()}
        except Exception:
            pass
    sqm = flt(getattr(quotation_item_row, "custom_ceiling_sq_m", 0))
    return {c["item_code"]: get_ceiling_whole_piece_qty(sqm, c["ratio"], c["mode"]) for c in CEILING_COMPONENTS}


@frappe.whitelist()
def make_sales_invoice_from_quotation(source_name, releases=None):
    from erpnext.selling.doctype.quotation.quotation import _make_sales_invoice
    ensure_glass_service_items()
    source_doc = frappe.get_doc("Quotation", source_name)

    releases = _parse_releases(releases)
    if releases:
        invoice = _make_sales_invoice(
            source_name,
            ignore_permissions=True,
            args={"filtered_children": list(releases.keys())},
        )
    else:
        invoice = _make_sales_invoice(source_name, ignore_permissions=True)

    if not invoice.items:
        frappe.throw("A Sales Invoice has already been fully created for this Quotation.")

    if hasattr(invoice, "custom_source_quotation"):
        invoice.custom_source_quotation = source_name
    # A Bill To (set_quotation_bill_to) replaces the walk-in's name and PIN together, so the
    # walk-in's own PIN never prints beside the organisation's name.
    bill_to_name = (source_doc.get("custom_bill_to_name") or "").strip()
    printed_name = bill_to_name or source_doc.get("custom_customer_name")
    printed_pin = source_doc.get("custom_bill_to_pin") if bill_to_name else source_doc.get("custom_customer_pin")
    if hasattr(invoice, "custom_customer_name") and printed_name:
        invoice.custom_customer_name = printed_name
    if hasattr(invoice, "custom_customer_pin") and printed_pin:
        invoice.custom_customer_pin = printed_pin

    _copy_aluminium_color_between_rows(source_doc.items, invoice.items)

    # Link each row to the Quotation Item it came from, so the invoice keeps the quoted price
    # (sales_invoice_handler._keep_quoted_rates). get_mapped_doc copies the non-alternative
    # rows (only the released ones on a partial) in source order, so they pair by position.
    mapped_source = [
        r for r in source_doc.items
        if not r.get("is_alternative") and (not releases or r.name in releases)
    ]
    if len(mapped_source) == len(invoice.items):
        for src, row in zip(mapped_source, invoice.items):
            if src.item_code == row.item_code:
                row.custom_quotation_row = src.name

    if releases:
        invoice.custom_is_partial = 1
        # get_mapped_doc copies the selected rows in source order and the invoice
        # has no auto-generated rows yet, so the kept source rows line up 1:1 with
        # the invoice rows by position (Sales Invoice Item carries no reliable
        # back-link to the Quotation Item row).
        selected_source = [
            r for r in source_doc.items
            if not getattr(r, "custom_auto_generated", 0) and r.name in releases
        ]
        target_rows = [r for r in invoice.items if not getattr(r, "custom_auto_generated", 0)]
        if len(selected_source) != len(target_rows):
            frappe.throw("Could not map the released items onto the Sales Invoice rows.")
        for src, row in zip(selected_source, target_rows):
            native_full = _get_partial_row_native_full(src)
            if native_full <= 0:
                continue
            ratio = min(releases[src.name] / native_full, 1.0)
            _scale_partial_invoice_row(row, ratio)

    invoice.update_stock = 0
    invoice.set_posting_time = 1
    invoice.set_missing_values()
    invoice.set_missing_item_details(for_validate=True)
    from crystal_alluminium_works.sales_invoice_handler import _reset_auto_generated_ceiling_component_pricing
    _reset_auto_generated_ceiling_component_pricing(invoice)
    _apply_vat_template(invoice)
    invoice.flags.ignore_permissions = True
    invoice.flags.ignore_mandatory = True
    invoice.insert()
    return invoice.name

def _row_needs_jc_operations(row):
    """Cut-size (Resized/Custom) and laminated glass take their stock out at JC Operations
    time (sheet consumption / repack), so they can't be released before it's recorded.
    Everything else — aluminium, fittings, ceiling, and ordinary glass sold in sheets —
    is deducted at release and needs no JC Operations."""
    if getattr(row, "custom_product_category", "") != "Glass":
        return False
    if getattr(row, "custom_glass_sale_mode", "") in ("Resized", "Custom"):
        return True
    return frappe.db.get_value("Item", row.item_code, "custom_glass_type") == "Laminated"


def _rows_pending_jc_operations(job_card, quotation=None):
    """Quotation rows that need JC Operations and don't have their sheet consumption yet —
    cut-size/laminated glass, and Sheet glass with neither a logged cut nor Skip."""
    if not job_card.quotation:
        return []
    import json
    quotation = quotation or frappe.get_doc("Quotation", job_card.quotation)
    consumption = json.loads(job_card.custom_sheet_consumption_json or "{}")
    pending = []
    for row in quotation.items:
        if _is_tracked_sheet_row(row):
            # Every Sheet row gets a decision in JC Operations before it goes out: the sheet
            # actually cut, or Skip (sold whole from stock). Fully released rows are done.
            remaining = _get_partial_row_native_full(row) - flt(getattr(row, "custom_collected_qty", 0))
            if remaining > 0.0001 and not consumption.get(row.name):
                pending.append(row)
            continue
        if not _row_needs_jc_operations(row):
            continue
        # Toughened glass is logged by pieces, so its entry has no size by design.
        configured = any(
            sheet.get("item_consumed")
            and (sheet.get("size") or _is_toughened_piece_entry(sheet, row.item_code))
            and (_is_cutoff_sheet(sheet) or frappe.utils.flt(sheet.get("pcs")) > 0)
            for sheet in consumption.get(row.name, [])
        )
        if not configured:
            pending.append(row)
    return pending


@frappe.whitelist()
def skip_all_sheet_jc_operations(job_card_name):
    """Mark every Sheet-mode row still waiting on JC Operations as Skip (sold whole from stock),
    so a job of plain sheets doesn't need each row ticked in JC Operations. Rows with a cut
    already logged, and cut-size/laminated glass, are left as they are. The release still runs
    the sheet stock check on skipped rows."""
    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    job_card.check_permission("write")
    _assert_job_card_not_frozen(job_card)
    if not job_card.quotation:
        return {"skipped": 0}
    quotation = frappe.get_doc("Quotation", job_card.quotation)
    rows = [row for row in _rows_pending_jc_operations(job_card, quotation) if _is_tracked_sheet_row(row)]
    if not rows:
        return {"skipped": 0}
    consumption = json.loads(job_card.custom_sheet_consumption_json or "{}")
    for row in rows:
        consumption[row.name] = [{"skip": 1}]
    frappe.db.set_value("CAW Job Card", job_card.name, "custom_sheet_consumption_json", json.dumps(consumption))
    job_card.add_comment(
        "Comment",
        f"JC Operations skipped for {len(rows)} sheet row(s), sold whole from stock: "
        + ", ".join(f"{row.item_code} {row.custom_sheet_size}" for row in rows)
        + f" — by {frappe.session.user}.",
    )
    return {"skipped": len(rows)}


def _validate_glass_consumption(job_card, row_names=None):
    """Block a release until JC Operations is recorded for the glass that needs it. A full
    invoice releases every row, so it checks them all; a partial invoice passes the rows it
    is releasing (row_names), so items that don't need JC Operations can go out first."""
    pending = _rows_pending_jc_operations(job_card)
    if row_names is not None:
        pending = [row for row in pending if row.name in row_names]
    if pending:
        frappe.throw(
            "Cannot release materials. Please configure Glass Sheet Consumption via JC Operations for: "
            + ", ".join(row.item_code for row in pending) + "."
        )


def _is_tracked_sheet_row(row):
    """Ordinary glass sold as whole sheets: released by sheet count of its own size, which
    the glass sheet ledger tracks. Laminated is made to order and goes through JC Operations."""
    return (
        getattr(row, "custom_product_category", "") == "Glass"
        and getattr(row, "custom_glass_sale_mode", "") == "Sheet"
        and bool(getattr(row, "custom_sheet_size", ""))
        and frappe.db.get_value("Item", row.item_code, "custom_glass_type") != "Laminated"
    )


def _sheet_release_shortfalls(job_card, quotation, release_qtys):
    """Sheet-mode glass this release would take more sheets of than the store holds.

    When the sold size is out of stock the factory cuts it from another sheet; releasing it
    as-is would book a sheet of the sold size that never left. Rows with the cut logged in JC
    Operations are left out: their stock went out there, as the sheets actually cut.

    release_qtys: {quotation_item_name: sheet pcs being released}."""
    consumption = json.loads(job_card.custom_sheet_consumption_json or "{}")
    needed = {}
    for row in quotation.items:
        qty = release_qtys.get(row.name)
        qty = flt(qty.get("qty") if isinstance(qty, dict) else qty)
        # Skipped rows go out as the sold size, so they are checked; logged rows are not.
        if qty <= 0.0001 or _real_sheets(consumption.get(row.name)) or not _is_tracked_sheet_row(row):
            continue
        entry = needed.setdefault((row.item_code, row.custom_sheet_size), {
            "item_code": row.item_code,
            "item_name": row.item_name or row.item_code,
            "size": row.custom_sheet_size,
            "needed": 0,
            "rows": [],
        })
        entry["needed"] += qty
        entry["rows"].append(row.name)

    if not needed:
        return []

    warehouse = _get_default_receiving_warehouse(_get_default_stock_company())
    balances = {}
    shortfalls = []
    for (item_code, size), entry in needed.items():
        if item_code not in balances:
            ledger = get_glass_stock_ledger(item_code, warehouse, summary_only=True)
            balances[item_code] = (ledger or {}).get("final_sheet_balance") or {}
        available = flt(balances[item_code].get(size))
        if available + 0.0001 < entry["needed"]:
            entry["available"] = available
            shortfalls.append(entry)
    return shortfalls


def _describe_sheet_shortfalls(shortfalls):
    return "; ".join(
        f"{s['item_code']} {s['size']} (releasing {flt(s['needed']):g}, in stock {flt(s['available']):g})"
        for s in shortfalls
    )


def _validate_sheet_release_stock(job_card, quotation, release_qtys, release_short=False):
    """Refuse a release that is short of sheets, unless the user chose "Release anyway" on the
    Job Card page (release_short). Returns the shortfalls being overridden, for the comment."""
    shortfalls = _sheet_release_shortfalls(job_card, quotation, release_qtys)
    if shortfalls and not frappe.utils.cint(release_short):
        frappe.throw(
            "Not enough sheets in stock for: " + _describe_sheet_shortfalls(shortfalls)
            + ". If it was cut from another sheet, record the sheet used in JC Operations, then release again.",
            title="Sheet stock low",
        )
    return shortfalls


def _comment_short_sheet_release(job_card, invoice_name, shortfalls):
    if not shortfalls:
        return
    job_card.add_comment("Comment", frappe.utils.escape_html(
        f"{frappe.utils.get_fullname(frappe.session.user)} released sheets short of stock on "
        f"{invoice_name}: {_describe_sheet_shortfalls(shortfalls)}."
    ))


@frappe.whitelist()
def get_sheet_release_shortfalls(job_card_name, releases=None):
    """Sheet stock check the Job Card page runs before a release. releases is the partial
    invoice's [{row, qty}]; omitted, it checks what a full invoice would release."""
    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    job_card.check_permission("read")
    if not job_card.quotation:
        return []
    quotation = frappe.get_doc("Quotation", job_card.quotation)
    if releases:
        release_qtys = _parse_releases(releases)
    else:
        release_qtys = _job_card_full_release_qtys(quotation)
    return _sheet_release_shortfalls(job_card, quotation, release_qtys)


def _job_card_full_release_qtys(quotation):
    """What a full invoice releases per row: everything not yet collected."""
    release_qtys = {}
    for row in quotation.items:
        if getattr(row, "custom_auto_generated", 0):
            continue
        remaining = _get_partial_row_native_full(row) - flt(getattr(row, "custom_collected_qty", 0))
        if remaining > 0.0001:
            release_qtys[row.name] = remaining
    return release_qtys


def _jc_ops_sheet_rows(job_card_name):
    """Quotation rows of Sheet-mode glass whose stock was deducted at JC Operations — only
    those that were short at release and had the sheet actually cut logged there. Invoice
    edits and swaps leave that stock alone, the same as cut-size glass; every other Sheet
    row keeps its normal invoice-time stock handling."""
    if not job_card_name:
        return set()
    quotation = frappe.db.get_value("CAW Job Card", job_card_name, "quotation")
    if not quotation:
        return set()
    return {
        row_name
        for row_name in frappe.get_all(
            "Quotation Item",
            filters={"parent": quotation, "custom_glass_sale_mode": "Sheet"},
            pluck="name",
        )
        if frappe.db.exists(
            "Stock Entry",
            {"remarks": ["like", f"%Deducted for CAW Job Card: {job_card_name} Row: {row_name}%"], "docstatus": 1},
        )
    }


@frappe.whitelist()
def make_sales_invoice_from_job_card(job_card_name, collector=None, release_short=0):
    from crystal_alluminium_works.credit_control import resolve_collector, stamp_collector

    if not job_card_name or not frappe.db.exists("CAW Job Card", job_card_name):
        frappe.throw("Please select a valid Job Card.")

    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    _assert_job_card_not_frozen(job_card)
    # Fully paid before release (below), so only the hold applies here.
    _assert_release_not_on_hold(job_card)
    collector = resolve_collector(job_card.customer, collector)
    _validate_glass_consumption(job_card)

    if not job_card.quotation or not frappe.db.exists("Quotation", job_card.quotation):
        frappe.throw("The selected Job Card is not linked to a valid Quotation.")

    if not _is_job_card_settled(job_card.quotation_amount, job_card.payment_amount):
        frappe.throw("The Job Card must be fully paid before creating a Sales Invoice.")

    # Earlier partial invoices may already have billed part of this quotation
    # (tracked via custom_collected_qty). If so, only release what's left so
    # this invoice doesn't re-bill the whole quotation on top of them.
    quotation = frappe.get_doc("Quotation", job_card.quotation)
    rows_by_name = {row.name: row for row in quotation.items if not getattr(row, "custom_auto_generated", 0)}
    had_prior_partial = any(flt(getattr(row, "custom_collected_qty", 0)) > 0 for row in rows_by_name.values())

    remaining_releases = {}
    if had_prior_partial:
        for name, row in rows_by_name.items():
            remaining = _get_partial_row_native_full(row) - flt(getattr(row, "custom_collected_qty", 0))
            if remaining > 0.0001:
                remaining_releases[name] = remaining

        if not remaining_releases:
            frappe.throw("This Quotation has already been fully invoiced.")
        invoice_releases = remaining_releases
    else:
        # Nothing collected yet — this single invoice releases every row in full.
        invoice_releases = {
            name: _get_partial_row_native_full(row)
            for name, row in rows_by_name.items()
            if _get_partial_row_native_full(row) > 0.0001
        }

    shortfalls = _validate_sheet_release_stock(job_card, quotation, invoice_releases, release_short)

    invoice_name = make_sales_invoice_from_quotation(
        job_card.quotation,
        releases=remaining_releases or None,
    )
    invoice = frappe.get_doc("Sales Invoice", invoice_name)
    if frappe.get_meta("Sales Invoice").has_field("custom_source_job_card"):
        invoice.custom_source_job_card = job_card.name
        invoice.save(ignore_permissions=True)

    paid_invoice = _submit_and_settle_job_card_sales_invoice(invoice, job_card)

    # Stamp collected qty for every row this invoice actually billed. On the pure
    # full-invoice path (no prior partials) remaining_releases is empty, so iterating
    # it here would leave custom_collected_qty at 0 and keep the Partial Invoice button
    # alive forever — use invoice_releases, which equals remaining_releases when partials
    # came first and holds the full per-row qty otherwise.
    for name, release_qty in invoice_releases.items():
        row = rows_by_name[name]
        new_collected = flt(getattr(row, "custom_collected_qty", 0)) + release_qty
        frappe.db.set_value("Quotation Item", name, "custom_collected_qty", new_collected)

    # Ceiling bundle rows: previously this audit log was only written on the partial
    # path, so a ceiling job card paid in full upfront (no partial invoices first) got
    # no piece breakdown. Log it here too, on every successful full/final invoice.
    _record_ceiling_releases(job_card, paid_invoice, rows_by_name, invoice_releases)

    # Generic per-item release log across every category — the invoice has been created
    # and submitted successfully by this point.
    _record_job_card_item_releases(job_card, paid_invoice, rows_by_name, invoice_releases, is_partial=False, quotation_items=quotation.items)
    stamp_collector(paid_invoice.name, collector)
    _comment_short_sheet_release(job_card, paid_invoice.name, shortfalls)

    return paid_invoice.name


def _record_ceiling_releases(job_card, invoice, rows_by_name, released_qtys):
    """Log this visit's auto-derived piece release for each Ceiling bundle row, so the
    component-piece breakdown (CAW Ceiling Release) is captured on every successful
    invoice generation — partial or full/final — not just partial releases.

    released_qtys: {quotation_item_name: qty_released_in_native_unit (sq m) this visit}."""
    for name, release_qty in (released_qtys or {}).items():
        row = rows_by_name.get(name)
        if not row or not _is_ceiling_bundle_row(row):
            continue
        full_sqm = flt(getattr(row, "custom_ceiling_sq_m", 0))
        ratio = min(flt(release_qty) / full_sqm, 1.0) if full_sqm else 0
        pieces = {
            c["item_code"]: get_ceiling_whole_piece_qty(release_qty, c["ratio"], c["mode"])
            for c in CEILING_COMPONENTS
            if not c.get("uses_parent_item")
        }
        frappe.get_doc({
            "doctype": "CAW Ceiling Release",
            "job_card": job_card.name,
            "quotation": job_card.quotation,
            "sales_invoice": invoice.name,
            "quotation_item": name,
            "item_code": row.item_code,
            "item_name": row.item_name or row.item_code,
            "snapshot_json": json.dumps(_get_ceiling_snapshot(row)),
            "released_json": json.dumps(pieces),
            "amount_paid": flt(_round_job_card_amount(ratio * flt(row.amount) * 1.16)),
            "changed_by": frappe.session.user,
        }).insert(ignore_permissions=True)

        # Wire stock deduction for Ceiling items
        company = _get_default_stock_company()
        warehouse = _get_default_receiving_warehouse(company)
        items_to_deduct = []

        # 1. Parent board item (uses_parent_item = True)
        if release_qty > 0.0001:
            items_to_deduct.append({
                "item_code": row.item_code,
                "s_warehouse": warehouse,
                "qty": round(flt(release_qty), 4)
            })

        # 2. Components
        for comp_item, comp_qty in pieces.items():
            if comp_qty > 0.0001:
                items_to_deduct.append({
                    "item_code": comp_item,
                    "s_warehouse": warehouse,
                    "qty": round(flt(comp_qty), 4)
                })

        if items_to_deduct:
            _create_multi_item_deduction_stock_entry(items_to_deduct, company, job_card.name, sales_invoice=invoice.name)



def _record_job_card_item_releases(job_card, invoice, rows_by_name, released_qtys, is_partial, quotation_items=None):
    """Log one CAW Job Card Release row per item released on this visit, across every
    product category (not just Ceiling) — only called once the invoice has actually been
    created and submitted, so a release is only ever logged on successful invoice generation.

    released_qtys: {quotation_item_name: qty_released_in_native_unit} for exactly what this
    invoice releases this visit (not the cumulative total).

    quotation_items: full unfiltered quotation.items (including auto-generated processing
    rows), used to fold each material row's Polishing/Drilling/Sandblasting/Notching charges
    into its release amount so the logged total reconciles with what the invoice actually
    bills for that row."""
    processing_by_parent_idx = {}
    for r in (quotation_items or []):
        if getattr(r, "custom_auto_generated", 0):
            processing_by_parent_idx.setdefault(r.custom_parent_row_idx, []).append(r)

    visual_vat = _invoice_uses_visual_vat(invoice)
    lamination_company = None
    lamination_warehouse = None
    import json
    
    # Fetch sheets saved in JC Operations modal
    jc_sheets = {}
    try:
        jc_sheet_json = frappe.db.get_value("CAW Job Card", job_card.name, "custom_sheet_consumption_json")
        if jc_sheet_json:
            jc_sheets = json.loads(jc_sheet_json)

    except Exception:
        pass

    for name, release_data in (released_qtys or {}).items():
        if isinstance(release_data, dict):
            qty = flt(release_data.get("qty"))
        else:
            qty = flt(release_data)
            
        # Skip = sold whole from stock: deducted below as the sold sheet size.
        sheets = _real_sheets(jc_sheets.get(name, []))

        row = rows_by_name.get(name)
        if not row or qty <= 0:
            continue
        native_full = _get_partial_row_native_full(row)
        ratio = min(flt(qty) / native_full, 1.0) if native_full else 0
        processing_amount = sum(flt(p.amount) for p in processing_by_parent_idx.get(row.idx, []))
        row_amount = (flt(row.amount) + processing_amount) * ratio
        amount = _round_job_card_amount(row_amount * (1 + VAT_RATE)) if visual_vat else _round_job_card_amount(row_amount)

        import json
        frappe.get_doc({
            "doctype": "CAW Job Card Release",
            "job_card": job_card.name,
            "quotation": job_card.quotation,
            "sales_invoice": invoice.name,
            "quotation_item": name,
            "item_code": row.item_code,
            "item_name": row.item_name or row.item_code,
            "category": getattr(row, "custom_product_category", "") or "",
            "qty_released": flt(qty),
            "uom": row.uom or "",
            "amount": amount,
            "is_partial": 1 if is_partial else 0,
            "custom_sheet_consumption_json": json.dumps(sheets) if sheets else None,
            "changed_by": frappe.session.user,
        }).insert(ignore_permissions=True)

        category = getattr(row, "custom_product_category", "")
        if category in ("Aluminium", "Fittings", "Rubber", "Silicone"):
            if qty > 0.0001:
                company = _get_default_stock_company()
                warehouse = _get_default_receiving_warehouse(company)
                _create_non_glass_deduction_stock_entry(
                    row.item_code, qty, warehouse, company, job_card.name, sales_invoice=invoice.name
                )

        if getattr(row, "custom_product_category", "") == "Glass":
            # Cut/custom & laminated glass is deducted up-front at JC Operations time
            # (remark carries "Row: {quotation_item}"), before any invoice existed. Those
            # entries can't be stamped at creation, so the FIRST invoice to release the row
            # claims them here as the canonical value; the ledger lists every releasing
            # invoice at read time from the CAW Job Card Release rows.
            early_entries = frappe.get_all(
                "Stock Entry",
                filters={
                    "remarks": ["like", f"%Deducted for CAW Job Card: {job_card.name} Row: {row.name}%"],
                    "docstatus": 1,
                },
                fields=["name", "custom_sales_invoice"],
            )
            if early_entries:
                for se in early_entries:
                    if not se.custom_sales_invoice:
                        frappe.db.set_value(
                            "Stock Entry", se.name, "custom_sales_invoice", invoice.name,
                            update_modified=False,
                        )
                continue

            invoice_sft = _native_release_qty_to_sft(row, qty)
            glass_type = frappe.db.get_value("Item", row.item_code, "custom_glass_type")
            if glass_type == "Laminated":
                sft_release_qty = invoice_sft
                if sft_release_qty > 0.0001:
                    company = _get_default_stock_company()
                    warehouse = _get_default_receiving_warehouse(company)
                    sheet_remarks = json.dumps(sheets) if sheets else None
                    _create_glass_deduction_stock_entry(
                        row.item_code, sft_release_qty, warehouse, company, job_card.name, sheet_remarks, invoice_sft, sales_invoice=invoice.name
                    )
                continue
                
            if sheets:
                configs = frappe.cache().get_value("glass_sheet_configs") or []
                if not configs:
                    configs = get_glass_sheet_configs()

                # Group sheets by item_consumed
                sheets_by_item = {}
                for sheet in sheets:
                    itm = sheet.get("item_consumed") or row.item_code
                    if itm not in sheets_by_item:
                        sheets_by_item[itm] = []
                    sheets_by_item[itm].append(sheet)

                company = _get_default_stock_company()
                warehouse = _get_default_receiving_warehouse(company)

                for itm, itm_sheets in sheets_by_item.items():
                    sft_release_qty = 0
                    for sheet in itm_sheets:
                        sft_release_qty += _consumed_sheet_qty(sheet, configs, itm)

                    if sft_release_qty > 0.0001:
                        _create_glass_deduction_stock_entry(
                            itm, sft_release_qty, warehouse, company, job_card.name, json.dumps(itm_sheets) if itm_sheets else None, invoice_sft, sales_invoice=invoice.name
                        )
            else:
                sft_release_qty = invoice_sft
                if sft_release_qty > 0.0001:
                    company = _get_default_stock_company()
                    warehouse = _get_default_receiving_warehouse(company)
                    sheet_remarks = None
                    if getattr(row, "custom_glass_sale_mode", "") == "Sheet" and getattr(row, "custom_sheet_size", ""):
                        sheet_remarks = json.dumps([{"size": row.custom_sheet_size, "pcs": qty}])
                    _create_glass_deduction_stock_entry(
                        row.item_code, sft_release_qty, warehouse, company, job_card.name, sheet_remarks, invoice_sft, sales_invoice=invoice.name
                    )



def _released_invoice_value(job_card):
    """What has already gone out against this Job Card: the grand total of its submitted
    Sales Invoices, credit notes (negative) included, plus any swap charges — goods swapped for
    dearer ones already left, so their extra counts as released and a Cash Customer must pay it
    before taking more."""
    swap_charges = flt(frappe.db.get_value("CAW Job Card", job_card.name, "swap_charges") or 0) if job_card.name else 0
    return _round_job_card_amount(swap_charges + frappe.db.sql(
        """
        SELECT COALESCE(SUM(grand_total), 0)
        FROM `tabSales Invoice`
        WHERE docstatus = 1
          AND (custom_source_job_card = %(job_card)s
               OR (IFNULL(custom_source_job_card, '') = '' AND custom_source_quotation = %(quotation)s))
        """,
        {"job_card": job_card.name, "quotation": job_card.quotation},
    )[0][0])


def _release_shortfall(job_card, invoice):
    """(short, paid, released, this_release): how far goods released so far plus this invoice run
    past what has been paid on the Job Card (deposits and advance included)."""
    paid = _round_job_card_amount(frappe.db.get_value("CAW Job Card", job_card.name, "payment_amount"))
    released = _released_invoice_value(job_card)
    this_release = _round_job_card_amount(invoice.grand_total)
    return _round_job_card_amount(released + this_release - paid), paid, released, this_release


def _assert_cash_release_within_paid(job_card, invoice):
    """A Cash Customer takes home only what they have paid for: goods released so far plus
    this invoice may not exceed the Job Card's paid amount (deposits and advance included).
    Invoice Customers are on credit and release freely. Checked on the draft, before
    submit, so a refusal rolls the whole request back."""
    if job_card.payment_mode != "Cash Customer":
        return

    paid = _round_job_card_amount(frappe.db.get_value("CAW Job Card", job_card.name, "payment_amount"))
    released = _released_invoice_value(job_card)
    this_release = _round_job_card_amount(invoice.grand_total)
    short = _round_job_card_amount(released + this_release - paid)
    if short < PAYMENT_SETTLEMENT_TOLERANCE:
        return

    fmt = lambda value: frappe.utils.fmt_money(value, currency=invoice.currency)
    frappe.throw(
        f"This release is worth {fmt(this_release)}, but the customer has paid {fmt(paid)}"
        + (f" and already taken {fmt(released)}" if released else "")
        + f". Collect {fmt(short)} more on the Job Card, or release less "
        f"(up to {fmt(max(paid - released, 0))} this time).",
        title="Payment needed before release",
    )


def _assert_release_allowed(job_card, invoice):
    """The account term decides what may leave the yard (credit_control.py). Checked on the draft,
    before submit, so a refusal rolls the whole request back.

    - Cash customers, and invoice customers on Payment must clear / cheque terms, take home only
      what they have paid for.
    - On account: goods not yet paid for go out on credit, so the account must be within its limit
      with nothing overdue (or Accounts has approved this release once)."""
    from crystal_alluminium_works.credit_control import (
        CHECKPOINT_RELEASE,
        assert_credit_ok,
        credit_controls_enforced,
        get_customer_term,
        is_on_account,
        parse_term,
    )

    _assert_cash_release_within_paid(job_card, invoice)
    if job_card.payment_mode != "Cash Customer" and not credit_controls_enforced():
        # Credit controls switched off (CAW Credit Settings): Invoice Customers release freely,
        # whatever term, limit or application status their account shows.
        return

    short, paid, released, this_release = _release_shortfall(job_card, invoice)
    term = get_customer_term(job_card.customer, job_card.name)
    on_account = job_card.payment_mode != "Cash Customer" and is_on_account(term)
    if on_account:
        if short >= PAYMENT_SETTLEMENT_TOLERANCE:
            assert_credit_ok(
                job_card.customer, CHECKPOINT_RELEASE, quotation=job_card.quotation, job_card=job_card.name, used_for=invoice.name
            )
        return
    # Payment must clear: a cheque only counts once it has cleared (cheque_register.py). Cheque
    # terms release on a cheque received and recorded, so theirs count straight away.
    uncleared = 0
    if parse_term(term)["group"] == "cash":
        from crystal_alluminium_works.cheque_register import uncleared_on_job_card

        uncleared = _round_job_card_amount(uncleared_on_job_card(job_card.name))
        short = _round_job_card_amount(short + uncleared)
        paid = _round_job_card_amount(paid - uncleared)
    if short < PAYMENT_SETTLEMENT_TOLERANCE:
        return

    fmt = lambda value: frappe.utils.fmt_money(value, currency=invoice.currency)
    where = "on the Job Card" if job_card.payment_mode == "Cash Customer" else "on the Payments page"
    if uncleared:
        where += f" (a cheque of {fmt(uncleared)} has not cleared yet and doesn't count until it does)"
    frappe.throw(
        f"This release is worth {fmt(this_release)}, but the customer has paid {fmt(paid)}"
        + (f" and already taken {fmt(released)}" if released else "")
        + f". Collect {fmt(short)} more {where}, or release less "
        f"(up to {fmt(max(paid - released, 0))} this time).",
        title="Payment needed before release",
    )


def _assert_release_not_on_hold(job_card):
    from crystal_alluminium_works.credit_control import CHECKPOINT_RELEASE, assert_credit_ok

    assert_credit_ok(
        job_card.customer, CHECKPOINT_RELEASE, quotation=job_card.quotation, job_card=job_card.name, check_limit=False
    )


@frappe.whitelist()
def make_partial_sales_invoice_from_job_card(job_card_name, releases=None, collector=None, release_short=0):
    from crystal_alluminium_works.credit_control import resolve_collector, stamp_collector

    if not job_card_name or not frappe.db.exists("CAW Job Card", job_card_name):
        frappe.throw("Please select a valid Job Card.")

    job_card = frappe.get_doc("CAW Job Card", job_card_name)

    if not job_card.quotation or not frappe.db.exists("Quotation", job_card.quotation):
        frappe.throw("The selected Job Card is not linked to a valid Quotation.")
    _assert_job_card_not_frozen(job_card)
    _assert_release_not_on_hold(job_card)
    collector = resolve_collector(job_card.customer, collector)

    releases = _parse_releases(releases)

    quotation = frappe.get_doc("Quotation", job_card.quotation)
    rows_by_name = {row.name: row for row in quotation.items if not getattr(row, "custom_auto_generated", 0)}

    # Cap each requested release (ceiling bundles included) at the row's remaining
    # (full - already collected) so a piece/sq-m can't be over-collected.
    capped = {}
    for name, qty in releases.items():
        row = rows_by_name.get(name)
        if not row:
            continue
        remaining = _get_partial_row_native_full(row) - flt(getattr(row, "custom_collected_qty", 0))
        release_qty = min(qty, remaining)
        if release_qty > 0:
            capped[name] = release_qty

    if not capped:
        frappe.throw("Enter a quantity to release.")

    # Only the rows being released need their JC Operations done.
    _validate_glass_consumption(job_card, row_names=set(capped))
    shortfalls = _validate_sheet_release_stock(job_card, quotation, capped, release_short)

    invoice_name = make_sales_invoice_from_quotation(job_card.quotation, releases=capped)
    invoice = frappe.get_doc("Sales Invoice", invoice_name)
    if frappe.get_meta("Sales Invoice").has_field("custom_source_job_card"):
        invoice.custom_source_job_card = job_card.name
        invoice.save(ignore_permissions=True)

    _assert_release_allowed(job_card, invoice)

    # Partial invoices never embed a payment / touch GL — the Job Card is the single
    # source of truth for what's been paid and what's outstanding, for every customer.
    paid_invoice = _submit_and_settle_job_card_sales_invoice(invoice, job_card, skip_payment_settlement=True)

    # Record released qty against the source row for remaining-qty calc.
    for name, release_qty in capped.items():
        row = rows_by_name[name]
        new_collected = flt(getattr(row, "custom_collected_qty", 0)) + release_qty
        frappe.db.set_value("Quotation Item", name, "custom_collected_qty", new_collected)

    # Ceiling bundle rows: log this visit's auto-derived piece release for history.
    # No overrides, no balance guard — pieces and cash both flow from the same
    # released sq m ratio, same as quotation/sales order/full invoice.
    _record_ceiling_releases(job_card, paid_invoice, rows_by_name, capped)

    # Generic per-item release log across every category, for this visit only — the
    # invoice has been created and submitted successfully by this point.
    #
    # Invoices (partial or full) only ever track released items here — never payments,
    # for either customer type. Cash Customers' money is driven solely by Create/Edit Job
    # Card; Invoice Customers' money is driven solely by the Payments page (see
    # _sync_job_card_balance_from_payments). A Cash Customer's release is already capped
    # at what they have paid (_assert_release_allowed, above).
    _record_job_card_item_releases(job_card, paid_invoice, rows_by_name, capped, is_partial=True, quotation_items=quotation.items)
    stamp_collector(paid_invoice.name, collector)
    _comment_short_sheet_release(job_card, paid_invoice.name, shortfalls)

    return paid_invoice.name


@frappe.whitelist()
def get_sales_invoice_source_job_card(invoice_name):
    if not invoice_name or not frappe.db.exists("Sales Invoice", invoice_name):
        frappe.throw("Please select a valid Sales Invoice.")

    invoice = frappe.get_doc("Sales Invoice", invoice_name)
    job_card_name = invoice.get("custom_source_job_card")

    if not job_card_name and invoice.get("custom_source_quotation"):
        job_card_name = _resolve_job_card_for_quotation(invoice.custom_source_quotation)

    if not job_card_name or not frappe.db.exists("CAW Job Card", job_card_name):
        return None

    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    payment_method_rows = frappe.get_all(
        "Payments",
        filters={"job_card": job_card.name},
        fields=["payment_method"],
        order_by="creation asc",
        limit_page_length=0,
    )
    payment_methods = []
    for row in payment_method_rows:
        payment_method = (row.payment_method or "").strip()
        if payment_method and payment_method not in payment_methods:
            payment_methods.append(payment_method)

    return {
        "name": job_card.name,
        "quotation": job_card.quotation,
        "payment_mode": job_card.payment_mode,
        "payment_option": job_card.payment_option,
        "payment_methods": payment_methods,
        "quotation_amount": job_card.quotation_amount,
        "payment_amount": job_card.payment_amount,
        "balance_amount": job_card.balance_amount,
        "status": job_card.status,
    }


@frappe.whitelist()
def settle_sales_invoice_from_job_card(invoice_name):
    if not invoice_name or not frappe.db.exists("Sales Invoice", invoice_name):
        frappe.throw("Please select a valid Sales Invoice.")

    invoice = frappe.get_doc("Sales Invoice", invoice_name)
    job_card_name = invoice.get("custom_source_job_card")

    if not job_card_name and invoice.get("custom_source_quotation"):
        job_card_name = _resolve_job_card_for_quotation(invoice.custom_source_quotation)

    if not job_card_name or not frappe.db.exists("CAW Job Card", job_card_name):
        frappe.throw("No linked Job Card was found for this Sales Invoice.")

    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    if not _is_job_card_settled(job_card.quotation_amount, job_card.payment_amount):
        frappe.throw("The linked Job Card must be fully paid before settling this Sales Invoice.")

    if invoice.docstatus == 0:
        invoice = _submit_and_settle_job_card_sales_invoice(invoice, job_card)
    elif invoice.docstatus == 1:
        frappe.throw(
            "This Sales Invoice was already submitted without being settled at creation. "
            "Payments are recorded against the Job Card, not against the invoice — "
            "cancel and recreate the Sales Invoice from the Job Card instead."
        )
    else:
        frappe.throw("Cancelled Sales Invoices cannot be settled from a Job Card.")

    return {
        "sales_invoice": invoice.name,
        "status": invoice.status,
        "outstanding_amount": invoice.outstanding_amount,
    }


@frappe.whitelist()
def make_sales_invoice_from_sales_order(source_name):
    from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
    ensure_glass_service_items()
    source_doc = frappe.get_doc("Sales Order", source_name)

    invoice = make_sales_invoice(source_name, ignore_permissions=True)

    if not invoice.items:
        frappe.throw("A Sales Invoice has already been fully created for this Sales Order.")

    quotation_name = frappe.db.get_value(
        "Sales Order Item",
        {"parent": source_name, "prevdoc_docname": ["is", "set"]},
        "prevdoc_docname",
    )
    if quotation_name and hasattr(invoice, "custom_source_quotation"):
        invoice.custom_source_quotation = quotation_name

    _copy_aluminium_color_between_rows(source_doc.items, invoice.items)

    invoice.update_stock = 0
    invoice.set_posting_time = 1
    invoice.set_missing_values()
    invoice.set_missing_item_details(for_validate=True)
    from crystal_alluminium_works.sales_invoice_handler import _reset_auto_generated_ceiling_component_pricing
    _reset_auto_generated_ceiling_component_pricing(invoice)
    _apply_vat_template(invoice)
    invoice.flags.ignore_permissions = True
    invoice.flags.ignore_mandatory = True
    invoice.insert()
    return invoice.name


@frappe.whitelist()
def submit_sales_invoice(name):
    ensure_glass_service_items()
    invoice = frappe.get_doc("Sales Invoice", name)
    if _is_release_reversed(invoice.get("amended_from")):
        frappe.throw(
            f"{invoice.amended_from}'s release was undone (nothing left the yard). Delete this "
            "draft and release the goods afresh from the Job Card."
        )
    source_job_card_name = invoice.get("custom_source_job_card")
    if source_job_card_name and frappe.db.exists("CAW Job Card", source_job_card_name):
        job_card = frappe.get_doc("CAW Job Card", source_job_card_name)
        if invoice.get("amended_from") and invoice.get("custom_is_partial"):
            # Administratively-amended partial: settle and re-apply impact without the
            # fully-paid gate (a partial never makes the Job Card fully paid).
            invoice = _submit_amended_partial_invoice(invoice, job_card)
        else:
            if _is_job_card_settled(job_card.quotation_amount, job_card.payment_amount):
                invoice = _submit_and_settle_job_card_sales_invoice(
                    invoice, job_card, preserve_payment=bool(invoice.get("amended_from"))
                )
                if invoice.get("amended_from"):
                    _relink_ceiling_releases(invoice)
                    _write_job_card_amendment_event(
                        job_card, "Invoice Amended", note=f"Re-submitted as {invoice.name}"
                    )
            else:
                frappe.throw("The linked Job Card must be fully paid before submitting this Sales Invoice.")
    else:
        invoice.update_stock = 0
        invoice.set_posting_time = 1
        invoice.submit()
    return invoice.name


@frappe.whitelist()
def cancel_sales_invoice(name):
    # Bypasses doctype permissions below (sales staff may lack native cancel rights),
    # so restrict it to the roles the Sales Invoice / Quotation Manager pages allow.
    frappe.only_for(["System Manager", "Sales User"])
    invoice = frappe.get_doc("Sales Invoice", name)
    job_card = _get_invoice_job_card(invoice)
    invoice.flags.ignore_permissions = True
    invoice.cancel()
    # Reverse the money a partial invoice contributed to its Job Card, but preserve the
    # physical release records (custom_collected_qty, CAW Ceiling Release) — cancelling an
    # invoice is an accounting correction, not a goods return.
    if job_card and invoice.get("custom_is_partial"):
        _reverse_partial_invoice_payment(job_card, invoice)
    return invoice.name


# ── Undo Release ─────────────────────────────────────────────────────────────────
# Cancel is an accounting correction: the goods left, so stock, collected qty and release
# rows stay and the Job Card waits for an amendment. Undo Release is for a release made by
# mistake where nothing left the yard: it unwinds the release completely, flags the invoice
# custom_release_reversed so the Job Card is not frozen, and the invoice can never be amended.

def _release_reversal_blockers(invoice):
    reasons = []
    if invoice.docstatus not in (1, 2):
        reasons.append("Only a submitted or cancelled invoice can have its release undone.")
    if invoice.get("is_return"):
        reasons.append("Credit notes and returns have no release to undo.")
    if not invoice.get("custom_is_partial"):
        reasons.append("Undo Release is only available for partial release invoices.")
    if invoice.get("amended_from"):
        reasons.append(f"This invoice is an amendment of {invoice.amended_from}; its release cannot be undone here.")
    if _is_release_reversed(invoice.name):
        reasons.append("This release has already been undone.")

    job_card = _get_invoice_job_card(invoice)
    if not job_card:
        reasons.append("This invoice is not linked to a Job Card.")
    elif job_card.status == "Cancelled":
        reasons.append(f"Job Card {job_card.name} is cancelled.")

    # Cut-size / laminated glass is deducted at JC Operations time with sheet-consumption
    # data this does not unwind — the same block the Cancel button applies.
    if any(
        item.get("custom_product_category") == "Glass"
        and (item.get("custom_glass_sale_mode") == "Resized" or item.get("custom_glass_type") == "Laminated")
        for item in invoice.items
    ):
        reasons.append("Cut Size / Laminated glass releases cannot be undone here.")
    elif frappe.db.exists(
        "Stock Entry",
        {"custom_sales_invoice": invoice.name, "docstatus": 1, "remarks": ["like", "%for CAW Job Card: % Row: %"]},
    ):
        # Sheet glass recorded in JC Operations (cut from another sheet) is deducted there too.
        reasons.append("Glass recorded in JC Operations was released on this invoice, so it cannot be undone here.")

    if not frappe.db.exists("CAW Job Card Release", {"sales_invoice": invoice.name}):
        reasons.append("No release record was found for this invoice, so the collected quantities cannot be restored.")

    successor = frappe.db.get_value(
        "Sales Invoice", {"amended_from": invoice.name}, ["name", "docstatus"], as_dict=True
    )
    if successor and successor.docstatus == 1:
        reasons.append(f"This invoice has already been amended as {successor.name}.")

    if frappe.db.exists("Sales Invoice", {"return_against": invoice.name, "docstatus": 1}):
        reasons.append("A credit note has been issued against this invoice.")
    payment_entries = frappe.get_all(
        "Payment Entry Reference",
        filters={"reference_doctype": "Sales Invoice", "reference_name": invoice.name, "docstatus": 1},
        pluck="parent",
    )
    journal_entries = frappe.get_all(
        "Journal Entry Account",
        filters={"reference_type": "Sales Invoice", "reference_name": invoice.name, "docstatus": 1},
        pluck="parent",
    )
    if payment_entries or journal_entries:
        reasons.append(
            "Payments are allocated to this invoice (" + ", ".join(sorted(set(payment_entries + journal_entries)))
            + "). Cancel them first."
        )
    return reasons


@frappe.whitelist()
def get_release_reversal_eligibility(name):
    if not name or not frappe.db.exists("Sales Invoice", name):
        return {"can_undo": False, "reasons": ["Sales Invoice not found."]}
    invoice = frappe.get_doc("Sales Invoice", name)
    reasons = _release_reversal_blockers(invoice)
    stock_entries = frappe.get_all(
        "Stock Entry", filters={"custom_sales_invoice": name, "docstatus": 1}, pluck="name"
    )
    releases = frappe.get_all(
        "CAW Job Card Release",
        filters={"sales_invoice": name},
        fields=["item_code", "item_name", "qty_released", "uom"],
    )
    return {"can_undo": not reasons, "reasons": reasons, "stock_entries": stock_entries, "releases": releases}


@frappe.whitelist()
def undo_partial_release(name, reason=None):
    frappe.only_for(["System Manager"])
    reason = (reason or "").strip()
    if not reason:
        frappe.throw("Give a reason for undoing this release.")
    if not frappe.db.exists("Sales Invoice", name):
        frappe.throw("Please select a valid Sales Invoice.")

    invoice = frappe.get_doc("Sales Invoice", name)
    reasons = _release_reversal_blockers(invoice)
    if reasons:
        frappe.throw("<br>".join(reasons), title="Cannot Undo Release")
    job_card = _get_invoice_job_card(invoice)
    was_cancelled = invoice.docstatus == 2

    # A draft amendment would bill the goods again; it posts nothing, so it just goes.
    draft_amendments = frappe.get_all(
        "Sales Invoice", filters={"amended_from": name, "docstatus": 0}, pluck="name"
    )
    for draft in draft_amendments:
        frappe.delete_doc("Sales Invoice", draft, ignore_permissions=True)

    # Put the goods back: cancel every Material Issue/Receipt this invoice's release and
    # item edits posted, newest first.
    stock_entries = frappe.get_all(
        "Stock Entry",
        filters={"custom_sales_invoice": name, "docstatus": 1},
        pluck="name",
        order_by="creation desc",
    )
    for se_name in stock_entries:
        entry = frappe.get_doc("Stock Entry", se_name)
        entry.flags.ignore_permissions = True
        entry.cancel()

    if not was_cancelled:
        # Not cancel_sales_invoice: the customer's money is untouched by an undone release,
        # so the Job Card's paid amount must not be reduced.
        invoice.flags.ignore_permissions = True
        invoice.cancel()
    elif (job_card.payment_mode or "") == "Invoice Customer":
        # A plain Cancel may have taken this invoice's amount off the paid amount; an invoice
        # customer's real paid amount comes from the Payments page, so just recompute it.
        _sync_job_card_balance_from_payments(job_card.name)
    else:
        # A plain Cancel already took this invoice's amount off the Job Card's paid amount
        # (_reverse_partial_invoice_payment), expecting an amendment to put it back. No
        # amendment is coming, so give back exactly what that cancel removed.
        removed = frappe.get_all(
            "CAW Job Card History",
            filters={"job_card": job_card.name, "change_type": "Invoice Cancelled", "note": f"Cancelled {name}"},
            pluck="amount_paid",
        )
        restore = _round_job_card_amount(-sum(flt(a) for a in removed))
        if restore > 0:
            job_card.reload()
            quotation_amount = _round_job_card_amount(job_card.quotation_amount)
            new_payment = _round_job_card_amount(flt(job_card.payment_amount) + restore)
            if quotation_amount > 0:
                new_payment = min(new_payment, quotation_amount)
            job_card.payment_amount = new_payment
            job_card.balance_amount = _job_card_balance(quotation_amount, new_payment)
            job_card.flags.ignore_permissions = True
            job_card.save(ignore_permissions=True)

    frappe.db.set_value("Sales Invoice", name, "custom_release_reversed", 1, update_modified=False)

    # Hand the quantities back to the quotation rows and drop the release records.
    released = []
    for rel in frappe.get_all(
        "CAW Job Card Release",
        filters={"sales_invoice": name},
        fields=["name", "quotation_item", "item_code", "qty_released", "uom"],
    ):
        if rel.quotation_item and frappe.db.exists("Quotation Item", rel.quotation_item):
            collected = flt(frappe.db.get_value("Quotation Item", rel.quotation_item, "custom_collected_qty"))
            frappe.db.set_value(
                "Quotation Item", rel.quotation_item, "custom_collected_qty",
                max(collected - flt(rel.qty_released), 0), update_modified=False,
            )
        released.append(f"{flt(rel.qty_released):g} {rel.uom or ''} {rel.item_code}".replace("  ", " "))
        frappe.delete_doc("CAW Job Card Release", rel.name, ignore_permissions=True, force=True)
    for ceiling in frappe.get_all("CAW Ceiling Release", filters={"sales_invoice": name}, pluck="name"):
        frappe.delete_doc("CAW Ceiling Release", ceiling, ignore_permissions=True, force=True)

    note = f"Release undone on {name}: {', '.join(released)} returned to stock"
    if stock_entries:
        note += f" (cancelled {', '.join(stock_entries)})"
    if draft_amendments:
        note += f"; deleted draft amendment {', '.join(draft_amendments)}"
    note += f". Reason: {reason}"
    _write_job_card_amendment_event(job_card, "Release Reversed", note=note)
    frappe.get_doc("Sales Invoice", name).add_comment("Comment", note)

    return {"name": name, "job_card": job_card.name, "stock_entries": stock_entries, "deleted_drafts": draft_amendments}


# ── Amendment lifecycle ──────────────────────────────────────────────────────────

def _get_invoice_job_card(invoice):
    name = invoice.get("custom_source_job_card")
    if not name and invoice.get("custom_source_quotation"):
        name = _resolve_job_card_for_quotation(invoice.custom_source_quotation)
    if name and frappe.db.exists("CAW Job Card", name):
        return frappe.get_doc("CAW Job Card", name)
    return None


def _reverse_partial_invoice_payment(job_card, invoice):
    impact = _round_job_card_amount(_get_invoice_display_amount(invoice.grand_total, invoice))
    if impact <= 0:
        return
    job_card.reload()
    quotation_amount = _round_job_card_amount(job_card.quotation_amount)
    new_payment = _round_job_card_amount(max(flt(job_card.payment_amount) - impact, 0))
    job_card.payment_amount = new_payment
    job_card.balance_amount = _job_card_balance(quotation_amount, new_payment)
    job_card.flags.ignore_permissions = True
    job_card.save(ignore_permissions=True)
    _write_job_card_amendment_event(
        job_card, "Invoice Cancelled", amount_paid=-impact, note=f"Cancelled {invoice.name}"
    )


def _quotation_chain_has_live_invoice(chain):
    """Any Sales Invoice on this chain that still has to be amended rather than the Quotation.
    A cancelled invoice whose Job Card was cancelled too is a fully reversed sale (nothing left
    to amend), so the Quotation itself may be amended again."""
    for invoice in frappe.get_all(
        "Sales Invoice",
        filters={"custom_source_quotation": ["in", chain]},
        fields=["docstatus", "custom_source_job_card"],
    ):
        if invoice.docstatus == 2 and _is_release_reversed(invoice.name):
            continue
        if invoice.docstatus != 2 or not invoice.custom_source_job_card:
            return True
        if frappe.db.get_value("CAW Job Card", invoice.custom_source_job_card, "status") != "Cancelled":
            return True
    return False


@frappe.whitelist()
def get_quotation_amendment_eligibility(quotation):
    if not quotation or not frappe.db.exists("Quotation", quotation):
        return {"can_amend": False, "reasons": ["Quotation not found."], "job_card": None}

    doc = frappe.get_doc("Quotation", quotation)
    chain = _resolve_quotation_chain(quotation) or [quotation]
    reasons = []

    if doc.docstatus == 0:
        reasons.append("Draft quotations are edited directly in the Builder, not amended.")
    if chain[-1] != quotation:
        reasons.append("A newer revision of this Quotation already exists.")
    if frappe.db.exists("Quotation", {"amended_from": quotation}):
        reasons.append("This Quotation has already been amended.")
    if frappe.db.exists("Sales Order Item", {"prevdoc_docname": ["in", chain], "docstatus": ["<", 2]}):
        reasons.append("A Sales Order exists for this Quotation.")
    if _quotation_chain_has_live_invoice(chain):
        reasons.append("A Sales Invoice exists for this Quotation — amend the invoice instead.")
    if frappe.db.exists("CAW Ceiling Release", {"quotation": ["in", chain]}):
        reasons.append("Goods have already been released for this Quotation.")
    if any(
        flt(getattr(r, "custom_collected_qty", 0)) > 0 or flt(getattr(r, "custom_released_qty", 0)) > 0
        for r in doc.items
    ):
        reasons.append("Goods have already been released for this Quotation.")

    # De-duplicate while keeping order.
    reasons = list(dict.fromkeys(reasons))
    return {
        "can_amend": not reasons,
        "reasons": reasons,
        "job_card": _resolve_job_card_for_quotation(quotation),
    }


@frappe.whitelist()
def cancel_quotation(quotation):
    # Bypasses doctype permissions below (sales staff may lack native cancel rights),
    # so restrict it to the roles the Sales Invoice / Quotation Manager pages allow.
    frappe.only_for(["System Manager", "Sales User"])
    eligibility = get_quotation_amendment_eligibility(quotation)
    if not eligibility["can_amend"]:
        frappe.throw("Cannot amend this Quotation: " + " ".join(eligibility["reasons"]))
    doc = frappe.get_doc("Quotation", quotation)
    if doc.docstatus == 1:
        doc.flags.ignore_permissions = True
        doc.cancel()
    return doc.name


@frappe.whitelist()
def amend_quotation(quotation):
    if not quotation or not frappe.db.exists("Quotation", quotation):
        frappe.throw("Please select a valid Quotation.")
    doc = frappe.get_doc("Quotation", quotation)
    if doc.docstatus != 2:
        frappe.throw("Cancel the Quotation before amending it.")
    if frappe.db.exists("Quotation", {"amended_from": quotation}):
        frappe.throw("This Quotation has already been amended.")

    amended = frappe.copy_doc(doc)
    amended.amended_from = quotation
    amended.docstatus = 0
    amended.status = "Draft"
    amended.flags.ignore_permissions = True
    amended.insert(ignore_permissions=True)
    return amended.name


def _on_quotation_amendment_submitted(quotation_doc):
    """Re-point the existing Job Card to a freshly-submitted amended Quotation, keeping
    its name/number stable. Rejects a new total below the amount already paid."""
    job_card_name = _resolve_job_card_for_quotation(quotation_doc.name)
    if not job_card_name:
        # No Job Card yet — but an unconfirmed deposit may already be held against this
        # chain. Unlike the Job Card case below this is NOT an error worth blocking: a
        # customer taking less than they put down is ordinary, and the excess survives as
        # their credit rather than going missing. It should still be said out loud, since
        # otherwise nothing on screen mentions that money is now stranded.
        deposit_credit = flt((get_quotation_deposit_credit(quotation_doc.name) or {}).get("credit") or 0)
        new_total = _get_quotation_display_total(quotation_doc)
        excess = _round_job_card_amount(deposit_credit - new_total)
        if excess > 0.0001:
            frappe.msgprint(
                f"A deposit of {frappe.utils.fmt_money(deposit_credit)} is held against this "
                f"Quotation, which now totals {frappe.utils.fmt_money(new_total)}. Once a Job "
                f"Card is created, {frappe.utils.fmt_money(excess)} will stay as the customer's "
                "credit — refund it, or leave it to fund another job.",
                title="Deposit is more than the amended total",
                indicator="orange",
            )
        return  # nothing to re-point

    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    # Swap charges stay owed on top of whatever the amended quotation now totals.
    new_total = _round_job_card_amount(
        _get_quotation_display_total(quotation_doc) + flt(job_card.get("swap_charges") or 0)
    )
    paid_to_date = _round_job_card_amount(job_card.payment_amount)
    if new_total < paid_to_date:
        frappe.throw(
            f"The amended Quotation total ({frappe.utils.fmt_money(new_total)}) is below the "
            f"amount already paid ({frappe.utils.fmt_money(paid_to_date)})."
        )

    job_card.quotation = quotation_doc.name
    job_card.quotation_amount = new_total
    job_card.balance_amount = _round_job_card_amount(max(new_total - paid_to_date, 0))
    job_card.flags.ignore_permissions = True
    job_card.save(ignore_permissions=True)
    _write_job_card_amendment_event(
        job_card, "Quotation Amended", note=f"Quotation amended to {quotation_doc.name}"
    )


@frappe.whitelist()
def get_invoice_amendment_eligibility(name):
    if not name or not frappe.db.exists("Sales Invoice", name):
        return {"can_amend": False, "reasons": ["Sales Invoice not found."]}
    invoice = frappe.get_doc("Sales Invoice", name)
    reasons = []
    if invoice.docstatus == 0:
        reasons.append("Draft invoices are edited directly.")
    if invoice.get("is_return"):
        reasons.append("Credit notes and returns are not amended here.")
    if frappe.db.exists("Sales Invoice", {"amended_from": name}):
        reasons.append("This invoice has already been amended.")
    if _is_release_reversed(name):
        reasons.append("This release was undone (nothing left the yard), so there is nothing to amend.")
    return {"can_amend": not reasons, "reasons": reasons}


@frappe.whitelist()
def amend_sales_invoice(name):
    if not name or not frappe.db.exists("Sales Invoice", name):
        frappe.throw("Please select a valid Sales Invoice.")
    invoice = frappe.get_doc("Sales Invoice", name)
    if invoice.docstatus != 2:
        frappe.throw("Cancel the Sales Invoice before amending it.")
    if frappe.db.exists("Sales Invoice", {"amended_from": name}):
        frappe.throw("This invoice has already been amended.")
    if _is_release_reversed(name):
        frappe.throw("This release was undone (nothing left the yard), so there is nothing to amend.")

    amended = frappe.copy_doc(invoice)
    amended.amended_from = name
    amended.docstatus = 0
    amended.update_stock = 0
    amended.set_posting_time = 1
    amended.flags.ignore_permissions = True
    amended.insert(ignore_permissions=True)
    return amended.name


@frappe.whitelist()
def update_and_submit_amended_invoice(name, posting_date=None, due_date=None, po_no=None,
                                      remarks=None, terms=None, select_print_heading=None):
    """Apply the only fields an amended invoice may change (administrative), then submit it
    through the job-card settlement path. Commercial edits are rejected by the validate lock."""
    invoice = frappe.get_doc("Sales Invoice", name)
    if invoice.docstatus != 0 or not invoice.get("amended_from"):
        frappe.throw("This is not an amendable draft invoice.")

    if posting_date:
        invoice.posting_date = posting_date
    if due_date:
        invoice.due_date = due_date
    invoice.po_no = po_no
    invoice.remarks = remarks
    if terms is not None:
        invoice.terms = terms
    if select_print_heading is not None:
        invoice.select_print_heading = select_print_heading

    invoice.set_posting_time = 1
    invoice.flags.ignore_permissions = True
    invoice.save(ignore_permissions=True)  # triggers the administrative-only validation lock
    return submit_sales_invoice(name)


# Item-level fields a submitted-invoice edit may set. Header fields are never
# accepted — the payload is applied row-by-row through this whitelist only.
INVOICE_EDIT_ITEM_FIELDS = (
    "item_code", "item_name", "qty", "rate", "uom",
    "custom_price_list", "custom_product_category", "custom_aluminium_metres",
    "custom_aluminium_color", "custom_ceiling_sq_m", "custom_glass_sale_mode",
    "custom_width_mm", "custom_height_mm", "custom_base_width_ft", "custom_base_height_ft",
    "custom_width_ft", "custom_height_ft", "custom_width_allowance", "custom_height_allowance",
    "custom_area_sqft", "custom_perimeter_rft", "custom_polishing", "custom_holes",
    "custom_hole_type", "custom_notches", "custom_notch_type", "custom_polish_width_sides",
    "custom_polish_height_sides", "custom_polish_type", "custom_sandblast_type",
    "custom_numbering", "custom_sheet_size", "custom_sheet_sft", "custom_sheet_pcs",
)


def _invoice_edit_block_reasons(invoice):
    reasons = []
    if "System Manager" not in frappe.get_roles():
        reasons.append("Only a System Manager can edit a submitted invoice.")
    if invoice.docstatus != 1:
        reasons.append("Only submitted invoices can be edited this way.")
    if invoice.get("is_return"):
        reasons.append("Credit notes and returns cannot be edited here.")
    if invoice.get("amended_from"):
        reasons.append("Amended invoices are administrative-only and cannot be edited here.")
    if frappe.db.exists("Sales Invoice", {"amended_from": invoice.name}):
        reasons.append("This invoice has already been amended.")
    if frappe.db.exists("Sales Invoice", {"return_against": invoice.name, "docstatus": 1}):
        reasons.append("A credit note / return exists against this invoice.")
    return reasons


@frappe.whitelist()
def get_invoice_edit_eligibility(name):
    if not name or not frappe.db.exists("Sales Invoice", name):
        return {"can_edit": False, "reasons": ["Sales Invoice not found."]}
    invoice = frappe.get_doc("Sales Invoice", name)
    reasons = _invoice_edit_block_reasons(invoice)
    return {"can_edit": not reasons, "reasons": reasons}


def _invoice_income_map(invoice):
    """{income_account: total base_net_amount} across all rows, 2dp."""
    income = {}
    for row in invoice.items:
        acc = row.income_account or ""
        income[acc] = flt(income.get(acc, 0)) + flt(row.base_net_amount, 2)
    return {acc: flt(amt, 2) for acc, amt in income.items()}


def _invoice_edit_stock_map(rows, jc_has_sheet_consumption, jc_sheet_rows=()):
    """Aggregate what invoice-time stock deduction the given manual rows imply:
    {item_code: {"qty": ledger_uom_qty, "sheets": {size: pcs}}} — mirroring the
    category logic of _record_ceiling_releases / _record_job_card_item_releases.
    Rows whose stock moved at JC Operations time (laminated glass, and resized/custom
    glass when the job card carries sheet-consumption JSON) are returned separately
    as `excluded` so callers can warn instead of adjusting them."""
    stock_map = {}
    excluded = {}

    def _add(item_code, qty, sheets=None):
        slot = stock_map.setdefault(item_code, {"qty": 0.0, "sheets": {}})
        slot["qty"] += flt(qty)
        for size, pcs in (sheets or {}).items():
            slot["sheets"][size] = flt(slot["sheets"].get(size, 0)) + flt(pcs)

    for row in rows:
        category = getattr(row, "custom_product_category", "") or ""
        native_qty = _get_partial_row_native_full(row)

        if category in ("Aluminium", "Fittings", "Rubber", "Silicone"):
            if native_qty > 0.0001:
                _add(row.item_code, native_qty)

        elif _is_ceiling_bundle_row(row):
            sqm = flt(getattr(row, "custom_ceiling_sq_m", 0))
            if sqm > 0.0001:
                _add(row.item_code, sqm)
                for comp in CEILING_COMPONENTS:
                    if comp.get("uses_parent_item"):
                        continue
                    comp_qty = get_ceiling_whole_piece_qty(sqm, comp["ratio"], comp["mode"])
                    if comp_qty > 0.0001:
                        _add(comp["item_code"], comp_qty)

        elif category == "Glass":
            glass_type = frappe.get_cached_value("Item", row.item_code, "custom_glass_type")
            sale_mode = getattr(row, "custom_glass_sale_mode", "") or ""
            if glass_type == "Laminated" or (
                jc_has_sheet_consumption and sale_mode in ("Resized", "Custom")
            ) or (sale_mode == "Sheet" and getattr(row, "custom_quotation_row", None) in jc_sheet_rows):
                # Deducted via JC Operations (sheet consumption), keyed to quotation
                # rows — not safely adjustable from invoice rows.
                excluded[row.item_code] = flt(excluded.get(row.item_code, 0)) + native_qty
                continue
            sft = _native_release_qty_to_sft(row, native_qty)
            if sft > 0.0001:
                sheets = None
                if sale_mode == "Sheet" and getattr(row, "custom_sheet_size", ""):
                    sheets = {row.custom_sheet_size: native_qty}
                _add(row.item_code, sft, sheets)

    return stock_map, excluded


def _create_invoice_edit_stock_entry(entry_type, rows, company, job_card_name, invoice_name):
    """One corrective Stock Entry for an invoice edit. Material Issue keeps the
    'Deducted for CAW Job Card:' remark convention so deduction reports still match;
    Material Receipt deliberately uses 'Returned for...' so they don't double-count."""
    rows = _stock_rows_only(rows)
    if not rows:
        return None
    entry = frappe.new_doc("Stock Entry")
    entry.stock_entry_type = entry_type
    entry.company = company
    if entry_type == "Material Issue":
        entry.remarks = f"Deducted for CAW Job Card: {job_card_name}\nInvoice Edit: {invoice_name}"
    else:
        entry.remarks = f"Returned for CAW Job Card: {job_card_name} (Invoice Edit: {invoice_name})"
    if invoice_name:
        entry.custom_sales_invoice = invoice_name
    for r in rows:
        item_dict = {"item_code": r["item_code"], "qty": round(flt(r["qty"]), 4)}
        if entry_type == "Material Issue":
            item_dict["s_warehouse"] = r["warehouse"]
        else:
            item_dict["t_warehouse"] = r["warehouse"]
        if r.get("description"):
            item_dict["description"] = r["description"]
        entry.append("items", item_dict)
    entry.flags.ignore_permissions = True
    entry.insert()
    entry.submit()
    return entry.name


def _apply_invoice_edit_stock_deltas(old_rows, invoice, job_card_name, warnings):
    """Create corrective Stock Entries covering the difference between the old and
    new manual rows (invoice-time-deducted categories only). Returns entry names."""
    jc_sheet_json = None
    if job_card_name:
        jc_sheet_json = frappe.db.get_value("CAW Job Card", job_card_name, "custom_sheet_consumption_json")
    jc_has_sheets = bool(jc_sheet_json and json.loads(jc_sheet_json or "{}"))

    new_rows = [r for r in invoice.items if not getattr(r, "custom_auto_generated", 0)]
    jc_sheet_rows = _jc_ops_sheet_rows(job_card_name)
    old_map, old_excluded = _invoice_edit_stock_map(old_rows, jc_has_sheets, jc_sheet_rows)
    new_map, new_excluded = _invoice_edit_stock_map(new_rows, jc_has_sheets, jc_sheet_rows)

    for item_code in set(old_excluded) | set(new_excluded):
        if abs(flt(old_excluded.get(item_code, 0)) - flt(new_excluded.get(item_code, 0))) > 0.0001:
            warnings.append(
                f"Stock for {item_code} was deducted via JC Operations and was NOT "
                "auto-adjusted — correct it from the Job Card's JC Operations."
            )

    company = _get_default_stock_company()
    warehouse = _get_default_receiving_warehouse(company)
    issues, receipts = [], []

    for item_code in sorted(set(old_map) | set(new_map)):
        old_slot = old_map.get(item_code, {"qty": 0, "sheets": {}})
        new_slot = new_map.get(item_code, {"qty": 0, "sheets": {}})
        delta = flt(new_slot["qty"]) - flt(old_slot["qty"])

        sheet_deltas = {}
        for size in set(old_slot["sheets"]) | set(new_slot["sheets"]):
            d = flt(new_slot["sheets"].get(size, 0)) - flt(old_slot["sheets"].get(size, 0))
            if abs(d) > 0.0001:
                sheet_deltas[size] = d

        if abs(delta) <= 0.0001:
            if sheet_deltas:
                warnings.append(
                    f"Sheet size mix for {item_code} changed without a net SFT change — "
                    "the derived sheet-count ledger may drift; review it manually."
                )
            continue

        consumed = [{"size": s, "pcs": d} for s, d in sheet_deltas.items() if d > 0]
        returned = [{"size": s, "pcs": -d} for s, d in sheet_deltas.items() if d < 0]
        if delta > 0:
            issues.append({
                "item_code": item_code, "qty": delta, "warehouse": warehouse,
                "description": f"Sheets Consumed: {json.dumps(consumed)}" if consumed else None,
            })
        else:
            receipts.append({
                "item_code": item_code, "qty": -delta, "warehouse": warehouse,
                "description": f"Sheets Returned: {json.dumps(returned)}" if returned else None,
            })

    entries = []
    if issues:
        entries.append(_create_invoice_edit_stock_entry("Material Issue", issues, company, job_card_name, invoice.name))
    if receipts:
        entries.append(_create_invoice_edit_stock_entry("Material Receipt", receipts, company, job_card_name, invoice.name))
    return [name for name in entries if name]


def _sync_invoice_edit_release_records(invoice, job_card_name, warnings):
    """Bring CAW Job Card Release / CAW Ceiling Release rows and Quotation Item
    collected quantities in line with the invoice's new manual rows. Matching is by
    item_code within this invoice; ambiguous duplicates are skipped with a warning."""
    visual_vat = _invoice_uses_visual_vat(invoice)

    def _release_amount(row):
        amt = flt(row.amount)
        return _round_job_card_amount(amt * (1 + VAT_RATE)) if visual_vat else _round_job_card_amount(amt)

    new_rows = [r for r in invoice.items if not getattr(r, "custom_auto_generated", 0)]
    new_by_item = {}
    for r in new_rows:
        new_by_item.setdefault(r.item_code, []).append(r)

    quotation_name = invoice.get("custom_source_quotation")
    quotation_rows_by_item = {}
    if quotation_name and frappe.db.exists("Quotation", quotation_name):
        for qrow in frappe.get_doc("Quotation", quotation_name).items:
            if not getattr(qrow, "custom_auto_generated", 0):
                quotation_rows_by_item.setdefault(qrow.item_code, []).append(qrow)

    def _shift_collected_qty(quotation_item_name, delta_native):
        if not quotation_item_name or abs(delta_native) <= 0.0001:
            return
        qrow = frappe.db.get_value(
            "Quotation Item", quotation_item_name,
            ["name", "custom_collected_qty"], as_dict=True,
        )
        if not qrow:
            return
        full = _get_partial_row_native_full(frappe.get_doc("Quotation Item", quotation_item_name))
        new_val = min(max(flt(qrow.custom_collected_qty) + delta_native, 0), full or flt(qrow.custom_collected_qty) + delta_native)
        frappe.db.set_value("Quotation Item", quotation_item_name, "custom_collected_qty", new_val)

    release_rows = frappe.get_all(
        "CAW Job Card Release",
        filters={"sales_invoice": invoice.name},
        fields=["name", "item_code", "qty_released", "quotation_item"],
    )
    releases_by_item = {}
    for rel in release_rows:
        releases_by_item.setdefault(rel.item_code, []).append(rel)

    for item_code in set(releases_by_item) | set(new_by_item):
        rels = releases_by_item.get(item_code, [])
        rows = new_by_item.get(item_code, [])

        if len(rels) > 1 or len(rows) > 1:
            warnings.append(
                f"Release records for {item_code} are ambiguous (duplicate rows) and were not updated."
            )
            continue

        if rels and rows:
            rel, row = rels[0], rows[0]
            new_native = _get_partial_row_native_full(row)
            delta = new_native - flt(rel.qty_released)
            if abs(delta) > 0.0001:
                frappe.db.set_value("CAW Job Card Release", rel.name, {
                    "qty_released": flt(new_native),
                    "amount": _release_amount(row),
                })
                _shift_collected_qty(rel.quotation_item, delta)
        elif rels:
            rel = rels[0]
            _shift_collected_qty(rel.quotation_item, -flt(rel.qty_released))
            frappe.delete_doc("CAW Job Card Release", rel.name, ignore_permissions=True, force=True)
        else:
            row = rows[0]
            new_native = _get_partial_row_native_full(row)
            qrows = quotation_rows_by_item.get(item_code, [])
            quotation_item = qrows[0].name if len(qrows) == 1 else None
            frappe.get_doc({
                "doctype": "CAW Job Card Release",
                "job_card": job_card_name,
                "quotation": quotation_name,
                "sales_invoice": invoice.name,
                "quotation_item": quotation_item,
                "item_code": row.item_code,
                "item_name": row.item_name or row.item_code,
                "category": getattr(row, "custom_product_category", "") or "",
                "qty_released": flt(new_native),
                "uom": row.uom or "",
                "amount": _release_amount(row),
                "is_partial": 1 if invoice.get("custom_is_partial") else 0,
                "changed_by": frappe.session.user,
            }).insert(ignore_permissions=True)
            _shift_collected_qty(quotation_item, new_native)
            if not quotation_item:
                warnings.append(
                    f"Added item {item_code} could not be traced to a quotation row — "
                    "remaining-to-release tracking was not updated for it."
                )

    # Ceiling piece-breakdown audit rows.
    ceiling_rows = frappe.get_all(
        "CAW Ceiling Release",
        filters={"sales_invoice": invoice.name},
        fields=["name", "item_code"],
    )
    ceiling_by_item = {}
    for rel in ceiling_rows:
        ceiling_by_item.setdefault(rel.item_code, []).append(rel)
    new_ceiling_by_item = {}
    for r in new_rows:
        if _is_ceiling_bundle_row(r):
            new_ceiling_by_item.setdefault(r.item_code, []).append(r)

    for item_code in set(ceiling_by_item) | set(new_ceiling_by_item):
        rels = ceiling_by_item.get(item_code, [])
        rows = new_ceiling_by_item.get(item_code, [])
        if len(rels) > 1 or len(rows) > 1:
            warnings.append(
                f"Ceiling release records for {item_code} are ambiguous and were not updated."
            )
            continue
        if rows:
            row = rows[0]
            sqm = flt(getattr(row, "custom_ceiling_sq_m", 0))
            pieces = {
                c["item_code"]: get_ceiling_whole_piece_qty(sqm, c["ratio"], c["mode"])
                for c in CEILING_COMPONENTS
                if not c.get("uses_parent_item")
            }
            values = {
                "released_json": json.dumps(pieces),
                "amount_paid": _release_amount(row),
                "changed_by": frappe.session.user,
            }
            if rels:
                frappe.db.set_value("CAW Ceiling Release", rels[0].name, values)
            else:
                qrows = quotation_rows_by_item.get(item_code, [])
                frappe.get_doc({
                    "doctype": "CAW Ceiling Release",
                    "job_card": job_card_name,
                    "quotation": quotation_name,
                    "sales_invoice": invoice.name,
                    "quotation_item": qrows[0].name if len(qrows) == 1 else None,
                    "item_code": row.item_code,
                    "item_name": row.item_name or row.item_code,
                    "snapshot_json": json.dumps(_get_ceiling_snapshot(qrows[0])) if len(qrows) == 1 else "{}",
                    **values,
                }).insert(ignore_permissions=True)
        elif rels:
            frappe.delete_doc("CAW Ceiling Release", rels[0].name, ignore_permissions=True, force=True)


def _repost_invoice_income_gl(invoice, old_income_map):
    """If the edit shifted amounts between income accounts, rebuild just those GL
    rows. Debtors/tax rows are untouched — the grand total is unchanged by design."""
    new_income_map = _invoice_income_map(invoice)
    if new_income_map == old_income_map:
        return False

    accounts = [a for a in set(old_income_map) | set(new_income_map) if a]
    frappe.db.delete("GL Entry", {
        "voucher_type": "Sales Invoice",
        "voucher_no": invoice.name,
        "account": ["in", accounts],
    })
    from erpnext.accounts.general_ledger import make_entry
    for gl in invoice.get_gl_entries():
        if gl.get("account") in accounts:
            make_entry(gl, adv_adj=False, update_outstanding="No", from_repost=True)
    return True


@frappe.whitelist()
def edit_submitted_invoice_items(name, items, reason=None):
    """Edit a SUBMITTED Sales Invoice's manual item rows in place (no cancel/amend).
    The grand total must remain exactly the same; stock and release bookkeeping are
    auto-corrected for categories deducted at invoice time. System Manager / Sales User only."""
    frappe.only_for(["System Manager", "Sales User"])
    if not name or not frappe.db.exists("Sales Invoice", name):
        frappe.throw("Please select a valid Sales Invoice.")
    reason = (reason or "").strip()
    if not reason:
        frappe.throw("Give a reason for the edit.")

    invoice = frappe.get_doc("Sales Invoice", name)
    reasons = _invoice_edit_block_reasons(invoice)
    if reasons:
        frappe.throw("<br>".join(reasons))

    if isinstance(items, str):
        items = json.loads(items)
    if not items:
        frappe.throw("The invoice must keep at least one item row.")

    # ── Snapshot the old state before touching anything ──────────────
    old_grand_total = flt(invoice.grand_total, 2)
    old_income_map = _invoice_income_map(invoice)
    old_manual_rows = [r.as_dict() for r in invoice.items if not getattr(r, "custom_auto_generated", 0)]
    old_rows_by_name = {r.name: r for r in invoice.items}

    # ── Rebuild the manual rows from the payload ──────────────────────
    kept_rows = []
    for payload in items:
        row_name = payload.get("row_name")
        if row_name:
            row = old_rows_by_name.get(row_name)
            if not row or getattr(row, "custom_auto_generated", 0):
                frappe.throw(f"Row {row_name} does not belong to this invoice.")
        else:
            row = invoice.append("items", {})
        for field in INVOICE_EDIT_ITEM_FIELDS:
            if field in payload:
                row.set(field, payload.get(field))
        if not row.item_code:
            frappe.throw("Every row must have an Item Code.")
        kept_rows.append(row)
    invoice.items = kept_rows
    for idx, row in enumerate(invoice.items, start=1):
        row.idx = idx

    # ── Re-run the pricing engine (regenerates auto service rows) ─────
    from crystal_alluminium_works import sales_invoice_handler
    sales_invoice_handler.on_validate(invoice, None)
    # on_validate only recalculates when it generated auto rows — always recalc.
    invoice.calculate_taxes_and_totals()

    # ── Total lock (±2 tolerance for rounding/cents drift) ─────────────
    INVOICE_EDIT_TOTAL_TOLERANCE = 2
    if abs(flt(invoice.grand_total, 2) - old_grand_total) > INVOICE_EDIT_TOTAL_TOLERANCE:
        frappe.throw(
            f"The grand total must stay within {frappe.utils.fmt_money(INVOICE_EDIT_TOTAL_TOLERANCE, currency=invoice.currency)} "
            f"of the original. Original: {frappe.utils.fmt_money(old_grand_total, currency=invoice.currency)}, "
            f"after edit: {frappe.utils.fmt_money(flt(invoice.grand_total, 2), currency=invoice.currency)}. "
            "Adjust quantities/rates so the totals match."
        )

    # ── Persist in place (update-after-submit path) ────────────────────
    invoice.flags.ignore_permissions = True
    invoice.flags.ignore_validate_update_after_submit = True
    invoice.save()

    gl_reposted = _repost_invoice_income_gl(invoice, old_income_map)

    # ── Stock + release bookkeeping ────────────────────────────────────
    warnings = []
    job_card_name = invoice.get("custom_source_job_card")
    if not job_card_name and invoice.get("custom_source_quotation"):
        job_card_name = _resolve_job_card_for_quotation(invoice.custom_source_quotation)

    stock_entries = []
    if job_card_name:
        old_row_objs = [frappe._dict(r) for r in old_manual_rows]
        stock_entries = _apply_invoice_edit_stock_deltas(old_row_objs, invoice, job_card_name, warnings)
        _sync_invoice_edit_release_records(invoice, job_card_name, warnings)
    else:
        warnings.append("No source job card found — stock and release records were not adjusted.")

    # ── Audit comment ──────────────────────────────────────────────────
    def _row_desc(r):
        return f"{r.get('item_code')} × {flt(r.get('qty'))} @ {flt(r.get('rate'))} = {flt(r.get('amount'))}"
    new_manual = [r.as_dict() for r in invoice.items if not getattr(r, "custom_auto_generated", 0)]
    comment_lines = ["<b>Invoice items edited (submitted, total locked)</b>", "Before:"]
    comment_lines += [f"• {_row_desc(r)}" for r in old_manual_rows]
    comment_lines.append("After:")
    comment_lines += [f"• {_row_desc(r)}" for r in new_manual]
    if stock_entries:
        comment_lines.append("Stock corrections: " + ", ".join(stock_entries))
    if gl_reposted:
        comment_lines.append("Income GL rows reposted.")
    comment_lines.append(f"Reason: {frappe.utils.escape_html(reason)}")
    invoice.add_comment("Comment", "<br>".join(comment_lines))

    edit_name = _record_invoice_item_edit(
        invoice, job_card_name, reason, old_manual_rows, new_manual, old_grand_total, stock_entries, warnings
    )

    return {
        "name": invoice.name,
        "edit": edit_name,
        "grand_total": invoice.grand_total,
        "stock_entries": stock_entries,
        "warnings": warnings,
    }


def _record_invoice_item_edit(invoice, job_card_name, reason, old_rows, new_rows, old_grand_total, stock_entries, warnings):
    """Keep every Edit Items save as a CAW Invoice Item Edit, like a swap, so the Edit Items and
    Swap Items modals show one history. Rows are matched by their row name."""
    old_by_name = {r.get("name"): r for r in old_rows}
    new_by_name = {r.get("name"): r for r in new_rows}

    record = frappe.new_doc("CAW Invoice Item Edit")
    record.sales_invoice = invoice.name
    record.job_card = job_card_name
    record.customer = invoice.customer
    record.customer_name = invoice.get("custom_customer_name") or invoice.customer_name
    record.edited_by = frappe.session.user
    record.edited_on = frappe.utils.now_datetime()
    record.reason = reason
    record.total_before = old_grand_total
    record.total_after = flt(invoice.grand_total, 2)
    record.stock_entries = ", ".join(stock_entries)
    record.warnings = "\n".join(warnings)

    def _gross(value):
        # Kept VAT inclusive, as the customer sees it (the comparison above ran on stored net).
        return flt(_swap_gross(invoice, value), 2)

    def _line(change, old, new):
        ref = new or old
        record.append("items", {
            "change": change,
            "item_code": ref.get("item_code"),
            "item_name": ref.get("item_name"),
            "old_qty": flt(old.get("qty")) if old else 0,
            "old_rate": _gross(old.get("rate")) if old else 0,
            "old_amount": _gross(old.get("amount")) if old else 0,
            "new_qty": flt(new.get("qty")) if new else 0,
            "new_rate": _gross(new.get("rate")) if new else 0,
            "new_amount": _gross(new.get("amount")) if new else 0,
        })

    for name, old in old_by_name.items():
        new = new_by_name.get(name)
        if not new:
            _line("Removed", old, None)
        elif any(
            (old.get(f) or "") != (new.get(f) or "") if f == "item_code" else abs(flt(old.get(f)) - flt(new.get(f))) > 0.0001
            for f in ("item_code", "qty", "rate", "amount")
        ):
            _line("Changed", old, new)
    for name, new in new_by_name.items():
        if name not in old_by_name:
            _line("Added", None, new)

    record.flags.ignore_permissions = True
    record.insert()
    return record.name


# ── Invoice item swap ──────────────────────────────────────────────────────────────────────
# A submitted invoice's line can name a different item of the same category: the stock that
# actually left is corrected (old item back in, new item out) while the line keeps the exact
# amount it was charged, so the invoice total never moves. What the new item would have cost
# against that locked amount decides the outcome: a cheaper item is absorbed, a dearer one is
# owed on the Job Card (swap_charges) and booked straight to income by a Journal Entry — no
# second invoice, so the difference is never taxed again. Every swap is kept as a CAW Invoice
# Item Swap record and a comment on the invoice.

SWAP_NO_DIFFERENCE_TOLERANCE = 1  # KES: same cents rule as job card settlement


def _swap_gross(invoice, net):
    """Net invoice money as the customer sees it: plus the visual 16% when the invoice has no
    tax rows, else scaled by the invoice's own tax."""
    net = flt(net)
    if _invoice_uses_visual_vat(invoice):
        return net * (1 + VAT_RATE)
    net_total = flt(invoice.net_total)
    return net * (flt(invoice.grand_total) / net_total) if net_total else net


def _swap_item_group(item_code):
    return frappe.get_cached_value("Item", item_code, "item_group") or ""


def _validate_swap_target(row, new_item_code):
    if not new_item_code or not frappe.db.exists("Item", new_item_code):
        frappe.throw(f"Row {row.idx}: choose a valid item to swap to.")
    if new_item_code == row.item_code:
        frappe.throw(f"Row {row.idx}: the new item is the same as the current one.")
    if getattr(row, "custom_auto_generated", 0):
        frappe.throw(f"Row {row.idx} is a generated service row and cannot be swapped.")
    if frappe.get_cached_value("Item", new_item_code, "disabled"):
        frappe.throw(f"{new_item_code} is disabled.")
    old_group, new_group = _swap_item_group(row.item_code), _swap_item_group(new_item_code)
    if old_group != new_group:
        frappe.throw(
            f"Row {row.idx}: {row.item_code} ({old_group or 'no group'}) can only be swapped for an "
            f"item in the same category, not {new_item_code} ({new_group or 'no group'})."
        )


def _swap_new_item_value_net(invoice, row, new_item_code):
    """What the new item would have been charged for this row's quantity at today's price,
    with the invoice's Builder +/- % applied — net, like the row's own amount."""
    from crystal_alluminium_works.pricing_engine import (
        calculate_ceiling_pricing,
        get_price_adjustment_multiplier,
        process_glass_item,
    )

    item_group = _swap_item_group(new_item_code)
    temp = frappe.get_doc(dict(row.as_dict(), doctype="Sales Invoice Item", item_code=new_item_code))
    sale_mode = temp.get("custom_glass_sale_mode") or "Resized"

    if item_group == "Glass" and sale_mode == "Sheet":
        rate = get_item_rate(new_item_code, "Wholesale", fallback_rate=0) / (1 + VAT_RATE)
        value = flt(temp.qty) * rate
    elif item_group == "Glass" and (sale_mode == "Full Sheet" or (temp.get("custom_width_mm") and temp.get("custom_height_mm"))):
        process_glass_item(temp, row.idx)
        value = flt(temp.qty) * flt(temp.rate)
    elif item_group == "Ceiling" and flt(temp.get("custom_ceiling_sq_m")):
        calculate_ceiling_pricing(temp, row.idx)
        value = flt(temp.qty) * flt(temp.rate)
    else:
        price_list = row.get("custom_price_list") or "Retail"
        rate = get_item_rate(new_item_code, price_list, fallback_rate=0) / (1 + VAT_RATE)
        value = flt(row.qty) * rate

    return flt(value) * get_price_adjustment_multiplier(invoice)


def _swap_stock_warning(invoice, row, new_item_code, jc_has_sheets, jc_sheet_rows=()):
    """Glass taken at JC Operations (laminated, or cut glass on a card with sheet consumption)
    is not corrected from the invoice — say so before the swap is made."""
    if _swap_item_group(row.item_code) != "Glass":
        return None
    sale_mode = row.get("custom_glass_sale_mode") or ""
    for code in (row.item_code, new_item_code):
        glass_type = frappe.get_cached_value("Item", code, "custom_glass_type")
        if glass_type == "Laminated" or (jc_has_sheets and sale_mode in ("Resized", "Custom")) or (
            sale_mode == "Sheet" and row.get("custom_quotation_row") in jc_sheet_rows
        ):
            return (
                f"Row {row.idx}: stock for this glass was taken at JC Operations, so the swap will "
                "not move it — correct it from the Job Card's JC Operations."
            )
    return None


def _evaluate_invoice_swaps(invoice, swaps):
    """Per-row and total figures for the requested swaps (VAT inclusive, 2dp)."""
    if isinstance(swaps, str):
        swaps = json.loads(swaps)
    swaps = [s for s in (swaps or []) if s.get("row_name") and s.get("new_item_code")]
    if not swaps:
        frappe.throw("Choose at least one item to swap.")

    rows_by_name = {r.name: r for r in invoice.items}
    job_card_name = _swap_job_card_name(invoice)
    jc_has_sheets = False
    if job_card_name:
        jc_sheet_json = frappe.db.get_value("CAW Job Card", job_card_name, "custom_sheet_consumption_json")
        jc_has_sheets = bool(jc_sheet_json and json.loads(jc_sheet_json or "{}"))
    jc_sheet_rows = _jc_ops_sheet_rows(job_card_name)

    seen, rows, warnings = set(), [], []
    for swap in swaps:
        row = rows_by_name.get(swap["row_name"])
        if not row:
            frappe.throw(f"Row {swap['row_name']} does not belong to this invoice.")
        if row.name in seen:
            frappe.throw(f"Row {row.idx} is listed twice.")
        seen.add(row.name)
        new_item_code = swap["new_item_code"]
        _validate_swap_target(row, new_item_code)

        charged = flt(_swap_gross(invoice, row.amount), 2)
        new_value = flt(_swap_gross(invoice, _swap_new_item_value_net(invoice, row, new_item_code)), 2)
        rows.append({
            "row_name": row.name,
            "row_idx": row.idx,
            "category": row.get("custom_product_category") or _swap_item_group(row.item_code),
            "qty": flt(row.qty),
            "old_item_code": row.item_code,
            "old_item_name": row.item_name or row.item_code,
            "new_item_code": new_item_code,
            "new_item_name": frappe.get_cached_value("Item", new_item_code, "item_name") or new_item_code,
            "line_amount": charged,
            "new_item_value": new_value,
            "difference": flt(new_value - charged, 2),
        })
        warning = _swap_stock_warning(invoice, row, new_item_code, jc_has_sheets, jc_sheet_rows)
        if warning:
            warnings.append(warning)

    charged_total = flt(sum(r["line_amount"] for r in rows), 2)
    new_value_total = flt(sum(r["new_item_value"] for r in rows), 2)
    net_difference = flt(new_value_total - charged_total, 2)
    if abs(net_difference) < SWAP_NO_DIFFERENCE_TOLERANCE:
        outcome = "No Difference"
    elif net_difference < 0:
        outcome = "Absorbed"
    else:
        outcome = "To Collect"
        if not job_card_name:
            frappe.throw(
                "This swap costs more than was charged, but the invoice has no Job Card to owe the "
                "difference on. Choose items that cost the same or less."
            )
    return {
        "rows": rows,
        "charged_total": charged_total,
        "new_value_total": new_value_total,
        "net_difference": net_difference,
        "outcome": outcome,
        "job_card": job_card_name,
        "warnings": warnings,
    }


def _swap_job_card_name(invoice):
    job_card_name = invoice.get("custom_source_job_card")
    if not job_card_name and invoice.get("custom_source_quotation"):
        job_card_name = _resolve_job_card_for_quotation(invoice.custom_source_quotation)
    return job_card_name or None


@frappe.whitelist()
def preview_invoice_item_swap(name, swaps):
    """Figures for the Swap Items modal before anything is saved."""
    frappe.only_for(["System Manager", "Sales User"])
    invoice = frappe.get_doc("Sales Invoice", name)
    reasons = _invoice_edit_block_reasons(invoice)
    if reasons:
        frappe.throw("<br>".join(reasons))
    return _evaluate_invoice_swaps(invoice, swaps)


def _book_swap_difference_income(invoice, row, job_card, amount, swap_name):
    """Book what the dearer items cost over the locked amount as income: Debtors (the customer)
    to the swapped line's income account, as charged — no tax, the goods were taxed on the
    invoice already. The customer's payment, allocated to the Job Card, clears the Debtors side."""
    company = invoice.company
    debtors = get_party_account("Customer", invoice.customer, company)
    income_account = row.income_account or frappe.get_cached_value("Company", company, "default_income_account")
    cost_center = row.cost_center or frappe.get_cached_value("Company", company, "cost_center")
    remark = (
        f"Item swap {swap_name} on {invoice.name} ({job_card.name}): price difference owed by the "
        "customer. Income only — no new invoice, no VAT."
    )
    journal = frappe.new_doc("Journal Entry")
    journal.voucher_type = "Journal Entry"
    journal.company = company
    journal.posting_date = frappe.utils.today()
    journal.user_remark = remark
    journal.append("accounts", {
        "account": debtors,
        "party_type": "Customer",
        "party": invoice.customer,
        "debit_in_account_currency": flt(amount, 2),
        "cost_center": cost_center,
        "user_remark": remark,
    })
    journal.append("accounts", {
        "account": income_account,
        "credit_in_account_currency": flt(amount, 2),
        "cost_center": cost_center,
        "user_remark": remark,
    })
    journal.flags.ignore_permissions = True
    journal.insert()
    journal.submit()
    return journal.name


def _rename_swapped_release_records(invoice, row, old_item_code, warnings):
    """Release records for this invoice line now name the new item; the quotation row they
    point at (and its collected quantity) stay as they were — the goods did go out."""
    for doctype in ("CAW Job Card Release", "CAW Ceiling Release"):
        filters = {"sales_invoice": invoice.name, "item_code": old_item_code}
        if row.get("custom_quotation_row"):
            filters["quotation_item"] = row.custom_quotation_row
        names = frappe.get_all(doctype, filters=filters, pluck="name")
        if len(names) > 1:
            warnings.append(f"{doctype} for {old_item_code} is ambiguous and still names the old item.")
            continue
        for rel in names:
            frappe.db.set_value(doctype, rel, {"item_code": row.item_code, "item_name": row.item_name})


@frappe.whitelist()
def get_invoice_change_history(name):
    """Every item swap and Edit Items save on this invoice, newest first, for the log shown in
    the Swap Items and Edit Items modals."""
    frappe.only_for(["System Manager", "Sales User"])
    history = []
    for swap in frappe.get_all(
        "CAW Invoice Item Swap",
        filters={"sales_invoice": name},
        fields=["name", "swapped_by", "swapped_on", "outcome", "net_difference", "reason", "charged_total"],
    ):
        items = frappe.get_all(
            "CAW Invoice Item Swap Row", filters={"parent": swap.name},
            fields=["old_item_code", "new_item_code", "qty"], order_by="idx",
        )
        history.append({
            "kind": "Swap", "name": swap.name, "doctype": "CAW Invoice Item Swap",
            "by": swap.swapped_by, "on": swap.swapped_on, "reason": swap.reason,
            "outcome": swap.outcome, "difference": swap.net_difference,
            "original_amount": swap.charged_total,
            "lines": [f"{i.old_item_code} → {i.new_item_code} × {flt(i.qty)}" for i in items],
        })
    for edit in frappe.get_all(
        "CAW Invoice Item Edit",
        filters={"sales_invoice": name},
        fields=["name", "edited_by", "edited_on", "reason"],
    ):
        items = frappe.get_all(
            "CAW Invoice Item Edit Row", filters={"parent": edit.name},
            fields=["change", "item_code", "old_qty", "new_qty", "old_rate", "new_rate", "old_amount"], order_by="idx",
        )
        lines = []
        for i in items:
            if i.change == "Added":
                lines.append(f"Added {i.item_code} × {flt(i.new_qty)} @ {flt(i.new_rate)}")
            elif i.change == "Removed":
                lines.append(f"Removed {i.item_code} × {flt(i.old_qty)}")
            else:
                lines.append(f"{i.item_code}: qty {flt(i.old_qty)} → {flt(i.new_qty)}, rate {flt(i.old_rate)} → {flt(i.new_rate)}")
        history.append({
            "kind": "Edit", "name": edit.name, "doctype": "CAW Invoice Item Edit",
            "by": edit.edited_by, "on": edit.edited_on, "reason": edit.reason,
            "outcome": "", "difference": 0, "lines": lines,
            # What the changed and removed lines were worth before the edit (added lines had none).
            "original_amount": flt(sum(flt(i.old_amount) for i in items), 2),
        })
    for entry in history:
        entry["by_name"] = frappe.utils.get_fullname(entry["by"])
    history.sort(key=lambda e: str(e["on"] or ""), reverse=True)
    return history


@frappe.whitelist()
def swap_invoice_items(name, swaps, reason):
    """Swap items on a SUBMITTED invoice keeping every line's amount (and so the total) as it
    was. Stock follows the goods; a dearer swap is owed on the Job Card. See the section note."""
    frappe.only_for(["System Manager", "Sales User"])
    reason = (reason or "").strip()
    if not reason:
        frappe.throw("Give a reason for the swap.")

    invoice = frappe.get_doc("Sales Invoice", name)
    reasons = _invoice_edit_block_reasons(invoice)
    if reasons:
        frappe.throw("<br>".join(reasons))

    evaluation = _evaluate_invoice_swaps(invoice, swaps)
    old_manual_rows = [r.as_dict() for r in invoice.items if not getattr(r, "custom_auto_generated", 0)]
    old_grand_total = flt(invoice.grand_total, 2)

    rows_by_name = {r.name: r for r in invoice.items}
    for entry in evaluation["rows"]:
        row = rows_by_name[entry["row_name"]]
        new_item = frappe.get_cached_doc("Item", entry["new_item_code"])
        old_name = row.item_name or row.item_code
        row.item_code = new_item.name
        row.item_name = new_item.item_name or new_item.name
        if row.description and old_name and old_name in row.description:
            row.description = row.description.replace(old_name, row.item_name)
        elif not row.description or row.description == old_name:
            row.description = row.item_name
        row.item_group = new_item.item_group
        row.stock_uom = new_item.stock_uom
        # qty, rate and amount are left exactly as charged.

    # Item identity only — the pricing engine is deliberately not re-run, so nothing re-prices.
    invoice.flags.ignore_permissions = True
    invoice.flags.ignore_validate_update_after_submit = True
    invoice.save()
    if abs(flt(invoice.grand_total, 2) - old_grand_total) > 0.01:
        frappe.throw("The swap changed the invoice total; nothing was saved.")

    warnings = list(evaluation["warnings"])
    job_card_name = evaluation["job_card"]
    stock_entries = []
    if job_card_name:
        old_row_objs = [frappe._dict(r) for r in old_manual_rows]
        stock_entries = _apply_invoice_edit_stock_deltas(old_row_objs, invoice, job_card_name, warnings)
    else:
        warnings.append("No source job card found — stock was not adjusted.")
    for entry in evaluation["rows"]:
        _rename_swapped_release_records(invoice, rows_by_name[entry["row_name"]], entry["old_item_code"], warnings)

    swap = frappe.new_doc("CAW Invoice Item Swap")
    swap.sales_invoice = invoice.name
    swap.job_card = job_card_name
    swap.customer = invoice.customer
    swap.customer_name = invoice.get("custom_customer_name") or invoice.customer_name
    swap.swapped_by = frappe.session.user
    swap.swapped_on = frappe.utils.now_datetime()
    swap.reason = reason
    swap.outcome = evaluation["outcome"]
    swap.charged_total = evaluation["charged_total"]
    swap.new_value_total = evaluation["new_value_total"]
    swap.net_difference = evaluation["net_difference"]
    swap.stock_entries = ", ".join(stock_entries)
    for entry in evaluation["rows"]:
        swap.append("items", {k: v for k, v in entry.items() if k != "row_name"})
    swap.flags.ignore_permissions = True
    swap.insert()

    difference_journal = None
    if evaluation["outcome"] == "To Collect":
        job_card = frappe.get_doc("CAW Job Card", job_card_name)
        owed = _round_job_card_amount(evaluation["net_difference"])
        first_row = rows_by_name[evaluation["rows"][0]["row_name"]]
        difference_journal = _book_swap_difference_income(invoice, first_row, job_card, owed, swap.name)
        job_card.swap_charges = _round_job_card_amount(flt(job_card.get("swap_charges")) + owed)
        job_card.quotation_amount = _round_job_card_amount(flt(job_card.quotation_amount) + owed)
        job_card.balance_amount = _job_card_balance(job_card.quotation_amount, flt(job_card.payment_amount))
        job_card.flags.ignore_permissions = True
        job_card.save(ignore_permissions=True)
        _write_job_card_amendment_event(
            job_card, "Item Swap",
            note=f"{swap.name}: items swapped on {invoice.name}; {frappe.utils.fmt_money(owed, currency=invoice.currency)} owed",
        )
        frappe.db.set_value("CAW Invoice Item Swap", swap.name, "difference_journal", difference_journal)

    money = lambda v: frappe.utils.fmt_money(v, currency=invoice.currency)
    lines = [f"<b>Items swapped</b> ({swap.name}) by {frappe.utils.get_fullname(frappe.session.user)}"]
    for entry in evaluation["rows"]:
        lines.append(
            f"• Row {entry['row_idx']}: {entry['old_item_code']} → {entry['new_item_code']} "
            f"× {entry['qty']} — charged {money(entry['line_amount'])}, new item worth "
            f"{money(entry['new_item_value'])} ({'+' if entry['difference'] >= 0 else '−'}{money(abs(entry['difference']))})"
        )
    if evaluation["outcome"] == "To Collect":
        lines.append(f"Difference {money(evaluation['net_difference'])} owed on {job_card_name}, booked as income ({difference_journal}).")
    elif evaluation["outcome"] == "Absorbed":
        lines.append(f"Difference {money(abs(evaluation['net_difference']))} absorbed.")
    else:
        lines.append("No price difference.")
    lines.append(f"Reason: {frappe.utils.escape_html(reason)}")
    if stock_entries:
        lines.append("Stock corrections: " + ", ".join(stock_entries))
    invoice.add_comment("Comment", "<br>".join(lines))

    job_card_info = frappe.db.get_value(
        "CAW Job Card", job_card_name, ["customer", "customer_name", "quotation", "payment_mode"], as_dict=True
    ) if job_card_name else None
    return {
        "swap": swap.name,
        "outcome": evaluation["outcome"],
        "net_difference": evaluation["net_difference"],
        "difference_journal": difference_journal,
        "job_card": job_card_name,
        "job_card_info": job_card_info,
        "stock_entries": stock_entries,
        "warnings": warnings,
    }


def _relink_ceiling_releases(invoice):
    """Move CAW Ceiling Release audit rows from the cancelled invoice to its amendment so a
    physical release stays a single event across invoice revisions."""
    if not invoice.get("amended_from"):
        return
    frappe.db.set_value(
        "CAW Ceiling Release",
        {"sales_invoice": invoice.amended_from},
        "sales_invoice",
        invoice.name,
        update_modified=False,
    )


def _submit_amended_partial_invoice(invoice, job_card):
    """Submit an administratively-amended partial invoice: settle it, re-apply the same
    payment impact exactly once (the amount cannot have changed), and re-link releases."""
    paid_invoice = _submit_and_settle_job_card_sales_invoice(invoice, job_card, preserve_payment=True)

    impact = _round_job_card_amount(_get_invoice_display_amount(paid_invoice.grand_total, paid_invoice))
    job_card.reload()
    quotation_amount = _round_job_card_amount(job_card.quotation_amount)
    new_payment = _round_job_card_amount(flt(job_card.payment_amount) + impact)
    if quotation_amount > 0:
        new_payment = min(new_payment, quotation_amount)
    job_card.payment_amount = new_payment
    job_card.balance_amount = _job_card_balance(quotation_amount, new_payment)
    job_card.flags.ignore_permissions = True
    job_card.save(ignore_permissions=True)

    _relink_ceiling_releases(paid_invoice)
    _write_job_card_amendment_event(
        job_card, "Invoice Amended", amount_paid=impact, note=f"Re-submitted as {paid_invoice.name}"
    )
    return paid_invoice


def on_sales_invoice_submit(doc, method):
    """When a Sales Return (qty-reversing credit note) is submitted against a job-card
    invoice, give back the returned quantity on custom_collected_qty so 'remaining to
    invoice' stays correct. Price-only credit notes and non-job-card invoices are ignored,
    and ambiguous row mappings are skipped (the counter stays conservatively low, which can
    never cause over-billing).

    Only when the credit note says Goods Returned? = Yes. A credit note never moves stock, so
    one for a KRA duplicate or a price correction gave the items back to the Job Card while
    they had already left, and its Partial Invoice offered them again (8485 against 80886,
    26 Oct 2026)."""
    if not doc.get("is_return") or not doc.get("return_against"):
        return
    if doc.get("custom_goods_returned") != "Yes":
        return
    original = frappe.db.get_value(
        "Sales Invoice", doc.return_against, ["custom_source_quotation"], as_dict=True
    )
    if not original or not original.custom_source_quotation:
        return
    job_card_name = _resolve_job_card_for_quotation(original.custom_source_quotation)
    if not job_card_name:
        return
    quotation_name = frappe.db.get_value("CAW Job Card", job_card_name, "quotation")
    if not quotation_name or not frappe.db.exists("Quotation", quotation_name):
        return
    quotation = frappe.get_doc("Quotation", quotation_name)

    rows_by_item = {}
    for row in quotation.items:
        if getattr(row, "custom_auto_generated", 0):
            continue
        rows_by_item.setdefault(row.item_code, []).append(row)

    for ret in doc.items:
        if getattr(ret, "custom_auto_generated", 0):
            continue
        candidates = rows_by_item.get(ret.item_code)
        if not candidates or len(candidates) != 1:
            continue  # ambiguous mapping — leave the counter untouched (safe direction)
        qrow = candidates[0]
        if _is_ceiling_bundle_row(qrow):
            continue  # ceiling native unit is sq m, not row qty — skip to stay safe
        current = flt(getattr(qrow, "custom_collected_qty", 0))
        if current <= 0:
            continue
        returned_native = abs(flt(ret.qty))
        frappe.db.set_value(
            "Quotation Item", qrow.name, "custom_collected_qty", max(current - returned_native, 0)
        )


@frappe.whitelist()
def get_glass_batch_uom_qty(rows):
    """Square feet per row for the Quotation Builder's Glass "Fill Details" total, worked out the
    way calculate_glass_total prices them (sizes rounded by mm_to_ft for the glass type, plus the
    W+/H+ allowances) times Pcs. Read-only; a row without both a width and a height counts 0."""
    from crystal_alluminium_works.pricing_engine import mm_to_ft

    rows = json.loads(rows) if isinstance(rows, str) else (rows or [])
    glass_types = {}
    out = []
    for row in rows:
        width_mm = frappe.utils.flt(row.get("width_mm"))
        height_mm = frappe.utils.flt(row.get("height_mm"))
        if width_mm <= 0 or height_mm <= 0:
            out.append(0)
            continue
        item_code = row.get("item_code")
        if item_code not in glass_types:
            glass_types[item_code] = frappe.db.get_value("Item", item_code, "custom_glass_type") or "Ordinary"
        glass_type = glass_types[item_code]
        width_ft = mm_to_ft(width_mm, glass_type=glass_type) + frappe.utils.flt(row.get("width_allowance"))
        height_ft = mm_to_ft(height_mm, glass_type=glass_type) + frappe.utils.flt(row.get("height_allowance"))
        out.append(width_ft * height_ft * (frappe.utils.flt(row.get("qty")) or 1))
    return out


@frappe.whitelist()
def calculate_glass_total(item_code, price_list, qty, sale_mode, width_mm, height_mm,
                          polishing=None, holes=0, sandblast_type=None,
                          polish_width_sides=0, polish_height_sides=0, notches=0,
                          width_allowance=0, height_allowance=0,
                          polish_type=None, hole_type=None, notch_type=None):
    """
    Calculates the full composite total for a Glass item in the Quotation Builder,
    including glass base cost and all applicable service costs (polishing, drilling, sandblasting).
    Returns a breakdown so the frontend can display and store the correct total.
    """
    from crystal_alluminium_works.pricing_engine import mm_to_ft, mm_to_piece_rft, get_polishing_rft

    width_mm = float(width_mm or 0)
    height_mm = float(height_mm or 0)
    width_allowance = frappe.utils.flt(width_allowance or 0)
    height_allowance = frappe.utils.flt(height_allowance or 0)
    qty = frappe.utils.flt(qty or 1)
    holes = int(holes or 0)
    notches = int(notches or 0)
    polish_width_sides = frappe.utils.cint(polish_width_sides or 0)
    polish_height_sides = frappe.utils.cint(polish_height_sides or 0)
    polishing = int(polishing or 0)
    sandblast_type = sandblast_type or "None"

    # --- Base glass rate (from selected selling price, fallback to hidden retail-backed standard_rate) ---
    item_price = frappe.db.get_value(
        "Item Price",
        {"item_code": item_code, "price_list": price_list, "selling": 1},
        "price_list_rate"
    )
    base_rate = float(item_price or frappe.get_cached_value("Item", item_code, "standard_rate") or 0.0) / 1.16

    breakdown = []
    total = 0.0

    if sale_mode in ("Full Sheet", "Sheet"):
        amount = qty * float(base_rate)
        label = "Glass (Sheet)" if sale_mode == "Sheet" else "Glass (Full Sheet)"
        breakdown.append({"label": label, "qty": qty, "rate": base_rate, "amount": amount})
        total = amount
        return {"total": total, "breakdown": breakdown}

    # --- Dimensions ---
    glass_type = frappe.db.get_value("Item", item_code, "custom_glass_type") or "Ordinary"
    base_width_ft = mm_to_ft(width_mm, glass_type=glass_type) if width_mm else 0.0
    base_height_ft = mm_to_ft(height_mm, glass_type=glass_type) if height_mm else 0.0
    width_ft = base_width_ft + width_allowance
    height_ft = base_height_ft + height_allowance
    area_sqft = width_ft * height_ft
    perimeter_rft = get_polishing_rft(
        mm_to_piece_rft(width_mm),
        mm_to_piece_rft(height_mm),
        qty,
        polish_width_sides,
        polish_height_sides,
        polishing,
    )

    glass_qty = qty * area_sqft
    glass_amount = glass_qty * float(base_rate)
    breakdown.append({"label": "Glass", "qty": round(glass_qty, 4), "rate": base_rate, "amount": glass_amount})
    total += glass_amount

    # --- Service rates: uses global Glass Pricing Settings ---
    try:
        settings = frappe.get_single("Glass Pricing Settings")
    except Exception:
        settings = frappe._dict(polishing_rate=0, hole_rate=0, notch_rate=0, sandblast_rate=0)

    # Polishing
    if not polish_width_sides and not polish_height_sides and polishing:
        polish_width_sides = 2
        polish_height_sides = 2

    if polish_width_sides or polish_height_sides:
        polish_type, pol_rate = get_glass_service_rate(
            settings,
            GLASS_POLISH_RATE_TYPES,
            polish_type,
            DEFAULT_GLASS_POLISH_TYPE,
            "polishing_rate",
        )
        pol_qty = get_polishing_rft(
            mm_to_piece_rft(width_mm),
            mm_to_piece_rft(height_mm),
            qty,
            polish_width_sides,
            polish_height_sides,
            polishing,
        )
        pol_amount = pol_qty * pol_rate
        breakdown.append({"label": f"Polishing ({polish_type})", "qty": round(pol_qty, 4), "rate": pol_rate, "amount": pol_amount})
        total += pol_amount

    # Holes
    if holes > 0:
        hole_type, hole_rate = get_glass_service_rate(
            settings,
            GLASS_HOLE_RATE_TYPES,
            hole_type,
            DEFAULT_GLASS_HOLE_TYPE,
            "hole_rate",
        )
        hole_qty = qty * holes
        hole_amount = hole_qty * hole_rate
        breakdown.append({"label": f"Hole Drilling ({hole_type})", "qty": hole_qty, "rate": hole_rate, "amount": hole_amount})
        total += hole_amount

    # Notches
    if notches > 0:
        notch_type, notch_rate = get_glass_service_rate(
            settings,
            GLASS_NOTCH_RATE_TYPES,
            notch_type,
            DEFAULT_GLASS_NOTCH_TYPE,
            "notch_rate",
        )
        notch_qty = qty * notches
        notch_amount = notch_qty * notch_rate
        breakdown.append({"label": f"Notching ({notch_type})", "qty": notch_qty, "rate": notch_rate, "amount": notch_amount})
        total += notch_amount

    # Sandblasting
    if sandblast_type in ["Half", "Full"]:
        sb_rate = float(settings.sandblast_rate or 0) / 1.16
        sb_qty = glass_qty / 2.0 if sandblast_type == "Half" else glass_qty
        sb_amount = sb_qty * sb_rate
        breakdown.append({"label": f"Sandblasting ({sandblast_type})", "qty": round(sb_qty, 4), "rate": sb_rate, "amount": sb_amount})
        total += sb_amount

    return {
        "total": total,
        "base_width_ft": base_width_ft,
        "base_height_ft": base_height_ft,
        "area_sqft": area_sqft,
        "perimeter_rft": perimeter_rft,
        "width_ft": width_ft,
        "height_ft": height_ft,
        "base_rate": base_rate,
        "breakdown": breakdown
    }

@frappe.whitelist()
def calculate_ceiling_total(item_code, price_list, quantity):
    quantity = frappe.utils.flt(quantity or 100)
    price_list = price_list or "Retail"
    parent_rate = get_item_rate(item_code, price_list, fallback_rate=0) / 1.16
    parent_amount = quantity * parent_rate
    breakdown = [{
        "label": frappe.get_cached_value("Item", item_code, "item_name") or item_code,
        "qty": quantity,
        "rate": parent_rate,
        "amount": parent_amount,
    }]
    total = parent_amount

    # Ensure component items exist so we can fetch their prices
    try:
        ensure_ceiling_component_items()
    except Exception:
        pass

    for component in CEILING_COMPONENTS:
        piece_qty = get_ceiling_whole_piece_qty(quantity, component["ratio"], component["mode"])
        comp_code = component.get("item_code")
        breakdown.append({
            "label": frappe.get_cached_value("Item", comp_code, "item_name") or comp_code,
            "qty": piece_qty,
            "rate": 0,
            "amount": 0,
        })

    return {
        "total": total,
        "base_rate": parent_rate,
        "base_qty": 1,
        "breakdown": breakdown,
    }

MANAGE_ITEMS_PAGE_LENGTH = 30


def _items_page_result(rows, page, page_length, total_count):
    return {
        "rows": rows,
        "page": page,
        "page_length": page_length,
        "total_count": total_count,
        "has_next": (page - 1) * page_length + len(rows) < total_count,
    }


def _natural_sort_key(value):
    """Sort key that orders 'A2' before 'A10' and ignores case, like the page's old browser sort."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", value or "")]


@frappe.whitelist()
def get_items_with_prices(category, search=None, page=None, page_length=None):
    """
    Fetches all items in the given category, along with their
    Retail and Wholesale prices.

    With `page` (Manage Items page) the items are filtered by `search` (name, code or product
    code), sorted by item code and returned one page at a time as
    {rows, page, page_length, total_count, has_next}; prices and ceiling configuration are
    looked up for that page only. Without it every item comes back as a list (Quotation
    Builder, price list).
    """
    storage_category = _get_storage_category(category)
    if storage_category == "Aluminium":
        _ensure_aluminium_pricing_storage()
    elif category == "Ceiling":
        _ensure_ceiling_configuration_storage()
    glass_type_field_exists = _item_has_field("custom_glass_type")
    filters = {"item_group": storage_category, "disabled": 0}
    if category in GLASS_CATEGORY_TO_TYPE and glass_type_field_exists:
        filters["custom_glass_type"] = GLASS_CATEGORY_TO_TYPE[category]

    item_fields = ["name", "item_code", "item_name", "stock_uom", "standard_rate"]
    if glass_type_field_exists:
        item_fields.append("custom_glass_type")
    if _item_has_field("custom_product_code"):
        item_fields.append("custom_product_code")
    if _item_has_field("custom_print_uom"):
        item_fields.append("custom_print_uom")
    if storage_category == "Aluminium":
        if _item_has_field("custom_aluminium_rate_per_kg"):
            item_fields.append("custom_aluminium_rate_per_kg")
        if _item_has_field("custom_aluminium_weight_per_length"):
            item_fields.append("custom_aluminium_weight_per_length")
    items = frappe.get_all("Item", filters=filters, fields=item_fields)

    # Exclude service items from the glass catalog views.
    if storage_category == "Glass":
        service_keywords = ["Polishing", "Drilling", "Sandblasting", "Hole", "Notching", "Notch"]
        items = [i for i in items if not any(k in (i.item_name or "") for k in service_keywords)]
        for item in items:
            item.custom_glass_type = _infer_glass_type(item.item_code, item.item_name, item.get("custom_glass_type"))
        if category in GLASS_CATEGORY_TO_TYPE and not glass_type_field_exists:
            expected_glass_type = GLASS_CATEGORY_TO_TYPE[category]
            items = [item for item in items if item.custom_glass_type == expected_glass_type]
    elif storage_category == "Ceiling":
        deduped_items = {}
        for item in items:
            label = (item.item_name or item.item_code or "").strip()
            existing = deduped_items.get(label)
            if not existing:
                deduped_items[label] = item
                continue

            existing_score = 1 if existing.name == existing.item_name else 0
            current_score = 1 if item.name == item.item_name else 0
            if current_score > existing_score:
                deduped_items[label] = item
        items = list(deduped_items.values())
    
    paged = page not in (None, "")
    page_no = max(frappe.utils.cint(page) or 1, 1) if paged else 1
    page_size = min(max(frappe.utils.cint(page_length) or MANAGE_ITEMS_PAGE_LENGTH, 1), 100)
    total_count = len(items)
    if paged:
        needle = (search or "").strip().lower()
        if needle:
            items = [
                i for i in items
                if needle in (i.item_name or "").lower()
                or needle in (i.item_code or "").lower()
                or needle in (i.get("custom_product_code") or "").lower()
            ]
        items.sort(key=lambda i: _natural_sort_key(i.item_code))
        total_count = len(items)
        items = items[(page_no - 1) * page_size:page_no * page_size]

    # Fetch Item Prices for these items
    item_codes = [i.name for i in items]
    if not item_codes:
        return _items_page_result([], page_no, page_size, total_count) if paged else []
        
    prices = frappe.get_all("Item Price",
        filters={"item_code": ("in", item_codes), "price_list": ("in", ["Retail", "Wholesale", "Special"])},
        fields=["item_code", "price_list", "price_list_rate", "name"]
    )
    
    # Map prices to items
    price_map = {}
    for p in prices:
        if p.item_code not in price_map:
            price_map[p.item_code] = {}
        price_map[p.item_code][p.price_list] = {
            "rate": p.price_list_rate,
            "docname": p.name
        }
        
    for item in items:
        item.retail_rate = price_map.get(item.name, {}).get("Retail", {}).get("rate", item.standard_rate or 0)
        item.wholesale_rate = price_map.get(item.name, {}).get("Wholesale", {}).get("rate", 0)
        item.special_rate = price_map.get(item.name, {}).get("Special", {}).get("rate", 0)
        if storage_category == "Aluminium":
            item.aluminium_rate_per_kg = flt(getattr(item, "custom_aluminium_rate_per_kg", 0) or 0)
            item.aluminium_weight_per_length = flt(getattr(item, "custom_aluminium_weight_per_length", 0) or 0)
        
        # If it's a Ceiling item, fetch its Ceiling Configuration
        if category == "Ceiling":
            config = frappe.get_all("Ceiling Configuration", 
                filters={"parent_item": item.name},
                fields=["item_1", "ratio_1", "item_2", "ratio_2", "item_3", "ratio_3", "item_4", "ratio_4"],
                limit=1
            )
            if config:
                item.ceiling_config = config[0]
            else:
                item.ceiling_config = {
                    "item_1": "", "ratio_1": 2.5,
                    "item_2": "", "ratio_2": 2.5,
                    "item_3": "", "ratio_3": 3.0,
                    "item_4": "", "ratio_4": 0.36
                }
        
    return _items_page_result(items, page_no, page_size, total_count) if paged else items


PRICE_LIST_VIEWER_ROLES = ["System Manager", "Sales Admin", "Sales User"]
PRICE_LIST_CATEGORIES = [
    "Aluminium", "Ordinary Glass", "Laminated Glass", "Ready Laminated Glass",
    "Toughened Glass", "Fittings", "Ceiling", "Rubber", "Silicone", SERVICES_CATEGORY,
]


def _price_list_service_rows():
    """Glass service rates as the Quotation Builder charges them: one rate per type, VAT
    inclusive, from Glass Pricing Settings (Manage Items -> Global Glass Service Rates)."""
    rates = get_glass_service_rates()
    uoms = {code: GLASS_SERVICE_ITEM_DEFS[code]["uom"] for code in SERVICE_ITEM_CODES}
    rows = []
    for item_code, rate_key, label in (
        (POLISHING_SERVICE_ITEM_CODE, "polish", "Glass Polishing ({})"),
        (HOLE_SERVICE_ITEM_CODE, "hole", "Glass Hole Drilling ({})"),
        (NOTCH_SERVICE_ITEM_CODE, "notch", "Glass Notching ({})"),
    ):
        for service_type, rate in rates[rate_key].items():
            rows.append({
                "item_code": item_code,
                "item_name": label.format(service_type),
                "uom": uoms[item_code],
                "retail": flt(rate),
            })
    rows.append({
        "item_code": SANDBLAST_SERVICE_ITEM_CODE,
        "item_name": "Glass Sandblasting",
        "uom": uoms[SANDBLAST_SERVICE_ITEM_CODE],
        "retail": flt(rates["sandblast"]),
    })
    return rows


@frappe.whitelist()
def get_price_list(category):
    """Read-only price list for the dashboard's Price List modal.

    The sales team may look prices up but not maintain them, and Manage Items mixes
    both, so this hands back only name, code, UOM and the three price lists -- no
    ceiling configuration, no edit data. Reuses get_items_with_prices so the filters
    (disabled items, glass service lines, ceiling de-duplication) cannot drift from
    what Manage Items shows.
    """
    frappe.only_for(PRICE_LIST_VIEWER_ROLES)
    if category not in PRICE_LIST_CATEGORIES:
        frappe.throw(frappe._("Unknown item category: {0}").format(category))

    if category == SERVICES_CATEGORY:
        return _price_list_service_rows()

    rows = []
    for item in get_items_with_prices(category):
        rows.append({
            "item_code": item.get("item_code"),
            "item_name": item.get("item_name"),
            "product_code": item.get("custom_product_code") or "",
            "uom": item.get("stock_uom"),
            "retail": flt(item.get("retail_rate")),
            "wholesale": flt(item.get("wholesale_rate")),
            "special": flt(item.get("special_rate")),
            "rate_per_kg": flt(item.get("aluminium_rate_per_kg")),
        })
    _attach_price_list_stock(rows, category)
    return rows


PRICE_LIST_STOCK_WAREHOUSE = "Stores - CA"


def _attach_price_list_stock(rows, category):
    """Stock balance per price-list row, read the way the Stock Ledger page reads it (Bin balance
    in the stores warehouse). Ordinary glass is held in sheets, so it gets the sheet balance only
    (get_glass_stock_ledger); laminated and toughened glass are made to order and carry no sheet
    counts, so they fall back to their square-foot balance like every other item."""
    codes = [r["item_code"] for r in rows if r.get("item_code")]
    if not codes:
        return
    bins = {
        b.item_code: b.actual_qty
        for b in frappe.get_all(
            "Bin",
            filters={"item_code": ["in", codes], "warehouse": PRICE_LIST_STOCK_WAREHOUSE},
            fields=["item_code", "actual_qty"],
        )
    }
    by_sheets = category == "Ordinary Glass"
    for r in rows:
        code = r.get("item_code")
        if not code:
            continue
        if by_sheets:
            sheets = get_glass_stock_ledger(code, PRICE_LIST_STOCK_WAREHOUSE, summary_only=True)["final_sheet_balance"]
            r["stock_sheets"] = sheets
        else:
            r["stock_qty"] = flt(bins.get(code, 0))


def _stock_balances_as_of(item_codes, as_of):
    """{item_code: qty in PRICE_LIST_STOCK_WAREHOUSE after the last ledger entry on or before as_of}."""
    if not item_codes:
        return {}
    rows = frappe.db.sql(
        """
        SELECT item_code, qty_after_transaction FROM (
            SELECT item_code, qty_after_transaction,
                   ROW_NUMBER() OVER (PARTITION BY item_code
                                      ORDER BY posting_date DESC, posting_time DESC, creation DESC) AS rn
            FROM `tabStock Ledger Entry`
            WHERE is_cancelled = 0 AND warehouse = %(warehouse)s
              AND posting_date <= %(as_of)s AND item_code IN %(codes)s
        ) latest WHERE rn = 1
        """,
        {"warehouse": PRICE_LIST_STOCK_WAREHOUSE, "as_of": as_of, "codes": tuple(item_codes)},
    )
    return {code: flt(qty) for code, qty in rows}


@frappe.whitelist(methods=["GET"])
def download_price_list_stock_pdf(as_of=None):
    """Stock summary PDF for the dashboard's Price List modal: every item of every price-list
    category (services carry no stock) with its balance in the stores warehouse, grouped by
    category. Ordinary glass lists every sheet size it holds; everything else shows its balance
    in its stock UOM. Same data and role check as get_price_list."""
    import html as html_lib

    from frappe.utils.pdf import get_pdf

    frappe.only_for(PRICE_LIST_VIEWER_ROLES)
    today = frappe.utils.nowdate()
    as_of = str(frappe.utils.getdate(as_of)) if as_of else today
    if as_of > today:
        frappe.throw("The stock date cannot be in the future.")
    esc = lambda v: html_lib.escape(str(v if v is not None else ""))
    neg = lambda n: ' class="neg"' if n < 0 else ""

    sections = []
    for category in PRICE_LIST_CATEGORIES:
        if category == SERVICES_CATEGORY:
            continue
        rows = sorted(
            get_price_list(category),
            key=lambda r: [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", r.get("item_code") or "")],
        )
        if not rows:
            continue
        # get_price_list reports today's balance; for an earlier date rebuild it from the ledger.
        past = as_of < today
        codes = [r["item_code"] for r in rows if r.get("item_code")]
        balances = _stock_balances_as_of(codes, as_of) if past else {
            b.item_code: flt(b.actual_qty)
            for b in frappe.get_all(
                "Bin", filters={"item_code": ["in", codes], "warehouse": PRICE_LIST_STOCK_WAREHOUSE},
                fields=["item_code", "actual_qty"],
            )
        }
        for r in rows:
            if "stock_sheets" in r:
                if past:
                    r["stock_sheets"] = get_glass_stock_ledger(
                        r["item_code"], PRICE_LIST_STOCK_WAREHOUSE, to_date=as_of, summary_only=True
                    )["final_sheet_balance"]
            else:
                r["stock_qty"] = flt(balances.get(r["item_code"], 0))
        sft_by_item = balances if category == "Ordinary Glass" else {}

        body = []
        for r in rows:
            if "stock_sheets" in r:
                sizes = r["stock_sheets"] or {}
                cell = "".join(
                    f"<div{neg(n)}>{esc(size)}: <b>{flt(n):g}</b> sheets</div>" for size, n in sizes.items()
                ) or '<span class="muted">0 sheets</span>'
                total = f"{sft_by_item.get(r['item_code'], 0):,.2f} SFT"
                body.append(
                    f"<tr><td>{esc(r['item_code'])}</td><td>{esc(r['item_name'])}</td>"
                    f"<td>{cell}</td><td class=\"n\">{esc(total)}</td></tr>"
                )
            else:
                qty = flt(r.get("stock_qty"))
                body.append(
                    f"<tr><td>{esc(r['item_code'])}</td><td>{esc(r['item_name'])}</td>"
                    f"<td{neg(qty)}>{qty:,.2f} {esc(r.get('uom') or '')}</td></tr>"
                )
        extra_head = "<th>Total</th>" if category == "Ordinary Glass" else ""
        sections.append(
            f"<h3>{esc(category)}</h3><table><thead><tr><th style='width:14%'>Code</th>"
            f"<th style='width:36%'>Item</th><th>Stock</th>{extra_head}</tr></thead>"
            f"<tbody>{''.join(body)}</tbody></table>"
        )

    html = f"""<html><head><meta charset="utf-8"><style>
        * {{ font-size: 11px; }}
        body {{ font-family: Arial, sans-serif; color:#111; }}
        h2 {{ margin:0 0 2px; font-size:15px; }} .meta {{ color:#555; margin-bottom:6px; }}
        h3 {{ margin:16px 0 4px; font-size:13px; }}
        table {{ width:100%; border-collapse:collapse; }}
        th {{ background:#f1f5f9; text-align:left; padding:4px 6px; border:1px solid #cbd5e1; text-transform:uppercase; font-size:10px; }}
        td {{ padding:3px 6px; border:1px solid #e2e8f0; vertical-align:top; }}
        td.n {{ text-align:right; white-space:nowrap; }} .neg {{ color:#b91c1c; }} .muted {{ color:#777; }}
        tr {{ page-break-inside:avoid; }}
    </style></head><body>
        <h2>Stock Summary</h2>
        <div class="meta">Warehouse: {esc(PRICE_LIST_STOCK_WAREHOUSE)} &nbsp;|&nbsp; As at {esc(frappe.utils.getdate(as_of).strftime("%d %b %Y"))}{"" if as_of < today else " (current)"}</div>
        {''.join(sections)}
    </body></html>"""

    frappe.local.response.filename = f"Stock-Summary-{as_of}.pdf"
    frappe.local.response.filecontent = get_pdf(html, options={"page-size": "A4"})
    frappe.local.response.type = "pdf"


@frappe.whitelist()
def get_ceiling_board_item_codes():
    return CEILING_BOARD_ITEM_CODES


@frappe.whitelist()
def is_cash_customer(customer=None, invoice=None):
    """For print templates (which can't read the Customer directly): is this a cash customer by
    billing type — the same rule that picks the cash invoice series (sales_invoice_handler).

    Given an invoice made from a Job Card, the Job Card's payment mode decides instead — the same
    rule that lists it on the Invoices or Cash Sales page — so a cash sale already invoiced when its
    customer was converted (Convert to Invoice Customer) still prints as a Cash Sale."""
    if invoice and frappe.db.exists("Sales Invoice", invoice):
        payment_mode = sales_invoice_job_card_payment_mode(frappe.db.get_value(
            "Sales Invoice", invoice, ["custom_source_job_card", "custom_source_quotation"], as_dict=True
        ))
        if payment_mode:
            return payment_mode == "Cash Customer"
    return bool(customer) and customer in _cash_customer_names([customer])


def sales_invoice_job_card_payment_mode(invoice):
    """Payment mode of the Job Card a Sales Invoice (doc or dict) was made from, or None. It decides
    whether the invoice is a cash sale — its series, its page and its print — so a converted
    customer's invoiced cash sales stay cash sales while their newer work bills as invoices."""
    job_card = invoice.get("custom_source_job_card") or (
        invoice.get("custom_source_quotation") and _resolve_job_card_for_quotation(invoice.get("custom_source_quotation"))
    )
    return job_card and frappe.db.get_value("CAW Job Card", job_card, "payment_mode") or None


@frappe.whitelist()
def get_aluminium_colors():
    _ensure_aluminium_color_doctype()
    return frappe.get_all(
        "Aluminium Color",
        fields=["color_name"],
        order_by="color_name asc",
        pluck="color_name",
    )


# Rows that store an Aluminium Color, checked before a colour is deleted.
ALUMINIUM_COLOR_LINKS = (
    ("Quotation Item", "Quotation"),
    ("Sales Order Item", "Sales Order"),
    ("Sales Invoice Item", "Sales Invoice"),
)


@frappe.whitelist()
def save_aluminium_colors(colors):
    """Manage Items' Aluminium Colors dialog. Each entry is {"original": <name it had when the
    dialog opened, or "" for a new row>, "color_name": <name now>} (a plain string is a new row).

    Only what changed is applied. This used to delete every colour and re-insert the list with
    force=1, so editing a name ("9005 BLACK MATT" -> "RAL 9005 BLACK MATT") deleted the old
    colour while quotations still linked to it, and invoicing them then failed with "Could not
    find Row #1: Color". Now an edited name is renamed — rename_doc carries every quotation,
    sales order and invoice row along — and a colour still in use can't be deleted."""
    frappe.only_for(["System Manager", "Sales User"])
    _ensure_aluminium_color_doctype()

    entries = json.loads(colors) if isinstance(colors, str) else (colors or [])
    wanted = []
    seen = set()
    for entry in entries:
        if isinstance(entry, dict):
            original = str(entry.get("original") or "").strip()
            color_name = str(entry.get("color_name") or "").strip()
        else:
            original, color_name = "", str(entry or "").strip()
        if not color_name:
            if original:
                wanted.append(("", original, True))  # blanked out: treat as removed
            continue
        if color_name.lower() in seen:
            frappe.throw(f"{frappe.bold(color_name)} appears more than once. Each color should only appear once.")
        seen.add(color_name.lower())
        wanted.append((color_name, original, False))

    existing = set(frappe.get_all("Aluminium Color", pluck="name"))
    existing_by_lower = {name.lower(): name for name in existing}
    # A row without an original (a new row, or a plain name from a page loaded before this
    # change) whose name already exists keeps that colour rather than re-creating it.
    wanted = [
        (name, original or (existing_by_lower.get(name.lower(), "") if not removed else ""), removed)
        for name, original, removed in wanted
    ]
    kept = {original for name, original, removed in wanted if original and not removed}
    removed = [name for name in existing if name not in kept]

    in_use = {}
    for name in removed:
        for child, parent in ALUMINIUM_COLOR_LINKS:
            parents = frappe.get_all(
                child, filters={"custom_aluminium_color": name, "parenttype": parent},
                pluck="parent", distinct=True, limit_page_length=3,
            )
            if parents:
                in_use.setdefault(name, []).extend(parents)
    if in_use:
        detail = "<br>".join(
            f"{frappe.bold(name)} — used on {', '.join(docs[:3])}{' and more' if len(docs) > 3 else ''}"
            for name, docs in in_use.items()
        )
        frappe.throw(
            "These colors are still used and can't be removed. Rename them instead, or leave them in the list:<br>" + detail,
            title="Color in use",
        )

    for name in removed:
        frappe.delete_doc("Aluminium Color", name, ignore_permissions=True)

    for color_name, original, is_removed in wanted:
        if is_removed:
            continue
        if original and original in existing:
            if original != color_name:
                if original.lower() != color_name.lower() and frappe.db.exists("Aluminium Color", color_name):
                    frappe.throw(f"{frappe.bold(color_name)} already exists.")
                frappe.rename_doc("Aluminium Color", original, color_name, force=True)
                frappe.db.set_value("Aluminium Color", color_name, "color_name", color_name, update_modified=False)
        elif not frappe.db.exists("Aluminium Color", color_name):
            frappe.get_doc({"doctype": "Aluminium Color", "color_name": color_name}).insert(ignore_permissions=True)

    frappe.db.commit()
    return [color_name for color_name, original, is_removed in wanted if not is_removed]


def _copy_aluminium_color_between_rows(source_rows, target_rows):
    if not source_rows or not target_rows:
        return

    source_rows = [row for row in source_rows if not getattr(row, "custom_auto_generated", 0)]
    target_rows = [row for row in target_rows if not getattr(row, "custom_auto_generated", 0)]
    if any(getattr(row, "custom_aluminium_color", None) for row in source_rows):
        _ensure_aluminium_color_storage()

    source_by_name = {
        row.name: row for row in source_rows
        if getattr(row, "name", None)
    }

    fallback_index = 0
    for target_row in target_rows:
        source_row = None
        prev_detail = getattr(target_row, "prevdoc_detail_docname", None)
        if prev_detail and prev_detail in source_by_name:
            source_row = source_by_name[prev_detail]
        elif fallback_index < len(source_rows):
            source_row = source_rows[fallback_index]
            fallback_index += 1

        if source_row and hasattr(target_row, "custom_aluminium_color"):
            target_row.custom_aluminium_color = getattr(source_row, "custom_aluminium_color", None)

def _save_item_price(item_code, price_list, rate):
    if rate is None:
        return

    _ensure_price_list_exists(price_list)

    price_name = frappe.db.get_value("Item Price", {
        "item_code": item_code,
        "price_list": price_list
    }, "name")

    if price_name:
        frappe.db.set_value("Item Price", price_name, "price_list_rate", rate)
    else:
        ip = frappe.new_doc("Item Price")
        ip.item_code = item_code
        ip.price_list = price_list
        ip.price_list_rate = rate
        ip.save(ignore_permissions=True)

@frappe.whitelist()
def reprice_aluminium_items(price_factor=None):
    """Re-derive every Aluminium item's prices from its own rate/kg and weight/length
    using the global ratio.

    Only the ratio is shared; each item keeps its own inputs. Normal Price does not
    depend on the ratio, so in practice this moves Mill Finished and Special."""
    factor = flt(price_factor) if price_factor else _get_aluminium_price_factor()
    if factor <= 0:
        frappe.throw("Aluminium price ratio must be greater than zero.")

    if not (
        _item_has_field("custom_aluminium_rate_per_kg")
        and _item_has_field("custom_aluminium_weight_per_length")
    ):
        return {"repriced": 0, "skipped": 0, "price_factor": factor}

    items = frappe.get_all(
        "Item",
        filters={"item_group": "Aluminium"},
        fields=["name", "custom_aluminium_rate_per_kg", "custom_aluminium_weight_per_length"],
    )

    repriced = 0
    skipped = []
    for item in items:
        rate_per_kg = flt(item.custom_aluminium_rate_per_kg)
        weight_per_length = flt(item.custom_aluminium_weight_per_length)
        # Legacy items priced by hand carry no rate/weight; recomputing would zero them.
        if rate_per_kg <= 0 or weight_per_length <= 0:
            skipped.append(item.name)
            continue

        prices = _get_aluminium_price_components(rate_per_kg, weight_per_length, factor)
        _save_item_price(item.name, "Retail", prices["normal_price"])
        _save_item_price(item.name, "Wholesale", prices["mill_finished_price"])
        _save_item_price(item.name, "Special", prices["special_price"])
        frappe.db.set_value("Item", item.name, "standard_rate", prices["normal_price"])
        repriced += 1

    return {"repriced": repriced, "skipped": skipped, "price_factor": factor}


def _set_item_print_uom(item, data):
    """Print-only unit shown on quotation / invoice print formats. Pricing and stock keep using
    stock_uom. Left alone when the payload omits it (e.g. spreadsheet imports)."""
    if "print_uom" in data and _item_has_field("custom_print_uom"):
        item.custom_print_uom = (data.get("print_uom") or "").strip()


@frappe.whitelist()
def save_custom_item(data):
    """
    Creates or updates an Item and its associated Item Prices (Retail/Wholesale).
    Payload expects: is_new, category, item_code, item_name, retail_rate, wholesale_rate
    """
    frappe.only_for(ITEM_ADMIN_ROLES)
    data = json.loads(data) if isinstance(data, str) else data
    
    item_code = (data.get("item_code") or "").strip()
    original_item_code = (data.get("original_item_code") or item_code).strip()
    category = data.get("category")
    storage_category = _get_storage_category(category)
    is_new = data.get("is_new")
    aluminium_rate_per_kg = flt(data.get("aluminium_rate_per_kg", 0))
    aluminium_weight_per_length = flt(data.get("aluminium_weight_per_length", 0))
    aluminium_price_factor = flt(data.get("aluminium_price_factor", 0))
    retail_rate = data.get("retail_rate", 0)
    wholesale_rate = data.get("wholesale_rate", 0)
    special_rate = data.get("special_rate", 0)
    item_name = (data.get("item_name") or item_code).strip()
    glass_type = _get_glass_type_for_category(category, data.get("glass_type"))
    aluminium_type = _normalize_aluminium_type(
        data.get("aluminium_type"),
        data.get("existing_aluminium_type"),
    ) if storage_category == "Aluminium" else None
    product_code = _get_product_code(category, glass_type=glass_type, aluminium_type=aluminium_type, item_name=item_name)

    if not item_code:
        frappe.throw("Item Code is required.")
    if not item_name:
        frappe.throw("Item Name is required.")
    if storage_category == "Aluminium" and (aluminium_rate_per_kg < 0 or aluminium_weight_per_length < 0):
        frappe.throw("Aluminium rate/kg and weight/length cannot be negative.")
    if storage_category == "Aluminium" and aluminium_price_factor < 0:
        frappe.throw("Aluminium price ratio cannot be negative.")

    if storage_category == "Glass":
        _ensure_glass_type_storage()
        _ensure_product_code_storage()
        _ensure_glass_type_options()
    elif storage_category == "Aluminium":
        _ensure_product_code_storage()
        _ensure_aluminium_pricing_storage()
        # The ratio is a global setting: changing it here re-prices the whole
        # Aluminium catalog, each item off its own rate/kg and weight/length.
        if aluminium_price_factor > 0 and aluminium_price_factor != _get_aluminium_price_factor():
            save_aluminium_price_factor(aluminium_price_factor)
            summary = reprice_aluminium_items(aluminium_price_factor)
            message = f"Ratio changed to {aluminium_price_factor}. Re-priced <b>{summary['repriced']}</b> Aluminium item(s)."
            if summary["skipped"]:
                skipped_list = ", ".join(frappe.utils.escape_html(name) for name in summary["skipped"])
                message += (
                    f"<br>Left unchanged (no rate/kg or weight/length on record): {skipped_list}."
                )
            frappe.msgprint(message, title="Aluminium Re-priced", indicator="blue")
        aluminium_prices = _get_aluminium_price_components(
            aluminium_rate_per_kg, aluminium_weight_per_length, aluminium_price_factor
        )
        retail_rate = aluminium_prices["normal_price"]
        wholesale_rate = aluminium_prices["mill_finished_price"]
        special_rate = aluminium_prices["special_price"]
    elif category == "Ceiling":
        _ensure_product_code_storage()
        _ensure_ceiling_configuration_storage()
    
    # Determine UOM based on category
    uom = _get_category_uom(category)

    _ensure_item_group_exists(storage_category)
    _ensure_uom_exists(uom)
        
    if is_new:
        if frappe.db.exists("Item", item_code):
            frappe.throw(f"Item Code {item_code} already exists.")
            
        item = frappe.get_doc({
            "doctype": "Item",
            "item_code": item_code,
            "item_name": item_name,
            "item_group": storage_category,
            "stock_uom": uom,
            "is_stock_item": 1,
            "standard_rate": retail_rate,
        })
        if _item_has_field("custom_glass_type"):
            item.custom_glass_type = glass_type if storage_category == "Glass" else None
        if _item_has_field("custom_aluminium_type"):
            item.custom_aluminium_type = aluminium_type if storage_category == "Aluminium" else None
        if _item_has_field("custom_aluminium_rate_per_kg"):
            item.custom_aluminium_rate_per_kg = aluminium_rate_per_kg if storage_category == "Aluminium" else 0
        if _item_has_field("custom_aluminium_weight_per_length"):
            item.custom_aluminium_weight_per_length = aluminium_weight_per_length if storage_category == "Aluminium" else 0
        if _item_has_field("custom_product_code"):
            item.custom_product_code = product_code
        _set_item_print_uom(item, data)
        _ensure_item_has_default_uom(item, uom)
        item.insert(ignore_permissions=True)
    else:
        if item_code != original_item_code:
            if frappe.db.exists("Item", item_code):
                frappe.throw(f"Item Code {item_code} already exists.")
            rename_doc("Item", original_item_code, item_code, force=True, ignore_permissions=True)

        item = frappe.get_doc("Item", item_code)
        item.item_code = item_code
        item.item_name = item_name
        item.item_group = storage_category
        # Owners Good is the customer's own aluminium — never stocked (see OWNERS_GOOD_ITEM_CODE).
        item.is_stock_item = 0 if item_code == OWNERS_GOOD_ITEM_CODE else 1
        item.standard_rate = retail_rate
        if _item_has_field("custom_glass_type"):
            item.custom_glass_type = glass_type if storage_category == "Glass" else None
        if _item_has_field("custom_aluminium_type"):
            item.custom_aluminium_type = aluminium_type if storage_category == "Aluminium" else None
        if _item_has_field("custom_aluminium_rate_per_kg"):
            item.custom_aluminium_rate_per_kg = aluminium_rate_per_kg if storage_category == "Aluminium" else 0
        if _item_has_field("custom_aluminium_weight_per_length"):
            item.custom_aluminium_weight_per_length = aluminium_weight_per_length if storage_category == "Aluminium" else 0
        if _item_has_field("custom_product_code"):
            item.custom_product_code = product_code
        _set_item_print_uom(item, data)
        # Existing items keep their current stock UOM; changing it is blocked
        # by ERPNext once transactions exist, and this page never intends to
        # change UOM — only prices.
        _ensure_item_has_default_uom(item, item.stock_uom)
        item.save(ignore_permissions=True)
        
    # Save Item Prices
    _save_item_price(item_code, "Retail", retail_rate)
    _save_item_price(item_code, "Wholesale", wholesale_rate)
    _save_item_price(item_code, "Special", special_rate)

    # Save Ceiling Configuration if applicable
    if category == "Ceiling" and "ceiling_config" in data:
        cfg = data["ceiling_config"]
        cfg_name = _get_single_config_docname("Ceiling Configuration", item_code, original_item_code)
        if cfg_name:
            doc = frappe.get_doc("Ceiling Configuration", cfg_name)
            doc.parent_item = item_code
            doc.item_1 = cfg.get("item_1")
            doc.ratio_1 = cfg.get("ratio_1", 2.5)
            doc.item_2 = cfg.get("item_2")
            doc.ratio_2 = cfg.get("ratio_2", 2.5)
            doc.item_3 = cfg.get("item_3")
            doc.ratio_3 = cfg.get("ratio_3", 3.0)
            doc.item_4 = cfg.get("item_4")
            doc.ratio_4 = cfg.get("ratio_4", 0.36)
            doc.save(ignore_permissions=True)
        else:
            doc = frappe.get_doc({
                "doctype": "Ceiling Configuration",
                "parent_item": item_code,
                "item_1": cfg.get("item_1"), "ratio_1": cfg.get("ratio_1", 2.5),
                "item_2": cfg.get("item_2"), "ratio_2": cfg.get("ratio_2", 2.5),
                "item_3": cfg.get("item_3"), "ratio_3": cfg.get("ratio_3", 3.0),
                "item_4": cfg.get("item_4"), "ratio_4": cfg.get("ratio_4", 0.36)
            })
            doc.insert(ignore_permissions=True)
    
    return item.name


@frappe.whitelist(methods=["GET"])
def download_glass_builder_template():
    headers = [[
        "numbering",
        "width",
        "height",
        "pcs",
        "w+",
        "h+",
        "holes",
        "notches",
        "sandblast",
        "polish_width_side",
        "polish_height_side",
        "details",
    ]]
    sample = [[
        1,
        600,
        900,
        1,
        0,
        0,
        2,
        0,
        0.5,
        2,
        2,
        "",
    ], [
        2,
        1200,
        900,
        2,
        0.25,
        0.25,
        1,
        1,
        1,
        2,
        1,
        "Office partition",
    ]]
    return _stream_xlsx_file("glass_builder_template", headers + sample)


@frappe.whitelist()
def export_glass_items_from_builder(items):
    items = json.loads(items) if isinstance(items, str) else (items or [])
    rows = [[
        "numbering",
        "width",
        "height",
        "pcs",
        "w+",
        "h+",
        "holes",
        "notches",
        "sandblast",
        "polish_width_side",
        "polish_height_side",
        "details",
    ]]

    for idx, item in enumerate(items):
        if item.get("category") != "Glass":
            continue
        rows.append([
            idx + 1,
            item.get("width_mm", 0),
            item.get("height_mm", 0),
            item.get("qty", 0),
            item.get("width_allowance", 0),
            item.get("height_allowance", 0),
            item.get("holes", 0),
            item.get("notches", 0),
            1 if item.get("sandblast_type") == "Full" else 0.5 if item.get("sandblast_type") == "Half" else 0,
            item.get("polish_width_sides", 0),
            item.get("polish_height_sides", 0),
            item.get("description", ""),
        ])

    return _stream_xlsx_file("glass_builder_export", rows)


@frappe.whitelist()
def export_quotation_builder_items(data):
    data = json.loads(data) if isinstance(data, str) else (data or [])
    return _stream_xlsx_file("Quotation_Export", data)


@frappe.whitelist(methods=["GET"])
def download_items_template(category=None):
    """Upload template for a Manage Items tab.

    Aluminium prices are derived (rate_per_kg * weight_per_length) so it needs its
    own column set; every other category shares the three-price-list shape. The
    file is named after the stored item group, so all four glass tabs hand back the
    same glass_items_template.
    """
    frappe.only_for(ITEM_ADMIN_ROLES)
    storage_category = _get_storage_category(category) if category else "Aluminium"

    if storage_category == "Aluminium":
        rows = [[
            "item_name",
            "code",
            "rate_per_kg",
            "weight_per_length",
        ], [
            "Sample Aluminium Item",
            f"{ALUMINIUM_PRODUCT_CODE}.1",
            870,
            3.6,
        ]]
    else:
        sample_code = _get_product_code(category, item_name="Sample")
        rows = [[
            "description",
            "code",
            "wholesale_rate",
            "retail_rate",
            "special_rate",
        ], [
            f"Sample {storage_category} Item",
            f"{sample_code}.1" if sample_code else "",
            0,
            0,
            0,
        ]]

    filename = frappe.scrub(f"{storage_category}_items_template") or "items_template"
    return _stream_xlsx_file(filename, rows)


@frappe.whitelist(methods=["GET"])
def export_aluminium_items():
    frappe.only_for(ITEM_ADMIN_ROLES)
    _ensure_aluminium_pricing_storage()

    fields = ["item_name", "item_code"]
    if _item_has_field("custom_aluminium_rate_per_kg"):
        fields.append("custom_aluminium_rate_per_kg")
    if _item_has_field("custom_aluminium_weight_per_length"):
        fields.append("custom_aluminium_weight_per_length")

    items = frappe.get_all(
        "Item",
        filters={"item_group": "Aluminium", "disabled": 0},
        fields=fields,
        order_by="item_code asc",
    )

    rows = [[
        "item_name",
        "code",
        "rate_per_kg",
        "weight_per_length",
    ]]
    for item in items:
        rows.append([
            item.item_name or "",
            item.item_code or "",
            flt(getattr(item, "custom_aluminium_rate_per_kg", 0) or 0),
            flt(getattr(item, "custom_aluminium_weight_per_length", 0) or 0),
        ])

    return _stream_xlsx_file("aluminium_items_export", rows)


@frappe.whitelist(methods=["GET"])
def export_glass_items(category):
    frappe.only_for(ITEM_ADMIN_ROLES)
    storage_category = _get_storage_category(category)
    if storage_category != "Glass":
        frappe.throw("Glass export is only available for glass categories.")

    glass_type_field_exists = _item_has_field("custom_glass_type")
    item_fields = ["item_code", "item_name", "standard_rate"]
    if glass_type_field_exists:
        item_fields.append("custom_glass_type")

    items = frappe.get_all(
        "Item",
        filters={"item_group": "Glass", "disabled": 0},
        fields=item_fields,
        order_by="item_code asc",
    )

    expected_glass_type = _get_glass_type_for_category(category)
    filtered_items = []
    for item in items:
        resolved_glass_type = _infer_glass_type(item.item_code, item.item_name, item.get("custom_glass_type"))
        if resolved_glass_type != expected_glass_type or _is_glass_service_item(item.item_name):
            continue
        filtered_items.append(item)

    item_codes = [item.item_code for item in filtered_items]
    price_map = {}
    if item_codes:
        prices = frappe.get_all(
            "Item Price",
            filters={
                "item_code": ("in", item_codes),
                "price_list": ("in", ["Retail", "Wholesale", "Special"]),
                "selling": 1,
            },
            fields=["item_code", "price_list", "price_list_rate"],
        )
        for price in prices:
            price_map.setdefault(price.item_code, {})[price.price_list] = flt(price.price_list_rate or 0)

    rows = [[
        "description",
        "code",
        "wholesale_rate",
        "retail_rate",
        "special_rate",
    ]]
    for item in filtered_items:
        rows.append([
            item.item_name or "",
            item.item_code or "",
            price_map.get(item.item_code, {}).get("Wholesale", 0),
            price_map.get(item.item_code, {}).get("Retail", flt(item.standard_rate or 0)),
            price_map.get(item.item_code, {}).get("Special", 0),
        ])

    filename = frappe.scrub(f"{category}_items_export") or "glass_items_export"
    return _stream_xlsx_file(filename, rows)


@frappe.whitelist(methods=["GET"])
def export_standard_items(category):
    frappe.only_for(ITEM_ADMIN_ROLES)
    storage_category = _get_storage_category(category)
    if storage_category in ("Aluminium", "Glass"):
        frappe.throw("This export is only available for non-glass, non-aluminium categories.")

    item_fields = ["item_code", "item_name", "standard_rate"]
    items = frappe.get_all(
        "Item",
        filters={"item_group": storage_category, "disabled": 0},
        fields=item_fields,
        order_by="item_code asc",
    )

    item_codes = [item.item_code for item in items]
    price_map = {}
    if item_codes:
        prices = frappe.get_all(
            "Item Price",
            filters={
                "item_code": ("in", item_codes),
                "price_list": ("in", ["Retail", "Wholesale", "Special"]),
                "selling": 1,
            },
            fields=["item_code", "price_list", "price_list_rate"],
        )
        for price in prices:
            price_map.setdefault(price.item_code, {})[price.price_list] = flt(price.price_list_rate or 0)

    rows = [[
        "description",
        "code",
        "wholesale_rate",
        "retail_rate",
        "special_rate",
    ]]
    for item in items:
        rows.append([
            item.item_name or "",
            item.item_code or "",
            price_map.get(item.item_code, {}).get("Wholesale", 0),
            price_map.get(item.item_code, {}).get("Retail", flt(item.standard_rate or 0)),
            price_map.get(item.item_code, {}).get("Special", 0),
        ])

    filename = frappe.scrub(f"{category}_items_export") or "items_export"
    return _stream_xlsx_file(filename, rows)


def _normalize_glass_dimension_uom(dimension_uom=None):
    return "inches" if (dimension_uom or "").strip().lower() == "inches" else "mm"


def _dimension_to_mm(value, dimension_uom=None):
    value = frappe.utils.flt(value or 0)
    return value * 25.4 if _normalize_glass_dimension_uom(dimension_uom) == "inches" else value


def _mm_to_dimension_display(value_mm, dimension_uom=None):
    """Render a stored mm dimension back in whatever unit it was entered in, with
    the unit suffixed so a print/export can't be misread as the other unit."""
    value_mm = frappe.utils.flt(value_mm or 0)
    if not value_mm:
        return "-"
    if _normalize_glass_dimension_uom(dimension_uom) == "inches":
        return f'{frappe.utils.flt(value_mm / 25.4, 2)}"'
    return f"{frappe.utils.flt(value_mm, 0):.0f}mm"


@frappe.whitelist()
def import_glass_items_to_builder(file_url, glass_type=None, item_code=None, price_list=None, dimension_uom=None):
    if not file_url:
        frappe.throw("Please attach an Excel file.")

    file_doc = frappe.get_doc("File", {"file_url": file_url})
    extension = (file_doc.file_name or file_url).rsplit(".", 1)[-1].lower()
    if extension not in ("xlsx", "xls"):
        frappe.throw("Please upload an .xlsx or .xls file.")

    from frappe.utils.xlsxutils import read_xls_file_from_attached_file, read_xlsx_file_from_attached_file
    from crystal_alluminium_works.pricing_engine import calculate_dimensions

    rows = (
        read_xlsx_file_from_attached_file(file_url=file_url)
        if extension == "xlsx"
        else read_xls_file_from_attached_file(file_doc.get_content())
    )
    rows = [row for row in (rows or []) if not _is_empty_import_row(row)]
    if len(rows) < 2:
        frappe.throw("The uploaded file must include a header row and at least one item row.")

    glass_type = (glass_type or "").strip()
    item_code = (item_code or "").strip()
    price_list = (price_list or "").strip()
    dimension_uom = _normalize_glass_dimension_uom(dimension_uom)
    if glass_type not in GLASS_TYPE_OPTIONS:
        frappe.throw("Please select a valid glass category.")
    if not item_code:
        frappe.throw("Please select the glass item to import.")
    if price_list not in PRICE_TYPE_TO_PRICE_LIST.values():
        frappe.throw("Please select a valid selling price.")

    headers = [_normalize_builder_sheet_header(cell) for cell in rows[0]]
    aliases = {
        "numbering": "numbering",
        "width": "width",
        "height": "height",
        "w+": "width_allowance",
        "h+": "height_allowance",
        "width_allowance": "width_allowance",
        "height_allowance": "height_allowance",
        "pcs": "pcs",
        "holes": "holes",
        "notches": "notches",
        "sandblast": "sandblast",
        "sand_blast": "sandblast",
        "polish_width_side": "polish_width_side",
        "polish_height_side": "polish_height_side",
        "details": "details",
        "description": "details",
    }
    normalized_headers = {aliases.get(header, header): idx for idx, header in enumerate(headers)}
    required_headers = {"width", "height", "pcs", "holes", "notches", "polish_width_side", "polish_height_side", "numbering"}
    missing_headers = required_headers - set(normalized_headers)
    if missing_headers:
        frappe.throw(f"Missing required column(s): {', '.join(sorted(missing_headers))}")

    product_code = GLASS_TYPE_TO_PRODUCT_CODE.get(glass_type)
    if not product_code:
        frappe.throw("Could not resolve the selected glass category to a product code.")

    item_doc = _get_builder_item_by_item_code(item_code, product_code, ["Glass"])
    item_glass_type = item_doc.custom_glass_type or "Ordinary"
    if item_glass_type != glass_type:
        frappe.throw("The selected glass item does not match the chosen glass category.")

    imported_items = []
    for row_number, row in enumerate(rows[1:], start=2):
        width_value = frappe.utils.flt(_get_import_cell(row, normalized_headers["width"]) or 0)
        height_value = frappe.utils.flt(_get_import_cell(row, normalized_headers["height"]) or 0)
        width_mm = _dimension_to_mm(width_value, dimension_uom)
        height_mm = _dimension_to_mm(height_value, dimension_uom)
        width_allowance = frappe.utils.flt(_get_import_cell(row, normalized_headers.get("width_allowance", -1)) or 0)
        height_allowance = frappe.utils.flt(_get_import_cell(row, normalized_headers.get("height_allowance", -1)) or 0)
        qty = frappe.utils.cint(_get_import_cell(row, normalized_headers["pcs"]) or 0)
        holes = frappe.utils.cint(_get_import_cell(row, normalized_headers["holes"]) or 0)
        notches = frappe.utils.cint(_get_import_cell(row, normalized_headers["notches"]) or 0)
        sandblast_value = frappe.utils.flt(_get_import_cell(row, normalized_headers.get("sandblast", -1)) or 0)
        polish_width_sides = frappe.utils.cint(_get_import_cell(row, normalized_headers["polish_width_side"]) or 0)
        polish_height_sides = frappe.utils.cint(_get_import_cell(row, normalized_headers["polish_height_side"]) or 0)
        numbering = _clean_import_text(_get_import_cell(row, normalized_headers["numbering"]))
        details = _clean_import_text(_get_import_cell(row, normalized_headers.get("details", -1)))

        sandblast_map = {
            0.0: "None",
            0.5: "Half",
            1.0: "Full",
        }
        sandblast_type = sandblast_map.get(round(sandblast_value, 2))

        if polish_width_sides not in (0, 1, 2) or polish_height_sides not in (0, 1, 2):
            frappe.throw(f"Row {row_number}: polish side values can only be 0, 1, or 2.")
        if holes < 0 or notches < 0:
            frappe.throw(f"Row {row_number}: holes and notches cannot be negative.")
        if width_allowance < 0 or height_allowance < 0:
            frappe.throw(f"Row {row_number}: W+ and H+ cannot be negative.")
        if sandblast_type is None:
            frappe.throw(f"Row {row_number}: sandblast must be 0, 0.5, 1, or empty.")
        if width_mm <= 0 or height_mm <= 0 or qty <= 0:
            frappe.throw(f"Row {row_number}: glass rows require width, height, and Pcs greater than zero.")

        dim = calculate_dimensions(width_mm, height_mm, glass_type=item_glass_type, item_code=item_doc.item_code)
        total = calculate_glass_total(
            item_code=item_doc.item_code,
            price_list=price_list,
            qty=qty,
            sale_mode="Resized",
            width_mm=width_mm,
            height_mm=height_mm,
            polish_width_sides=polish_width_sides,
            polish_height_sides=polish_height_sides,
            holes=holes,
            notches=notches,
            sandblast_type=sandblast_type,
            width_allowance=width_allowance,
            height_allowance=height_allowance,
            polish_type=DEFAULT_GLASS_POLISH_TYPE,
            hole_type=DEFAULT_GLASS_HOLE_TYPE,
            notch_type=DEFAULT_GLASS_NOTCH_TYPE,
        )

        imported_items.append({
            "id": frappe.generate_hash(length=8),
            "category": "Glass",
            "item_code": item_doc.item_code,
            "item_name": item_doc.item_name,
            "uom": item_doc.stock_uom or "Square Foot",
            "description": details,
            "numbering": numbering,
            "product_code": product_code,
            "price_list": price_list,
            "qty": qty,
            "rate": total.get("base_rate", 0),
            "amount": total.get("total", 0),
            "dimension_uom": dimension_uom,
            "sale_mode": "Resized",
            "width_mm": width_mm,
            "height_mm": height_mm,
            "width_allowance": width_allowance,
            "height_allowance": height_allowance,
            "base_width_ft": total.get("base_width_ft", dim.get("width_ft", 0)),
            "base_height_ft": total.get("base_height_ft", dim.get("height_ft", 0)),
            "width_ft": total.get("width_ft", dim.get("width_ft", 0)),
            "height_ft": total.get("height_ft", dim.get("height_ft", 0)),
            "area_sqft": total.get("area_sqft", dim.get("area_sqft", 0)),
            "perimeter_rft": total.get("perimeter_rft", dim.get("perimeter_rft", 0)),
            "polishing": 1 if polish_width_sides or polish_height_sides else 0,
            "polish_width_sides": polish_width_sides,
            "polish_height_sides": polish_height_sides,
            "polish_type": DEFAULT_GLASS_POLISH_TYPE,
            "holes": holes,
            "hole_type": DEFAULT_GLASS_HOLE_TYPE,
            "notches": notches,
            "notch_type": DEFAULT_GLASS_NOTCH_TYPE,
            "sandblast_type": sandblast_type,
            "glass_type": item_glass_type,
            "glass_breakdown": total.get("breakdown", []),
        })

    return {"items": imported_items}


@frappe.whitelist()
def get_dimension_intervals(interval_set=None):
    interval_set = interval_set or STANDARD_GLASS_INTERVAL_SET
    fields = ["name", "min_mm", "max_mm", "equivalent_ft", "equivalent_inches", "interval_set"]

    if _dimension_range_has_field("equivalent_inches_min"):
        fields.append("equivalent_inches_min")
    if _dimension_range_has_field("equivalent_inches_max"):
        fields.append("equivalent_inches_max")

    intervals = frappe.get_all("Dimension Range", 
        filters={"interval_set": interval_set},
        fields=fields,
        order_by="min_mm asc"
    )
    return intervals

@frappe.whitelist()
def save_dimension_intervals(intervals, interval_set=None):
    frappe.only_for(ITEM_ADMIN_ROLES)
    intervals = json.loads(intervals) if isinstance(intervals, str) else intervals
    interval_set = interval_set or STANDARD_GLASS_INTERVAL_SET
    has_inches_min = _dimension_range_has_field("equivalent_inches_min")
    has_inches_max = _dimension_range_has_field("equivalent_inches_max")
    
    # Clear existing only for the selected set
    existing = frappe.get_all("Dimension Range", filters={"interval_set": interval_set}, pluck="name")
    for name in existing:
        frappe.delete_doc("Dimension Range", name, ignore_permissions=True)
        
    # Insert new
    for i in intervals:
        doc_data = {
            "doctype": "Dimension Range",
            "min_mm": float(i.get("min_mm", 0)),
            "max_mm": float(i.get("max_mm", 0)),
            "equivalent_ft": float(i.get("equivalent_ft", 0)),
            "equivalent_inches": float(i.get("equivalent_inches_max") or i.get("equivalent_inches") or 0),
            "interval_set": interval_set,
        }

        if has_inches_min:
            doc_data["equivalent_inches_min"] = float(i.get("equivalent_inches_min", 0))
        if has_inches_max:
            doc_data["equivalent_inches_max"] = float(i.get("equivalent_inches_max") or i.get("equivalent_inches") or 0)

        doc = frappe.get_doc(doc_data)
        doc.insert(ignore_permissions=True)
        
    return True


@frappe.whitelist()
def get_glass_sheet_configs(glass_type=None, include_cutoff=1):
    """The glass sheet sizes. `include_cutoff` keeps the 1 x 1 Cutoffs placeholder, which only
    JC Operations (and the size manager) should offer — every other dropdown passes 0. Server
    callers keep the default: their sft lookups must still resolve a recorded 1 x 1 row."""
    if not frappe.utils.cint(include_cutoff):
        return [
            row for row in get_glass_sheet_configs(glass_type)
            if str(row.get("size") or "").replace(" ", "").lower() != CUTOFF_SHEET_SIZE.replace(" ", "")
        ]
    _ensure_glass_sheet_config_storage()
    shared_glass_type = _get_shared_glass_sheet_type()
    _ensure_fixed_glass_sheet_size(shared_glass_type)
    rows = frappe.get_all(
        "Glass Sheet Config",
        filters={"glass_type": shared_glass_type},
        fields=["size", "sft"],
        order_by="creation asc",
    )
    if rows:
        return rows

    return frappe.get_all(
        "Glass Sheet Config",
        filters={"glass_type": ("!=", shared_glass_type)},
        fields=["size", "sft"],
        order_by="creation asc",
    )


@frappe.whitelist()
def save_glass_sheet_configs(rows, glass_type=None):
    frappe.only_for(ITEM_ADMIN_ROLES)
    _ensure_glass_sheet_config_storage()
    shared_glass_type = _get_shared_glass_sheet_type()
    rows = json.loads(rows) if isinstance(rows, str) else (rows or [])

    existing = frappe.get_all("Glass Sheet Config", pluck="name")
    for name in existing:
        frappe.delete_doc("Glass Sheet Config", name, ignore_permissions=True, force=1)

    for row in rows:
        size = str((row or {}).get("size") or "").strip()
        sft = flt((row or {}).get("sft") or 0)
        if not size or sft <= 0 or size == FIXED_GLASS_SHEET_SIZE:
            continue

        frappe.get_doc({
            "doctype": "Glass Sheet Config",
            "glass_type": shared_glass_type,
            "size": size,
            "sft": sft,
        }).insert(ignore_permissions=True)

    _ensure_fixed_glass_sheet_size(shared_glass_type)

    frappe.db.commit()
    return True

@frappe.whitelist()
def import_category_items(file_url, category):
    """
    Import items from an Excel file for a specific category.
    Expected headers for Aluminium: item_name, code, rate_per_kg, weight_per_length
    Expected headers for other categories: description, code, wholesale_rate, retail_rate, special_rate
    Legacy optional column for Aluminium: aluminium_type (ignored)
    """
    frappe.only_for(ITEM_ADMIN_ROLES)
    if not file_url:
        frappe.throw("Please attach an Excel file.")

    file_doc = frappe.get_doc("File", {"file_url": file_url})
    extension = (file_doc.file_name or file_url).rsplit(".", 1)[-1].lower()

    if extension not in ("xlsx", "xls"):
        frappe.throw("Please upload an .xlsx or .xls file.")

    from frappe.utils.xlsxutils import (
        read_xls_file_from_attached_file,
        read_xlsx_file_from_attached_file,
    )

    if extension == "xlsx":
        rows = read_xlsx_file_from_attached_file(file_url=file_url)
    else:
        rows = read_xls_file_from_attached_file(file_doc.get_content())

    rows = rows or []
    rows = [row for row in rows if not _is_empty_import_row(row)]
    if len(rows) < 2:
        frappe.throw("The uploaded file must include a header row and at least one item row.")

    headers = [_normalize_import_header(cell) for cell in rows[0]]
    is_aluminium = _get_storage_category(category) == "Aluminium"
    required_headers = (
        {"item_name", "code", "rate_per_kg", "weight_per_length"}
        if is_aluminium else
        {"description", "code", "wholesale_rate", "retail_rate", "special_rate"}
    )

    missing_headers = required_headers - set(headers)
    if missing_headers:
        frappe.throw(f"Missing required column(s): {', '.join(sorted(missing_headers))}")

    column_index = {header: headers.index(header) for header in required_headers}
    created = 0
    updated = 0
    skipped = 0
    errors = []

    for row_number, row in enumerate(rows[1:], start=2):
        item_name = _clean_import_text(
            _get_import_cell(row, column_index["item_name" if is_aluminium else "description"])
        )
        code = _clean_import_text(_get_import_cell(row, column_index["code"]))
        if not item_name or not code:
            skipped += 1
            errors.append(f"Row {row_number}: item name and code are required.")
            continue

        exists = frappe.db.exists("Item", code)
        if exists:
            existing_group = frappe.db.get_value("Item", code, "item_group")
            storage_category = _get_storage_category(category)
            if existing_group != storage_category:
                skipped += 1
                errors.append(
                    f"Row {row_number}: code {code} already exists in item group {existing_group}."
                )
                continue
        payload = {
            "is_new": not exists,
            "category": category,
            "item_code": code,
            "original_item_code": code,
            "item_name": item_name,
        }

        if is_aluminium:
            rate_per_kg = frappe.utils.flt(_get_import_cell(row, column_index["rate_per_kg"]) or 0)
            weight_per_length = frappe.utils.flt(_get_import_cell(row, column_index["weight_per_length"]) or 0)

            if rate_per_kg < 0 or weight_per_length < 0:
                skipped += 1
                errors.append(f"Row {row_number}: rate_per_kg and weight_per_length cannot be negative.")
                continue

            payload["aluminium_rate_per_kg"] = rate_per_kg
            payload["aluminium_weight_per_length"] = weight_per_length
        else:
            wholesale_rate = frappe.utils.flt(_get_import_cell(row, column_index["wholesale_rate"]) or 0)
            retail_rate = frappe.utils.flt(_get_import_cell(row, column_index["retail_rate"]) or 0)
            special_rate = frappe.utils.flt(_get_import_cell(row, column_index["special_rate"]) or 0)

            if wholesale_rate < 0 or retail_rate < 0 or special_rate < 0:
                skipped += 1
                errors.append(f"Row {row_number}: rates cannot be negative.")
                continue

            payload["retail_rate"] = retail_rate
            payload["wholesale_rate"] = wholesale_rate
            payload["special_rate"] = special_rate

        save_custom_item(payload)

        if exists:
            updated += 1
        else:
            created += 1

    frappe.db.commit()

    return {
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
    }

@frappe.whitelist()
def delete_items(item_codes):
	frappe.only_for(ITEM_ADMIN_ROLES)
	import json
	if isinstance(item_codes, str):
		item_codes = json.loads(item_codes)
	deleted = 0
	service_item_codes = set(GLASS_SERVICE_ITEM_DEFS)
	for item_code in item_codes:
		if item_code in service_item_codes:
			continue
		if frappe.db.exists("Item", item_code):
			frappe.delete_doc("Item", item_code)
			deleted += 1
	return deleted

@frappe.whitelist()
def get_all_glass_items():
    items = frappe.get_all(
        "Item",
        filters={"item_group": "Glass", "custom_glass_type": ["!=", "Laminated"]},
        fields=["name", "item_code", "item_name", "stock_uom", "custom_glass_type"],
    )
    service_keywords = ["Polishing", "Drilling", "Sandblasting", "Hole", "Notching", "Notch"]
    return [i for i in items if not any(k in (i.item_name or "") for k in service_keywords)]


def _build_payments_page_filters(payment_method, from_date, to_date, correction_view=None):
    """Shared standard (AND) filters for the Payments page's own filter bar — used by
    get_payments_page, get_payments_page_totals, and the xlsx/PDF report downloads so all
    four agree on exactly the same result set.

    `correction_view` decides how the two halves of a correction are treated (see
    correct_payment — the superseded original is kept on file, flagged is_corrected):

      "all"         — both halves listed; the list view's default, so a correction is
                      visible as an audit trail rather than silently hidden.
      "active"      — superseded originals excluded. FORCED for the totals pills and both
                      report downloads: a corrected 10,000 plus its 8,000 replacement would
                      otherwise read as 18,000 banked.
      "corrections" — only replacement rows.
      "corrected"   — only superseded originals."""
    filters = {}
    if payment_method:
        filters["payment_method"] = payment_method
    if from_date and to_date:
        filters["date"] = ["between", [from_date, to_date]]
    elif from_date:
        filters["date"] = [">=", from_date]
    elif to_date:
        filters["date"] = ["<=", to_date]

    if correction_view == "active":
        filters["is_corrected"] = 0
    elif correction_view == "corrections":
        filters["corrects_payment"] = ["is", "set"]
    elif correction_view == "corrected":
        filters["is_corrected"] = 1
    return filters


def _cash_payment_names(rows):
    """Which of these Payments rows are cash-sale money: those paying for a Job Card on cash terms
    (its own job_card link or its allocation rows), otherwise — a deposit not on any Job Card —
    those of a cash customer. By the Job Card first so a customer converted to invoice terms keeps
    the money for their invoiced cash sales counted as cash. Names returned as str."""
    if not rows:
        return set()
    names = [str(row["name"]) for row in rows]
    cards_by_payment = {}
    for row in rows:
        if row.get("job_card"):
            cards_by_payment.setdefault(str(row["name"]), set()).add(row["job_card"])
    for alloc in frappe.get_all(
        "Payment Job Card Allocation",
        filters={"parenttype": "Payments", "parent": ["in", names]},
        fields=["parent", "job_card"],
    ):
        if alloc.job_card:
            cards_by_payment.setdefault(str(alloc.parent), set()).add(alloc.job_card)
    all_cards = {card for cards in cards_by_payment.values() for card in cards}
    modes = dict(frappe.get_all(
        "CAW Job Card", filters={"name": ["in", list(all_cards) or [""]]}, fields=["name", "payment_mode"], as_list=True,
    ))
    cash_customers = _cash_customer_names({row.get("customer") for row in rows})
    cash = set()
    for row in rows:
        card_modes = {modes.get(card) for card in cards_by_payment.get(str(row["name"]), ())} - {None}
        if card_modes:
            if "Cash Customer" in card_modes:
                cash.add(str(row["name"]))
        elif row.get("customer") in cash_customers:
            cash.add(str(row["name"]))
    return cash


def _build_payments_page_or_filters(search):
    """Shared search (OR) filters for the Payments page's Search box. Returns (or_filters,
    cleaned search text) — or_filters is None when search is blank.

    A Cash sale's Payments.customer is always the one shared "Cash Customer" placeholder — the
    walk-in's real name (the page's own Name column) lives on the Quotation instead
    (custom_customer_name), so a plain LIKE on Payments.customer alone would only ever find
    literal "Cash Customer" and never the walk-in by name. Matching quotations by that name too
    is what makes the search actually search what the Name column shows."""
    search = (search or "").strip()
    if not search:
        return None, search

    like = f"%{search}%"
    or_filters = [
        ["Payments", "customer", "like", like],
        ["Payments", "job_card", "like", like],
        ["Payments", "quotation", "like", like],
        ["Payments", "payment_method", "like", like],
        ["Payments", "deposit_to", "like", like],
        ["Payments", "reference", "like", like],
    ]

    matching_quotations = frappe.get_all(
        "Quotation",
        filters={"custom_customer_name": ["like", like]},
        pluck="name",
    )
    if matching_quotations:
        or_filters.append(["Payments", "quotation", "in", matching_quotations])

    return or_filters, search


def _attach_payment_correction_context(rows):
    """Annotate Payments page rows with the other half of any correction they're part of, plus
    a cheap client-side gate for the Correct button.

    The counterparts are fetched in ONE batched query rather than per row — a corrected row and
    its replacement usually both appear on the same page, and an N+1 here would be 30 extra
    queries per page load for a purely cosmetic badge.

    `correction_window_open` is only the cheap half of the gate (age + shape). The real
    eligibility — releases, JC Operations stock entries, invoices, closed periods — is far too
    expensive to evaluate for 30 rows, so it runs on click via
    get_payment_correction_eligibility, the same way the Job Card cancel flow consults its own
    eligibility at the moment of action."""
    counterpart_ids = set()
    for row in rows:
        for fieldname in ("corrects_payment", "corrected_by_payment"):
            if row.get(fieldname):
                counterpart_ids.add(str(row[fieldname]))

    counterparts = {}
    if counterpart_ids:
        for other in frappe.get_all(
            "Payments",
            filters={"name": ["in", list(counterpart_ids)]},
            fields=["name", "amount", "payment_method", "deposit_to", "date",
                    "correction_reason", "corrected_on", "corrected_by"],
        ):
            counterparts[str(other.name)] = other

    now = frappe.utils.now_datetime()
    # Same exemption get_payment_correction_eligibility grants: without it the Correct button
    # vanished after the window for System Managers too, so the break-glass path was unreachable
    # and old payments got fixed by amending Payment Entries in the desk instead.
    is_system_manager = "System Manager" in frappe.get_roles()
    for row in rows:
        counterpart_id = row.get("corrects_payment") or row.get("corrected_by_payment")
        row["correction_counterpart"] = counterparts.get(str(counterpart_id)) if counterpart_id else None

        # Measured on `creation`, never on `date`: `date` is the user-entered posting date, is
        # not correctable, and could be backdated arbitrarily — it says nothing about when the
        # row was actually keyed in.
        age_hours = frappe.utils.time_diff_in_hours(now, frappe.utils.get_datetime(row["creation"]))
        row["correction_window_open"] = is_system_manager or age_hours <= PAYMENT_CORRECTION_WINDOW_HOURS


@frappe.whitelist()
def get_payments_page(search=None, payment_method=None, from_date=None, to_date=None, page=1, page_length=30, correction_view=None):
    page = max(int(page or 1), 1)
    page_length = min(max(int(page_length or 30), 1), 100)
    start = (page - 1) * page_length

    # Default "all": both halves of a correction stay listed, badged in the UI. That visibility
    # IS the correction log — hiding the superseded original would defeat the point.
    filters = _build_payments_page_filters(payment_method, from_date, to_date, correction_view or "all")
    or_filters, search = _build_payments_page_or_filters(search)

    rows = frappe.get_list(
        "Payments",
        filters=filters,
        or_filters=or_filters,
        fields=[
            "name", "customer", "customer_phone", "amount", "date", "payment_method", "deposit_to",
            "reference", "job_card", "quotation", "payment_type",
            # Correction state — drives the struck-through/badged rendering and the cheap
            # client-side gate on the Correct button (see correction_window_open below).
            "creation", "payment_entry", "is_corrected", "is_voided", "corrected_by_payment", "corrected_on",
            "corrected_by", "corrects_payment", "correction_reason",
        ],
        order_by="creation desc",
        start=start,
        page_length=page_length,
    )

    # C.Type + Name mirror the Quotations page: Cash payments all share the same
    # "Cash Customer" record (no per-walk-in identity on Payments itself), so the
    # walk-in's actual name - if this payment is linked back to a Quotation - comes
    # from that Quotation's custom_customer_name instead.
    customer_ids = {row["customer"] for row in rows if row.get("customer")}
    customer_names = {}
    customer_phones = {}
    if customer_ids:
        for c in frappe.get_all(
            "Customer",
            filters={"name": ["in", list(customer_ids)]},
            fields=["name", "customer_name", "mobile_no"],
        ):
            customer_names[c.name] = c.customer_name
            customer_phones[c.name] = c.mobile_no

    # A payment recorded through Create/Edit Job Card (the common case for a Cash
    # Customer — record_customer_payment is called with job_card, no quotation) has no
    # Quotation link of its own to resolve the walk-in's name/phone from; the Job
    # Card's own customer_name is the real captured name there instead (see Job Card
    # Detail / Sales Invoice Manager, which already prefer it the same way). Its
    # phone_number field, though, is often blank even when its own linked Quotation
    # does have one on custom_customer_phone (captured in Quotation Builder's cash-mode
    # step) — so fetch each job card's `quotation` link too and fall through to that.
    # Job Cards a payment funds: its own job_card link plus its allocation rows (an Invoice
    # Customer payment split across several cards may carry only the allocations).
    allocated_job_cards = {}
    if rows:
        for alloc in frappe.get_all(
            "Payment Job Card Allocation",
            filters={"parenttype": "Payments", "parent": ["in", [str(row["name"]) for row in rows]]},
            fields=["parent", "job_card"],
        ):
            if alloc.job_card:
                allocated_job_cards.setdefault(str(alloc.parent), set()).add(alloc.job_card)

    job_card_ids = {row["job_card"] for row in rows if row.get("job_card")}
    job_card_ids |= {name for cards in allocated_job_cards.values() for name in cards}
    job_cards_by_name = {}
    if job_card_ids:
        for jc in frappe.get_all(
            "CAW Job Card",
            filters={"name": ["in", list(job_card_ids)]},
            fields=["name", "customer_name", "phone_number", "quotation", "creation"],
        ):
            job_cards_by_name[jc.name] = jc

    # An advance is money taken before the Job Card it pays for existed: still unapplied (no
    # Job Card at all) or recorded before one it was later drawn onto. Shown in the Method
    # column like Payment History does, e.g. "Paybill (advance)". Refunds never are.
    for row in rows:
        cards = set(allocated_job_cards.get(str(row["name"]), set()))
        if row.get("job_card"):
            cards.add(row["job_card"])
        card_creations = [job_cards_by_name[c].creation for c in cards if c in job_cards_by_name]
        row["is_advance"] = row.get("payment_type") != "Refund" and (
            not cards or any(row.get("creation") and row["creation"] < created for created in card_creations)
        )

    quotation_ids = {row["quotation"] for row in rows if row.get("quotation")}
    quotation_ids |= {jc.quotation for jc in job_cards_by_name.values() if jc.quotation}
    quotation_walkin_names = {}
    quotation_walkin_phones = {}
    if quotation_ids:
        for q in frappe.get_all(
            "Quotation",
            filters={"name": ["in", list(quotation_ids)]},
            fields=["name", "custom_customer_name", "custom_customer_phone"],
        ):
            if q.custom_customer_name:
                quotation_walkin_names[q.name] = q.custom_customer_name
            if q.custom_customer_phone:
                quotation_walkin_phones[q.name] = q.custom_customer_phone

    job_card_walkin_names = {}
    job_card_walkin_phones = {}
    for jc in job_cards_by_name.values():
        if jc.customer_name and jc.customer_name != SHARED_CASH_CUSTOMER_NAME:
            job_card_walkin_names[jc.name] = jc.customer_name
        job_card_walkin_phones[jc.name] = jc.phone_number or quotation_walkin_phones.get(jc.quotation)

    cash_payments = _cash_payment_names(rows)
    for row in rows:
        is_cash = str(row["name"]) in cash_payments
        row["customer_type"] = "Cash" if is_cash else "Invoice"
        if is_cash:
            row["display_name"] = (
                quotation_walkin_names.get(row.get("quotation"))
                or job_card_walkin_names.get(row.get("job_card"))
                or (customer_names.get(row.get("customer")) if row.get("customer") != SHARED_CASH_CUSTOMER_NAME else None)
                or SHARED_CASH_CUSTOMER_NAME
            )
            # The Payments row's own customer_phone (captured directly for the Create
            # Payment / Record Deposit dialog) is the most specific source — falls back
            # to the Job Card / Quotation only for payments recorded before that field
            # existed, or via Create/Edit Job Card, which doesn't pass it through.
            row["display_phone"] = (
                row.get("customer_phone")
                or job_card_walkin_phones.get(row.get("job_card"))
                or quotation_walkin_phones.get(row.get("quotation"))
                or customer_phones.get(row.get("customer"))
                or ""
            )
        else:
            row["display_name"] = customer_names.get(row.get("customer")) or row.get("customer")
            row["display_phone"] = customer_phones.get(row.get("customer")) or ""

    _attach_payment_correction_context(rows)

    count_result = frappe.get_all(
        "Payments",
        filters=filters,
        or_filters=or_filters,
        fields=[{"COUNT": "name", "as": "total_count"}],
    )
    total_count = (count_result[0].total_count if count_result else 0) or 0

    return {
        "rows": rows,
        "page": page,
        "page_length": page_length,
        "total_count": total_count,
        "has_next": start + len(rows) < total_count,
    }


@frappe.whitelist()
def get_payments_page_totals(search=None, payment_method=None, from_date=None, to_date=None):
    """Per-Method totals (plus a grand total) for whatever the Payments page's filters
    currently match — mirrors get_payments_page's own filter logic, but ignores paging so the
    numbers reflect the whole filtered set, not just the page currently on screen.

    Always "active": superseded originals are excluded no matter what the list view is showing,
    or a corrected 10,000 plus its 8,000 replacement would total 18,000 banked."""
    filters = _build_payments_page_filters(payment_method, from_date, to_date, "active")
    or_filters, search = _build_payments_page_or_filters(search)

    rows = frappe.get_list(
        "Payments",
        filters=filters,
        or_filters=or_filters,
        fields=["payment_method", "amount"],
        limit_page_length=0,
    )

    totals_by_method = {}
    grand_total = 0
    for row in rows:
        method = row.payment_method or "Unspecified"
        amount = flt(row.amount)
        totals_by_method[method] = totals_by_method.get(method, 0) + amount
        grand_total += amount

    by_method = [
        {"payment_method": method, "total": _round_job_card_amount(total)}
        for method, total in sorted(totals_by_method.items(), key=lambda kv: -kv[1])
    ]
    return {"by_method": by_method, "total": _round_job_card_amount(grand_total)}


# ── Payments page: Account Movements tab ───────────────────────────────────────────────────
# A live reflection of the accounts behind the payment methods (Cash, Paybill, bank ...). For
# each account the period's "captured" money comes only from the Payments recorded in sales;
# every other posting to the account (journals, payment entries made outside sales, transfers,
# expenses ...) is listed as not captured. The two are reconciled against the ledger so a gap
# between a Payments row and what actually posted is visible rather than silent.

ACCOUNT_MOVEMENTS_ROLES = ["System Manager", "Accounts Manager", "Accounts User"]
ACCOUNT_MOVEMENTS_ROW_LIMIT = 500


def _account_movement_accounts():
    """{account: [modes of payment using it]} for enabled modes of payment with an account."""
    company = _get_default_stock_company()
    rows = frappe.db.sql(
        """
        SELECT mopa.default_account AS account, mop.name AS mode
        FROM `tabMode of Payment` mop
        JOIN `tabMode of Payment Account` mopa ON mopa.parent = mop.name
        WHERE mop.enabled = 1 AND IFNULL(mopa.default_account, '') != '' AND mopa.company = %(company)s
        ORDER BY mop.name
        """,
        {"company": company},
        as_dict=True,
    )
    accounts = {}
    for row in rows:
        accounts.setdefault(row.account, []).append(row.mode)
    return accounts


@frappe.whitelist()
def get_paybill_balance():
    """What is actually in the Paybill account right now, for the top of the Payments page.

    The Payments page's own method totals only add up what sales recorded coming in; money that
    later left the account (transfers to the bank, withdrawals, expenses) is invisible there. This
    reads the account's ledger balance, which has both. Only the balance is returned — Sales
    Users have no access to the ledger itself — and only for the Phone-type (Paybill) accounts."""
    frappe.only_for(["System Manager", "Accounts Manager", "Accounts User", "Sales User"])
    company = _get_default_stock_company()
    accounts = frappe.db.sql_list(
        """
        SELECT DISTINCT mopa.default_account
        FROM `tabMode of Payment` mop
        JOIN `tabMode of Payment Account` mopa ON mopa.parent = mop.name
        WHERE mop.enabled = 1 AND mop.type = 'Phone' AND mopa.company = %(company)s
          AND IFNULL(mopa.default_account, '') != ''
        """,
        {"company": company},
    )
    if not accounts:
        return {"accounts": [], "balance": 0.0, "as_of": frappe.utils.now_datetime().strftime("%Y-%m-%d %H:%M:%S")}

    balance = flt(frappe.db.sql(
        """
        SELECT SUM(debit - credit) FROM `tabGL Entry`
        WHERE is_cancelled = 0 AND account IN %(accounts)s AND posting_date <= %(today)s
        """,
        {"accounts": accounts, "today": frappe.utils.today()},
    )[0][0])
    return {
        "accounts": accounts,
        "balance": _round_job_card_amount(balance),
        "as_of": frappe.utils.now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
    }


@frappe.whitelist()
def get_payments_account_movements(from_date=None, to_date=None):
    frappe.only_for(ACCOUNT_MOVEMENTS_ROLES)
    from_date = frappe.utils.getdate(from_date or frappe.utils.today())
    to_date = frappe.utils.getdate(to_date or from_date)
    if to_date < from_date:
        frappe.throw("To Date cannot be before From Date.")

    accounts = _account_movement_accounts()
    if not accounts:
        return {"accounts": [], "entries": [], "totals": {}, "truncated": False}
    names = list(accounts)

    # Every Payment Entry a Payments row points at (superseded and voided ones are cancelled,
    # so they carry no live ledger entries anyway): these are the captured postings.
    captured_entries = {
        pe for pe in frappe.get_all("Payments", filters={"payment_entry": ["is", "set"]}, pluck="payment_entry") if pe
    }

    def _balances(operator, day):
        return {
            r.account: flt(r.balance)
            for r in frappe.db.sql(
                f"""
                SELECT account, SUM(debit - credit) AS balance
                FROM `tabGL Entry`
                WHERE is_cancelled = 0 AND account IN %(accounts)s AND posting_date {operator} %(day)s
                GROUP BY account
                """,
                {"accounts": names, "day": day},
                as_dict=True,
            )
        }

    opening = _balances("<", from_date)
    closing = _balances("<=", to_date)

    # Captured in sales: the Payments records themselves, the only source of these amounts.
    captured = {}
    for row in frappe.db.sql(
        """
        SELECT deposit_to AS account, payment_type, SUM(amount) AS total
        FROM `tabPayments`
        WHERE deposit_to IN %(accounts)s AND date BETWEEN %(from_date)s AND %(to_date)s
          AND IFNULL(is_voided, 0) = 0 AND IFNULL(is_corrected, 0) = 0
        GROUP BY deposit_to, payment_type
        """,
        {"accounts": names, "from_date": from_date, "to_date": to_date},
        as_dict=True,
    ):
        slot = captured.setdefault(row.account, {"in": 0.0, "out": 0.0})
        slot["out" if row.payment_type == "Refund" else "in"] += flt(row.total)

    # What the ledger posted for those captured payment entries, to reconcile against Payments.
    captured_gl = {}
    uncaptured = {}
    entries = []
    gl_rows = frappe.db.sql(
        """
        SELECT name, account, posting_date, voucher_type, voucher_no, party, remarks, against, debit, credit
        FROM `tabGL Entry`
        WHERE is_cancelled = 0 AND account IN %(accounts)s AND posting_date BETWEEN %(from_date)s AND %(to_date)s
        ORDER BY posting_date DESC, creation DESC
        """,
        {"accounts": names, "from_date": from_date, "to_date": to_date},
        as_dict=True,
    )
    for row in gl_rows:
        is_captured = row.voucher_type == "Payment Entry" and row.voucher_no in captured_entries
        bucket = captured_gl if is_captured else uncaptured
        slot = bucket.setdefault(row.account, {"in": 0.0, "out": 0.0})
        slot["in"] += flt(row.debit)
        slot["out"] += flt(row.credit)
        if not is_captured:
            entries.append({
                "account": row.account,
                "posting_date": str(row.posting_date),
                "voucher_type": row.voucher_type,
                "voucher_no": row.voucher_no,
                "party": row.party or "",
                "remarks": (row.remarks or row.against or "")[:200],
                "in": flt(row.debit),
                "out": flt(row.credit),
            })

    out_accounts = []
    totals = {"uncaptured_in": 0.0, "uncaptured_out": 0.0, "captured_in": 0.0, "captured_out": 0.0}
    for account in names:
        cap = captured.get(account, {"in": 0.0, "out": 0.0})
        gl_cap = captured_gl.get(account, {"in": 0.0, "out": 0.0})
        unc = uncaptured.get(account, {"in": 0.0, "out": 0.0})
        row = {
            "account": account,
            "modes": accounts[account],
            "opening": _round_job_card_amount(opening.get(account, 0)),
            "captured_in": _round_job_card_amount(cap["in"]),
            "captured_out": _round_job_card_amount(cap["out"]),
            "uncaptured_in": _round_job_card_amount(unc["in"]),
            "uncaptured_out": _round_job_card_amount(unc["out"]),
            "closing": _round_job_card_amount(closing.get(account, 0)),
            # Payments recorded in sales that the ledger does not show (no payment entry yet, a
            # different amount, or a posting date outside the period): positive = ledger is short.
            "captured_gap": _round_job_card_amount((cap["in"] - cap["out"]) - (gl_cap["in"] - gl_cap["out"])),
        }
        out_accounts.append(row)
        for key in ("uncaptured_in", "uncaptured_out", "captured_in", "captured_out"):
            totals[key] += row[key]

    return {
        "accounts": out_accounts,
        "entries": entries[:ACCOUNT_MOVEMENTS_ROW_LIMIT],
        "truncated": len(entries) > ACCOUNT_MOVEMENTS_ROW_LIMIT,
        "entry_count": len(entries),
        "totals": {k: _round_job_card_amount(v) for k, v in totals.items()},
        "from_date": str(from_date),
        "to_date": str(to_date),
    }


def _get_payments_report_data(search, payment_method, from_date, to_date):
    """Rows + per-method totals for the Payments page's current filters — the shared data
    behind both the xlsx (download_payments_report) and PDF (download_payments_report_pdf)
    downloads, and the same filter logic as get_payments_page / get_payments_page_totals.

    Always "active", for the same reason get_payments_page_totals is: a downloaded report is a
    statement of money actually taken, so a superseded original must not appear in it."""
    filters = _build_payments_page_filters(payment_method, from_date, to_date, "active")
    or_filters, search = _build_payments_page_or_filters(search)

    rows = frappe.get_list(
        "Payments",
        filters=filters,
        or_filters=or_filters,
        fields=["name", "customer", "amount", "date", "payment_method", "deposit_to", "reference", "job_card", "quotation", "payment_type"],
        order_by="creation desc",
        limit_page_length=0,
    )

    # Same Name/Customer resolution as get_payments_page, so the report reads exactly like the
    # page it was downloaded from (a Cash Customer walk-in's real name off its Quotation, not
    # the shared placeholder).
    customer_ids = {row["customer"] for row in rows if row.get("customer")}
    customer_names = {}
    if customer_ids:
        for c in frappe.get_all("Customer", filters={"name": ["in", list(customer_ids)]}, fields=["name", "customer_name"]):
            customer_names[c.name] = c.customer_name

    quotation_ids = {row["quotation"] for row in rows if row.get("quotation")}
    quotation_walkin_names = {}
    if quotation_ids:
        for q in frappe.get_all("Quotation", filters={"name": ["in", list(quotation_ids)]}, fields=["name", "custom_customer_name"]):
            if q.custom_customer_name:
                quotation_walkin_names[q.name] = q.custom_customer_name

    # See get_payments_page: a job-card-only payment (no Quotation) has to fall back to
    # the Job Card's own customer_name for the walk-in's real name instead.
    job_card_ids = {row["job_card"] for row in rows if row.get("job_card")}
    job_card_walkin_names = {}
    if job_card_ids:
        for jc in frappe.get_all("CAW Job Card", filters={"name": ["in", list(job_card_ids)]}, fields=["name", "customer_name"]):
            if jc.customer_name and jc.customer_name != SHARED_CASH_CUSTOMER_NAME:
                job_card_walkin_names[jc.name] = jc.customer_name

    totals_by_method = {}
    grand_total = 0
    cash_payments = _cash_payment_names(rows)
    for row in rows:
        is_cash = str(row["name"]) in cash_payments
        row["customer_type"] = "Cash" if is_cash else "Invoice"
        row["display_name"] = (
            (
                quotation_walkin_names.get(row.get("quotation"))
                or job_card_walkin_names.get(row.get("job_card"))
                or (customer_names.get(row.get("customer")) if row.get("customer") != SHARED_CASH_CUSTOMER_NAME else None)
                or SHARED_CASH_CUSTOMER_NAME
            ) if is_cash
            else (customer_names.get(row.get("customer")) or row.get("customer"))
        )
        method = row.get("payment_method") or "Unspecified"
        amount = flt(row.get("amount"))
        totals_by_method[method] = totals_by_method.get(method, 0) + amount
        grand_total += amount

    by_method = [
        {"payment_method": method, "total": _round_job_card_amount(total)}
        for method, total in sorted(totals_by_method.items(), key=lambda kv: -kv[1])
    ]
    return {
        "rows": rows,
        "by_method": by_method,
        "total": _round_job_card_amount(grand_total),
        "search": search,
    }


@frappe.whitelist()
def download_payments_report(search=None, payment_method=None, from_date=None, to_date=None):
    """Excel export of the Payments page's current filtered result — a per-method totals
    summary (the same numbers as the page's own pills, see get_payments_page_totals) at the
    top, followed by every matching payment (the whole filtered set, not just one page)."""
    data = _get_payments_report_data(search, payment_method, from_date, to_date)

    sheet_rows = [["Payments Report"]]
    # A single-day report (the page's own default) reads as one date, not a "From X To X"
    # range that just repeats itself.
    if from_date and to_date and from_date == to_date:
        sheet_rows.append([f"Date: {from_date}"])
    else:
        range_bits = []
        if from_date:
            range_bits.append(f"From {from_date}")
        if to_date:
            range_bits.append(f"To {to_date}")
        if range_bits:
            sheet_rows.append([" ".join(range_bits)])
    if payment_method:
        sheet_rows.append([f"Payment Method: {payment_method}"])
    if data["search"]:
        sheet_rows.append([f"Search: {data['search']}"])
    sheet_rows.append([])

    sheet_rows.append(["Date", "C.Type", "Name", "Customer", "Amount", "Method", "Deposit To", "Reference", "Quotation", "Job Card"])
    for row in data["rows"]:
        sheet_rows.append([
            frappe.utils.formatdate(row.get("date")) if row.get("date") else "",
            row.get("customer_type") or "",
            row.get("display_name") or "",
            row.get("customer") or "",
            flt(row.get("amount")),
            row.get("payment_method") or "",
            row.get("deposit_to") or "",
            row.get("reference") or "",
            row.get("quotation") or "",
            row.get("job_card") or "",
        ])
    sheet_rows.append([])

    sheet_rows.append(["Totals by Payment Method"])
    for row in data["by_method"]:
        sheet_rows.append([row["payment_method"], row["total"]])
    sheet_rows.append(["Total", data["total"]])

    filename_bits = ["Payments"]
    if from_date or to_date:
        filename_bits.append(f"{from_date or 'start'}_to_{to_date or 'today'}")
    return _stream_xlsx_file("_".join(filename_bits), sheet_rows)


@frappe.whitelist()
def download_payments_report_pdf(search=None, payment_method=None, from_date=None, to_date=None):
    """PDF twin of download_payments_report — the same filtered rows and per-method totals,
    laid out as a printable report with the Crystal letterhead and a "Payment Report" title,
    rather than an Excel workbook."""
    from crystal_alluminium_works.create_print_format import get_letterhead_data_uri
    from frappe.utils.pdf import get_pdf
    from frappe.www.printview import get_print_style

    data = _get_payments_report_data(search, payment_method, from_date, to_date)

    # A single-day report (the page's own default) reads as one date, not a "From X · To X"
    # range that just repeats itself.
    single_day = from_date and to_date and from_date == to_date
    if single_day:
        date_label = "Date"
        date_value = frappe.utils.formatdate(from_date)
    else:
        date_label = "Period"
        range_bits = []
        if from_date:
            range_bits.append(frappe.utils.formatdate(from_date))
        if to_date:
            range_bits.append(frappe.utils.formatdate(to_date))
        date_value = " – ".join(range_bits) if range_bits else "All time"

    filter_bits = []
    if payment_method:
        filter_bits.append(f"Payment Method: {payment_method}")
    if data["search"]:
        filter_bits.append(f"Search: {data['search']}")

    totals_rows_html = "".join(
        f"<tr><td>{frappe.utils.escape_html(row['payment_method'])}</td>"
        f"<td style='text-align:right;'>{frappe.utils.fmt_money(row['total'], currency='KES')}</td></tr>"
        for row in data["by_method"]
    )

    payment_rows_html = "".join(
        "<tr>"
        f"<td>{frappe.utils.escape_html(frappe.utils.formatdate(row.get('date')) if row.get('date') else '-')}</td>"
        f"<td>{frappe.utils.escape_html(row.get('display_name') or '-')}</td>"
        f"<td style='text-align:right;'>{frappe.utils.fmt_money(row.get('amount') or 0, currency='KES')}</td>"
        f"<td>{frappe.utils.escape_html(row.get('payment_method') or '-')}</td>"
        f"<td>{frappe.utils.escape_html(row.get('reference') or '-')}</td>"
        f"<td>{frappe.utils.escape_html(row.get('quotation') or '-')}</td>"
        "</tr>"
        for row in data["rows"]
    ) or "<tr><td colspan='6' style='text-align:center;color:#7f8c8d;'>No payments match these filters.</td></tr>"

    html = f"""
    <html>
    <head>
    <style>
        {get_print_style()}
        body {{ font-family: 'Helvetica Neue', Arial, sans-serif; color: #2c3e50; }}
        .ppr-letterhead {{ margin-bottom: 20px; }}
        .ppr-letterhead img {{ max-width: 100%; height: auto; }}
        .ppr-info-row {{ display: flex; justify-content: space-between; margin-bottom: 30px; }}
        .ppr-info-col {{ flex: 1; }}
        .ppr-info-col.ppr-info-right {{ text-align: right; }}
        .ppr-info-col.ppr-info-center {{ text-align: center; }}
        .ppr-info-label {{ color: #7f8c8d; font-size: 12px; text-transform: uppercase; }}
        .ppr-info-value {{ font-size: 16px; font-weight: bold; }}
        .ppr-title {{ font-size: 26px; font-weight: bold; color: #2c3e50; text-transform: uppercase; letter-spacing: 1px; }}
        .ppr-section-title {{ font-size: 13px; font-weight: bold; text-transform: uppercase; color: #000; margin: 18px 0 8px; }}
        table.ppr-table {{ width: 100%; border-collapse: collapse; margin-bottom: 10px; table-layout: auto; }}
        table.ppr-table th {{ text-align: left; font-size: 11px; text-transform: uppercase; color: #000; border-bottom: 2px solid #ecf0f1; padding: 6px 8px; white-space: nowrap; }}
        table.ppr-table td {{ font-size: 12px; padding: 6px 8px; border-bottom: 1px solid #ecf0f1; white-space: nowrap; }}
        .ppr-totals-table {{ width: 320px; }}
        .ppr-grand-total td {{ font-weight: bold; color: #000; border-top: 2px solid #2c3e50; border-bottom: none; }}
    </style>
    </head>
    <body>
        <div class="ppr-letterhead">
            <img src="{get_letterhead_data_uri()}" alt="Crystal Aluminium Works">
        </div>
        <hr style="border-top: 2px solid #ecf0f1; margin-bottom: 20px;">

        <div class="ppr-info-row">
            <div class="ppr-info-col">
                {f'<div class="ppr-info-label">Filters</div><div class="ppr-info-value" style="font-size:13px;">{frappe.utils.escape_html(" · ".join(filter_bits))}</div>' if filter_bits else ""}
            </div>
            <div class="ppr-info-col ppr-info-center">
                <div class="ppr-title">Payment Report</div>
            </div>
            <div class="ppr-info-col ppr-info-right">
                <div class="ppr-info-label">{date_label}:</div>
                <div class="ppr-info-value">{frappe.utils.escape_html(date_value)}</div>
            </div>
        </div>

        <table class="ppr-table">
            <thead>
                <tr>
                    <th>Date</th><th>Name</th><th style="text-align:right;">Amount</th>
                    <th>Method</th><th>Reference</th><th>Quotation</th>
                </tr>
            </thead>
            <tbody>
                {payment_rows_html}
            </tbody>
        </table>

        <div class="ppr-section-title">Totals by Payment Method</div>
        <table class="ppr-table ppr-totals-table">
            <tbody>
                {totals_rows_html}
                <tr class="ppr-grand-total"><td>Total</td><td style="text-align:right;">{frappe.utils.fmt_money(data['total'], currency='KES')}</td></tr>
            </tbody>
        </table>
    </body>
    </html>
    """

    pdf_file = get_pdf(html, options={
        "load-error-handling": "ignore",
        "load-media-error-handling": "ignore",
        "zoom": "0.9",
    })

    filename_bits = ["Payments"]
    if from_date or to_date:
        filename_bits.append(f"{from_date or 'start'}_to_{to_date or 'today'}")
    frappe.local.response.filename = f"{'_'.join(filename_bits)}.pdf"
    frappe.local.response.filecontent = pdf_file
    frappe.local.response.type = "pdf"


def _normalize_payment_allocations(allocations, customer, payment_amount, available_credit=0):
    """Validate and clean a payment's job-card allocation rows.

    Each row is {job_card, amount}. Rules: job cards must belong to the customer, amounts
    must be positive, and the allocated total can't exceed the payment plus whatever existing
    advance/credit (`available_credit`) is on hand to cover the rest — see
    _apply_customer_advance, which draws on exactly that credit before any new money is
    collected. Whatever is left unallocated after that is intentionally allowed — it becomes
    (or stays) the customer's advance / credit."""
    allocations = json.loads(allocations) if isinstance(allocations, str) else (allocations or [])
    cleaned = []
    allocated_total = 0
    for row in allocations:
        job_card = str((row or {}).get("job_card") or "").strip()
        row_amount = flt((row or {}).get("amount") or 0)
        if not job_card:
            continue
        if row_amount <= 0:
            frappe.throw("Each allocation must have an amount greater than zero.")
        if not frappe.db.exists("CAW Job Card", job_card):
            frappe.throw(f"Job Card {job_card} does not exist.")
        # The statement credits each job card's owner, so a cross-customer allocation would
        # silently corrupt another customer's balance.
        if frappe.db.get_value("CAW Job Card", job_card, "customer") != customer:
            frappe.throw(f"Job Card {job_card} does not belong to this customer.")
        allocated_total += row_amount
        cleaned.append({"job_card": job_card, "amount": row_amount})

    if allocated_total - (flt(payment_amount) + flt(available_credit)) > 0.0001:
        frappe.throw(
            f"Allocated amount ({frappe.utils.fmt_money(allocated_total)}) cannot exceed the "
            f"payment amount plus available advance/credit "
            f"({frappe.utils.fmt_money(flt(payment_amount) + flt(available_credit))})."
        )
    return cleaned


def _get_customer_credit_payments(customer=None, quotation=None, customer_phone=None):
    """Oldest-first list of unallocated General Payment rows still available as advance/credit
    (Payments filtered by `customer`, `quotation` — its full amendment chain — or both), net of
    unallocated Refunds already drawn against them, drawn oldest-deposit-first so the returned
    `credit` total and `payments` breakdown stay in step: whatever later applies this credit
    (create_job_card_from_quotation, _apply_customer_advance) draws straight off
    `payments`, so a refunded deposit left listed there would credit a Job Card with money
    already handed back.

    Shared by get_quotation_deposit_credit (quotation-scoped), _get_customer_unallocated_credit
    (customer-scoped, optionally +quotation) and _apply_customer_advance (customer-wide) so the
    same rules apply everywhere this credit is read or spent.

    `customer_phone`: every Cash Customer walk-in shares the one SHARED_CASH_CUSTOMER_NAME
    Customer record, so `customer` alone can't tell two unrelated walk-ins apart — without this,
    one walk-in's leftover deposit reads as "advance" on every other cash sale. Only applied for
    that shared record; a real (Invoice) Customer is already unique on `customer` alone, so a
    stray phone value passed for one is ignored rather than narrowing it further."""
    filters = {}
    if customer:
        filters["customer"] = customer
    if quotation:
        quotation_chain = _resolve_quotation_chain(quotation) or [quotation]
        filters["quotation"] = ["in", quotation_chain]
    if customer_phone and customer == SHARED_CASH_CUSTOMER_NAME:
        filters["customer_phone"] = customer_phone
    if not filters:
        return 0, []

    # A corrected payment's row (and its allocation rows) are deliberately left in place — it is
    # the immutable record of what was first captured, see correct_payment — so it has to be
    # excluded here or a correction's two halves would both read as spendable credit. The
    # replacement row supplies the credit instead. This single filter covers every caller:
    # get_quotation_deposit_credit, _get_customer_unallocated_credit, _apply_customer_advance
    # and create_job_card_from_quotation all read through this function.
    filters["is_corrected"] = 0

    rows = frappe.get_all("Payments", filters=filters, fields=["name", "amount", "payment_type"], order_by="creation asc")
    if not rows:
        return 0, []

    # Payments.autoname is "autoincrement" so get_all hands back an int name, while a child
    # table's `parent` is always varchar — compare as strings or every lookup silently misses
    # and allocations never get subtracted (same trap as _get_job_card_allocated_payments).
    payment_names = [str(row.name) for row in rows]
    allocation_rows = frappe.get_all(
        "Payment Job Card Allocation",
        filters={"parent": ["in", payment_names], "parenttype": "Payments"},
        fields=["parent", "amount"],
    )
    allocated_by_payment = {}
    for row in allocation_rows:
        key = str(row.parent)
        allocated_by_payment[key] = allocated_by_payment.get(key, 0) + flt(row.amount)

    deposits = []
    refunded_total = 0
    for row in rows:
        unallocated = max(flt(row.amount) - flt(allocated_by_payment.get(str(row.name), 0)), 0)
        if unallocated <= 0.0001:
            continue
        if row.payment_type == "Refund":
            # Already handed back — cancels out deposit still on file. (A job-card refund is
            # allocated to its job card, so it nets to zero above and never lands here.)
            refunded_total += unallocated
        else:
            deposits.append({"name": row.name, "unallocated": unallocated})

    payments = []
    total_credit = 0
    for row in deposits:
        remaining = flt(row["unallocated"])
        if refunded_total > 0.0001:
            drawn = min(refunded_total, remaining)
            remaining -= drawn
            refunded_total -= drawn
        remaining = _round_job_card_amount(remaining)
        if remaining > 0.0001:
            payments.append({"name": row["name"], "unallocated": remaining})
            total_credit += remaining

    return _round_job_card_amount(total_credit), payments


def _get_customer_unallocated_credit(customer, quotation=None, customer_phone=None):
    """Total unallocated advance/credit currently sitting on this customer's Payments —
    General Payment rows not (yet) pinned to a job card, net of credit already refunded
    directly (a Refund row with no job-card allocation of its own). Optionally scoped to
    Payments tagged with one Quotation (its full amendment chain included), and — for the
    shared Cash Customer record only — to one walk-in's own `customer_phone` (see
    _get_customer_credit_payments)."""
    credit, _payments = _get_customer_credit_payments(customer=customer, quotation=quotation, customer_phone=customer_phone)
    return credit


@frappe.whitelist()
def get_customer_unallocated_credit(customer, quotation=None, customer_phone=None):
    """Whitelisted read of _get_customer_unallocated_credit, for the Payments page to show
    available credit before a customer-level (no job card) refund is submitted, and for the
    Create Payment dialog's live "Customer advance" note / advance-first Save Payment flow.

    Pass `customer_phone` whenever the caller knows which Cash Customer walk-in is in scope —
    without it, every walk-in ever billed to the shared Cash Customer record pools together."""
    if not customer or not frappe.db.exists("Customer", customer):
        return {"credit": 0}
    return {"credit": _get_customer_unallocated_credit(customer, quotation=quotation, customer_phone=customer_phone)}


@frappe.whitelist()
def get_quotation_deposit_credit(quotation):
    """Unallocated deposit credit still held against this quotation (a payment taken via the
    Payments page before a Job Card existed for it), net of anything already refunded back to
    the customer. Used to auto-apply an existing deposit when the Job Card is finally created,
    instead of asking staff to collect it again.

    Scoped to the whole amendment chain, since a deposit stays tagged to the revision it was
    taken against while the Job Card gets created from a later one. `is_latest_revision` tells
    callers whether this is the chain's live tip — deposit actions belong there, not on the
    superseded revisions that would otherwise all report this same shared pot of money."""
    if not quotation or not frappe.db.exists("Quotation", quotation):
        return {"credit": 0, "payments": [], "is_latest_revision": False}

    quotation_chain = _resolve_quotation_chain(quotation) or [quotation]
    is_latest_revision = quotation_chain[-1] == quotation

    credit, payments = _get_customer_credit_payments(quotation=quotation)
    return {"credit": credit, "payments": payments, "is_latest_revision": is_latest_revision}


def _unlinked_deposit_candidates(customer, customer_phone=None):
    """General Payments with no quotation and no job-card allocation yet (a deposit taken before
    its quotation existed), for one customer. A Cash Customer walk-in shares the one
    SHARED_CASH_CUSTOMER_NAME record, so it is narrowed to the walk-in's own phone."""
    filters = {
        "customer": customer,
        "payment_type": "General Payment",
        "is_corrected": 0,
        "is_voided": 0,
        "quotation": ["in", ["", None]],
    }
    if customer == SHARED_CASH_CUSTOMER_NAME:
        phone = (customer_phone or "").strip()
        if not phone:
            return []
        filters["customer_phone"] = phone
    rows = frappe.get_all("Payments", filters=filters, fields=["name", "amount", "date"], order_by="creation asc")
    if not rows:
        return []
    # Payments.name is an int, a child row's parent a str — compare as strings.
    allocated = {
        str(parent)
        for parent in frappe.get_all(
            "Payment Job Card Allocation",
            filters={"parent": ["in", [str(r.name) for r in rows]], "parenttype": "Payments"},
            pluck="parent",
        )
    }
    return [r for r in rows if str(r.name) not in allocated]


def auto_link_deposit_to_quotation(quotation_doc):
    """When a quotation is submitted, tag the customer's untagged deposit to it if exactly one
    unallocated General Payment matches the quotation total. Several matches are ambiguous, so
    they are left for staff to link by hand (link_payment_to_quotation). Never raises: this
    must not block a quotation from being submitted."""
    try:
        if quotation_doc.get("quotation_to") != "Customer" or not quotation_doc.get("party_name"):
            return
        total = _get_quotation_display_total(quotation_doc)
        if total <= 0:
            return
        quotation_chain = _resolve_quotation_chain(quotation_doc.name) or [quotation_doc.name]
        if frappe.db.exists("Payments", {"quotation": ["in", quotation_chain], "is_corrected": 0, "is_voided": 0}):
            return
        matches = [
            row
            for row in _unlinked_deposit_candidates(
                quotation_doc.party_name, quotation_doc.get("custom_customer_phone")
            )
            if abs(flt(row.amount) - total) < 0.005
        ]
        if len(matches) == 1:
            frappe.db.set_value("Payments", matches[0].name, "quotation", quotation_doc.name, update_modified=False)
    except Exception:
        frappe.log_error(title="Auto-link deposit to quotation failed")


@frappe.whitelist()
def get_quotations_for_payment(payment):
    """Quotations a not-yet-linked payment could be tagged to: the same customer's open ones
    (a walk-in's own, for the shared Cash Customer record), newest first. `matches_amount`
    flags those whose total equals the payment so the dialog can float them to the top."""
    pay = frappe.db.get_value("Payments", payment, ["customer", "customer_phone", "amount"], as_dict=True)
    if not pay:
        frappe.throw("Payment not found.")
    filters = {"party_name": pay.customer, "docstatus": ["<", 2]}
    if pay.customer == SHARED_CASH_CUSTOMER_NAME:
        filters["custom_customer_phone"] = pay.customer_phone or ["in", ["", None]]
    rows = frappe.get_all(
        "Quotation",
        filters=filters,
        fields=["name", "transaction_date", "grand_total", "total_taxes_and_charges", "custom_customer_name"],
        order_by="creation desc",
        limit=50,
    )
    out = []
    for row in rows:
        total = _get_quotation_display_total(frappe._dict(row))
        out.append({
            "name": row.name,
            "date": row.transaction_date,
            "customer_name": row.custom_customer_name,
            "total": total,
            "matches_amount": abs(total - flt(pay.amount)) < 0.005,
        })
    out.sort(key=lambda r: not r["matches_amount"])
    return out


@frappe.whitelist()
def link_payment_to_quotation(payment, quotation):
    """Tag an untagged deposit to a quotation raised after it was taken, so it shows up as that
    quotation's deposit credit. Only a plain, unspent General Payment of the same customer."""
    frappe.has_permission("Payments", "write", throw=True)
    pay = frappe.db.get_value(
        "Payments",
        payment,
        ["customer", "customer_phone", "quotation", "payment_type", "is_corrected", "is_voided"],
        as_dict=True,
    )
    if not pay:
        frappe.throw("Payment not found.")
    if pay.payment_type != "General Payment" or pay.is_corrected or pay.is_voided:
        frappe.throw("Only an active General Payment can be linked to a quotation.")
    if pay.quotation:
        frappe.throw(f"This payment is already linked to {pay.quotation}.")
    if not any(str(r.name) == str(payment) for r in _unlinked_deposit_candidates(pay.customer, pay.customer_phone)):
        frappe.throw("This payment has already been allocated to a Job Card, so it can't be re-linked.")
    q = frappe.db.get_value("Quotation", quotation, ["party_name", "custom_customer_phone", "docstatus"], as_dict=True)
    if not q or q.docstatus == 2:
        frappe.throw("Please pick a valid, uncancelled Quotation.")
    if q.party_name != pay.customer:
        frappe.throw("The quotation belongs to a different customer than this payment.")
    if pay.customer == SHARED_CASH_CUSTOMER_NAME and (q.custom_customer_phone or "") != (pay.customer_phone or ""):
        frappe.throw("The quotation belongs to a different walk-in than this payment.")
    frappe.db.set_value("Payments", payment, "quotation", quotation, update_modified=False)
    return {"payment": payment, "quotation": quotation}


@frappe.whitelist()
def get_job_card_for_quotation(quotation):
    """The live Job Card owning this quotation's amendment chain, for Quotation Manager.

    Goes through _resolve_job_card_for_quotation rather than a plain `quotation` filter: an
    amended revision is created *after* the Job Card that gets re-pointed to it, so a cutoff
    on the revision's own creation hid the card and offered "Create Job Card" again."""
    if not quotation or not frappe.db.exists("Quotation", quotation):
        return None
    frappe.has_permission("Quotation", "read", quotation, throw=True)
    name = _resolve_job_card_for_quotation(quotation)
    if not name:
        return None
    return frappe.db.get_value(
        "CAW Job Card", name, ["name", "payment_amount", "balance_amount", "account_term"], as_dict=True
    )


def _post_customer_payment_entry(customer, amount, date, payment_method, deposit_to, reference, is_refund, payments_doc_name):
    """Submit a real Payment Entry mirroring a Payments row, so the receipt/refund this
    app already captures in full detail (method, account, reference, date) actually
    posts to Cash/Bank and Debtors instead of stopping at the Payments doctype, which
    is non-submittable and has zero GL impact on its own.

    No allocation against any invoice is attempted — the Job Card, not invoice-level
    allocation, is this app's source of truth for what a customer has paid (see
    process_statement_of_accounts_override.py), so every Payment Entry here is left as
    an unallocated advance on the customer. Debtors nets correctly in aggregate because
    what's invoiced and what's collected both flow through the same customer; only
    ERPNext's own stock Accounts Receivable/Advance reports will still show these as
    outstanding advances even once the matching Job Card reads fully paid."""
    company = _get_default_company()
    if not company:
        frappe.throw("No default company is configured; cannot post a Payment Entry.")

    party_account = get_party_account("Customer", customer, company)

    pe = frappe.get_doc({
        "doctype": "Payment Entry",
        "payment_type": "Pay" if is_refund else "Receive",
        "party_type": "Customer",
        "party": customer,
        "company": company,
        "posting_date": date,
        "mode_of_payment": payment_method,
        "reference_no": (reference or "").strip() or payments_doc_name,
        "reference_date": date,
        "paid_amount": flt(amount),
        "received_amount": flt(amount),
        # Receive: cash/bank in, Debtors credited. Pay (refund): cash/bank out, Debtors debited.
        "paid_from": deposit_to if is_refund else party_account,
        "paid_to": party_account if is_refund else deposit_to,
        "reference_doctype": "Payments",
        "reference_name": payments_doc_name,
    })
    pe.flags.ignore_permissions = True
    pe.insert(ignore_permissions=True)
    pe.submit()
    return pe.name


@frappe.whitelist()
def record_customer_payment(customer, amount, date, payment_method, deposit_to, reference=None, job_card=None, allocations=None, payment_type="General Payment", quotation=None, customer_phone=None, cheque_date=None, cheque_bank=None):
    # Every Cash Customer walk-in shares the one SHARED_CASH_CUSTOMER_NAME Customer record, so
    # `customer` alone can't tell two unrelated walk-ins apart for advance/credit purposes — see
    # _get_customer_credit_payments. Callers that know which walk-in is in scope should pass
    # this; it's a no-op for a real (Invoice) Customer, already unique on `customer`.
    customer_phone = (customer_phone or "").strip() or None
    if not customer:
        frappe.throw("Customer is required.")
    if flt(amount or 0) < 0:
        frappe.throw("Amount cannot be negative.")
    # A zero Amount is only ever legitimate for the advance-first Create Payment flow below —
    # explicit job-card allocations that turn out to be fully covered by existing advance/credit,
    # so no new money actually needs to change hands. Every other case (a plain unallocated
    # deposit, a Refund, the legacy single job_card arg) still requires real money.
    if flt(amount or 0) <= 0 and not allocations:
        frappe.throw("Amount must be greater than zero.")
    if not date:
        frappe.throw("Date is required.")
    if not payment_method:
        frappe.throw("Payment Method is required.")
    payment_type = payment_type or "General Payment"
    deposit_to = _mode_of_payment_deposit_account(payment_method, is_refund=payment_type == "Refund")

    # Existing advance/credit this customer already has on file — folded into the allocation
    # cap check below so the Job Card Allocations table can ask for more than `amount` alone
    # covers, and drawn down first (see _apply_customer_advance) before any of `amount` is
    # actually collected as new money. Refunds never draw on it here — see the Refund branch.
    available_credit = _get_customer_unallocated_credit(customer, customer_phone=customer_phone) if payment_type != "Refund" else 0
    explicit_allocations = _normalize_payment_allocations(allocations, customer, amount, available_credit=available_credit)
    cleaned_allocations = explicit_allocations

    # A settled Job Card is closed to further payments from the Create Payment dialog (it shows
    # there as Paid, read-only); money for this customer beyond it stays unallocated as advance.
    if payment_type != "Refund":
        for row in explicit_allocations or []:
            if get_job_card_statement_balance(row["job_card"]).get("payment_status") == "Paid":
                frappe.throw(
                    f"Job Card {row['job_card']} is already fully paid, so it can't take this "
                    "payment. Remove it from the allocations — anything not allocated stays as the "
                    "customer's advance."
                )

    # Backward-compatible single job_card argument: treat it as one full allocation. Kept off
    # the advance-first path below — callers using this legacy arg (Job Card create/edit,
    # not the Payments page dialog) still expect a plain string return and real money moved.
    if not cleaned_allocations and job_card:
        cleaned_allocations = _normalize_payment_allocations(
            [{"job_card": job_card, "amount": amount}], customer, amount
        )

    # The Create Payment dialog's Job Card Allocations table is the only caller that opts into
    # this: draw the customer's existing advance down against those rows first, oldest-Payment-
    # first, before any of `amount` is actually collected. A row fully covered by advance drops
    # out of cleaned_allocations entirely; a partially-covered row keeps only its shortfall.
    use_advance_first = payment_type != "Refund" and bool(explicit_allocations)
    advance_applied = 0
    if use_advance_first:
        cleaned_allocations, advance_applied = _apply_customer_advance(customer, explicit_allocations, customer_phone=customer_phone)
        if flt(amount or 0) <= 0.0001 and not cleaned_allocations:
            # Fully covered by advance — the draw-down above already synced every job card
            # touched; there's no new money to post and nothing left to allocate.
            return {"payment": None, "advance_applied": advance_applied}

    if payment_type == "Refund":
        if cleaned_allocations:
            for row in cleaned_allocations:
                paid_so_far = flt(frappe.db.get_value("CAW Job Card", row["job_card"], "payment_amount") or 0)
                if row["amount"] - paid_so_far > 0.0001:
                    frappe.throw(
                        f"Cannot refund {frappe.utils.fmt_money(row['amount'])} against Job Card "
                        f"{row['job_card']} — only {frappe.utils.fmt_money(paid_so_far)} has been paid."
                    )
        else:
            # A refund with no job-card allocation is a refund of the customer's own
            # unallocated advance/credit (e.g. an unconfirmed quotation deposit) — validate
            # it against what's actually sitting as credit, or nothing stops staff from
            # posting an unbacked cash-out Payment Entry here.
            available_credit = _get_customer_unallocated_credit(customer, customer_phone=customer_phone)
            if flt(amount) - available_credit > 0.0001:
                frappe.throw(
                    f"Cannot refund {frappe.utils.fmt_money(amount)} — this customer only has "
                    f"{frappe.utils.fmt_money(available_credit)} in unallocated credit."
                )

    # Reference is only a real audit trail for these two — Mpesa (Paybill), PESALINK, Cash
    # etc. don't need one. Kept in sync with caw_payment_dialog.js's own required-ness toggle.
    if payment_method in REFERENCE_REQUIRED_PAYMENT_METHODS and not (reference or "").strip():
        frappe.throw("Reference is required for Bank Transfer / Cheque payment methods.")

    doc = frappe.get_doc({
        "doctype": "Payments",
        "customer": customer,
        "customer_phone": customer_phone,
        "payment_type": payment_type,
        # Mirror a single allocation into the legacy field so the Payments list view / search
        # still surfaces the job card; splits leave it blank (the allocations table is truth).
        "job_card": cleaned_allocations[0]["job_card"] if len(cleaned_allocations) == 1 else None,
        "quotation": quotation or None,
        "amount": flt(amount),
        "date": date,
        "payment_method": payment_method,
        "deposit_to": deposit_to,
        "reference": reference,
        "allocations": cleaned_allocations,
    })
    doc.insert(ignore_permissions=True)

    # doc.reference, not the argument: Payments.validate drops a reference on Cash.
    payment_entry_name = _post_customer_payment_entry(
        customer, amount, date, payment_method, deposit_to, doc.reference,
        is_refund=(payment_type == "Refund"), payments_doc_name=doc.name,
    )
    frappe.db.set_value("Payments", doc.name, "payment_entry", payment_entry_name, update_modified=False)

    from crystal_alluminium_works.cheque_register import create_cheque, is_cheque_receipt

    if is_cheque_receipt(payment_method, payment_type == "Refund"):
        create_cheque(doc, cheque_date=cheque_date, cheque_bank=cheque_bank)

    if payment_type == "Refund":
        # Refunds adjust the Job Card's paid/balance amounts directly for every customer
        # type — _sync_job_card_balance_from_payments is a no-op for Cash Customers, which
        # would silently swallow a cash-customer refund.
        for row in cleaned_allocations:
            _apply_job_card_refund(row["job_card"], row["amount"], doc.name)
    else:
        # Invoice customers' real outstanding balance lives on the job card, kept in sync from
        # Payments — this is the only place that updates for them now that invoices don't.
        for row in cleaned_allocations:
            # The card shows the method this payment was captured with, whatever the customer
            # type. Set before the sync so the history row it writes carries the same method.
            if payment_method in JOB_CARD_PAYMENT_OPTIONS:
                frappe.db.set_value(
                    "CAW Job Card", row["job_card"], "payment_option", payment_method, update_modified=False
                )
            _sync_job_card_balance_from_payments(row["job_card"])
            if explicit_allocations:
                # Payments-page money a cash card hasn't counted yet. The legacy job_card arg is
                # Create/Edit Job Card recording money its own save already counted.
                _apply_cash_job_card_receipt(row["job_card"], row["amount"], doc.name, payment_method)

    if use_advance_first:
        return {"payment": doc.name, "advance_applied": advance_applied}
    return doc.name


def _apply_job_card_refund(job_card_name, amount, payment_name):
    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    new_payment = _round_job_card_amount(max(flt(job_card.payment_amount) - flt(amount), 0))
    job_card.payment_amount = new_payment
    # Settled like every other balance write, so a sub-shilling remainder doesn't linger as owed.
    job_card.balance_amount = _job_card_balance(job_card.quotation_amount, new_payment)
    job_card.flags.ignore_permissions = True
    job_card.save(ignore_permissions=True)
    _write_job_card_amendment_event(
        job_card, "Refunded", amount_paid=-flt(amount), note=f"Refund via Payments {payment_name}"
    )


def _apply_cash_job_card_receipt(job_card_name, amount, payment_name, payment_method=None):
    """Move a Cash Customer job card's paid figure by `amount` (negative takes money back off)
    for Payments-page money allocated to it.

    _sync_job_card_balance_from_payments refuses Cash Customer cards, because their
    payment_amount may hold money typed straight into Create/Edit Job Card with no Payments row
    behind it and a recompute would erase that. So a cash card has to be moved by the allocation
    itself; before this, the allocation used the money up while the card never saw it
    (JC-2026-00533: 25,001.01 of Payments 615). Not for Create/Edit Job Card's own receipts —
    that save already counted them."""
    amount = _round_job_card_amount(amount)
    if abs(amount) <= 0.0001 or not frappe.db.exists("CAW Job Card", job_card_name):
        return
    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    if (job_card.payment_mode or "") == "Invoice Customer":
        return

    new_payment = _round_job_card_amount(max(flt(job_card.payment_amount) + amount, 0))
    job_card.payment_amount = new_payment
    job_card.balance_amount = _job_card_balance(job_card.quotation_amount, new_payment)
    if payment_method:
        job_card.flags.history_payment_option = payment_method
    job_card.flags.ignore_permissions = True
    job_card.save(ignore_permissions=True)  # a positive move writes its own "Updated" history row
    if amount < 0:
        # CAWJobCard.create_history_record only logs positive deltas.
        _write_job_card_amendment_event(
            job_card, "Payment Reallocated", amount_paid=amount,
            note=f"Payments {payment_name} moved {frappe.utils.fmt_money(abs(amount))} off this Job Card.",
        )


@frappe.whitelist()
def set_payment_allocations(payment, allocations=None):
    """Replace an existing payment's job-card allocations.

    This is how an advance / unallocated payment gets deliberately distributed across one or
    more job cards (e.g. a contractor funding several projects from one deposit). The customer
    statement then credits each job card's balance; anything left unallocated stays as advance."""
    return _set_payment_allocations(payment, allocations)


def _set_payment_allocations(payment, allocations=None, apply_to_cash_cards=True):
    """set_payment_allocations. apply_to_cash_cards=False is for Create/Edit Job Card drawing
    advance onto the card it is saving, whose paid figure already includes that draw."""
    if not payment or not frappe.db.exists("Payments", payment):
        frappe.throw("Please select a valid payment.")

    payment_doc = frappe.get_doc("Payments", payment)
    previous_job_cards = _payment_job_cards(payment_doc)
    previous_contribution = {
        job_card_name: _payment_contribution_to_job_card(payment_doc, job_card_name)
        for job_card_name in previous_job_cards
    }

    cleaned_allocations = _normalize_payment_allocations(allocations, payment_doc.customer, payment_doc.amount)

    payment_doc.set("allocations", cleaned_allocations)
    payment_doc.job_card = cleaned_allocations[0]["job_card"] if len(cleaned_allocations) == 1 else None
    payment_doc.flags.ignore_permissions = True
    payment_doc.save(ignore_permissions=True)

    # Resync every job card this payment touched before or after the change — a removed
    # allocation must give a job card's balance back, not just a newly added one take it.
    new_job_cards = {row["job_card"] for row in cleaned_allocations}
    for job_card_name in previous_job_cards | new_job_cards:
        _sync_job_card_balance_from_payments(job_card_name)
        if apply_to_cash_cards and not payment_doc.is_corrected:
            delta = (_payment_contribution_to_job_card(payment_doc, job_card_name)
                     - previous_contribution.get(job_card_name, 0))
            _apply_cash_job_card_receipt(job_card_name, delta, payment_doc.name, payment_doc.payment_method)

    return payment_doc.name


def _get_job_card_allocated_payments(job_card, exclude_payment=None):
    """Net amount already applied to a job card: explicit allocation rows plus legacy
    single-field payments that have no allocation rows, receipts adding and refunds
    subtracting. exclude_payment lets a caller treat a specific Payments doc as if it didn't
    exist — needed when deleting one, since the on_trash hook fires while its rows are still
    physically in the database."""
    # Payments.autoname is "autoincrement", so frappe.get_all returns Payments.name as an int
    # while a child table's `parent` column is always a string — normalize both to str before
    # comparing/excluding, or "43" vs 43 silently fails the dedup/exclude checks below.
    exclude_payment = str(exclude_payment) if exclude_payment is not None else None

    total = 0
    allocation_rows = frappe.get_all(
        "Payment Job Card Allocation",
        filters={"job_card": job_card, "parenttype": "Payments"},
        fields=["parent", "amount"],
    )

    # One batched lookup of the parents' own state rather than a query per row. Two things are
    # read from it:
    #
    #  * is_corrected — a corrected payment keeps its allocation rows, because the row is the
    #    immutable record of what was first captured (see correct_payment), so those rows must
    #    be skipped or a job card counts both halves of a correction and reads as paid twice.
    #
    #  * payment_type — a Refund allocated to a job card is money handed BACK, so it has to
    #    subtract. Counting it positive (as this did before) meant a refund was first deducted
    #    by _apply_job_card_refund and then added again by the next recompute, leaving the job
    #    card overstated by twice the refund.
    parent_state = {}
    parent_names = list({str(row.parent) for row in allocation_rows})
    if parent_names:
        parent_state = {
            str(row.name): row
            for row in frappe.get_all(
                "Payments",
                filters={"name": ["in", parent_names]},
                fields=["name", "is_corrected", "payment_type"],
            )
        }

    parents_with_allocations = set()
    for row in allocation_rows:
        parent = str(row.parent)
        state = parent_state.get(parent)
        if parent == exclude_payment or (state and state.is_corrected):
            continue
        # Recorded either way, so the legacy pass below doesn't count this payment a second time.
        parents_with_allocations.add(parent)
        amount = flt(row.amount)
        total += -amount if (state and state.payment_type == "Refund") else amount

    legacy_payments = frappe.get_all(
        "Payments",
        filters={"job_card": job_card},
        fields=["name", "amount", "is_corrected", "payment_type"],
    )
    for payment in legacy_payments:
        name = str(payment.name)
        if name == exclude_payment or payment.is_corrected:
            continue
        if name not in parents_with_allocations:
            amount = flt(payment.amount)
            total += -amount if payment.payment_type == "Refund" else amount

    return total


def _sync_job_card_balance_from_payments(job_card_name, exclude_payment=None):
    """Recompute and persist payment_amount/balance_amount for an Invoice Customer job
    card from real Payments allocated to it — the Payments page is the single source of
    truth for what an invoice customer has actually paid, since invoices (partial or full)
    only ever track released items, never payments. Call this whenever a Payment touching
    this job card is recorded, edited, deleted, or its allocations change.

    No-op for Cash Customers: their payment_amount/balance_amount is driven by Create/Edit
    Job Card, plus _apply_cash_job_card_receipt for Payments-page allocations."""
    if not job_card_name or not frappe.db.exists("CAW Job Card", job_card_name):
        return

    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    if (job_card.payment_mode or "") != "Invoice Customer":
        return

    quotation_amount = _round_job_card_amount(job_card.quotation_amount)
    # Net of refunds, which subtract — so floor at zero: refunds exceeding receipts would
    # otherwise persist a negative payment_amount, which no downstream reader expects (and
    # which would make balance_amount exceed the quotation total).
    paid = max(_get_job_card_allocated_payments(job_card_name, exclude_payment=exclude_payment), 0)
    new_payment_amount = _round_job_card_amount(min(paid, quotation_amount) if quotation_amount > 0 else paid)
    new_balance_amount = _job_card_balance(quotation_amount, new_payment_amount)

    if job_card.payment_amount == new_payment_amount and job_card.balance_amount == new_balance_amount:
        return  # avoid a no-op save / spurious history row

    job_card.payment_amount = new_payment_amount
    job_card.balance_amount = new_balance_amount
    job_card.flags.ignore_permissions = True
    job_card.save(ignore_permissions=True)  # triggers a CAW Job Card History entry


def on_payments_trash(doc, method=None):
    """Doctype hook (see hooks.py doc_events): when a Payments document is deleted via any
    path (desk Form, bulk delete, etc.), give back every job card it was funding — otherwise
    that job card would be left overstating what it was actually paid until something else
    happened to touch it. Also cancel the Payment Entry this receipt/refund posted, so deleting
    the Payments row doesn't leave an orphaned GL entry behind — Payments is the record a user
    deletes; Payment Entry is the ledger truth that must go with it.

    The give-back splits by customer type, the same asymmetry correct_payment has to handle:
    an Invoice Customer job card is recomputed from the Payments that remain, while a Cash
    Customer one is moved by the deleted payment's own contribution, because
    _sync_job_card_balance_from_payments deliberately refuses to touch it (its payment_amount
    may also hold money typed straight into Create/Edit Job Card that has no Payments row at
    all, and recomputing from Payments would erase that).

    A corrected payment and its replacement are two halves of one audit record, so neither can
    be deleted on its own (see correct_payment). Deleting the original would erase what was
    first captured and re-open a Payment Entry cancellation that is already the ledger's record
    of the reversal; deleting the replacement would leave the original flagged corrected, its
    Payment Entry cancelled, and the money gone from every balance. Unwinding a correction means
    clearing the correction links first, deliberately.

    Deleting is reserved for Administrator: a payment recorded in error is voided instead
    (void_payment), which reverses it the same way but keeps the row as the audit record."""
    if frappe.session.user != "Administrator":
        frappe.throw(
            "Payments cannot be deleted. Use Void on the Payments page to reverse a payment "
            "recorded in error — it is kept on file with the reason."
        )
    if doc.is_corrected:
        frappe.throw(
            f"Payment {doc.name} has been corrected by Payment {doc.corrected_by_payment} and "
            "cannot be deleted — it is the record of what was originally captured."
        )
    if doc.corrects_payment:
        frappe.throw(
            f"Payment {doc.name} is the correction of Payment {doc.corrects_payment} and cannot "
            "be deleted on its own."
        )

    from crystal_alluminium_works.cheque_register import cancel_cheque_for_payment, payment_block_reasons

    blocked = payment_block_reasons(doc.name)
    if blocked:
        frappe.throw(" ".join(blocked))

    if doc.payment_entry and frappe.db.exists("Payment Entry", doc.payment_entry):
        pe = frappe.get_doc("Payment Entry", doc.payment_entry)
        if pe.docstatus == 1:
            pe.flags.ignore_permissions = True
            pe.cancel()

    _give_back_payment_to_job_cards(doc, "Payment Deleted", "deleted", exclude_payment=doc.name)
    cancel_cheque_for_payment(doc.name)


def _give_back_payment_to_job_cards(doc, change_type, verb, exclude_payment=None):
    """Take a deleted or voided payment's money back off every job card it funded, and write a
    history row saying so. Shared by on_payments_trash and void_payment.

    The give-back splits by customer type, the same asymmetry correct_payment has to handle: an
    Invoice Customer job card is recomputed from the Payments that remain, while a Cash Customer
    one is moved by this payment's own contribution, because _sync_job_card_balance_from_payments
    deliberately refuses to touch it (its payment_amount may also hold money typed straight into
    Create/Edit Job Card that has no Payments row at all, and recomputing would erase that).

    exclude_payment: on_trash fires while the row and its allocations are still physically in
    the database, so the recompute must be told to skip it. void_payment flags the row
    is_corrected first, which already excludes it."""
    for job_card_name in sorted(_payment_job_cards(doc)):
        if not frappe.db.exists("CAW Job Card", job_card_name):
            continue

        job_card = frappe.get_doc("CAW Job Card", job_card_name)
        # Signed: a receipt raised this job card's paid figure, a refund lowered it, so undoing
        # each one moves it the opposite way.
        contribution = _payment_contribution_to_job_card(doc, job_card_name)

        if (job_card.payment_mode or "") == "Invoice Customer":
            _sync_job_card_balance_from_payments(job_card_name, exclude_payment=exclude_payment)
        elif abs(contribution) > 0.0001:
            new_payment_amount = _round_job_card_amount(max(flt(job_card.payment_amount) - contribution, 0))
            job_card.payment_amount = new_payment_amount
            # Settled like every other balance write (see PAYMENT_SETTLEMENT_TOLERANCE), so a
            # customer who paid the whole shilling doesn't show the cents as still owed.
            job_card.balance_amount = _job_card_balance(job_card.quotation_amount, new_payment_amount)
            job_card.flags.ignore_permissions = True
            job_card.save(ignore_permissions=True)
        else:
            continue

        # Written explicitly for the same reason the correction path does it:
        # CAWJobCard.create_history_record returns early unless the delta is positive, so money
        # being taken off a job card would otherwise leave no trace at all.
        _write_job_card_amendment_event(
            frappe.get_doc("CAW Job Card", job_card_name),
            change_type,
            amount_paid=-contribution,
            note=(f"Payment {doc.name} {verb} "
                  f"({frappe.utils.fmt_money(abs(contribution))} "
                  f"{'returned to' if contribution < 0 else 'removed from'} this Job Card)."),
        )


def _payment_contribution_to_job_card(doc, job_card_name):
    """How much this Payments row moved `job_card_name`'s paid figure when it was recorded.

    Mirrors the two shapes _get_job_card_allocated_payments recognises: explicit allocation
    rows, or the legacy single `job_card` field on a payment that has no allocation rows at all
    (what Create/Edit Job Card still writes).

    Signed by payment_type. A Refund ran through _apply_job_card_refund, which SUBTRACTS from
    payment_amount, so its contribution is negative and deleting it hands the money back."""
    rows = doc.allocations or []
    if rows:
        allocated = sum(flt(row.amount) for row in rows if row.job_card == job_card_name)
    elif doc.job_card == job_card_name:
        allocated = flt(doc.amount)
    else:
        allocated = 0
    return -allocated if doc.payment_type == "Refund" else allocated


def _payment_job_cards(doc):
    """Every job card a Payments row funds — allocation rows plus the legacy single-field
    mirror, which Create/Edit Job Card still writes."""
    job_cards = {row.job_card for row in (doc.allocations or []) if row.job_card}
    if doc.job_card:
        job_cards.add(doc.job_card)
    return job_cards


def _forex_tracked_deposit_account(account, company=None):
    """True if `account` is a foreign-currency bank/cash account whose FIFO cost ledger would be
    disturbed by cancelling and re-posting a Payment Entry against it.

    Cancelling a Payment Entry on such an account retroactively deletes a lot from a ledger that
    forex_fifo.get_movements replays from the very first entry — and any LATER, already-submitted
    entry that consumed that lot cannot be re-costed, because it is already submitted (see
    payment_entry_forex_rate's own module docstring). The replacement would also re-enter FIFO
    behind every other lot of its posting date, since get_movements orders by creation within a
    date and the replacement is created today. Corrections on these accounts are refused outright
    rather than silently corrupting cost basis; the four entry points in scope collect KES."""
    if not account:
        return False
    try:
        from crystal_alluminium_works import forex_fifo

        company = company or _get_default_company()
        if not company:
            return False
        return account in forex_fifo.get_tracked_accounts(company)
    except Exception:
        # A missing/failing forex module must not block an ordinary KES correction.
        return False


@frappe.whitelist()
def get_payment_correction_eligibility(payment, action="correct"):
    """Whether this payment can still be corrected, and if not, every reason why.

    Modelled on get_job_card_cancel_eligibility: it returns reasons rather than throwing, so the
    UI can list all of them at once instead of revealing them one refused click at a time.

    The guiding rule is that a correction rewrites the ledger, so it is only safe while nothing
    downstream has consumed the money or the goods: no items released, no JC Operations stock
    movements, no invoice raised, no accounting period closed over it.

    `min_amount` is the floor a corrected amount may not go below — see
    _correction_allocation_floor, which is shared with the carry-over logic so the two can never
    disagree. That number is also the complete answer to "what if a later Job Card already drew
    on this payment's advance?" — _draw_advance_pool records its draw by writing an allocation
    row back onto THIS payment, so such a draw shows up here as an allocation (which in turn
    means the payment is no longer a fully-allocated single row, so the floor does bind), and is
    gated by that job card's release/stock checks below. Non-obvious, hence spelled out."""
    if not payment or not frappe.db.exists("Payments", payment):
        return {"can_correct": False, "reasons": ["Payment not found."], "warnings": [],
                "min_amount": 0, "job_cards": [], "current": {}}

    doc = frappe.get_doc("Payments", payment)
    reasons = []
    warnings = []

    roles = set(frappe.get_roles())
    is_system_manager = "System Manager" in roles
    # Void runs through the same gate (see void_payment); only the wording differs.
    verb = "void" if action == "void" else "correct"
    if not (PAYMENT_CORRECTION_ROLES & roles):
        reasons.append(f"You do not have permission to {verb} a payment.")

    # Measured on `creation` — when the row was actually keyed in — not on `date`, which is the
    # user-entered posting date, is not correctable, and could be backdated arbitrarily.
    created = frappe.utils.get_datetime(doc.creation)
    age_hours = frappe.utils.time_diff_in_hours(frappe.utils.now_datetime(), created)
    window_expires_at = frappe.utils.add_to_date(created, hours=PAYMENT_CORRECTION_WINDOW_HOURS)
    if age_hours > PAYMENT_CORRECTION_WINDOW_HOURS and not is_system_manager:
        reasons.append(
            f"A payment can only be {verb}ed within {PAYMENT_CORRECTION_WINDOW_HOURS} hours of "
            f"being recorded — this one was recorded {int(age_hours)} hours ago. Ask a System "
            "Manager to make the adjustment."
        )

    # Two checks, not one: the flag is the normal case, the reverse lookup catches a correction
    # that crashed after inserting the replacement but before flagging the original.
    existing_correction = frappe.db.exists("Payments", {"corrects_payment": str(doc.name)})
    if doc.is_voided:
        reasons.append("This payment has already been voided.")
    elif doc.is_corrected or existing_correction:
        reasons.append(
            f"This payment has already been corrected by Payment "
            f"{doc.corrected_by_payment or existing_correction}."
        )

    if doc.payment_type == "Refund":
        # A refund's effect ran through _apply_job_card_refund, which unconditionally decrements
        # CAW Job Card.payment_amount for BOTH customer types and writes a Refunded history row.
        # Unwinding that is a different operation from reverse-and-replace, and none of the four
        # entry points in scope create refunds.
        reasons.append(f"Refunds cannot be {verb}ed — record a fresh deposit or refund instead.")

    if not doc.payment_entry or not frappe.db.exists("Payment Entry", doc.payment_entry):
        reasons.append("This payment has no Payment Entry behind it, so there is nothing to reverse.")
    else:
        if frappe.db.get_value("Payment Entry", doc.payment_entry, "docstatus") != 1:
            reasons.append("The Payment Entry for this payment is already cancelled, or is still a draft.")
        # _post_customer_payment_entry deliberately posts UNALLOCATED against any invoice, so a
        # reference row here can only have been added afterwards by Payment Reconciliation —
        # cancelling the entry would silently re-open whatever invoice it was matched to.
        if frappe.db.exists("Payment Entry Reference",
                            {"parent": doc.payment_entry, "parenttype": "Payment Entry", "docstatus": 1}):
            reasons.append(
                "This payment has since been reconciled against an invoice — unallocate it in "
                "Payment Reconciliation first."
            )

    reasons.extend(_payment_period_closed_reasons(doc))

    from crystal_alluminium_works.cheque_register import payment_block_reasons

    reasons.extend(payment_block_reasons(doc.name))

    if _forex_tracked_deposit_account(doc.deposit_to):
        reasons.append(
            f"This payment posted to {doc.deposit_to}, a foreign-currency account whose FIFO cost "
            "ledger cannot be reposted — ask Accounts to adjust the Payment Entry directly."
        )

    # Kept apart from the reasons above: a job card that has released items, consumed stock or been
    # invoiced blocks anything that moves money on it, but not a date-only change — the amount and
    # allocations stay as they are, so nothing the job card has already done is affected.
    # `can_change_date` is what the Correct dialog uses to fall back to date-only mode.
    job_cards = sorted(_payment_job_cards(doc))
    job_card_reasons = []
    for job_card_name in job_cards:
        job_card_reasons.extend(_job_card_correction_block_reasons(job_card_name, warnings))
    can_change_date = not reasons
    reasons.extend(job_card_reasons)

    min_amount = _correction_allocation_floor(doc)
    unallocated = _round_job_card_amount(
        flt(doc.amount) - sum(flt(row.amount) for row in (doc.allocations or []))
    )
    if unallocated > 0.0001:
        warnings.append(
            f"{frappe.utils.fmt_money(unallocated)} of this payment is unallocated and is "
            "currently funding this customer's advance/credit. Reducing the amount reduces that credit."
        )

    reasons = list(dict.fromkeys(reasons))
    return {
        "can_correct": not reasons,
        "can_change_date": can_change_date,
        "reasons": reasons,
        "warnings": list(dict.fromkeys(warnings)),
        "min_amount": min_amount,
        "window_expires_at": str(window_expires_at),
        "hours_remaining": max(PAYMENT_CORRECTION_WINDOW_HOURS - age_hours, 0),
        "job_cards": job_cards,
        "current": {
            "amount": flt(doc.amount),
            "payment_method": doc.payment_method,
            "deposit_to": doc.deposit_to,
            "reference": doc.reference,
            "date": str(doc.date),
            "payment_entry": doc.payment_entry,
            "customer": doc.customer,
        },
    }


def _payment_period_closed_reasons(doc):
    """Accounting-calendar blocks on reversing this payment's Payment Entry: a frozen books date,
    a closed Accounting Period, or a submitted Period Closing Voucher covering its posting date.
    Each is guarded for existence so a site that doesn't use the feature isn't affected."""
    reasons = []
    company = _get_default_company()

    # acc_frozen_upto / frozen_accounts_modifier were dropped from Accounts Settings in newer
    # ERPNext (this bench has no such field), so probe the meta rather than assuming — reading a
    # missing Single field throws rather than returning None, which would take down the whole
    # eligibility check for every payment.
    accounts_settings_meta = frappe.get_meta("Accounts Settings")
    if accounts_settings_meta.has_field("acc_frozen_upto"):
        frozen_upto = frappe.db.get_single_value("Accounts Settings", "acc_frozen_upto")
        if frozen_upto and frappe.utils.getdate(doc.date) <= frappe.utils.getdate(frozen_upto):
            modifier_role = None
            if accounts_settings_meta.has_field("frozen_accounts_modifier"):
                modifier_role = frappe.db.get_single_value("Accounts Settings", "frozen_accounts_modifier")
            if not modifier_role or modifier_role not in frappe.get_roles():
                reasons.append(f"Accounts are frozen up to {frappe.utils.formatdate(frozen_upto)}.")

    if company and frappe.db.exists("DocType", "Accounting Period"):
        periods = frappe.get_all(
            "Accounting Period",
            filters=[["company", "=", company], ["start_date", "<=", doc.date], ["end_date", ">=", doc.date]],
            pluck="name",
        )
        for period in periods:
            if frappe.db.exists("Closed Document",
                                {"parent": period, "document_type": "Payment Entry", "closed": 1}):
                reasons.append(
                    f"The accounting period covering {frappe.utils.formatdate(doc.date)} is closed "
                    "for Payment Entries."
                )
                break

    if company and frappe.db.exists("DocType", "Period Closing Voucher"):
        pcv = frappe.db.exists(
            "Period Closing Voucher",
            {"docstatus": 1, "company": company, "posting_date": [">=", doc.date]},
        )
        if pcv:
            reasons.append(
                f"Books have been closed past {frappe.utils.formatdate(doc.date)} "
                f"(Period Closing Voucher {pcv})."
            )
    return reasons


def _job_card_correction_block_reasons(job_card_name, warnings):
    """Why a payment funding this job card can no longer be corrected.

    These are the integrity constraints proper: once goods have physically left, or stock has
    moved, or the sale has been invoiced, the money that paid for it is no longer a loose figure
    someone may re-key. Mirrors get_job_card_cancel_eligibility's checks."""
    if not frappe.db.exists("CAW Job Card", job_card_name):
        return [f"Job Card {job_card_name} no longer exists."]

    reasons = []
    job_card = frappe.get_doc("CAW Job Card", job_card_name)

    frozen_reason = _job_card_frozen_reason(job_card)
    if frozen_reason:
        reasons.append(f"Job Card {job_card_name}: {frozen_reason}")

    # Both release doctypes, not just the item one — get_job_card_cancel_eligibility currently
    # checks only CAW Job Card Release and would miss a job card whose ceiling sheets have gone
    # out. Worth back-porting there.
    if (frappe.db.exists("CAW Job Card Release", {"job_card": job_card_name})
            or frappe.db.exists("CAW Ceiling Release", {"job_card": job_card_name})):
        reasons.append(f"Items have already been released against Job Card {job_card_name}.")

    # The "%for CAW Job Card: {name}%" wildcard deliberately spans every remark shape stock
    # deduction writes: "Repacked for CAW Job Card: … Row: …" and "Deducted for CAW Job Card: …
    # Row: …" from JC Operations (save_jc_operations_consumption), plus the invoice-time
    # "Deducted for CAW Job Card: …" with no row suffix.
    if frappe.db.exists("Stock Entry",
                        [["remarks", "like", f"%for CAW Job Card: {job_card_name}%"],
                         ["docstatus", "=", 1]]):
        reasons.append(
            f"Stock has already been deducted or repacked for Job Card {job_card_name} (JC Operations)."
        )

    if job_card.quotation:
        quotation_chain = _resolve_quotation_chain(job_card.quotation) or [job_card.quotation]
        if frappe.db.exists("Sales Invoice",
                            {"custom_source_quotation": ["in", quotation_chain], "docstatus": 1}):
            reasons.append(f"A Sales Invoice has already been raised from Job Card {job_card_name}.")

    if (job_card.payment_mode or "") == "Cash Customer":
        warnings.append(
            f"Job Card {job_card_name} is a Cash Customer job card — correcting this payment moves "
            "its Paid and Balance figures directly."
        )
    return reasons


def _is_fully_allocated_single_row(original):
    """True when this payment is one allocation row whose amount is the whole payment.

    This is the shape record_customer_payment builds from the legacy `job_card=` argument, so it
    covers most Create Job Card / Edit Job Card payments. It matters because in this shape the
    allocation IS the payment and therefore moves with a corrected amount, whereas every other
    shape holds allocations that stay fixed. _carry_over_correction_allocations and
    _correction_allocation_floor must agree on it, hence one predicate rather than two copies of
    the test."""
    rows = original.allocations or []
    if len(rows) != 1:
        return False
    return abs(flt(rows[0].amount) - flt(original.amount)) <= 0.0001


def _correction_allocation_floor(original):
    """The lowest amount this payment may be corrected to.

    Allocations are not editable by a correction, so a corrected amount may not drop below what
    is already pinned to job cards — that would credit a job card with money the replacement
    never collected. The one exception is the fully-allocated single row, where the allocation
    moves with the amount and so imposes no floor at all; without that exception the commonest
    shape of all (a Create/Edit Job Card payment) could never be corrected downward."""
    if _is_fully_allocated_single_row(original):
        return 0
    return _round_job_card_amount(sum(flt(row.amount) for row in (original.allocations or [])))


def _carry_over_correction_allocations(original, new_amount):
    """The allocation rows a correction's replacement Payments row should carry.

    Two shapes exist and they correct differently:

    * THE FULLY-ALLOCATED SINGLE ROW — one allocation whose amount is the whole payment. This is
      what record_customer_payment builds from the legacy `job_card=` argument, so it is the
      shape behind most Create Job Card / Edit Job Card payments. Here the allocation *is* the
      payment, so correcting the amount has to move the allocation with it — otherwise the
      replacement would claim to have collected 8,000 while still crediting the job card 10,000.

    * EVERY OTHER SHAPE — an unallocated deposit, a split across several job cards, or a payment
      partly drawn on later by _draw_advance_pool. Here each row is a deliberate decision about a
      specific job card, and in the draw-down case a decision another Job Card creation already
      acted on. Those rows carry over untouched; the only thing an amount correction moves is the
      unallocated remainder, i.e. the customer's advance. get_payment_correction_eligibility
      floors the corrected amount at the allocated total precisely so this cannot go negative."""
    rows = [{"job_card": row.job_card, "amount": flt(row.amount)} for row in (original.allocations or [])]
    if _is_fully_allocated_single_row(original):
        rows[0]["amount"] = flt(new_amount)
    return rows


@frappe.whitelist()
def correct_payment(payment, amount, payment_method, deposit_to, reason, reference=None, date=None):
    """Correct a mis-keyed payment by reverse-and-replace.

    The original Payments row is never edited. It is flagged is_corrected and its Payment Entry
    is cancelled; a new Payments row carrying the corrected amount/method/account is inserted and
    posts its own Payment Entry. Both rows stay on file, linked in each direction, so the Payments
    page can show what was first captured, what it became, and why.

    Only `amount`, `payment_method`, `deposit_to`, `reference` and `date` are correctable. Customer
    and the job-card allocations are not — those change what the payment IS rather than fixing how
    it was keyed, and belong in a fresh payment or a refund.

    A DATE-ONLY correction (everything else unchanged) is allowed even when the job card has
    released items, consumed stock or been invoiced, because the amount and allocations do not
    move. It is still refused by the 24 hour window, closed/frozen periods (the old date AND the
    new one), cleared cheques, reconciled entries and refunds. A date in the future is refused.

    `reference` defaults to the original's when not supplied, so a caller correcting only the
    amount need not echo it back.

    Deliberately NOT routed through record_customer_payment: that function draws the customer's
    existing advance down against the allocation rows first (_apply_customer_advance) before
    collecting any new money. The money being re-posted here was already collected once, so
    re-running the draw-down would spend the customer's credit a second time for it. Instead this
    does the same two steps record_customer_payment itself does — insert the row, then
    _post_customer_payment_entry — minus the advance logic."""
    amount = flt(amount)
    payment_method = (payment_method or "").strip()
    deposit_to = (deposit_to or "").strip()
    reason = (reason or "").strip()

    if len(reason) < 5:
        frappe.throw("Please give a reason for this correction — it is the only record of why the original was wrong.")

    if not payment or not frappe.db.exists("Payments", payment):
        frappe.throw("Please select a valid payment.")

    # Row-lock before re-checking eligibility: two people hitting Correct on the same payment at
    # once would otherwise both pass the already-corrected check and post two replacement Payment
    # Entries against one cancelled original.
    frappe.db.get_value("Payments", payment, "is_corrected", for_update=True)

    # Re-checked server-side even though the dialog already called it — the client's answer is a
    # UX affordance, never the gate.
    eligibility = get_payment_correction_eligibility(payment)

    original = frappe.get_doc("Payments", payment)
    new_date = frappe.utils.getdate(date) if date else frappe.utils.getdate(original.date)
    date_changed = new_date != frappe.utils.getdate(original.date)
    if date_changed:
        if new_date > frappe.utils.getdate(frappe.utils.nowdate()):
            frappe.throw("The payment date cannot be in the future.")
        # The old date was checked by the eligibility call; the new one needs the same test, or a
        # payment could be moved into a closed or frozen period.
        new_date_reasons = _payment_period_closed_reasons(frappe._dict(date=new_date))
        if new_date_reasons:
            frappe.throw("This payment cannot be moved to that date:<br>• " + "<br>• ".join(new_date_reasons))

    # None means "leave the reference as it is" — an explicit empty string is a deliberate clear,
    # so only fall back to the original when the caller omitted the field entirely.
    reference = (original.reference or "") if reference is None else (reference or "").strip()

    if amount <= 0:
        frappe.throw("Amount must be greater than zero. To undo a payment entirely, delete it rather than correcting it to nil.")
    if amount - flt(eligibility["min_amount"]) < -0.0001:
        frappe.throw(
            f"Amount cannot be less than {frappe.utils.fmt_money(eligibility['min_amount'])}, which "
            "this payment has already allocated to job cards. Allocations are not changed by a "
            "correction — adjust them from the Customer Manager first."
        )
    if not frappe.db.exists("Mode of Payment", payment_method):
        frappe.throw(f"{payment_method} is not a valid Payment Method.")
    # Derived, not taken from the dialog — see _mode_of_payment_deposit_account. This is also what
    # lets a payment that posted to the wrong account be corrected without changing anything
    # else: the derived account differs from the original's, so it is not "unchanged".
    deposit_to = _mode_of_payment_deposit_account(payment_method, is_refund=original.payment_type == "Refund")
    if not frappe.db.exists("Account", deposit_to):
        frappe.throw(f"{deposit_to} is not a valid Deposit To account.")
    if _forex_tracked_deposit_account(deposit_to):
        frappe.throw(
            f"{deposit_to} is a foreign-currency account whose FIFO cost ledger cannot be reposted "
            "— a payment cannot be corrected into it."
        )

    # Same rule record_customer_payment enforces, against the same constant: Bank Transfer and
    # Cheque leave a paper trail that must be captured. Checked against the CORRECTED reference,
    # since a mis-keyed reference is one of the things a correction exists to fix.
    if payment_method in REFERENCE_REQUIRED_PAYMENT_METHODS and not reference:
        frappe.throw(f"Reference is required for {payment_method} payments.")

    fields_unchanged = (
        abs(flt(original.amount) - amount) <= 0.0001
        and (original.payment_method or "") == payment_method
        and (original.deposit_to or "") == deposit_to
        and (original.reference or "") == reference
    )
    if fields_unchanged and not date_changed:
        frappe.throw("Nothing to correct — amount, method, account, reference and date are all unchanged.")

    # Only a pure date change may get past the job card blocks (released items, stock, invoice).
    date_only = fields_unchanged and date_changed
    if not eligibility["can_correct"] and not (date_only and eligibility.get("can_change_date")):
        frappe.throw("This payment cannot be corrected:<br>• " + "<br>• ".join(eligibility["reasons"]))

    carried_allocations = _carry_over_correction_allocations(original, amount)
    old_by_job_card = {}
    for row in (original.allocations or []):
        old_by_job_card[row.job_card] = old_by_job_card.get(row.job_card, 0) + flt(row.amount)
    new_by_job_card = {}
    for row in carried_allocations:
        new_by_job_card[row["job_card"]] = new_by_job_card.get(row["job_card"], 0) + flt(row["amount"])

    changes = _describe_payment_correction(original, amount, payment_method, deposit_to, reference, new_date)

    # Defence in depth, not the primary guarantee: the whitelisted call already runs inside one
    # request transaction (neither Document.submit() nor .cancel() commits). The savepoint is here
    # so a mid-flight failure — most plausibly the replacement Payment Entry refusing to submit
    # after the original has already been cancelled — cannot leave one half applied. Do not add a
    # frappe.db.commit() anywhere inside this block.
    savepoint = "caw_payment_correction"
    frappe.db.savepoint(savepoint)
    try:
        # Cancel, never delete: the cancelled Payment Entry is half the audit trail, and is the
        # ledger's own record that the original was reversed.
        pe = frappe.get_doc("Payment Entry", original.payment_entry)
        pe.flags.ignore_permissions = True
        pe.cancel()

        # Everything not being corrected is copied verbatim — the customer and quotation link are
        # the original capture and must not drift.
        replacement = frappe.get_doc({
            "doctype": "Payments",
            "customer": original.customer,
            "customer_phone": original.customer_phone,
            "payment_type": original.payment_type,
            "job_card": original.job_card,
            "quotation": original.quotation,
            "amount": amount,
            "date": new_date,
            "payment_method": payment_method,
            "deposit_to": deposit_to,
            "reference": reference,
            "allocations": carried_allocations,
            "corrects_payment": str(original.name),
            "correction_reason": reason,
        })
        replacement.insert(ignore_permissions=True)

        payment_entry_name = _post_customer_payment_entry(
            original.customer, amount, new_date, payment_method, deposit_to,
            replacement.reference, is_refund=False, payments_doc_name=replacement.name,
        )
        frappe.db.set_value("Payments", replacement.name, "payment_entry", payment_entry_name,
                            update_modified=False)

        # Flag the original BEFORE any resync below: _get_job_card_allocated_payments skips
        # corrected rows, so an Invoice Customer job card would otherwise sum both halves of the
        # correction and read as paid twice. update_modified=False keeps the row's own `modified`
        # reading as the moment of capture — corrected_on is the correction's stamp.
        frappe.db.set_value("Payments", original.name, {
            "is_corrected": 1,
            "corrected_by_payment": str(replacement.name),
            "corrected_on": frappe.utils.now(),
            "corrected_by": frappe.session.user,
        }, update_modified=False)

        _apply_correction_to_job_cards(old_by_job_card, new_by_job_card, original, replacement, reason, changes)

        from crystal_alluminium_works.cheque_register import move_cheque_to_payment

        move_cheque_to_payment(original, replacement)
    except Exception:
        frappe.db.rollback(save_point=savepoint)
        raise

    return {
        "payment": replacement.name,
        "corrected": original.name,
        "payment_entry": payment_entry_name,
        "job_cards": sorted(set(old_by_job_card) | set(new_by_job_card)),
        "changes": changes,
    }


@frappe.whitelist()
def void_payment(payment, reason):
    """Reverse a payment recorded in error, keeping the row. The replacement for deleting one.

    Same gate as correct_payment (get_payment_correction_eligibility): 24 hours for sales users,
    no limit for System Manager, and refused once a funded job card has released items, consumed
    stock or been invoiced, or the period is closed. The Payment Entry is cancelled (ERPNext keeps
    it, marked Cancelled, beside its reversal), the row is flagged is_corrected + is_voided so it
    stops counting everywhere a corrected original already does (balances, credit, totals, the
    M-Pesa claim), and every job card it funded is given the money back."""
    reason = (reason or "").strip()
    if len(reason) < 5:
        frappe.throw("Please give a reason for voiding this payment — it is the only record of why.")
    if not payment or not frappe.db.exists("Payments", payment):
        frappe.throw("Please select a valid payment.")

    # Row-lock before re-checking, so two clicks can't both pass and cancel twice.
    frappe.db.get_value("Payments", payment, "is_corrected", for_update=True)
    eligibility = get_payment_correction_eligibility(payment, action="void")
    if not eligibility["can_correct"]:
        frappe.throw("This payment cannot be voided:<br>• " + "<br>• ".join(eligibility["reasons"]))

    doc = frappe.get_doc("Payments", payment)
    pe = frappe.get_doc("Payment Entry", doc.payment_entry)
    pe.flags.ignore_permissions = True
    pe.cancel()

    frappe.db.set_value("Payments", doc.name, {
        "is_corrected": 1,
        "is_voided": 1,
        "corrected_on": frappe.utils.now_datetime(),
        "corrected_by": frappe.session.user,
        "correction_reason": reason,
    }, update_modified=False)

    _give_back_payment_to_job_cards(doc, "Payment Voided", "voided")

    from crystal_alluminium_works.cheque_register import cancel_cheque_for_payment

    cancel_cheque_for_payment(doc.name)

    doc.add_comment("Comment", f"Voided by {frappe.session.user}: {reason}. Payment Entry {pe.name} cancelled.")
    return {"voided": doc.name, "payment_entry": pe.name}


def _describe_payment_correction(original, amount, payment_method, deposit_to, reference, new_date=None):
    """Human-readable before→after list for the audit note and the UI confirmation."""
    changes = []
    if abs(flt(original.amount) - flt(amount)) > 0.0001:
        changes.append(
            f"Amount {frappe.utils.fmt_money(original.amount)} → {frappe.utils.fmt_money(amount)}"
        )
    if (original.payment_method or "") != payment_method:
        changes.append(f"Method {original.payment_method} → {payment_method}")
    if (original.deposit_to or "") != deposit_to:
        changes.append(f"Deposit To {original.deposit_to} → {deposit_to}")
    if (original.reference or "") != reference:
        changes.append(f"Reference {original.reference or '(none)'} → {reference or '(none)'}")
    if new_date and frappe.utils.getdate(original.date) != frappe.utils.getdate(new_date):
        changes.append(
            f"Date {frappe.utils.formatdate(original.date)} → {frappe.utils.formatdate(new_date)}"
        )
    return changes


def _apply_correction_to_job_cards(old_by_job_card, new_by_job_card, original, replacement, reason, changes):
    """Move each affected job card's paid/balance figures by the correction, then write its audit row.

    The Cash vs Invoice split is the crux. _sync_job_card_balance_from_payments recomputes from
    real Payments rows, but it is a NO-OP for Cash Customers — their payment_amount is driven
    solely by Create/Edit Job Card. So a cash-customer correction has to move the job card by
    hand, exactly the way _apply_job_card_refund does for a refund. Miss this and a cash
    correction silently changes nothing on the job card."""
    for job_card_name in sorted(set(old_by_job_card) | set(new_by_job_card)):
        if not frappe.db.exists("CAW Job Card", job_card_name):
            continue

        job_card = frappe.get_doc("CAW Job Card", job_card_name)
        delta = _round_job_card_amount(
            flt(new_by_job_card.get(job_card_name, 0)) - flt(old_by_job_card.get(job_card_name, 0))
        )

        if (job_card.payment_mode or "") == "Invoice Customer":
            # Recomputed from scratch off real Payments. The original is already flagged, so
            # _get_job_card_allocated_payments counts only the replacement and one call lands the
            # whole delta. No exclude_payment needed — that parameter exists for on_trash, where
            # the row is still physically present and unflagged.
            _sync_job_card_balance_from_payments(job_card_name)
        elif abs(delta) > 0.0001:
            # Apply the DELTA, never the absolute allocated total: a cash job card may also hold
            # money typed straight into Create Job Card with no Payments row behind it at all, and
            # recomputing from Payments would erase it.
            new_payment_amount = _round_job_card_amount(max(flt(job_card.payment_amount) + delta, 0))
            job_card.payment_amount = new_payment_amount
            # Settled like every other balance write (see PAYMENT_SETTLEMENT_TOLERANCE), so a
            # customer who paid the whole shilling doesn't show the cents as still owed.
            job_card.balance_amount = _job_card_balance(job_card.quotation_amount, new_payment_amount)
            job_card.flags.ignore_permissions = True
            job_card.save(ignore_permissions=True)

        # Written explicitly, and this is required rather than belt-and-braces:
        # CAWJobCard.create_history_record returns early unless the payment delta is POSITIVE, so
        # a downward correction would otherwise leave no history row at all — the exact case an
        # audit trail is most needed for. Re-fetched after the resync so the snapshot shows the
        # post-correction figures.
        _write_job_card_amendment_event(
            frappe.get_doc("CAW Job Card", job_card_name),
            "Payment Corrected",
            amount_paid=delta,
            note=(f"Payment {original.name} corrected to {replacement.name}. "
                  f"{'; '.join(changes)}. Reason: {reason}"),
        )

    # A payment with no job card at all — a plain deposit against a quotation — has no
    # CAW Job Card History to write to. Its audit trail is the two Payments rows, the cancelled
    # Payment Entry, and the correction badge on the Payments page.


@frappe.whitelist()
def get_job_card_statement_balance(job_card):
    """Payments-based outstanding balance for one job card, used to pre-fill a payment
    allocation row. Cash customers settle on the Job Card (payment_amount); invoice customers
    settle via Payments allocated to the job card."""
    if not job_card or not frappe.db.exists("CAW Job Card", job_card):
        return {"balance": 0}

    job_card_doc = frappe.db.get_value(
        "CAW Job Card",
        job_card,
        ["quotation_amount", "payment_mode", "payment_amount", "customer_name"],
        as_dict=True,
    )
    quotation_amount = flt(job_card_doc.quotation_amount)
    if (job_card_doc.payment_mode or "") == "Cash Customer":
        paid = flt(job_card_doc.payment_amount)
    else:
        paid = _get_job_card_allocated_payments(job_card)

    return {
        "balance": _job_card_balance(quotation_amount, paid),
        "quotation_amount": _round_job_card_amount(quotation_amount),
        "paid": _round_job_card_amount(paid),
        "payment_status": _job_card_payment_status(quotation_amount, paid),
        # The job card's own customer_name — for a Cash Customer job card this is the actual
        # walk-in's name (captured at Job Card creation), not the shared "Cash Customer"
        # placeholder every such job card's `customer` link points to.
        "customer_name": job_card_doc.customer_name,
    }


def _get_customer_paid_by_job_card(customer):
    """Net amount the customer's Payments have put on each of their job cards: allocation rows,
    plus legacy single-field payments with no allocation rows. Receipts add and refunds subtract,
    and corrected or voided payments are left out — the same rules as
    _get_job_card_allocated_payments, batched for every job card of one customer."""
    payments = frappe.get_all(
        "Payments",
        filters={"customer": customer, "is_corrected": 0},
        fields=["name", "amount", "job_card", "payment_type"],
    )
    sign_by_payment = {str(p.name): (-1 if p.payment_type == "Refund" else 1) for p in payments}
    allocation_rows = frappe.get_all(
        "Payment Job Card Allocation",
        filters={"parent": ["in", list(sign_by_payment)], "parenttype": "Payments"},
        fields=["parent", "job_card", "amount"],
    ) if payments else []

    # Payments.autoname is "autoincrement", so frappe.get_all returns Payments.name as an int
    # while a child table's `parent` column is always a string — normalize both to str before
    # comparing, or an already-allocated payment silently fails the exclude check below and
    # gets counted twice (once via its allocation row, once again as "legacy").
    paid_by_job_card = {}
    parents_with_allocations = set()
    for row in allocation_rows:
        parent = str(row.parent)
        parents_with_allocations.add(parent)
        if row.job_card:
            paid_by_job_card[row.job_card] = paid_by_job_card.get(row.job_card, 0) + sign_by_payment[parent] * flt(row.amount)
    # Legacy single-field payments (no allocation rows) count the whole amount on that job card.
    for payment in payments:
        name = str(payment.name)
        if name not in parents_with_allocations and payment.job_card:
            paid_by_job_card[payment.job_card] = paid_by_job_card.get(payment.job_card, 0) + sign_by_payment[name] * flt(payment.amount)
    return paid_by_job_card


def _get_customer_balances(customer):
    """What the customer owes, job card by job card, plus Sales Invoices no job card owns.

    Every non-cancelled job card comes back with what has been paid on it and its balance (a
    sub-shilling shortfall counts as settled — see PAYMENT_SETTLEMENT_TOLERANCE). A cash card's
    paid amount is the one Create/Edit Job Card keeps; an invoice card's comes from its Payments.
    Standalone invoices count their own outstanding, visual VAT included. Shared by
    get_customer_outstanding and credit_control.get_exposure so the Customer Manager and the
    credit limit read the same figure."""
    default_currency = frappe.defaults.get_global_default("currency") or "KES"
    job_cards = frappe.get_all(
        "CAW Job Card",
        filters={"customer": customer, "status": ["!=", "Cancelled"]},
        fields=["name", "quotation", "payment_mode", "quotation_amount", "payment_amount", "account_term", "creation"],
        order_by="creation asc",
    )
    paid_by_job_card = _get_customer_paid_by_job_card(customer)

    accounted_quotations = set()
    for job_card in job_cards:
        if job_card.quotation:
            accounted_quotations.add(job_card.quotation)
        if (job_card.payment_mode or "") == "Cash Customer":
            paid = flt(job_card.payment_amount)
        else:
            paid = max(flt(paid_by_job_card.get(job_card.name, 0)), 0)
        job_card.paid = _round_job_card_amount(paid)
        job_card.balance = _job_card_balance(job_card.quotation_amount, paid)

    invoices = frappe.get_all(
        "Sales Invoice",
        filters={"customer": customer, "docstatus": 1},
        fields=["name", "outstanding_amount", "total_taxes_and_charges", "custom_source_quotation",
                "currency", "posting_date", "due_date"],
    )
    standalone_invoices = []
    currency = None
    for invoice in invoices:
        if invoice.custom_source_quotation in accounted_quotations:
            continue  # already accounted for via its owning job card
        amount = flt(invoice.outstanding_amount)
        if flt(invoice.total_taxes_and_charges) == 0:
            amount = amount * (1 + VAT_RATE)  # visual VAT invoices store tax outside grand_total
        invoice.outstanding = _round_job_card_amount(amount)
        standalone_invoices.append(invoice)
        currency = currency or invoice.currency

    return {
        "job_cards": job_cards,
        "invoices": standalone_invoices,
        "currency": currency or default_currency,
    }


@frappe.whitelist()
def get_customer_outstanding(customer):
    """Current amount the customer owes, computed the same way as the customer statement:
    Σ over non-cancelled job cards of their balance, plus the outstanding on any Sales Invoices
    not owned by one of those job cards (see _get_customer_balances). Used to nudge the user
    when a payment is recorded without allocating it against an outstanding job card."""
    default_currency = frappe.defaults.get_global_default("currency") or "KES"
    if not customer:
        return {"outstanding": 0, "currency": default_currency}

    balances = _get_customer_balances(customer)
    outstanding = sum(flt(row.balance) for row in balances["job_cards"]) + sum(
        flt(row.outstanding) for row in balances["invoices"]
    )
    return {
        "outstanding": _round_job_card_amount(outstanding),
        "currency": balances["currency"],
    }


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def search_customer_job_cards(doctype, txt, searchfield, start, page_len, filters):
    """Job Card search for the Create Payment / Create Refund dialog's allocation rows —
    matches on the job card's own name *or* its customer_name, so multiple Cash Customer walk-
    ins sharing the one "Cash Customer" record can be told apart and searched by their real
    name (e.g. "JohnPaul"), not just by job card number."""
    filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
    customer = filters.get("customer")
    customer_name = filters.get("customer_name")
    status = filters.get("status")

    conditions = []
    params = {
        "start": frappe.utils.cint(start or 0),
        "page_len": max(frappe.utils.cint(page_len or 20), 1),
    }
    if customer:
        conditions.append("customer = %(customer)s")
        params["customer"] = customer
    # Narrowed to one walk-in: every cash job card shares the same customer link, so without
    # this the list would span every walk-in that customer record covers.
    if customer_name:
        conditions.append("customer_name = %(customer_name)s")
        params["customer_name"] = customer_name
    if isinstance(status, (list, tuple)) and len(status) == 2 and status[0] == "!=":
        conditions.append("status != %(exclude_status)s")
        params["exclude_status"] = status[1]
    txt = (txt or "").strip()
    if txt:
        conditions.append("(name LIKE %(txt)s OR customer_name LIKE %(txt)s)")
        params["txt"] = f"%{txt}%"

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    return frappe.db.sql(f"""
        SELECT name, customer_name
        FROM `tabCAW Job Card`
        {where_clause}
        ORDER BY customer_name ASC, name ASC
        LIMIT %(page_len)s OFFSET %(start)s
    """, params)


@frappe.whitelist()
def get_customer_walkin_names(customer, txt=None):
    """Distinct walk-in names recorded against this customer's quotations, each with the
    phone number(s) seen against that name.

    Only the shared Cash Customer record ever has these — every cash sale bills to it, and the
    individual walk-in's name is kept per-quotation as custom_customer_name. An ordinary
    invoice customer returns nothing, which is what tells the Create Payment dialog whether to
    offer its Walk-in field at all.

    Returns one row per *name* ({"name", "phone"}), because the name is what every downstream
    lookup filters by (custom_customer_name) — the phone is identification for staff, not a
    key. Two different people sharing a name therefore come back as one row carrying both
    numbers, which is exactly the ambiguity the dialog needs to show rather than hide."""
    if not customer:
        return []

    conditions = ["party_name = %(customer)s", "IFNULL(TRIM(custom_customer_name), '') != ''"]
    params = {"customer": customer}
    txt = (txt or "").strip()
    if txt:
        # Staff who remember the number rather than the spelling can search by it too.
        conditions.append("(custom_customer_name LIKE %(txt)s OR custom_customer_phone LIKE %(txt)s)")
        params["txt"] = f"%{txt}%"

    rows = frappe.db.sql(f"""
        SELECT
            custom_customer_name AS name,
            GROUP_CONCAT(DISTINCT NULLIF(TRIM(custom_customer_phone), '')
                ORDER BY custom_customer_phone SEPARATOR ', ') AS phone
        FROM `tabQuotation`
        WHERE {' AND '.join(conditions)}
        GROUP BY custom_customer_name
        ORDER BY custom_customer_name ASC
        LIMIT 50
    """, params, as_dict=True)

    return [{"name": row.name, "phone": row.phone or ""} for row in rows]


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def search_customer_quotations(doctype, txt, searchfield, start, page_len, filters):
    """Quotation search for the Create Payment / Create Refund dialog's own Quotation field —
    matches on the quotation's own name *or* custom_customer_name, so a Cash Customer walk-in
    who only has a Quotation so far (no Job Card yet — e.g. taking a deposit before committing
    to one) can still be found and tagged by their real name, the same way
    search_customer_job_cards does for job cards once one exists."""
    filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
    customer = filters.get("customer")
    customer_name = filters.get("customer_name")

    conditions = ["docstatus = 1"]
    params = {
        "start": frappe.utils.cint(start or 0),
        "page_len": max(frappe.utils.cint(page_len or 20), 1),
    }
    if customer:
        conditions.append("party_name = %(customer)s")
        params["customer"] = customer
    # Narrowed to one walk-in: every cash quotation shares the same party_name, so without
    # this the list would span every walk-in that customer record covers.
    if customer_name:
        conditions.append("custom_customer_name = %(customer_name)s")
        params["customer_name"] = customer_name
    txt = (txt or "").strip()
    if txt:
        conditions.append("(name LIKE %(txt)s OR custom_customer_name LIKE %(txt)s)")
        params["txt"] = f"%{txt}%"

    return frappe.db.sql(f"""
        SELECT name, IFNULL(custom_customer_name, '')
        FROM `tabQuotation`
        WHERE {' AND '.join(conditions)}
        ORDER BY modified DESC
        LIMIT %(page_len)s OFFSET %(start)s
    """, params)


@frappe.whitelist()
def get_customer_outstanding_job_cards(customer, customer_name=None):
    """Return each non-cancelled job card that still has an outstanding balance for the
    customer, together with its balance. Used to auto-populate the allocations table in
    the Create Payment modal without manual row entry.

    customer_name narrows that to a single walk-in: every cash sale links to the one shared
    Cash Customer record, so without it the modal would offer one walk-in's job cards while
    staff believe they picked another."""
    if not customer:
        return []

    job_card_filters = {"customer": customer, "status": ["!=", "Cancelled"]}
    if customer_name:
        job_card_filters["customer_name"] = customer_name

    job_cards = frappe.get_all(
        "CAW Job Card",
        filters=job_card_filters,
        fields=["name", "payment_mode", "quotation_amount", "payment_amount", "customer_name"],
        order_by="creation asc",
    )

    paid_by_job_card = _get_customer_paid_by_job_card(customer)

    result = []
    for jc in job_cards:
        if (jc.payment_mode or "") == "Cash Customer":
            paid = flt(jc.payment_amount)
        else:
            paid = flt(paid_by_job_card.get(jc.name, 0))
        balance = _job_card_balance(jc.quotation_amount, paid)
        if balance > 0:
            result.append({
                "job_card": jc.name,
                "amount": balance,
                "quotation_amount": _round_job_card_amount(jc.quotation_amount),
                "paid": _round_job_card_amount(paid),
                "payment_status": _job_card_payment_status(jc.quotation_amount, paid),
                # For a Cash Customer job card this is the actual walk-in's name, not the
                # shared "Cash Customer" placeholder every such job card's `customer` points to.
                "customer_name": jc.customer_name,
            })

    return result


@frappe.whitelist()
def get_customer_payments(customer):
    """Return a customer's payments with their job-card allocation rows embedded, so the
    customer statement can attribute each payment (split or single) without extra round-trips."""
    if not customer:
        return []

    # Superseded (corrected or voided) rows are left out: the Customer Manager derives advance and
    # overpayment credit from this list. The Payments page is where they stay visible.
    payments = frappe.get_all(
        "Payments",
        filters={"customer": customer, "is_corrected": 0},
        fields=["name", "amount", "date", "payment_method", "deposit_to", "reference", "job_card", "payment_type", "creation"],
        order_by="date desc, creation desc",
        limit_page_length=0,
    )
    if not payments:
        return []

    # Payments.name is an int, a child row's parent a str: key both as str, or every payment
    # reads as unallocated and the page falls back to the legacy single job_card field.
    allocation_rows = frappe.get_all(
        "Payment Job Card Allocation",
        filters={"parent": ["in", [str(p.name) for p in payments]], "parenttype": "Payments"},
        fields=["parent", "job_card", "amount"],
        limit_page_length=0,
    )
    allocations_by_payment = {}
    for row in allocation_rows:
        allocations_by_payment.setdefault(str(row.parent), []).append({"job_card": row.job_card, "amount": row.amount})

    for payment in payments:
        payment["allocations"] = allocations_by_payment.get(str(payment.name), [])

    return payments


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_customer_names(doctype, txt, searchfield, start, page_len, filters):
    """Unrestricted Customer search for the Create Payment / Create Refund dialog — every
    Customer type (Cash and Invoice alike) is eligible, unlike search_builder_customers which
    filters by billing type for the Job Card creation flow. Cash Customer — the single shared
    walk-in record every cash sale posts against — is pinned first so it stays visible instead
    of being buried behind however many Invoice customers alphabetically precede it.

    A walk-in has no Customer record of their own (every cash sale is billed to the one shared
    Cash Customer), so their real name lives only on their Quotation as custom_customer_name.
    Searching those names here too is what lets staff type "JohnPaul" and actually land on a
    row — the returned value is still the shared Cash Customer, with the matched walk-in names
    as its description, which is also what Frappe's link widget matches typed text against.
    The phone number (custom_customer_phone) is searched and shown alongside each name, since
    names repeat among walk-ins and the number is what actually tells two of them apart."""
    like = f"%{txt}%"
    rows = list(frappe.db.sql("""
        SELECT name, customer_name
        FROM `tabCustomer`
        WHERE (customer_name LIKE %(txt)s OR name LIKE %(txt)s)
        ORDER BY (name = %(cash_customer)s) DESC, customer_name ASC
        LIMIT %(page_len)s OFFSET %(start)s
    """, {
        "txt": like,
        "start": start,
        "page_len": page_len,
        "cash_customer": SHARED_CASH_CUSTOMER_NAME,
    }))

    if not (txt or "").strip():
        return rows

    walkin_rows = frappe.db.sql("""
        SELECT
            custom_customer_name AS name,
            GROUP_CONCAT(DISTINCT NULLIF(TRIM(custom_customer_phone), '')
                ORDER BY custom_customer_phone SEPARATOR '/') AS phone
        FROM `tabQuotation`
        WHERE party_name = %(cash_customer)s
            AND IFNULL(TRIM(custom_customer_name), '') != ''
            AND (custom_customer_name LIKE %(txt)s OR custom_customer_phone LIKE %(txt)s)
        GROUP BY custom_customer_name
        ORDER BY custom_customer_name ASC
        LIMIT 5
    """, {"cash_customer": SHARED_CASH_CUSTOMER_NAME, "txt": like}, as_dict=True)
    if not walkin_rows:
        return rows

    walkin_names = [
        f"{row.name} ({row.phone})" if row.phone else row.name
        for row in walkin_rows
    ]

    # One row per Customer record, always — the shared Cash Customer row just carries the
    # matched walk-in names as its description. Duplicating it per walk-in would break
    # Frappe's link widget, which keys its suggestions by value. caw_payment_dialog.js reads
    # this prefix back to relabel the row with the names alone (WALKIN_DESCRIPTION_PREFIX).
    description = f"{WALKIN_DESCRIPTION_PREFIX}{', '.join(walkin_names)}"
    rows = [row for row in rows if row[0] != SHARED_CASH_CUSTOMER_NAME]
    return [(SHARED_CASH_CUSTOMER_NAME, description)] + rows


# ---------------------------------------------------------------------------
# Stock-in shared helpers
# ---------------------------------------------------------------------------
# Stock-in now goes through the standard Material Request -> Purchase Order ->
# Purchase Receipt flow (see purchase_handler.py for the sheet/piece -> stock
# qty math). What's left here are lookups still shared with the Stock
# Adjustment page (get_stock_entry_options) and ceiling piece-area helpers used
# by both purchase_handler.py and the procurement client script.

STOCK_DEFAULT_WAREHOUSE = "Stores - CA"


def _get_default_stock_company():
    company = frappe.defaults.get_global_default("company")
    if company:
        return company
    companies = frappe.get_all("Company", pluck="name", limit=1)
    return companies[0] if companies else None


def _get_default_receiving_warehouse(company):
    if frappe.db.exists("Warehouse", STOCK_DEFAULT_WAREHOUSE):
        return STOCK_DEFAULT_WAREHOUSE
    wh = frappe.get_all(
        "Warehouse",
        filters={"company": company, "is_group": 0},
        pluck="name",
        order_by="creation asc",
        limit=1,
    )
    return wh[0] if wh else None


@frappe.whitelist()
def get_stock_entry_options():
    """Form data for the Stock Adjustment page: suppliers, receiving warehouses,
    configured glass sheet sizes (size -> sft) and sensible defaults."""
    company = _get_default_stock_company()
    suppliers = frappe.get_all(
        "Supplier",
        fields=["name", "supplier_name"],
        order_by="supplier_name asc",
    )
    warehouses = frappe.get_all(
        "Warehouse",
        filters={"company": company, "is_group": 0, "disabled": 0},
        fields=["name"],
        order_by="name asc",
    )
    sheet_sizes = get_glass_sheet_configs(include_cutoff=0)
    return {
        "company": company,
        "suppliers": suppliers,
        "warehouses": [w["name"] for w in warehouses],
        "default_warehouse": _get_default_receiving_warehouse(company),
        "sheet_sizes": sheet_sizes,
    }


CEILING_DEFAULT_PIECE_AREA = 0.36  # sqm/piece fallback (matches the system-wide Ceiling Configuration default)


def _get_ceiling_piece_area(item_code):
    """Quantity of stock UOM represented by one physical piece of a ceiling item.
    Ceiling Configuration docnames don't reliably match parent_item (some were
    renamed), so this must filter on the parent_item field, not look up by name.
    The 0.36 sqm/piece default only applies to area-based board items (stock UOM
    Square Meter, e.g. AGC/AMC); count-based items (stock UOM Nos, e.g. Wall
    angle, Sub Cross) have no such config and receive 1 piece = 1 Nos."""
    ratio = frappe.db.get_value("Ceiling Configuration", {"parent_item": item_code}, "ratio_4")
    if ratio:
        return flt(ratio)
    stock_uom = frappe.db.get_value("Item", item_code, "stock_uom")
    return CEILING_DEFAULT_PIECE_AREA if stock_uom == "Square Meter" else 1.0


@frappe.whitelist()
def get_ceiling_piece_area(item_code):
    """Whitelisted lookup for the Stock Entry page: sqm represented by one piece
    of the given ceiling item, used to compute qty = pieces * area_per_piece."""
    return _get_ceiling_piece_area(item_code)


def _attach_sales_invoices_to_entries(entries):
    """Enrich Stock Ledger Entry dicts with `sales_invoice` (canonical, singular) and
    `sales_invoices` (the full ordered list, for the ledger's "Date / Invoice" column).

    Resolution order per Stock Entry:
      1. Glass deducted early at JC Operations (remark carries "Row: {quotation_item}"):
         list EVERY invoice that released that quotation row, sourced from CAW Job Card
         Release — the single up-front deduction maps to all partial/final invoices.
      2. Otherwise use the entry's own `custom_sales_invoice` link (stamped at creation for
         invoice-time deductions), which is exact 1-entry-to-1-invoice.
      3. Legacy/un-backfilled fallback: trace remarks → Job Card → its invoices and show
         the newest (the old, approximate behaviour).
    """
    import re
    se_vouchers = list(set(e.voucher_no for e in entries if e.voucher_type == "Stock Entry"))
    if not se_vouchers:
        for e in entries:
            e.sales_invoice = ""
            e.sales_invoices = []
        return

    se_rows = frappe.get_all(
        "Stock Entry",
        filters={"name": ["in", se_vouchers]},
        fields=["name", "remarks", "custom_sales_invoice"],
    )
    se_remarks_map = {r.name: r.remarks or "" for r in se_rows}
    se_field_invoice = {r.name: r.custom_sales_invoice or "" for r in se_rows}

    # Parse Job Card name and (for early-deducted glass) the quotation row from remarks.
    jc_name_pattern = re.compile(r"CAW Job Card:\s*((?:JC|JOB-CARD)-[\w-]+)")
    row_pattern = re.compile(r"Row:\s*([\w-]+)")
    voucher_to_jc = {}
    voucher_to_row = {}
    jc_names = set()
    row_names = set()
    for se_name, remarks in se_remarks_map.items():
        jc_match = jc_name_pattern.search(remarks)
        if jc_match:
            voucher_to_jc[se_name] = jc_match.group(1)
            jc_names.add(jc_match.group(1))
        row_match = row_pattern.search(remarks)
        if row_match:
            voucher_to_row[se_name] = row_match.group(1)
            row_names.add(row_match.group(1))

    # Every invoice that released each early-deducted glass row (quotation_item is a unique
    # child docname, so it alone keys the releases). Ordered oldest → newest, de-duplicated.
    row_to_invoices = {}
    if row_names:
        releases = frappe.get_all(
            "CAW Job Card Release",
            filters={"quotation_item": ["in", list(row_names)], "sales_invoice": ["is", "set"]},
            fields=["quotation_item", "sales_invoice"],
            order_by="creation asc",
        )
        for rel in releases:
            lst = row_to_invoices.setdefault(rel.quotation_item, [])
            if rel.sales_invoice not in lst:
                lst.append(rel.sales_invoice)

    # Legacy fallback: Job Card → its invoices (newest last).
    jc_to_invoices = {}
    if jc_names and frappe.get_meta("Sales Invoice").has_field("custom_source_job_card"):
        invoices = frappe.get_all(
            "Sales Invoice",
            filters={"custom_source_job_card": ["in", list(jc_names)], "docstatus": ["!=", 2]},
            fields=["name", "custom_source_job_card"],
            order_by="creation asc",
        )
        for inv in invoices:
            jc_to_invoices.setdefault(inv.custom_source_job_card, []).append(inv.name)

    for e in entries:
        inv_list = []
        if e.voucher_type == "Stock Entry":
            row = voucher_to_row.get(e.voucher_no)
            field_inv = se_field_invoice.get(e.voucher_no)
            if row and row_to_invoices.get(row):
                inv_list = list(row_to_invoices[row])
                # Keep the stamped canonical invoice first if it isn't already covered.
                if field_inv and field_inv not in inv_list:
                    inv_list.insert(0, field_inv)
            elif field_inv:
                inv_list = [field_inv]
            elif e.voucher_no in voucher_to_jc:
                inv_list = list(jc_to_invoices.get(voucher_to_jc[e.voucher_no], []))
        e.sales_invoices = inv_list
        e.sales_invoice = inv_list[0] if inv_list else ""


def block_glass_stock_reconciliation(doc, method=None):
    """Glass items can't go through the plain Stock Reconciliation doctype: it moves
    Bin.actual_qty directly, leaving the sheet-count ledger (get_glass_stock_ledger,
    reconstructed only from Purchase Receipt / Stock Entry rows) frozen at its old
    value — the SFT balance and the sheet-size breakdown silently go out of sync.
    Glass items must be adjusted through the "Stock Adjustment" page instead, which
    posts the equivalent Stock Entry with matching sheet-size tags.

    Toughened Glass is exempt: it's cut to order rather than sold from a fixed sheet
    catalog, so get_glass_stock_ledger never derives a sheet balance for it in the
    first place (no custom_sheet_size on its Purchase Receipt rows, no "Sheets
    Consumed/Returned" Stock Entry tags) — there's no sheet-count ledger for a plain
    Stock Reconciliation to desync.
    """
    item_codes = list({row.item_code for row in doc.items if row.item_code})
    if not item_codes:
        return

    glass_items = frappe.get_all(
        "Item",
        filters={"name": ["in", item_codes], "item_group": "Glass"},
        fields=["name", "custom_glass_type"],
    )
    glass_items = [d.name for d in glass_items if d.custom_glass_type != "Toughened"]
    if glass_items:
        frappe.throw(
            "Glass items can't be adjusted here — Stock Reconciliation doesn't update "
            "the sheet-size counts and will desync them from the SFT quantity. Use the "
            f"\"Stock Adjustment\" page (/desk/stock_adjustment) instead. Affected item(s): "
            f"{', '.join(glass_items)}."
        )


# Stock was counted afresh on this date: Stock Reconciliations for most items, tagged Stock
# Entries for glass (which cannot be reconciled), all posted on it. Everything before is test
# data, so the Stock Ledger page starts here, with the count as each item's opening balance.
STOCK_START_DATE = "2026-09-30"


def _fold_opening_stock(entries, from_date=None, glass=False):
    """Hide ledger rows before STOCK_START_DATE and fold the rows posted on it (the opening
    count, often an issue + receipt pair per item) into one "Opening Stock" row carrying the
    balance they left. Rows after it pass through unchanged. `entries` must be in posting order.

    The underlying ledger is untouched; this is display only. Deleting the earlier history was
    not an option: the glass count was posted as quantities relative to the balances it left."""
    start = frappe.utils.getdate(STOCK_START_DATE)
    if from_date and frappe.utils.getdate(from_date) > start:
        return [e for e in entries if frappe.utils.getdate(e.posting_date) >= frappe.utils.getdate(from_date)]

    opening = None
    kept = []
    for e in entries:
        posted = frappe.utils.getdate(e.posting_date)
        if posted <= start:
            opening = e  # the last row on or before the start date carries the opening balance
        else:
            kept.append(e)
    if opening is None:
        return kept

    row = frappe._dict(opening)
    row.update({
        "posting_date": start,
        "posting_time": None,
        "voucher_type": "Opening Stock",
        "voucher_no": "",
        "is_opening": 1,
        "actual_qty": opening.qty_after_transaction,
        "sales_invoice": None,
        "sales_invoices": [],
    })
    if glass:
        row.update({"sheets_in": dict(opening.get("sheet_balance") or {}), "sheets_out": {}, "invoice_sft": 0})
    return [row] + kept


STOCK_LEDGER_PAGE_LENGTH = 30


def _page_newest_first(entries, page, page_length):
    """Slice an oldest-first ledger into one newest-first page for the Stock Ledger page's lazy
    loading. Returns (rows, page, page_length, total_count, has_next)."""
    page = max(frappe.utils.cint(page) or 1, 1)
    page_length = min(max(frappe.utils.cint(page_length) or STOCK_LEDGER_PAGE_LENGTH, 1), 100)
    total = len(entries)
    start = (page - 1) * page_length
    newest_first = entries[::-1]
    rows = newest_first[start:start + page_length]
    return rows, page, page_length, total, start + len(rows) < total


@frappe.whitelist()
def get_glass_stock_ledger(item_code, warehouse, from_date=None, to_date=None, summary_only=False, to_time=None, page=None, page_length=None):
    """Reconstruct a running sheet balance alongside the standard SFT balance by parsing
    the underlying Purchase Receipts and Stock Entries for a glass item in a warehouse.

    With `page` the ledger comes back as one newest-first page of `page_length` rows under "rows"
    (the running balances are still built from the full history; the per-row Sales Invoice lookups
    are done for the page only). Without it the whole ledger comes back under "ledger" (export)."""
    if not item_code or not warehouse:
        return []
        
    # We fetch the entire history to accurately compute the running sheets balance from zero,
    # then we slice by date before returning.
    ledger = frappe.get_all(
        "Stock Ledger Entry",
        filters={
            "item_code": item_code,
            "warehouse": warehouse,
            "is_cancelled": 0
        },
        fields=["name", "posting_date", "posting_time", "voucher_type", "voucher_no", "voucher_detail_no", "actual_qty", "qty_after_transaction"],
        order_by="posting_date asc, posting_time asc, creation asc"
    )

    def _rows_for(entry, rows_by_voucher):
        # Each ledger line comes from one row of its voucher, so read only that row's sheets.
        # Reading every row of the item counted a document with two rows of the same glass item
        # (two sheet sizes on one receipt or issue) twice. Older lines without a row link fall
        # back to all the item's rows.
        rows = rows_by_voucher.get(entry.voucher_no, [])
        own = [r for r in rows if r.name == entry.voucher_detail_no]
        return own or rows

    # A Purchase Invoice with Update Stock receives glass directly, with no Purchase Receipt; its
    # item rows carry the same sheet size/pcs fields, so read them the same way.
    pi_names = list(set([e.voucher_no for e in ledger if e.voucher_type == "Purchase Invoice"]))
    pr_names = list(set([e.voucher_no for e in ledger if e.voucher_type == "Purchase Receipt"]))
    se_names = list(set([e.voucher_no for e in ledger if e.voucher_type == "Stock Entry"]))
    
    pr_items = {}
    if pr_names:
        pr_rows = frappe.get_all(
            "Purchase Receipt Item",
            filters={"parent": ["in", pr_names], "item_code": item_code},
            fields=["name", "parent", "custom_sheet_size", "custom_sheet_pcs", "custom_rejected_pcs", "warehouse", "rejected_warehouse"]
        )
        for r in pr_rows:
            pr_items.setdefault(r.parent, []).append(r)
            
    if pi_names:
        pi_rows = frappe.get_all(
            "Purchase Invoice Item",
            filters={"parent": ["in", pi_names], "item_code": item_code},
            fields=["name", "parent", "custom_sheet_size", "custom_sheet_pcs", "custom_rejected_pcs", "warehouse", "rejected_warehouse"]
        )
        for r in pi_rows:
            pr_items.setdefault(r.parent, []).append(r)

    se_items = {}
    if se_names:
        se_rows = frappe.get_all(
            "Stock Entry Detail",
            filters={"parent": ["in", se_names], "item_code": item_code},
            fields=["name", "parent", "description"]
        )
        for r in se_rows:
            se_items.setdefault(r.parent, []).append(r)
            
    sheet_balance = {}
    balance_as_of = {}
    result = []

    def _within_to_date(entry):
        """On or before to_date; with to_time, a same-day entry must also be at or before it."""
        if not to_date:
            return True
        if str(entry.posting_date) != str(to_date) or not to_time:
            return str(entry.posting_date) <= str(to_date)
        return frappe.utils.to_timedelta(entry.posting_time) <= frappe.utils.to_timedelta(to_time)

    is_laminated = frappe.db.get_value("Item", item_code, "custom_glass_type") == "Laminated"
    
    for entry in ledger:
        sheets_in = {}
        sheets_out = {}
        entry_invoice_sft = 0.0
        
        if entry.voucher_type == "Stock Entry":
            rows = _rows_for(entry, se_items)
            for r in rows:
                desc = r.description or ""
                import re
                match = re.search(r"Invoice SFT:\s*([\d\.]+)", desc)
                if match:
                    entry_invoice_sft += frappe.utils.flt(match.group(1))

        if not is_laminated:
            if entry.voucher_type in ("Purchase Receipt", "Purchase Invoice"):
                rows = _rows_for(entry, pr_items)
                for r in rows:
                    size = (r.custom_sheet_size or "").strip()
                    pcs = frappe.utils.flt(r.custom_sheet_pcs)
                    # A receipt with rejected sheets posts two ledger lines for the one row: the
                    # accepted sheets into the row's warehouse and the rejected ones into its
                    # Rejected Warehouse. Each warehouse's ledger counts only its own share.
                    if r.rejected_warehouse and r.rejected_warehouse != r.warehouse and r.rejected_warehouse == warehouse:
                        pcs = frappe.utils.flt(r.custom_rejected_pcs)
                    if size and pcs > 0:
                        sheets_in[size] = sheets_in.get(size, 0) + pcs
                        sheet_balance[size] = sheet_balance.get(size, 0) + pcs
                        
            elif entry.voucher_type == "Stock Entry":
                rows = _rows_for(entry, se_items)
                for r in rows:
                    desc = r.description or ""
                    if "Sheets Consumed: " in desc:
                        idx = desc.find("Sheets Consumed: ") + len("Sheets Consumed: ")
                        raw_json = desc[idx:].strip()
                        if "\n" in raw_json:
                            raw_json = raw_json.split("\n")[0].strip()
                        try:
                            import json
                            sheets_data = json.loads(raw_json)
                            if isinstance(sheets_data, list):
                                for s in sheets_data:
                                    size = str(s.get("size") or "").strip()
                                    pcs = frappe.utils.flt(s.get("pcs"))
                                    if size and pcs > 0:
                                        sheets_out[size] = sheets_out.get(size, 0) + pcs
                                        sheet_balance[size] = sheet_balance.get(size, 0) - pcs
                        except Exception:
                            pass
                    if "Sheets Returned: " in desc:
                        # Written by invoice-edit corrective Material Receipts —
                        # symmetric to Sheets Consumed, restores the derived balance.
                        idx = desc.find("Sheets Returned: ") + len("Sheets Returned: ")
                        raw_json = desc[idx:].strip()
                        if "\n" in raw_json:
                            raw_json = raw_json.split("\n")[0].strip()
                        try:
                            import json
                            sheets_data = json.loads(raw_json)
                            if isinstance(sheets_data, list):
                                for s in sheets_data:
                                    size = str(s.get("size") or "").strip()
                                    pcs = frappe.utils.flt(s.get("pcs"))
                                    if size and pcs > 0:
                                        sheets_in[size] = sheets_in.get(size, 0) + pcs
                                        sheet_balance[size] = sheet_balance.get(size, 0) + pcs
                        except Exception:
                            pass
        
        sheet_balance_clean = {k: v for k, v in sheet_balance.items() if abs(v) > 0.0001}
        if _within_to_date(entry):
            balance_as_of = dict(sheet_balance_clean)

        entry.sheets_in = sheets_in
        entry.sheets_out = sheets_out
        entry.sheet_balance = dict(sheet_balance_clean) # copy
        entry.invoice_sft = entry_invoice_sft
        
        # Only include in result if it falls before the requested end date; the start of the range
        # (and the 30 Sep opening) is applied by _fold_opening_stock below.
        if not summary_only and _within_to_date(entry):
            result.append(entry)

    if summary_only:
        # The stock overview needs only the closing sheet counts: skip the opening fold and the
        # per-entry Sales Invoice lookups, which dominate the cost of the full ledger.
        # With a to_date this is the balance after the last entry on or before it (the sheet
        # ledger is always rebuilt from the full history, so the date only picks the point).
        return {"final_sheet_balance": balance_as_of}

    result = _fold_opening_stock(result, from_date=from_date, glass=True)

    total_invoice_sft = sum(e.invoice_sft for e in result)

    # Also return the final sheet balance for the summary cards
    final_balance = {k: v for k, v in sheet_balance.items() if abs(v) > 0.0001}

    if page not in (None, ""):
        rows, page, page_length, total_count, has_next = _page_newest_first(result, page, page_length)
        _attach_sales_invoices_to_entries(rows)
        return {
            "rows": rows,
            "page": page,
            "page_length": page_length,
            "total_count": total_count,
            "has_next": has_next,
            "final_sheet_balance": final_balance,
            "final_sft_balance": ledger[-1].qty_after_transaction if ledger else 0,
            "is_laminated": is_laminated,
            "total_invoice_sft": total_invoice_sft,
        }

    # Enrich entries with linked Sales Invoice
    _attach_sales_invoices_to_entries(result)

    return {
        "ledger": result,
        "final_sheet_balance": final_balance,
        "final_sft_balance": ledger[-1].qty_after_transaction if ledger else 0,
        "is_laminated": is_laminated,
        "total_invoice_sft": total_invoice_sft
    }


@frappe.whitelist()
def get_category_stock_balance(item_group=None, warehouse=None, search=None, page=None, page_length=None):
    """Return current stock balances for all items in a given Item Group (product category).
    If no item_group is supplied, return balances for ALL items.
    Optionally filter by warehouse.

    With `page` (Stock Ledger page) the balances are filtered by `search` (item code or name) and
    returned 30 at a time as {rows, page, page_length, total_count, has_next}; the glass sheet
    balances, the slow part, are only worked out for that page. Without it every balance comes
    back as a list (Excel export).
    """
    paged = page not in (None, "")
    page_no = max(frappe.utils.cint(page) or 1, 1) if paged else 1
    page_size = min(max(frappe.utils.cint(page_length) or STOCK_LEDGER_PAGE_LENGTH, 1), 100)

    def _empty():
        return _items_page_result([], page_no, page_size, 0) if paged else []

    filters = {"actual_qty": ["!=", 0]}
    needle = (search or "").strip()
    if item_group or (paged and needle):
        item_filters = {"item_group": item_group} if item_group else {}
        item_or_filters = None
        if paged and needle:
            like = f"%{needle}%"
            item_or_filters = {"name": ["like", like], "item_name": ["like", like]}
        items = frappe.get_all("Item", filters=item_filters, or_filters=item_or_filters, pluck="name")
        if not items:
            return _empty()
        filters["item_code"] = ["in", items]
    if warehouse:
        filters["warehouse"] = warehouse

    total_count = 0
    list_args = {"limit_page_length": 0}
    if paged:
        total_count = frappe.db.count("Bin", filters)
        list_args = {"start": (page_no - 1) * page_size, "page_length": page_size}

    bins = frappe.get_all(
        "Bin",
        filters=filters,
        fields=["item_code", "warehouse", "actual_qty", "stock_uom"],
        order_by="item_code asc, warehouse asc",
        **list_args
    )

    # Enrich with item_name and item_group
    item_codes = list(set([b.item_code for b in bins]))
    item_map = {}
    if item_codes:
        item_fields = ["name", "item_name", "item_group"]
        item_fields += [f for f in ("custom_glass_type", "custom_print_uom") if _item_has_field(f)]
        item_list = frappe.get_all("Item", filters={"name": ["in", item_codes]}, fields=item_fields)
        item_map = {i.name: i for i in item_list}

    from crystal_alluminium_works.create_print_format import get_print_uom

    for b in bins:
        item = item_map.get(b.item_code, {})
        b.item_name = item.get("item_name", b.item_code)
        b.item_group = item.get("item_group", "")
        b.display_qty = flt(b.actual_qty)
        b.display_uom = get_print_uom(b.item_code, b.item_group, b.stock_uom, item.get("custom_print_uom"))
        if b.item_group == "Glass":
            glass_data = get_glass_stock_ledger(b.item_code, b.warehouse, summary_only=True)
            b.sheet_balance = glass_data.get("final_sheet_balance", {})
            # Ordinary glass is held in sheets; laminated and toughened glass are made to order
            # and stay in square feet.
            glass_type = _infer_glass_type(b.item_code, b.item_name, item.get("custom_glass_type"))
            if glass_type == "Ordinary" or (glass_type == "Ready Laminated" and b.sheet_balance):
                b.in_sheets = True
                b.display_qty = sum(flt(pcs) for pcs in b.sheet_balance.values())
                b.display_uom = "sheets"

    return _items_page_result(bins, page_no, page_size, total_count) if paged else bins


@frappe.whitelist()
def get_standard_stock_ledger(item_code, warehouse=None, from_date=None, to_date=None, page=None, page_length=None):
    """Return chronological Stock Ledger Entry records for any item (non-glass standard view).
    Returns a list of dicts with posting_date, posting_time, voucher_type, voucher_no,
    actual_qty, qty_after_transaction, stock_uom.

    With `page` it returns one newest-first page of `page_length` rows instead (see
    _page_newest_first) plus the closing balance and the total row count.
    """
    if not item_code:
        return {"rows": [], "page": 1, "page_length": STOCK_LEDGER_PAGE_LENGTH, "total_count": 0,
                "has_next": False, "current_balance": 0, "uom": ""} if page not in (None, "") else []

    filters = {
        "item_code": item_code,
        "is_cancelled": 0
    }
    if warehouse:
        filters["warehouse"] = warehouse
    # The start of the range is applied by _fold_opening_stock, which needs the rows before it
    # to build the opening balance.
    if to_date:
        filters["posting_date"] = ["<=", to_date]

    entries = frappe.get_all(
        "Stock Ledger Entry",
        filters=filters,
        fields=[
            "posting_date", "posting_time", "voucher_type", "voucher_no",
            "actual_qty", "qty_after_transaction", "stock_uom",
            "incoming_rate", "valuation_rate"
        ],
        order_by="posting_date asc, posting_time asc, creation asc",
        limit_page_length=0
    )
    entries = _fold_opening_stock(entries, from_date=from_date)

    # A Stock Reconciliation posts its ledger line with actual_qty 0 and only the new
    # qty_after_transaction, so the movement would read "0.00" while the balance jumps
    # (28 -> 50). Show the real change: this balance minus the one before it.
    prev_balance = None
    for entry in entries:
        balance = flt(entry.get("qty_after_transaction"))
        if entry.get("voucher_type") == "Stock Reconciliation" and prev_balance is not None and not flt(entry.get("actual_qty")):
            entry["actual_qty"] = balance - prev_balance
        prev_balance = balance

    if page not in (None, ""):
        rows, page, page_length, total_count, has_next = _page_newest_first(entries, page, page_length)
        _attach_sales_invoices_to_entries([e for e in rows if not e.get("is_opening")])
        return {
            "rows": rows,
            "page": page,
            "page_length": page_length,
            "total_count": total_count,
            "has_next": has_next,
            "current_balance": flt(entries[-1].get("qty_after_transaction")) if entries else 0,
            "uom": (entries[0].get("stock_uom") or "") if entries else "",
        }

    # Enrich entries with linked Sales Invoice
    _attach_sales_invoices_to_entries([e for e in entries if not e.get("is_opening")])

    return entries


@frappe.whitelist(methods=["GET"])
def download_stock_ledger_xlsx(item_code=None, item_group=None, warehouse=None,
                               from_date=None, to_date=None, search=None):
    """Excel export of the Stock Ledger page, mirroring whatever view it is showing:
    the stock balances list when no item is picked, otherwise that item's ledger
    (glass items get the sheet-tracking columns)."""
    def sheets(d):
        return "; ".join(f"{k}: {v}" for k, v in (d or {}).items())

    def invoices(row):
        return ", ".join(row.get("sales_invoices") or ([row["sales_invoice"]] if row.get("sales_invoice") else []))

    def day(value):
        return frappe.utils.formatdate(value) if value else ""

    if not item_code:
        needle = (search or "").strip().lower()
        data = [
            b for b in get_category_stock_balance(item_group or None, warehouse or None)
            if not needle or needle in (b.item_code or "").lower() or needle in (b.item_name or "").lower()
        ]
        rows = [["Item Code", "Item Name", "Category", "Warehouse", "Stock Balance", "UOM",
                 "Glass SFT", "Sheets by Size"]]
        rows += [[
            b.item_code, b.item_name, b.item_group, b.warehouse, b.display_qty, b.display_uom,
            flt(b.actual_qty) if b.get("in_sheets") else "",
            sheets(b.sheet_balance) if b.get("in_sheets") else "",
        ] for b in data]
        return _stream_xlsx_file("Stock_Balances", rows)

    group = frappe.db.get_value("Item", item_code, "item_group")
    if group == "Glass":
        if not warehouse:
            frappe.throw(frappe._("Please select a Warehouse for the glass ledger."))
        result = get_glass_stock_ledger(item_code, warehouse, from_date or None, to_date or None)
        with_sheets = not result.get("is_laminated")
        header = ["Date", "Time", "Voucher Type", "Voucher No", "Sales Invoices",
                  "SFT In/Out", "Invoice SFT", "Balance (SFT)"]
        if with_sheets:
            header += ["Sheets In", "Sheets Out", "Running Sheet Balance"]
        rows = [header]
        for r in reversed(result.get("ledger") or []):
            line = [
                day(r.get("posting_date")), str(r.get("posting_time") or "")[:8],
                "Opening" if r.get("is_opening") else r.get("voucher_type"),
                "Counted 30-09-2026" if r.get("is_opening") else r.get("voucher_no"),
                invoices(r), flt(r.get("actual_qty")), flt(r.get("invoice_sft")) or "",
                flt(r.get("qty_after_transaction")),
            ]
            if with_sheets:
                line += [sheets(r.get("sheets_in")), sheets(r.get("sheets_out")), sheets(r.get("sheet_balance"))]
            rows.append(line)
        return _stream_xlsx_file(f"Glass_Stock_Ledger_{item_code}", rows)

    entries = get_standard_stock_ledger(item_code, warehouse or None, from_date or None, to_date or None)
    rows = [["Date", "Voucher Type", "Voucher No", "Sales Invoices", "Qty In/Out", "Balance"]]
    for r in reversed(entries):
        rows.append([
            day(r.get("posting_date")),
            "Opening" if r.get("is_opening") else r.get("voucher_type"),
            "Counted 30-09-2026" if r.get("is_opening") else r.get("voucher_no"),
            invoices(r), flt(r.get("actual_qty")), flt(r.get("qty_after_transaction")),
        ])
    return _stream_xlsx_file(f"Stock_Ledger_{item_code}", rows)


@frappe.whitelist()
def get_jc_operations_locked_items(job_card_name):
    """Item codes on this Job Card whose JC Operations stock entry is already posted — the
    Repack (Laminated) or Deduction (Resized) that save_jc_operations_consumption creates.

    That save posts each row's stock entry once and skips the row on every later save, so a
    Glass Consumed entry changed or removed afterwards would no longer match the stock actually
    deducted. The JC Operations modal locks those entries instead of letting them drift."""
    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    job_card.check_permission("read")
    if not job_card.quotation:
        return []

    locked = set()
    for row in frappe.get_all(
        "Quotation Item",
        filters={"parent": job_card.quotation},
        fields=["name", "item_code", "custom_product_category", "custom_glass_sale_mode", "custom_sheet_size"],
    ):
        # Matches both "Repacked for CAW Job Card: …" and "Deducted for CAW Job Card: …".
        if frappe.db.exists(
            "Stock Entry",
            {"remarks": ["like", f"%for CAW Job Card: {job_card.name} Row: {row.name}%"], "docstatus": 1},
        ):
            # Sheet-mode rows are keyed apart from cut glass of the same code (jc_produce_key in
            # job_card_detail.js), so locking one never locks the other.
            locked.add(
                f"{row.item_code}::sheet::{row.custom_sheet_size}" if _is_tracked_sheet_row(row) else row.item_code
            )
    return sorted(locked)


@frappe.whitelist()
def save_jc_operations_consumption(job_card_name, consumption_json, confirm_shortage=0):
    """Save the sheet consumption JSON on the Job Card and automatically trigger
    repacks in the background for any Laminated Glass rows that haven't been repacked yet.

    Raw glass short in the store is a warning, not a block: the first call saves nothing and
    returns {"shortfalls": [...]}; called again with confirm_shortage=1 it posts anyway (negative
    stock is allowed) and leaves a comment on the Job Card naming who confirmed which shortage.
    """
    import json

    job_card = frappe.get_doc("CAW Job Card", job_card_name)
    _assert_job_card_not_frozen(job_card)

    consumption = _normalize_cutoff_sheets(json.loads(consumption_json or "{}"))
    consumption_json = json.dumps(consumption)

    if not job_card.quotation:
        frappe.db.set_value("CAW Job Card", job_card_name, "custom_sheet_consumption_json", consumption_json)
        return {"saved": True}

    quotation_doc = frappe.get_doc("Quotation", job_card.quotation)
    
    company = _get_default_stock_company()
    warehouse = _get_default_receiving_warehouse(company)
    configs = get_glass_sheet_configs()

    cutoff_rows, pending = [], []
    for row in quotation_doc.items:
        if getattr(row, "custom_auto_generated", 0):
            continue
            
        glass_type = frappe.db.get_value("Item", row.item_code, "custom_glass_type")
        sale_mode = getattr(row, "custom_glass_sale_mode", "")
        
        is_laminated = (glass_type == "Laminated")
        # Sheet-mode glass recorded here was cut from another sheet because its own size
        # was out of stock: deduct the sheets actually cut, the same way as cut-size glass.
        is_resized_or_custom = (sale_mode in ("Resized", "Custom")) or (
            not is_laminated and _is_tracked_sheet_row(row)
        )
        
        if not is_laminated and not is_resized_or_custom:
            continue
            
        row_consumption = consumption.get(row.name, [])
        if not row_consumption:
            continue

        if is_laminated and not _laminated_code_has_sheets(quotation_doc, row.item_code, consumption):
            cutoff_rows.append(row)
            continue

        # Check if we already created a repack or deduction for this row
        if is_laminated:
            se_exists = frappe.db.exists(
                "Stock Entry",
                {
                    "remarks": ["like", f"%Repacked for CAW Job Card: {job_card.name} Row: {row.name}%"],
                    "docstatus": 1
                }
            )
        else:
            se_exists = frappe.db.exists(
                "Stock Entry",
                {
                    "remarks": ["like", f"%Deducted for CAW Job Card: {job_card.name} Row: {row.name}%"],
                    "docstatus": 1
                }
            )
        if se_exists:
            continue
            
        sft_qty = 0
        for sheet in row_consumption:
            sft_qty += _consumed_sheet_qty(sheet, configs, row.item_code)
            
        if sft_qty <= 0.0001:
            continue

        pending.append((row, is_laminated, row_consumption))

    # Raw component stock sufficiency, summed per item over everything this save deducts.
    shortfalls = _jc_operations_shortfalls(pending, configs, warehouse)
    if shortfalls and not frappe.utils.cint(confirm_shortage):
        return {"shortfalls": shortfalls, "warehouse": warehouse}

    frappe.db.set_value("CAW Job Card", job_card_name, "custom_sheet_consumption_json", consumption_json)

    for row in cutoff_rows:
        _create_cutoff_laminated_receipt(job_card.name, quotation_doc, row, consumption, warehouse, company)

    for row, is_laminated, row_consumption in pending:
        if not is_laminated and getattr(row, "custom_glass_sale_mode", "") == "Sheet":
            # What is still to go out of this row — earlier releases deducted their own sheets.
            remaining_pcs = _get_partial_row_native_full(row) - frappe.utils.flt(row.custom_collected_qty)
            total_sft = _native_release_qty_to_sft(row, max(remaining_pcs, 0))
        else:
            total_sft = frappe.utils.flt(row.custom_area_sqft) * frappe.utils.flt(row.qty)
        
        if is_laminated:
            # Execute repack (consumes raw glass, produces laminated). The modal puts every sheet
            # typed for a code on its first row and a Cutoffs placeholder on the rest, so this one
            # repack makes the laminated glass for all of them: row.name is deducted just below,
            # the others when they are released.
            produced_sft = total_sft + sum(
                _native_release_qty_to_sft(other, _get_partial_row_native_full(other))
                for other in _laminated_rows_covered_by(quotation_doc, row, consumption)
            )
            _create_composite_repack_entry(
                row.item_code, row_consumption, produced_sft, warehouse, company, job_card.name, row.name, configs
            )
            # Execute immediate stock deduction for Laminated Glass (via Material Issue)
            # This makes it behave identically to Cut/Resized glass and appear on the ledger right away.
            _create_glass_deduction_stock_entry_for_row(
                row.item_code, total_sft, warehouse, company, job_card.name, row.name, None, total_sft
            )
        else:
            # Execute immediate stock deduction for Resized/Cut Glass (via Material Issue)
            # Group sheets by item_consumed
            sheets_by_item = {}
            for sheet in row_consumption:
                itm = sheet.get("item_consumed") or row.item_code
                if itm not in sheets_by_item:
                    sheets_by_item[itm] = []
                sheets_by_item[itm].append(sheet)
                
            for itm, itm_sheets in sheets_by_item.items():
                itm_sft_release_qty = 0
                for sheet in itm_sheets:
                    itm_sft_release_qty += _consumed_sheet_qty(sheet, configs, itm)
                
                if itm_sft_release_qty > 0.0001:
                    _create_glass_deduction_stock_entry_for_row(
                        itm, itm_sft_release_qty, warehouse, company, job_card.name, row.name, json.dumps(itm_sheets), total_sft
                    )

    if shortfalls:
        sft = lambda value: f"{flt(value):,.2f}".rstrip("0").rstrip(".")
        details = "; ".join(
            f"{s['item']} needed {sft(s['needed'])} sft, had {sft(s['available'])} sft" for s in shortfalls
        )
        job_card.add_comment("Comment", f"Saved with low stock, confirmed by {frappe.session.user}: {details}.")
    return {"saved": True}


def _jc_operations_shortfalls(pending, configs, warehouse):
    """Raw glass items the pending JC Operations rows would take below zero, as
    [{"item", "needed", "available"}]. Cutoffs deduct nothing and are left out."""
    needed = {}
    for row, _is_laminated, row_consumption in pending:
        for sheet in row_consumption:
            if _is_cutoff_sheet(sheet):
                continue
            # Same fallback as the deduction: a Resized sheet with no item is the row's own glass.
            item = sheet.get("item_consumed") or row.item_code
            needed[item] = needed.get(item, 0) + _consumed_sheet_qty(sheet, configs, row.item_code)

    shortfalls = []
    for item, qty in needed.items():
        available = frappe.utils.flt(
            frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "actual_qty") or 0
        )
        if available + 0.0001 < qty:
            shortfalls.append({"item": item, "needed": round(qty, 4), "available": available})
    return shortfalls

def _laminated_rows_covered_by(quotation_doc, primary_row, consumption):
    """The other rows of primary_row's laminated code whose JC Operations entry is only the
    Cutoffs placeholder: their glass comes out of primary_row's repack."""
    return [
        other for other in quotation_doc.items
        if other.name != primary_row.name
        and other.item_code == primary_row.item_code
        and not getattr(other, "custom_auto_generated", 0)
        and consumption.get(other.name)
        and all(_is_cutoff_sheet(sheet) for sheet in consumption[other.name])
    ]


def _laminated_code_has_sheets(quotation_doc, item_code, consumption):
    """True when JC Operations logged at least one real (non-Cutoffs) sheet for this code."""
    return any(
        not _is_cutoff_sheet(sheet)
        for row in quotation_doc.items
        if row.item_code == item_code
        for sheet in consumption.get(row.name) or []
    )


def _cutoff_laminated_receipt_marker(job_card_name, item_code):
    return f"Made from Cutoffs for CAW Job Card: {job_card_name} Row: % ({item_code})"


def _create_cutoff_laminated_receipt(job_card_name, quotation_doc, row, consumption, warehouse, company, posting=None, qty=None):
    """A laminated code made only from Cutoffs deducts no raw glass and so gets no repack, but
    its rows are still deducted at release. Receive the code's laminated area once, at zero
    cost (scrap carries none), so they have stock to come out of. posting = (date, time) to
    backdate it; qty overrides the code's area. Returns the Stock Entry name, or None if the
    code already has one."""
    if frappe.db.exists(
        "Stock Entry",
        {"remarks": ["like", _cutoff_laminated_receipt_marker(job_card_name, row.item_code)], "docstatus": 1},
    ):
        return None
    if qty is None:
        qty = sum(
            _native_release_qty_to_sft(item, _get_partial_row_native_full(item))
            for item in quotation_doc.items
            if item.item_code == row.item_code
            and not getattr(item, "custom_auto_generated", 0)
            and consumption.get(item.name)
        )
    qty = round(flt(qty), 4)
    if qty <= 0.0001:
        return None

    entry = frappe.new_doc("Stock Entry")
    entry.stock_entry_type = "Material Receipt"
    entry.company = company
    if posting:
        entry.set_posting_time = 1
        entry.posting_date, entry.posting_time = posting
    entry.remarks = f"Made from Cutoffs for CAW Job Card: {job_card_name} Row: {row.name} ({row.item_code})"
    entry.append("items", {
        "item_code": row.item_code,
        "t_warehouse": warehouse,
        "qty": qty,
        "basic_rate": 0,
        "allow_zero_valuation_rate": 1,
    })
    entry.flags.ignore_permissions = True
    entry.insert()
    entry.submit()
    return entry.name


def _create_composite_repack_entry(laminated_item, row_consumption, sft_qty_from_quotation, warehouse, company, job_card_name, row_name, configs):
    import json
    entry = frappe.new_doc("Stock Entry")
    entry.stock_entry_type = "Repack"
    entry.company = company
    entry.remarks = f"Repacked for CAW Job Card: {job_card_name} Row: {row_name}"
    
    # Consumed items (Ordinary / Ready Laminated)
    for sheet in row_consumption:
        if _is_cutoff_sheet(sheet):
            # Cutoffs are unmeasured scrap logged for traceability only — never
            # deducted, so they don't get a Stock Entry line here.
            continue

        comp_item = sheet.get("item_consumed")
        size = sheet.get("size")
        pcs = frappe.utils.flt(sheet.get("pcs"))
        sft_per_sheet = next((frappe.utils.flt(c.get("sft")) for c in configs if c.get("size") == size), 0)
        needed = round(sft_per_sheet * pcs, 4)
        if needed <= 0.0001:
            continue

        entry.append("items", {
            "item_code": comp_item,
            "s_warehouse": warehouse,
            "qty": needed,
            "description": f"Sheets Consumed: {json.dumps([{'size': size, 'pcs': pcs}])}"
        })
        
    # Produced item (Laminated Glass) - capturing only SFT
    entry.append("items", {
        "item_code": laminated_item,
        "t_warehouse": warehouse,
        "qty": round(frappe.utils.flt(sft_qty_from_quotation), 4)
    })
    
    entry.flags.ignore_permissions = True
    entry.insert()
    entry.submit()
    return entry.name


@frappe.whitelist()
def get_item_stock_balance(item_code):
    """Retrieve the current stock balance for an item across all warehouses.
    For standard Glass items, return sheet balances. For others, return quantities."""
    if not item_code:
        return []
        
    # Get item group and custom glass type
    item_info = frappe.db.get_value("Item", item_code, ["item_group", "custom_glass_type", "stock_uom"], as_dict=True)
    if not item_info:
        return []
        
    item_group = item_info.item_group
    is_glass = (item_group == "Glass")
    is_laminated = is_glass and (item_info.custom_glass_type == "Laminated")
    stock_uom = item_info.stock_uom or "Nos"
    
    # Query tabBin for all warehouses with non-zero stock
    bins = frappe.get_all(
        "Bin",
        filters={"item_code": item_code, "actual_qty": ["!=", 0]},
        fields=["warehouse", "actual_qty"]
    )
    
    return [
        _build_stock_balance_row(item_code, b.warehouse, b.actual_qty, is_glass, is_laminated, stock_uom)
        for b in bins
    ]


def _build_stock_balance_row(item_code, warehouse, actual_qty, is_glass, is_laminated, stock_uom):
    """Format one warehouse's balance for an item.

    Standard (non-laminated) Glass is reported as physical sheet counts per size,
    reconstructed from the ledger; everything else as plain qty in its stock UOM."""
    actual_qty = frappe.utils.flt(actual_qty)

    if is_glass and not is_laminated:
        # Reconstruct glass sheet balance for this warehouse
        try:
            ledger_data = get_glass_stock_ledger(item_code, warehouse)
            sheet_bal = ledger_data.get("final_sheet_balance") if isinstance(ledger_data, dict) else {}
        except Exception:
            sheet_bal = {}

        # Format sheet balance string
        if sheet_bal:
            sheet_strs = [f"{size}: {int(pcs)} pcs" for size, pcs in sheet_bal.items()]
            bal_str = ", ".join(sheet_strs)
        else:
            bal_str = f"0 sheets ({round(actual_qty, 2)} SFT)"

        return {
            "warehouse": warehouse,
            "balance": bal_str,
            "qty": actual_qty,
            "uom": "SFT",
            "sheet_bal": sheet_bal
        }

    return {
        "warehouse": warehouse,
        "balance": f"{round(actual_qty, 2)} {stock_uom}",
        "qty": actual_qty,
        "uom": stock_uom
    }


@frappe.whitelist()
def get_items_stock_balances(item_codes):
    """Bulk variant of get_item_stock_balance for list views.

    Returns {item_code: [balance rows]} using the same per-category rules, but
    with the Item and Bin lookups batched into one query each."""
    if isinstance(item_codes, str):
        item_codes = json.loads(item_codes)
    item_codes = [c for c in (item_codes or []) if c]
    if not item_codes:
        return {}

    item_fields = ["name", "item_group", "stock_uom"]
    has_glass_type = _item_has_field("custom_glass_type")
    if has_glass_type:
        item_fields.append("custom_glass_type")

    item_info = {
        i.name: i
        for i in frappe.get_all("Item", filters={"name": ["in", item_codes]}, fields=item_fields)
    }

    bins = frappe.get_all(
        "Bin",
        filters={"item_code": ["in", item_codes], "actual_qty": ["!=", 0]},
        fields=["item_code", "warehouse", "actual_qty"]
    )

    balances = {code: [] for code in item_codes}
    for b in bins:
        info = item_info.get(b.item_code)
        if not info:
            continue

        is_glass = info.item_group == "Glass"
        is_laminated = is_glass and has_glass_type and info.get("custom_glass_type") == "Laminated"
        balances[b.item_code].append(
            _build_stock_balance_row(
                b.item_code, b.warehouse, b.actual_qty, is_glass, is_laminated, info.stock_uom or "Nos"
            )
        )

    return balances


