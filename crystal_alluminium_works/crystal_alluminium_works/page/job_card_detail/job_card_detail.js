frappe.pages['job-card-detail'].on_page_load = function(wrapper) {
	var page = frappe.ui.make_app_page({
		parent: wrapper,
		title: 'Job Card',
		single_column: true
	});

	page.set_secondary_action('Back to Job Cards', function() {
		frappe.set_route('job-cards');
	});

	wrapper.page = page;
	load_ceiling_board_item_codes();
};

// Loaded from crystal_alluminium_works.api.get_ceiling_board_item_codes on page load —
// see CEILING_BOARD_ITEM_CODES in pricing_engine.py for the single source of truth.
// Seeded with the known codes as a fallback in case something renders before the fetch resolves.
let JC_CEILING_BOARD_ITEM_CODES = ['AC1', 'AC2'];

// Mirrors api.py PAYMENT_SETTLEMENT_TOLERANCE: a customer paying to the whole shilling
// (33,900 against 33,900.49) has settled the Job Card — cents alone are never chased.
const JC_PAYMENT_SETTLEMENT_TOLERANCE = 1;

function load_ceiling_board_item_codes() {
	frappe.call({
		method: 'crystal_alluminium_works.api.get_ceiling_board_item_codes',
		callback: function (r) {
			JC_CEILING_BOARD_ITEM_CODES = r.message || JC_CEILING_BOARD_ITEM_CODES;
		}
	});
}

frappe.pages['job-card-detail'].on_page_show = function(wrapper) {
	let page = wrapper.page || (wrapper.control ? wrapper.control.page : null);
	let route = frappe.get_route();
	let route_options = typeof frappe.get_route_options === 'function'
		? frappe.get_route_options()
		: (frappe.route_options || {});
	let job_card_name = route[1] || route_options.job_card || null;

	if (!page) {
		page = $(wrapper).data('page');
	}

	if (!job_card_name) {
		render_job_card_detail_missing(page);
		return;
	}

	load_single_job_card_detail(page, job_card_name);
};

function load_single_job_card_detail(page, job_card_name) {
	let $body = $(page.body);
	page.set_title(`Job Card: ${job_card_name}`);
	$body.html('<div style="padding:40px;text-align:center;color:var(--text-muted);">Loading job card...</div>');

	frappe.call({
		method: 'crystal_alluminium_works.api.get_job_card_detail',
		args: { name: job_card_name },
		callback: function(r) {
			let message = r.message || {};
			if (!message.job_card) {
				render_job_card_detail_missing(page);
				return;
			}

			page.set_title(`Job Card: ${message.job_card.name}`);
			$body.html(render_single_job_card_detail(
				message.job_card,
				message.quotation,
				message.history || [],
				message.sales_invoices || [],
				{
					quotation_amendment_pending: !!message.quotation_amendment_pending,
					invoice_amendment_pending: !!message.invoice_amendment_pending,
					invoices_awaiting_amendment: message.invoices_awaiting_amendment || []
				},
				message.released_items || [],
				message.stock_deductions || []
			));
			bind_single_job_card_detail_events(
				page,
				$body,
				message.job_card,
				message.quotation,
				message.history || [],
				message.sales_invoices || [],
				message.released_items || [],
				message.stock_deductions || []
			);
		}
	});
}

function render_job_card_detail_missing(page) {
	$(page.body).html(`
		<div style="padding:40px;text-align:center;color:var(--text-muted);">
			<h3 style="margin:0 0 8px;">No Job Card Selected</h3>
			<p style="margin:0 0 18px;">Open a job card from the Job Cards list.</p>
			<button class="btn btn-primary" onclick="frappe.set_route('job-cards')">View Job Cards</button>
		</div>
	`);
}

function normalize_job_card_payment_mode(value) {
	return String(value || '').trim().toLowerCase() === 'cash customer' || String(value || '').trim().toLowerCase() === 'cash'
		? 'cash'
		: 'invoice';
}

function get_job_card_payment_mode_label(value) {
	return normalize_job_card_payment_mode(value) === 'cash' ? 'Cash Customer' : 'Invoice Customer';
}

function get_job_card_payment_option_choices(payment_mode) {
	// Actual Mode of Payment names — the option IS the method, deposit derived from it.
	return ['Cash', 'Paybill', 'Cheque', 'PESALINK'];
}

// The Payment Method dropdown starts on Paybill when it's offered (cash customers); staff can
// still pick another method. Only the modal's starting selection — saved payments are untouched.
function get_default_job_card_payment_option(options) {
	return options.includes('Paybill') ? 'Paybill' : (options[0] || '');
}

function refresh_job_card_payment_options(dialog, selected_option) {
	let payment_mode = dialog.get_value('payment_mode');
	let options = get_job_card_payment_option_choices(payment_mode);
	let next_option = options.includes(selected_option) ? selected_option : get_default_job_card_payment_option(options);
	dialog.set_df_property('payment_option', 'options', options.join('\n'));
	dialog.set_value('payment_option', next_option);

	// An Invoice Customer pays through the Payments page against their invoice, so there is no
	// payment method or amount to capture here (same as the Create Job Card modal). The method
	// keeps a value — the Job Card's Payment Option is mandatory — but is neither shown nor required.
	let is_invoice = normalize_job_card_payment_mode(payment_mode) === 'invoice';
	dialog.set_df_property('payment_option', 'hidden', is_invoice ? 1 : 0);
	dialog.set_df_property('payment_option', 'reqd', is_invoice ? 0 : 1);
	dialog.set_df_property('payment_amount', 'hidden', is_invoice ? 1 : 0);
	dialog.set_df_property('record_payment_section', 'hidden', is_invoice ? 1 : 0);
	dialog.set_df_property('balance_amount', 'label', is_invoice ? 'Amount to Invoice' : 'Balance');

	// The chosen payment_option is the Mode of Payment, so derive its deposit account.
	refresh_job_card_deposit_to_options(dialog);
}

function refresh_job_card_payment_capture_fields(dialog) {
	let has_new_payment = flt(dialog.get_value('payment_amount') || 0) > 0;

	// deposit_to is auto-derived (read-only) and only relevant when a deposit is captured.
	dialog.set_df_property('deposit_to', 'hidden', has_new_payment ? 0 : 1);

	// The Reference field is entered manually: cheque/transfer number for bank-type modes of
	// payment (required), the M-Pesa transaction code for phone-type (Paybill) — same as the
	// Create Job Card modal in quotation_manager.js.
	let mop_type = (dialog._mode_of_payment_type || '').toLowerCase();
	let mop_is_bank_type = mop_type === 'bank';
	let mop_is_phone_type = mop_type === 'phone';
	let reference_visible = has_new_payment && (mop_is_bank_type || mop_is_phone_type);
	dialog.set_df_property('reference', 'label', mop_is_phone_type ? 'M-Pesa Code' : 'Reference');
	dialog.set_df_property('reference', 'hidden', reference_visible ? 0 : 1);
	// A hidden reference is still submitted, so it must not keep a value typed earlier.
	if (!reference_visible && dialog.get_value('reference')) {
		dialog.set_value('reference', '');
	}
	// Bank types need their reference; the Paybill M-Pesa code is optional but, when entered, must be
	// one Safaricom has confirmed (see validate_job_card_payment_reference / mpesa_link.py).
	dialog.set_df_property('reference', 'reqd', (reference_visible && mop_is_bank_type) ? 1 : 0);
}

async function refresh_job_card_deposit_to_options(dialog) {
	// The payment_option IS the Mode of Payment now.
	let payment_method = dialog.get_value('payment_option');

	if (!payment_method) {
		dialog._mode_of_payment_type = null;
		dialog._deposit_to_account_type = null;
		refresh_job_card_payment_capture_fields(dialog);
		return;
	}

	// Changing the method quickly leaves several lookups in flight; only the latest may land, or
	// an older answer leaves the previous method's account in the read-only Deposit To. The
	// server derives the account itself anyway (api.py _mode_of_payment_deposit_account).
	let request_id = (dialog._deposit_to_request_id || 0) + 1;
	dialog._deposit_to_request_id = request_id;
	let response = await frappe.call({
		method: 'crystal_alluminium_works.api.get_mode_of_payment_account_info',
		args: { payment_method: payment_method }
	});
	if (request_id !== dialog._deposit_to_request_id) {
		return;
	}
	let info = (response && response.message) || {};
	dialog._mode_of_payment_type = info.mode_of_payment_type || null;
	dialog._deposit_to_account_type = info.account_type || null;

	if (info.default_account) {
		await dialog.set_value('deposit_to', info.default_account);
	}

	refresh_job_card_payment_capture_fields(dialog);
}

// Billing Type decides cash vs invoice, with the KRA PIN only as a fallback when it's unset —
// same rule as quotation_manager.js get_customer_billing_payment_mode.
function get_customer_billing_payment_mode(customer) {
	let billing_type = customer && customer.custom_customer_billing_type;
	if (billing_type === 'Cash Customer') return 'cash';
	if (billing_type === 'Invoice Customer') return 'invoice';
	return customer && customer.tax_id ? 'invoice' : 'cash';
}

async function get_job_card_customer_defaults(customer_name) {
	if (!customer_name) {
		return {};
	}

	try {
		let customer = await frappe.db.get_doc('Customer', customer_name);
		return {
			customer: customer.name,
			customer_name: customer.customer_name || customer.name,
			customer_pin: customer.tax_id || '',
			phone_number: customer.mobile_no || customer.phone || '',
			payment_mode: get_customer_billing_payment_mode(customer)
		};
	} catch (e) {
		try {
			let customers = await frappe.db.get_list('Customer', {
				filters: { customer_name: customer_name },
				fields: ['name', 'customer_name', 'tax_id', 'mobile_no', 'phone', 'custom_customer_billing_type'],
				limit: 1
			});
			let customer = customers && customers[0];
			return customer ? {
				customer: customer.name,
				customer_name: customer.customer_name || customer.name,
				customer_pin: customer.tax_id || '',
				phone_number: customer.mobile_no || customer.phone || '',
				payment_mode: get_customer_billing_payment_mode(customer)
			} : {};
		} catch (search_error) {
			return {};
		}
	}
}

function get_settled_job_card_balance(balance) {
	balance = flt(Math.max(flt(balance), 0), 2);
	return balance < JC_PAYMENT_SETTLEMENT_TOLERANCE ? 0 : balance;
}

function update_job_card_balance(dialog) {
	let payment_limit = flt(dialog._payment_limit !== undefined && dialog._payment_limit !== null
		? dialog._payment_limit
		: dialog.get_value('quotation_amount') || 0);
	dialog.set_value('balance_amount', payment_limit);

	// A payment that falls short by cents alone settles the Job Card on save — say so, since
	// the Balance shown above still carries them.
	let payment_amount = flt(dialog.get_value('payment_amount') || 0);
	let shortfall = flt(payment_limit - payment_amount, 2);
	let settles = payment_amount > 0 && shortfall > 0 && get_settled_job_card_balance(shortfall) === 0;
	let description = settles
		? __('{0} short in cents only — the Job Card will be marked fully paid.', [format_currency(shortfall, 'KES')])
		: '';
	if ((dialog.fields_dict.balance_amount.df.description || '') !== description) {
		dialog.set_df_property('balance_amount', 'description', description);
	}
}

function get_job_card_outstanding_balance(job_card, quotation_amount) {
	let total = flt(quotation_amount || 0);
	if (!job_card) {
		return total;
	}

	let balance = flt(job_card.balance_amount || 0);
	let paid = flt(job_card.payment_amount || 0);
	if (balance <= 0 && paid < total) {
		return get_settled_job_card_balance(total - paid);
	}

	return get_settled_job_card_balance(balance);
}

function validate_job_card_payment_amount(dialog) {
	let payment_limit = flt(dialog._payment_limit !== undefined && dialog._payment_limit !== null
		? dialog._payment_limit
		: dialog.get_value('quotation_amount') || 0, 2);
	let payment_amount = flt(dialog.get_value('payment_amount') || 0, 2);

	if (payment_amount < 0) {
		frappe.msgprint(__('Payment amount cannot be less than zero.'));
		return false;
	}

	if (payment_amount > payment_limit) {
		frappe.msgprint(__('Payment amount cannot exceed the current balance amount of {0}.', [
			format_currency(payment_limit)
		]));
		return false;
	}

	return true;
}

function validate_job_card_payment_capture(dialog) {
	let has_new_payment = flt(dialog.get_value('payment_amount') || 0) > 0;

	if (!has_new_payment) {
		return true;
	}

	if (!dialog.get_value('payment_option')) {
		frappe.msgprint(__('Please select a Payment Method to record this payment.'));
		return false;
	}

	if (!dialog.get_value('deposit_to')) {
		frappe.msgprint(__('No deposit account is configured for the selected payment method. Please configure its Mode of Payment Account.'));
		return false;
	}

	let mop_is_bank_type = (dialog._mode_of_payment_type || '').toLowerCase() === 'bank';
	if (mop_is_bank_type && !(dialog.get_value('reference') || '').trim()) {
		frappe.msgprint(__('Please enter a Reference to record this payment.'));
		return false;
	}

	return true;
}

async function validate_job_card_payment_reference(dialog) {
	// The Job Card is saved before the payment is recorded, so an M-Pesa code the server
	// would reject (never sent by Safaricom, already used, or more than M-Pesa received) — or a
	// bank reference repeating a payment already recorded for this customer — must be
	// caught here — otherwise the save would go through with no payment behind it. Same rule
	// Payments.validate enforces; see mpesa_link.py.
	let amount = flt(dialog.get_value('payment_amount') || 0);
	let reference = (dialog.get_value('reference') || '').trim();
	let mop_is_phone_type = (dialog._mode_of_payment_type || '').toLowerCase() === 'phone';
	let mop_is_bank_type = (dialog._mode_of_payment_type || '').toLowerCase() === 'bank';
	if (amount <= 0 || !reference || !(mop_is_phone_type || mop_is_bank_type)) {
		return true;
	}

	try {
		await frappe.xcall('crystal_alluminium_works.mpesa_link.check_payment_reference', {
			reference: reference,
			amount: amount,
			payment_method: dialog.get_value('payment_option'),
			customer: dialog.get_value('customer')
		});
		return true;
	} catch (e) {
		// The server's own error dialog has already explained why. Nothing is saved; the
		// payment part of the form goes back to how it opened, so the rejected code can't
		// be kept and re-submitted under another method.
		reset_job_card_payment_capture(dialog);
		return false;
	}
}

function reset_job_card_payment_capture(dialog) {
	refresh_job_card_payment_options(dialog, dialog._saved_payment_option);
	dialog.set_value('reference', '');
	dialog.set_value('payment_amount', 0);
	update_job_card_balance(dialog);
	refresh_job_card_payment_capture_fields(dialog);
}

async function apply_job_card_customer_defaults(dialog) {
	let customer = dialog.get_value('customer');
	if (!customer && dialog.fields_dict.customer && dialog.fields_dict.customer.$input) {
		customer = dialog.fields_dict.customer.$input.val();
	}
	if (!customer) return;
	let customer_defaults = await get_job_card_customer_defaults(customer);
	let customer_name = customer_defaults.customer_name || '';
	let phone = customer_defaults.phone_number || '';
	let pin = customer_defaults.customer_pin || '';
	// Cash job cards all share the same walk-in Customer record, so the Customer doctype
	// itself carries no name/phone/PIN — as long as the Customer field still points at
	// this job card's own customer, prefer the real walk-in details already on the job
	// card (captured from the quotation) instead of the shared record's generic ones.
	// This handler also fires when the dialog sets its own initial default value, so
	// without this guard it silently overwrites the job card's real name with "Cash
	// Customer" the moment the dialog opens.
	if (customer === dialog._quotation_customer) {
		customer_name = dialog._quotation_customer_name || customer_name;
		phone = dialog._quotation_customer_phone || phone;
		pin = dialog._quotation_customer_pin || pin;
	}
	await dialog.set_value('customer_name', customer_name);
	await dialog.set_value('customer_pin', pin);
	await dialog.set_value('phone_number', phone);
}

function queue_job_card_customer_defaults(dialog) {
	clearTimeout(dialog._job_card_customer_defaults_timer);
	dialog._job_card_customer_defaults_timer = setTimeout(function() {
		apply_job_card_customer_defaults(dialog);
	}, 300);
}



// "Cutoffs" is a value in the Item Consumed field (Glass Consumed column), not a size.
// It means the company built a new product from unmeasured scrap/off-cuts rather than a
// tracked sheet item, so the size is pinned to the permanent 1 x 1 = 1 SFT entry (see
// Glass Sheet Sizes), Pcs becomes N/A, and the row never contributes to stock deduction.
const JC_CUTOFF_ITEM_CONSUMED = 'Cutoffs';
const JC_CUTOFF_SIZE_VALUE = '1 x 1';

function jc_is_cutoff_item(item_consumed) {
	return String(item_consumed || '').trim().toLowerCase() === JC_CUTOFF_ITEM_CONSUMED.toLowerCase();
}

// Cutoffs pins Size to 1 x 1 and locks it; anything else drops the 1 x 1 option entirely.
function jc_sync_cutoff_size($size, is_cutoff) {
	let $option = $size.find(`option[value="${JC_CUTOFF_SIZE_VALUE}"]`);
	if (is_cutoff) {
		if (!$option.length) {
			$size.append(`<option value="${JC_CUTOFF_SIZE_VALUE}">${JC_CUTOFF_SIZE_VALUE}</option>`);
		}
		$size.val(JC_CUTOFF_SIZE_VALUE).prop('disabled', true);
	} else {
		if ($size.val() === JC_CUTOFF_SIZE_VALUE) $size.val('');
		$option.remove();
		$size.prop('disabled', false);
	}
}

// Real sheet sizes only: 1 x 1 is the Cutoffs placeholder, so it is never offered for a real
// item. jc_sync_cutoff_size adds it back only while Consumed is Cutoffs.
function jc_sheet_size_options_html(configs, selected_size) {
	return configs
		.filter(c => c.size !== JC_CUTOFF_SIZE_VALUE)
		.map(c => `<option value="${c.size}" ${c.size === selected_size ? 'selected' : ''}>${c.size}</option>`)
		.join('');
}

// Total SFT this quotation row is billed on — Cut Size/Custom and Laminated
// rows are both billed on custom_area_sqft * qty (see get_job_card_row_quantities).
// Only used here to flag a Quotation data problem (missing Width/Height), never to
// cap or judge what was actually consumed.
function jc_get_row_need_sft(row) {
	if (jc_is_tracked_sheet_row(row)) {
		return flt(row.custom_sheet_sft || 0) * flt(row.custom_sheet_pcs || 0) || flt(row.qty || 0);
	}
	// Toughened glass is sold by the piece, so a row with no area still has something to cover.
	return flt(row.custom_area_sqft || 0) * flt(row.qty || 0)
		|| (row.custom_glass_type === 'Toughened' ? flt(row.qty || 0) : 0);
}

// Toughened glass is received and sold in pieces, not sheet sizes: its Glass Consumed entry
// takes a Pcs count and no Size (api._is_toughened_piece_entry).
function jc_is_toughened_code(toughened_codes, item_code) {
	return !!item_code && toughened_codes.has(String(item_code).trim());
}

