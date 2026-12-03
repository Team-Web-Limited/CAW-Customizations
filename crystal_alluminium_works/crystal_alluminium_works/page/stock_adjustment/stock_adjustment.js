const STOCK_CATEGORIES = ['Aluminium', 'Glass', 'Fittings', 'Ceiling', 'Rubber', 'Silicone'];

frappe.pages['stock_adjustment'].on_page_load = function(wrapper) {
	let page = frappe.ui.make_app_page({
		parent: wrapper,
		title: 'Stock Adjustment',
		single_column: true
	});

	page.se_options = { warehouses: [], sheet_sizes: [], default_warehouse: 'Stores - CA' };
	page.se_sheet_map = {};
	page.adjustment_items = [];   // the rows on screen (one page)
	page.item_cache = {};         // every item seen for the current filters, edits included
	page.context = null;          // "warehouse|group|date|time" the cache belongs to
	page.page_start = 0;
	page.page_length = 50;
	page.total = 0;
	page.load_seq = 0;

	page.set_secondary_action('Back to Dashboard', function() {
		frappe.set_route('crystal-aluminium-wo');
	});

	$(page.body).html(get_stock_adjustment_html());
	bind_events(page);
	load_options(page);
};

function load_options(page) {
	frappe.call({
		method: 'crystal_alluminium_works.api.get_stock_entry_options',
		freeze: true,
		freeze_message: 'Loading...',
		callback: function(r) {
			let opt = r.message || {};
			page.se_options = opt;
			page.se_sheet_map = {};
			(opt.sheet_sizes || []).forEach(s => { page.se_sheet_map[s.size] = flt(s.sft); });

			let $wh = $(page.body).find('.sa-warehouse');
			$wh.empty();
			(opt.warehouses || []).forEach(w => {
				$wh.append(`<option value="${frappe.utils.escape_html(w)}">${frappe.utils.escape_html(w)}</option>`);
			});
			if (opt.default_warehouse) {
				$wh.val(opt.default_warehouse);
			} else {
				$wh.val('Stores - CA');
			}
			
			let $ig = $(page.body).find('.sa-item-group');
			$ig.empty().append('<option value="">Select Item Group...</option>');
			STOCK_CATEGORIES.forEach(c => {
				$ig.append(`<option value="${frappe.utils.escape_html(c)}">${frappe.utils.escape_html(c)}</option>`);
			});
		}
	});
}

// Toughened Glass is cut to order rather than sold from a fixed sheet catalog, so
// it's adjusted by plain qty like any non-glass item — only other Glass rows go
// through the Sheet Sizes modal.
function is_sheet_tracked_glass(page, item) {
	let item_group = $(page.body).find('.sa-item-group').val();
	return item_group === 'Glass' && item.custom_glass_type !== 'Toughened';
}

