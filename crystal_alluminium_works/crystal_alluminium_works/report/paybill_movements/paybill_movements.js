// Copyright (c) 2026, Venum and contributors
// For license information, please see license.txt

frappe.query_reports["Paybill Movements"] = {
	filters: [
		{
			fieldname: "account",
			label: __("Paybill Account"),
			fieldtype: "Link",
			options: "Account",
			reqd: 1,
			get_query: () => ({ filters: { is_group: 0, account_type: ["in", ["Bank", "Cash"]] } }),
		},
		{ fieldname: "from_date", label: __("From Date"), fieldtype: "Date" },
		{ fieldname: "to_date", label: __("To Date"), fieldtype: "Date" },
		{
			fieldname: "status",
			label: __("Status"),
			fieldtype: "Select",
			options: [
				"",
				"Not recorded",
				"Draft only",
				"Recorded more than once",
				"Recorded",
				"No matching withdrawal",
				"Not yet visible",
				"Money in without a callback",
			],
		},
	],

	onload(report) {
		frappe.require("/assets/crystal_alluminium_works/js/caw_paybill_transfer.js");

		frappe
			.call("crystal_alluminium_works.paybill_movements.get_default_account", {
				company: frappe.defaults.get_user_default("Company"),
			})
			.then((r) => r.message && report.set_filter_value("account", r.message));

		report.page.wrapper.on("click", ".caw-draft-transfer", (event) => {
			const data = $(event.currentTarget).data();
			caw_draft_transfer({
				account: report.get_filter_value("account"),
				transid: String(data.transid),
				amount: data.amount,
				date: data.date,
				done: () => report.refresh(),
			});
		});
	},

	formatter(value, row, column, data, default_formatter) {
		if (column.fieldname === "entries" && data) {
			if (data.entries) {
				return data.entries
					.split(", ")
					.map((entry) => {
						const [doctype, name] = entry.split("::");
						return frappe.utils.get_form_link(doctype, name, true);
					})
					.join(", ");
			}
			if (data.status === "Not recorded" && frappe.model.can_create("Payment Entry")) {
				return `<button class="btn btn-xs btn-default caw-draft-transfer"
					data-transid="${frappe.utils.escape_html(data.transid)}"
					data-amount="${data.money_out}" data-date="${data.date}">
					${__("Create draft transfer")}</button>`;
			}
		}

		const formatted = default_formatter(value, row, column, data);
		if (column.fieldname === "status" && data) {
			const colour = {
				Recorded: "green",
				"Not recorded": "red",
				"Recorded more than once": "red",
				"Not yet visible": "gray",
			}[data.status] || "orange";
			return `<span class="indicator-pill ${colour}">${formatted}</span>`;
		}
		return formatted;
	},
};