// Turns the Size dropdown off for a toughened item (and back on otherwise). Cutoffs is handled
// by jc_sync_cutoff_size and takes precedence, so call this after it.
function jc_sync_toughened_size($size, is_toughened, is_cutoff) {
	if (is_cutoff) return;
	let $blank = $size.find('option[value=""]').first();
	if (is_toughened) {
		$size.val('').prop('disabled', true);
		$blank.text('N/A — by pcs');
	} else {
		$blank.text('');
	}
}

// Ordinary glass sold as whole sheets (api._is_tracked_sheet_row). It only comes to JC
// Operations when its own size was out of stock and it was cut from another sheet.
function jc_is_tracked_sheet_row(row) {
	return row.custom_product_category === 'Glass'
		&& row.custom_glass_sale_mode === 'Sheet'
		&& !!row.custom_sheet_size
		&& row.custom_glass_type !== 'Laminated';
}

// JC Operations marker for a Sheet row sold whole from stock (api._is_skip_sheet): nothing
// was cut, so the release deducts the sold sheet size.
function jc_is_skip_entry(sheet) {
	return !!(sheet && sheet.skip);
}

// Produce keys whose Sheet rows were saved as Skip.
function jc_skipped_keys_from_saved_data(items, saved_data) {
	let keys = new Set();
	items.forEach(item => {
		if ((saved_data[item.name] || []).some(jc_is_skip_entry)) keys.add(jc_produce_key(item));
	});
	return keys;
}

// What a Glass Consumed entry "produces". Cut-size and laminated rows are matched by item
// code; a Sheet row gets its own key so it never shares entries with cut glass of the same
// code (api.get_jc_operations_locked_items returns the same keys).
function jc_produce_key(row) {
	return jc_is_tracked_sheet_row(row) ? `${row.item_code}::sheet::${row.custom_sheet_size}` : row.item_code;
}

// Turns the flat "Glass Consumed" ledger (item/size/pcs + which item code it
// produces) into the per-row map the backend has always expected
// ({row_name: [{item_consumed, size, pcs, is_cutoff}]}) — this is the "background"
// step: staff never pick a row, but every row still gets entries
// save_jc_operations_consumption/_validate_glass_consumption/the repack logic in
// api.py already know how to read, so none of that backend code has to change.
//
// The factory's actual consumption (offcuts used, sheets wasted, etc.) can never be
// derived from theoretical area, so this never caps, drains, or second-guesses what
// staff typed — whatever pcs they entered for a code is exactly what gets saved and
// deducted, in full, against the first row producing that code (see below for why
// that's safe). The only thing this still enforces is "did they log something at
// all" — not "does it match what we calculated".
function jc_allocate_ledger_to_rows(items, ledger, skipped_keys) {
	let by_code = {};
	items.forEach(item => {
		let key = jc_produce_key(item);
		(by_code[key] = by_code[key] || []).push(item);
	});

	let consumption = {};
	let missing = [];
	let zero_area_rows = [];

	Object.keys(by_code).forEach(code => {
		if (skipped_keys && skipped_keys.has(code)) {
			// Sheet sold whole from stock: recorded as Skip, deducted at release as the sold size.
			by_code[code].forEach(row => { consumption[row.name] = [{ skip: 1 }]; });
			return;
		}
		let entries = ledger.filter(e => e.produces === code);
		let has_entry = entries.some(e => e.is_cutoff || flt(e.pcs) > 0);
		let rows = by_code[code];
		let assigned_primary = false;

		rows.forEach(row => {
			if (jc_get_row_need_sft(row) <= 0.0001) {
				// A Resized/Laminated row with no area is a Quotation data problem (missing
				// width/height), not "nothing to consume" — flag it instead of silently
				// waving it through, so billing stays blocked until it's actually fixed.
				zero_area_rows.push({ key: code, item_code: row.item_code, item_name: row.item_name });
				return;
			}

			if (!has_entry) {
				return;
			}

			if (!assigned_primary) {
				// api.py deducts stock separately per Quotation row, so every entry the
				// user typed for this code is handed, as-is, to exactly one row — the
				// first eligible one — to avoid deducting the same typed pcs more than once.
				consumption[row.name] = entries.map(e => ({
					item_consumed: e.is_cutoff ? JC_CUTOFF_ITEM_CONSUMED : e.item_consumed,
					size: e.is_cutoff ? JC_CUTOFF_SIZE_VALUE : e.size,
					pcs: e.is_cutoff ? null : flt(e.pcs),
					is_cutoff: e.is_cutoff ? 1 : 0
				}));
				assigned_primary = true;
			} else {
				// Other rows sharing this same code already had their stock deducted
				// against the row above — mark them covered without deducting again.
				consumption[row.name] = [{ item_consumed: JC_CUTOFF_ITEM_CONSUMED, size: JC_CUTOFF_SIZE_VALUE, pcs: null, is_cutoff: 1 }];
			}
		});

		if (!has_entry) {
			missing.push({ key: code, item_code: rows[0].item_code, item_name: rows[0].item_name });
		}
	});

	return { consumption, missing, zero_area_rows };
}

function jc_ledger_entry_key(entry) {
	return `${entry.item_consumed}||${entry.size}||${entry.produces}`;
}

// Rebuilds an editable ledger from the row-keyed JSON already on the Job Card
// (from an older save, or this same flow's own last save), so reopening JC
// Operations doesn't lose what was entered — entries for the same
// (item consumed, size, code produced) across different rows are just summed,
// since only the aggregate matters to the allocator above.
function jc_ledger_from_saved_data(items, saved_data) {
	let item_by_row = {};
	items.forEach(item => { item_by_row[item.name] = item; });

	// jc_allocate_ledger_to_rows gives a code's real sheets to its first row and a lone
	// Cutoffs placeholder to every other row of that code. Those placeholders are not
	// something the user entered — reading them back used to surface a phantom
	// "Cutoffs → <code>" row on reopen. Skip them whenever the code has real sheets saved.
	let is_placeholder = sheets => (sheets || []).length === 1 &&
		(!!sheets[0].is_cutoff || jc_is_cutoff_item(sheets[0].item_consumed));
	let codes_with_real_sheets = new Set();
	saved_data = Object.fromEntries(Object.entries(saved_data || {}).map(
		([row_name, sheets]) => [row_name, (sheets || []).filter(sheet => !jc_is_skip_entry(sheet))]
	));
	Object.keys(saved_data || {}).forEach(row_name => {
		let item = item_by_row[row_name];
		if (item && !is_placeholder(saved_data[row_name]) && (saved_data[row_name] || []).length) {
			codes_with_real_sheets.add(jc_produce_key(item));
		}
	});

	let by_key = {};
	Object.keys(saved_data || {}).forEach(row_name => {
		let item = item_by_row[row_name];
		if (!item) return;
		if (codes_with_real_sheets.has(jc_produce_key(item)) && is_placeholder(saved_data[row_name])) return;
		(saved_data[row_name] || []).forEach(sheet => {
			let is_cutoff = !!sheet.is_cutoff || jc_is_cutoff_item(sheet.item_consumed);
			let entry = {
				item_consumed: is_cutoff ? JC_CUTOFF_ITEM_CONSUMED : (sheet.item_consumed || ''),
				size: is_cutoff ? JC_CUTOFF_SIZE_VALUE : (sheet.size || ''),
				pcs: is_cutoff ? 0 : flt(sheet.pcs),
				is_cutoff: is_cutoff,
				produces: jc_produce_key(item)
			};
			let key = jc_ledger_entry_key(entry);
			if (by_key[key]) {
				by_key[key].pcs += entry.pcs;
			} else {
				by_key[key] = entry;
			}
		});
	});
	return Object.values(by_key);
}

