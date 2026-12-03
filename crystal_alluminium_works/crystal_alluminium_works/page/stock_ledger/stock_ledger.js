frappe.pages['stock-ledger'].on_page_load = function(wrapper) {
	var page = frappe.ui.make_app_page({
		parent: wrapper,
		title: 'Stock Ledger',
		single_column: true
	});
	wrapper.page = page;
};

frappe.pages['stock-ledger'].on_page_show = function(wrapper) {
	let page = wrapper.page;
	if (!page) page = $(wrapper).data('page');
	render_stock_ledger_page(page);
};

/* Render every Sales Invoice linked to a stock row. Glass deducted early at JC
   Operations maps to several invoices (partial + final releases); everything else
   maps to exactly one. Falls back to the singular field for older payloads. */
function sl_invoice_links(row) {
	let invoices = (row.sales_invoices && row.sales_invoices.length)
		? row.sales_invoices
		: (row.sales_invoice ? [row.sales_invoice] : []);
	if (!invoices.length) return '';
	let links = invoices.map(inv =>
		`<a href="/desk/sales-invoice-manager/${encodeURIComponent(inv)}" style="font-size:11px;color:var(--primary);font-weight:600;">${frappe.utils.escape_html(inv)}</a>`
	).join(', ');
	return `<div style="margin-top:2px;">${links}</div>`;
}

/* ── State ───────────────────────────────────────────────────── */
const SL_DEFAULT_WAREHOUSE = 'Stores - CA';
let SL_STATE = {
	category: '',   // Item Group
	item: '',       // Item Code
	warehouse: SL_DEFAULT_WAREHOUSE,
	from_date: '',
	to_date: '',
	search: '',     // text typed in the Item box, filters the balances list while no item is picked
	view: 'category' // 'category' | 'detail'
};