function bind_events(page) {
	// The table follows the three filters: no Load button. Changing one discards counts typed
	// against the old balances, so ask first if there are any.
	$(page.body).on('change', '.sa-warehouse, .sa-item-group, .sa-posting-date, .sa-posting-time', function() {
		let $el = $(this);
		let today = frappe.datetime.get_today();
		if ($el.hasClass('sa-posting-date') && !$el.val()) $el.val(today);
		let f = current_filters(page);
		if (is_future_moment(f.posting_date, f.posting_time)) {
			frappe.msgprint('Posting Date and Time cannot be in the future.');
			restore_filters(page);
			return;
		}
		if (has_unsaved_edits(page)) {
			frappe.confirm(
				'You have counts that are not submitted. Changing the filters discards them. Continue?',
				() => load_items(page, 0),
				() => restore_filters(page)
			);
		} else {
			load_items(page, 0);
		}
	});

	// Search narrows the list but keeps counts already typed, so it is not a filter change.
	let search_timer;
	$(page.body).on('input', '.sa-search', function() {
		clearTimeout(search_timer);
		search_timer = setTimeout(() => load_items(page, 0, true), 300);
	});

	$(page.body).on('click', '.sa-prev-btn', function() {
		load_items(page, Math.max(page.page_start - page.page_length, 0), true);
	});
	$(page.body).on('click', '.sa-next-btn', function() {
		load_items(page, page.page_start + page.page_length, true);
	});
	$(page.body).on('change', '.sa-page-length', function() {
		page.page_length = cint($(this).val()) || 50;
		load_items(page, 0, true);
	});

	$(page.body).on('click', '.sa-download-btn', function() {
		let [warehouse, item_group, posting_date, posting_time] = (page.context || '|||').split('|');
		let params = new URLSearchParams({
			search: $(page.body).find('.sa-search').val() || '',
			item_group: item_group,
			warehouse: warehouse,
			posting_date: posting_date,
			posting_time: posting_time
		});
		window.open('/api/method/crystal_alluminium_works.crystal_alluminium_works.page.stock_adjustment.stock_adjustment.download_adjustment_sheet?' + params.toString());
	});

	$(page.body).on('click', '.sa-submit-btn', function() {
		submit_reconciliation(page);
	});
	
	// Non-glass rows (and Toughened Glass rows, which aren't sold as fixed sheets):
	// New Qty is typed directly.
	$(page.body).on('change keyup', '.sa-input-new-qty', function() {
		let $row = $(this).closest('tr');
		let idx = $row.data('idx');
		let item = page.adjustment_items[idx];
		if (is_sheet_tracked_glass(page, item)) return; // Derives New Qty from the Sheet Sizes modal instead.

		let val = $(this).val();
		item.new_qty = val !== '' ? flt(val) : null;
		update_qty_diff_display($row, item);
	});

	// Glass rows: New Qty is derived from per-size sheet counts entered in the modal.
	$(page.body).on('click', '.sa-sheet-sizes-btn', function() {
		let $row = $(this).closest('tr');
		let idx = $row.data('idx');
		open_sheet_sizes_modal(page, $row, idx);
	});
}

function update_qty_diff_display($row, item) {
	if (item.new_qty !== null && item.new_qty !== undefined) {
		let diff = flt(item.new_qty - item.current_qty);
		$row.find('.sa-qty-diff').text(flt(diff, 4));
		if (diff > 0) $row.find('.sa-qty-diff').css('color', 'green');
		else if (diff < 0) $row.find('.sa-qty-diff').css('color', 'red');
		else $row.find('.sa-qty-diff').css('color', 'inherit');
	} else {
		$row.find('.sa-qty-diff').text('').css('color', 'inherit');
	}
}

// 1 x 1 is the offcut size: offcuts are only moved by Job Card operations, so the
// Stock Adjustment modal never offers or shows it. Untouched sizes keep their
// balance (New Qty is netted only over edited sizes), so 1 x 1 stock is unaffected.
function is_offcut_size(size) {
	return String(size || '').replace(/\s+/g, '').toLowerCase() === '1x1';
}

// The button shows only the first sheet size — either the first one the user edited,
// or (before any edit) the first size the item currently holds stock in.
function get_primary_sheet_size(item) {
	let edited_sizes = Object.keys(item.sheet_edits || {}).filter(s => !is_offcut_size(s));
	if (edited_sizes.length) return edited_sizes[0];
	let existing_sizes = Object.keys(item.sheet_balance || {}).filter(s => !is_offcut_size(s));
	if (existing_sizes.length) return existing_sizes[0];
	return '';
}

function build_sheet_option_html(page, selected_size) {
	let opts = '<option value=""></option>';
	(page.se_options.sheet_sizes || []).forEach(s => {
		if (is_offcut_size(s.size)) return;
		let selected = s.size === selected_size ? 'selected' : '';
		opts += `<option value="${frappe.utils.escape_html(s.size)}" ${selected}>${frappe.utils.escape_html(s.size)}</option>`;
	});
	return opts;
}