// Every Sheet-mode row still to go out is listed: log the sheet actually cut, or tick Skip when
// it is sold whole from stock. options.sheet_rows: rows a release found short in stock (see
// confirm_sheet_release_stock), flagged so staff log the sheet they cut instead of skipping.
function open_jc_operations_modal(page, job_card, quotation, options) {
	let extra_sheet_rows = new Set((options || {}).sheet_rows || []);
	if (!job_card.quotation) {
		return;
	}

	// The `quotation` passed in only carries the summary fields get_job_card_detail
	// sends down (no custom_area_sqft) — fetch the full doc so the allocator above
	// has the real area to work against, same reasoning as the partial invoice modal.
	Promise.all([
		frappe.db.get_doc('Quotation', job_card.quotation),
		frappe.db.get_value('CAW Job Card', job_card.name, 'custom_sheet_consumption_json'),
		new Promise(resolve => frappe.call({ method: 'crystal_alluminium_works.api.get_glass_sheet_configs', callback: r => resolve(r.message || []) })),
		new Promise(resolve => frappe.call({ method: 'crystal_alluminium_works.api.get_all_glass_items', callback: r => resolve(r.message || []) })),
		new Promise(resolve => frappe.call({
			method: 'crystal_alluminium_works.api.get_jc_operations_locked_items',
			args: { job_card_name: job_card.name },
			callback: r => resolve(r.message || [])
		}))
	]).then(([full_quotation, saved_json_r, configs, glass_items, locked_item_codes]) => {
		let saved_data = {};
		try {
			// frappe.db.get_value(doctype, name, fieldname) resolves to {message: {fieldname: value}}.
			let saved_json = ((saved_json_r || {}).message || {}).custom_sheet_consumption_json;
			if (saved_json) {
				saved_data = JSON.parse(saved_json);
			}
		} catch (e) {}

		// Sheet rows: every one still to go out, plus any with something already saved.
		let items = (full_quotation.items || []).filter(item =>
			(item.custom_product_category === 'Glass' &&
				(item.custom_glass_sale_mode === 'Resized' || item.custom_glass_type === 'Laminated')) ||
			(jc_is_tracked_sheet_row(item) &&
				(get_partial_native_full(item) - flt(item.custom_collected_qty || 0) > 0.0001
					|| (saved_data[item.name] || []).length))
		);
		items = items.slice().sort((a, b) => (a.item_code || '').localeCompare(b.item_code || ''));

		if (items.length === 0) {
			// The JC Operations button is hidden whenever there are no such items
			// (see has_jc_operations_items), so this is just a defensive guard.
			return;
		}

		let sheet_items = items.filter(jc_is_tracked_sheet_row);
		let sheet_codes = new Set(sheet_items.map(item => item.item_code));
		// Non-Laminated cut-size codes present on this job card can be auto-matched — typing
		// that exact code as "Consumed" is enough to know what it produces. A code also sold
		// as a Sheet row here is ambiguous, so it is picked from Produces instead.
		let cut_size_codes = new Set(
			items.filter(item => item.custom_glass_type !== 'Laminated' && !jc_is_tracked_sheet_row(item))
				.map(item => item.item_code)
				.filter(code => !sheet_codes.has(code))
		);
		// Every distinct code (Cut Size or Laminated) — and each Sheet row's own key — is a
		// valid target for an explicit "Produces" pick; Cutoffs can cover any kind of row.
		let produce_options = [];
		let seen_codes = new Set();
		items.forEach(item => {
			let key = jc_produce_key(item);
			if (seen_codes.has(key)) return;
			seen_codes.add(key);
			let label = jc_is_tracked_sheet_row(item)
				? `${item.item_code} — ${item.item_name} (Sheet ${item.custom_sheet_size})`
				: `${item.item_code} — ${item.item_name}`;
			produce_options.push({ code: key, name: item.item_name, label: label });
		});

		let ledger = jc_ledger_from_saved_data(items, saved_data);
		// Sheet rows ticked Skip (sold whole from stock). A row a release just found short is
		// un-skipped so the sheet actually cut gets logged.
		let skipped_keys = jc_skipped_keys_from_saved_data(items, saved_data);
		items.forEach(item => { if (extra_sheet_rows.has(item.name)) skipped_keys.delete(jc_produce_key(item)); });
		// Codes whose stock entry is already posted — their Glass Consumed entries can't be
		// edited or removed any more (see api.py get_jc_operations_locked_items).
		let locked_codes = new Set(locked_item_codes || []);
		let toughened_codes = new Set(
			(glass_items || []).filter(i => i.custom_glass_type === 'Toughened').map(i => String(i.item_code).trim())
		);
		let is_toughened = code => jc_is_toughened_code(toughened_codes, code);
		// Index into `ledger` of the row currently open for inline editing, if any.
		let editing_idx = null;

		let d = new frappe.ui.Dialog({
			title: 'JC Operations (Glass Consumed)',
			size: 'extra-large',
			fields: [{ fieldname: 'html', fieldtype: 'HTML' }],
			primary_action_label: 'Save',
			primary_action: function() {
				if (editing_idx !== null) {
					frappe.msgprint('Finish editing the Glass Consumed row first — press ✓ to apply the change or ✕ to discard it.');
					return;
				}
				let { consumption, missing, zero_area_rows } = jc_allocate_ledger_to_rows(items, ledger, skipped_keys);
				if (missing.length > 0 || zero_area_rows.length > 0) {
					let lines = missing.map(m =>
						`"${frappe.utils.escape_html(m.item_name)}" (${frappe.utils.escape_html(m.item_code)}) has no Glass Consumed logged yet${m.key.includes('::sheet::') ? ' — log the sheet cut, or tick Skip if it was sold whole' : ''}.`
					).concat(zero_area_rows.map(z =>
						`"${frappe.utils.escape_html(z.item_name)}" (${frappe.utils.escape_html(z.item_code)}) has no area set on the Quotation — fix its Width/Height there before it can be configured here.`
					));
					frappe.msgprint({
						title: 'Cannot save yet',
						indicator: 'red',
						message: lines.join('<br>')
					});
					return;
				}
				d.get_primary_btn().prop('disabled', true);
				// Raw glass short in the store is a warning: the first call saves nothing and
				// returns the shortfalls; confirming saves anyway, noted on the Job Card.
				let save = function(confirm_shortage) {
					frappe.call({
						method: 'crystal_alluminium_works.api.save_jc_operations_consumption',
						args: {
							job_card_name: job_card.name,
							consumption_json: JSON.stringify(consumption),
							confirm_shortage: confirm_shortage ? 1 : 0
						},
						callback: function(r) {
							let shortfalls = (r.message || {}).shortfalls || [];
							if (shortfalls.length) {
								let sft = v => flt(v, 2).toLocaleString('en-US', { maximumFractionDigits: 2 });
								let lines = shortfalls.map(s =>
									`<li><b>${frappe.utils.escape_html(s.item)}</b>: needs ${sft(s.needed)} sft, has ${sft(s.available)} sft</li>`
								).join('');
								frappe.confirm(
									`<ul>${lines}</ul>Save anyway? A note will be added to this Job Card.`,
									() => save(true),
									() => d.get_primary_btn().prop('disabled', false)
								).set_title(__('Low stock on the system'));
								return;
							}
							d.hide();
							frappe.show_alert({message: 'Saved successfully', indicator: 'green'});
							load_single_job_card_detail(page, job_card.name);
						},
						error: function() {
							d.get_primary_btn().prop('disabled', false);
						}
					});
				};
				save(false);
			}
		});

		let datalist_html = `
			<datalist id="all-glass-items">
				<option value="${JC_CUTOFF_ITEM_CONSUMED}">Cutoffs (no stock deducted)</option>
				${glass_items.map(i => `<option value="${jc_escape(i.item_code)}">${jc_escape(i.item_name || i.item_code)}</option>`).join('')}
			</datalist>
		`;

		let produces_options_html = produce_options
			.map(o => `<option value="${jc_escape(o.code)}">${jc_escape(o.label)}</option>`)
			.join('');

		let summary_rows_html = items.map(item => {
			let is_sheet = jc_is_tracked_sheet_row(item);
			let sheets_left = flt(get_partial_native_full(item) - flt(item.custom_collected_qty || 0), 3);
			return `
			<tr class="jc-glass-item-row" data-row-name="${jc_escape(item.name)}" data-produce-key="${jc_escape(jc_produce_key(item))}">
				<td>${jc_escape(item.item_code)}</td>
				<td>${jc_escape(item.item_name)}${is_sheet ? ` <span class="text-muted">(Sheet ${jc_escape(item.custom_sheet_size)})</span>` : ''}</td>
				<td style="text-align:right;">${is_sheet ? jc_number(sheets_left, 0) : jc_number(item.custom_numbering, 0)}</td>
				<td style="text-align:right;">${jc_number(item.qty, 3)}</td>
				<td>${jc_escape(item.uom)}</td>
				<td style="text-align:center;">${is_sheet ? `<input type="checkbox" class="jc-skip-sheet" data-produce-key="${jc_escape(jc_produce_key(item))}" title="Sold whole from stock — nothing cut">` : ''}</td>
				<td class="jc-item-status text-muted">-</td>
			</tr>
		`;
		}).join('');

		let short_items = sheet_items.filter(item => extra_sheet_rows.has(item.name));
		let sheet_note_html = sheet_items.length ? `
			<div style="margin-bottom:12px; padding:10px 14px; border-radius:8px; background:#fff3cd; border:1px solid #ffe69c; color:#664d03; font-size:13px;">
				Glass sold in sheets: tick <b>Skip</b> when the sheet goes out whole from stock (deducted
				at release as the sold size). If it was cut from another sheet, log the sheet used for the
				sheets still to go out (Pcs column): that stock is deducted when you save, and later
				releases of the row won't deduct it again.
				${short_items.length ? `<br><b>Short in stock — log the sheet cut for:
				${short_items.map(item => `${jc_escape(item.item_code)} ${jc_escape(item.custom_sheet_size)}`).join(', ')}</b>` : ''}
			</div>
		` : '';

		let html = `
			${sheet_note_html}
			<table class="table table-bordered">
				<thead>
					<tr>
						<th>Item Code</th>
						<th>Item Name</th>
						<th style="text-align:right;">Pcs</th>
						<th style="text-align:right;">Qty</th>
						<th>UOM</th>
						${sheet_items.length ? '<th style="text-align:center;" title="Sheet sold whole from stock — nothing cut">Skip</th>' : '<th></th>'}
						<th>Status</th>
					</tr>
				</thead>
				<tbody>${summary_rows_html}</tbody>
			</table>
			${datalist_html}

			<div class="jc-all-zero-area-msg" style="display:none; margin-top:18px; padding:12px 16px; border-radius:8px; background:#fdecea; border:1px solid #f5c2c0; color:#a94442; font-size:13px;">
				Every item above has no area set on the Quotation — fix Width/Height there
				first. There's nothing to log here until at least one item has a real area.
			</div>
			<div class="jc-glass-consumed-section">
				<h6 style="margin:18px 0 8px;">Glass Consumed</h6>
				<div style="display:flex; gap:8px; align-items:flex-end; flex-wrap:wrap; margin-bottom:10px;">
					<div style="flex: 0 0 200px;">
						<label class="text-muted small" style="display:block;">Consumed</label>
						<input type="text" class="form-control input-sm jc-ledger-consumed" list="all-glass-items" placeholder="Item or Cutoffs...">
					</div>
					<div style="flex: 0 0 140px;">
						<label class="text-muted small" style="display:block;">Size</label>
						<select class="form-control input-sm jc-ledger-size">
							<option value=""></option>
							${jc_sheet_size_options_html(configs, '')}
						</select>
					</div>
					<div style="flex: 0 0 80px;">
						<label class="text-muted small" style="display:block;">Pcs</label>
						<input type="number" class="form-control input-sm jc-ledger-pcs" min="1" step="1">
					</div>
					<div class="jc-ledger-produces-wrap" style="flex: 0 0 220px; display:none;">
						<label class="text-muted small" style="display:block;">Produces</label>
						<select class="form-control input-sm jc-ledger-produces">
							<option value="">Select item...</option>
							${produces_options_html}
						</select>
					</div>
					<span class="jc-ledger-balance-lbl text-info small" style="min-width:60px;"></span>
					<button class="btn btn-primary btn-sm jc-ledger-add-btn">Add</button>
				</div>
				<table class="table table-bordered table-sm">
					<thead>
						<tr>
							<th>Consumed</th>
							<th>Size</th>
							<th style="text-align:right;">Pcs</th>
							<th>Produces</th>
							<th></th>
						</tr>
					</thead>
					<tbody class="jc-ledger-rows"></tbody>
				</table>
			</div>
		`;

		d.fields_dict.html.$wrapper.html(html);
		// Scroll the body only, so the title and Save button stay visible.
		d.$wrapper.find('.modal-body').css({ 'max-height': '70vh', 'overflow-y': 'auto' });

		let produce_label_by_code = {};
		produce_options.forEach(o => { produce_label_by_code[o.code] = o.label; });

		let render_ledger_view_row = function(entry, idx) {
			let actions = locked_codes.has(entry.produces)
				? `<span class="text-muted" title="Stock for ${jc_escape(produce_label_by_code[entry.produces] || entry.produces)} was already deducted when this Job Card was saved — cancel that Stock Entry before changing this row."><i class="fa fa-lock"></i></span>`
				: `<button class="btn btn-default btn-xs jc-ledger-edit-btn" data-idx="${idx}" title="Edit"><i class="fa fa-pencil"></i></button>
				   <button class="btn btn-default btn-xs jc-ledger-remove-btn" data-idx="${idx}" title="Remove"><i class="fa fa-trash text-danger"></i></button>`;
			return `
				<tr>
					<td>${jc_escape(entry.item_consumed)}</td>
					<td>${entry.size ? jc_escape(entry.size) : (entry.is_cutoff ? '' : '<span class="text-muted">by pcs</span>')}</td>
					<td style="text-align:right;">${entry.is_cutoff ? 'N/A' : jc_number(entry.pcs, 0)}</td>
					<td>${jc_escape(produce_label_by_code[entry.produces] || entry.produces)}</td>
					<td style="white-space:nowrap;">${actions}</td>
				</tr>
			`;
		};

		let render_ledger_edit_row = function(entry, idx) {
			let produces_options = produce_options
				.map(o => `<option value="${jc_escape(o.code)}" ${o.code === entry.produces ? 'selected' : ''}>${jc_escape(o.label)}</option>`)
				.join('');
			return `
				<tr class="jc-ledger-edit-row" data-idx="${idx}">
					<td><input type="text" class="form-control input-sm jc-edit-consumed" list="all-glass-items" value="${jc_escape(entry.item_consumed)}"></td>
					<td>
						<select class="form-control input-sm jc-edit-size">
							<option value=""></option>
							${jc_sheet_size_options_html(configs, entry.is_cutoff ? '' : entry.size)}
						</select>
					</td>
					<td><input type="number" class="form-control input-sm jc-edit-pcs" min="1" step="1" style="text-align:right;" value="${entry.is_cutoff ? '' : jc_escape(entry.pcs)}"></td>
					<td>
						<select class="form-control input-sm jc-edit-produces">
							<option value="">Select item...</option>
							${produces_options}
						</select>
					</td>
					<td style="white-space:nowrap;">
						<button class="btn btn-primary btn-xs jc-ledger-apply-btn" title="Apply (Enter)"><i class="fa fa-check"></i></button>
						<button class="btn btn-default btn-xs jc-ledger-cancel-btn" title="Cancel (Esc)"><i class="fa fa-times"></i></button>
					</td>
				</tr>
			`;
		};

		let render_ledger_rows = function() {
			let $rows = d.$wrapper.find('.jc-ledger-rows');
			if (ledger.length === 0) {
				$rows.html('<tr><td colspan="5" class="text-muted text-center">No Glass Consumed entries yet.</td></tr>');
				return;
			}
			$rows.html(ledger.map((entry, idx) =>
				idx === editing_idx ? render_ledger_edit_row(entry, idx) : render_ledger_view_row(entry, idx)
			).join(''));
			if (editing_idx !== null) {
				sync_edit_row_fields();
				d.$wrapper.find('.jc-edit-consumed').trigger('focus');
			}
		};

		// Same Cutoffs / auto-matched-code rules the Add form applies (update_produces_visibility).
		let sync_edit_row_fields = function() {
			let $row = d.$wrapper.find('.jc-ledger-edit-row');
			let consumed = ($row.find('.jc-edit-consumed').val() || '').trim();
			let is_cutoff = jc_is_cutoff_item(consumed);
			let $size = $row.find('.jc-edit-size');
			let $pcs = $row.find('.jc-edit-pcs');
			let $produces = $row.find('.jc-edit-produces');
			jc_sync_cutoff_size($size, is_cutoff);
			jc_sync_toughened_size($size, is_toughened(consumed), is_cutoff);
			if (is_cutoff) {
				$pcs.val('').prop('disabled', true).attr('placeholder', 'N/A');
			} else {
				$pcs.prop('disabled', false).attr('placeholder', '');
			}
			if (!is_cutoff && cut_size_codes.has(consumed)) {
				$produces.val(consumed).prop('disabled', true);
			} else {
				$produces.prop('disabled', false);
			}
		};

		let apply_ledger_edit = function() {
			let $row = d.$wrapper.find('.jc-ledger-edit-row');
			let consumed = ($row.find('.jc-edit-consumed').val() || '').trim();
			let is_cutoff = jc_is_cutoff_item(consumed);
			let by_pcs = !is_cutoff && is_toughened(consumed);
			let size = is_cutoff ? JC_CUTOFF_SIZE_VALUE : (by_pcs ? '' : $row.find('.jc-edit-size').val());
			let pcs = is_cutoff ? 0 : parseInt($row.find('.jc-edit-pcs').val(), 10);
			let auto_produces = !is_cutoff && cut_size_codes.has(consumed) ? consumed : null;
			let produces = auto_produces || $row.find('.jc-edit-produces').val();

			if (!consumed || (!size && !by_pcs) || (!is_cutoff && (!pcs || pcs <= 0))) {
				frappe.msgprint(by_pcs
					? 'Enter a whole Pcs > 0 for the toughened glass.'
					: 'Enter Consumed, Size, and a whole Pcs > 0 (or set Consumed to Cutoffs).');
				return;
			}
			if (!produces) {
				frappe.msgprint('Select which item this Glass Consumed entry produces.');
				return;
			}
			if (locked_codes.has(produces)) {
				frappe.msgprint(`Stock for ${jc_escape(produce_label_by_code[produces] || produces)} was already deducted when this Job Card was saved, so no more Glass Consumed can be logged against it.`);
				return;
			}
			if (skipped_keys.has(produces)) {
				frappe.msgprint(`${jc_escape(produce_label_by_code[produces] || produces)} is ticked Skip (sold whole). Untick Skip to log the sheet it was cut from.`);
				return;
			}

			let updated = { item_consumed: is_cutoff ? JC_CUTOFF_ITEM_CONSUMED : consumed, size, pcs: is_cutoff ? 0 : pcs, is_cutoff, produces };
			let key = jc_ledger_entry_key(updated);
			let other_idx = ledger.findIndex((e, i) => i !== editing_idx && jc_ledger_entry_key(e) === key);
			if (other_idx !== -1) {
				// The edit now matches another row exactly — fold into it, the same way Add
				// merges a duplicate, rather than leaving two rows for the same sheet.
				if (!is_cutoff) {
					ledger[other_idx].pcs += pcs;
				}
				ledger.splice(editing_idx, 1);
			} else {
				ledger[editing_idx] = updated;
			}
			editing_idx = null;
			refresh();
		};

		let refresh = function() {
			render_ledger_rows();
			let { consumption, missing, zero_area_rows } = jc_allocate_ledger_to_rows(items, ledger, skipped_keys);
			let missing_by_row = {};
			missing.forEach(m => { missing_by_row[m.key] = m; });
			let zero_area_by_row = {};
			zero_area_rows.forEach(z => { zero_area_by_row[z.key] = z; });

			d.$wrapper.find('.jc-glass-item-row').each(function() {
				let row_name = $(this).attr('data-row-name');
				let item_code = $(this).attr('data-produce-key');
				let $status = $(this).find('.jc-item-status');
				$(this).find('.jc-skip-sheet')
					.prop('checked', skipped_keys.has(item_code))
					.prop('disabled', locked_codes.has(item_code));

				if (skipped_keys.has(item_code)) {
					$status.attr('class', 'jc-item-status text-success').text('✓ Skipped (sold whole)');
				} else if (consumption[row_name]) {
					$status.attr('class', 'jc-item-status text-success').text('✓ Covered');
				} else if (zero_area_by_row[item_code]) {
					$status.attr('class', 'jc-item-status text-danger').text('No area set on Quotation');
				} else if (missing_by_row[item_code]) {
					$status.attr('class', 'jc-item-status text-danger').text('Nothing logged yet');
				} else {
					$status.attr('class', 'jc-item-status text-muted').text('Pending');
				}
			});

			// Nothing to log until at least one item has a real area — hide the whole
			// entry form instead of leaving it sitting there with nowhere valid to go.
			let all_zero_area = items.length > 0 && zero_area_rows.length === items.length;
			d.$wrapper.find('.jc-glass-consumed-section').toggle(!all_zero_area);
			d.$wrapper.find('.jc-all-zero-area-msg').toggle(all_zero_area);

			let $btn = d.get_primary_btn();
			if (missing.length === 0 && zero_area_rows.length === 0) {
				$btn.prop('disabled', false).attr('title', '');
			} else if (all_zero_area) {
				$btn.prop('disabled', true).attr('title', 'Fix the area on the Quotation before this can be saved');
			} else {
				$btn.prop('disabled', true).attr('title', 'Log Glass Consumed for every item');
			}
		};

		let update_produces_visibility = function() {
			let consumed = d.$wrapper.find('.jc-ledger-consumed').val();
			let $wrap = d.$wrapper.find('.jc-ledger-produces-wrap');
			let $size = d.$wrapper.find('.jc-ledger-size');
			let $pcs = d.$wrapper.find('.jc-ledger-pcs');
			let is_cutoff = jc_is_cutoff_item(consumed);

			// 1 x 1 only ever means Cutoffs, so a real item never sees it.
			jc_sync_cutoff_size($size, is_cutoff);
			// Toughened glass is counted in pieces: no size to pick.
			jc_sync_toughened_size($size, is_toughened(consumed), is_cutoff);
			if (is_cutoff) {
				// Cutoffs means unmeasured scrap — no sheet count to track and nothing
				// deducted from stock, so Size/Pcs don't apply; disable both so it's
				// obvious neither field means anything for this entry.
				$pcs.val('').prop('disabled', true).attr('placeholder', 'N/A');
			} else {
				$pcs.prop('disabled', false).attr('placeholder', '');
			}

			if (!is_cutoff && cut_size_codes.has(consumed)) {
				$wrap.hide();
				d.$wrapper.find('.jc-ledger-produces').val('');
			} else {
				$wrap.show();
			}
		};

		let update_ledger_balance = function() {
			let item_code = d.$wrapper.find('.jc-ledger-consumed').val();
			let size = d.$wrapper.find('.jc-ledger-size').val();
			let $lbl = d.$wrapper.find('.jc-ledger-balance-lbl');
			if (!item_code || jc_is_cutoff_item(item_code) || !size) {
				$lbl.text('');
				return;
			}
			if (is_toughened(item_code)) return;
			frappe.call({
				method: 'crystal_alluminium_works.api.get_item_stock_balance',
				args: { item_code: item_code },
				callback: function(r) {
					let balances = r.message || [];
					let store_bal = balances.find(b => b.warehouse.includes('Stores')) || balances[0];
					let bal = (store_bal && store_bal.sheet_bal && store_bal.sheet_bal[size] !== undefined) ? store_bal.sheet_bal[size] : 0;
					$lbl.text(`${bal} in stock`);
				}
			});
		};

		d.$wrapper.on('change awesomplete-selectcomplete input', '.jc-ledger-consumed', function() {
			update_produces_visibility();
			update_ledger_balance();
		});
		d.$wrapper.on('change', '.jc-ledger-size', update_ledger_balance);

		d.$wrapper.on('change', '.jc-skip-sheet', function() {
			let key = $(this).attr('data-produce-key');
			if (!$(this).prop('checked')) {
				skipped_keys.delete(key);
				refresh();
				return;
			}
			let logged = ledger.filter(e => e.produces === key).length;
			skipped_keys.add(key);
			if (logged) {
				// Skip means nothing was cut, so the sheets logged for this row no longer apply.
				ledger = ledger.filter(e => e.produces !== key);
				editing_idx = null;
				frappe.show_alert({ message: `Removed ${logged} Glass Consumed ${logged === 1 ? 'entry' : 'entries'} for the skipped sheet`, indicator: 'orange' });
			}
			refresh();
		});

		d.$wrapper.on('click', '.jc-ledger-add-btn', function() {
			let consumed = (d.$wrapper.find('.jc-ledger-consumed').val() || '').trim();
			let is_cutoff = jc_is_cutoff_item(consumed);
			let by_pcs = !is_cutoff && is_toughened(consumed);
			let size = is_cutoff ? JC_CUTOFF_SIZE_VALUE : (by_pcs ? '' : d.$wrapper.find('.jc-ledger-size').val());
			let pcs = is_cutoff ? 0 : parseInt(d.$wrapper.find('.jc-ledger-pcs').val(), 10);
			let auto_produces = !is_cutoff && cut_size_codes.has(consumed) ? consumed : null;
			let produces = auto_produces || d.$wrapper.find('.jc-ledger-produces').val();

			if (!consumed || (!size && !by_pcs) || (!is_cutoff && (!pcs || pcs <= 0))) {
				frappe.msgprint(by_pcs
					? 'Enter a whole Pcs > 0 for the toughened glass.'
					: 'Enter Consumed, Size, and a whole Pcs > 0 (or set Consumed to Cutoffs).');
				return;
			}
			if (!produces) {
				frappe.msgprint('Select which item this Glass Consumed entry produces.');
				return;
			}
			if (locked_codes.has(produces)) {
				frappe.msgprint(`Stock for ${jc_escape(produce_label_by_code[produces] || produces)} was already deducted when this Job Card was saved, so no more Glass Consumed can be logged against it.`);
				return;
			}
			if (skipped_keys.has(produces)) {
				frappe.msgprint(`${jc_escape(produce_label_by_code[produces] || produces)} is ticked Skip (sold whole). Untick Skip to log the sheet it was cut from.`);
				return;
			}

			let entry = { item_consumed: is_cutoff ? JC_CUTOFF_ITEM_CONSUMED : consumed, size, pcs: is_cutoff ? 0 : pcs, is_cutoff, produces };
			let key = jc_ledger_entry_key(entry);
			let existing = ledger.find(e => jc_ledger_entry_key(e) === key);
			if (existing && !is_cutoff) {
				existing.pcs += pcs;
			} else if (!existing) {
				ledger.push(entry);
			}

			d.$wrapper.find('.jc-ledger-consumed').val('');
			jc_sync_cutoff_size(d.$wrapper.find('.jc-ledger-size').val(''), false);
			jc_sync_toughened_size(d.$wrapper.find('.jc-ledger-size'), false, false);
			d.$wrapper.find('.jc-ledger-pcs').val('').prop('disabled', false).attr('placeholder', '');
			d.$wrapper.find('.jc-ledger-produces').val('');
			d.$wrapper.find('.jc-ledger-produces-wrap').hide();
			d.$wrapper.find('.jc-ledger-balance-lbl').text('');
			refresh();
		});

		d.$wrapper.on('click', '.jc-ledger-remove-btn', function() {
			let idx = parseInt($(this).attr('data-idx'), 10);
			ledger.splice(idx, 1);
			// Removing a row above the one being edited shifts its index down by one.
			if (editing_idx !== null && idx < editing_idx) {
				editing_idx -= 1;
			}
			refresh();
		});

		d.$wrapper.on('click', '.jc-ledger-edit-btn', function() {
			// Opening another row discards any unapplied change on the current one.
			editing_idx = parseInt($(this).attr('data-idx'), 10);
			refresh();
		});

		d.$wrapper.on('click', '.jc-ledger-apply-btn', apply_ledger_edit);

		d.$wrapper.on('click', '.jc-ledger-cancel-btn', function() {
			editing_idx = null;
			refresh();
		});

		d.$wrapper.on('change awesomplete-selectcomplete input', '.jc-edit-consumed', sync_edit_row_fields);

		d.$wrapper.on('keydown', '.jc-ledger-edit-row input, .jc-ledger-edit-row select', function(e) {
			if (e.key === 'Enter') {
				e.preventDefault();
				apply_ledger_edit();
			} else if (e.key === 'Escape') {
				// Esc would otherwise close the whole dialog and lose every unsaved row.
				e.preventDefault();
				e.stopPropagation();
				editing_idx = null;
				refresh();
			}
		});

		d.show();
		refresh();
	});
}