/* ── Main render ─────────────────────────────────────────────── */
function render_stock_ledger_page(page) {
	let $body = $(page.body);

	$body.html(`
	<style>
		/* ── Layout ─────────────────────────────────── */
		.sl-page { width:100%; max-width:1400px; margin:0 auto; padding:20px 16px; }
		.sl-card { background:var(--fg-color); border:1px solid var(--border-color); border-radius:8px; box-shadow:var(--shadow-xs); }

		/* ── Toolbar ────────────────────────────────── */
		.sl-toolbar { padding:14px 18px; border-bottom:1px solid var(--border-color); background:var(--subtle-fg); display:flex; gap:12px; align-items:end; flex-wrap:wrap; }
		.sl-toolbar-field { min-width:170px; }
		.sl-toolbar-field label { display:block; margin-bottom:5px; font-size:11px; font-weight:600; color:var(--text-muted); text-transform:uppercase; letter-spacing:.3px; }
		.sl-toolbar-field .frappe-control { margin:0 !important; }

		/* ── Date filters (hidden by default) ────── */
		.sl-date-filters { display:none; gap:12px; align-items:end; margin-left:12px; border-left:1px solid var(--border-color); padding-left:24px; }
		.sl-date-filters.visible { display:flex; }
		.sl-date-field { min-width:150px; }
		.sl-date-field label { display:block; margin-bottom:5px; font-size:11px; font-weight:600; color:var(--text-muted); text-transform:uppercase; }

		/* ── Summary ────────────────────────────────── */
		.sl-summary { padding:14px 18px; background:var(--subtle-fg); border-bottom:1px solid var(--border-color); display:none; gap:16px; flex-wrap:wrap; }
		.sl-summary.visible { display:flex; }
		.sl-summary-card { background:var(--fg-color); border:1px solid var(--border-color); border-radius:6px; padding:10px 14px; min-width:120px; }
		.sl-summary-label { font-size:10px; font-weight:700; color:var(--text-muted); text-transform:uppercase; margin-bottom:3px; letter-spacing:.3px; }
		.sl-summary-value { font-size:17px; font-weight:700; color:var(--text-color); }

		/* ── Table ──────────────────────────────────── */
		.sl-table-scroll { height:620px; overflow:auto; }
		.sl-table { width:100%; min-width:700px; border-collapse:separate; border-spacing:0; }
		.sl-table th { position:sticky; top:0; z-index:2; padding:10px 14px; font-size:11px; font-weight:700; color:var(--text-muted); text-align:left; border-bottom:1px solid var(--border-color); background:var(--subtle-fg); text-transform:uppercase; letter-spacing:.3px; white-space:nowrap; }
		.sl-table td { padding:10px 14px; font-size:13px; color:var(--text-color); border-bottom:1px solid var(--border-color); vertical-align:top; white-space:nowrap; }
		.sl-table tbody tr:last-child td { border-bottom:0; }
		.sl-table tbody tr:hover { background:var(--subtle-fg); }
		.sl-table tbody tr.sl-clickable { cursor:pointer; }
		.sl-muted { color:var(--text-muted); }

		/* ── Sheet badges (glass view) ──────────── */
		.sl-sheet-badge { display:inline-flex; align-items:center; padding:2px 6px; background:#e2e8f0; border-radius:4px; font-size:11px; font-weight:600; color:#475569; }
		.sl-sheet-badge.in { background:#dcfce7; color:#166534; }
		.sl-sheet-badge.out { background:#fee2e2; color:#991b1b; }
		.sl-sheet-scroll { display:flex; gap:4px; align-items:center; max-width:260px; overflow-x:auto; overflow-y:hidden; white-space:nowrap; padding-bottom:4px; scrollbar-width:thin; }
		.sl-sheet-scroll .sl-sheet-badge { flex:0 0 auto; }

		/* ── Stock indicator colors ─────────────── */
		.sl-qty-positive { color:#28a745 !important; font-weight:600; }
		.sl-qty-negative { color:#dc3545 !important; font-weight:600; }
		.sl-qty-zero { color:var(--text-muted) !important; }

		/* ── Responsive ─────────────────────────── */
		@media (max-width: 768px) {
			.sl-toolbar { flex-direction:column; }
			.sl-toolbar .btn-clear-filters { margin-left:0; }
			.sl-table-scroll { max-height:480px; }
		}
	</style>

	<div class="sl-page">
		<div class="sl-card" style="margin-bottom: 20px;">
			<!-- Toolbar: Category + Item + Clear -->
			<div class="sl-toolbar" style="border-bottom: none;">
				<div class="sl-toolbar-field" id="sl-filter-category"></div>
				<div class="sl-toolbar-field" id="sl-filter-item" style="min-width:240px;"></div>
				<div class="sl-toolbar-field" id="sl-filter-warehouse"></div>
				
				<!-- Date range (shown only in detail view) -->
				<div class="sl-date-filters">
					<div class="sl-date-field">
						<label>From Date</label>
						<input type="date" class="form-control form-control-sm" data-filter="from_date">
					</div>
					<div class="sl-date-field">
						<label>To Date</label>
						<input type="date" class="form-control form-control-sm" data-filter="to_date">
					</div>
					<button class="btn btn-primary btn-sm sl-btn-search">Search</button>
				</div>

				<div class="sl-toolbar-field" style="margin-left:auto; min-width:auto;">
					<label style="visibility:hidden;">Clear</label>
					<button class="btn btn-primary btn-sm sl-btn-download" disabled style="margin-right:6px;">
						<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px;"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg>
						Download
					</button>
					<button class="btn btn-primary btn-sm btn-clear-filters">
						<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px;"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
						Clear
					</button>
				</div>
			</div>
		</div>

		<!-- Summary cards -->
		<div class="sl-summary" style="margin-bottom: 20px; border: 1px solid var(--border-color); border-radius: 8px;"></div>

		<div class="sl-card">
			<!-- Data table -->
			<div class="sl-table-scroll">
				<div class="sl-table-container"></div>
			</div>
		</div>
	</div>
	`);

	/* ── Create filter controls ─────────────────────── */
	page.sl_category = frappe.ui.form.make_control({
		df: {
			fieldtype: 'Select',
			fieldname: 'product_category',
			label: 'Product Category',
			// The categories Manage Items has tabs for; its four glass tabs are all the Glass item group.
			options: '\nAluminium\nGlass\nFittings\nCeiling\nRubber\nSilicone',
			placeholder: 'All Categories'
		},
		parent: $body.find('#sl-filter-category'),
		render_input: true
	});

	page.sl_item = frappe.ui.form.make_control({
		df: {
			fieldtype: 'Link',
			options: 'Item',
			fieldname: 'item_code',
			label: 'Item',
			placeholder: 'Search item...',
			only_select: true,
			// Picking an item from the dropdown (or clearing the box) acts straight away. The
			// control's own change hook is used because choosing from the list does not reliably
			// fire a jQuery change event on the input.
			change: function() {
				sl_on_item_picked(page);
			},
			get_query: function() {
				let cat = page.sl_category.get_value();
				if (cat) {
					return { filters: { item_group: cat } };
				}
				return {};
			}
		},
		parent: $body.find('#sl-filter-item'),
		render_input: true
	});

	page.sl_warehouse = frappe.ui.form.make_control({
		df: {
			fieldtype: 'Link',
			options: 'Warehouse',
			fieldname: 'warehouse',
			label: 'Warehouse',
			placeholder: 'All Warehouses',
			only_select: true
		},
		parent: $body.find('#sl-filter-warehouse'),
		render_input: true
	});

	// Stores - CA by default; clearing the field shows all warehouses.
	page.sl_warehouse.set_value(SL_DEFAULT_WAREHOUSE);
	SL_STATE.warehouse = SL_DEFAULT_WAREHOUSE;

	/* ── Bind events ───────────────────────────────── */
	sl_bind_events(page, $body);

	/* ── Show default: all balances ────────────────── */
	sl_load_category_view(page);
}

