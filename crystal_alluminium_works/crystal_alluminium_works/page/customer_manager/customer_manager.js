frappe.pages['customer-manager'].on_page_load = function (wrapper) {
	var page = frappe.ui.make_app_page({
		parent: wrapper,
		title: 'Customer Manager',
		single_column: true,
	});

	wrapper.customer_manager_page = page;
	$(wrapper).data('page', page);

	bind_customer_manager_events(page);
	render_customer_manager_route(page);

	// frappe.app.sidebar.set_workspace_sidebar() mis-detects the active sidebar
	// when the route has a second segment (e.g. customer-manager/<customer name>),
	// since it treats that segment as the entity to resolve the sidebar for
	// instead of the page name. Re-assert our own sidebar after every route
	// change so it doesn't fall back to the default app sidebar.
	frappe.router.on('change', function () {
		if (frappe.get_route()[0] === 'customer-manager' && frappe.app.sidebar) {
			frappe.app.sidebar.setup('Crystal Alluminium Works');
		}
	});
};

frappe.pages['customer-manager'].on_page_show = function (wrapper) {
	let page = wrapper.customer_manager_page || $(wrapper).data('page');
	if (page) {
		render_customer_manager_route(page);
	}
};

const CUSTOMER_MANAGER_VAT_RATE = 0.16;
const CUSTOMER_MANAGER_PAGE_LENGTH = 30;

function get_customer_manager_list_state(page) {
	if (!page.customer_manager_list_state) {
		page.customer_manager_list_state = {
			page: 1,
			page_length: CUSTOMER_MANAGER_PAGE_LENGTH,
			total_count: 0,
			has_more: false,
			loading: false,
			request_id: 0,
		};
	}

	return page.customer_manager_list_state;
}

// Invoice and Cash customers share the same columns; the type filter already says which is shown.
function get_customer_manager_list_columns() {
	return [
		{ key: 'customer_name', label: 'Customer Name' },
		{ key: 'tax_id', label: 'PIN (Tax ID)' },
		{ key: 'phone_number', label: 'Phone Number' },
		{ key: 'account_term', label: 'Account Term' },
		{ key: 'account_status', label: 'Credit Status' },
	];
}

// Delete (per row and bulk) is offered only to roles allowed to delete Customers; the server
// re-checks. Walk-ins and the shared Cash Customer have no Customer record of their own to delete.
function cm_can_delete() {
	return frappe.model.can_delete('Customer');
}

function cm_row_is_deletable(row) {
	return !row.is_walkin && !is_walkin_customer_key(row.name) && row.name !== 'Cash Customer';
}

function cm_list_colspan() {
	return get_customer_manager_list_columns().length + (cm_can_delete() ? 2 : 0);
}

function render_customer_manager_list_loading($wrapper, message) {
	let columns = get_customer_manager_list_columns();
	let header_html = columns.map(column => `<th>${frappe.utils.escape_html(column.label)}</th>`).join('');
	if (cm_can_delete()) {
		header_html = `<th style="width:36px;"><input type="checkbox" class="cm-select-all" title="Select all on this page"></th>`
			+ header_html + `<th style="width:60px;"></th>`;
	}
	$wrapper.find('.cm-list-table thead tr').html(header_html);
	$wrapper.find('.cm-select-all').prop('checked', false);
	cm_update_bulk_delete_button($wrapper);
	$wrapper.find('.cm-list-body').html(`
		<tr>
			<td colspan="${cm_list_colspan()}" style="padding:24px; text-align:center; color:var(--text-muted);">
				${frappe.utils.escape_html(message || 'Loading customers...')}
			</td>
		</tr>
	`);
}

function render_customer_manager_route(page) {
	let route = frappe.get_route();
	let customer_name = route[1] ? decode_customer_route_name(route[1]) : null;
	let route_key = route.join('|');

	if (page.customer_manager_route_key === route_key) {
		return;
	}

	page.customer_manager_route_key = route_key;

	if (customer_name) {
		render_customer_detail(page, customer_name);
	} else {
		render_customer_list(page);
	}
}

function decode_customer_route_name(value) {
	try {
		return decodeURIComponent(value);
	} catch (e) {
		return value;
	}
}

function set_customer_list_actions(page) {
	page.set_title('Customer Manager');
	page.clear_secondary_action();
	page.clear_inner_toolbar();
	page.set_primary_action('New Customer', function () {
		open_new_customer_dialog(page);
	});
}

async function open_new_customer_dialog(page) {
	// Only the basics are captured here; Customer Group / Territory come from the registration
	// defaults server-side, and anything else can be added later on the Customer record.
	let dialog = new frappe.ui.Dialog({
		title: 'Register New Customer',
		fields: [
			{
				fieldtype: 'Select',
				fieldname: 'customer_billing_type',
				label: 'Customer Type',
				options: 'Invoice Customer\nCash Customer',
				default: 'Cash Customer',
				reqd: 1
			},
			{ fieldtype: 'Data', fieldname: 'customer_name', label: 'Customer Name', reqd: 1 },
			{
				fieldtype: 'Data',
				fieldname: 'mobile_no',
				label: 'Mobile Number',
				reqd: 1,
				description: '10 digits, e.g. 0712345678'
			},
			{
				fieldtype: 'Data',
				fieldname: 'tax_id',
				label: 'KRA PIN',
				// Shown for every customer type; only Invoice Customers must have one.
				mandatory_depends_on: "eval:doc.customer_billing_type=='Invoice Customer'"
			},
			{ fieldtype: 'Data', fieldname: 'email_id', label: 'Email Address (optional)', options: 'Email' },
			{
				fieldtype: 'Link',
				fieldname: 'introduced_by',
				label: 'Introduced By (Sales Person)',
				options: 'Sales Person',
				get_query: () => ({ filters: { is_group: 0, enabled: 1 } }),
				description: 'The sales person who brought this customer in. Only an Admin can change it later.'
			}
		],
		primary_action_label: 'Register Customer',
		primary_action: async function (values) {
			let mobile_no = (values.mobile_no || '').replace(/[\s-]/g, '');
			if (!/^\d{10}$/.test(mobile_no)) {
				frappe.msgprint('Mobile Number must be exactly 10 digits.');
				return;
			}

			dialog.disable_primary_action();
			try {
				let result = await frappe.call({
					method: 'crystal_alluminium_works.api.register_customer',
					args: {
						customer_billing_type: values.customer_billing_type,
						customer_name: (values.customer_name || '').trim(),
						mobile_no: mobile_no,
						tax_id: (values.tax_id || '').trim(),
						email_id: (values.email_id || '').trim(),
						introduced_by: values.introduced_by || ''
					},
					freeze: true,
					freeze_message: 'Registering customer...'
				});
				let customer = result.message || {};
				dialog.hide();
				frappe.show_alert({ message: `Customer ${customer.customer_name || customer.name} registered`, indicator: 'green' });

				let type_filter = customer.customer_billing_type === 'Invoice Customer' ? 'invoice' : 'cash';
				$(page.body).find('[data-filter="customer_type"]').val(type_filter);
				$(page.body).find('[data-filter="search"]').val(customer.customer_name || customer.name || '');
				load_customers(page, 1);
			} finally {
				dialog.enable_primary_action();
			}
		}
	});

	dialog.show();
}

// Edit Customer: the Register New Customer fields, pre-filled. Only the Customer record changes —
// quotations, job cards and invoices already issued keep their own copy of the name and PIN, and
// anything created from now on uses the new details (api.update_customer_details).
async function open_edit_customer_dialog(page, customer_name) {
	let customer = await frappe.db.get_doc('Customer', customer_name);
	let has_contacts = cm_has_account(customer_name);
	let dialog = new frappe.ui.Dialog({
		title: 'Edit Customer',
		size: has_contacts ? 'large' : undefined,
		fields: [
			{
				fieldtype: 'Select',
				fieldname: 'customer_billing_type',
				label: 'Customer Type',
				options: 'Invoice Customer\nCash Customer',
				default: customer.custom_customer_billing_type || 'Cash Customer',
				reqd: 1,
				// Fixed once registered: Cash → Invoice only through Convert to Invoice Customer, which moves
				// the Job Cards and deposits too (api.update_customer_details refuses a change).
				read_only: 1,
				description: customer.custom_customer_billing_type === 'Cash Customer'
					? 'To bill this customer on invoice terms, use Convert to Invoice Customer.'
					: ''
			},
			{ fieldtype: 'Data', fieldname: 'customer_name', label: 'Customer Name', reqd: 1, default: customer.customer_name || customer.name },
			{
				fieldtype: 'Data',
				fieldname: 'mobile_no',
				label: 'Mobile Number',
				reqd: 1,
				default: customer.mobile_no || '',
				description: '10 digits, e.g. 0712345678'
			},
			{
				fieldtype: 'Data',
				fieldname: 'tax_id',
				label: 'KRA PIN',
				default: customer.tax_id || '',
				mandatory_depends_on: "eval:doc.customer_billing_type=='Invoice Customer'"
			},
			{ fieldtype: 'Data', fieldname: 'email_id', label: 'Email Address (optional)', options: 'Email', default: customer.email_id || '' },
			{
				fieldtype: 'HTML',
				fieldname: 'note',
				options: '<p style="font-size:12px;color:var(--text-muted);margin:4px 0 0;">Quotations, job cards and invoices already issued keep the details they were issued with. New ones use these.</p>'
			},
			...(has_contacts ? [
				{ fieldtype: 'Section Break', label: 'Contacts' },
				{ fieldtype: 'HTML', fieldname: 'contacts' }
			] : [])
		],
		primary_action_label: 'Save Changes',
		primary_action: async function (values) {
			let mobile_no = (values.mobile_no || '').replace(/[\s-]/g, '');
			if (!/^\d{10}$/.test(mobile_no)) {
				frappe.msgprint('Mobile Number must be exactly 10 digits.');
				return;
			}

			dialog.disable_primary_action();
			try {
				await frappe.call({
					method: 'crystal_alluminium_works.api.update_customer_details',
					args: {
						customer: customer_name,
						customer_billing_type: values.customer_billing_type,
						customer_name: (values.customer_name || '').trim(),
						mobile_no: mobile_no,
						tax_id: (values.tax_id || '').trim(),
						email_id: (values.email_id || '').trim()
					},
					freeze: true,
					freeze_message: 'Saving customer...'
				});
				dialog.hide();
				frappe.show_alert({ message: 'Customer details updated', indicator: 'green' });
				page.customer_manager_route_key = null;  // force the detail view to reload
				render_customer_manager_route(page);
			} finally {
				dialog.enable_primary_action();
			}
		}
	});

	dialog.show();
	if (has_contacts) bind_edit_dialog_contacts(dialog, page, customer_name);
}

function set_customer_detail_actions(page, customer_name) {
	page.set_title('Customer Details');
	page.clear_primary_action();
	// Walk-ins have no Customer record of their own, and the shared Cash Customer holds them all.
	page.clear_inner_toolbar();
	if (!is_walkin_customer_key(customer_name) && customer_name !== 'Cash Customer') {
		page.set_primary_action('Edit Customer', function () {
			open_edit_customer_dialog(page, customer_name);
		});
		// Only for roles allowed to delete Customers; the server re-checks.
		if (frappe.model.can_delete('Customer')) {
			page.add_inner_button('Delete Customer', function () {
				delete_customer_with_checks(page, customer_name);
			}, null, 'danger');
		}
	}
	page.set_secondary_action('Back to Customers', function () {
		frappe.set_route('customer-manager');
	});
}

function render_customer_list(page) {
	set_customer_list_actions(page);
	$(page.body).html(get_customer_manager_html());
	page.customer_manager_list_state = {
		page: 1,
		page_length: CUSTOMER_MANAGER_PAGE_LENGTH,
		total_count: 0,
		has_more: false,
		loading: false,
		request_id: 0,
	};
	render_customer_manager_list_loading($(page.body), 'Loading customers...');
	load_customers(page, 1);
}