async function open_edit_job_card_modal(page, job_card, quotation) {
	let quotation_customer = job_card.customer || job_card.customer_name || (quotation && (quotation.party_name || quotation.customer_name)) || '';
	let defaults = await get_job_card_customer_defaults(quotation_customer);
	let payment_limit = get_job_card_outstanding_balance(
		job_card,
		job_card.quotation_amount || (quotation && quotation.grand_total) || 0
	);

	if (payment_limit <= 0) {
		frappe.msgprint(__('This Job Card is fully settled and can no longer be edited.'));
		return;
	}

	var d;
	d = new frappe.ui.Dialog({
		title: 'Edit Job Card',
		fields: [
			{ fieldtype: 'Section Break', label: 'Customer Details' },
			{
				fieldtype: 'Select',
				fieldname: 'payment_mode',
				label: 'Payment Mode',
				options: 'Cash Customer\nInvoice Customer',
				default: job_card.payment_mode || get_job_card_payment_mode_label(defaults.payment_mode),
				reqd: 1,
				change: function() {
					refresh_job_card_payment_options(d);
				}
			},
			{
				fieldtype: 'Select',
				fieldname: 'payment_option',
				label: 'Payment Method',
				options: get_job_card_payment_option_choices(job_card.payment_mode || get_job_card_payment_mode_label(defaults.payment_mode)).join('\n'),
				default: get_default_job_card_payment_option(get_job_card_payment_option_choices(job_card.payment_mode || get_job_card_payment_mode_label(defaults.payment_mode))),
				reqd: 1,
				change: function() {
					// A reference belongs to the method it was typed for — never carry an
					// M-Pesa code over to Cash or a bank transfer.
					d.set_value('reference', '');
					refresh_job_card_deposit_to_options(d);
				}
			},
			{
				fieldtype: 'Link',
				fieldname: 'customer',
				label: 'Customer',
				options: 'Customer',
				default: job_card.customer || defaults.customer || quotation_customer,
				reqd: 1,
				change: function() {
					queue_job_card_customer_defaults(d);
				},
				get_query: function() {
					let current_payment_mode = d ? d.get_value('payment_mode') : (job_card.payment_mode || get_job_card_payment_mode_label(defaults.payment_mode));
					return {
						query: 'crystal_alluminium_works.api.search_builder_customers',
						filters: {
							payment_mode: normalize_job_card_payment_mode(current_payment_mode)
						}
					};
				}
			},
			{ fieldtype: 'Column Break' },
			{ fieldtype: 'Data', fieldname: 'customer_name', label: 'Customer Name', default: job_card.customer_name || defaults.customer_name || quotation_customer },
			{ fieldtype: 'Data', fieldname: 'customer_pin', label: 'Customer PIN', default: job_card.customer_pin || defaults.customer_pin || '' },
			{ fieldtype: 'Data', fieldname: 'phone_number', label: 'Phone Number', default: job_card.phone_number || defaults.phone_number || '' },
			{ fieldtype: 'Section Break', label: 'Payment' },
			{ fieldtype: 'Currency', fieldname: 'quotation_amount', label: 'Quotation Amount', read_only: 1, default: flt(job_card.quotation_amount || (quotation && quotation.grand_total) || 0) },
			{ fieldtype: 'Column Break' },
			// Starts at 0, never pre-filled with the balance: a pre-filled amount saved unnoticed records
			// money that was never paid (HAUSSMAN, QTN-2026-60178). Staff type what was received.
			{ fieldtype: 'Currency', fieldname: 'payment_amount', label: 'Payment Amount', default: 0 },
			{ fieldtype: 'Currency', fieldname: 'balance_amount', label: 'Balance', read_only: 1, default: payment_limit },
			{ fieldtype: 'Section Break', label: 'Record Payment', fieldname: 'record_payment_section' },
			{
				fieldtype: 'Link',
				fieldname: 'deposit_to',
				label: 'Deposit To',
				options: 'Account',
				read_only: 1,
			},
			{ fieldtype: 'Column Break' },
			{ fieldtype: 'Data', fieldname: 'reference', label: 'Reference', hidden: 1 }
		],
		primary_action_label: 'Save',
		primary_action: async function(values) {
			// The await below is a network call made before any freeze overlay is up, so a double
			// click would otherwise save the Job Card — and record its payment — twice.
			if (!CAWPaymentDialog.begin_save(d)) {
				return;
			}

			if (!validate_job_card_payment_amount(d)) {
				return CAWPaymentDialog.end_save(d);
			}

			if (!validate_job_card_payment_capture(d)) {
				return CAWPaymentDialog.end_save(d);
			}

			if (!(await validate_job_card_payment_reference(d))) {
				return CAWPaymentDialog.end_save(d);
			}

			let is_invoice = normalize_job_card_payment_mode(values.payment_mode) === 'invoice';
			let new_payment_amount = is_invoice ? 0 : flt(values.payment_amount || 0);

			frappe.call({
				method: 'crystal_alluminium_works.api.create_job_card_from_quotation',
				args: {
					quotation: job_card.quotation,
					customer: values.customer,
					customer_name: values.customer_name,
					payment_mode: normalize_job_card_payment_mode(values.payment_mode),
					payment_option: d.get_value('payment_option') || values.payment_option,
					customer_pin: values.customer_pin,
					phone_number: values.phone_number,
					quotation_amount: values.quotation_amount,
					payment_amount: new_payment_amount,
					balance_amount: is_invoice ? values.quotation_amount : values.balance_amount
				},
				freeze: true,
				freeze_message: 'Saving Job Card...',
				error: function() {
					CAWPaymentDialog.end_save(d);
				},
				callback: function(r) {
					if (!r.message) {
						CAWPaymentDialog.end_save(d);
						return;
					}

					let job_card_name = r.message;

					if (new_payment_amount > 0) {
						frappe.call({
							method: 'crystal_alluminium_works.api.record_customer_payment',
							args: {
								customer: values.customer,
								job_card: job_card_name,
								amount: new_payment_amount,
								date: frappe.datetime.get_today(),
								payment_method: values.payment_option,
								deposit_to: values.deposit_to,
								reference: values.reference
							},
							freeze: true,
							freeze_message: 'Recording Payment...',
							error: function() {
								CAWPaymentDialog.end_save(d);
							},
							callback: function() {
								d.hide();
								frappe.show_alert({ message: `Job Card ${job_card_name} saved and payment recorded`, indicator: 'green' });
								load_single_job_card_detail(page, job_card_name);
							}
						});
						return;
					}

					d.hide();
					frappe.show_alert({ message: `Job Card ${job_card_name} saved`, indicator: 'green' });
					load_single_job_card_detail(page, job_card_name);
				}
			});
		}
	});

	d._payment_limit = payment_limit;
	// See apply_job_card_customer_defaults: lets it (and the Payment Mode handler below)
	// tell "still this job card's own customer" apart from "user picked a different
	// customer", so they know when to keep the real walk-in details already on the job
	// card instead of the shared Cash Customer record's generic ones.
	d._quotation_customer = job_card.customer || defaults.customer || quotation_customer;
	d._quotation_customer_name = job_card.customer_name || defaults.customer_name || '';
	d._quotation_customer_phone = job_card.phone_number || defaults.phone_number || '';
	d._quotation_customer_pin = job_card.customer_pin || defaults.customer_pin || '';
	d._quotation_payment_mode = job_card.payment_mode || get_job_card_payment_mode_label(defaults.payment_mode);
	// Opens (and resets after a rejected payment) on Paybill, not the last payment's method.
	d._saved_payment_option = null;
	d.show();
	refresh_job_card_payment_options(d);
	if (job_card.customer || defaults.customer || quotation_customer) {
		await d.set_value('customer', job_card.customer || defaults.customer || quotation_customer);
	}
	update_job_card_balance(d);

	d.fields_dict.payment_amount.$input.on('input', function() {
		update_job_card_balance(d);
		refresh_job_card_payment_capture_fields(d);
	});

	d.fields_dict.payment_mode.$input.on('change', function() {
		// refresh_job_card_payment_options resets payment_option and re-derives deposit_to.
		refresh_job_card_payment_options(d);
		let selected_mode = d.get_value('payment_mode');
		if (d._quotation_customer && selected_mode === d._quotation_payment_mode) {
			// Still this job card's own customer (the mode just got toggled back to what
			// it already was) — restore its real details instead of leaving them blank.
			d.set_value('customer', d._quotation_customer);
			d.set_value('customer_name', d._quotation_customer_name);
			d.set_value('customer_pin', d._quotation_customer_pin);
			d.set_value('phone_number', d._quotation_customer_phone);
		} else {
			d.set_value('customer', '');
			d.set_value('customer_name', '');
			d.set_value('customer_pin', '');
			d.set_value('phone_number', '');
		}
	});

	d.fields_dict.customer.$input.on('awesomplete-selectcomplete', function() {
		clearTimeout(d._job_card_customer_defaults_timer);
		d._job_card_customer_defaults_timer = setTimeout(function() {
			apply_job_card_customer_defaults(d);
		}, 500);
	});
}

// Cancels the Job Card outright, then reverses the same steps Amend Quotation runs forward
// (cancel_quotation → amend_quotation → open in Builder) so the Quotation itself goes back to
// an editable Draft and the user lands straight back in the Builder — the whole commitment
// (Job Card + submitted Quotation) is undone in one flow, not just the Job Card half of it.
// Any money actually recorded via the Payments page (an invoice customer's own payment, or a
// cash customer's deposit drawn from their advance pool) is auto-released server-side back to
// the customer's unallocated advance/credit — see cancel_job_card /
// _release_job_card_payment_allocations — so it stays real, reusable money instead of getting
// stranded against a dead Job Card. A raw amount typed straight into Create/Edit Job Card has
// no Payments record behind it and simply lapses, the same way Amend Quotation leaves a
// cancelled Quotation's own numbers behind.
function confirm_and_cancel_job_card(page, job_card) {
	frappe.confirm(
		`<b>Cancel Job Card ${frappe.utils.escape_html(job_card.name)}?</b><br><br>The linked Quotation will be reopened as an editable draft in the Builder. This cannot be undone.`,
		() => {
			frappe.call({
				method: 'crystal_alluminium_works.api.cancel_job_card',
				args: { job_card_name: job_card.name },
				freeze: true,
				freeze_message: 'Cancelling Job Card...',
				callback: function(r) {
					if (r.exc || !r.message) {
						return;
					}
					frappe.show_alert({ message: 'Job Card Cancelled', indicator: 'green' });

					if (job_card.quotation) {
						// Quotation Manager's on_page_show reads and consumes this flag to run
						// the same cancel_quotation → amend_quotation → open_quotation_in_builder
						// sequence as its own Amend Quotation button (see
						// run_amend_quotation_flow in quotation_manager.js), just without asking
						// for a second confirmation.
						frappe.route_options = { auto_amend: true };
						frappe.set_route('quotation-manager', job_card.quotation);
					} else {
						load_single_job_card_detail(page, job_card.name);
					}
				}
			});
		}
	);
}

// A recorded payment no longer forces a refund before cancelling — offer both paths and let
// staff decide: release the payment back to the customer's advance/credit for reuse, or
// refund it to the customer instead.
function open_job_card_cancel_choice_modal(page, job_card, refund_amount) {
	let d = new frappe.ui.Dialog({
		title: 'Cancel Job Card',
		fields: [
			{
				fieldtype: 'HTML',
				fieldname: 'info',
				options: `
					<p>This Job Card has a recorded payment of <b>${format_currency(refund_amount)}</b>.</p>
					<p><b>Cancel without Refund</b> releases that payment back to the customer's
					unallocated advance/credit — it stays on file and can be applied to another
					Quotation or Job Card later. <b>Cancel &amp; Refund</b> instead hands the money
					back to the customer before cancelling.</p>
				`
			}
		],
		primary_action_label: 'Cancel without Refund',
		primary_action: function() {
			d.hide();
			confirm_and_cancel_job_card(page, job_card);
		},
		secondary_action_label: 'Cancel & Refund',
		secondary_action: function() {
			d.hide();
			open_job_card_refund_modal(page, job_card, refund_amount);
		}
	});
	d.show();
}

// Refunds the full amount already paid on this Job Card, then immediately completes the
// cancellation — offered from open_job_card_cancel_choice_modal as the alternative to
// releasing the payment back to the customer's advance/credit.
function open_job_card_refund_modal(page, job_card, refund_amount) {
	let d = new frappe.ui.Dialog({
		title: 'Refund & Cancel Job Card',
		fields: [
			{
				fieldtype: 'Currency',
				fieldname: 'amount',
				label: 'Refund Amount',
				default: refund_amount,
				read_only: 1
			},
			{ fieldtype: 'Column Break' },
			{
				fieldtype: 'Date',
				fieldname: 'date',
				label: 'Date',
				reqd: 1,
				default: frappe.datetime.get_today()
			},
			{ fieldtype: 'Section Break' },
			{
				fieldtype: 'Link',
				fieldname: 'payment_method',
				label: 'Payment Method',
				options: 'Mode of Payment',
				reqd: 1,
				onchange: function() {
					let payment_method = d.get_value('payment_method');
					if (!payment_method) {
						d._mode_of_payment_type = null;
						d.set_value('deposit_to', '');
						return;
					}
					frappe.call({
						method: 'crystal_alluminium_works.api.get_mode_of_payment_account_info',
						// A refund is paid out of the bank, never Cheques in Hand.
						args: { payment_method: payment_method, payment_type: 'Refund' },
						callback: function(r) {
							let info = (r && r.message) || {};
							d._mode_of_payment_type = info.mode_of_payment_type || null;
							d.set_value('deposit_to', info.default_account || '');
							d.set_df_property('reference', 'reqd', (d._mode_of_payment_type || '').toLowerCase() === 'bank' ? 1 : 0);
						}
					});
				}
			},
			{ fieldtype: 'Column Break' },
			{
				fieldtype: 'Link',
				fieldname: 'deposit_to',
				label: 'Deposit To',
				options: 'Account',
				read_only: 1,
			},
			{ fieldtype: 'Section Break' },
			{
				fieldtype: 'Data',
				fieldname: 'reference',
				label: 'Reference'
			}
		],
		primary_action_label: 'Refund & Cancel',
		primary_action: function(values) {
			if (!CAWPaymentDialog.begin_save(d)) {
				return;
			}
			frappe.call({
				method: 'crystal_alluminium_works.api.record_customer_payment',
				args: {
					customer: job_card.customer,
					payment_type: 'Refund',
					amount: refund_amount,
					date: values.date,
					payment_method: values.payment_method,
					deposit_to: values.deposit_to,
					reference: values.reference,
					allocations: JSON.stringify([{ job_card: job_card.name, amount: refund_amount }])
				},
				freeze: true,
				freeze_message: 'Recording Refund...',
				error: function() {
					CAWPaymentDialog.end_save(d);
				},
				callback: function(r) {
					if (r.exc || !r.message) {
						CAWPaymentDialog.end_save(d);
						return;
					}
					frappe.call({
						method: 'crystal_alluminium_works.api.cancel_job_card',
						args: { job_card_name: job_card.name },
						freeze: true,
						freeze_message: 'Cancelling Job Card...',
						callback: function(cancel_r) {
							if (!cancel_r.exc && cancel_r.message) {
								d.hide();
								frappe.show_alert({ message: 'Job Card Refunded and Cancelled', indicator: 'green' });
								load_single_job_card_detail(page, job_card.name);
							}
						}
					});
				}
			});
		}
	});

	d.show();
}

function can_create_invoice_from_job_card(job_card, quotation, history, sales_invoices) {
	let has_sales_invoice = !!((sales_invoices || []).length);
	let quotation_amount = flt(job_card.quotation_amount || (quotation && quotation.grand_total) || 0);
	let payment_amount = flt(job_card.payment_amount || 0);
	return !has_sales_invoice
		&& quotation_amount > 0
		&& get_settled_job_card_balance(quotation_amount - payment_amount) === 0;
}

function can_create_partial_invoice_from_job_card(job_card, quotation) {
	// Both cash and invoice customers release and bill items the same way now: the
	// Job Card (not the invoice's payment state) is the single source of truth for
	// what's been paid, so there's no status/customer-type gate here beyond having
	// something left to release.
	return !!(quotation && quotation.has_releasable_items);
}

function jc_escape(value) {
	return frappe.utils.escape_html(value === undefined || value === null ? '' : String(value));
}

function jc_short_uom(value) {
	let normalized = String(value || '').trim().toLowerCase();
	if (normalized === 'square foot') return 'sft';
	if (normalized === 'square meter') return 'sqm';
	if (['meter', 'metre', 'len'].includes(normalized)) return 'len';
	if (['running foot', 'rft'].includes(normalized)) return 'rft';
	if (normalized === 'nos') return 'nos';
	return value || '-';
}

function jc_number(value, precision) {
	return flt(value || 0, precision === undefined ? 2 : precision);
}

function get_job_card_print_table_context(quotation) {
	let items = quotation && quotation.items ? quotation.items : [];
	let parent_rows = items.filter(row => !row.custom_auto_generated);
	let has_color_rows = parent_rows.some(row => (row.custom_aluminium_color || '').trim());
	let has_glass_rows = parent_rows.some(row => (row.custom_product_category || '') === 'Glass');
	let non_ceiling_rows = parent_rows.filter(row => (row.custom_product_category || '') !== 'Ceiling');
	let ceiling_rows = parent_rows.filter(row => (row.custom_product_category || '') === 'Ceiling');
	let ceiling_board_item_codes = JC_CEILING_BOARD_ITEM_CODES;
	let ceiling_component_labels = ['Board', 'MainT', 'Sub Cross 4ft', 'Sub Cross 2ft', 'Wall angle'];
	let has_ceiling_bundle = ceiling_rows.some(row => flt(row.custom_ceiling_sq_m || 0) > 0);
	let ceiling_single_labels = [];

	ceiling_rows.forEach(row => {
		if (flt(row.custom_ceiling_sq_m || 0) > 0) return;
		let label = ceiling_board_item_codes.includes(row.item_code)
			? 'Board'
			: (row.item_name || row.item_code || '');
		if (label && !ceiling_single_labels.includes(label)) {
			ceiling_single_labels.push(label);
		}
	});

	return {
		items,
		non_ceiling_rows,
		ceiling_rows,
		has_color_rows,
		has_glass_rows,
		has_ceiling_bundle,
		ceiling_columns: has_ceiling_bundle ? ceiling_component_labels : ceiling_single_labels,
		ceiling_board_item_codes
	};
}

// Same group keys and order as JOB_CARD_PDF_SECTIONS in api.py and the Crystal
// Job Card print template. Glass covers both the Cut Size and Sheet tables;
// Fittings, Rubber, Silicone and uncategorised items all go under Accessories.
const JC_PDF_SECTIONS = [
	{ key: 'Glass', label: 'Glass Items' },
	{ key: 'Aluminium', label: 'Aluminium Items' },
	{ key: 'Accessories', label: 'Accessories' },
	{ key: 'Ceiling', label: 'Ceiling Items' }
];

function get_job_card_pdf_section_key(row) {
	let category = row.custom_product_category || '';
	if (category === 'Glass' || category === 'Aluminium' || category === 'Ceiling') {
		return category;
	}
	return 'Accessories';
}

function get_job_card_pdf_sections(quotation) {
	let counts = {};
	// Glass is also offered one item at a time — glass is sometimes processed at
	// different sites, each needing only its own sheet.
	let glass_items = [];
	((quotation || {}).items || []).forEach(row => {
		if (row.custom_auto_generated) return;
		let key = get_job_card_pdf_section_key(row);
		counts[key] = (counts[key] || 0) + 1;
		if (key === 'Glass') {
			let glass_item = glass_items.find(entry => entry.item_code === row.item_code);
			if (!glass_item) {
				glass_item = { item_code: row.item_code, item_name: row.item_name || row.item_code, count: 0 };
				glass_items.push(glass_item);
			}
			glass_item.count += 1;
		}
	});
	return JC_PDF_SECTIONS
		.filter(section => counts[section.key])
		.map(section => Object.assign({
			count: counts[section.key],
			items: section.key === 'Glass' && glass_items.length > 1 ? glass_items : []
		}, section));
}

function open_job_card_pdf(job_card_name, section, item_code) {
	let query = `name=${encodeURIComponent(job_card_name)}`;
	if (section) {
		query += `&section=${encodeURIComponent(section)}`;
	}
	if (item_code) {
		query += `&item_code=${encodeURIComponent(item_code)}`;
	}
	window.open(
		frappe.urllib.get_full_url(`/api/method/crystal_alluminium_works.api.download_crystal_job_card_pdf?${query}`),
		'_blank'
	);
}