/* ══════════════════════════════════════════════════════════════ */
/* ── EVENTS                                                  ── */
/* ══════════════════════════════════════════════════════════════ */
function sl_bind_events(page, $body) {
	$body.off('.slPage');

	// Category change → reload category view (or detail view if item selected)
	page.sl_category.$input && page.sl_category.$input.on('change.slPage', function() {
		let cat = page.sl_category.get_value();
		SL_STATE.category = cat;
		// Clear item when category changes
		// State first, so the Item box's own change hook finds nothing left to do.
		SL_STATE.item = '';
		SL_STATE.search = '';
		page.sl_item.set_value('');
		sl_load_category_view(page);
	});

	// Typing in the Item box narrows the balances list as you type (by code or name). Typing over an
	// item that is already open goes back to the list so the new text can filter it.
	page.sl_item.$input && page.sl_item.$input.on('input.slPage', function() {
		let text = ($(this).val() || '').trim();
		SL_STATE.search = text;
		if (SL_STATE.view === 'detail' && text !== SL_STATE.item) {
			SL_STATE.item = '';
			sl_load_category_view(page);
		} else if (SL_STATE.view === 'category') {
			// The search runs on the server so it also finds balances that are not loaded yet.
			clearTimeout(page._sl_search_timer);
			page._sl_search_timer = setTimeout(() => sl_load_category_view(page), 300);
		}
	});

	// Warehouse change
	page.sl_warehouse.$input && page.sl_warehouse.$input.on('change.slPage', function() {
		SL_STATE.warehouse = page.sl_warehouse.get_value();
		if (SL_STATE.item) {
			sl_load_detail_view(page);
		} else {
			sl_load_category_view(page);
		}
	});

	// Clear button
	$body.on('click.slPage', '.btn-clear-filters', function() {
		SL_STATE = { category: '', item: '', warehouse: SL_DEFAULT_WAREHOUSE, from_date: '', to_date: '', search: '', view: 'category' };
		page.sl_category.set_value('');
		page.sl_item.set_value('');
		page.sl_warehouse.set_value(SL_DEFAULT_WAREHOUSE);
		$body.find('[data-filter="from_date"]').val('');
		$body.find('[data-filter="to_date"]').val('');
		sl_load_category_view(page);
	});

	// Download what is currently shown as Excel
	$body.on('click.slPage', '.sl-btn-download', function() {
		sl_download_xlsx();
	});

	// Date search button
	$body.on('click.slPage', '.sl-btn-search', function() {
		SL_STATE.from_date = $body.find('[data-filter="from_date"]').val() || '';
		SL_STATE.to_date = $body.find('[data-filter="to_date"]').val() || '';
		sl_load_detail_view(page);
	});

	// Date enter key
	$body.on('keydown.slPage', '.sl-date-filters input', function(e) {
		if (e.key === 'Enter') {
			SL_STATE.from_date = $body.find('[data-filter="from_date"]').val() || '';
			SL_STATE.to_date = $body.find('[data-filter="to_date"]').val() || '';
			sl_load_detail_view(page);
		}
	});

	// Row click in category view → drill down to item
	$body.on('click.slPage', '.sl-clickable', function() {
		let item_code = $(this).data('item');
		let item_group = $(this).data('group');
		let warehouse = $(this).data('warehouse');
		
		if (item_code) {
			// Set the category first if not already set
			if (item_group && !page.sl_category.get_value()) {
				page.sl_category.set_value(item_group);
				SL_STATE.category = item_group;
			}
			
			// Set the warehouse so the glass ledger doesn't complain
			if (warehouse) {
				page.sl_warehouse.set_value(warehouse);
				SL_STATE.warehouse = warehouse;
			}
			
			SL_STATE.item = item_code;
			SL_STATE.search = item_code;
			page.sl_item.set_value(item_code);
			sl_load_detail_view(page);
		}
	});
}