function get_customer_manager_html() {
	return `
	<style>
		.cm-list-page { max-width: 1120px; margin: 0 auto; padding: 24px 16px; }
		.cm-list-hero { margin-bottom: 24px; }
		.cm-list-hero h2 { margin-top: 0; font-size: 24px; font-weight: 700; color: var(--text-color); }
		.cm-list-hero p { margin-bottom: 0; font-size: 14px; color: var(--text-muted); }
		.cm-list-filters { padding: 18px; margin: 0 auto 24px; background: var(--fg-color); border: 1px solid var(--border-color); border-radius: 8px; box-shadow: var(--shadow-xs); }
		.cm-list-toolbar { display: flex; align-items: end; gap: 12px; flex-wrap: wrap; }
		.cm-list-toolbar-group { min-width: 0; }
		.cm-list-toolbar-group--search { flex: 1 1 320px; }
		.cm-list-toolbar-group--type { flex: 0 1 220px; }
		.cm-list-toolbar-actions { display: flex; align-items: end; justify-content: flex-end; gap: 12px; margin-left: auto; flex: 0 1 auto; }
		.cm-list-toolbar .form-label { margin-bottom: 6px; display: block; }
		.cm-list-table-wrap { margin: 0 auto; background: var(--fg-color); border: 1px solid var(--border-color); border-radius: 8px; box-shadow: var(--shadow-xs); overflow: hidden; }
		.cm-list-table-scroller { max-height: 620px; overflow: auto; }
		.cm-list-table { width: 100%; min-width: 900px; border-collapse: collapse; }
		.cm-list-table thead th { white-space: nowrap; position: sticky; top: 0; z-index: 1; padding: 12px 16px; font-size: 12px; font-weight: 600; color: var(--text-muted); text-transform: uppercase; text-align: left; letter-spacing: 0.5px; background: var(--subtle-fg); border-bottom: 1px solid var(--border-color); }
		.cm-list-table tbody tr { cursor: pointer; }
		.cm-list-table tbody tr:not(:last-child) td { border-bottom: 1px solid var(--border-color); }
		.cm-list-table tbody tr:hover { background: var(--subtle-fg); }
		.cm-list-table td { white-space: nowrap; padding: 12px 16px; font-size: 14px; vertical-align: middle; color: var(--text-color); }
		.cm-list-pagination { padding: 16px 18px; border-top: 1px solid var(--border-color); }
		.cm-list-pagination-bar { display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; }
		.cm-list-pagination-meta { font-size:13px; color:var(--text-muted); }
		.cm-list-pagination-actions { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
		.cm-list-pagination-page { font-size:13px; color:var(--text-color); min-width:70px; text-align:center; }
		@media (max-width: 768px) {
			.cm-list-toolbar-actions { width: 100%; justify-content: stretch; margin-left: 0; }
			.cm-list-toolbar-actions .btn { flex: 1 1 0; }
			.cm-list-pagination-page { min-width: auto; }
			.cm-list-table-scroller { max-height: 440px; }
		}
		.cm-detail-page { max-width: 100%; margin: 0 auto; padding: 20px 16px; font-family: var(--font-stack); }
		.cm-detail-header { display: flex; justify-content: space-between; gap: 16px; align-items: flex-start; margin-bottom: 20px; flex-wrap: wrap; }
		.cm-detail-title h2 { margin: 0 0 8px; font-size: 26px; font-weight: 700; color: var(--heading-color); }
		.cm-detail-title p { margin: 0; color: var(--text-muted); font-size: 14px; }
		.cm-detail-actions { display: flex; gap: 10px; flex-wrap: wrap; }
		.cm-detail-summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 20px; }
		.cm-detail-stat { background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 8px; padding: 14px 16px; box-shadow: var(--shadow-xs); }
		.cm-detail-stat-label { color: var(--text-muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 6px; }
		.cm-detail-stat-value { color: var(--heading-color); font-size: 18px; font-weight: 700; }
		.cm-detail-info { background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 8px; padding: 18px; margin-bottom: 20px; box-shadow: var(--shadow-xs); }
		.cm-detail-info-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px; }
		.cm-detail-field-label { color: var(--text-muted); font-size: 12px; margin-bottom: 4px; }
		.cm-detail-field-value { color: var(--text-color); font-size: 14px; font-weight: 600; }
		.cm-detail-section { margin-bottom: 22px; }
		.cm-detail-section-title { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 10px; }
		.cm-detail-section-title h3 { margin: 0; font-size: 18px; font-weight: 700; color: var(--heading-color); }
		.cm-detail-section-title span { color: var(--text-muted); font-size: 13px; }
		.cm-detail-table-wrap { background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 8px; box-shadow: var(--shadow-xs); overflow: hidden; }
		.cm-detail-table-scroller { overflow-x: auto; }
		.cm-detail-table { width: 100%; min-width: 760px; border-collapse: collapse; }
		.cm-detail-table thead th { padding: 12px 16px; font-size: 12px; font-weight: 600; color: var(--text-muted); text-transform: uppercase; text-align: left; letter-spacing: 0.5px; background: var(--subtle-fg); border-bottom: 1px solid var(--border-color); }
		.cm-detail-table tbody tr:not(:last-child) td { border-bottom: 1px solid var(--border-color); }
		.cm-detail-table tbody tr:hover { background: var(--subtle-fg); }
		.cm-detail-table td { padding: 12px 16px; font-size: 14px; vertical-align: middle; color: var(--text-color); }
		.cm-invoice-row { cursor: pointer; }
		.cm-status-pill { display: inline-block; white-space: nowrap; padding: 4px 12px; border-radius: 12px; font-size: 12px; font-weight: 600; }
	</style>

	<div class="cm-list-page">
		<div class="cm-list-filters">
			<div class="cm-list-toolbar">
				<div class="cm-list-toolbar-group cm-list-toolbar-group--search">
					<label class="form-label">Search</label>
					<input type="text" class="form-control" data-filter="search" placeholder="Customer name or ID">
				</div>
				<div class="cm-list-toolbar-group cm-list-toolbar-group--type">
					<label class="form-label">Customer Type</label>
					<select class="form-control" data-filter="customer_type">
						<option value="invoice">Invoice Customers</option>
						<option value="cash">Cash Customers</option>
					</select>
				</div>
				<div class="cm-list-toolbar-group cm-list-toolbar-group--type">
					<label class="form-label">Credit Status</label>
					<select class="form-control" data-filter="account_status">
						<option value="">All</option>
						<option value="Active">Active</option>
						<option value="On hold">On hold</option>
						<option value="Pending documents">Pending documents</option>
					</select>
				</div>
				<div class="cm-list-toolbar-actions">
					<button class="btn btn-danger cm-bulk-delete" style="display:none;">Delete Selected</button>
					<button class="btn btn-default cm-list-clear">Clear</button>
					<button class="btn btn-primary cm-list-apply">Apply Filters</button>
				</div>
			</div>
		</div>

		<div class="cm-list-table-wrap">
			<div class="cm-list-table-scroller">
				<table class="cm-list-table">
					<thead>
						<tr></tr>
					</thead>
					<tbody class="cm-list-body">
						<tr></tr>
					</tbody>
				</table>
			</div>
			<div class="cm-list-pagination"></div>
		</div>
	</div>
	`;
}

function bind_customer_manager_events(page) {
	let wrapper = page.body;

	$(wrapper).on('click', '.cm-list-apply', function () {
		load_customers(page, 1);
	});

	$(wrapper).on('keydown', '[data-filter="search"]', function (e) {
		if (e.key === 'Enter') {
			e.preventDefault();
			load_customers(page, 1);
		}
	});

	$(wrapper).on('change', '[data-filter="customer_type"], [data-filter="account_status"]', function () {
		load_customers(page, 1);
	});

	$(wrapper).on('click', '.cm-list-clear', function () {
		$(wrapper).find('[data-filter="search"]').val('');
		$(wrapper).find('[data-filter="customer_type"]').val('invoice');
		$(wrapper).find('[data-filter="account_status"]').val('');
		load_customers(page, 1);
	});

	$(wrapper).on('click', '.cm-list-body tr[data-name]', function (e) {
		if ($(e.target).closest('.cm-no-open').length) {
			return;
		}
		let name = $(this).attr('data-name');
		frappe.set_route('customer-manager', name);
	});

	$(wrapper).on('change', '.cm-select-all', function () {
		$(wrapper).find('.cm-select-row').prop('checked', $(this).prop('checked'));
		cm_update_bulk_delete_button($(wrapper));
	});

	$(wrapper).on('change', '.cm-select-row', function () {
		let $rows = $(wrapper).find('.cm-select-row');
		$(wrapper).find('.cm-select-all').prop('checked', $rows.length > 0 && $rows.filter(':checked').length === $rows.length);
		cm_update_bulk_delete_button($(wrapper));
	});

	$(wrapper).on('click', '.cm-row-delete', function (e) {
		e.stopPropagation();
		delete_customer_with_checks(page, $(this).attr('data-name'), () => {
			load_customers(page, 1);
		});
	});

	$(wrapper).on('click', '.cm-bulk-delete', function () {
		bulk_delete_customers(page);
	});

	$(wrapper).on('click', '.cm-detail-back', function () {
		frappe.set_route('customer-manager');
	});

	$(wrapper).on('click', '.cm-invoice-row', function () {
		let name = $(this).attr('data-name');
		let payment_mode = $(this).attr('data-payment-mode');
		if (name) {
			frappe.set_route('sales-invoice-manager', name, payment_mode);
		}
	});

	$(wrapper).on('click', '.cm-quotation-row', function () {
		let name = $(this).attr('data-name');
		if (name) {
			frappe.set_route('quotation-manager', name);
		}
	});

	$(wrapper).on('click', '.cm-payment-row', function () {
		let name = $(this).attr('data-name');
		if (name) {
			frappe.set_route('Form', 'Payments', name);
		}
	});

	$(wrapper).on('click', '.cm-payment-jobcard-link', function (e) {
		e.preventDefault();
		e.stopPropagation();
		let job_card_name = $(this).attr('data-job-card');
		if (job_card_name) {
			frappe.set_route('job-card-detail', job_card_name);
		}
	});

	$(wrapper).on('click', '.cm-job-card-row', function () {
		let name = $(this).attr('data-name');
		if (name) {
			frappe.set_route('job-card-detail', name);
		}
	});

	$(wrapper).on('change', '[data-filter="transaction_type"]', function () {
		// This one isn't a view to switch to — it's a one-shot download (the same
		// job-card-based statement as Process Statement Of Accounts, scoped to just
		// this customer) — trigger it and drop the dropdown back to a real view
		// instead of leaving it "selected" with nothing to show underneath it.
		if ($(this).val() === 'statement_of_account') {
			download_customer_statement_of_account(page);
			$(this).val('invoices');
			return;
		}
		render_customer_selected_transaction_table(page);
	});

	$(wrapper).on('click', '.cm-acct-edit', function () {
		open_account_controls_dialog(page, page.customer_manager_current_customer);
	});

	$(wrapper).on('click', '.cm-acct-apply', function () {
		open_credit_application_dialog(page, page.customer_manager_current_customer);
	});

	// While an application is open, show where it stands: the Company Documents panel.
	$(wrapper).on('click', '.cm-acct-approve', function () {
		open_approve_credit_account_dialog(page, page.customer_manager_current_customer);
	});

	$(wrapper).on('click', '.cm-acct-viewapp', function () {
		show_customer_tab(wrapper, 'documents');
		let $tabs = $(wrapper).find('.cm-tabs')[0];
		if ($tabs) $tabs.scrollIntoView({ behavior: 'smooth', block: 'start' });
	});

	// Pause and resume take as few steps as possible: a reason to pause, one confirmation to resume.
	$(wrapper).on('click', '.cm-acct-hold', function () {
		let customer_name = page.customer_manager_current_customer;
		frappe.prompt(
			{ fieldtype: 'Small Text', fieldname: 'hold_reason', label: 'Why is the account being put on hold?', reqd: 1 },
			(values) => update_account_status(page, customer_name, 'On hold', values.hold_reason),
			'Put on Hold',
			'Put on Hold'
		);
	});

	$(wrapper).on('click', '.cm-acct-resume', function () {
		let customer_name = page.customer_manager_current_customer;
		frappe.confirm(
			'Resume this account? New job cards, releases and invoices are allowed again.',
			() => update_account_status(page, customer_name, 'Active', '')
		);
	});

	$(wrapper).on('click', '.cm-acct-owner', function () {
		open_introduced_by_dialog(page, page.customer_manager_current_customer);
	});

	$(wrapper).on('click', '.cm-acct-history', function () {
		open_account_history_dialog(page.customer_manager_current_customer);
	});

	// Approve or reject a one-time limit / overdue override request for this customer, right here.
	$(wrapper).on('click', '.cm-req-decide', function () {
		let name = $(this).attr('data-name');
		let approve = cint($(this).attr('data-approve'));
		let dialog = new frappe.ui.Dialog({
			title: approve ? 'Approve Request' : 'Reject Request',
			fields: [{
				fieldtype: 'Small Text', fieldname: 'note',
				label: approve ? 'Note (optional)' : 'Reason for rejecting', reqd: approve ? 0 : 1
			}],
			primary_action_label: approve ? 'Approve' : 'Reject',
			primary_action(values) {
				frappe.call({
					method: 'crystal_alluminium_works.credit_control.decide_credit_approval',
					args: { name: name, approve: approve, note: values.note || '' },
					freeze: true,
					callback: () => {
						dialog.hide();
						frappe.show_alert({ message: approve ? 'Approved' : 'Rejected', indicator: approve ? 'green' : 'orange' });
						refresh_customer_account(page, page.customer_manager_current_customer);
					}
				});
			}
		});
		dialog.show();
	});

	$(wrapper).on('click', '.cm-doc-apply', function () {
		open_credit_application_dialog(page, page.customer_manager_current_customer);
	});

	$(wrapper).on('click', '.cm-doc-upload', function () {
		open_customer_document_upload_dialog(page, page.customer_manager_current_customer, $(this).attr('data-type'));
	});

	// Transactions and Company Documents share one area; the active tab decides which shows.
	$(wrapper).on('click', '.cm-tab', function () {
		show_customer_tab(wrapper, $(this).attr('data-tab'));
	});

	$(wrapper).on('click', '.cm-doc-view', function (e) {
		e.preventDefault();
		open_customer_document_preview($(this).attr('data-file'), $(this).attr('data-title'));
	});

	$(wrapper).on('click', '.cm-doc-review', function () {
		open_customer_document_review_dialog(page, $(this).attr('data-name'), cint($(this).attr('data-approve')));
	});

	$(wrapper).on('change', '.cm-doc-original', function () {
		frappe.call({
			method: 'crystal_alluminium_works.customer_documents.set_original_received',
			args: { name: $(this).attr('data-name'), received: $(this).prop('checked') ? 1 : 0 },
		}).then(() => refresh_customer_account(page, page.customer_manager_current_customer));
	});

	$(wrapper).on('click', '.cm-doc-approve-account', function () {
		open_approve_credit_account_dialog(page, page.customer_manager_current_customer);
	});

	$(wrapper).on('click', '.cm-load-more', function () {
		cm_load_next_customers(page);
	});
}