function open_sheet_sizes_modal(page, $row, idx) {
	let item = page.adjustment_items[idx];
	item.sheet_balance = item.sheet_balance || {};
	item.sheet_edits = item.sheet_edits || {};

	// Prior edits (if the modal is reopened) take precedence over the stock sizes,
	// so in-progress input isn't lost.
	let sizes = Object.keys(item.sheet_edits).length
		? Object.keys(item.sheet_edits)
		: Object.keys(item.sheet_balance);
	sizes = sizes.filter(s => !is_offcut_size(s));

	let initial_rows = sizes.map(size => ({
		size: size,
		new_sheets: item.sheet_edits[size] !== undefined ? item.sheet_edits[size] : flt(item.sheet_balance[size] || 0)
	}));
	if (!initial_rows.length) initial_rows.push({ size: '', new_sheets: '' });

	let build_row_html = (row) => `
		<tr class="sa-sheet-modal-row">
			<td>
				<div style="display:flex;align-items:center;gap:8px;">
					<select class="form-control sa-modal-sheet-size" style="flex:1;">${build_sheet_option_html(page, row.size)}</select>
					<button type="button" class="btn btn-xs btn-danger sa-modal-remove-row">✕</button>
				</div>
				<div class="sa-modal-current-hint" style="font-size:11px;color:var(--text-muted);margin-top:4px;">Current: ${flt(item.sheet_balance[row.size] || 0, 2)}</div>
			</td>
			<td><input type="number" class="form-control sa-modal-new-sheets" min="0" step="any" value="${row.new_sheets === '' || row.new_sheets === null || row.new_sheets === undefined ? '' : row.new_sheets}"></td>
		</tr>
	`;

	let d = new frappe.ui.Dialog({
		title: `Sheet Sizes — ${item.item_code}`,
		fields: [{ fieldtype: 'HTML', fieldname: 'grid' }],
		primary_action_label: 'Save',
		primary_action: function() {
			let sheet_edits = {};
			d.$wrapper.find('.sa-sheet-modal-row').each(function() {
				let size = $(this).find('.sa-modal-sheet-size').val();
				let val = $(this).find('.sa-modal-new-sheets').val();
				if (size && val !== '') {
					sheet_edits[size] = flt(val);
				}
			});

			item.sheet_edits = sheet_edits;
			apply_glass_row_update(page, $row, item);
			d.hide();
		}
	});

	d.fields_dict.grid.$wrapper.html(`
		<table class="table table-bordered sa-sheet-modal-table">
			<thead><tr><th>Sheet Size</th><th style="width:140px;">New Sheets</th></tr></thead>
			<tbody>${initial_rows.map(build_row_html).join('')}</tbody>
		</table>
		<button type="button" class="btn btn-xs btn-default sa-modal-add-row" style="margin-top:8px;">+ Add Sheet Size</button>
	`);

	d.$wrapper.on('change', '.sa-modal-sheet-size', function() {
		let $select = $(this);
		let size = $select.val();
		let current = flt(item.sheet_balance[size] || 0);
		$select.closest('td').find('.sa-modal-current-hint').text(`Current: ${flt(current, 2)}`);
		let $qty = $select.closest('tr').find('.sa-modal-new-sheets');
		if ($qty.val() === '') $qty.val(current);
	});

	d.$wrapper.on('click', '.sa-modal-add-row', function() {
		d.$wrapper.find('.sa-sheet-modal-table tbody').append(build_row_html({ size: '', new_sheets: '' }));
	});

	d.$wrapper.on('click', '.sa-modal-remove-row', function() {
		let $rows = d.$wrapper.find('.sa-sheet-modal-row');
		if ($rows.length <= 1) {
			// Always leave one row so the user can still pick a size.
			$(this).closest('tr').find('.sa-modal-sheet-size').val('');
			$(this).closest('tr').find('.sa-modal-new-sheets').val('');
			$(this).closest('tr').find('.sa-modal-current-hint').text('Current: 0');
			return;
		}
		$(this).closest('tr').remove();
	});

	d.show();
}