/* ══════════════════════════════════════════════════════════════ */
/* ── CATEGORY VIEW (stock balances table)                    ── */
/* ══════════════════════════════════════════════════════════════ */
// Lazy loading: 30 balances at a time (the glass sheet balances are the slow part, and are only
// worked out for the rows on screen); the next 30 are appended as the end of the table scrolls
// into view. A change of category, warehouse or search starts again from page 1.
function sl_category_state(page) {
	if (!page._sl_cat) page._sl_cat = { page: 1, has_next: false, loading: false, total_count: 0, shown: 0, request_id: 0 };
	return page._sl_cat;
}

function sl_load_category_view(page, page_no) {
	page_no = page_no || 1;
	let append = page_no > 1;
	let state = sl_category_state(page);
	if (append && (state.loading || !state.has_next)) return;
	SL_STATE.view = 'category';
	let $body = $(page.body);
	state.request_id += 1;
	let request_id = state.request_id;
	state.loading = true;
	state.page = page_no;

	if (append) {
		sl_ledger_refresh_footer(page, sl_load_category_view, 'balances', state);
	} else {
		state.has_next = false;
		state.shown = 0;
		sl_set_export(page, false);

		// Hide date filters & summary
		$body.find('.sl-date-filters').removeClass('visible');
		$body.find('.sl-summary').removeClass('visible');

		// Show loading
		$body.find('.sl-table-container').html(`
			<table class="sl-table"><tbody>
				<tr><td class="sl-muted" style="text-align:center;padding:32px;">Loading stock balances...</td></tr>
			</tbody></table>
		`);
	}

	frappe.call({
		method: 'crystal_alluminium_works.api.get_category_stock_balance',
		args: {
			item_group: SL_STATE.category || undefined,
			warehouse: SL_STATE.warehouse || undefined,
			search: SL_STATE.search || undefined,
			page: page_no,
			page_length: SL_LEDGER_PAGE_LENGTH
		},
		error: function() {
			if (request_id !== state.request_id) return;
			state.loading = false;
			sl_ledger_refresh_footer(page, sl_load_category_view, 'balances', state);
		},
		callback: function(r) {
			// Ignore an answer that arrives after an item was picked, or a newer search started.
			if (SL_STATE.view !== 'category' || request_id !== state.request_id) return;
			state.loading = false;
			let result = r.message || {};
			let rows = result.rows || [];
			state.page = result.page || page_no;
			state.has_next = !!result.has_next;
			state.total_count = result.total_count || 0;
			state.shown = (append ? state.shown : 0) + rows.length;
			sl_render_category_table(page, rows, append);
		}
	});
}

// What the Item box does once its value is set: an item loads its ledger at once; an emptied box
// returns to the balances list.
function sl_on_item_picked(page) {
	let item = page.sl_item.get_value();
	if (item && item !== SL_STATE.item) {
		SL_STATE.item = item;
		SL_STATE.search = item;
		sl_load_detail_view(page);
	} else if (!item && SL_STATE.item) {
		SL_STATE.item = '';
		SL_STATE.search = '';
		sl_load_category_view(page);
	}
}

function sl_category_row_html(row) {
	// display_qty / display_uom name the balance the way a quotation does; ordinary glass is
	// counted in sheets, with its sizes and square feet underneath.
	let qty = flt(row.display_qty);
	let qty_class = qty > 0 ? 'sl-qty-positive' : (qty < 0 ? 'sl-qty-negative' : 'sl-qty-zero');
	let detail = '';
	if (row.in_sheets) {
		let sizes = Object.entries(row.sheet_balance || {}).map(([size, pcs]) => `${size}: ${pcs}`);
		sizes.push(`${format_number(row.actual_qty, null, 2)} sft`);
		detail = `<div class="sl-muted" style="font-size:11px;">${frappe.utils.escape_html(sizes.join(' · '))}</div>`;
	}

	return `
		<tr class="sl-clickable" data-item="${frappe.utils.escape_html(row.item_code)}" data-group="${frappe.utils.escape_html(row.item_group)}" data-warehouse="${frappe.utils.escape_html(row.warehouse)}">
			<td><strong>${frappe.utils.escape_html(row.item_code)}</strong></td>
			<td>${frappe.utils.escape_html(row.item_name || '')}</td>
			<td>${frappe.utils.escape_html(row.item_group || '')}</td>
			<td>${frappe.utils.escape_html(row.warehouse || '')}</td>
			<td style="text-align:right;">
				<div class="${qty_class}">${format_number(qty, null, row.in_sheets && Number.isInteger(qty) ? 0 : 2)} ${frappe.utils.escape_html(row.display_uom || '')}</div>
				${detail}
			</td>
		</tr>
	`;
}