// Delete Customer: first asks the server what would stop the delete (quotations, job cards,
// invoices, payments, ledger entries...) and lists those instead of deleting; otherwise confirms.
// The reasons a customer can't be deleted, as a list with links to the documents.
function cm_blockers_html(blockers) {
	let items = (blockers || []).map(b => {
		let head = b.count ? `<b>${b.count}</b> ${frappe.utils.escape_html(b.label)}` : frappe.utils.escape_html(b.label);
		let examples = (b.examples || []).map(name => b.doctype
			? `<a href="/desk/${frappe.router.slug(b.doctype)}/${encodeURIComponent(name)}" target="_blank">${frappe.utils.escape_html(name)}</a>`
			: frappe.utils.escape_html(name)).join(', ');
		let more = b.count > (b.examples || []).length && examples ? ' …' : '';
		return `<li style="margin-bottom:6px;">${head}${examples ? `<div style="font-size:12px;color:var(--text-muted);">${examples}${more}</div>` : ''}</li>`;
	}).join('');
	return `<ul style="padding-left:18px;margin-bottom:8px;">${items}</ul>`;
}

function cm_update_bulk_delete_button($wrapper) {
	let count = $wrapper.find('.cm-select-row:checked').length;
	$wrapper.find('.cm-bulk-delete').toggle(count > 0).text(`Delete Selected (${count})`);
}

// Bulk delete: deletes every selected customer nothing refers to, skips the rest and lists why.
function bulk_delete_customers(page) {
	let $checked = $(page.body).find('.cm-select-row:checked');
	let customers = $checked.map((i, el) => $(el).attr('data-name')).get();
	if (!customers.length) return;

	frappe.confirm(
		`Delete <b>${customers.length}</b> selected customer${customers.length === 1 ? '' : 's'}? Any that are still used by quotations, job cards, invoices or payments will be skipped, and you'll see why. This can't be undone.`,
		async () => {
			let response = await frappe.call({
				method: 'crystal_alluminium_works.api.delete_customers',
				args: { customers: JSON.stringify(customers) },
				freeze: true,
				freeze_message: `Deleting ${customers.length} customer${customers.length === 1 ? '' : 's'}...`
			});
			let result = response.message || {};
			let deleted = result.deleted || [];
			let blocked = result.blocked || [];

			let html = '';
			if (deleted.length) {
				html += `<p><b>Deleted ${deleted.length}:</b> ${deleted.map(d => frappe.utils.escape_html(d.customer_name)).join(', ')}</p>`;
			}
			if (blocked.length) {
				html += `<p style="margin-top:10px;"><b>Not deleted ${blocked.length}</b> — still in use:</p>`;
				html += blocked.map(b => `<div style="margin:6px 0 4px;"><b>${frappe.utils.escape_html(b.customer_name)}</b></div>${cm_blockers_html(b.blockers)}`).join('');
			}
			frappe.msgprint({
				title: blocked.length ? (deleted.length ? 'Some customers deleted' : 'No customers deleted') : 'Customers deleted',
				indicator: blocked.length ? 'orange' : 'green',
				message: html || 'Nothing to delete.'
			});
			load_customers(page, 1);
		}
	);
}

async function delete_customer_with_checks(page, customer_name, on_deleted) {
	let response = await frappe.call({
		method: 'crystal_alluminium_works.api.get_customer_delete_blockers',
		args: { customer: customer_name },
		freeze: true,
		freeze_message: 'Checking whether this customer can be deleted...'
	});
	let blockers = response.message || [];
	let label = frappe.utils.escape_html(customer_name);

	if (blockers.length) {
		frappe.msgprint({
			title: __("Can't delete this customer"),
			indicator: 'orange',
			message: `<p><b>${label}</b> is still used by:</p>${cm_blockers_html(blockers)}
				<p style="font-size:12px;color:var(--text-muted);">A customer can only be deleted once nothing refers to it. Cancelled documents don't count.</p>`
		});
		return;
	}

	frappe.confirm(
		`Delete <b>${label}</b>? Nothing refers to this customer, so it can be removed. Its contacts and addresses go with it, and this can't be undone.`,
		async () => {
			await frappe.call({
				method: 'crystal_alluminium_works.api.delete_customer',
				args: { customer: customer_name },
				freeze: true,
				freeze_message: 'Deleting customer...'
			});
			frappe.show_alert({ message: `Customer ${customer_name} deleted`, indicator: 'green' });
			if (on_deleted) {
				on_deleted();
			} else {
				frappe.set_route('customer-manager');
			}
		}
	);
}

// Convert to Invoice Customer from a cash customer's page (named Bill to Organisation until 2026-10-13) — the only way a Billing Type changes: the
// customer becomes an organisation billed on invoice terms. Work not yet invoiced moves with them
// (Job Cards to invoice terms, deposits counted as invoice payments); cash sales already invoiced
// stay cash sales. See api.py convert_customer_to_organisation.
function open_customer_bill_to_dialog(page, customer_name, customer) {
	let label = cm_text(customer.customer_name || customer_name);
	let d = new frappe.ui.Dialog({
		title: __('Convert to Invoice Customer'),
		fields: [
			{ fieldtype: 'Data', fieldname: 'organisation_name', label: __('Organisation Name'), reqd: 1 },
			{ fieldtype: 'Data', fieldname: 'kra_pin', label: __('KRA PIN'), reqd: 1, default: customer.tax_id || '', description: __('e.g. P051209779U') },
			{ fieldtype: 'Data', fieldname: 'telephone', label: __('Telephone'), default: customer.mobile_no || '',
			  description: __('The organisation\'s number. Left blank, the contact\'s phone is used.') },
			{ fieldtype: 'Section Break', label: __('Contact') },
			{ fieldtype: 'Data', fieldname: 'contact_name', label: __('Contact Name'), default: customer.customer_name || '' },
			{ fieldtype: 'Column Break' },
			{ fieldtype: 'Data', fieldname: 'contact_phone', label: __('Contact Phone'), default: customer.mobile_no || '', description: __('10 digits, e.g. 0712345678') },
			// Not optional here, unlike Quotation Manager's per-quotation Bill to Organisation (which
			// has an "Also register as an Invoice Customer" tick): converting always moves the
			// customer to invoice terms, so say so before Convert rather than only in the confirm.
			{ fieldtype: 'Section Break' },
			{ fieldtype: 'HTML', fieldname: 'invoice_customer_note', options: `<div class="text-muted" style="font-size:12px; line-height:1.5;">
				<i class="fa fa-info-circle" style="margin-right:4px;"></i>
				${__('This customer becomes an <b>Invoice Customer</b>. Work not yet invoiced moves to invoice terms, and its deposits stop counting as cash sales. Cash sales already invoiced stay as they are.')}
			</div>` }
		],
		primary_action_label: __('Convert'),
		primary_action(values) {
			frappe.confirm(
				__('Convert {0} to {1}? Work not yet invoiced and its deposits move to invoice terms; invoiced cash sales stay as they are.',
					[label, `<b>${cm_text(values.organisation_name)}</b>`]),
				async () => {
					let r = await frappe.call({
						method: 'crystal_alluminium_works.api.convert_customer_to_organisation',
						args: {
							customer: customer_name,
							organisation_name: values.organisation_name,
							kra_pin: values.kra_pin,
							telephone: values.telephone || '',
							contact_name: values.contact_name || '',
							contact_phone: values.contact_phone || ''
						},
						freeze: true,
						freeze_message: __('Converting...')
					});
					let result = r.message || {};
					d.hide();
					frappe.msgprint({
						title: __('Converted'),
						indicator: 'green',
						message: `<p>${cm_text((result.registered || {}).message)}</p>
							<p>${result.mode === 'invoice_start'
								? `${(result.quotations || []).length} draft quotation(s) moved to it as invoice quotations${(result.quotations || []).length ? ': ' + result.quotations.map(cm_text).join(', ') : ''}.`
								: `${(result.quotations || []).length} past quotation(s) now show <b>${cm_text(values.organisation_name)}</b>.`}</p>
							${(result.job_cards || []).length ? `<p>${result.job_cards.length} Job Card(s) moved to invoice terms: ${result.job_cards.map(cm_text).join(', ')}.</p>` : ''}
							${(result.kept_cash || []).length ? `<p>${result.kept_cash.length} invoiced cash sale(s) stay cash: ${result.kept_cash.map(cm_text).join(', ')}.</p>` : ''}
							${(result.payments || []).length ? `<p>${result.payments.length} payment(s) moved to the organisation.</p>` : ''}`
					});
					let target = (result.registered || {}).customer;
					page.customer_manager_route_key = null;
					if (target && target !== customer_name) {
						frappe.set_route('customer-manager', target);
					} else {
						render_customer_manager_route(page);
					}
				}
			);
		}
	});
	d.show();
}

async function render_customer_detail(page, customer_name) {
	page.customer_manager_current_customer = customer_name;
	set_customer_detail_actions(page, customer_name);
	$(page.body).html(`
		<style>
			.cm-detail-page { max-width: 100%; margin: 0 auto; padding: 20px 16px; font-family: var(--font-stack); }
		</style>
		<div class="cm-detail-page">
			<div style="padding:40px; text-align:center; color:var(--text-muted);">
				<span class="spinner"></span> Loading customer details...
			</div>
		</div>
	`);

	try {
		let customer, cash_sales, sales_invoices, quotations, payments, job_cards;
		if (is_walkin_customer_key(customer_name)) {
			// A walk-in has no Customer record — their records are the shared Cash Customer's,
			// narrowed to this person server-side (api.get_walkin_customer_detail).
			const response = await frappe.call({
				method: 'crystal_alluminium_works.api.get_walkin_customer_detail',
				args: { key: customer_name },
			});
			const detail = response.message || {};
			customer = detail.customer;
			cash_sales = detail.invoices || [];
			sales_invoices = [];
			quotations = detail.quotations || [];
			payments = detail.payments || [];
			job_cards = detail.job_cards || [];
		} else {
			[customer, cash_sales, sales_invoices] = await Promise.all([
				frappe.db.get_doc('Customer', customer_name),
				get_customer_manager_invoices(customer_name, 'Cash'),
				get_customer_manager_invoices(customer_name, 'Cheque'),
			]);

			[quotations, payments, job_cards] = await Promise.all([
				get_customer_manager_quotations(customer.name),
				get_customer_manager_payments(customer.name),
				get_customer_manager_job_cards(customer.name),
			]);
		}

		if (page.customer_manager_route_key !== frappe.get_route().join('|')) {
			return;
		}

		page.customer_manager_transactions = {
			invoices: get_customer_combined_transactions(cash_sales, sales_invoices),
			quotations: quotations,
			payments: payments,
			job_cards: job_cards,
		};
		page.set_title(customer.customer_name || customer.name);
		// Convert to Invoice Customer: for cash customers (walk-ins and Cash Customer records).
		let is_cash = is_walkin_customer_key(customer_name) || customer.custom_customer_billing_type === 'Cash Customer';
		if (is_cash && customer_name !== 'Cash Customer' && frappe.model.can_write('Quotation')) {
			page.add_inner_button('Convert to Invoice Customer', function () {
				open_customer_bill_to_dialog(page, customer_name, customer);
			});
		}
		$(page.body).html(get_customer_detail_html(customer, page.customer_manager_transactions));
		render_customer_selected_transaction_table(page);
		if (cm_has_account(customer_name) && !customer.is_walkin) {
			load_customer_account_panel(page, customer.name);
			if (customer.custom_customer_billing_type === 'Invoice Customer') {
				load_customer_documents_panel(page, customer.name);
			}
		}
	} catch (error) {
		console.error(error);
		$(page.body).html(`
			<style>
				.cm-detail-page { max-width: 100%; margin: 0 auto; padding: 20px 16px; font-family: var(--font-stack); }
			</style>
			<div class="cm-detail-page">
				<div class="msg-box" style="padding:40px; text-align:center; color:var(--text-muted);">
					<h3>Customer Not Found</h3>
					<p>Unable to load details for ${frappe.utils.escape_html(customer_name)}.</p>
					<div style="margin-top:20px;">
						<button class="btn btn-primary cm-detail-back">Back to Customers</button>
					</div>
				</div>
			</div>
		`);
	}
	
}

// Walk-ins (see api.WALKIN_CUSTOMER_KEY_PREFIX) are listed under "walk-in:<name>|<phone>".
function is_walkin_customer_key(value) {
	return String(value || '').indexOf('walk-in:') === 0;
}

async function get_customer_manager_invoices(customer_name, payment_mode) {
	let rows = [];
	let page_number = 1;
	let has_next = true;

	while (has_next) {
		const response = await frappe.call({
			method: 'crystal_alluminium_works.api.get_sales_invoices_page',
			args: {
				customer: customer_name,
				payment_mode: payment_mode,
				page: page_number,
				page_length: 100,
			},
		});

		let message = response.message || {};
		rows = rows.concat(message.rows || []);
		has_next = !!message.has_next;
		page_number += 1;
	}

	return rows;
}

async function get_customer_manager_quotations(customer_name) {
	return get_customer_manager_records({
		doctype: 'Quotation',
		filters: { party_name: customer_name },
		fields: ['name', 'transaction_date', 'valid_till', 'status', 'currency', 'grand_total', 'rounded_total', 'total_taxes_and_charges', 'docstatus', 'creation'],
		order_by: 'transaction_date desc, creation desc',
	});
}

async function get_customer_manager_payments(customer_name) {
	// Dedicated endpoint so each payment's job-card allocation rows come back embedded
	// (frappe.client.get_list can't return child tables).
	try {
		let response = await frappe.call({
			method: 'crystal_alluminium_works.api.get_customer_payments',
			args: { customer: customer_name },
		});
		return response.message || [];
	} catch (e) {
		console.error(e);
		return [];
	}
}