function open_job_card_download_dialog(job_card_name, sections) {
	let total = sections.reduce((sum, section) => sum + section.count, 0);
	let option = (key, label, count, item_code) => `
		<button class="btn btn-default jc-pdf-section-option${item_code ? ' jc-pdf-item-option' : ''}" data-section="${frappe.utils.escape_html(key)}" data-item-code="${frappe.utils.escape_html(item_code || '')}">
			<span>${frappe.utils.icon('download', 'sm')} ${frappe.utils.escape_html(label)}</span>
			<span class="text-muted">${count} ${count === 1 ? __('item') : __('items')}</span>
		</button>
	`;
	let section_options = section => option(section.key, __(section.label), section.count)
		+ (section.items || []).map(item => option(
			section.key,
			item.item_name && item.item_name !== item.item_code ? `${item.item_code} — ${item.item_name}` : item.item_code,
			item.count,
			item.item_code
		)).join('');

	let dialog = new frappe.ui.Dialog({
		title: __('Download Job Card'),
		fields: [{
			fieldtype: 'HTML',
			fieldname: 'sections_html',
			options: `
				<style>
					.jc-pdf-section-option { display:flex; width:100%; justify-content:space-between; align-items:center; gap:12px; margin-bottom:8px; text-align:left; }
					.jc-pdf-section-option span:first-child { display:inline-flex; align-items:center; gap:6px; }
					.jc-pdf-item-option { width:calc(100% - 24px); margin-left:24px; }
				</style>
				<p class="text-muted" style="margin-bottom:12px;">${__('Download the whole job card, or one section at a time.')}</p>
				${option('', __('All Items'), total)}
				<hr style="margin:12px 0;">
				${sections.map(section_options).join('')}
			`
		}]
	});

	dialog.$wrapper.on('click', '.jc-pdf-section-option', function() {
		open_job_card_pdf(job_card_name, $(this).attr('data-section') || null, $(this).attr('data-item-code') || null);
	});
	dialog.show();
}

function get_job_card_child_rows(items, parent_idx) {
	return (items || []).filter(row => row.custom_auto_generated && row.custom_parent_row_idx === parent_idx);
}

function get_job_card_row_quantities(row) {
	let category = row.custom_product_category || '';
	let pieces = flt(row.qty || 0);
	let qty = flt(row.qty || 0);
	let uom = row.uom || '';

	if (category === 'Aluminium') {
		// Sold per whole piece; qty is the piece count. Falls back to the row's
		// own uom (old records may still say "Meter"/"len"; new ones say "Nos").
		qty = flt(row.qty || 0);
		uom = row.uom || 'Nos';
	} else if (category === 'Glass') {
		if (row.custom_glass_sale_mode === 'Full Sheet') {
			qty = flt(row.qty || 0);
			uom = 'Nos';
		} else if (row.custom_glass_sale_mode === 'Sheet') {
			pieces = flt(row.custom_sheet_pcs || 0);
			qty = flt(row.qty || 0);
			uom = row.uom || 'Square Foot';
		} else {
			qty = flt(row.custom_area_sqft || 0) * flt(row.qty || 0);
			uom = row.uom || 'Square Foot';
		}
	}

	return { pieces, qty, uom };
}

// Mirrors CEILING_COMPONENTS in pricing_engine.py so the modal's suggested pcs
// match what the server would derive from the same released sq m by default.
const CEILING_COMPONENTS = [
	{ item_code: 'Board', ratio: 0.36, mode: 'divide' },
	{ item_code: 'MainT', ratio: 0.25, mode: 'multiply' },
	{ item_code: 'Sub Cross 4ft', ratio: 1.33, mode: 'multiply' },
	{ item_code: 'Sub Cross 2ft', ratio: 1.33, mode: 'multiply' },
	{ item_code: 'Wall angle', ratio: 0.25, mode: 'multiply' }
];

function ceiling_component_default_pcs(release_sqm, component) {
	let qty = flt(release_sqm || 0);
	if (!qty || !component.ratio) return 0;
	let piece_qty = component.mode === 'divide' ? qty / component.ratio : qty * component.ratio;
	return Math.trunc(piece_qty);
}

// Quantity (in the row's native release unit) and its label, mirroring the server
// helper _get_partial_row_native_full so the modal and invoice agree on "remaining".
function get_partial_native_full(row) {
	let category = row.custom_product_category || '';
	if (category === 'Aluminium') return flt(row.qty || 0);
	if (category === 'Glass' && row.custom_glass_sale_mode === 'Sheet') return flt(row.custom_sheet_pcs || 0) || flt(row.qty || 0);
	if (category === 'Ceiling' && flt(row.custom_ceiling_sq_m || 0) > 0) return flt(row.custom_ceiling_sq_m || 0);
	return flt(row.qty || 0);
}

function get_partial_unit(row) {
	let category = row.custom_product_category || '';
	if (category === 'Ceiling' && flt(row.custom_ceiling_sq_m || 0) > 0) return 'sqm';
	return 'pcs';
}

function partial_line_amount(context, row) {
	let line_amount = flt(row.amount || 0);
	get_job_card_child_rows(context.items, row.idx).forEach(child => {
		line_amount += flt(child.amount || 0);
	});
	return line_amount;
}

function render_partial_release_cell(context, row, track_left) {
	let native_full = get_partial_native_full(row);
	let collected = flt(row.custom_collected_qty || 0);
	let remaining = flt(native_full - collected, 3);
	if (remaining < 0) remaining = 0;
	// Data for the live "Left after this invoice" panel (main table rows only): pieces are
	// the native release unit, qty scales per piece from the row's own quantity/UOM.
	let left_attrs = '';
	if (track_left && native_full > 0) {
		let quantities = get_job_card_row_quantities(row);
		left_attrs = `data-left-base="${remaining}"
				data-left-code="${jc_escape(row.item_code || '')}"
				data-left-name="${jc_escape(row.item_name || row.item_code || '')}"
				data-left-qty-per-pc="${flt(quantities.qty) / native_full}"
				data-left-uom="${jc_escape(jc_short_uom(quantities.uom))}"`;
	}
	let line_amount = partial_line_amount(context, row);
	// Cut-size / laminated glass whose JC Operations isn't recorded yet: held at 0 so the
	// rest of the job can be released first.
	if (context.jc_pending_rows && context.jc_pending_rows.has(row.name) && remaining > 0) {
		return `
			<td class="jc-preview-center">
				<input type="number" class="form-control input-xs jc-release-input"
					style="width:108px;display:inline-block;text-align:right;"
					min="0" max="0" step="any" value="0" disabled
					data-row-name="${jc_escape(row.name || '')}"
					data-native-full="${native_full}"
					data-line-amount="${line_amount}"
					${left_attrs}
					data-remaining="0">
				<div style="font-size:11px;color:#856404;">Needs JC Operations</div>
			</td>
		`;
	}
	let disabled = remaining <= 0 ? 'disabled' : '';
    
	return `
		<td class="jc-preview-center">
			<input type="number" class="form-control input-xs jc-release-input"
				style="width:108px;display:inline-block;text-align:right;"
				min="0" max="${remaining}" step="any" value="${remaining}" ${disabled}
				data-row-name="${jc_escape(row.name || '')}"
				data-native-full="${native_full}"
				data-line-amount="${line_amount}"
				${left_attrs}
				data-remaining="${remaining}">
			<div style="font-size:11px;color:var(--text-muted);">/ ${jc_number(remaining, 2)} ${jc_escape(get_partial_unit(row))}</div>
		</td>
	`;
}

// "Release" header with an inline Reset button that restores every release qty
// (and, for ceiling rows, every component pcs override) in this table back to
// its formula default — scoped to the clicked table via .closest('table').
function render_release_column_header() {
	return `
		<th class="jc-preview-center">
			Release
			<button type="button" class="btn btn-xs btn-default jc-reset-release-btn" style="margin-left:6px;padding:0 6px;">Reset</button>
		</th>
	`;
}

function render_job_card_partial_invoice_main_table(context) {
	if (!context.non_ceiling_rows.length) {
		return '';
	}

	let totals = { pcs: 0, qty: 0, holes: 0, notches: 0, amount: 0 };
	let rows = context.non_ceiling_rows.map(row => {
		let category = row.custom_product_category || '';
		let quantities = get_job_card_row_quantities(row);
		let child_rows = get_job_card_child_rows(context.items, row.idx);
		let line_amount = flt(row.amount || 0);
		let width_sides = cint(row.custom_polish_width_sides || 0);
		let height_sides = cint(row.custom_polish_height_sides || 0);

		child_rows.forEach(child => {
			line_amount += flt(child.amount || 0);
		});

		if (category === 'Glass' && !width_sides && !height_sides && cint(row.custom_polishing || 0)) {
			width_sides = 2;
			height_sides = 2;
		}

		let polish_sides = width_sides + height_sides;
		let display_width = category === 'Glass' ? (jc_number(row.custom_width_mm || 0, 0) || '-') : '-';
		let display_height = category === 'Glass' ? (jc_number(row.custom_height_mm || 0, 0) || '-') : '-';

		totals.pcs += flt(quantities.pieces || 0);
		totals.qty += flt(quantities.qty || 0);
		totals.holes += cint(row.custom_holes || 0) * cint(row.qty || 0);
		totals.notches += cint(row.custom_notches || 0) * cint(row.qty || 0);
		totals.amount += line_amount;

		return `
			<tr>
				<td class="jc-preview-strong">${jc_escape(row.item_code || '')}</td>
				<td>${jc_escape(row.item_name || row.item_code || '')}</td>
				${context.has_color_rows ? `<td class="jc-preview-center">${jc_escape(row.custom_aluminium_color || '-')}</td>` : ''}
				<td class="jc-preview-center">${jc_number(quantities.pieces, 2)}</td>
				<td class="jc-preview-center">${jc_number(quantities.qty, 3)}</td>
				<td class="jc-preview-center">${jc_escape(jc_short_uom(quantities.uom))}</td>
				<td class="jc-preview-center">${category === 'Glass' ? jc_escape(row.custom_numbering || '-') : '-'}</td>
				${context.has_glass_rows ? `
					<td class="jc-preview-center">${jc_escape(display_width)}</td>
					<td class="jc-preview-center">${jc_escape(display_height)}</td>
					<td class="jc-preview-center">${category === 'Glass' && polish_sides > 0 ? polish_sides : '-'}</td>
					<td class="jc-preview-center">${category === 'Glass' && cint(row.custom_holes || 0) > 0 ? cint(row.custom_holes || 0) * cint(row.qty || 0) : '-'}</td>
					<td class="jc-preview-center">${category === 'Glass' && cint(row.custom_notches || 0) > 0 ? cint(row.custom_notches || 0) * cint(row.qty || 0) : '-'}</td>
				` : ''}
				<td class="jc-preview-right jc-row-amount">${format_currency(line_amount)}</td>
				${render_partial_release_cell(context, row, true)}
			</tr>
		`;
	}).join('');

	return `
		<table class="jc-preview-table">
			<thead>
				<tr>
					<th>Code</th>
					<th>Item</th>
					${context.has_color_rows ? '<th class="jc-preview-center">Color</th>' : ''}
					<th class="jc-preview-center">Pcs</th>
					<th class="jc-preview-center">Qty</th>
					<th class="jc-preview-center">UOM</th>
					<th class="jc-preview-center">No</th>
					${context.has_glass_rows ? `
						<th class="jc-preview-center">Width</th>
						<th class="jc-preview-center">Height</th>
						<th class="jc-preview-center">Polish Sides</th>
						<th class="jc-preview-center">Holes</th>
						<th class="jc-preview-center">Notches</th>
					` : ''}
					<th class="jc-preview-right">Amount</th>
					${render_release_column_header()}
				</tr>
			</thead>
			<tbody>
				${rows}
				<tr>
					<td colspan="${context.has_color_rows ? 3 : 2}"></td>
					<td class="jc-preview-center jc-preview-strong">${jc_number(totals.pcs, 2)}</td>
					<td class="jc-preview-center jc-preview-strong">${jc_number(totals.qty, 3)}</td>
					${context.has_glass_rows ? `
						<td colspan="5"></td>
						<td class="jc-preview-center jc-preview-strong">${totals.holes}</td>
						<td class="jc-preview-center jc-preview-strong">${totals.notches}</td>
					` : '<td colspan="2"></td>'}
					<td class="jc-preview-right jc-preview-strong jc-main-total-amount">${format_currency(totals.amount)}</td>
					<td></td>
				</tr>
			</tbody>
		</table>
	`;
}

// Component pieces preview for a ceiling bundle row, computed from the release sq m
// the user currently has entered — same ratio formula the server uses, so what's shown
// here always matches what the invoice will actually generate.
function render_ceiling_component_preview_cells(row, release_sqm, columns) {
	return columns.map(column => {
		let component = CEILING_COMPONENTS.find(c => c.item_code === column);
		if (!component) return `<td class="jc-preview-center jc-ceiling-component-cell" data-row-name="${jc_escape(row.name || '')}" data-component="${jc_escape(column)}">-</td>`;
		let pcs = ceiling_component_default_pcs(release_sqm, component);
		return `<td class="jc-preview-center jc-ceiling-component-cell" data-row-name="${jc_escape(row.name || '')}" data-component="${jc_escape(column)}">${pcs}</td>`;
	}).join('');
}

function render_job_card_partial_invoice_ceiling_table(context) {
	if (!context.ceiling_rows.length) {
		return '';
	}

	let rows = context.ceiling_rows.map(row => {
		let is_bundle = flt(row.custom_ceiling_sq_m || 0) > 0;
		let ceiling_quantity = flt(row.custom_ceiling_sq_m || 0);
		let child_rows = get_job_card_child_rows(context.items, row.idx);
		let line_amount = flt(row.amount || 0);
		let item_label = context.ceiling_board_item_codes.includes(row.item_code)
			? 'Board'
			: (row.item_name || row.item_code || '');
		let display_uom = (is_bundle || context.ceiling_board_item_codes.includes(row.item_code))
			? (row.uom || 'Square Meter')
			: (row.uom || 'Nos');

		child_rows.forEach(child => {
			line_amount += flt(child.amount || 0);
		});

		// Bundle rows release on the same single sq-m input as every other row; the
		// component columns are a read-only preview derived from that release qty via
		// the standard ratios — pieces and money are no longer decoupled.
		let component_cells;
		if (is_bundle) {
			let native_full = get_partial_native_full(row);
			let collected = flt(row.custom_collected_qty || 0);
			let remaining = flt(native_full - collected, 3);
			if (remaining < 0) remaining = 0;
			component_cells = render_ceiling_component_preview_cells(row, remaining, context.ceiling_columns);
		} else {
			component_cells = context.ceiling_columns.map(column => {
				let value = item_label === column ? jc_number(row.qty || 0, 0) : '-';
				return `<td class="jc-preview-center">${jc_escape(value)}</td>`;
			}).join('');
		}

		return `
			<tr>
				<td class="jc-preview-center">${jc_escape(row.idx || '-')}</td>
				<td>${jc_escape(row.item_name || row.item_code || '')}</td>
				${context.has_ceiling_bundle ? `<td class="jc-preview-center">${is_bundle ? jc_number(ceiling_quantity, 3) : '-'}</td>` : ''}
				<td class="jc-preview-center">${jc_escape(jc_short_uom(display_uom))}</td>
				${component_cells}
				<td class="jc-preview-right jc-row-amount">${format_currency(line_amount)}</td>
				${render_partial_release_cell(context, row)}
			</tr>
		`;
	}).join('');

	return `
		<table class="jc-preview-table">
			<thead>
				<tr>
					<th class="jc-preview-center">No</th>
					<th>Item</th>
					${context.has_ceiling_bundle ? '<th class="jc-preview-center">Quantity</th>' : ''}
					<th class="jc-preview-center">UOM</th>
					${context.ceiling_columns.map(column => `<th class="jc-preview-center">${jc_escape(column)}</th>`).join('')}
					<th class="jc-preview-right">Amount</th>
					${render_release_column_header()}
				</tr>
			</thead>
			<tbody>${rows}</tbody>
		</table>
	`;
}

function render_job_card_partial_invoice_preview(quotation, jc_pending_rows) {
	let context = get_job_card_print_table_context(quotation);
	context.jc_pending_rows = new Set(jc_pending_rows || []);
	let main_table = render_job_card_partial_invoice_main_table(context);
	let ceiling_table = render_job_card_partial_invoice_ceiling_table(context);

	return `
		<style>
			.jc-preview-wrap { overflow:auto; max-height:65vh; }
			.jc-preview-table { width:100%; min-width:920px; border-collapse:collapse; margin-bottom:16px; }
			.jc-preview-table th { background:#f8f9fa; color:#2c3e50; padding:9px 7px; border-bottom:2px solid #dee2e6; font-size:12px; white-space:nowrap; }
			.jc-preview-table td { padding:9px 7px; border-bottom:1px solid #dee2e6; vertical-align:middle; font-size:12px; }
			.jc-preview-center { text-align:center; white-space:nowrap; }
			.jc-preview-right { text-align:right; white-space:nowrap; }
			.jc-preview-strong { font-weight:700; white-space:nowrap; }
			.jc-release-input { height:32px !important; font-size:13px !important; padding:5px 8px !important; }
			.jc-release-input::-webkit-inner-spin-button,
			.jc-release-input::-webkit-outer-spin-button { min-height:28px; opacity:1; }
		</style>
		<div class="jc-preview-wrap">
			${main_table}
			${ceiling_table}
			${!main_table && !ceiling_table ? '<div style="padding:24px;text-align:center;color:var(--text-muted);">No printable quotation items found.</div>' : ''}
		</div>
		<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:24px;flex-wrap:wrap;margin-top:12px;border-top:1px solid #dee2e6;padding-top:10px;">
			<div class="jc-left-summary" style="font-size:12px;"></div>
			<div class="jc-release-summary" style="width:280px;margin-left:auto;font-size:13px;">
				<div style="display:flex;justify-content:space-between;color:#6c757d;"><span>Subtotal</span><span data-summary="subtotal">-</span></div>
				<div style="display:flex;justify-content:space-between;color:#6c757d;"><span>V.A.T (16%)</span><span data-summary="vat">-</span></div>
				<div style="display:flex;justify-content:space-between;font-weight:700;font-size:16px;color:#2c3e50;margin-top:6px;"><span>Total</span><span data-summary="total">-</span></div>
			</div>
		</div>
	`;
}

// "Releasing in this invoice" table: pieces and square feet being released per item code,
// recomputed live from the release inputs (same idea as the totals under the Quotation Builder's
// batch grid). Non-sft rows (e.g. aluminium sold in Nos) show their own UOM instead of sft.
function render_partial_left_summary(groups) {
	if (!groups.length) return '';
	let total_pcs = 0;
	let total_sft = 0;
	let body = groups.map(g => {
		total_pcs += g.pcs;
		total_sft += g.sft;
		let other = Object.keys(g.other).map(u => `${jc_number(g.other[u], 2)} ${jc_escape(u)}`).join(', ');
		let qty_text = [g.sft > 0 || !other ? jc_number(g.sft, 2) : '', other].filter(Boolean).join(' + ');
		return `<tr>
			<td style="font-weight:600;white-space:nowrap;">${jc_escape(g.code)}</td>
			<td>${jc_escape(g.name)}</td>
			<td style="text-align:right;">${jc_number(g.pcs, 2)}</td>
			<td style="text-align:right;">${qty_text}</td>
		</tr>`;
	}).join('');
	return `
		<div style="font-weight:600;margin-bottom:4px;color:#2c3e50;">Releasing in this invoice</div>
		<table class="table table-bordered" style="width:auto;min-width:420px;margin:0;background:var(--card-bg);">
			<thead style="background:var(--control-bg);">
				<tr><th>Code</th><th>Item</th><th style="text-align:right;">Pcs</th><th style="text-align:right;">Sft</th></tr>
			</thead>
			<tbody>${body}</tbody>
			<tfoot><tr style="font-weight:700;">
				<td colspan="2">Total</td>
				<td style="text-align:right;">${jc_number(total_pcs, 2)}</td>
				<td style="text-align:right;">${jc_number(total_sft, 2)}</td>
			</tr></tfoot>
		</table>
	`;
}