function sl_render_category_table(page, data, append) {
	let $container = $(page.body).find('.sl-table-container');
	let state = sl_category_state(page);

	if (append) {
		$container.find('tbody').append(data.map(sl_category_row_html).join(''));
		sl_ledger_refresh_footer(page, sl_load_category_view, 'balances', state);
		return;
	}

	sl_set_export(page, data.length > 0);

	if (!data.length) {
		$container.html(`
			<table class="sl-table"><tbody>
				<tr><td class="sl-muted" style="text-align:center;padding:48px;">No stock found${SL_STATE.search ? ' matching <strong>' + frappe.utils.escape_html(SL_STATE.search) + '</strong>' : (SL_STATE.category ? ' for <strong>' + frappe.utils.escape_html(SL_STATE.category) + '</strong>' : '')}.</td></tr>
			</tbody></table>
		`);
		return;
	}

	let rows_html = data.map(sl_category_row_html).join('');
	$container.html(`
		<table class="sl-table">
			<thead>
				<tr>
					<th>Item Code</th>
					<th>Item Name</th>
					<th>Category</th>
					<th>Warehouse</th>
					<th style="text-align:right;">Stock Balance</th>
				</tr>
			</thead>
			<tbody>${rows_html}</tbody>
		</table>
	`);
	$(page.body).find('.sl-table-scroll').scrollTop(0);
	sl_ledger_refresh_footer(page, sl_load_category_view, 'balances', state);
}

/* ══════════════════════════════════════════════════════════════ */
/* ── DETAIL VIEW                                             ── */
/* ══════════════════════════════════════════════════════════════ */
function sl_load_detail_view(page) {
	SL_STATE.view = 'detail';
	let $body = $(page.body);

	sl_set_export(page, false);

	// Show date filters
	$body.find('.sl-date-filters').addClass('visible');

	// Loading state
	$body.find('.sl-summary').removeClass('visible');
	$body.find('.sl-table-container').html(`
		<table class="sl-table"><tbody>
			<tr><td class="sl-muted" style="text-align:center;padding:32px;">Loading ledger...</td></tr>
		</tbody></table>
	`);

	// Determine if this is a Glass item
	let is_glass = (SL_STATE.category === 'Glass');

	// If no category set, we need to look it up
	if (!SL_STATE.category && SL_STATE.item) {
		frappe.db.get_value('Item', SL_STATE.item, 'item_group', function(r) {
			if (r && r.item_group) {
				SL_STATE.category = r.item_group;
				page.sl_category.set_value(r.item_group);
			}
			_load_detail_data(page, r && r.item_group === 'Glass');
		});
	} else {
		_load_detail_data(page, is_glass);
	}
}

function _load_detail_data(page, is_glass) {
	if (is_glass) {
		_load_glass_detail(page);
	} else {
		_load_standard_detail(page);
	}
}

/* ── Lazy-loaded ledger pages ────────────────────────────── */
// The ledger loads 30 rows (newest first) and appends the next 30 as the end of the table scrolls
// into view. The balance columns come from the server, so each page is self-contained; a change of
// item, warehouse or dates starts again from page 1.
const SL_LEDGER_PAGE_LENGTH = 30;

function sl_detail_state(page) {
	if (!page._sl_detail) page._sl_detail = { page: 1, has_next: false, loading: false, request_id: 0, total_count: 0 };
	return page._sl_detail;
}

function sl_ledger_sentinel_html(state, noun) {
	let shown = state.shown || 0;
	let status = state.loading && shown
		? `Loading more ${noun}...`
		: `Showing ${shown} of ${state.total_count || 0} ${noun}`;
	return `
		<div class="sl-more-bar" style="padding:10px 14px;display:flex;justify-content:space-between;align-items:center;gap:12px;">
			<span class="sl-muted" style="font-size:13px;">${status}</span>
			${state.has_next && !state.loading ? '<button class="btn btn-default btn-sm sl-load-more">Load more</button>' : ''}
		</div>
		<div class="sl-sentinel" style="height:1px;"></div>`;
}

// Re-render the "Showing X of Y" bar under the table and watch the new sentinel.
function sl_ledger_refresh_footer(page, loader, noun, state) {
	state = state || sl_detail_state(page);
	let $container = $(page.body).find('.sl-table-container');
	$container.find('.sl-more-bar, .sl-sentinel').remove();
	$container.append(sl_ledger_sentinel_html(state, noun));
	$container.find('.sl-load-more').off('click').on('click', () => loader(page, state.page + 1));
	if (window.CAWLazyList) {
		CAWLazyList.arm(page, {
			sentinel: '.sl-sentinel',
			root: '.sl-table-scroll',
			can_load: () => state.has_next && !state.loading,
			load_next: () => loader(page, state.page + 1),
		});
	}
}