async function get_customer_manager_job_cards(customer_name) {
	return get_customer_manager_records({
		doctype: 'CAW Job Card',
		filters: { customer: customer_name },
		fields: ['name', 'quotation', 'payment_mode', 'payment_option', 'quotation_amount', 'payment_amount', 'balance_amount', 'status', 'creation', 'modified'],
		order_by: 'creation desc',
	});
}

async function get_customer_manager_records({ doctype, filters, fields, order_by }) {
	try {
		let response = await frappe.call({
			method: 'frappe.client.get_list',
			args: {
				doctype: doctype,
				filters: filters,
				fields: fields,
				order_by: order_by,
				limit_page_length: 0,
			},
		});
		return response.message || [];
	} catch (e) {
		console.error(e);
		return [];
	}
}

function get_payment_allocations(payment) {
	// Prefer explicit split allocations (a payment spread across several job cards); fall
	// back to the legacy single job_card field (the whole payment on that one job card).
	if (payment.allocations && payment.allocations.length) {
		return payment.allocations
			.filter(row => row.job_card)
			.map(row => ({ job_card: row.job_card, amount: flt(row.amount || 0) }));
	}
	if (payment.job_card) {
		return [{ job_card: payment.job_card, amount: flt(payment.amount || 0) }];
	}
	return [];
}

function get_payment_allocated_total(payment) {
	return get_payment_allocations(payment).reduce((sum, row) => sum + flt(row.amount || 0), 0);
}

function get_payment_unallocated(payment) {
	// Whatever isn't pinned to a job card is the customer's advance / credit.
	return Math.max(flt(payment.amount || 0) - get_payment_allocated_total(payment), 0);
}

function compute_job_card_overpayment_credits(job_cards, payments) {
	// job_card.payment_amount/balance_amount are now kept in sync server-side for both
	// customer types (Cash: Create/Edit Job Card; Invoice: api.py
	// _sync_job_card_balance_from_payments, driven by the Payments doctype), so callers can
	// read those fields directly. The one thing those fields can't show is overpayment: the
	// backend caps payment_amount at quotation_amount, so paying more than the quotation
	// (e.g. an invoice customer's Payments allocations exceeding it) doesn't appear there.
	// Recompute the real allocated total here just to surface that excess as credit.
	let paid_by_job_card = {};
	(payments || []).forEach(payment => {
		get_payment_allocations(payment).forEach(alloc => {
			paid_by_job_card[alloc.job_card] = flt(paid_by_job_card[alloc.job_card] || 0) + flt(alloc.amount || 0);
		});
	});

	(job_cards || []).forEach(job_card => {
		let paid = job_card.payment_mode === 'Cash Customer'
			? flt(job_card.payment_amount || 0)
			: flt(paid_by_job_card[job_card.name] || 0);
		job_card._statement_excess = Math.max(paid - flt(job_card.quotation_amount || 0), 0);
	});
}

function get_customer_detail_html(customer, transactions) {
	let all_invoices = transactions.invoices || [];
	let quotations = transactions.quotations || [];
	let payments = transactions.payments || [];
	let job_cards = transactions.job_cards || [];

	// The statement of account is driven by Job Cards + Payments, not by Sales Invoices:
	// invoices only ever track released items now, never payments, for either customer type
	// (see api.py create_job_card_from_quotation / _sync_job_card_balance_from_payments), so
	// job_card.balance_amount is trustworthy directly for both. Account every non-cancelled
	// Job Card via (quotation_amount, balance_amount) and drop the Sales Invoices owned by
	// those Job Cards from the invoice-side sum to avoid double counting. Stand-alone invoices
	// (no owning Job Card) still count directly.
	compute_job_card_overpayment_credits(job_cards, payments);

	let accounted_job_cards = job_cards.filter(job_card => job_card.status !== 'Cancelled');
	let accounted_quotations = new Set(accounted_job_cards.map(job_card => job_card.quotation).filter(Boolean));

	let standalone_invoices = all_invoices.filter(invoice => !accounted_quotations.has(invoice.custom_source_quotation));

	let job_card_total = accounted_job_cards.reduce((sum, job_card) => sum + flt(job_card.quotation_amount || 0), 0);
	let job_card_outstanding = accounted_job_cards.reduce((sum, job_card) => sum + flt(job_card.balance_amount || 0), 0);

	let total_sales = standalone_invoices.reduce((sum, invoice) => sum + get_customer_manager_invoice_total(invoice), 0) + job_card_total;
	let outstanding = standalone_invoices.reduce((sum, invoice) => sum + get_customer_manager_invoice_outstanding(invoice), 0) + job_card_outstanding;

	// "Account for every penny": money not owed against anything becomes a visible credit
	// pool, allocated from the Payments page — it is NOT netted
	// into Outstanding. Two sources: payments with no job card (general / advance deposits),
	// and overpayment beyond a job card's quotation amount. An unallocated Refund (a direct
	// cash-out of credit, e.g. an unconfirmed quotation deposit given back) subtracts from
	// the pool instead of adding to it — it's money that already left, not money still held.
	let unallocated_payment_credit = (payments || []).reduce(
		(sum, payment) => sum + (payment.payment_type === 'Refund' ? -1 : 1) * get_payment_unallocated(payment), 0);
	let overpaid_job_card_credit = accounted_job_cards.reduce(
		(sum, job_card) => sum + flt(job_card._statement_excess || 0), 0);
	let advance_credit = unallocated_payment_credit + overpaid_job_card_credit;
	let currency = (all_invoices[0] && all_invoices[0].currency) || 'KES';

	return `
		${get_customer_manager_style_block()}
		<div class="cm-detail-page">
			<div class="cm-detail-header">
				<div class="cm-detail-title">
					<h2>${cm_text(customer.customer_name || customer.name)}</h2>
				</div>
			</div>

			<div class="cm-detail-summary">
				${get_customer_stat_html('Invoices', all_invoices.length)}
				${get_customer_stat_html('Quotations', quotations.length)}
				${get_customer_stat_html('Payments', payments.length)}
				${get_customer_stat_html('Job Cards', job_cards.length)}
				${get_customer_stat_html('Total Sales', format_currency(total_sales, currency))}
				${get_customer_stat_html('Outstanding', format_currency(outstanding, currency),
					outstanding > 0.005 ? 'var(--red-600)' : null)}
				${get_customer_stat_html('Advance / Credit', format_signed_credit(advance_credit, currency),
					advance_credit > 0.005 ? 'var(--green-600)' : advance_credit < -0.005 ? 'var(--red-600)' : null)}
			</div>

			<div class="cm-detail-info">
				<div class="cm-detail-info-grid">
					${get_customer_field_html('Customer ID', customer.is_walkin ? 'Cash Customer (walk-in)' : customer.name)}
					${get_customer_field_html('Customer Type', customer.custom_customer_billing_type)}
					${get_customer_field_html('Entity Type', customer.customer_type)}
					${get_customer_field_html('PIN (Tax ID)', customer.tax_id)}
					${get_customer_field_html('Email', customer.email_id)}
					${get_customer_field_html('Mobile', customer.mobile_no)}
					${get_customer_field_html('Phone', customer.phone)}
				</div>
			</div>

			${cm_has_account(customer.name) && !customer.is_walkin ? `
				<div class="cm-account-panel"></div>
			` : ''}

			${cm_has_account(customer.name) && !customer.is_walkin && customer.custom_customer_billing_type === 'Invoice Customer' ? `
				<div class="cm-tabs">
					<button type="button" class="cm-tab active" data-tab="transactions">Transactions</button>
					<button type="button" class="cm-tab" data-tab="documents">Company Documents</button>
				</div>
				<div class="cm-tab-pane" data-pane="transactions">${get_customer_transactions_section_html()}</div>
				<div class="cm-tab-pane" data-pane="documents" style="display:none;">
					<div class="cm-documents-panel"></div>
				</div>
			` : get_customer_transactions_section_html()}
		</div>
	`;
}

function get_customer_manager_style_block() {
	return `
	<style>
		.cm-list-page { max-width: 1120px; margin: 0 auto; padding: 24px 16px; }
		.cm-list-hero { margin-bottom: 24px; }
		.cm-list-hero h2 { margin-top: 0; font-size: 24px; font-weight: 700; color: var(--text-color); }
		.cm-list-hero p { margin-bottom: 0; font-size: 14px; color: var(--text-muted); }
		.cm-list-filters { padding: 18px; margin: 0 auto 24px; background: var(--fg-color); border: 1px solid var(--border-color); border-radius: 8px; box-shadow: var(--shadow-xs); }
		.cm-list-filter-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 16px; margin-bottom: 16px; }
		.cm-list-filter-actions { display: flex; justify-content: flex-end; gap: 12px; }
		.cm-list-table-wrap { margin: 0 auto; background: var(--fg-color); border: 1px solid var(--border-color); border-radius: 8px; box-shadow: var(--shadow-xs); overflow: hidden; }
		.cm-list-table-scroller { overflow-x: auto; }
		.cm-list-table { width: 100%; min-width: 800px; border-collapse: collapse; }
		.cm-list-table thead th { padding: 12px 16px; font-size: 12px; font-weight: 600; color: var(--text-muted); text-transform: uppercase; text-align: left; letter-spacing: 0.5px; background: var(--subtle-fg); border-bottom: 1px solid var(--border-color); }
		.cm-list-table tbody tr { cursor: pointer; }
		.cm-list-table tbody tr:not(:last-child) td { border-bottom: 1px solid var(--border-color); }
		.cm-list-table tbody tr:hover { background: var(--subtle-fg); }
		.cm-list-table td { padding: 12px 16px; font-size: 14px; vertical-align: middle; color: var(--text-color); }
		.cm-list-pagination { padding: 16px 18px; border-top: 1px solid var(--border-color); text-align: center; }
		.cm-detail-page { max-width: 100%; margin: 0 auto; padding: 20px 16px; font-family: var(--font-stack); }
		.cm-detail-header { display: flex; justify-content: space-between; gap: 16px; align-items: flex-start; margin-bottom: 20px; flex-wrap: wrap; }
		.cm-detail-title h2 { margin: 0 0 8px; font-size: 26px; font-weight: 700; color: var(--heading-color); }
		.cm-detail-title p { margin: 0; color: var(--text-muted); font-size: 14px; }
		.cm-detail-summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 20px; }
		.cm-detail-stat { background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 8px; padding: 14px 16px; box-shadow: var(--shadow-xs); }
		.cm-detail-stat-label { color: var(--text-muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 6px; }
		.cm-detail-stat-value { color: var(--heading-color); font-size: 18px; font-weight: 700; }
		.cm-detail-info { background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 8px; padding: 18px; margin-bottom: 20px; box-shadow: var(--shadow-xs); }
		.cm-detail-info-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px; }
		.cm-detail-field-label { color: var(--text-muted); font-size: 12px; margin-bottom: 4px; }
		.cm-detail-field-value { color: var(--text-color); font-size: 14px; font-weight: 600; }
		.cm-detail-section { margin-bottom: 22px; }
		.cm-detail-section-title { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 10px; }
		.cm-detail-section-title .cm-detail-actions { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
		.cm-tabs { display: flex; gap: 4px; border-bottom: 1px solid var(--border-color); margin: 16px 0; }
		.cm-tab { background: none; border: none; border-bottom: 2px solid transparent; margin-bottom: -1px; padding: 8px 16px; font-size: 14px; font-weight: 600; color: var(--text-muted); cursor: pointer; }
		.cm-tab:hover { color: var(--text-color); }
		.cm-tab.active { color: var(--heading-color); border-bottom-color: var(--heading-color); }
		.cm-detail-section-title h3 { margin: 0; font-size: 18px; font-weight: 700; color: var(--heading-color); }
		.cm-detail-section-title span { color: var(--text-muted); font-size: 13px; }
		.cm-detail-filter { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-right: 1.5rem; }
		.cm-detail-filter label { margin: 0; color: var(--text-muted); font-size: 13px; }
		.cm-detail-filter select { width: 180px; }
		.cm-detail-table-wrap { background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 8px; box-shadow: var(--shadow-xs); overflow: hidden; }
		.cm-detail-table-scroller { overflow-x: auto; }
		.cm-detail-table { width: 100%; min-width: 860px; border-collapse: collapse; }
		.cm-detail-table thead th { padding: 12px 16px; font-size: 12px; font-weight: 600; color: var(--text-muted); text-transform: uppercase; text-align: left; letter-spacing: 0.5px; background: var(--subtle-fg); border-bottom: 1px solid var(--border-color); }
		.cm-detail-table tbody tr:not(:last-child) td { border-bottom: 1px solid var(--border-color); }
		.cm-detail-table tbody tr:hover { background: var(--subtle-fg); }
		.cm-detail-table td { padding: 12px 16px; font-size: 14px; vertical-align: middle; color: var(--text-color); }
		.cm-transaction-row { cursor: pointer; }
		.cm-transaction-count { color: var(--text-muted); font-size: 13px; white-space: nowrap; }
		.cm-status-pill { display: inline-block; white-space: nowrap; padding: 4px 12px; border-radius: 12px; font-size: 12px; font-weight: 600; }
	</style>
	`;
}

function get_customer_stat_html(label, value, color) {
	return `
		<div class="cm-detail-stat">
			<div class="cm-detail-stat-label">${cm_text(label)}</div>
			<div class="cm-detail-stat-value"${color ? ` style="color:${color};"` : ''}>${cm_text(value)}</div>
		</div>
	`;
}