// Recompute the live Subtotal / VAT / Total. Every row (ceiling bundles included)
// contributes its released value: line_amount * release/native_full (VAT-exclusive).
// Also hides the primary action whenever the resulting total is 0 — there's nothing to
// invoice, so the button shouldn't even be there to click.
function update_partial_invoice_summary(dialog, $wrapper) {
	let subtotal = 0;
	let main_total = 0;
	let left_groups = [];
	let left_by_code = {};
	$wrapper.find('.jc-release-input').each(function() {
		let $input = $(this);
		let native_full = flt($input.attr('data-native-full'));
		let line_amount = flt($input.attr('data-line-amount'));
		let remaining = flt($input.attr('data-remaining'));
		let release = flt($input.val());
		if (release < 0) release = 0;
		if (release > remaining) { release = remaining; $input.val(remaining); }
		if (native_full > 0) {
			let released_amount = line_amount * (release / native_full);
			subtotal += released_amount;
			main_total += released_amount;
			// Keep the row's Amount cell in step with what's actually being released, so
			// each line shows its contribution to this invoice instead of the full quoted value.
			$input.closest('tr').find('.jc-row-amount').text(format_currency(released_amount));
		}
		if ($input.attr('data-left-code') !== undefined) {
			let code = $input.attr('data-left-code');
			let left_pcs = release;
			let g = left_by_code[code];
			if (!g) {
				g = left_by_code[code] = { code: code, name: $input.attr('data-left-name'), pcs: 0, sft: 0, other: {} };
				left_groups.push(g);
			}
			g.pcs += left_pcs;
			let qty_left = left_pcs * flt($input.attr('data-left-qty-per-pc'));
			let uom = $input.attr('data-left-uom');
			if (uom === 'sft') g.sft += qty_left;
			else g.other[uom] = (g.other[uom] || 0) + qty_left;
		}
	});
	$wrapper.find('.jc-left-summary').html(render_partial_left_summary(left_groups));
	$wrapper.find('.jc-main-total-amount').text(format_currency(main_total));
	let vat = subtotal * 0.16;
	let total = subtotal + vat;
	$wrapper.find('[data-summary="subtotal"]').text(format_currency(subtotal));
	$wrapper.find('[data-summary="vat"]').text(format_currency(vat));
	$wrapper.find('[data-summary="total"]').text(format_currency(total));
	dialog.get_primary_btn().toggle(total > 0.009);
	return subtotal;
}

// Live component pieces preview for a ceiling bundle row's release input: recomputes
// each component column from the currently typed release sq m via the standard ratios.
function refresh_ceiling_component_preview($input) {
	let remaining = flt($input.attr('data-remaining'));
	let release = flt($input.val());
	if (release < 0) release = 0;
	if (release > remaining) release = remaining;
	let row_name = $input.attr('data-row-name');
	CEILING_COMPONENTS.forEach(component => {
		let pcs = ceiling_component_default_pcs(release, component);
		$input.closest('table')
			.find(`.jc-ceiling-component-cell[data-row-name="${row_name}"][data-component="${component.item_code}"]`)
			.text(pcs);
	});
}

// Sheet-mode glass whose own size is short in stock was cut from another sheet; releasing it
// as-is books a sheet that never left. Resolves true when the release can go ahead; otherwise
// warns and offers JC Operations to log the sheets actually cut (api.get_sheet_release_shortfalls).
async function confirm_sheet_release_stock(page, job_card, releases, on_open_jc_operations) {
	let response = await frappe.call({
		method: 'crystal_alluminium_works.api.get_sheet_release_shortfalls',
		args: {
			job_card_name: job_card.name,
			releases: releases ? JSON.stringify(releases) : null
		},
		freeze: true,
		freeze_message: 'Checking sheet stock...'
	});
	let shortfalls = (response && response.message) || [];
	if (!shortfalls.length) {
		return true;
	}

	let rows_html = shortfalls.map(s => `
		<tr>
			<td>${jc_escape(s.item_code)}</td>
			<td>${jc_escape(s.item_name)}</td>
			<td>${jc_escape(s.size)}</td>
			<td style="text-align:right;">${jc_number(s.needed, 0)}</td>
			<td style="text-align:right;" class="text-danger">${jc_number(s.available, 0)}</td>
		</tr>
	`).join('');

	return new Promise(resolve => {
		let d = new frappe.ui.Dialog({
			title: 'Sheet stock low',
			fields: [{
				fieldtype: 'HTML',
				fieldname: 'body',
				options: `
					<p>There aren't enough sheets of these sizes in stock for this release:</p>
					<table class="table table-bordered table-sm">
						<thead>
							<tr>
								<th>Item Code</th><th>Item</th><th>Sheet Size</th>
								<th style="text-align:right;">Releasing</th>
								<th style="text-align:right;">In Stock</th>
							</tr>
						</thead>
						<tbody>${rows_html}</tbody>
					</table>
					<p>If they were cut from another sheet, record the sheet actually used in
					<b>JC Operations</b>, then release again.</p>
				`
			}],
			primary_action_label: 'Continue to JC Operations',
			primary_action: function() {
				d.hide();
				if (on_open_jc_operations) on_open_jc_operations();
				let sheet_rows = [];
				shortfalls.forEach(s => sheet_rows.push(...(s.rows || [])));
				open_jc_operations_modal(page, job_card, null, { sheet_rows: sheet_rows });
				resolve(false);
			},
			secondary_action_label: 'Release anyway',
			secondary_action: function() {
				// Resolve before hiding: onhide resolves false.
				resolve('short');
				d.hide();
			}
		});
		d.onhide = function() {
			resolve(false);
			d.$wrapper.remove();
		};
		d.show();
	});
}

async function create_partial_invoice_from_job_card(job_card, dialog, page) {
	let $wrapper = dialog.fields_dict.preview.$wrapper;

	// Every row's release qty, ceiling bundles included — pieces and money both flow
	// from this same sq-m/qty release, same as quotation/sales order/full invoice.
	let releases = [];
	let releases_by_row = {};
	$wrapper.find('.jc-release-input').each(function() {
		let $input = $(this);
		let qty = flt($input.val());
		let remaining = flt($input.attr('data-remaining'));
		if (qty > remaining) qty = remaining;
		if (qty > 0) {
			let row_name = $input.attr('data-row-name');
			releases.push({ row: row_name, qty: qty });
			releases_by_row[row_name] = qty;
		}
	});

	if (!releases.length) {
		frappe.msgprint(__('Enter a quantity to release on the Release Items tab.'));
		return;
	}

	let stock_check = await confirm_sheet_release_stock(page, job_card, releases, () => dialog.hide());
	if (!stock_check) {
		return;
	}
	let collector = await jc_choose_collector(job_card);
	if (collector === false) return;

	let response = await frappe.call({
		method: 'crystal_alluminium_works.api.make_partial_sales_invoice_from_job_card',
		args: {
			job_card_name: job_card.name,
			releases: JSON.stringify(releases),
			collector: collector ? JSON.stringify(collector) : null,
			release_short: stock_check === 'short' ? 1 : 0
		},
		freeze: true,
		freeze_message: 'Creating partial Sales Invoice...'
	});

	if (response && !response.exc && response.message) {
		dialog.hide();
		frappe.show_alert({
			message: 'Partial Sales Invoice Created!',
			indicator: 'green'
		});
		frappe.set_route('sales-invoice-manager', response.message);
	}
}

async function open_partial_invoice_modal(job_card, page) {
	if (!job_card.quotation) {
		frappe.msgprint(__('This Job Card is not linked to a Quotation.'));
		return;
	}

	let quotation = await frappe.db.get_doc('Quotation', job_card.quotation);

	var dialog;
	dialog = new frappe.ui.Dialog({
		title: 'Partial Invoice',
		size: 'extra-large',
		fields: [
			{ fieldtype: 'HTML', fieldname: 'preview' }
		],
		primary_action_label: 'Create Partial Invoice',
		primary_action: function() {
			create_partial_invoice_from_job_card(job_card, dialog, page);
		}
	});

	// Dialog.hide() only hides the modal — it never removes $wrapper from <body>. Every
	// previous "Partial Invoice" opened in this session (even after navigating away)
	// stays parked in the DOM, and its elements share the same ids as this new dialog's
	// (the id is derived only from doctype + fieldname). Remove it once hidden so repeat
	// opens never accumulate stale, id-colliding dialogs.
	dialog.onhide = function() {
		dialog.$wrapper.remove();
	};

	let $wrapper = dialog.fields_dict.preview.$wrapper;
	$wrapper.html(render_job_card_partial_invoice_preview(quotation, job_card.jc_operations_pending_rows));
	$wrapper.on('input change', '.jc-release-input', function() {
		refresh_ceiling_component_preview($(this));
		update_partial_invoice_summary(dialog, $wrapper);
	});
	$wrapper.on('click', '.jc-reset-release-btn', function() {
		let $table = $(this).closest('table');
		$table.find('.jc-release-input').each(function() {
			$(this).val($(this).attr('data-remaining'));
			refresh_ceiling_component_preview($(this));
		});
		update_partial_invoice_summary(dialog, $wrapper);
	});
	update_partial_invoice_summary(dialog, $wrapper);
	dialog.show();
}

function bind_single_job_card_detail_events(page, $body, job_card, quotation, history, sales_invoices, released_items) {
	// $body is reused across job cards within a session, so drop every handler the previous
	// job card bound — including the View menu's change handler, which otherwise keeps the old
	// job card's data, runs first, and clears the select before the current one reads it.
	$body.off('.job-card-detail');

	$body.on('click.job-card-detail', '[data-action="open-quotation"]', function() {
		if (job_card.quotation) {
			frappe.set_route('quotation-manager', job_card.quotation);
		}
	});

	$body.on('click.job-card-detail', '[data-action="open-customer"]', function() {
		if (job_card.customer) {
			frappe.set_route('customer-manager', job_card.customer);
		}
	});



	$body.on('click.job-card-detail', '[data-action="edit-job-card"]', function() {
		open_edit_job_card_modal(page, job_card, quotation);
	});

	$body.on('click.job-card-detail', '[data-action="skip-all-sheets"]', function() {
		let count = (job_card.jc_operations_pending_sheet_rows || []).length;
		frappe.confirm(
			`Mark ${count === 1 ? 'the glass sheet row' : `all ${count} glass sheet rows`} as sold whole from stock?<br><br>
			Each releases its sold sheet size. If a size turns out short at release, you'll be asked to
			log the sheet it was cut from in <b>JC Operations</b>.`,
			() => frappe.call({
				method: 'crystal_alluminium_works.api.skip_all_sheet_jc_operations',
				args: { job_card_name: job_card.name },
				freeze: true,
				callback: function(r) {
					let skipped = (r.message || {}).skipped || 0;
					frappe.show_alert({ message: `Skipped ${skipped} sheet ${skipped === 1 ? 'row' : 'rows'}`, indicator: 'green' });
					load_single_job_card_detail(page, job_card.name);
				}
			})
		).set_title(__('Skip all sheets'));
	});

	$body.on('click.job-card-detail', '[data-action="jc-operations"]', function() {
		open_jc_operations_modal(page, job_card, quotation);
	});

	$body.on('click.job-card-detail', '[data-action="download-job-card-pdf"]', function() {
		let sections = get_job_card_pdf_sections(quotation);
		if (sections.length <= 1 && !sections.some(section => section.items.length)) {
			open_job_card_pdf(job_card.name);
			return;
		}
		open_job_card_download_dialog(job_card.name, sections);
	});

	$body.on('click.job-card-detail', '[data-action="export-job-card-layout"]', function() {
		let export_url = frappe.urllib.get_full_url(
			`/api/method/crystal_alluminium_works.api.export_job_card_layout?name=${encodeURIComponent(job_card.name)}`
		);
		window.open(export_url, '_blank');
	});

	$body.on('click.job-card-detail', '[data-action="override-job-term"]', function(e) {
		e.preventDefault();
		open_override_job_term_dialog(page, job_card);
	});

	$body.on('click.job-card-detail', '[data-action="create-sales-invoice"]', async function() {
		let stock_check = await confirm_sheet_release_stock(page, job_card, null);
		if (!stock_check) {
			return;
		}
		frappe.confirm(
			'<b>Create Sales Invoice?</b><br><br>This will create, submit, and mark the Sales Invoice as paid from the fully paid Job Card.',
			async () => {
				let collector = await jc_choose_collector(job_card);
				if (collector === false) return;
				frappe.call({
					method: 'crystal_alluminium_works.api.make_sales_invoice_from_job_card',
					args: {
						job_card_name: job_card.name,
						collector: collector ? JSON.stringify(collector) : null,
						release_short: stock_check === 'short' ? 1 : 0
					},
					freeze: true,
					freeze_message: 'Creating paid Sales Invoice...',
					callback: function(r) {
						if (!r.exc && r.message) {
							frappe.show_alert({
								message: 'Paid Sales Invoice Created!',
								indicator: 'green'
							});
							frappe.set_route('sales-invoice-manager', r.message);
						}
					}
				});
			}
		);
	});

	$body.on('click.job-card-detail', '[data-action="cancel-job-card"]', function() {
		frappe.call({
			method: 'crystal_alluminium_works.api.get_job_card_cancel_eligibility',
			args: { job_card_name: job_card.name },
			freeze: true,
			callback: function(r) {
				let eligibility = r.message || {};
				if ((eligibility.reasons || []).length) {
					frappe.msgprint(eligibility.reasons.join('<br>'));
					return;
				}

				if (eligibility.needs_refund) {
					open_job_card_cancel_choice_modal(page, job_card, eligibility.refund_amount);
					return;
				}

				confirm_and_cancel_job_card(page, job_card);
			}
		});
	});

	$body.on('click.job-card-detail', '[data-action="create-partial-invoice"]', function() {
		open_partial_invoice_modal(job_card, page);
	});

	$body.on('click.job-card-detail', '[data-action="go-to-sales-invoice"]', function() {
		if ((sales_invoices || [])[0] && sales_invoices[0].name) {
			frappe.set_route('sales-invoice-manager', sales_invoices[0].name);
		}
	});

	$body.on('click.job-card-detail', '[data-action="switch-jc-history-tab"]', function() {
		let tab = $(this).data('tab');
		let $card = $(this).closest('.jc-history-card');
		$card.find('.jc-history-tab').removeClass('active');
		$(this).addClass('active');
		$card.find('.jc-history-panel').removeClass('active');
		$card.find(`.jc-history-panel-${tab}`).addClass('active');
	});

	$body.on('change.job-card-detail', '[data-action="view-menu"]', function() {
		let action = $(this).val();
		if (action === 'open-quotation' && job_card.quotation) {
			frappe.set_route('quotation-manager', job_card.quotation);
		} else if (action === 'go-to-sales-invoice' && (sales_invoices || [])[0] && sales_invoices[0].name) {
			frappe.set_route('sales-invoice-manager', sales_invoices[0].name);
		} else if (action === 'open-customer' && job_card.customer) {
			frappe.set_route('customer-manager', job_card.customer);
		}
		$(this).val('');
	});

	$body.on('click.job-card-detail', '.jc-view-sheets-btn', function() {
		open_jc_sheets_consumed_dialog($(this));
	});

	$body.on('click.job-card-detail', '.jc-released-invoice-link', function(e) {
		e.preventDefault();
		let invoice_name = $(this).attr('data-invoice');
		if (invoice_name) {
			frappe.set_route('sales-invoice-manager', invoice_name);
		}
	});

	$body.on('click.job-card-detail', '[data-action="view-released-items"]', async function() {
		let invoice_name = $(this).attr('data-invoice');
		let items = (released_items || []).filter(entry => (entry.sales_invoice || '') === invoice_name);
		if (!job_card.quotation) {
			open_released_items_breakdown_modal(invoice_name, items, null);
			return;
		}
		// `quotation` here only carries summary fields from get_job_card_detail (no items
		// child table) — fetch the full doc, same as the partial invoice modal does.
		let full_quotation = await frappe.db.get_doc('Quotation', job_card.quotation);
		open_released_items_breakdown_modal(invoice_name, items, full_quotation);
	});
}

function open_released_items_breakdown_modal(invoice_name, items, quotation) {
	let dialog = new frappe.ui.Dialog({
		title: `Released Items — ${invoice_name || ''}`,
		size: 'extra-large',
		fields: [
			{
				fieldname: 'breakdown',
				fieldtype: 'HTML',
				options: render_released_items_breakdown_preview(items, quotation)
			}
		]
	});
	dialog.show();
}

// Reconstructs each released row's Pcs/Qty by scaling the order row's quantities
// down to the share that was actually released (qty_released / native full),
// since Glass/Aluminium/Ceiling rows split a single release across pieces and area.
function get_released_row_quantities(row, qty_released) {
	let category = row.custom_product_category || '';
	let base = get_job_card_row_quantities(row);

	if (category === 'Glass' && row.custom_glass_sale_mode === 'Sheet') {
		return { pieces: flt(qty_released || 0), qty: base.qty, uom: base.uom };
	}

	let native_full = get_partial_native_full(row);
	let ratio = native_full > 0 ? flt(qty_released || 0) / native_full : 0;
	return {
		pieces: jc_number(base.pieces * ratio, 2),
		qty: jc_number(base.qty * ratio, 3),
		uom: base.uom
	};
}

function build_released_breakdown_matches(items, quotation) {
	let rows_by_name = {};
	(quotation && quotation.items ? quotation.items : []).forEach(row => {
		rows_by_name[row.name] = row;
	});

	return (items || [])
		.map(entry => ({ entry, row: rows_by_name[entry.quotation_item] }))
		.filter(match => !!match.row);
}