// Shared start of a page load. Returns null when there is nothing to do, else { state, append, request_id }.
function sl_ledger_begin(page, page_no, loader, noun) {
	let state = sl_detail_state(page);
	let append = page_no > 1;
	if (append && (state.loading || !state.has_next)) return null;
	state.request_id += 1;
	state.loading = true;
	state.page = page_no;
	if (append) {
		sl_ledger_refresh_footer(page, loader, noun);
	} else {
		state.has_next = false;
		state.shown = 0;
	}
	return { state: state, append: append, request_id: state.request_id };
}

/* ── Standard ledger ─────────────────────────────────────── */
function _load_standard_detail(page, page_no) {
	page_no = page_no || 1;
	let ctx = sl_ledger_begin(page, page_no, _load_standard_detail, 'transactions');
	if (!ctx) return;
	frappe.call({
		method: 'crystal_alluminium_works.api.get_standard_stock_ledger',
		args: {
			item_code: SL_STATE.item,
			warehouse: SL_STATE.warehouse || undefined,
			from_date: SL_STATE.from_date || undefined,
			to_date: SL_STATE.to_date || undefined,
			page: page_no,
			page_length: SL_LEDGER_PAGE_LENGTH
		},
		error: function() {
			if (ctx.request_id !== ctx.state.request_id) return;
			ctx.state.loading = false;
			sl_ledger_refresh_footer(page, _load_standard_detail, 'transactions');
		},
		callback: function(r) {
			if (ctx.request_id !== ctx.state.request_id) return;
			ctx.state.loading = false;
			let result = r.message || {};
			let rows = result.rows || [];
			ctx.state.page = result.page || page_no;
			ctx.state.has_next = !!result.has_next;
			ctx.state.total_count = result.total_count || 0;
			ctx.state.shown = (ctx.append ? ctx.state.shown : 0) + rows.length;
			sl_render_standard_detail(page, result, ctx.append);
		}
	});
}

function sl_standard_row_html(row) {
	let date_str = row.posting_date ? frappe.datetime.str_to_user(row.posting_date) : '';
	// The 30 Sep count, folded server-side into one opening row (api.STOCK_START_DATE).
	let voucher_link = row.is_opening
		? '<span style="font-weight:600;">Counted 30-09-2026</span>'
		: `<a href="/app/${encodeURIComponent(row.voucher_type.toLowerCase().replace(/ /g, '-'))}/${encodeURIComponent(row.voucher_no)}">${frappe.utils.escape_html(row.voucher_no)}</a>`;
	let qty_class = row.actual_qty > 0 ? 'sl-qty-positive' : (row.actual_qty < 0 ? 'sl-qty-negative' : 'sl-qty-zero');
	let qty_prefix = row.actual_qty > 0 ? '+' : '';

	return `
		<tr>
			<td>
				<div>${frappe.utils.escape_html(date_str)}</div>
				${sl_invoice_links(row)}
			</td>
			<td>
				<div style="font-size:11px;color:var(--text-muted);">${frappe.utils.escape_html(row.voucher_type)}</div>
				<div>${voucher_link}</div>
			</td>
			<td style="text-align:right;" class="${qty_class}">${qty_prefix}${format_number(row.actual_qty, null, 2)}</td>
			<td style="text-align:right;font-weight:600;">${format_number(row.qty_after_transaction, null, 2)}</td>
		</tr>
	`;
}

function sl_render_standard_detail(page, result, append) {
	let $body = $(page.body);
	let $container = $body.find('.sl-table-container');
	let $summary = $body.find('.sl-summary');
	let rows = result.rows || [];
	let state = sl_detail_state(page);

	if (append) {
		$container.find('tbody').append(rows.map(sl_standard_row_html).join(''));
		sl_ledger_refresh_footer(page, _load_standard_detail, 'transactions');
		return;
	}

	sl_set_export(page, state.total_count > 0);

	$summary.html(`
		<div class="sl-summary-card">
			<div class="sl-summary-label">Current Balance</div>
			<div class="sl-summary-value">${format_number(result.current_balance || 0, null, 2)} ${frappe.utils.escape_html(result.uom || '')}</div>
		</div>
		<div class="sl-summary-card">
			<div class="sl-summary-label">Transactions</div>
			<div class="sl-summary-value">${state.total_count}</div>
		</div>
	`).addClass('visible');

	if (!rows.length) {
		$container.html(`
			<table class="sl-table"><tbody>
				<tr><td colspan="5" class="sl-muted" style="text-align:center;padding:48px;">No ledger entries found for <strong>${frappe.utils.escape_html(SL_STATE.item)}</strong>.</td></tr>
			</tbody></table>
		`);
		return;
	}

	$container.html(`
		<table class="sl-table">
			<thead>
				<tr>
					<th>Date / Invoice</th>
					<th>Voucher</th>
					<th style="text-align:right;">Qty In/Out</th>
					<th style="text-align:right;">Balance</th>
				</tr>
			</thead>
			<tbody>${rows.map(sl_standard_row_html).join('')}</tbody>
		</table>
	`);
	$body.find('.sl-table-scroll').scrollTop(0);
	sl_ledger_refresh_footer(page, _load_standard_detail, 'transactions');
}