// "+" is money we hold for the customer (advance / credit); "−" means more was refunded than held.
function format_signed_credit(amount, currency) {
	if (Math.abs(amount) < 0.005) return format_currency(0, currency);
	return `${amount > 0 ? '+' : '−'}${format_currency(Math.abs(amount), currency)}`;
}

function get_customer_field_html(label, value) {
	return `
		<div>
			<div class="cm-detail-field-label">${cm_text(label)}</div>
			<div class="cm-detail-field-value">${cm_text(value || '-')}</div>
		</div>
	`;
}

function get_customer_combined_transactions(cash_sales, sales_invoices) {
	return cash_sales.map(invoice => {
		return Object.assign({}, invoice, {
			transaction_type: 'Cash Sale',
			transaction_filter: 'cash',
			payment_mode: 'Cash',
		});
	}).concat(sales_invoices.map(invoice => {
		return Object.assign({}, invoice, {
			transaction_type: 'Invoice',
			transaction_filter: 'invoice',
			payment_mode: 'Cheque',
		});
	})).sort((a, b) => {
		return new Date(b.posting_date || b.creation || 0) - new Date(a.posting_date || a.creation || 0);
	});
}

function show_customer_tab(wrapper, tab) {
	$(wrapper).find('.cm-tab').each(function () {
		$(this).toggleClass('active', $(this).attr('data-tab') === tab);
	});
	$(wrapper).find('.cm-tab-pane').each(function () {
		$(this).toggle($(this).attr('data-pane') === tab);
	});
}

function get_customer_transactions_section_html() {
	return `
		<div class="cm-detail-section">
			<div class="cm-detail-section-title">
				<h3>Transactions</h3>
				<div class="cm-detail-filter">
					<label>Filter</label>
					<select class="form-control" data-filter="transaction_type">
						<option value="invoices">All Invoices</option>
						<option value="quotations">Quotations</option>
						<option value="payments">Payments</option>
						<option value="job_cards">Job Cards</option>
						<option value="statement_of_account">Statement of Account</option>
					</select>
					<span class="cm-transaction-count"></span>
				</div>
			</div>
			<div class="cm-detail-table-wrap">
				<div class="cm-detail-table-scroller">
					<table class="cm-detail-table">
						<thead></thead>
						<tbody></tbody>
					</table>
				</div>
			</div>
		</div>
	`;
}

function get_customer_empty_transaction_row(message, colspan) {
	return `
		<tr class="cm-empty-row">
			<td colspan="${cint(colspan || 1)}" style="padding:24px; text-align:center; color:var(--text-muted);">
				${cm_text(message || 'No transactions found for this customer.')}
			</td>
		</tr>
	`;
}

function get_customer_invoice_row_html(invoice) {
	// The invoice's own status shows "Paid" once generated so warehouse staff
	// can use it to release goods, even if the Job Card behind it (this
	// company's real payment source of truth) still has a balance owing —
	// show that balance status here instead of the invoice's own status.
	// get_sales_invoices_page (api.py) attaches job_card_balance_status.
	let display_status = invoice.job_card_balance_status || invoice.status;
	let status_color = get_customer_manager_status_color(display_status);
	let source = invoice.custom_source_quotation || 'Direct / Sales Order';
	// The job card holds the real balance, so the invoice's own 0.00 must not contradict an
	// Unpaid / Partly Paid status.
	let job_card_owes = invoice.job_card_balance != null && flt(invoice.job_card_balance) > 0.005;
	let shown_outstanding = job_card_owes ? flt(invoice.job_card_balance) : get_customer_manager_invoice_outstanding(invoice);

	return `
		<tr class="cm-transaction-row cm-invoice-row" data-name="${cm_attr(invoice.name)}" data-payment-mode="${cm_attr(invoice.payment_mode)}">
			<td>
				<span class="cm-status-pill" style="background:var(--subtle-fg); color:var(--text-color);">
					${cm_text(invoice.transaction_type)}
				</span>
			</td>
			<td>
				<div style="font-weight:600; color:var(--primary);">${cm_text(invoice.name)}</div>
				<div style="font-size:12px; color:var(--text-muted);">${cm_text(source)}</div>
			</td>
			<td>${invoice.posting_date ? cm_text(frappe.datetime.str_to_user(invoice.posting_date)) : '-'}</td>
			<td style="text-align:right; font-weight:600;">${format_currency(get_customer_manager_invoice_total(invoice), invoice.currency || 'KES')}</td>
			<td style="text-align:right;"${job_card_owes ? ' title="Balance on the job card behind this invoice"' : ''}>${format_currency(shown_outstanding, invoice.currency || 'KES')}</td>
			<td style="text-align:center;">
				<span class="cm-status-pill" style="background:${status_color}20; color:${status_color};">
					${cm_text(display_status || '-')}
				</span>
			</td>
		</tr>
	`;
}

function get_customer_quotation_row_html(quotation) {
	let status_color = get_customer_manager_status_color(quotation.status);
	let total = get_customer_manager_document_total(quotation);
	return `
		<tr class="cm-transaction-row cm-quotation-row" data-name="${cm_attr(quotation.name)}">
			<td>
				<div style="font-weight:600; color:var(--primary);">${cm_text(quotation.name)}</div>
				<div style="font-size:12px; color:var(--text-muted);">${quotation.valid_till ? `Valid till ${cm_text(frappe.datetime.str_to_user(quotation.valid_till))}` : 'No valid till date'}</div>
			</td>
			<td>${quotation.transaction_date ? cm_text(frappe.datetime.str_to_user(quotation.transaction_date)) : '-'}</td>
			<td style="text-align:right; font-weight:600;">${format_currency(total, quotation.currency || 'KES')}</td>
			<td style="text-align:center;">
				<span class="cm-status-pill" style="background:${status_color}20; color:${status_color};">
					${cm_text(quotation.status || '-')}
				</span>
			</td>
		</tr>
	`;
}

function get_customer_payment_row_html(payment) {
	let allocations = get_payment_allocations(payment);
	let unallocated = get_payment_unallocated(payment);

	let job_card_cell;
	if (allocations.length) {
		let links = allocations.map(a =>
			`<a href="#" class="cm-payment-jobcard-link" data-job-card="${cm_attr(a.job_card)}" style="color:var(--primary); font-weight:600;">${cm_text(a.job_card)}</a>`
			+ ` <span style="color:var(--text-muted); font-size:12px;">(${format_currency(a.amount || 0, 'KES')})</span>`
		).join('<br>');
		job_card_cell = links;
	} else {
		job_card_cell = '<span style="color:var(--text-muted);">-</span>';
	}

	let unallocated_cell = unallocated > 0.0001
		? `<span title="Unallocated — treated as advance / credit">${format_currency(unallocated, 'KES')}</span>`
		: `<span style="color:var(--text-muted);">${format_currency(0, 'KES')}</span>`;

	return `
		<tr class="cm-transaction-row cm-payment-row" data-name="${cm_attr(payment.name)}">
			<td>
				<div style="font-weight:600; color:var(--primary);">${cm_text(payment.reference || 'None')}</div>
			</td>
			<td>${payment.date ? cm_text(frappe.datetime.str_to_user(payment.date)) : '-'}</td>
			<td style="text-align:right; font-weight:600;">${format_currency(payment.amount || 0, 'KES')}</td>
			<td style="text-align:right;">${unallocated_cell}</td>
			<td>${cm_text(payment.payment_method || '-')}</td>
			<td>${cm_text(payment.deposit_to || '-')}</td>
			<td>${job_card_cell}</td>
		</tr>
	`;
}

function get_customer_job_card_row_html(job_card) {
	let status_color = get_customer_manager_status_color(job_card.status);
	return `
		<tr class="cm-transaction-row cm-job-card-row" data-name="${cm_attr(job_card.name)}">
			<td>
				<div style="font-weight:600; color:var(--primary);">${cm_text(job_card.name)}</div>
				<div style="font-size:12px; color:var(--text-muted);">${cm_text(job_card.quotation || 'No quotation')}</div>
			</td>
			<td>${cm_text(job_card.payment_mode || '-')}</td>
			<td>${cm_text(job_card.payment_option || '-')}</td>
			<td style="text-align:right; font-weight:600;">${format_currency(job_card.quotation_amount || 0, 'KES')}</td>
			<td style="text-align:right;">${format_currency(job_card.payment_amount || 0, 'KES')}</td>
			<td style="text-align:right;">${format_currency(job_card.balance_amount || 0, 'KES')}</td>
			<td style="text-align:center;">
				<span class="cm-status-pill" style="background:${status_color}20; color:${status_color};">
					${cm_text(job_card.status || '-')}
				</span>
			</td>
		</tr>
	`;
}

function download_customer_statement_of_account(page) {
	let customer_name = page.customer_manager_current_customer;
	if (!customer_name) {
		return;
	}
	let url = frappe.urllib.get_full_url(
		`/api/method/crystal_alluminium_works.process_statement_of_accounts_override.download_customer_statement_of_account?customer=${encodeURIComponent(customer_name)}`
	);
	window.open(url, '_blank');
}

function render_customer_selected_transaction_table(page) {
	let $body = $(page.body);
	let selected = $body.find('[data-filter="transaction_type"]').val() || 'invoices';
	let transactions = page.customer_manager_transactions || {};
	let config = get_customer_transaction_table_config(selected, transactions);
	let rows = config.rows || [];

	let header_html = config.columns.map(column => {
		let style = column.align ? ` style="text-align:${cm_attr(column.align)};"` : '';
		return `<th${style}>${cm_text(column.label)}</th>`;
	}).join('');

	let row_html = rows.length
		? rows.map(config.render_row).join('')
		: get_customer_empty_transaction_row(config.empty_message, config.columns.length);

	$body.find('.cm-detail-table thead').html(`<tr>${header_html}</tr>`);
	$body.find('.cm-detail-table tbody').html(row_html);

	// Show count only, e.g. "1" instead of "1 payment"
	$body.find('.cm-transaction-count').text(rows.length);
}

function get_customer_transaction_table_config(selected, transactions) {
	let invoices = transactions.invoices || [];
	let quotations = transactions.quotations || [];
	let payments = transactions.payments || [];
	let job_cards = transactions.job_cards || [];

	if (selected === 'quotations') {
		return {
			rows: quotations,
			count_label: quotations.length === 1 ? 'quotation' : 'quotations',
			empty_message: 'No quotations found for this customer.',
			columns: [
				{ label: 'Quotation' },
				{ label: 'Date' },
				{ label: 'Amount', align: 'right' },
				{ label: 'Status', align: 'center' },
			],
			render_row: get_customer_quotation_row_html,
		};
	}

	if (selected === 'payments') {
		return {
			rows: payments,
			count_label: payments.length === 1 ? 'payment' : 'payments',
			empty_message: 'No payments found for this customer.',
			columns: [
				{ label: 'Payment' },
				{ label: 'Date' },
				{ label: 'Amount', align: 'right' },
				{ label: 'Unallocated', align: 'right' },
				{ label: 'Method' },
				{ label: 'Deposit To' },
				{ label: 'Job Card(s)' },
			],
			render_row: get_customer_payment_row_html,
		};
	}

	if (selected === 'job_cards') {
		return {
			rows: job_cards,
			count_label: job_cards.length === 1 ? 'job card' : 'job cards',
			empty_message: 'No job cards found for this customer.',
			columns: [
				{ label: 'Job Card' },
				{ label: 'Payment Mode' },
				{ label: 'Payment Option' },
				{ label: 'Quotation Amount', align: 'right' },
				{ label: 'Payment', align: 'right' },
				{ label: 'Balance', align: 'right' },
				{ label: 'Status', align: 'center' },
			],
			render_row: get_customer_job_card_row_html,
		};
	}

	return {
		rows: invoices,
		count_label: invoices.length === 1 ? 'invoice' : 'invoices',
		empty_message: 'No invoices found for this customer.',
		columns: [
			{ label: 'Type' },
			{ label: 'Invoice' },
			{ label: 'Date' },
			{ label: 'Amount', align: 'right' },
			{ label: 'Outstanding', align: 'right' },
			{ label: 'Status', align: 'center' },
		],
		render_row: get_customer_invoice_row_html,
	};
}

function customer_manager_invoice_uses_visual_vat(invoice) {
	return flt(invoice.total_taxes_and_charges || 0) === 0;
}

function get_customer_manager_invoice_total(invoice) {
	let total = flt(invoice.grand_total || 0);
	return customer_manager_invoice_uses_visual_vat(invoice) ? flt(total * (1 + CUSTOMER_MANAGER_VAT_RATE)) : total;
}

function get_customer_manager_invoice_outstanding(invoice) {
	let outstanding = flt(invoice.outstanding_amount || 0);
	return customer_manager_invoice_uses_visual_vat(invoice) ? flt(outstanding * (1 + CUSTOMER_MANAGER_VAT_RATE)) : outstanding;
}

function get_customer_manager_document_total(doc) {
	let rounded_total = flt(doc.rounded_total || 0);
	if (rounded_total) {
		return rounded_total;
	}

	let total = flt(doc.grand_total || 0);
	return flt(doc.total_taxes_and_charges || 0) ? total : flt(total * (1 + CUSTOMER_MANAGER_VAT_RATE));
}

function get_customer_manager_status_color(status) {
	return {
		'Draft': '#f39c12',
		'Open': '#3498db',
		'Submitted': '#3498db',
		'Paid': '#2ecc71',
		'Partly Paid': '#16a085',
		'Unpaid': '#e67e22',
		'Overdue': '#e74c3c',
		'Ordered': '#2ecc71',
		'In Progress': '#3498db',
		'Completed': '#2ecc71',
		'Lost': '#e74c3c',
		'Return': '#8e44ad',
		'Credit Note Issued': '#8e44ad',
		'Cancelled': '#7f8c8d',
		'Expired': '#7f8c8d',
	}[status] || '#7f8c8d';
}