// Recomputes New Qty for a glass item from item.sheet_edits (net across every
// size touched) and refreshes the row's summary cells + the sheet-size button.
function apply_glass_row_update(page, $row, item) {
	let sizes = Object.keys(item.sheet_edits || {});

	let total_current_sheets = 0;
	Object.keys(item.sheet_balance || {}).forEach(size => {
		total_current_sheets += flt(item.sheet_balance[size]);
	});
	$row.find('.sa-current-sheets').text(flt(total_current_sheets, 2));

	if (!sizes.length) {
		item.new_qty = null;
		$row.find('.sa-sheet-diff').text('').css('color', 'inherit');
	} else {
		let total_diff_qty = 0;
		let total_diff_sheets = 0;
		sizes.forEach(size => {
			let sft = flt(page.se_sheet_map[size] || 0);
			let current = flt((item.sheet_balance && item.sheet_balance[size]) || 0);
			let new_sheets = flt(item.sheet_edits[size]);
			let diff = new_sheets - current;
			total_diff_sheets += diff;
			total_diff_qty += diff * sft;
		});
		item.new_qty = flt(flt(item.current_qty) + total_diff_qty);

		let $diff = $row.find('.sa-sheet-diff');
		$diff.text(flt(total_diff_sheets, 2));
		if (total_diff_sheets > 0) $diff.css('color', 'green');
		else if (total_diff_sheets < 0) $diff.css('color', 'red');
		else $diff.css('color', 'inherit');
	}

	$row.find('.sa-sheet-sizes-btn').text(get_primary_sheet_size(item) || 'Select Sizes');
	$row.find('.sa-input-new-qty').val(item.new_qty !== null && item.new_qty !== undefined ? flt(item.new_qty, 4) : '');
	update_qty_diff_display($row, item);
}

function current_filters(page) {
	return {
		item_group: $(page.body).find('.sa-item-group').val(),
		warehouse: $(page.body).find('.sa-warehouse').val(),
		posting_date: $(page.body).find('.sa-posting-date').val() || frappe.datetime.get_today(),
		posting_time: $(page.body).find('.sa-posting-time').val() || '',
		search: ($(page.body).find('.sa-search').val() || '').trim()
	};
}

// A time is only meaningful with a date; blank time means "now" for today and end of day for a
// past date, which the server works out.
function is_future_moment(date, time) {
	if (date > frappe.datetime.get_today()) return true;
	return !!time && date === frappe.datetime.get_today() && time > frappe.datetime.now_time();
}

function describe_moment(date, time) {
	let d = frappe.datetime.str_to_user(date);
	if (time) return `${d} ${time}`;
	return date < frappe.datetime.get_today() ? `the end of ${d}` : d;
}

function has_unsaved_edits(page) {
	return Object.values(page.item_cache).some(item =>
		(item.new_qty !== null && item.new_qty !== undefined) || Object.keys(item.sheet_edits || {}).length
	);
}

// Put the dropdowns back to what the table on screen was loaded with (the user said "no").
function restore_filters(page) {
	if (!page.context) return;
	let [warehouse, item_group, posting_date, posting_time] = page.context.split('|');
	$(page.body).find('.sa-warehouse').val(warehouse);
	$(page.body).find('.sa-item-group').val(item_group);
	$(page.body).find('.sa-posting-date').val(posting_date);
	$(page.body).find('.sa-posting-time').val(posting_time);
}

