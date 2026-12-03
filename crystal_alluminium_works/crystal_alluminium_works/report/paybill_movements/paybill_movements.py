# Copyright (c) 2026, Venum and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import flt, fmt_money, format_datetime, getdate

from crystal_alluminium_works import paybill_movements as pm


def execute(filters=None):
	filters = frappe._dict(filters or {})
	if not filters.account:
		frappe.throw(_("Choose the Paybill account."))
	frappe.has_permission("Account", "read", filters.account, throw=True)

	drops, rises, latest, leftover = pm.reconcile(filters.account)
	rows = _rows(drops, rises, latest, leftover)
	from_date = getdate(filters.from_date) if filters.from_date else None
	to_date = getdate(filters.to_date) if filters.to_date else None
	shown = [
		r
		for r in rows
		if (not from_date or r["date"] >= from_date)
		and (not to_date or r["date"] <= to_date)
		and (not filters.status or r["status"] == filters.status)
	]
	return _columns(), shown, None, None, _summary(filters.account, drops, latest)


def _rows(drops, rises, latest, leftover):
	rows = []
	for movement in drops + rises:
		entries = movement.get("entries") or []
		rows.append(
			{
				"date": movement["to_time"].date(),
				"after_time": movement["from_time"],
				"before_time": movement["to_time"],
				"money_out": movement["amount"] if "status" in movement else None,
				"money_in": None if "status" in movement else movement["amount"],
				"balance_before": movement["balance_before"],
				"balance_after": movement["balance_after"],
				"status": movement.get("status") or pm.EXTRA_MONEY,
				"transid": movement["transid"],
				"entries": ", ".join(f"{e['voucher_type']}::{e['voucher_no']}" for e in entries),
			}
		)

	# Entries the callbacks do not back up. Only Payment Entries: a Journal Entry crediting the
	# account is usually a reclassification, where no money moved.
	if latest:
		first_date = min((m["from_time"].date() for m in drops + rises), default=None)
		last_date = max(time.date() for time, _balance in latest.values())
		for entry in leftover:
			if entry["voucher_type"] != "Payment Entry" or not first_date or entry["date"] < first_date:
				continue
			if not entry["docstatus"]:
				status = pm.DRAFT_ONLY
			else:
				status = pm.NOT_YET_VISIBLE if entry["date"] >= last_date else pm.NO_WITHDRAWAL
			rows.append(
				{
					"date": entry["date"],
					"money_out": None,
					"entry_amount": flt(entry["amount"]),
					"status": status,
					"entries": f"{entry['voucher_type']}::{entry['voucher_no']}",
				}
			)

	return sorted(rows, key=lambda r: (r["date"], str(r.get("before_time") or "")), reverse=True)


def _summary(account, drops, latest):
	currency = frappe.db.get_value("Account", account, "account_currency")
	book = flt(
		frappe.db.sql(
			"select sum(debit - credit) from `tabGL Entry` where account = %s and is_cancelled = 0",
			account,
		)[0][0]
	)
	safaricom = sum(balance for _time, balance in latest.values())
	missing = sum(d["amount"] for d in drops if d["status"] in (pm.NOT_RECORDED, pm.DRAFT_ONLY))
	extra = sum(
		flt(e["amount"]) for d in drops if d["status"] == pm.DUPLICATE for e in d["entries"][1:]
	)
	as_at = format_datetime(max(time for time, _balance in latest.values())) if latest else "-"

	def card(label, value, indicator):
		return {"label": label, "value": fmt_money(value, currency=currency), "datatype": "Data", "indicator": indicator}

	return [
		card(_("Safaricom balance at {0}").format(as_at), safaricom, "Blue"),
		card(_("Balance in the books"), book, "Blue" if abs(book - safaricom) < pm.TOLERANCE else "Red"),
		card(_("Withdrawals not posted"), missing, "Red" if missing else "Green"),
		card(_("Posted more than once (excess)"), extra, "Red" if extra else "Green"),
	]


def _columns():
	money = lambda name, label, width=130: {
		"fieldname": name,
		"label": label,
		"fieldtype": "Currency",
		"width": width,
	}
	return [
		{"fieldname": "after_time", "label": _("Left After"), "fieldtype": "Datetime", "width": 160},
		{"fieldname": "before_time", "label": _("And Before"), "fieldtype": "Datetime", "width": 160},
		money("money_out", _("Money Out")),
		{"fieldname": "status", "label": _("Status"), "fieldtype": "Data", "width": 190},
		{"fieldname": "entries", "label": _("Entries"), "fieldtype": "Data", "width": 280},
		money("entry_amount", _("Unmatched Entry Amount")),
		money("money_in", _("Unexplained Money In")),
		money("balance_before", _("Balance Before")),
		money("balance_after", _("Balance After")),
		{"fieldname": "date", "label": _("Date"), "fieldtype": "Date", "width": 100},
	]