function cm_text(value) {
	return frappe.utils.escape_html(value === null || value === undefined || value === '' ? '-' : String(value));
}

function cm_attr(value) {
	return frappe.utils.escape_html(value === null || value === undefined ? '' : String(value));
}

function load_customers(page, page_no) {
	let state = get_customer_manager_list_state(page);
	let wrapper = page.body;
	let tbody = $(wrapper).find('.cm-list-body');
	let search = ($(wrapper).find('[data-filter="search"]').val() || '').trim();
	let customer_type = ($(wrapper).find('[data-filter="customer_type"]').val() || 'invoice').trim().toLowerCase();
	let account_status = $(wrapper).find('[data-filter="account_status"]').val() || '';
	let append = page_no > 1;
	if (append && (state.loading || !state.has_more)) return;
	// Page 1 is a fresh query (filters changed, delete, etc.): drop any in-flight response.
	let request_id = ++state.request_id;
	state.loading = true;
	if (append) {
		render_customer_manager_pagination(page);
	} else {
		state.has_more = false;
		render_customer_manager_list_loading($(wrapper), 'Loading customers...');
	}

	frappe.call({
		method: 'crystal_alluminium_works.api.get_customer_manager_customers',
		args: {
			search: search,
			customer_type: customer_type,
			account_status: account_status,
			page: page_no,
			page_length: state.page_length
		},
		error: function () {
			if (request_id !== state.request_id) return;
			state.loading = false;
			render_customer_manager_pagination(page);
		},
		callback: function (r) {
			if (request_id !== state.request_id) return;
			state.loading = false;
			let message = r.message || {};
			let data = message.rows || [];
			state.page = message.page || page_no || 1;
			state.page_length = message.page_length || state.page_length;
			state.total_count = message.total_count || 0;
			state.has_more = !!message.has_more;

			if (data.length === 0 && !append) {
				tbody.html(`<tr><td colspan="${cm_list_colspan()}" style="padding:24px; text-align:center; color:var(--text-muted);">No customers found.</td></tr>`);
				render_customer_manager_pagination(page);
				return;
			}

			let html = '';
			data.forEach(d => {
				let row_cells = [
					`<td style="font-weight: 600;">${frappe.utils.escape_html(d.customer_name || d.name || '')}${cint(d.pending_requests) ? ` <span class="cm-status-pill" style="background:#e74c3c1a;color:#e74c3c;">${cint(d.pending_requests)} request${cint(d.pending_requests) === 1 ? '' : 's'}</span>` : ''}</td>`,
					`<td>${frappe.utils.escape_html(d.tax_id || '-')}</td>`,
					`<td>${frappe.utils.escape_html(d.phone_number || '-')}</td>`,
					`<td>${cm_text(d.account_term)}</td>`,
					`<td>${get_account_status_pill_html(d.account_status, d.status_label, CM_TONE_COLORS[d.status_tone])}</td>`,
				];
				if (cm_can_delete()) {
					let deletable = cm_row_is_deletable(d);
					row_cells.unshift(deletable
						? `<td class="cm-no-open"><input type="checkbox" class="cm-select-row" data-name="${cm_attr(d.name)}" data-label="${cm_attr(d.customer_name || d.name)}"></td>`
						: `<td class="cm-no-open"></td>`);
					row_cells.push(deletable
						? `<td class="cm-no-open" style="text-align:right;"><button type="button" class="btn btn-xs btn-default cm-row-delete" data-name="${cm_attr(d.name)}" title="Delete customer"><i class="fa fa-trash" style="color:var(--red-500);"></i></button></td>`
						: `<td class="cm-no-open"></td>`);
				}
				html += `
					<tr data-name="${frappe.utils.escape_html(d.name || '')}">
						${row_cells.join('')}
					</tr>
				`;
			});

			if (append) {
				tbody.append(html);
				// New rows arrive unticked, so "select all" no longer covers everything shown.
				$(wrapper).find('.cm-select-all').prop('checked', false);
			} else {
				tbody.html(html);
				$(wrapper).find('.cm-select-all').prop('checked', false);
			}
			render_customer_manager_pagination(page);
			// A tall screen may show the sentinel straight away; keep filling until it scrolls out of view.
			cm_check_lazy_load(page);
		}
	});
}

// True lazy loading: the next 30 customers are fetched when the end of the list scrolls into view.
function setup_customer_manager_lazy_load(page) {
	if (page.customer_manager_observer) page.customer_manager_observer.disconnect();
	page.customer_manager_observer = null;
	if (!('IntersectionObserver' in window)) return;
	let sentinel = $(page.body).find('.cm-list-sentinel')[0];
	if (!sentinel) return;
	page.customer_manager_observer = new IntersectionObserver(entries => {
		if (entries.some(e => e.isIntersecting)) cm_load_next_customers(page);
	}, { rootMargin: '300px 0px' });
	page.customer_manager_observer.observe(sentinel);
}

function cm_load_next_customers(page) {
	let state = get_customer_manager_list_state(page);
	if (state.loading || !state.has_more) return;
	load_customers(page, state.page + 1);
}

// The observer only fires on a change, so after each batch re-test whether the sentinel is still on screen.
function cm_check_lazy_load(page) {
	let state = get_customer_manager_list_state(page);
	if (!state.has_more || state.loading) return;
	let sentinel = $(page.body).find('.cm-list-sentinel')[0];
	if (!sentinel) return;
	let top = sentinel.getBoundingClientRect().top;
	if (top < (window.innerHeight || document.documentElement.clientHeight) + 300) {
		setTimeout(() => cm_load_next_customers(page), 0);
	}
}

function render_customer_manager_pagination(page) {
	let state = get_customer_manager_list_state(page);
	let shown = $(page.body).find('.cm-list-body tr[data-name]').length;
	let status = state.loading && shown
		? 'Loading more customers...'
		: `Showing ${shown} of ${state.total_count || 0} customers`;
	let more_btn = state.has_more && !state.loading
		? `<button class="btn btn-default btn-sm cm-load-more">Load more</button>`
		: '';

	$(page.body).find('.cm-list-pagination').html(`
		<div class="cm-list-pagination-bar">
			<div class="cm-list-pagination-meta">${status}</div>
			<div class="cm-list-pagination-actions">${more_btn}</div>
		</div>
		<div class="cm-list-sentinel" style="height:1px;"></div>
	`);
	// The sentinel is re-created each render, so the observer must watch the new node.
	setup_customer_manager_lazy_load(page);
}

// ── Account controls (credit_control.py) ─────────────────────────────────────────────────────
// Term, limit, status and the introducing sales person live on the Customer record; walk-ins and
// the shared Cash Customer have none of their own.
function cm_has_account(customer_name) {
	return !is_walkin_customer_key(customer_name) && customer_name !== 'Cash Customer';
}

const CM_ACCOUNT_STATUS_COLORS = {
	'Active': '#2ecc71',
	'On hold': '#e74c3c',
	'Pending documents': '#f39c12',
};

const CM_TONE_COLORS = { green: '#2ecc71', red: '#e74c3c', orange: '#f39c12', blue: '#3498db', grey: '#7f8c8d' };

function get_account_status_pill_html(status, label, color) {
	status = status || 'Active';
	color = color || CM_ACCOUNT_STATUS_COLORS[status] || '#7f8c8d';
	return `<span class="cm-status-pill" style="background:${color}1a;color:${color};">${cm_text(label || status)}</span>`;
}

// The wording comes from the server (credit_control.derive_status_label), the same for this panel
// and the customer list, so both always say the same thing. The stored status is unchanged.
function get_account_status_display_html(a) {
	return get_account_status_pill_html(a.status, a.status_label, CM_TONE_COLORS[a.status_tone]);
}

let cm_account_options = null;
async function get_cm_account_options() {
	if (!cm_account_options) {
		let r = await frappe.call({ method: 'crystal_alluminium_works.credit_control.get_account_options' });
		cm_account_options = r.message || {};
	}
	return cm_account_options;
}

// Reload the Account section and the Company Documents panel together. Anything that changes the
// documents or the application (upload, check, resolve a PIN, apply, approve) calls this, so the
// status, label and next button on the Account section follow straight away, without a page refresh.
function refresh_customer_account(page, customer_name) {
	if (window.CAWApprovalBadge) window.CAWApprovalBadge.refresh();
	return Promise.all([
		load_customer_account_panel(page, customer_name, true),
		load_customer_documents_panel(page, customer_name),
	]);
}

async function load_customer_account_panel(page, customer_name, quiet) {
	let $panel = $(page.body).find('.cm-account-panel');
	if (!quiet) $panel.html(`<div class="cm-detail-info" style="color:var(--text-muted);">Loading account...</div>`);
	let [r, requests] = await Promise.all([
		frappe.call({
			method: 'crystal_alluminium_works.credit_control.get_account_summary',
			args: { customer: customer_name },
		}),
		// One-time override requests (limit / overdue) waiting on this customer; Accounts and Admin only.
		frappe.xcall('crystal_alluminium_works.credit_control.get_credit_approvals', { status: 'Pending', customer: customer_name }).catch(() => []),
	]);
	if (page.customer_manager_current_customer !== customer_name) return;
	page.customer_manager_account = r.message || {};
	page.customer_manager_requests = requests || [];
	$panel.html(get_account_panel_html(page.customer_manager_account, page.customer_manager_requests));
}

function get_account_requests_html(requests, currency) {
	if (!requests || !requests.length) return '';
	let fmt = value => format_currency(value || 0, currency);
	return `
		<div style="margin-top:12px;padding:12px 14px;border:1px solid var(--border-color);border-radius:8px;background:var(--subtle-fg);">
			<div style="font-weight:600;margin-bottom:6px;">Waiting for a decision</div>
			${requests.map(r => `
				<div style="display:flex;justify-content:space-between;align-items:center;gap:12px;padding:6px 0;border-top:1px solid var(--border-color);">
					<div style="font-size:13px;">
						<b>${cm_text(r.checkpoint)}</b>${r.job_card ? ` · ${cm_text(r.job_card)}` : (r.quotation ? ` · ${cm_text(r.quotation)}` : '')}
						<div style="color:var(--text-muted);font-size:12px;">
							${r.excess ? `Over the limit by ${fmt(r.excess)}` : ''}${r.excess && r.overdue ? ' · ' : ''}${r.overdue ? `Overdue ${fmt(r.overdue)}` : ''}
							· asked by ${cm_text(r.requested_by)}${r.reason ? ` — “${cm_text(r.reason)}”` : ''}
						</div>
					</div>
					${r.can_decide ? `<div style="white-space:nowrap;">
						<button class="btn btn-xs btn-primary cm-req-decide" data-approve="1" data-name="${cm_attr(r.name)}">Approve</button>
						<button class="btn btn-xs btn-default cm-req-decide" data-approve="0" data-name="${cm_attr(r.name)}">Reject</button>
					</div>` : '<span style="color:var(--text-muted);font-size:12px;">Needs an Admin</span>'}
				</div>`).join('')}
		</div>`;
}

function get_account_panel_html(a, requests) {
	let fmt = value => format_currency(value || 0, a.currency);
	let is_invoice = a.billing_type === 'Invoice Customer';
	let used_parts = [`open job cards ${fmt(a.open_job_cards)}`];
	if (flt(a.open_invoices)) used_parts.push(`other invoices ${fmt(a.open_invoices)}`);
	if (flt(a.uncleared_cheques)) used_parts.push(`cheques not yet cleared ${fmt(a.uncleared_cheques)}`);
	if (flt(a.unallocated_credit)) used_parts.push(`less advances ${fmt(a.unallocated_credit)}`);

	let limit_html = a.limit_set
		? fmt(a.limit)
		: (is_invoice && (a.term || '').indexOf('On account') === 0
			? '<span style="color:var(--orange-600);font-weight:600;">Limit not set</span> <span style="color:var(--text-muted);font-weight:400;">— nothing is checked until Accounts sets one</span>'
			: '<span style="color:var(--text-muted);font-weight:400;">Not used on this term</span>');
	// A reset account has no credit: what it still owes is an old debt, not credit in use.
	let owes_old = is_invoice && !a.limit_set && (a.term || '') === 'Payment must clear';
	let available_html = a.limit_set
		? `<span style="color:${a.available < 0 ? 'var(--red-600)' : 'inherit'};">${fmt(a.available)}</span>`
		: '-';
	let buckets = Object.entries(a.ageing || {}).filter(([, amount]) => flt(amount)).map(([label, amount]) => `${fmt(amount)} at ${label} days`);
	let overdue_html = flt(a.overdue)
		? `<span style="color:var(--red-600);font-weight:700;">${fmt(a.overdue)}</span> <span style="font-weight:400;">(${cm_text(buckets.join(', '))})</span> — <span style="color:var(--red-600);">follow up</span>`
		: 'Nothing overdue';
	let status_html = get_account_status_display_html(a)
		+ (a.status === 'On hold' && a.hold_reason ? ` <span style="font-weight:400;color:var(--text-muted);">${cm_text(a.hold_reason)}</span>` : '');
	let row = (label, value) => `
		<div>
			<div class="cm-detail-field-label">${cm_text(label)}</div>
			<div class="cm-detail-field-value">${value}</div>
		</div>`;

	// The first button is the next step for this account: Apply for Credit Account, then (while the
	// application is open) a way back to it, then Edit Account Controls once it is approved.
	let buttons = [];
	if (a.awaiting_admin && a.can_approve_account) {
		buttons.push('<button class="btn btn-xs btn-primary cm-acct-approve">Approve Credit Account</button>');
	} else if (a.can_apply_credit) {
		buttons.push('<button class="btn btn-xs btn-primary cm-acct-apply">Apply for Credit Account</button>');
	} else if (a.application_pending && a.documents_complete && a.can_approve_account) {
		buttons.push('<button class="btn btn-xs btn-primary cm-acct-approve">Approve Credit Account</button>');
	} else if (a.application_pending) {
		buttons.push(`<button class="btn btn-xs btn-primary cm-acct-viewapp">${a.documents_complete ? 'Awaiting Admin Approval' : 'Credit Application in Progress'}</button>`);
	} else if (a.can_edit_controls) {
		buttons.push('<button class="btn btn-xs btn-primary cm-acct-edit">Edit Account Controls</button>');
	}
	if (a.can_manage_hold) {
		buttons.push(a.status === 'On hold'
			? '<button class="btn btn-xs btn-default cm-acct-resume">Resume</button>'
			: '<button class="btn btn-xs btn-default cm-acct-hold">Put on Hold</button>');
	}
	buttons.push('<button class="btn btn-xs btn-default cm-acct-history">History</button>');

	return `
		<div class="cm-detail-section">
			<div class="cm-detail-section-title">
				<h3>Account</h3>
				<div class="cm-detail-actions">${buttons.join('')}</div>
			</div>
			<div class="cm-detail-info">
				<div class="cm-detail-info-grid">
					${row('Account Term', cm_text(a.term))}
					${row('Account Limit', limit_html)}
					${row(owes_old ? 'Owed' : 'Used', `${fmt(a.used)} <div style="font-weight:400;font-size:12px;color:var(--text-muted);">${cm_text(used_parts.join(' + '))}</div>`)}
					${row('Available', available_html)}
					${row(owes_old ? 'Overdue (from earlier credit)' : 'Overdue', overdue_html)}
					${row('Credit Status', status_html)}
					${row('Introduced By', cm_text(a.introduced_by))}
				</div>
				${get_account_requests_html(requests, a.currency)}
			</div>
		</div>`;
}