// One page at a time. `keep_edits` is true for Previous/Next/page size, where the filters are
// unchanged and counts typed on other pages must survive; a filter change starts clean.
function load_items(page, start, keep_edits) {
	let f = current_filters(page);
	if (!f.item_group || !f.warehouse) {
		page.context = null;
		page.item_cache = {};
		page.adjustment_items = [];
		render_empty(page, 'Select Warehouse and Item Group to load items.');
		return;
	}

	let context = [f.warehouse, f.item_group, f.posting_date, f.posting_time].join('|');
	if (!keep_edits || context !== page.context) {
		page.item_cache = {};
		start = 0;
	}

	// A slow answer to an earlier choice must not overwrite a later one.
	let seq = ++page.load_seq;
	frappe.call({
		method: 'crystal_alluminium_works.crystal_alluminium_works.page.stock_adjustment.stock_adjustment.get_items_for_adjustment',
		args: {
			item_group: f.item_group,
			warehouse: f.warehouse,
			posting_date: f.posting_date,
			posting_time: f.posting_time,
			search: f.search,
			start: start,
			page_length: page.page_length
		},
		freeze: true,
		freeze_message: 'Loading items...',
		callback: function(r) {
			if (seq !== page.load_seq) return;
			let data = r.message || { items: [], total: 0 };
			page.context = context;
			page.page_start = start;
			page.total = data.total;
			// Items already counted on an earlier visit to this page keep their edits.
			page.adjustment_items = (data.items || []).map(item => {
				if (!page.item_cache[item.item_code]) page.item_cache[item.item_code] = item;
				return page.item_cache[item.item_code];
			});
			$(page.body).find('.sa-download-btn').prop('disabled', !data.total);
			render_grid(page, f.item_group, f.posting_date, f.posting_time);
		}
	});
}

function render_empty(page, message) {
	$(page.body).find('.sa-rows-body').html(
		`<tr><td colspan="6" style="text-align:center;padding:24px;color:var(--text-muted);">${frappe.utils.escape_html(message)}</td></tr>`
	);
	$(page.body).find('.sa-pager').hide();
	$(page.body).find('.sa-asof-note').hide();
	$(page.body).find('.sa-submit-btn').prop('disabled', true);
	$(page.body).find('.sa-download-btn').prop('disabled', true);
}

function render_pager(page) {
	let from = page.total ? page.page_start + 1 : 0;
	let to = Math.min(page.page_start + page.page_length, page.total);
	let $pager = $(page.body).find('.sa-pager');
	$pager.find('.sa-pager-info').text(`${from}–${to} of ${page.total}`);
	$pager.find('.sa-prev-btn').prop('disabled', page.page_start <= 0);
	$pager.find('.sa-next-btn').prop('disabled', to >= page.total);
	$pager.find('.sa-page-length').val(String(page.page_length));
	$pager.css('display', page.total > 0 ? 'flex' : 'none');
}

