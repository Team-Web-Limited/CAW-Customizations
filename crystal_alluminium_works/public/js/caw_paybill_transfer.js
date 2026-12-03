// Save a draft Internal Transfer for a Paybill withdrawal. Shared by the Paybill Movements
// report and the Payments page tab.
window.caw_draft_transfer = async function ({ account, transid, amount, date, done }) {
	const similar =
		(
			await frappe.call({
				method: "crystal_alluminium_works.paybill_movements.get_similar_entries",
				args: { account, transid },
				freeze: true,
			})
		).message || [];
	const esc = frappe.utils.escape_html;
	const rows = similar
		.map(
			(e) => `<tr>
				<td>${frappe.utils.get_form_link(e.voucher_type, e.voucher_no, true)}
					<div class="text-muted small">${esc(__(e.voucher_type))}${e.docstatus ? "" : " · " + __("Draft")}</div></td>
				<td>${frappe.datetime.str_to_user(e.date)}</td>
				<td>${esc(e.account || "-")}</td>
				<td class="text-right">${format_currency(e.amount)}</td>
			</tr>`
		)
		.join("");
	const warning = similar.length
		? [
				{
					fieldtype: "HTML",
					options: `<div class="alert alert-warning">
						<b>${__("This money may already be recorded.")}</b>
						${__("Check these entries before saving:")}
						<table class="table table-condensed small" style="margin:8px 0 0;">${rows}</table>
					</div>`,
				},
				{
					fieldname: "checked",
					label: __("I have checked these and this withdrawal is not already recorded"),
					fieldtype: "Check",
					reqd: 1,
				},
		  ]
		: [];

	const dialog = new frappe.ui.Dialog({
		title: __("Draft transfer of {0}", [format_currency(amount)]),
		fields: [
			...warning,
			{
				fieldtype: "HTML",
				options: `<p class="text-muted">${__(
					"Only for money moved to a bank account. Safaricom's callbacks do not say where it went, so check the M-Pesa statement first."
				)}</p>`,
			},
			{
				fieldname: "bank_account",
				label: __("Bank Account Received Into"),
				fieldtype: "Link",
				options: "Account",
				reqd: 1,
				get_query: () => ({ filters: { is_group: 0, account_type: "Bank" } }),
			},
			{ fieldname: "reference_no", label: __("Reference No"), fieldtype: "Data", reqd: 1 },
			{ fieldname: "posting_date", label: __("Date"), fieldtype: "Date", reqd: 1, default: date },
		],
		primary_action_label: __("Save Draft"),
		primary_action({ checked, ...values }) {
			if (similar.length && !checked) {
				frappe.msgprint(__("Check the listed entries and tick the box first."));
				return;
			}
			frappe
				.call({
					method: "crystal_alluminium_works.paybill_movements.create_draft_transfer",
					args: { account, transid, ...values },
					freeze: true,
				})
				.then((r) => {
					dialog.hide();
					frappe.show_alert({
						message: __("Draft {0} saved", [frappe.utils.get_form_link("Payment Entry", r.message, true)]),
						indicator: "green",
					});
					done();
				});
		},
	});
	dialog.show();
};