async function update_account_status(page, customer_name, status, hold_reason) {
	let r = await frappe.call({
		method: 'crystal_alluminium_works.credit_control.update_account_controls',
		args: {
			customer: customer_name,
			status: status,
			hold_reason: hold_reason || '',
			reason: status === 'On hold' ? hold_reason : 'Resumed from hold'
		},
		freeze: true,
	});
	page.customer_manager_account = r.message || {};
	$(page.body).find('.cm-account-panel').html(get_account_panel_html(page.customer_manager_account));
	frappe.show_alert({ message: status === 'On hold' ? 'Account put on hold' : 'Account resumed', indicator: status === 'On hold' ? 'orange' : 'green' });
}

async function open_account_controls_dialog(page, customer_name) {
	let a = page.customer_manager_account || {};
	let options = await get_cm_account_options();
	let is_invoice = a.billing_type === 'Invoice Customer';
	let dialog = new frappe.ui.Dialog({
		title: 'Edit Account Controls',
		fields: [
			...CAWTerms.fields('term', options.terms, a.term, {
				read_only: !is_invoice,
				description: is_invoice ? 'Drives invoice due dates and when goods may be released.' : 'Cash customers always pay on Payment must clear.'
			}),
			{
				fieldtype: 'Currency',
				fieldname: 'limit',
				label: 'Account Limit',
				default: a.limit || 0,
				depends_on: "eval:doc.term && doc.term !== 'Payment must clear' && doc.term !== 'Current cheque'",
				description: 'Most this customer may owe. 0 = not set (nothing is checked).'
			},
			{ fieldtype: 'Select', fieldname: 'status', label: 'Account Status', options: (options.statuses || []).join('\n'), default: a.status, reqd: 1 },
			{
				fieldtype: 'Small Text',
				fieldname: 'hold_reason',
				label: 'Hold Reason',
				default: a.hold_reason || '',
				depends_on: "eval:doc.status === 'On hold'",
				mandatory_depends_on: "eval:doc.status === 'On hold'"
			},
			{ fieldtype: 'Small Text', fieldname: 'reason', label: 'Reason for the change', reqd: 1, description: 'Kept on the account history.' }
		],
		primary_action_label: 'Save',
		primary_action: async function (values) {
			let term = CAWTerms.resolve(values, 'term');
			if (term === null) return;
			dialog.disable_primary_action();
			try {
				let r = await frappe.call({
					method: 'crystal_alluminium_works.credit_control.update_account_controls',
					args: {
						customer: customer_name,
						term: term,
						limit: values.limit || 0,
						status: values.status,
						hold_reason: values.hold_reason || '',
						reason: values.reason
					},
					freeze: true,
				});
				dialog.hide();
				page.customer_manager_account = r.message || {};
				$(page.body).find('.cm-account-panel').html(get_account_panel_html(page.customer_manager_account));
				frappe.show_alert({ message: 'Account controls updated', indicator: 'green' });
			} finally {
				dialog.enable_primary_action();
			}
		}
	});
	dialog.show();
}

function open_introduced_by_dialog(page, customer_name) {
	let a = page.customer_manager_account || {};
	let dialog = new frappe.ui.Dialog({
		title: a.introduced_by ? 'Change Sales Person' : 'Set Sales Person',
		fields: [
			{
				fieldtype: 'Link',
				fieldname: 'sales_person',
				label: 'Introduced By (Sales Person)',
				options: 'Sales Person',
				default: a.introduced_by || '',
				reqd: 1,
				get_query: () => ({ filters: { is_group: 0, enabled: 1 } })
			},
			{
				fieldtype: 'Small Text',
				fieldname: 'reason',
				label: 'Reason (e.g. handover)',
				reqd: a.introduced_by ? 1 : 0,
				description: 'Kept on the account history, which shows who held the account and when.'
			}
		],
		primary_action_label: 'Save',
		primary_action: async function (values) {
			let r = await frappe.call({
				method: 'crystal_alluminium_works.credit_control.set_introduced_by',
				args: { customer: customer_name, sales_person: values.sales_person, reason: values.reason || '' },
				freeze: true,
			});
			dialog.hide();
			page.customer_manager_account = r.message || {};
			$(page.body).find('.cm-account-panel').html(get_account_panel_html(page.customer_manager_account));
		}
	});
	dialog.show();
}

async function open_account_history_dialog(customer_name) {
	let r = await frappe.call({
		method: 'crystal_alluminium_works.credit_control.get_account_history',
		args: { customer: customer_name },
	});
	let rows = r.message || [];
	let body = rows.length
		? rows.map(row => `
			<tr>
				<td>${cm_text(frappe.datetime.str_to_user(row.changed_on))}</td>
				<td>${cm_text(row.field_changed)}${row.job_card ? `<div style="font-size:12px;color:var(--text-muted);">${cm_text(row.job_card)}</div>` : ''}</td>
				<td>${cm_text(row.old_value)} → <b>${cm_text(row.new_value)}</b></td>
				<td>${cm_text(row.reason)}</td>
				<td>${cm_text(row.changed_by)}</td>
			</tr>`).join('')
		: '<tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:16px;">No changes recorded yet.</td></tr>';
	let dialog = new frappe.ui.Dialog({ title: 'Account History', size: 'extra-large', fields: [{ fieldtype: 'HTML', fieldname: 'body' }] });
	dialog.fields_dict.body.$wrapper.html(`
		<div style="overflow-x:auto;">
			<table class="table table-bordered" style="margin:0;">
				<thead><tr><th>When</th><th>Change</th><th>From → To</th><th>Reason</th><th>By</th></tr></thead>
				<tbody>${body}</tbody>
			</table>
		</div>`);
	dialog.show();
}

// Contacts live in the Edit Customer dialog (the people who order, pay and collect for the account).
// The list loads when the dialog opens and reloads after each add, edit or (de)activation.
async function load_edit_dialog_contacts(dialog, customer_name) {
	let $box = dialog.get_field('contacts').$wrapper;
	let show_inactive = !!dialog._show_inactive_contacts;
	let r = await frappe.call({
		method: 'crystal_alluminium_works.credit_control.get_account_contacts',
		args: { customer: customer_name, include_inactive: show_inactive ? 1 : 0 },
	});
	dialog._contacts = r.message || [];
	$box.html(get_contacts_modal_html(dialog._contacts, show_inactive));
}

function get_contacts_modal_html(contacts, show_inactive) {
	let can_edit = frappe.model.can_write('Contact');
	let rows = contacts.length
		? contacts.map(c => {
			let flags = [];
			if (c.is_primary) flags.push('Primary');
			if (c.custom_receives_statements) flags.push('Receives statements');
			if (!c.custom_contact_active) flags.push('Inactive');
			let actions = can_edit ? `
				<button type="button" class="btn btn-xs btn-default cm-contact-edit" data-name="${cm_attr(c.name)}">Edit</button>
				<button type="button" class="btn btn-xs btn-default cm-contact-toggle" data-name="${cm_attr(c.name)}" data-active="${c.custom_contact_active ? 0 : 1}">${c.custom_contact_active ? 'Deactivate' : 'Reactivate'}</button>` : '';
			return `
				<tr style="${c.custom_contact_active ? '' : 'opacity:0.55;'}">
					<td style="font-weight:600;">${cm_text(c.full_name)}${flags.length ? `<div style="font-weight:400;font-size:11px;color:var(--text-muted);">${cm_text(flags.join(' · '))}</div>` : ''}</td>
					<td>${cm_text(c.custom_account_role)}</td>
					<td>${cm_text(c.mobile_no || c.phone)}</td>
					<td>${cm_text(c.email_id)}</td>
					<td style="text-align:right;white-space:nowrap;">${actions}</td>
				</tr>`;
		}).join('')
		: '<tr><td colspan="5" style="padding:14px;text-align:center;color:var(--text-muted);">No contacts yet. Add the people who order, pay and collect for this account.</td></tr>';
	return `
		<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
			<label style="margin:0;font-size:13px;font-weight:400;"><input type="checkbox" class="cm-contacts-show-inactive" ${show_inactive ? 'checked' : ''}> Show inactive</label>
			${can_edit ? '<button type="button" class="btn btn-xs btn-primary cm-contact-add">Add Contact</button>' : ''}
		</div>
		<div style="overflow-x:auto;">
			<table class="table table-bordered table-sm" style="margin:0;">
				<thead><tr><th>Name</th><th>Role</th><th>Phone</th><th>Email</th><th></th></tr></thead>
				<tbody>${rows}</tbody>
			</table>
		</div>`;
}

// Wires the Contacts list inside the Edit Customer dialog; each action reloads just that list.
function bind_edit_dialog_contacts(dialog, page, customer_name) {
	let reload = () => load_edit_dialog_contacts(dialog, customer_name);
	let $w = dialog.$wrapper;
	$w.on('click', '.cm-contact-add', () => open_account_contact_dialog(page, customer_name, null, reload));
	$w.on('click', '.cm-contact-edit', function () {
		let contact = (dialog._contacts || []).find(row => row.name === $(this).attr('data-name'));
		open_account_contact_dialog(page, customer_name, contact, reload);
	});
	$w.on('click', '.cm-contact-toggle', function () {
		let name = $(this).attr('data-name');
		let active = cint($(this).attr('data-active'));
		let go = () => frappe.call({
			method: 'crystal_alluminium_works.credit_control.set_contact_active',
			args: { contact: name, active: active },
			freeze: true,
		}).then(reload);
		if (active) {
			go();
		} else {
			frappe.confirm('Deactivate this contact? They stay on record for history but no longer receive statements or collect goods.', go);
		}
	});
	$w.on('change', '.cm-contacts-show-inactive', function () {
		dialog._show_inactive_contacts = $(this).prop('checked');
		reload();
	});
	reload();
}

async function open_account_contact_dialog(page, customer_name, contact, on_saved) {
	let options = await get_cm_account_options();
	contact = contact || {};
	let dialog = new frappe.ui.Dialog({
		title: contact.name ? 'Edit Contact' : 'Add Contact',
		fields: [
			{ fieldtype: 'Data', fieldname: 'full_name', label: 'Full Name', reqd: 1, default: contact.full_name || '' },
			{
				fieldtype: 'Select',
				fieldname: 'role',
				label: 'Role',
				options: (options.contact_roles || []).join('\n'),
				reqd: 1,
				default: contact.custom_account_role || ''
			},
			{ fieldtype: 'Data', fieldname: 'mobile_no', label: 'Mobile Number', default: contact.mobile_no || '' },
			{ fieldtype: 'Data', fieldname: 'email_id', label: 'Email', options: 'Email', default: contact.email_id || '' },
			{
				fieldtype: 'Data',
				fieldname: 'id_number',
				label: 'ID Number',
				default: contact.custom_id_number || '',
				mandatory_depends_on: "eval:doc.role === 'Authorised collector'",
				description: 'Required for authorised collectors; the yard checks it at release.'
			},
			{
				fieldtype: 'Check',
				fieldname: 'receives_statements',
				label: 'Receives statements, invoices and payment reminders',
				default: contact.name ? contact.custom_receives_statements : 0
			}
		],
		primary_action_label: 'Save',
		primary_action: async function (values) {
			dialog.disable_primary_action();
			try {
				await frappe.call({
					method: 'crystal_alluminium_works.credit_control.save_account_contact',
					args: {
						customer: customer_name,
						contact: contact.name || null,
						full_name: values.full_name,
						role: values.role,
						mobile_no: values.mobile_no || '',
						email_id: values.email_id || '',
						id_number: values.id_number || '',
						receives_statements: values.receives_statements ? 1 : 0
					},
					freeze: true,
				});
				dialog.hide();
				if (typeof on_saved === 'function') on_saved();
			} finally {
				dialog.enable_primary_action();
			}
		}
	});
	dialog.show();
}