function render_grid(page, item_group, posting_date, posting_time) {
	let $body = $(page.body).find('.sa-rows-body');
	$body.empty();
	
	let is_glass = item_group === 'Glass';
	// Back-dated, or today at an earlier time than now.
	let is_past = !!posting_date && (posting_date < frappe.datetime.get_today() || !!posting_time);
	let as_of_label = is_past ? `Qty on ${describe_moment(posting_date, posting_time)}` : 'Current Qty';
	$(page.body).find('.sa-asof-note')
		.toggle(!!is_past)
		.text(is_past
			? `Showing stock as at ${describe_moment(posting_date, posting_time)}. The adjustment is posted at that moment, and movements after it stay as they are, so later balances shift by the difference.`
			: '');

	let thead_html = `
		<tr>
			<th style="text-align:left;">Item</th>
			<th style="text-align:left; width:100%;">Description</th>
			<th style="text-align:right; white-space:nowrap;">${as_of_label}</th>
			${is_glass ? `
			<th style="text-align:right; white-space:nowrap;" class="sa-col-glass">Current Sheets</th>
			<th style="text-align:left; white-space:nowrap;" class="sa-col-glass">Sheet Sizes</th>
			<th style="text-align:right; white-space:nowrap;" class="sa-col-glass">Sheet Diff</th>
			` : ''}
			<th style="text-align:right; white-space:nowrap;">New Qty</th>
			<th style="text-align:right; white-space:nowrap;">Qty Difference</th>
			<th style="text-align:left; white-space:nowrap;">U/M</th>
		</tr>
	`;
	$(page.body).find('.sa-table thead').html(thead_html);
	
	if (!page.adjustment_items.length) {
		let cols = is_glass ? 9 : 6;
		$body.html(`<tr><td colspan="${cols}" style="text-align:center;padding:24px;color:var(--text-muted);">${($(page.body).find('.sa-search').val() || '').trim() ? 'No items match your search.' : 'No active stock items found for this group.'}</td></tr>`);
		$(page.body).find('.sa-submit-btn').prop('disabled', true);
		render_pager(page);
		return;
	}
	
	$(page.body).find('.sa-submit-btn').prop('disabled', false);

	page.adjustment_items.forEach((item, idx) => {
		let current_qty_display = flt(item.current_qty, 4);
		let is_sheet_row = is_sheet_tracked_glass(page, item);

		let glass_cols = '';
		if (is_glass) {
			item.sheet_balance = item.sheet_balance || {};
			item.sheet_edits = item.sheet_edits || {};

			if (is_sheet_row) {
				let total_current_sheets = 0;
				Object.keys(item.sheet_balance).forEach(size => { total_current_sheets += flt(item.sheet_balance[size]); });
				let primary_size = get_primary_sheet_size(item);

				glass_cols = `
					<td style="padding:10px 14px; text-align:right; font-weight:bold; color:var(--text-muted);" class="sa-col-glass sa-current-sheets">${flt(total_current_sheets, 2)}</td>
					<td style="padding:8px 14px;" class="sa-col-glass"><button type="button" class="btn btn-xs btn-default sa-sheet-sizes-btn" style="min-width:110px;">${primary_size ? frappe.utils.escape_html(primary_size) : 'Select Sizes'}</button></td>
					<td style="padding:10px 14px; text-align:right; font-weight:bold;" class="sa-col-glass sa-sheet-diff"></td>
				`;
			} else {
				// Toughened Glass: not sold as fixed sheets, so these columns don't apply.
				glass_cols = `
					<td style="padding:10px 14px; text-align:right; color:var(--text-muted);" class="sa-col-glass">—</td>
					<td style="padding:8px 14px; color:var(--text-muted);" class="sa-col-glass">Not sheet-tracked</td>
					<td style="padding:10px 14px; text-align:right; color:var(--text-muted);" class="sa-col-glass">—</td>
				`;
			}
		}

		let new_qty_input = is_sheet_row ?
			`<input type="number" class="form-control sa-input-new-qty" style="width:100px;height:30px;padding:4px;text-align:right;background-color:var(--control-bg);display:inline-block;" disabled>` :
			`<input type="number" class="form-control sa-input-new-qty" style="width:100px;height:30px;padding:4px;text-align:right;display:inline-block;" min="0" step="any">`;

		$body.append(`
			<tr data-idx="${idx}">
				<td style="padding:10px 14px;">${frappe.utils.escape_html(item.item_code)}</td>
				<td style="padding:10px 14px; white-space: normal;">${frappe.utils.escape_html(item.description || '')}</td>
				<td style="padding:10px 14px; text-align:right;">${current_qty_display}</td>
				${glass_cols}
				<td style="padding:4px 8px; text-align:right;">${new_qty_input}</td>
				<td style="padding:10px 14px; text-align:right; font-weight:bold;" class="sa-qty-diff"></td>
				<td style="padding:10px 14px;">${frappe.utils.escape_html(item.stock_uom)}</td>
			</tr>
		`);

		// Back on a page already counted: show what was typed.
		let $row = $body.find('tr').last();
		if (is_sheet_row && Object.keys(item.sheet_edits || {}).length) {
			apply_glass_row_update(page, $row, item);
		} else if (!is_sheet_row && item.new_qty !== null && item.new_qty !== undefined) {
			$row.find('.sa-input-new-qty').val(item.new_qty);
			update_qty_diff_display($row, item);
		}
	});
	render_pager(page);
}