function render_released_breakdown_main_table(matches, has_color_rows, has_glass_rows) {
	let main_matches = matches.filter(m => (m.row.custom_product_category || '') !== 'Ceiling');
	if (!main_matches.length) {
		return '';
	}

	let totals = { pcs: 0, qty: 0, holes: 0, notches: 0, amount: 0 };
	let rows = main_matches.map(({ entry, row }) => {
		let category = row.custom_product_category || '';
		let quantities = get_released_row_quantities(row, entry.qty_released);
		let line_amount = flt(entry.amount || 0);
		let width_sides = cint(row.custom_polish_width_sides || 0);
		let height_sides = cint(row.custom_polish_height_sides || 0);

		if (category === 'Glass' && !width_sides && !height_sides && cint(row.custom_polishing || 0)) {
			width_sides = 2;
			height_sides = 2;
		}

		let polish_sides = width_sides + height_sides;
		let display_width = category === 'Glass' ? (jc_number(row.custom_width_mm || 0, 0) || '-') : '-';
		let display_height = category === 'Glass' ? (jc_number(row.custom_height_mm || 0, 0) || '-') : '-';

		totals.pcs += flt(quantities.pieces || 0);
		totals.qty += flt(quantities.qty || 0);
		totals.holes += cint(row.custom_holes || 0) * cint(row.qty || 0);
		totals.notches += cint(row.custom_notches || 0) * cint(row.qty || 0);
		totals.amount += line_amount;

		return `
			<tr>
				<td class="jc-preview-strong">${jc_escape(row.item_code || '')}</td>
				<td>${jc_escape(row.item_name || row.item_code || '')}</td>
				${has_color_rows ? `<td class="jc-preview-center">${jc_escape(row.custom_aluminium_color || '-')}</td>` : ''}
				<td class="jc-preview-center">${jc_number(quantities.pieces, 2)}</td>
				<td class="jc-preview-center">${jc_number(quantities.qty, 3)}</td>
				<td class="jc-preview-center">${jc_escape(jc_short_uom(quantities.uom))}</td>
				<td class="jc-preview-center">${category === 'Glass' ? jc_escape(row.custom_numbering || '-') : '-'}</td>
				${has_glass_rows ? `
					<td class="jc-preview-center">${jc_escape(display_width)}</td>
					<td class="jc-preview-center">${jc_escape(display_height)}</td>
					<td class="jc-preview-center">${category === 'Glass' && polish_sides > 0 ? polish_sides : '-'}</td>
					<td class="jc-preview-center">${category === 'Glass' && cint(row.custom_holes || 0) > 0 ? cint(row.custom_holes || 0) * cint(row.qty || 0) : '-'}</td>
					<td class="jc-preview-center">${category === 'Glass' && cint(row.custom_notches || 0) > 0 ? cint(row.custom_notches || 0) * cint(row.qty || 0) : '-'}</td>
				` : ''}
				<td class="jc-preview-right jc-row-amount">${format_currency(line_amount)}</td>
			</tr>
		`;
	}).join('');

	return `
		<table class="jc-preview-table">
			<thead>
				<tr>
					<th>Code</th>
					<th>Item</th>
					${has_color_rows ? '<th class="jc-preview-center">Color</th>' : ''}
					<th class="jc-preview-center">Pcs</th>
					<th class="jc-preview-center">Qty</th>
					<th class="jc-preview-center">UOM</th>
					<th class="jc-preview-center">No</th>
					${has_glass_rows ? `
						<th class="jc-preview-center">Width</th>
						<th class="jc-preview-center">Height</th>
						<th class="jc-preview-center">Polish Sides</th>
						<th class="jc-preview-center">Holes</th>
						<th class="jc-preview-center">Notches</th>
					` : ''}
					<th class="jc-preview-right">Amount</th>
				</tr>
			</thead>
			<tbody>
				${rows}
				<tr>
					<td colspan="${has_color_rows ? 3 : 2}"></td>
					<td class="jc-preview-center jc-preview-strong">${jc_number(totals.pcs, 2)}</td>
					<td class="jc-preview-center jc-preview-strong">${jc_number(totals.qty, 3)}</td>
					${has_glass_rows ? `
						<td colspan="5"></td>
						<td class="jc-preview-center jc-preview-strong">${totals.holes}</td>
						<td class="jc-preview-center jc-preview-strong">${totals.notches}</td>
					` : '<td colspan="2"></td>'}
					<td class="jc-preview-right jc-preview-strong jc-main-total-amount">${format_currency(totals.amount)}</td>
				</tr>
			</tbody>
		</table>
	`;
}

function render_released_breakdown_ceiling_table(matches) {
	let ceiling_matches = matches.filter(m => (m.row.custom_product_category || '') === 'Ceiling');
	if (!ceiling_matches.length) {
		return '';
	}

	let ceiling_board_item_codes = JC_CEILING_BOARD_ITEM_CODES;
	let ceiling_component_labels = ['Board', 'MainT', 'Sub Cross 4ft', 'Sub Cross 2ft', 'Wall angle'];
	let has_ceiling_bundle = ceiling_matches.some(({ row }) => flt(row.custom_ceiling_sq_m || 0) > 0);
	let ceiling_single_labels = [];

	if (!has_ceiling_bundle) {
		ceiling_matches.forEach(({ row }) => {
			let label = ceiling_board_item_codes.includes(row.item_code)
				? 'Board'
				: (row.item_name || row.item_code || '');
			if (label && !ceiling_single_labels.includes(label)) {
				ceiling_single_labels.push(label);
			}
		});
	}

	let ceiling_columns = has_ceiling_bundle ? ceiling_component_labels : ceiling_single_labels;

	let rows = ceiling_matches.map(({ entry, row }, idx) => {
		let is_bundle = flt(row.custom_ceiling_sq_m || 0) > 0;
		let released_qty = flt(entry.qty_released || 0);
		let line_amount = flt(entry.amount || 0);
		let item_label = ceiling_board_item_codes.includes(row.item_code)
			? 'Board'
			: (row.item_name || row.item_code || '');
		let display_uom = (is_bundle || ceiling_board_item_codes.includes(row.item_code))
			? (row.uom || 'Square Meter')
			: (row.uom || 'Nos');

		let component_cells;
		if (is_bundle) {
			component_cells = ceiling_columns.map(column => {
				let component = CEILING_COMPONENTS.find(c => c.item_code === column);
				let pcs = component ? ceiling_component_default_pcs(released_qty, component) : '-';
				return `<td class="jc-preview-center">${pcs}</td>`;
			}).join('');
		} else {
			component_cells = ceiling_columns.map(column => {
				let value = item_label === column ? jc_number(released_qty, 0) : '-';
				return `<td class="jc-preview-center">${jc_escape(value)}</td>`;
			}).join('');
		}

		return `
			<tr>
				<td class="jc-preview-center">${idx + 1}</td>
				<td>${jc_escape(row.item_name || row.item_code || '')}</td>
				${has_ceiling_bundle ? `<td class="jc-preview-center">${is_bundle ? jc_number(released_qty, 3) : '-'}</td>` : ''}
				<td class="jc-preview-center">${jc_escape(jc_short_uom(display_uom))}</td>
				${component_cells}
				<td class="jc-preview-right jc-row-amount">${format_currency(line_amount)}</td>
			</tr>
		`;
	}).join('');

	return `
		<table class="jc-preview-table">
			<thead>
				<tr>
					<th class="jc-preview-center">No</th>
					<th>Item</th>
					${has_ceiling_bundle ? '<th class="jc-preview-center">Quantity</th>' : ''}
					<th class="jc-preview-center">UOM</th>
					${ceiling_columns.map(column => `<th class="jc-preview-center">${jc_escape(column)}</th>`).join('')}
					<th class="jc-preview-right">Amount</th>
				</tr>
			</thead>
			<tbody>${rows}</tbody>
		</table>
	`;
}

function render_released_items_breakdown_preview(items, quotation) {
	let matches = build_released_breakdown_matches(items, quotation);
	let has_color_rows = matches.some(({ row }) => (row.custom_aluminium_color || '').trim());
	let has_glass_rows = matches.some(({ row }) => (row.custom_product_category || '') === 'Glass');
	let main_table = render_released_breakdown_main_table(matches, has_color_rows, has_glass_rows);
	let ceiling_table = render_released_breakdown_ceiling_table(matches);

	return `
		<style>
			.jc-preview-wrap { overflow:auto; max-height:65vh; }
			.jc-preview-table { width:100%; min-width:920px; border-collapse:collapse; margin-bottom:16px; }
			.jc-preview-table th { background:#f8f9fa; color:#2c3e50; padding:9px 7px; border-bottom:2px solid #dee2e6; font-size:12px; white-space:nowrap; }
			.jc-preview-table td { padding:9px 7px; border-bottom:1px solid #dee2e6; vertical-align:middle; font-size:12px; }
			.jc-preview-center { text-align:center; white-space:nowrap; }
			.jc-preview-right { text-align:right; white-space:nowrap; }
			.jc-preview-strong { font-weight:700; white-space:nowrap; }
		</style>
		<div class="jc-preview-wrap">
			${main_table}
			${ceiling_table}
			${!main_table && !ceiling_table ? '<div style="padding:24px;text-align:center;color:var(--text-muted);">No released items found for this invoice.</div>' : ''}
		</div>
	`;
}

function render_job_card_history_rows(history, currency, job_card) {
	if (!history.length) {
		return `
			<tr>
				<td colspan="8" style="padding:24px;text-align:center;color:var(--text-muted);">
					No job card history yet.
				</td>
			</tr>
		`;
	}

	return history.map(function(entry) {
		return `
			<tr>
				<td>${frappe.utils.escape_html(entry.change_type || '-')}</td>
				<td>${frappe.utils.escape_html(entry.changed_by || '-')}</td>
				<td>${frappe.utils.escape_html(frappe.datetime.str_to_user(entry.creation || '') || '-')}</td>
				<td>${frappe.utils.escape_html(entry.payment_mode || '-')}</td>
				<td>${frappe.utils.escape_html(entry.payment_option || '-')}</td>
				<td style="text-align:right;">${format_currency(entry.amount_paid || 0, currency)}</td>
				<td style="text-align:right;">${format_currency(entry.payment_amount || 0, currency)}</td>
				<td style="text-align:right;font-weight:600;">${format_currency(entry.balance_amount || 0, currency)}</td>
			</tr>
		`;
	}).join('');
}

function group_released_items_by_invoice(released_items) {
	let groups_by_invoice = {};
	let order = [];

	released_items.forEach(function(entry) {
		let key = entry.sales_invoice || '';
		if (!groups_by_invoice[key]) {
			groups_by_invoice[key] = {
				sales_invoice: entry.sales_invoice,
				creation: entry.creation,
				is_partial: entry.is_partial,
				items_count: 0,
				amount: 0,
				items: []
			};
			order.push(key);
		}
		let group = groups_by_invoice[key];
		group.items.push(entry);
		group.items_count += 1;
		group.amount += flt(entry.amount || 0);
		// Keep the earliest creation/is_partial seen for the invoice-level row.
		if (entry.creation && (!group.creation || entry.creation < group.creation)) {
			group.creation = entry.creation;
		}
	});

	return order.map(key => groups_by_invoice[key]);
}

function render_job_card_released_items_rows(released_items, currency) {
	if (!released_items.length) {
		return `
			<tr>
				<td colspan="6" style="padding:24px;text-align:center;color:var(--text-muted);">
					No items released yet.
				</td>
			</tr>
		`;
	}

	let groups = group_released_items_by_invoice(released_items);

	return groups.map(function(group) {
		return `
			<tr>
				<td>${frappe.utils.escape_html(frappe.datetime.str_to_user(group.creation || '') || '-')}</td>
				<td>
					<a href="#" class="jc-released-invoice-link" data-invoice="${frappe.utils.escape_html(group.sales_invoice || '')}">
						${frappe.utils.escape_html(group.sales_invoice || '-')}
					</a>
				</td>
				<td style="text-align:right;">${group.items_count}</td>
				<td style="text-align:right;">${format_currency(group.amount || 0, currency)}</td>
				<td>${group.is_partial ? 'Partial' : 'Final'}</td>
				<td style="text-align:right;">
					<button class="btn btn-xs btn-default" data-action="view-released-items" data-invoice="${frappe.utils.escape_html(group.sales_invoice || '')}">
						View
					</button>
				</td>
			</tr>
		`;
	}).join('');
}

function render_job_card_history_section(history, released_items, currency, job_card, stock_deductions) {
	return `
		<div class="jc-detail-card jc-history-card">
			<div class="jc-history-tabs">
				<div class="jc-history-tab active" data-action="switch-jc-history-tab" data-tab="payments">Payment History</div>
				<div class="jc-history-tab" data-action="switch-jc-history-tab" data-tab="released">Released Items</div>
				<div class="jc-history-tab" data-action="switch-jc-history-tab" data-tab="deductions">Stock Deducted</div>
			</div>
			<div class="jc-history-panel jc-history-panel-payments active">
				<div class="jc-history-table-wrap">
					<table class="jc-history-table">
						<thead>
							<tr>
								<th>Change</th>
								<th>Changed By</th>
								<th>Changed On</th>
								<th>Payment Mode</th>
								<th>Payment Option</th>
								<th style="text-align:right;">Amount Paid</th>
								<th style="text-align:right;">Paid To Date</th>
								<th style="text-align:right;">Balance</th>
							</tr>
						</thead>
						<tbody>
							${render_job_card_history_rows(history, currency, job_card)}
						</tbody>
					</table>
				</div>
			</div>
			<div class="jc-history-panel jc-history-panel-released">
				<div class="jc-history-table-wrap">
					<table class="jc-history-table">
						<thead>
							<tr>
								<th>Released On</th>
								<th>Sales Invoice</th>
								<th style="text-align:right;">Items</th>
								<th style="text-align:right;">Amount</th>
								<th>Invoice Type</th>
								<th style="text-align:right;"></th>
							</tr>
						</thead>
						<tbody>
							${render_job_card_released_items_rows(released_items, currency)}
						</tbody>
					</table>
				</div>
			</div>
			<div class="jc-history-panel jc-history-panel-deductions">
				<div class="jc-history-deductions-scroll">
					${(function() {
						let glass_html = render_job_card_stock_deduction_group('Glass', stock_deductions, 'Glass', [
							{ label: 'Deducted On', align: 'left' },
							{ label: 'Saved On', align: 'left' },
							{ label: 'Item', align: 'left' },
							{ label: 'Qty (SFT)', align: 'right' },
							{ label: 'Glass Item Consumed', align: 'left' },
							{ label: 'Sheets Consumed', align: 'left' },
							{ label: 'Status', align: 'left' },
						], render_job_card_glass_deduction_row);
						let ceiling_html = render_job_card_stock_deduction_group('Ceiling', stock_deductions, 'Ceiling', [
							{ label: 'Deducted On', align: 'left' },
							{ label: 'Ceiling Product', align: 'left' },
							{ label: 'Item Consumed', align: 'left' },
							{ label: 'Qty', align: 'right' },
							{ label: 'UOM', align: 'left' },
							{ label: 'Status', align: 'left' },
						], render_job_card_generic_deduction_row);
						let other_html = render_job_card_stock_deduction_group('Other', stock_deductions, 'Other', [
							{ label: 'Deducted On', align: 'left' },
							{ label: 'Quotation Item', align: 'left' },
							{ label: 'Item Consumed', align: 'left' },
							{ label: 'Qty', align: 'right' },
							{ label: 'UOM', align: 'left' },
							{ label: 'Status', align: 'left' },
						], render_job_card_generic_deduction_row);

						let combined = glass_html + ceiling_html + other_html;
						if (!combined.trim()) {
							return `<div style="padding:24px;text-align:center;color:var(--text-muted);">No stock deductions recorded yet.</div>`;
						}
						return combined;
					})()}
				</div>
			</div>
		</div>
	`;
}

const JC_STOCK_DEDUCTION_BUCKETS = {
	Glass: ['Glass'],
	Ceiling: ['Ceiling'],
	Other: ['Aluminium', 'Fittings', 'Rubber', 'Silicone', ''],
};

function render_job_card_stock_deduction_group(title, stock_deductions, bucket, columns, row_renderer) {
	let categories = JC_STOCK_DEDUCTION_BUCKETS[bucket] || [];
	let rows = (stock_deductions || []).filter(function(row) {
		return categories.indexOf(row.category || '') !== -1;
	});

	if (!rows.length) {
		return '';
	}

	return `
		<div class="jc-history-deduction-group">
			<div class="jc-history-table-wrap">
				<table class="jc-history-table">
					<thead>
						<tr>
							${columns.map(function(col) {
								return `<th${col.align === 'right' ? ' style="text-align:right;"' : ''}>${jc_escape(col.label)}</th>`;
							}).join('')}
						</tr>
					</thead>
					<tbody>
						${rows.map(row_renderer).join('')}
					</tbody>
				</table>
			</div>
		</div>
	`;
}

function jc_stock_deduction_status_label(row) {
	if (row.status === 'Saved') {
		return `<span class="label" style="background-color: #ff9800; color: white; font-weight: normal; padding: 3px 8px; border-radius: 4px;">Saved</span>`;
	}
	return `<span class="label" style="background-color: #4caf50; color: white; font-weight: normal; padding: 3px 8px; border-radius: 4px;">Deducted</span>`;
}

function jc_stock_deduction_date_str(row) {
	let date_str = row.posting_date ? frappe.datetime.str_to_user(row.posting_date || '') : '';
	if (row.posting_time && date_str) {
		date_str += ' ' + row.posting_time;
	}
	return date_str;
}

function open_jc_sheets_consumed_dialog($btn) {
	let sheets = [];
	try {
		sheets = JSON.parse($btn.attr('data-sheets') || '[]');
	} catch (e) {}
	let cutoff_rows = cint($btn.attr('data-cutoff-rows') || 0);
	let only_cutoffs = cint($btn.attr('data-is-cutoff') || 0) === 1;

	let body_rows = sheets.filter(s => !s.is_cutoff).map(s => `
		<tr>
			<td>${jc_escape(s.item_consumed || '-')}</td>
			<td>${jc_escape(s.size || '-')}</td>
			<td style="text-align:right;">${jc_number(s.pcs, 0)}</td>
		</tr>
	`);
	if (only_cutoffs || sheets.some(s => s.is_cutoff)) {
		body_rows.push(`
			<tr>
				<td>Cutoffs</td>
				<td class="text-muted">—</td>
				<td style="text-align:right;" class="text-muted">N/A</td>
			</tr>
		`);
	}

	// Only an item logged purely as Cutoffs gets a note — the placeholder rows JC Operations
	// adds alongside real sheets (see _collapse_cutoff_deductions in api.py) aren't shown.
	let note = (only_cutoffs && cutoff_rows)
		? `Logged as Cutoffs on ${cutoff_rows} row${cutoff_rows === 1 ? '' : 's'} — no stock deducted.`
		: '';

	let d = new frappe.ui.Dialog({
		title: __('Sheets Consumed'),
		size: 'small',
		fields: [{ fieldtype: 'HTML', fieldname: 'sheets_html' }]
	});
	d.fields_dict.sheets_html.$wrapper.html(`
		<div class="text-muted small" style="margin-bottom:8px;">${jc_escape($btn.attr('data-item') || '')}</div>
		<table class="table table-bordered table-sm" style="margin-bottom:${note ? '8px' : '0'};">
			<thead>
				<tr>
					<th>Item Consumed</th>
					<th>Size</th>
					<th style="text-align:right;">Pcs</th>
				</tr>
			</thead>
			<tbody>${body_rows.join('') || '<tr><td colspan="3" class="text-muted text-center">No sheets recorded.</td></tr>'}</tbody>
		</table>
		${note ? `<div class="text-muted small">${jc_escape(note)}</div>` : ''}
	`);
	d.show();
}

function render_job_card_glass_deduction_row(row) {
	let date_str = jc_stock_deduction_date_str(row);

	let saved_on_str = row.saved_on ? frappe.datetime.str_to_user(row.saved_on.split(' ')[0]) : '';
	if (row.saved_on && row.saved_on.split(' ')[1]) {
		saved_on_str += ' ' + row.saved_on.split(' ')[1].substring(0, 8);
	}

	// The sheets themselves open in a small modal (open_jc_sheets_consumed_dialog) rather
	// than crowding the table cell.
	let has_sheets = (row.sheets || []).length > 0 || cint(row.cutoff_rows || 0) > 0;
	let sheets_html = has_sheets
		? `<button class="btn btn-default btn-xs jc-view-sheets-btn"
				data-item="${jc_escape(row.quotation_item_name || row.quotation_item_code || '')}"
				data-sheets="${jc_escape(JSON.stringify(row.sheets || []))}"
				data-cutoff-rows="${cint(row.cutoff_rows || 0)}"
				data-is-cutoff="${row.is_cutoff ? 1 : 0}">View</button>`
		: '-';

	return `
		<tr>
			<td>${jc_escape(date_str || '-')}</td>
			<td>${jc_escape(saved_on_str || '-')}</td>
			<td>${jc_escape(row.quotation_item_name || row.quotation_item_code || '-')}</td>
			<td style="text-align:right;">${jc_number(row.qty, 4)}</td>
			<td>${jc_escape(row.item_code || '')}</td>
			<td>${sheets_html}</td>
			<td>${jc_stock_deduction_status_label(row)}</td>
		</tr>
	`;
}