// ── Company documents (customer_documents.py) ────────────────────────────────────────────────
// A credit application: Sales uploads the checklist within the deadline, Accounts checks each
// document, an Admin approves the account and sets its term and limit.
const CM_DOCUMENT_STATUS_COLORS = {
	'Pending review': '#f39c12',
	'Checked': '#3498db',
	'Rejected': '#e74c3c',
	'Approved': '#2ecc71',
};

// View shows the file in a dialog instead of leaving the page. Browsers can display PDFs and
// images; anything else (Word, Excel...) can only be downloaded, so say so and offer that.
function open_customer_document_preview(file_url, title) {
	CAWDocViewer.open(file_url, title);
}

async function load_customer_documents_panel(page, customer_name) {
	let $panel = $(page.body).find('.cm-documents-panel');
	if (!$panel.length) return;
	let r = await frappe.call({
		method: 'crystal_alluminium_works.customer_documents.get_customer_documents',
		args: { customer: customer_name },
	});
	if (page.customer_manager_current_customer !== customer_name) return;
	page.customer_manager_documents = r.message || {};
	$panel.html(get_documents_panel_html(page.customer_manager_documents));
}

function get_documents_panel_html(d) {
	let fmt_date = value => value ? frappe.datetime.str_to_user(value) : '-';
	let summary = '';
	if (d.pending) {
		summary = `
			<div class="cm-detail-info" style="border-left:4px solid ${d.overdue ? 'var(--red-500)' : 'var(--orange-500)'};">
				<b>Credit application open.</b> Documents due ${cm_text(fmt_date(d.due_on))}${d.overdue ? ' — <span style="color:var(--red-600);font-weight:600;">overdue</span>' : ''}.
				${d.missing.length ? '' : '<div style="margin-top:6px;color:var(--green-600);">All required documents are checked — ready for Admin approval.</div>'}
			</div>`;
	}
	let rows = (d.checklist || []).map(row => {
		let doc = row.document;
		let status = doc ? doc.status : 'Not uploaded';
		let color = CM_DOCUMENT_STATUS_COLORS[status] || '#7f8c8d';
		let actions = [];
		if (d.can_upload) {
			actions.push(`<button class="btn btn-xs btn-default cm-doc-upload" data-type="${cm_attr(row.document_type)}">${doc ? 'Replace' : 'Upload'}</button>`);
		}
		if (doc && d.can_check && doc.status === 'Pending review') {
			actions.push(`<button class="btn btn-xs btn-primary cm-doc-review" data-name="${cm_attr(doc.name)}" data-approve="1">Approve</button>`);
			actions.push(`<button class="btn btn-xs btn-default cm-doc-review" data-name="${cm_attr(doc.name)}" data-approve="0">Reject</button>`);
		}
		let details = [];
		if (doc && doc.pin_on_document) details.push(`PIN ${cm_text(doc.pin_on_document)}`);
		if (doc && doc.rejection_reason) details.push(`<span style="color:var(--red-600);">Rejected: ${cm_text(doc.rejection_reason)}</span>`);
		if (doc && doc.uploaded_by) details.push(`Uploaded by ${cm_text(doc.uploaded_by)} ${cm_text(frappe.datetime.str_to_user(doc.uploaded_on))}`);
		if (doc && doc.checked_by) details.push(`Checked by ${cm_text(doc.checked_by)}`);
		if (doc && doc.approved_by) details.push(`Approved by ${cm_text(doc.approved_by)}`);
		return `
			<tr>
				<td style="font-weight:600;">${cm_text(row.document_type)}${row.note ? `<div style="font-weight:400;font-size:12px;color:var(--text-muted);">${cm_text(row.note)}</div>` : ''}</td>
				<td>${row.required ? '<b>Required</b>' : cm_text(row.requirement)}</td>
				<td><span class="cm-status-pill" style="background:${color}1a;color:${color};">${cm_text(status)}</span>
					<div style="font-size:12px;color:var(--text-muted);margin-top:4px;">${details.join('<br>')}</div></td>
				<td>${doc && doc.file ? `<a href="#" class="cm-doc-view" data-file="${cm_attr(doc.file)}" data-title="${cm_attr(row.document_type)}">View</a>` : '-'}</td>
				<td>${cm_text(doc ? fmt_date(doc.expiry_date) : '')}</td>
				<td>${doc ? `<label style="margin:0;font-weight:400;"><input type="checkbox" class="cm-doc-original" data-name="${cm_attr(doc.name)}" ${doc.original_received ? 'checked' : ''} ${d.can_upload ? '' : 'disabled'}> ${doc.original_received ? cm_text(fmt_date(doc.original_received_on)) : 'No'}</label>` : '-'}</td>
				<td style="text-align:right;white-space:nowrap;">${actions.join(' ')}</td>
			</tr>`;
	}).join('');
	let buttons = [];
	// Offered only once every required document has been uploaded (checking comes afterwards).
	let all_uploaded = (d.checklist || []).filter(row => row.required).every(row => row.document);
	if (!d.pending && d.can_upload && all_uploaded) buttons.push('<button class="btn btn-xs btn-default cm-doc-apply">Apply for Credit Account</button>');
	if (d.pending && d.can_approve) {
		buttons.push(`<button class="btn btn-xs btn-primary cm-doc-approve-account" ${d.complete ? '' : 'disabled title="Every required document must be checked by Accounts first"'}>Approve Credit Account</button>`);
	}
	return `
		<div class="cm-detail-section">
			<div class="cm-detail-section-title">
				<h3>Company Documents</h3>
				<div class="cm-detail-actions">${buttons.join('')}</div>
			</div>
			${summary}
			<div class="cm-detail-table-wrap">
				<div class="cm-detail-table-scroller">
					<table class="cm-detail-table">
						<thead><tr><th>Document</th><th>Required</th><th>Status</th><th>File</th><th>Expiry</th><th>Original in Office</th><th></th></tr></thead>
						<tbody>${rows}</tbody>
					</table>
				</div>
			</div>
		</div>`;
}

function open_credit_application_dialog(page, customer_name) {
	let d = page.customer_manager_documents || {};
	let a = page.customer_manager_account || {};
	let dialog = new frappe.ui.Dialog({
		title: 'Apply for Credit Account',
		fields: [
			{
				fieldtype: 'HTML',
				options: `<p class="text-muted">The account moves to <b>Pending documents</b> and trades on <b>Payment must clear</b>${a.term && a.term !== 'Payment must clear' ? ` (instead of ${frappe.utils.escape_html(a.term)})` : ''} until an Admin approves it. Documents are due within ${cint(d.deadline_days) || 7} days.</p>`
			},
			...CAWTerms.fields('requested_term', d.terms, '', { label: 'Requested Term', blank: true }),
			{ fieldtype: 'Currency', fieldname: 'requested_limit', label: 'Requested Limit', reqd: 1 }
		],
		primary_action_label: 'Open Application',
		primary_action(values) {
			let requested_term = CAWTerms.resolve(values, 'requested_term');
			if (requested_term === null) return;
			frappe.call({
				method: 'crystal_alluminium_works.customer_documents.start_credit_application',
				args: { customer: customer_name, requested_term: requested_term, requested_limit: values.requested_limit },
				freeze: true,
				callback: () => {
					dialog.hide();
					refresh_customer_account(page, customer_name);
				}
			});
		}
	});
	dialog.show();
}

function open_customer_document_upload_dialog(page, customer_name, document_type) {
	let is_pin = document_type === 'KRA PIN certificate';
	let dialog = new frappe.ui.Dialog({
		title: `Upload: ${document_type}`,
		fields: [
			{ fieldtype: 'Attach', fieldname: 'file', label: 'File', reqd: 1 },
			{
				fieldtype: 'Data',
				fieldname: 'pin_on_document',
				label: 'PIN on the Certificate',
				reqd: is_pin ? 1 : 0,
				hidden: is_pin ? 0 : 1,
				description: 'Must match the PIN on the account.'
			},
			{ fieldtype: 'Date', fieldname: 'expiry_date', label: 'Expiry Date (if any)', description: 'A renewal reminder is sent before it lapses.' },
			{ fieldtype: 'Small Text', fieldname: 'notes', label: 'Notes' }
		],
		primary_action_label: 'Upload',
		primary_action(values) {
			frappe.call({
				method: 'crystal_alluminium_works.customer_documents.upload_customer_document',
				args: {
					customer: customer_name,
					document_type: document_type,
					file: values.file,
					expiry_date: values.expiry_date || null,
					pin_on_document: values.pin_on_document || '',
					notes: values.notes || ''
				},
				freeze: true,
				callback: () => {
					dialog.hide();
					refresh_customer_account(page, customer_name);
				}
			});
		}
	});
	dialog.show();
}

function open_customer_document_review_dialog(page, name, approve) {
	let go = (reason) => frappe.call({
		method: 'crystal_alluminium_works.customer_documents.review_customer_document',
		args: { name: name, approve: approve, reason: reason || '' },
		freeze: true,
	}).then(() => refresh_customer_account(page, page.customer_manager_current_customer));
	if (approve) {
		// A KRA PIN certificate whose PIN differs from the account's gets a way to fix it here,
		// instead of an error that sends Accounts off to find the right screen.
		frappe.call({
			method: 'crystal_alluminium_works.customer_documents.check_certificate_pin',
			args: { name: name },
			freeze: true,
		}).then(r => {
			let check = r.message || {};
			if (check.match) go();
			else open_pin_mismatch_dialog(page, name, check);
		});
		return;
	}
	frappe.prompt(
		{ fieldtype: 'Small Text', fieldname: 'reason', label: 'Why is it rejected? (Sales will see this)', reqd: 1 },
		(values) => go(values.reason),
		'Reject Document',
		'Reject'
	);
}

function open_pin_mismatch_dialog(page, name, check) {
	let esc = frappe.utils.escape_html;
	let cert = check.certificate_pin || '';
	let acct = check.account_pin || '';
	let dialog = new frappe.ui.Dialog({
		title: 'KRA PIN does not match',
		fields: [
			{
				fieldtype: 'HTML',
				options: `<div class="alert alert-warning" style="margin-bottom:8px;">
					<div>PIN on the certificate: <b>${esc(cert) || 'none'}</b></div>
					<div>PIN on the account: <b>${esc(acct) || 'none'}</b></div>
				</div>
				<p class="text-muted">Open the uploaded certificate and compare, then choose what is wrong.</p>`
			},
			{
				fieldtype: 'Select', fieldname: 'resolution', label: 'What is wrong?', reqd: 1,
				options: [
					{ value: 'certificate', label: 'The PIN was typed wrongly when the certificate was uploaded' },
					{ value: 'account', label: `The account has the wrong PIN — use ${cert || 'the certificate PIN'} on the account` },
					{ value: 'reject', label: 'The certificate is the wrong one — reject it' },
				],
				default: 'certificate',
			},
			{
				fieldtype: 'Data', fieldname: 'pin', label: 'PIN printed on the certificate',
				depends_on: 'eval:doc.resolution=="certificate"', mandatory_depends_on: 'eval:doc.resolution=="certificate"',
				default: cert,
			},
			{
				fieldtype: 'Small Text', fieldname: 'reason', label: 'Reason (Sales will see this)',
				depends_on: 'eval:doc.resolution=="reject"', mandatory_depends_on: 'eval:doc.resolution=="reject"',
				default: `The PIN on the certificate (${cert || 'none'}) does not match the PIN on the account (${acct || 'none'}). Please upload the correct certificate.`,
			},
		],
		primary_action_label: 'Resolve',
		primary_action(values) {
			frappe.call({
				method: 'crystal_alluminium_works.customer_documents.resolve_pin_mismatch',
				args: { name: name, resolution: values.resolution, pin: values.pin || '', reason: values.reason || '' },
				freeze: true,
			}).then(() => {
				dialog.hide();
				frappe.show_alert({
					message: values.resolution === 'reject' ? 'Certificate rejected' : 'PIN fixed and certificate checked',
					indicator: 'green'
				});
				refresh_customer_account(page, page.customer_manager_current_customer);
			});
		}
	});
	dialog.show();
}

function open_approve_credit_account_dialog(page, customer_name) {
	let d = page.customer_manager_documents || {};
	let dialog = new frappe.ui.Dialog({
		title: 'Approve Credit Account',
		fields: [
			{ fieldtype: 'HTML', options: '<p class="text-muted">Every required document has been checked by Accounts. Set the term and limit the account opens on.</p>' },
			...CAWTerms.fields('term', d.terms, d.requested_term || '', {}),
			{ fieldtype: 'Currency', fieldname: 'limit', label: 'Account Limit', default: d.requested_limit || 0, reqd: 1 },
			{ fieldtype: 'Small Text', fieldname: 'reason', label: 'Note for the account history' }
		],
		primary_action_label: 'Approve',
		primary_action(values) {
			let term = CAWTerms.resolve(values, 'term');
			if (term === null) return;
			frappe.call({
				method: 'crystal_alluminium_works.customer_documents.approve_credit_account',
				args: { customer: customer_name, term: term, limit: values.limit, reason: values.reason || '' },
				freeze: true,
				callback: () => {
					dialog.hide();
					frappe.show_alert({ message: 'Credit account approved', indicator: 'green' });
					refresh_customer_account(page, customer_name);
				}
			});
		}
	});
	dialog.show();
}