function submit_reconciliation(page) {
	let warehouse = $(page.body).find('.sa-warehouse').val();
	let item_group = $(page.body).find('.sa-item-group').val();
	let is_glass = item_group === 'Glass';
	let posting_date = $(page.body).find('.sa-posting-date').val() || frappe.datetime.get_today();
	let posting_time = $(page.body).find('.sa-posting-time').val() || '';
	// What was counted is tied to the filters the table was loaded with, not whatever the
	// dropdowns say now.
	if (page.context && page.context !== [warehouse, item_group, posting_date, posting_time].join('|')) {
		frappe.msgprint('The filters changed since the items were loaded. Reload before submitting.');
		return;
	}
	if (is_future_moment(posting_date, posting_time)) {
		frappe.msgprint('Posting Date and Time cannot be in the future.');
		return;
	}

	let modified_items = [];
	// Every page counted, not only the one on screen.
	Object.values(page.item_cache).forEach(item => {
		if (is_sheet_tracked_glass(page, item)) {
			// Sent as absolute per-size targets, not net qty: two sizes on the same
			// item can shift in opposite directions and cancel out in total SFT while
			// still being a real change the sheet-count ledger needs to know about.
			let sheet_targets = {};
			let changed = false;
			Object.keys(item.sheet_edits || {}).forEach(size => {
				let current = flt((item.sheet_balance && item.sheet_balance[size]) || 0);
				let target = flt(item.sheet_edits[size]);
				sheet_targets[size] = target;
				if (Math.abs(target - current) > 0.0001) changed = true;
			});
			if (changed) {
				modified_items.push({ item_code: item.item_code, sheet_targets: sheet_targets });
			}
		} else if (item.new_qty !== null && item.new_qty !== undefined && flt(item.new_qty) !== flt(item.current_qty)) {
			modified_items.push({ item_code: item.item_code, new_qty: item.new_qty });
		}
	});

	// A reconciliation sets the counted quantity, and ERPNext refuses a negative one. Name the item
	// instead of letting the server answer with an anonymous "Row #1".
	let negatives = modified_items.filter(m => m.new_qty !== undefined && flt(m.new_qty) < 0).map(m => m.item_code);
	if (negatives.length) {
		frappe.msgprint(`New Qty cannot be negative (${negatives.map(frappe.utils.escape_html).join(', ')}). A reconciliation sets the counted quantity, so enter what is physically there (0 or more). To remove more stock from an item already below zero, use a Material Issue instead.`);
		return;
	}

	if (!modified_items.length) {
		frappe.msgprint(is_glass ? 'No sheet counts were changed. Please update at least one size.' : 'No quantities were changed. Please update at least one item.');
		return;
	}

	frappe.confirm(`Submit Stock ${is_glass ? 'Adjustment' : 'Reconciliation'} for ${modified_items.length} item(s)${(posting_date !== frappe.datetime.get_today() || posting_time) ? ' dated ' + describe_moment(posting_date, posting_time) : ''}?`, function() {
		frappe.call({
			method: 'crystal_alluminium_works.crystal_alluminium_works.page.stock_adjustment.stock_adjustment.submit_stock_reconciliation',
			args: {
				payload: JSON.stringify({
					warehouse: warehouse,
					item_group: item_group,
					posting_date: posting_date,
					posting_time: posting_time,
					items: modified_items
				})
			},
			freeze: true,
			freeze_message: `Submitting ${is_glass ? 'adjustment' : 'reconciliation'}...`,
			callback: function(r) {
				if (!r.exc && r.message) {
					frappe.show_alert({ message: `Stock ${is_glass ? 'Entry' : 'Reconciliation'} created: ${r.message}`, indicator: 'green' });
					page.item_cache = {};
					load_items(page, page.page_start, true);
				}
			}
		});
	});
}