function render_job_card_generic_deduction_row(row) {
	let date_str = jc_stock_deduction_date_str(row);

	return `
		<tr>
			<td>${jc_escape(date_str || '-')}</td>
			<td>${jc_escape(row.quotation_item_name || row.quotation_item_code || '-')}</td>
			<td>${jc_escape(row.item_code || '')}</td>
			<td style="text-align:right;">${jc_number(row.qty, 4)}</td>
			<td>${jc_escape(row.uom || '-')}</td>
			<td>${jc_stock_deduction_status_label(row)}</td>
		</tr>
	`;
}

function render_single_job_card_detail(job_card, quotation, history, sales_invoices, flags, released_items, stock_deductions) {
	released_items = released_items || [];
	flags = flags || {};
	let amendment_pending = !!(flags.quotation_amendment_pending || flags.invoice_amendment_pending);
	let currency = quotation && quotation.currency ? quotation.currency : 'KES';
	let balance = flt(job_card.balance_amount || 0);
	let has_sales_invoice = !!((sales_invoices || []).length);
	// Edit Job Card / the deposit counter has no GL and no invoice behind it — it's a
	// cash-customer concept. Invoices (partial or full) only ever track released items,
	// never payments, for either customer type — so Edit Job Card must stay available even
	// after a Sales Invoice exists — it's the only way a cash customer who hadn't fully
	// paid before their first release can ever reach a zero balance.
	let is_cash_customer = normalize_job_card_payment_mode(job_card.payment_mode) === 'cash';
	let can_edit_job_card = get_settled_job_card_balance(balance) > 0 && is_cash_customer;
	let can_create_invoice = can_create_invoice_from_job_card(job_card, quotation, history, sales_invoices);
	// Cash and invoice customers both release/bill items through the same Partial
	// Invoice flow now — the Job Card tracks payment/balance either way, and the
	// invoice itself never touches GL.
	let can_create_partial_invoice = !amendment_pending && can_create_partial_invoice_from_job_card(job_card, quotation);
	
	// Glass still waiting on JC Operations — cut-size/laminated without consumption, and Sheet
	// rows with neither a logged cut nor Skip (api._rows_pending_jc_operations).
	let glass_ops_pending = ((job_card.jc_operations_pending_rows || []).length > 0);
	let pending_sheet_count = (job_card.jc_operations_pending_sheet_rows || []).length;
	let pending_cut_count = (job_card.jc_operations_pending_rows || []).length - pending_sheet_count;

	if (amendment_pending || glass_ops_pending) {
		can_edit_job_card = amendment_pending ? false : can_edit_job_card;
		can_create_invoice = false;
		// Pending JC Operations only holds back the glass that needs it (cut-size, laminated,
		// and Sheet rows not yet logged or skipped); everything else can still go out on a
		// Partial Invoice. The server
		// re-checks the rows actually released (api._validate_glass_consumption).
		can_create_partial_invoice = !amendment_pending && can_create_partial_invoice
			&& !!(quotation && quotation.has_releasable_items_ready);
	}

	// A cancelled Job Card is a dead end — no further transactions of any kind against it.
	let is_cancelled = job_card.status === 'Cancelled';
	if (is_cancelled) {
		can_edit_job_card = false;
		can_create_invoice = false;
		can_create_partial_invoice = false;
	}
	let primary_invoice_action = !has_sales_invoice && can_create_invoice
		? '<button class="btn btn-primary" data-action="create-sales-invoice">Create Sales Invoice</button>'
		: '';

	// Best-effort visibility check — cancel_job_card re-verifies all of this server-side
	// via get_job_card_cancel_eligibility before actually cancelling.
	let has_submitted_invoice = (sales_invoices || []).some(inv => cint(inv.docstatus) === 1);
	let has_released_items = !!((released_items || []).length);
	let has_deducted_stock = (stock_deductions || []).some(d => d.status === 'Deducted');
	// A recorded payment no longer hard-blocks cancel — clicking Cancel routes through a
	// refund step first (see cancel-job-card handler). Only invoice/release/stock block here.
	let can_cancel_job_card = job_card.status !== 'Cancelled'
		&& !has_submitted_invoice
		&& !has_released_items
		&& !has_deducted_stock;

	// Matches the item filter in open_jc_operations_modal — hide the button entirely
	// when there's nothing for it to configure, instead of opening it just to msgprint.
	let has_jc_operations_items = !is_cancelled && ((quotation || {}).items || []).some(item =>
		(item.custom_product_category === 'Glass' &&
			(item.custom_glass_sale_mode === 'Resized' || item.custom_glass_type === 'Laminated')) ||
		// Every Sheet row: log the sheet cut or Skip (sold whole).
		(item.custom_product_category === 'Glass' && item.custom_glass_sale_mode === 'Sheet' && item.custom_glass_type !== 'Laminated')
	);

	// The export mirrors the PDF's Glass Cut Size table (every non-Sheet glass line —
	// api._build_job_card_layout_rows), so without any such line there is nothing to export.
	let has_layout_items = ((quotation || {}).items || []).some(item =>
		!item.custom_auto_generated &&
		item.custom_product_category === 'Glass' &&
		item.custom_glass_sale_mode !== 'Sheet'
	);
	let status_color = {
		'Draft': 'orange',
		'In Progress': 'blue',
		'Completed': 'green',
		'Cancelled': 'red'
	}[job_card.status] || 'grey';

	return `
	<style>
		.jc-detail-page { max-width: 1320px; margin: 0 auto; padding: 24px 16px; }
		.jc-detail-header { display:flex; justify-content:space-between; gap:18px; align-items:flex-start; margin-bottom:24px; }
		.jc-detail-title h2 { margin:0 0 8px; font-size:20px; line-height:1.25; font-weight:700; color:var(--heading-color); }
		.jc-detail-title p { margin:0; color:var(--text-muted); font-size:14px; }
		.jc-detail-actions { display:flex; gap:8px; flex-wrap:nowrap; justify-content:flex-end; overflow-x:auto; padding-bottom:2px; }
		.jc-detail-actions .btn { flex:0 0 auto; white-space:nowrap; }
		.jc-detail-actions .jc-download-btn { display:inline-flex; align-items:center; justify-content:center; gap:6px; }
		.jc-detail-grid { display:grid; grid-template-columns: minmax(0, 1.15fr) minmax(300px, 0.85fr); gap:18px; }
		.jc-detail-card { background:var(--fg-color); border:1px solid var(--border-color); border-radius:8px; box-shadow:var(--shadow-xs); overflow:hidden; }
		.jc-detail-card h4 { margin:0; padding:14px 18px; font-size:14px; font-weight:700; color:var(--heading-color); border-bottom:1px solid var(--border-color); background:var(--subtle-fg); }
		.jc-detail-card-body { padding:18px; }
		.jc-detail-fields { display:grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap:16px; }
		.jc-detail-field span { display:block; font-size:12px; color:var(--text-muted); margin-bottom:5px; text-transform:uppercase; letter-spacing:.4px; }
		.jc-detail-field strong { display:block; font-size:14px; color:var(--text-color); overflow-wrap:anywhere; }
		.jc-detail-payments { display:grid; gap:12px; }
		.jc-payment-row { display:flex; justify-content:space-between; gap:14px; padding:12px 0; border-bottom:1px solid var(--border-color); }
		.jc-payment-row:last-child { border-bottom:0; }
		.jc-payment-row span { color:var(--text-muted); }
		.jc-payment-row strong { font-size:16px; color:var(--text-color); }
		.jc-status-pill { display:inline-flex; align-items:center; gap:6px; padding:5px 10px; border-radius:999px; font-size:12px; font-weight:700; background:var(--subtle-fg); color:var(--text-color); }
		.jc-status-dot { width:8px; height:8px; border-radius:50%; background:${status_color}; display:inline-block; }
		.jc-history-card { margin-top:18px; }
		.jc-history-tabs { display:flex; gap:8px; padding:0 18px; border-bottom:1px solid var(--border-color); background:var(--subtle-fg); }
		.jc-history-tab { padding:14px 6px; cursor:pointer; user-select:none; font-size:13px; font-weight:600; color:var(--text-muted); border-bottom:2px solid transparent; }
		.jc-history-tab.active { color:var(--heading-color); border-bottom-color:var(--text-color); }
		.jc-history-panel { display:none; padding:0; }
		.jc-history-panel.active { display:block; }
		.jc-history-table-wrap { overflow-x:auto; }
		.jc-history-deduction-group { margin-bottom:20px; }
		.jc-history-deduction-group:last-child { margin-bottom:0; }
		.jc-history-deductions-scroll { max-height: 420px; overflow-y: auto; padding-bottom:4px; }
		.jc-history-table { width:100%; min-width:760px; border-collapse:collapse; }
		.jc-history-panel-deductions .jc-history-table { width: max-content; min-width: 100%; }
		.jc-history-table th { padding:12px 18px; font-size:12px; font-weight:700; color:var(--text-muted); text-transform:uppercase; letter-spacing:.4px; background:var(--subtle-fg); border-bottom:1px solid var(--border-color); text-align:left; }
		.jc-history-panel-deductions .jc-history-table th,
		.jc-history-panel-deductions .jc-history-table td { white-space: nowrap; }
		.jc-history-table td { padding:14px 18px; font-size:14px; color:var(--text-color); border-bottom:1px solid var(--border-color); vertical-align:top; }
		.jc-history-table tbody tr:last-child td { border-bottom:0; }
		@media (max-width: 800px) {
			.jc-detail-header { display:block; }
			.jc-detail-actions { justify-content:flex-start; margin-top:16px; }
			.jc-detail-grid { grid-template-columns: 1fr; }
			.jc-detail-fields { grid-template-columns: 1fr; }
		}
	</style>

	<div class="jc-detail-page">
		<div class="jc-detail-header">
			<div class="jc-detail-title">
				<h2>${frappe.utils.escape_html(job_card.name || '')}</h2>
			</div>
			<div class="jc-detail-actions">
				<button class="btn btn-primary jc-download-btn" data-action="download-job-card-pdf" title="Download Job Card PDF">${frappe.utils.icon('download', 'sm')}<span>Download</span></button>
				${has_layout_items ? `<button class="btn btn-default jc-download-btn" data-action="export-job-card-layout" title="Export the Glass Cut Size table as xlsx, same as the Job Card download">${frappe.utils.icon('download', 'sm')}<span>Export Layout</span></button>` : ''}
				${can_create_partial_invoice ? '<button class="btn btn-default" data-action="create-partial-invoice">Partial Invoice</button>' : ''}
				${primary_invoice_action}
				<select class="form-control" data-action="view-menu" style="width:auto; min-width:170px; flex:0 0 auto;">
					<option value="">View</option>
					${job_card.quotation ? '<option value="open-quotation">Open Quotation</option>' : ''}
					${has_sales_invoice ? '<option value="go-to-sales-invoice">Go to Sales Invoice</option>' : ''}
					${job_card.customer ? '<option value="open-customer">Open Customer</option>' : ''}
				</select>
				${has_jc_operations_items ? '<button class="btn btn-default" data-action="jc-operations">JC Operations</button>' : ''}
				${can_edit_job_card ? '<button class="btn btn-primary" data-action="edit-job-card">Edit Job Card</button>' : ''}
				${can_cancel_job_card ? '<button class="btn btn-danger" data-action="cancel-job-card">Cancel Job Card</button>' : ''}
			</div>
		</div>

		${amendment_pending ? `
			<div style="margin-bottom:18px; padding:12px 16px; border-radius:8px; background:#fff7e6; border:1px solid #ffe1a8; color:#8a5a00; font-size:13px;">
				<strong>Amendment in progress.</strong>
				${flags.quotation_amendment_pending ? 'A Quotation amendment is pending — submit or discard the amended Quotation in the Quotation Manager. ' : ''}
				${flags.invoice_amendment_pending ? `A cancelled Sales Invoice${(flags.invoices_awaiting_amendment || []).length ? ' (' + frappe.utils.escape_html(flags.invoices_awaiting_amendment.join(', ')) + ')' : ''} is awaiting its amendment. If the goods were delivered, amend and submit it in the Sales Invoice Manager; if the release was a mistake and nothing left the yard, use Undo Release there instead. ` : ''}
				Payments, invoices and releases are paused until it is resolved.
			</div>
		` : ''}

		${glass_ops_pending ? `
			<div style="margin-bottom:18px; padding:12px 16px; border-radius:8px; background:#fff3cd; border:1px solid #ffeeba; color:#856404; font-size:13px; display:flex; gap:16px; align-items:center;">
				<div style="flex:1;">
					<strong>Glass Sheet Consumption Pending</strong><br>
					${pending_cut_count ? 'Cut-size and laminated glass can\'t be released until the sheets they consumed are recorded via <b>JC Operations</b>. ' : ''}
					${pending_sheet_count ? `Glass sold in sheets (${pending_sheet_count} ${pending_sheet_count === 1 ? 'row' : 'rows'}) needs the sheet cut logged in <b>JC Operations</b>, or <b>Skip all sheets</b> if ${pending_sheet_count === 1 ? 'it goes' : 'they go'} out whole from stock. ` : ''}
					Other items can still be released through <b>Partial Invoice</b>.
				</div>
				${pending_sheet_count ? `<button class="btn btn-default btn-sm" data-action="skip-all-sheets" style="white-space:nowrap;">Skip all sheets</button>` : ''}
			</div>
		` : ''}

		<div class="jc-detail-grid">
			<div class="jc-detail-card">
				<h4>Customer Details</h4>
				<div class="jc-detail-card-body">
					<div class="jc-detail-fields">
						${render_job_card_detail_field('Customer', job_card.customer_name || job_card.customer)}
						${render_job_card_detail_field('Payment Mode', job_card.payment_mode)}
						${render_job_card_detail_field('Payment Option', job_card.payment_option)}
						<div class="jc-detail-field">
							<span>Account Term</span>
							<strong>${frappe.utils.escape_html(job_card.account_term || '-')}${job_card.term_override_reason ? ` <span style="font-weight:400;color:var(--text-muted);">(changed for this job: ${frappe.utils.escape_html(job_card.term_override_reason)})</span>` : ''}${job_card.payment_mode === 'Invoice Customer' && frappe.user.has_role(['Accounts Manager', 'System Manager']) ? ' <a href="#" data-action="override-job-term" style="font-weight:400;">Change for this job</a>' : ''}</strong>
						</div>
						${render_job_card_detail_field('PIN', job_card.customer_pin)}
						${render_job_card_detail_field('Phone Number', job_card.phone_number)}
						${render_job_card_detail_field('Quotation', job_card.quotation)}
						${render_job_card_detail_field('Quotation Status', quotation ? quotation.status : '')}
					</div>
				</div>
			</div>

			<div class="jc-detail-card">
				<h4>Payment Summary</h4>
				<div class="jc-detail-card-body">
					<div class="jc-detail-payments">
						<div class="jc-payment-row"><span>Quotation Amount</span><strong>${format_currency(job_card.quotation_amount || 0, currency)}</strong></div>
						<div class="jc-payment-row"><span>Amount Paid</span><strong>${format_currency(job_card.payment_amount || 0, currency)}</strong></div>
						<div class="jc-payment-row"><span>Balance</span><strong>${format_currency(balance, currency)}</strong></div>
					</div>
				</div>
			</div>

			<div class="jc-detail-card">
				<h4>Job Status</h4>
				<div class="jc-detail-card-body">
					<span class="jc-status-pill"><span class="jc-status-dot"></span>${frappe.utils.escape_html(job_card.status || 'Draft')}</span>
				</div>
			</div>

			<div class="jc-detail-card">
				<h4>Record Info</h4>
				<div class="jc-detail-card-body">
					<div class="jc-detail-fields">
						${render_job_card_detail_field('Created', frappe.datetime.str_to_user(job_card.creation || ''))}
						${render_job_card_detail_field('Last Updated', frappe.datetime.str_to_user(job_card.modified || ''))}
					</div>
				</div>
			</div>
		</div>

		${render_job_card_history_section(history, released_items, currency, job_card, stock_deductions)}
	</div>
	`;
}

function render_job_card_detail_field(label, value) {
	return `
		<div class="jc-detail-field">
			<span>${frappe.utils.escape_html(label || '')}</span>
			<strong>${frappe.utils.escape_html(value || '-')}</strong>
		</div>
	`;
}

// Only an authorised collector may take goods for a customer that has any (credit_control.py):
// pick who is collecting; the yard checks their ID against the one shown. Resolves to the chosen
// collector, null when the customer has none to choose from, or false when cancelled.
async function jc_choose_collector(job_card) {
	let r = await frappe.call({
		method: 'crystal_alluminium_works.credit_control.get_authorised_collectors',
		args: { customer: job_card.customer },
	});
	let collectors = r.message || [];
	if (!collectors.length) return null;

	return new Promise(resolve => {
		let labels = {};
		collectors.forEach(c => {
			labels[`${c.full_name} — ID ${c.custom_id_number || '?'}`] = c.name;
		});
		let chosen = false;
		let dialog = new frappe.ui.Dialog({
			title: 'Who is collecting?',
			fields: [
				{
					fieldtype: 'HTML',
					options: '<p class="text-muted">Only these authorised collectors may collect goods for this customer. Check their ID before release.</p>'
				},
				{ fieldtype: 'Select', fieldname: 'collector', label: 'Authorised Collector', options: Object.keys(labels).join('\n'), reqd: 1 }
			],
			primary_action_label: 'Release',
			primary_action(values) {
				chosen = { contact: labels[values.collector] };
				dialog.hide();
			}
		});
		dialog.onhide = () => {
			resolve(chosen);
			dialog.$wrapper.remove();
		};
		dialog.show();
	});
}

async function open_override_job_term_dialog(page, job_card) {
	let r = await frappe.call({ method: 'crystal_alluminium_works.credit_control.get_account_options' });
	let options = r.message || {};
	let dialog = new frappe.ui.Dialog({
		title: 'Change Term for This Job',
		fields: [
			{
				fieldtype: 'HTML',
				options: '<p class="text-muted">Only this job card changes; the customer keeps their own term. The reason is kept on the account history.</p>'
			},
			...CAWTerms.fields('term', options.terms, job_card.account_term, {}),
			{ fieldtype: 'Small Text', fieldname: 'reason', label: 'Reason', reqd: 1 }
		],
		primary_action_label: 'Save',
		primary_action(values) {
			let term = CAWTerms.resolve(values, 'term');
			if (term === null) return;
			frappe.call({
				method: 'crystal_alluminium_works.credit_control.override_job_term',
				args: { job_card: job_card.name, term: term, reason: values.reason },
				freeze: true,
				callback: () => {
					dialog.hide();
					load_single_job_card_detail(page, job_card.name);
				}
			});
		}
	});
	dialog.show();
}