/* ── Glass ledger (with sheet tracking) ──────────────────── */
function _load_glass_detail(page, page_no) {
	page_no = page_no || 1;
	let warehouse = SL_STATE.warehouse;
	if (!warehouse) {
		// For glass, warehouse is required
		frappe.msgprint(__('Please select a Warehouse for glass ledger.'));
		return;
	}

	let ctx = sl_ledger_begin(page, page_no, _load_glass_detail, 'transactions');
	if (!ctx) return;
	frappe.call({
		method: 'crystal_alluminium_works.api.get_glass_stock_ledger',
		args: {
			item_code: SL_STATE.item,
			warehouse: warehouse,
			from_date: SL_STATE.from_date || undefined,
			to_date: SL_STATE.to_date || undefined,
			page: page_no,
			page_length: SL_LEDGER_PAGE_LENGTH
		},
		error: function() {
			if (ctx.request_id !== ctx.state.request_id) return;
			ctx.state.loading = false;
			sl_ledger_refresh_footer(page, _load_glass_detail, 'transactions');
		},
		callback: function(r) {
			if (ctx.request_id !== ctx.state.request_id) return;
			ctx.state.loading = false;
			let result = r.message || {};
			let rows = result.rows || [];
			ctx.state.page = result.page || page_no;
			ctx.state.has_next = !!result.has_next;
			ctx.state.total_count = result.total_count || 0;
			ctx.state.shown = (ctx.append ? ctx.state.shown : 0) + rows.length;
			if (!ctx.append) ctx.state.is_laminated = !!result.is_laminated;
			sl_render_glass_detail(page, result, ctx.append);
		}
	});
}

function sl_glass_row_html(row, is_laminated) {
	let date_str = row.posting_date ? frappe.datetime.str_to_user(row.posting_date) : '';
	if (row.posting_time && date_str) {
		date_str += ' ' + row.posting_time;
	}
	// The 30 Sep count, folded server-side into one opening row (api.STOCK_START_DATE).
	let voucher_link = row.is_opening
		? '<span style="font-weight:600;">Counted 30-09-2026</span>'
		: `<a href="/app/${encodeURIComponent(row.voucher_type.toLowerCase().replace(/ /g, '-'))}/${encodeURIComponent(row.voucher_no)}">${frappe.utils.escape_html(row.voucher_no)}</a>`;
	let qty_class = row.actual_qty > 0 ? 'sl-qty-positive' : (row.actual_qty < 0 ? 'sl-qty-negative' : 'sl-qty-zero');
	let qty_prefix = row.actual_qty > 0 ? '+' : '';

	let row_html = `
		<tr>
			<td>
				<div>${frappe.utils.escape_html(date_str)}</div>
				${sl_invoice_links(row)}
			</td>
			<td>
				<div style="font-size:11px;color:var(--text-muted);">${frappe.utils.escape_html(row.voucher_type)}</div>
				<div>${voucher_link}</div>
			</td>
			<td style="text-align:right;" class="${qty_class}">${qty_prefix}${format_number(row.actual_qty, null, 2)}</td>
			<td style="text-align:right;">${row.invoice_sft ? format_number(row.invoice_sft, null, 2) : '-'}</td>
			<td style="text-align:right;font-weight:600;">${format_number(row.qty_after_transaction, null, 2)}</td>
	`;

	if (!is_laminated) {
		row_html += `
			<td>${sl_format_sheet_badges(row.sheets_in, 'in')}</td>
			<td>${sl_format_sheet_badges(row.sheets_out, 'out')}</td>
			<td>${sl_format_sheet_badges(row.sheet_balance, '')}</td>
		`;
	}
	return row_html + `</tr>`;
}

