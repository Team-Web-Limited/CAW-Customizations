"""Money leaving the M-Pesa Paybill, worked out from Safaricom's customer-payment callbacks.

Every C2B confirmation carries the paybill balance after that payment. If the balance is lower
than "previous balance + this payment", money left in between. That gives the net amount and a
time window, never the recipient or reference, and nothing shows until the next customer pays.

The report reads only. The one write is create_draft_transfer, which saves a draft Payment
Entry for an accountant to check and submit."""

from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.utils import flt, getdate

C2B_DOCTYPE = "Mpesa C2B Payment Register"
PAYBILL_MODES = ("Mpesa-Crystal Paybill", "Paybill")

# Amounts within this are the same money.
TOLERANCE = 1
# An entry may be dated a day either side of the window Safaricom shows.
DATE_SLACK = timedelta(days=1)
# How far from the window, and from the amount, the draft dialog looks for a possible duplicate.
SIMILAR_DAYS = timedelta(days=7)
SIMILAR_AMOUNT = 0.05

RECORDED = "Recorded"
DUPLICATE = "Recorded more than once"
DRAFT_ONLY = "Draft only"
NOT_RECORDED = "Not recorded"
NO_WITHDRAWAL = "No matching withdrawal"
NOT_YET_VISIBLE = "Not yet visible"
EXTRA_MONEY = "Money in without a callback"


def _balance(value):
	try:
		return float(str(value).replace(",", ""))
	except ValueError:
		return None


def _time(value):
	try:
		return datetime.strptime(str(value), "%Y%m%d%H%M%S")
	except ValueError:
		return None


def find_movements(callbacks):
	"""Compare each callback's balance with the one before it.

	callbacks: dicts with transid, transtime, transamount, orgaccountbalance, businessshortcode.
	Returns (drops, rises, latest), latest being {shortcode: (time, balance)}."""
	rows, seen = [], set()
	for row in callbacks:
		time = _time(row.get("transtime"))
		if not time or row.get("transid") in seen:
			continue
		seen.add(row.get("transid"))
		balance = _balance(row.get("orgaccountbalance"))
		rows.append((row.get("businessshortcode") or "", time, balance, row))

	# Within one second the smaller balance came first: each payment only adds to it.
	rows.sort(key=lambda r: (r[0], r[1], r[2] or 0))

	drops, rises, latest = [], [], {}
	unbalanced = 0  # payments received on rows that carried no balance
	for shortcode, time, balance, row in rows:
		previous = latest.get(shortcode)
		if balance is None:
			if previous:
				unbalanced += flt(row.get("transamount"))
			continue
		if previous:
			out = round(previous[1] + unbalanced + flt(row.get("transamount")) - balance, 2)
			movement = {
				"from_time": previous[0],
				"to_time": time,
				"amount": abs(out),
				"balance_before": previous[1],
				"balance_after": balance,
				"transid": row.get("transid"),
			}
			if out >= TOLERANCE:
				drops.append(movement)
			elif out <= -TOLERANCE:
				rises.append(movement)
		latest[shortcode] = (time, balance)
		unbalanced = 0

	return drops, rises, latest


def _fits(drop, entry):
	return (
		abs(drop["amount"] - entry["amount"]) < TOLERANCE
		and drop["from_time"].date() - DATE_SLACK <= entry["date"] <= drop["to_time"].date() + DATE_SLACK
	)


def match_entries(drops, entries):
	"""Pair each drop with the vouchers that took that money out of the Paybill account.

	entries: dicts with voucher_type, voucher_no, date, amount, docstatus.
	Sets drop["status"] and drop["entries"]; returns the entries no drop accounts for."""
	free = sorted(entries, key=lambda e: (e["date"], e["voucher_no"]))

	def take(drop, docstatus):
		fits = [e for e in free if e["docstatus"] == docstatus and _fits(drop, e)]
		if not fits:
			return None
		best = min(fits, key=lambda e: abs((e["date"] - drop["to_time"].date()).days))
		free.remove(best)
		return best

	# Every drop gets one entry before any is counted as a duplicate, so two genuine
	# withdrawals of the same amount are not reported as one recorded twice.
	for drop in drops:
		entry = take(drop, 1)
		drop["entries"] = [entry] if entry else []

	for drop in drops:
		if drop["entries"]:
			while extra := take(drop, 1):
				drop["entries"].append(extra)
			drop["status"] = DUPLICATE if len(drop["entries"]) > 1 else RECORDED
		else:
			draft = take(drop, 0)
			drop["entries"] = [draft] if draft else []
			drop["status"] = DRAFT_ONLY if draft else NOT_RECORDED

	return free