function get_stock_adjustment_html() {
	return `
	<style>
		.sa-container { max-width: calc(1400px + 1rem); margin: 0 auto; padding: 20px 16px; font-family: var(--font-stack); }
		.sa-table th, .sa-table td { white-space: nowrap; }
		.sa-card { background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 12px; padding: 20px; margin-bottom: 20px; }
		.sa-grid { display: flex; gap: 16px; align-items: flex-end; }
		.sa-field { flex: 1; max-width: 300px; }
		.sa-field label { display:block; font-size: 12px; font-weight: 600; color: var(--text-muted); margin-bottom: 6px; text-transform: uppercase; letter-spacing: 0.4px; }
		/* Fixed height, so the page does not jump as pages of different length load; the header
		   stays put while the rows scroll. */
		.sa-table-wrap { padding: 0; overflow: auto; height: calc(100vh - 360px); min-height: 320px; }
		.sa-table { width: 100%; border-collapse: collapse; }
		.sa-table thead th { position: sticky; top: 0; z-index: 1; }
		.sa-table thead th { padding: 10px 14px; font-size: 12px; font-weight: 600; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.5px; border-bottom: 1px solid var(--border-color); background: var(--subtle-fg); }
		.sa-table tbody tr:not(:last-child) td { border-bottom: 1px solid var(--border-color); }
		.sa-header { display:flex; justify-content: space-between; align-items: center; margin-bottom: 16px; }
	</style>
	<div class="sa-container">
		<div class="sa-card">
			<div class="sa-grid">
				<div class="sa-field">
					<label>Warehouse</label>
					<select class="form-control sa-warehouse"></select>
				</div>
				<div class="sa-field">
					<label>Item Group</label>
					<select class="form-control sa-item-group"></select>
				</div>
				<div class="sa-field">
					<label>Search</label>
					<input type="text" class="form-control sa-search" placeholder="Item or description" autocomplete="off">
				</div>
				<div class="sa-field">
					<label>Posting Date</label>
					<input type="date" class="form-control sa-posting-date" max="${frappe.datetime.get_today()}" value="${frappe.datetime.get_today()}">
				</div>
				<div class="sa-field" style="max-width:150px;">
					<label>Posting Time</label>
					<input type="time" step="1" class="form-control sa-posting-time" title="Leave blank for now (today) or end of day (a past date)">
				</div>
				<div>
					<button class="btn btn-primary sa-download-btn" disabled>Download</button>
				</div>
			</div>
			<div class="sa-asof-note text-muted" style="display:none;margin-top:12px;font-size:12px;"></div>
		</div>

		<div class="sa-card sa-table-wrap">
			<table class="sa-table">
				<thead>
					<tr>
						<th style="text-align:left;">Item</th>
						<th style="text-align:left;">Description</th>
						<th style="text-align:right;">Current Qty</th>
						<th style="text-align:right;">New Qty</th>
						<th style="text-align:right;">Qty Difference</th>
						<th style="text-align:left;">U/M</th>
					</tr>
				</thead>
				<tbody class="sa-rows-body">
					<tr><td colspan="6" style="text-align:center;padding:24px;color:var(--text-muted);">Select Warehouse and Item Group to load items.</td></tr>
				</tbody>
			</table>
		</div>

		<div style="display:flex;justify-content:space-between;align-items:center;">
			<div class="sa-pager" style="display:none;align-items:center;gap:8px;">
				<button class="btn btn-default btn-sm sa-prev-btn">Previous</button>
				<span class="sa-pager-info text-muted" style="font-size:12px;min-width:80px;text-align:center;"></span>
				<button class="btn btn-default btn-sm sa-next-btn">Next</button>
				<select class="form-control input-sm sa-page-length" style="width:auto;margin-left:8px;">
					<option value="20">20 / page</option>
					<option value="50" selected>50 / page</option>
					<option value="100">100 / page</option>
				</select>
			</div>
			<button class="btn btn-primary sa-submit-btn" disabled>Submit Reconciliation</button>
		</div>
	</div>
	`;
}