function sl_render_glass_detail(page, result, append) {
	let $body = $(page.body);
	let $container = $body.find('.sl-table-container');
	let $summary = $body.find('.sl-summary');
	let rows = result.rows || [];
	let state = sl_detail_state(page);
	let is_laminated = !!state.is_laminated;

	if (append) {
		$container.find('tbody').append(rows.map(row => sl_glass_row_html(row, is_laminated)).join(''));
		sl_ledger_refresh_footer(page, _load_glass_detail, 'transactions');
		return;
	}

	sl_set_export(page, state.total_count > 0);

	// Summary cards
	let summary_html = `
		<div class="sl-summary-card">
			<div class="sl-summary-label">Total SFT Balance</div>
			<div class="sl-summary-value">${format_number(result.final_sft_balance, null, 2)}</div>
		</div>
		<div class="sl-summary-card">
			<div class="sl-summary-label">Total Invoice SFT</div>
			<div class="sl-summary-value">${format_number(result.total_invoice_sft || 0, null, 2)}</div>
		</div>
	`;

	if (!is_laminated) {
		let sheet_bal = result.final_sheet_balance || {};
		if (Object.keys(sheet_bal).length > 0) {
			for (let [size, pcs] of Object.entries(sheet_bal)) {
				summary_html += `
					<div class="sl-summary-card">
						<div class="sl-summary-label">Size ${frappe.utils.escape_html(size)}</div>
						<div class="sl-summary-value">${pcs} pcs</div>
					</div>
				`;
			}
		} else {
			summary_html += `
				<div class="sl-summary-card">
					<div class="sl-summary-label">Physical Sheets</div>
					<div class="sl-summary-value sl-muted">0 pcs</div>
				</div>
			`;
		}
	}

	$summary.html(summary_html).addClass('visible');

	if (!rows.length) {
		$container.html(`
			<table class="sl-table"><tbody>
				<tr><td colspan="8" class="sl-muted" style="text-align:center;padding:48px;">No ledger entries found for <strong>${frappe.utils.escape_html(SL_STATE.item)}</strong>.</td></tr>
			</tbody></table>
		`);
		return;
	}

	let headers_html = `
		<tr>
			<th>Date / Invoice</th>
			<th>Voucher</th>
			<th style="text-align:right;">SFT In/Out</th>
			<th style="text-align:right;">Invoice SFT</th>
			<th style="text-align:right;">Balance (SFT)</th>
	`;

	if (!is_laminated) {
		headers_html += `
			<th>Sheets In</th>
			<th>Sheets Out</th>
			<th>Running Sheet Balance</th>
		`;
	}
	headers_html += `</tr>`;

	$container.html(`
		<table class="sl-table">
			<thead>
				${headers_html}
			</thead>
			<tbody>${rows.map(row => sl_glass_row_html(row, is_laminated)).join('')}</tbody>
		</table>
	`);
	$body.find('.sl-table-scroll').scrollTop(0);
	sl_ledger_refresh_footer(page, _load_glass_detail, 'transactions');
}

/* ── Helpers ─────────────────────────────────────────────── */
// Download is only enabled while there are rows on screen.
function sl_set_export(page, enabled) {
	$(page.body).find('.sl-btn-download').prop('disabled', !enabled);
}

// Excel export of the current view, built and streamed by the server (no File record is saved).
function sl_download_xlsx() {
	let params = new URLSearchParams();
	if (SL_STATE.item) params.set('item_code', SL_STATE.item);
	if (SL_STATE.category) params.set('item_group', SL_STATE.category);
	if (SL_STATE.warehouse) params.set('warehouse', SL_STATE.warehouse);
	if (SL_STATE.view === 'detail') {
		if (SL_STATE.from_date) params.set('from_date', SL_STATE.from_date);
		if (SL_STATE.to_date) params.set('to_date', SL_STATE.to_date);
	} else if (SL_STATE.search) {
		params.set('search', SL_STATE.search);
	}
	window.open('/api/method/crystal_alluminium_works.api.download_stock_ledger_xlsx?' + params.toString());
}

function sl_format_sheet_badges(sheets_dict, type) {
	if (!sheets_dict || Object.keys(sheets_dict).length === 0) return '<span class="sl-muted">-</span>';

	// Every size is shown; a long list scrolls sideways inside its cell instead of being cut
	// to "+N more" behind a hover tooltip.
	let badges = Object.keys(sheets_dict).map(size =>
		`<span class="sl-sheet-badge ${type}">${frappe.utils.escape_html(size)}: ${sheets_dict[size]}</span>`
	);
	return `<div class="sl-sheet-scroll">${badges.join('')}</div>`;
}