def _ledger_entries(account):
	"""Vouchers crediting the account: posted ones from the ledger, plus draft Payment Entries."""
	posted = frappe.db.sql(
		"""select voucher_type, voucher_no, posting_date as date, sum(credit) as amount, 1 as docstatus
		from `tabGL Entry`
		where account = %s and is_cancelled = 0 and credit > 0
		group by voucher_type, voucher_no, posting_date""",
		account,
		as_dict=True,
	)
	drafts = frappe.db.sql(
		"""select 'Payment Entry' as voucher_type, name as voucher_no, posting_date as date,
			paid_amount as amount, 0 as docstatus
		from `tabPayment Entry`
		where paid_from = %s and docstatus = 0""",
		account,
		as_dict=True,
	)
	return posted + drafts


def reconcile(account):
	"""All history, so a row's status never depends on the report's date filters."""
	callbacks = frappe.get_all(
		C2B_DOCTYPE,
		filters={"company": frappe.db.get_value("Account", account, "company"), "docstatus": ["<", 2]},
		fields=["transid", "transtime", "transamount", "orgaccountbalance", "businessshortcode"],
		limit_page_length=0,
	)
	drops, rises, latest = find_movements(callbacks)
	leftover = match_entries(drops, _ledger_entries(account))
	return drops, rises, latest, leftover


@frappe.whitelist()
def get_default_account(company=None):
	filters = {"parent": ["in", PAYBILL_MODES], "default_account": ["is", "set"]}
	if company:
		filters["company"] = company
	return frappe.db.get_value("Mode of Payment Account", filters, "default_account")


def _similar(account, drops, drop):
	"""Entries that may already record this withdrawal although they do not match it.

	Anything unclaimed on the Paybill account near the date that is no bigger than the
	withdrawal (a part of it, or net of charges), and similar amounts from other accounts."""
	start = drop["from_time"].date() - SIMILAR_DAYS
	end = drop["to_time"].date() + SIMILAR_DAYS
	claimed = {e["voucher_no"] for d in drops for e in d["entries"]}
	on_account = _ledger_entries(account)
	found = [
		dict(e, account=account)
		for e in on_account
		if e["voucher_no"] not in claimed
		and start <= e["date"] <= end
		and e["amount"] <= drop["amount"] * (1 + SIMILAR_AMOUNT)
	]

	values = {
		"account": account,
		"company": frappe.db.get_value("Account", account, "company"),
		"start": start,
		"end": end,
		"low": drop["amount"] * (1 - SIMILAR_AMOUNT),
		"high": drop["amount"] * (1 + SIMILAR_AMOUNT),
	}
	elsewhere = frappe.db.sql(
		"""select 'Payment Entry' as voucher_type, name as voucher_no, posting_date as date,
			paid_amount as amount, docstatus, paid_from as account
		from `tabPayment Entry`
		where company = %(company)s and docstatus < 2 and payment_type != 'Receive'
			and paid_from != %(account)s and posting_date between %(start)s and %(end)s
			and paid_amount between %(low)s and %(high)s
		union all
		select 'Journal Entry', name, posting_date, total_debit, docstatus, null
		from `tabJournal Entry`
		where company = %(company)s and docstatus < 2
			and posting_date between %(start)s and %(end)s
			and total_debit between %(low)s and %(high)s""",
		values,
		as_dict=True,
	)
	# A voucher that touches the Paybill account is already covered above.
	seen = claimed | {e["voucher_no"] for e in on_account}
	found += [e for e in elsewhere if e["voucher_no"] not in seen]
	return sorted(found, key=lambda e: abs(e["amount"] - drop["amount"]))[:10]


@frappe.whitelist()
def get_similar_entries(account, transid):
	"""For the draft dialog's duplicate warning."""
	frappe.has_permission("Payment Entry", "create", throw=True)
	drops = reconcile(account)[0]
	drop = next((d for d in drops if d["transid"] == transid), None)
	return _similar(account, drops, drop) if drop else []


@frappe.whitelist()
def create_draft_transfer(account, transid, bank_account, reference_no, posting_date):
	"""Save (never submit) the Internal Transfer for one unrecorded drop."""
	frappe.has_permission("Payment Entry", "create", throw=True)

	# The amount comes from the callbacks again, not from the browser.
	drops = reconcile(account)[0]
	drop = next((d for d in drops if d["transid"] == transid), None)
	if not drop or drop["status"] != NOT_RECORDED:
		frappe.throw(_("This withdrawal already has an entry, or is no longer there. Refresh the report."))

	posting_date = getdate(posting_date)
	if not _fits(drop, {"amount": drop["amount"], "date": posting_date}):
		frappe.throw(
			_("The date must be between {0} and {1}.").format(
				frappe.format(drop["from_time"].date() - DATE_SLACK, "Date"),
				frappe.format(drop["to_time"].date() + DATE_SLACK, "Date"),
			)
		)

	entry = frappe.get_doc(
		{
			"doctype": "Payment Entry",
			"payment_type": "Internal Transfer",
			"company": frappe.db.get_value("Account", account, "company"),
			"posting_date": posting_date,
			"paid_from": account,
			"paid_to": bank_account,
			"paid_amount": drop["amount"],
			"received_amount": drop["amount"],
			"reference_no": reference_no,
			"reference_date": posting_date,
		}
	)
	entry.insert()
	return entry.name
