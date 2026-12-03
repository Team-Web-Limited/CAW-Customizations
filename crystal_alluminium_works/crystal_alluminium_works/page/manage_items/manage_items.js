const MI_GLASS_CATEGORIES = ['Ordinary Glass', 'Laminated Glass', 'Ready Laminated Glass', 'Toughened Glass'];
const MI_CONFIGURABLE_GLASS_CATEGORIES = new Set(MI_GLASS_CATEGORIES);
const MI_SHEET_GLASS_CATEGORIES = new Set(['Ordinary Glass', 'Ready Laminated Glass']);
const MI_STANDARD_INTERVAL_SET = 'Standard Glass';
const MI_TOUGHENED_INTERVAL_SET = 'Toughened Glass';
// Fallback only; the live value is the global Aluminium Pricing Settings ratio,
// loaded on page load and refreshed whenever it is edited from the item modal.
const MI_DEFAULT_ALUMINIUM_PRICE_FACTOR = 1.07;
let MI_ALUMINIUM_PRICE_FACTOR = MI_DEFAULT_ALUMINIUM_PRICE_FACTOR;
const MI_HOLE_RATE_TYPES = [
	{ label: '5mm', fieldname: 'hole_rate_5mm' },
	{ label: '6mm', fieldname: 'hole_rate_6mm' },
	{ label: '8mm', fieldname: 'hole_rate_8mm' },
	{ label: '10mm', fieldname: 'hole_rate_10mm' },
	{ label: '15mm', fieldname: 'hole_rate_15mm' },
	{ label: '20mm', fieldname: 'hole_rate_20mm' }
];
const MI_POLISH_RATE_TYPES = [
	{ label: '4-6', fieldname: 'polishing_rate_4_6' },
	{ label: '8-10', fieldname: 'polishing_rate_8_10' },
	{ label: '14-35', fieldname: 'polishing_rate_14_35' }
];
const MI_NOTCH_RATE_TYPES = [
	{ label: 'Standard', fieldname: 'notch_rate_standard' },
	{ label: 'Small', fieldname: 'notch_rate_small' },
	{ label: 'Mirror Screws', fieldname: 'notch_rate_mirror_screws' },
	{ label: 'Timber Box', fieldname: 'notch_rate_timber_box' }
];
const MI_DEFAULT_PRODUCT_CODES = {
	'Aluminium': 'A01',
	'Ordinary Glass': 'OG',
	'Laminated Glass': 'LG',
	'Ready Laminated Glass': 'RLG',
	'Toughened Glass': 'TG',
	'Fittings': 'F01',
	'Ceiling': 'C01',
	'Rubber': 'R01',
	'Silicone': 'S01'
};
const MI_TABS = [
	{ category: 'Aluminium', label: 'Aluminium' },
	{ category: 'Ordinary Glass', label: 'Ordinary Glass' },
	{ category: 'Laminated Glass', label: 'Laminated Glass' },
	{ category: 'Ready Laminated Glass', label: 'Ready Laminated Glass' },
	{ category: 'Toughened Glass', label: 'Toughened Glass' },
	{ category: 'Fittings', label: 'Fittings' },
	{ category: 'Ceiling', label: 'Ceiling' },
	{ category: 'Rubber', label: 'Rubber' },
	{ category: 'Silicone', label: 'Silicone' }
];

// Sales User gets the page only to maintain aluminium colours: Aluminium tab, read-only
// list, Configure Color. System Manager and Sales Admin (api.ITEM_ADMIN_ROLES) get the full
// catalogue. The write endpoints enforce the same split server-side.
function mi_is_color_only_user() {
	return !(frappe.user.has_role('System Manager') || frappe.user.has_role('Sales Admin'));
}

function get_visible_tabs() {
	return mi_is_color_only_user()
		? MI_TABS.filter(tab => tab.category === 'Aluminium')
		: MI_TABS;
}

function is_glass_category(category) {
	return MI_CONFIGURABLE_GLASS_CATEGORIES.has(category);
}

function is_sheet_config_category(category) {
	return MI_SHEET_GLASS_CATEGORIES.has(category);
}

function get_interval_set_for_category(category) {
	return category === 'Toughened Glass' ? MI_TOUGHENED_INTERVAL_SET : MI_STANDARD_INTERVAL_SET;
}

function get_default_product_code(category) {
	if (category === 'Aluminium') {
		return MI_DEFAULT_PRODUCT_CODES.Aluminium;
	}

	return MI_DEFAULT_PRODUCT_CODES[category] || '';
}

function load_aluminium_price_factor() {
	frappe.call({
		method: 'crystal_alluminium_works.api.get_aluminium_price_factor',
		callback: function(r) {
			MI_ALUMINIUM_PRICE_FACTOR = flt(r.message) || MI_DEFAULT_ALUMINIUM_PRICE_FACTOR;
		}
	});
}

function get_aluminium_prices(rate_per_kg, weight_per_length, price_factor) {
	let factor = flt(price_factor) || MI_ALUMINIUM_PRICE_FACTOR;
	let normal_price = flt(rate_per_kg) * flt(weight_per_length);
	let mill_finished_price = factor ? normal_price / factor : normal_price;
	let special_price = normal_price * factor;

	return {
		normal_price: flt(normal_price),
		mill_finished_price: flt(mill_finished_price),
		special_price: flt(special_price)
	};
}

frappe.pages['manage-items'].on_page_load = function(wrapper) {
	var page = frappe.ui.make_app_page({
		parent: wrapper,
		title: 'Manage Items',
		single_column: true
	});

		page.mi_current_category = 'Aluminium';

	page.set_secondary_action('Back to Dashboard', function() {
		frappe.set_route('crystal-aluminium-wo');
	});

	// Inject the HTML
	$(page.body).html(get_manage_items_html());
	bind_manage_items_events(page);
	load_aluminium_price_factor();
	
	// Default to first tab
	load_category_tab(page, 'Aluminium');
};

function bind_manage_items_events(page) {
	let update_config_buttons = function(category) {
		if (mi_is_color_only_user()) {
			$(page.body).find('.mi-color-btn').toggle(category === 'Aluminium');
			return;
		}
		let is_glass = is_glass_category(category);
		let is_aluminium = category === 'Aluminium';
		let is_standard_export_category = ['Ceiling', 'Rubber', 'Fittings', 'Silicone'].includes(category);
		let is_sheet_glass = is_sheet_config_category(category);
		$(page.body).find('.mi-config-btn').toggle(is_glass);
		$(page.body).find('.mi-service-btn').toggle(is_glass);
		$(page.body).find('.mi-color-btn').toggle(is_aluminium);
		$(page.body).find('.mi-export-aluminium-btn').toggle(is_aluminium);
		$(page.body).find('.mi-export-glass-btn')
			.toggle(is_glass)
			.text(`Export ${category}`);
		$(page.body).find('.mi-export-standard-btn')
			.toggle(is_standard_export_category)
			.text(`Export ${category}`);
		$(page.body).find('.mi-sheets-btn').toggle(is_sheet_glass);
	};

	// Tab switching
	$(page.body).on('click', '.mi-tab', function() {
		$(page.body).find('.mi-tab').removeClass('active');
		$(this).addClass('active');
		let cat = $(this).data('category');

		update_config_buttons(cat);

		toggle_aluminium_search(page, cat);
		
		load_category_tab(page, cat);
	});

	// Configure Intervals
	$(page.body).on('click', '.mi-config-btn', function() {
		open_intervals_modal(page);
	});

	// Configure Service Rates
	$(page.body).on('click', '.mi-service-btn', function() {
		open_service_rates_modal(page);
	});

	$(page.body).on('click', '.mi-sheets-btn', function() {
		open_sheets_modal(page);
	});

	$(page.body).on('click', '.mi-color-btn', function() {
		open_aluminium_colors_modal(page);
	});

	$(page.body).on('click', '.mi-export-aluminium-btn', function() {
		export_aluminium_items();
	});

	$(page.body).on('click', '.mi-export-glass-btn', function() {
		let category = $(page.body).find('.mi-tab.active').data('category');
		export_glass_items(category);
	});

	$(page.body).on('click', '.mi-export-standard-btn', function() {
		let category = $(page.body).find('.mi-tab.active').data('category');
		export_standard_items(category);
	});

	// Add new item
	$(page.body).on('click', '.mi-add-btn', function() {
		let cat = $(page.body).find('.mi-tab.active').data('category');
		open_add_choice(page, cat);
	});

	// Edit item
	$(page.body).on('click', '.mi-edit-btn', function() {
		let cat = $(page.body).find('.mi-tab.active').data('category');
		let item = $(this).data('item');
		// Item is stored as JSON string in data attribute
		if (typeof item === 'string') {
			item = JSON.parse(decodeURIComponent(item));
		}
		open_item_modal(page, cat, item);
	});

	// Stock breakdown
	$(page.body).on('click', '.mi-stock-btn', function() {
		let $cell = $(this).closest('.mi-stock-cell');
		let item_code = $cell.data('item-code');
		let item_name = $cell.data('item-name') || item_code;
		let rows = (page.mi_stock_balances && page.mi_stock_balances[item_code]) || [];
		open_stock_breakdown_modal(item_code, item_name, rows);
	});

	// Search runs on the server (name, code or product code) so it covers items not loaded yet.
	$(page.body).on('input', '.mi-search-input', function() {
		clearTimeout(page.mi_search_timer);
		page.mi_search_timer = setTimeout(function() {
			load_category_tab(page, page.mi_current_category);
		}, 300);
	});

	$(page.body).on('click', '.mi-load-more', function() {
		mi_load_next(page);
	});

	// Delete item
	$(page.body).on('click', '.mi-delete-btn', function() {
		let item_code = $(this).data('item-code');
		let cat = $(page.body).find('.mi-tab.active').data('category');
		frappe.confirm(`Are you sure you want to delete item <b>${item_code}</b>?`, function() {
			frappe.call({
				method: 'crystal_alluminium_works.api.delete_items',
				args: { item_codes: [item_code] },
				freeze: true,
				freeze_message: 'Deleting item...',
				callback: function(r) {
					if (!r.exc) {
						frappe.show_alert({message: `Item deleted successfully`, indicator: 'green'});
						load_category_tab(page, cat);
					}
				}
			});
		});
	});

	// Checkbox logic
	$(page.body).on('change', '.mi-select-all', function() {
		let is_checked = $(this).prop('checked');
		$(page.body).find('.mi-select-item').prop('checked', is_checked);
		toggle_mass_delete_btn(page);
	});

	$(page.body).on('change', '.mi-select-item', function() {
		let all_checked = $(page.body).find('.mi-select-item:not(:checked)').length === 0;
		let any_checked = $(page.body).find('.mi-select-item:checked').length > 0;
		$(page.body).find('.mi-select-all').prop('checked', all_checked);
		toggle_mass_delete_btn(page);
	});

	// Mass delete
	$(page.body).on('click', '.mi-mass-delete-btn', function() {
		let cat = $(page.body).find('.mi-tab.active').data('category');
		let item_codes = [];
		$(page.body).find('.mi-select-item:checked').each(function() {
			item_codes.push($(this).data('item-code'));
		});

		if (item_codes.length === 0) return;

		frappe.confirm(`Are you sure you want to delete ${item_codes.length} selected items?`, function() {
			frappe.call({
				method: 'crystal_alluminium_works.api.delete_items',
				args: { item_codes: item_codes },
				freeze: true,
				freeze_message: 'Deleting items...',
				callback: function(r) {
					if (!r.exc) {
						frappe.show_alert({message: `${r.message} items deleted successfully`, indicator: 'green'});
						load_category_tab(page, cat);
					}
				}
			});
		});
	});

	if (mi_is_color_only_user()) {
		// Handlers above stay bound for System Manager; drop every write action here.
		['.mi-add-btn', '.mi-edit-btn', '.mi-delete-btn', '.mi-mass-delete-btn',
			'.mi-config-btn', '.mi-service-btn', '.mi-sheets-btn',
			'.mi-export-aluminium-btn', '.mi-export-glass-btn', '.mi-export-standard-btn'
		].forEach(selector => $(page.body).off('click', selector));
		$(page.body).find('.mi-add-btn, .mi-mass-delete-btn, .mi-select-all').remove();
	}

	update_config_buttons(page.mi_current_category || 'Aluminium');
}

function toggle_mass_delete_btn(page) {
	if ($(page.body).find('.mi-select-item:checked').length > 0) {
		$(page.body).find('.mi-mass-delete-btn').show();
	} else {
		$(page.body).find('.mi-mass-delete-btn').hide();
	}
}

function toggle_aluminium_search(page, category) {
	let $search = $(page.body).find('.mi-search-wrap');
	let $input = $search.find('.mi-search-input');
	let $code_head = $(page.body).find('.mi-code-head');

	$search.show();
	$code_head.show();
}

function open_add_choice(page, category) {
	let d = new frappe.ui.Dialog({
		title: `Add ${category} Items`,
		fields: [
			{
				fieldtype: 'Select',
				fieldname: 'entry_method',
				label: 'Entry Method',
				options: 'Manual\nUpload',
				default: 'Manual',
				reqd: 1
			}
		],
		primary_action_label: 'Continue',
		primary_action: function(values) {
			d.hide();
			if (values.entry_method === 'Upload') {
				open_upload_modal(page, category);
			} else {
				open_item_modal(page, category, null);
			}
		}
	});

	d.show();
}

function open_upload_modal(page, category) {
	let instructions = category === 'Aluminium'
		? `
			<div style="color:var(--text-muted);margin-bottom:12px;">
				Upload an Excel file with columns: <b>item_name</b>, <b>code</b>, <b>rate_per_kg</b>, and <b>weight_per_length</b>.
				<br><span style="font-size:12px;"><b>Normal Price</b> will be calculated as <b>rate_per_kg * weight_per_length</b>.</span>
			</div>
		`
		: `
			<div style="color:var(--text-muted);margin-bottom:12px;">
				Upload an Excel file with columns: <b>description</b>, <b>code</b>, <b>wholesale_rate</b>, <b>retail_rate</b>, and <b>special_rate</b>.
				<br><span style="font-size:12px;"><b>code</b> is the short name/search key staff use to quickly find the item.</span>
			</div>
		`;

	let d = new frappe.ui.Dialog({
		title: `Upload ${category} Items`,
		fields: [
			{
				fieldtype: 'HTML',
				fieldname: 'instructions',
				options: instructions
			},
			{
				fieldtype: 'HTML',
				fieldname: 'template_download',
				options: `
					<div style="margin-bottom:12px;">
						<button type="button" class="btn btn-default btn-sm mi-download-template">Download ${frappe.utils.escape_html(category)} Template</button>
					</div>
				`
			},
			{
				fieldtype: 'Attach',
				fieldname: 'file_url',
				label: 'Excel File',
				reqd: 1,
				options: {
					restrictions: {
						allowed_file_types: ['.xlsx', '.xls']
					}
				}
			}
		],
		primary_action_label: 'Upload Items',
		primary_action: function(values) {
			frappe.call({
				method: 'crystal_alluminium_works.api.import_category_items',
				args: { file_url: values.file_url, category: category },
				freeze: true,
				freeze_message: `Uploading ${category} items...`,
				callback: function(r) {
					if (!r.exc && r.message) {
						let summary = r.message;
						frappe.msgprint({
							title: 'Upload Complete',
							indicator: summary.errors && summary.errors.length ? 'orange' : 'green',
							message: `
								<div>Created: <b>${summary.created || 0}</b></div>
								<div>Updated: <b>${summary.updated || 0}</b></div>
								<div>Skipped: <b>${summary.skipped || 0}</b></div>
								${summary.errors && summary.errors.length ? `<hr><div>${summary.errors.map(e => frappe.utils.escape_html(e)).join('<br>')}</div>` : ''}
							`
						});
						d.hide();
						load_category_tab(page, category);
					}
				}
			});
		}
	});

	d.show();

	d.$wrapper.on('click', '.mi-download-template', function() {
		// Streams the xlsx straight down; no File record is created.
		window.open(
			'/api/method/crystal_alluminium_works.api.download_items_template'
			+ '?category=' + encodeURIComponent(category),
			'_blank'
		);
	});
}

// All three stream the xlsx straight down; no File record is created.
function export_aluminium_items() {
	window.open('/api/method/crystal_alluminium_works.api.export_aluminium_items', '_blank');
}

function export_glass_items(category) {
	window.open(
		'/api/method/crystal_alluminium_works.api.export_glass_items'
		+ '?category=' + encodeURIComponent(category),
		'_blank'
	);
}

function export_standard_items(category) {
	window.open(
		'/api/method/crystal_alluminium_works.api.export_standard_items'
		+ '?category=' + encodeURIComponent(category),
		'_blank'
	);
}

const MI_PAGE_LENGTH = 30;

function mi_state(page) {
	if (!page.mi_state) page.mi_state = { page: 1, has_next: false, loading: false, total_count: 0, shown: 0, request_id: 0 };
	return page.mi_state;
}

function mi_load_next(page) {
	let state = mi_state(page);
	if (state.loading || !state.has_next) return;
	load_category_tab(page, page.mi_current_category, state.page + 1);
}

// Lazy loading: the first 30 items load at once and the next 30 are appended as the end of the
// table scrolls into view. Switching tab, searching, saving or deleting restarts at page 1.
function load_category_tab(page, category, page_no) {
	page_no = page_no || 1;
	let append = page_no > 1;
	let state = mi_state(page);
	if (append && (state.loading || !state.has_next)) return;
	let request_id = ++state.request_id;
	state.loading = true;
	state.page = page_no;
	let $body = $(page.body).find('.mi-table-body');

	if (append) {
		mi_render_footer(page);
	} else {
		page.mi_current_category = category;
		state.has_next = false;
		state.shown = 0;
		update_table_headers(page, category);
		page.mi_stock_generation = (page.mi_stock_generation || 0) + 1;
		page.mi_stock_balances = {};
		$(page.body).find('.mi-more-bar').empty();
		let colspan = 9;
		$body.html(`<tr><td colspan="${colspan}" style="text-align:center;padding:24px;color:var(--text-muted);">Loading items...</td></tr>`);
	}

	frappe.call({
		method: 'crystal_alluminium_works.api.get_items_with_prices',
		args: {
			category: category,
			search: ($(page.body).find('.mi-search-input').val() || '').trim(),
			page: page_no,
			page_length: MI_PAGE_LENGTH,
		},
		error: function() {
			if (request_id !== state.request_id) return;
			state.loading = false;
			mi_render_footer(page);
		},
		callback: function(r) {
			if (request_id !== state.request_id) return;
			state.loading = false;
			let result = r.message || {};
			let items = result.rows || [];
			state.page = result.page || page_no;
			state.has_next = !!result.has_next;
			state.total_count = result.total_count || 0;
			state.shown = (append ? state.shown : 0) + items.length;
			render_items_table(page, items, append);
			mi_render_footer(page);
		}
	});
}

function mi_render_footer(page) {
	let state = mi_state(page);
	let $bar = $(page.body).find('.mi-more-bar');
	if (!state.total_count) {
		$bar.empty();
		return;
	}
	let status = state.loading && state.shown
		? 'Loading more items...'
		: `Showing ${state.shown} of ${state.total_count} items`;
	$bar.html(`<span>${status}</span>${state.has_next && !state.loading ? '<button class="btn btn-default btn-sm mi-load-more">Load more</button>' : ''}`);
	if (window.CAWLazyList) {
		CAWLazyList.arm(page, {
			sentinel: '.mi-sentinel',
			can_load: () => state.has_next && !state.loading,
			load_next: () => mi_load_next(page),
		});
	}
}

function update_table_headers(page, category) {
	let is_aluminium = category === 'Aluminium';
	$(page.body).find('.mi-primary-price-head').text('Retail Price');
	$(page.body).find('.mi-price-lists-head').text(is_aluminium ? 'Rate/Kg' : 'Price Lists');
}

// Items arrive already sorted by item code (server side). `append` adds the next page under the
// rows already shown.
function render_items_table(page, items, append) {
	items = items || [];
	let $body = $(page.body).find('.mi-table-body');
	if (!append) $body.empty();
	// Newly loaded rows are unticked, so "select all" no longer covers everything shown.
	$(page.body).find('.mi-select-all').prop('checked', false);
	if (!append) $(page.body).find('.mi-mass-delete-btn').hide();
	let show_code = true;
	let colspan = show_code ? 9 : 8;
	let is_aluminium = page.mi_current_category === 'Aluminium';
	let can_edit = !mi_is_color_only_user();

	if (items.length === 0) {
		if (!append) {
			$body.html(`<tr><td colspan="${colspan}" style="text-align:center;padding:24px;color:var(--text-muted);">No items found in this category.</td></tr>`);
		}
		return;
	}

	items.forEach(item => {
		let item_json = encodeURIComponent(JSON.stringify(item));
		let item_code_esc = frappe.utils.escape_html(item.item_code);
		$body.append(`
			<tr>
				<td style="padding:12px 16px; text-align:center;">
					${can_edit ? `<input type="checkbox" class="mi-select-item" data-item-code="${item_code_esc}">` : ''}
				</td>
				<td style="padding:12px 16px; font-weight:500;">
					${item.item_name || item.item_code}
				</td>
				<td style="padding:12px 16px;">${item.custom_product_code || ''}</td>
				${show_code ? `<td style="padding:12px 16px;">${item.item_code || ''}</td>` : ''}
				<td class="mi-stock-cell" data-item-code="${item_code_esc}" data-item-name="${frappe.utils.escape_html(item.item_name || item.item_code)}" style="padding:12px 16px; font-size:12px; color:var(--text-muted);">
						<button class="btn btn-xs btn-default mi-stock-btn" disabled>…</button>
					</td>
				<td style="padding:12px 16px; text-align:center;">
					<span style="background:var(--subtle-fg);padding:2px 8px;border-radius:10px;font-size:11px;">${item.stock_uom}</span>
				</td>
				<td style="padding:12px 16px; text-align:right;">${format_currency(item.retail_rate, 'KES')}</td>
				<td style="padding:12px 16px; text-align:right;">
					${is_aluminium
						? `<div style="font-size:12px;color:var(--text-muted);">Rate/Kg: ${format_currency(item.aluminium_rate_per_kg || 0, 'KES')}</div>`
						: `
							<div style="font-size:12px;color:var(--text-muted);">Retail: ${format_currency(item.retail_rate, 'KES')}</div>
							<div style="font-size:12px;color:var(--text-muted);">Wholesale: ${format_currency(item.wholesale_rate, 'KES')}</div>
							<div style="font-size:12px;color:var(--text-muted);">Special: ${format_currency(item.special_rate || 0, 'KES')}</div>
						`
					}
				</td>
				<td style="padding:12px 16px; text-align:center;">
					${can_edit ? `
						<button class="btn btn-xs btn-default mi-edit-btn" data-item="${item_json}">Edit</button>
						<button class="btn btn-xs btn-danger mi-delete-btn" data-item-code="${item_code_esc}" style="margin-left:4px;">Delete</button>
					` : ''}
				</td>
			</tr>
		`);
	});

	load_stock_balances(page, items);
}

// Stock is fetched separately so the catalog renders immediately — reconstructing
// glass sheet balances walks the ledger and can be slow for large categories.
function load_stock_balances(page, items) {
	let item_codes = items.map(item => item.item_code).filter(Boolean);
	if (!item_codes.length) return;

	// Guards against a slower earlier request landing after a tab switch or search. The generation
	// changes only when the list restarts, so several pages can be fetching at once.
	let generation = page.mi_stock_generation || 0;

	frappe.call({
		method: 'crystal_alluminium_works.api.get_items_stock_balances',
		args: { item_codes: item_codes },
		callback: function(r) {
			if ((page.mi_stock_generation || 0) !== generation) return;
			let balances = r.message || {};
			page.mi_stock_balances = Object.assign(page.mi_stock_balances || {}, balances);
			$(page.body).find('.mi-stock-cell').each(function() {
				let code = $(this).data('item-code');
				if (item_codes.indexOf(code) !== -1) {
					$(this).html(get_stock_cell_html(balances[code]));
				}
			});
		}
	});
}

function get_stock_cell_html(rows) {
	if (!rows || !rows.length) {
		return '<span style="color:var(--text-muted);">—</span>';
	}

	return `<button class="btn btn-xs btn-default mi-stock-btn">${frappe.utils.escape_html(get_stock_summary_label(rows))}</button>`;
}

function get_stock_summary_label(rows) {
	if (!rows || !rows.length) return '—';

	let total_pcs = get_stock_breakdown_rows(rows).reduce((sum, row) => sum + flt(row.pcs), 0);
	return `${Math.round(total_pcs * 100) / 100} pcs`;
}

// Groups the per-warehouse balance rows into a Sheet Size / Pcs breakdown.
// Glass items already carry a reconstructed sheet_bal map per warehouse; everything
// else falls back to warehouse name / qty so the same modal shape works for both.
function get_stock_breakdown_rows(rows) {
	let size_map = {};

	(rows || []).forEach(row => {
		if (row.sheet_bal && Object.keys(row.sheet_bal).length) {
			Object.entries(row.sheet_bal).forEach(([size, pcs]) => {
				size_map[size] = (size_map[size] || 0) + flt(pcs);
			});
		} else {
			let label = (row.warehouse || '—').replace(/\s*-\s*CA$/, '').trim();
			size_map[label] = (size_map[label] || 0) + flt(row.qty);
		}
	});

	return Object.entries(size_map).map(([size, pcs]) => ({ size, pcs }));
}

function open_stock_breakdown_modal(item_code, item_name, rows) {
	let breakdown = get_stock_breakdown_rows(rows);

	let grid_html = breakdown.length
		? `
			<table class="table table-bordered">
				<thead>
					<tr>
						<th>Sheet Size</th>
						<th>Pcs</th>
					</tr>
				</thead>
				<tbody>
					${breakdown.map(row => `
						<tr>
							<td><input type="text" class="form-control" value="${frappe.utils.escape_html(row.size)}" readonly></td>
							<td><input type="text" class="form-control" value="${frappe.utils.escape_html(String(Math.round(row.pcs * 100) / 100))}" readonly></td>
						</tr>
					`).join('')}
				</tbody>
			</table>
		`
		: `<div style="padding:16px;color:var(--text-muted);">No stock available.</div>`;

	let d = new frappe.ui.Dialog({
		title: `Stock — ${frappe.utils.escape_html(item_name || item_code)}`,
		fields: [
			{ fieldtype: 'HTML', fieldname: 'grid', options: grid_html }
		],
		primary_action_label: 'Close',
		primary_action: function() {
			d.hide();
		}
	});

	d.show();
}

function open_item_modal(page, category, existing_item) {
	let is_new = !existing_item;
	let is_aluminium = category === 'Aluminium';
	// Ordinary glass is stocked in sheets, so its unit is fixed rather than typed.
	let is_ordinary_glass = category === 'Ordinary Glass';
	let default_product_code = existing_item && existing_item.custom_product_code
		? existing_item.custom_product_code
		: get_default_product_code(category);
	let aluminium_defaults = existing_item
		? get_aluminium_prices(existing_item.aluminium_rate_per_kg || 0, existing_item.aluminium_weight_per_length || 0)
		: { normal_price: 0, mill_finished_price: 0, special_price: 0 };
	
	let fields = [
		{ fieldtype: 'Data', fieldname: 'product_code', label: 'Product Code', read_only: 1, default: default_product_code },
		{
			fieldtype: 'Data',
			fieldname: 'item_code',
			label: 'Code / Search Key',
			description: 'Use the short code staff know the item by and can search easily.',
			reqd: 1,
			default: is_new ? '' : existing_item.item_code
		},
		{ fieldtype: 'Data', fieldname: 'item_name', label: 'Item Name (Description)', reqd: 1, default: is_new ? '' : existing_item.item_name },
		{
			fieldtype: 'Data',
			fieldname: 'print_uom',
			label: is_ordinary_glass ? 'Unit of Measure (stock)' : 'Unit of Measure (print only)',
			read_only: is_ordinary_glass ? 1 : 0,
			description: is_ordinary_glass
				? 'Stock is counted in sheets. Quotations and invoices keep their usual unit.'
				: 'Shown on quotation and invoice printouts. Does not change pricing or stock. Leave blank for the usual unit.',
			default: is_ordinary_glass ? 'Sheets' : (is_new ? '' : (existing_item.custom_print_uom || ''))
		},
	];

	if (is_aluminium) {
		fields = fields.concat([
			{ fieldtype: 'Section Break', label: 'Pricing' },
			{
				fieldtype: 'Currency',
				fieldname: 'aluminium_rate_per_kg',
				label: 'Rate / Kg (KES)',
				reqd: 1,
				default: is_new ? 0 : flt(existing_item.aluminium_rate_per_kg || 0)
			},
			{ fieldtype: 'Column Break' },
			{
				fieldtype: 'Float',
				fieldname: 'aluminium_weight_per_length',
				label: 'Weight / Length',
				reqd: 1,
				default: is_new ? 0 : flt(existing_item.aluminium_weight_per_length || 0)
			},
			{ fieldtype: 'Column Break' },
			{
				fieldtype: 'Float',
				fieldname: 'aluminium_price_factor',
				label: 'Ratio',
				precision: 4,
				reqd: 1,
				default: MI_ALUMINIUM_PRICE_FACTOR
			},
			{ fieldtype: 'Section Break', label: 'Calculated Prices' },
			{ fieldtype: 'Currency', fieldname: 'retail_rate', label: 'Normal Price (KES)', read_only: 1, default: is_new ? 0 : (existing_item.retail_rate || aluminium_defaults.normal_price) },
			{ fieldtype: 'Currency', fieldname: 'retail_exclusive', label: 'Normal Exclusive', read_only: 1, default: is_new ? 0 : flt((existing_item.retail_rate || aluminium_defaults.normal_price) / 1.16) },
			{ fieldtype: 'Column Break' },
			{ fieldtype: 'Currency', fieldname: 'wholesale_rate', label: 'Mill Finished Price (KES)', read_only: 1, default: is_new ? 0 : (existing_item.wholesale_rate || aluminium_defaults.mill_finished_price) },
			{ fieldtype: 'Currency', fieldname: 'wholesale_exclusive', label: 'Mill Finished Exclusive', read_only: 1, default: is_new ? 0 : flt((existing_item.wholesale_rate || aluminium_defaults.mill_finished_price) / 1.16) },
			{ fieldtype: 'Column Break' },
			{ fieldtype: 'Currency', fieldname: 'special_rate', label: 'Special Price (KES)', read_only: 1, default: is_new ? 0 : (existing_item.special_rate || aluminium_defaults.special_price) },
			{ fieldtype: 'Currency', fieldname: 'special_exclusive', label: 'Special Exclusive', read_only: 1, default: is_new ? 0 : flt((existing_item.special_rate || aluminium_defaults.special_price) / 1.16) }
		]);
	} else {
		fields = fields.concat([
			{ fieldtype: 'Section Break', label: 'Pricing' },
			{ fieldtype: 'Currency', fieldname: 'retail_rate', label: 'Retail Rate (KES)', default: is_new ? 0 : existing_item.retail_rate },
			{ fieldtype: 'Currency', fieldname: 'retail_exclusive', label: 'Retail Exclusive', read_only: 1, default: is_new ? 0 : flt((existing_item.retail_rate || 0) / 1.16) },
			{ fieldtype: 'Column Break' },
			{ fieldtype: 'Currency', fieldname: 'wholesale_rate', label: 'Wholesale Rate (KES)', default: is_new ? 0 : existing_item.wholesale_rate },
			{ fieldtype: 'Currency', fieldname: 'wholesale_exclusive', label: 'Wholesale Exclusive', read_only: 1, default: is_new ? 0 : flt((existing_item.wholesale_rate || 0) / 1.16) },
			{ fieldtype: 'Column Break' },
			{ fieldtype: 'Currency', fieldname: 'special_rate', label: 'Special Rate (KES)', default: is_new ? 0 : existing_item.special_rate },
			{ fieldtype: 'Currency', fieldname: 'special_exclusive', label: 'Special Exclusive', read_only: 1, default: is_new ? 0 : flt((existing_item.special_rate || 0) / 1.16) }
		]);
	}

	let d = new frappe.ui.Dialog({
		title: is_new ? `Add New ${category} Item` : `Edit ${existing_item.item_code}`,
		fields: fields,
		primary_action_label: 'Save Item',
		primary_action: function(values) {
			let g_type = 'Ordinary';
			if (category === 'Laminated Glass') g_type = 'Laminated';
			else if (category === 'Ready Laminated Glass') g_type = 'Ready Laminated';
			else if (category === 'Toughened Glass') g_type = 'Toughened';

			let payload = {
				is_new: is_new,
				category: category,
				item_code: values.item_code || values.item_name,
				original_item_code: is_new ? (values.item_code || values.item_name) : existing_item.item_code,
				item_name: values.item_name,
				// Never saved for ordinary glass: it would print "Sheets" against per-sft rates.
				print_uom: is_ordinary_glass ? '' : (values.print_uom || ''),
				glass_type: g_type,
				retail_rate: values.retail_rate,
				wholesale_rate: values.wholesale_rate,
				special_rate: values.special_rate
			};

			if (is_aluminium) {
				payload.aluminium_rate_per_kg = values.aluminium_rate_per_kg;
				payload.aluminium_weight_per_length = values.aluminium_weight_per_length;
				payload.aluminium_price_factor = values.aluminium_price_factor;
			}

			frappe.call({
				method: 'crystal_alluminium_works.api.save_custom_item',
				args: { data: JSON.stringify(payload) },
				freeze: true,
				freeze_message: 'Saving Item...',
				callback: function(r) {
					if (!r.exc) {
						if (is_aluminium && flt(values.aluminium_price_factor)) {
							MI_ALUMINIUM_PRICE_FACTOR = flt(values.aluminium_price_factor);
						}
						frappe.show_alert({message: `Item Saved successfully`, indicator: 'green'});
						d.hide();
						load_category_tab(page, category);
					}
				}
			});
		}
	});

	d.show();

	if (is_aluminium) {
		let has_existing_inputs = is_new || flt(existing_item.aluminium_rate_per_kg || 0) || flt(existing_item.aluminium_weight_per_length || 0);
		const set_aluminium_price_fields = (prices) => {
			d.set_value('retail_rate', flt(prices.normal_price || 0));
			d.set_value('retail_exclusive', flt((prices.normal_price || 0) / 1.16));
			d.set_value('wholesale_rate', flt(prices.mill_finished_price || 0));
			d.set_value('wholesale_exclusive', flt((prices.mill_finished_price || 0) / 1.16));
			d.set_value('special_rate', flt(prices.special_price || 0));
			d.set_value('special_exclusive', flt((prices.special_price || 0) / 1.16));
		};
		const recalc_aluminium_prices = () => {
			let prices = get_aluminium_prices(
				d.get_value('aluminium_rate_per_kg') || 0,
				d.get_value('aluminium_weight_per_length') || 0,
				d.get_value('aluminium_price_factor') || 0
			);
			set_aluminium_price_fields(prices);
		};

		['aluminium_rate_per_kg', 'aluminium_weight_per_length', 'aluminium_price_factor'].forEach(fieldname => {
			if (d.fields_dict[fieldname] && d.fields_dict[fieldname].$input) {
				d.fields_dict[fieldname].$input.on('input', recalc_aluminium_prices);
			}
		});

		if (has_existing_inputs) {
			let existing_prices = {
				normal_price: existing_item.retail_rate || aluminium_defaults.normal_price,
				mill_finished_price: existing_item.wholesale_rate || aluminium_defaults.mill_finished_price,
				special_price: existing_item.special_rate || aluminium_defaults.special_price
			};
			set_aluminium_price_fields(existing_prices);
			setTimeout(recalc_aluminium_prices, 0);
		}
		return;
	}

	// Bind dynamic exclusive rate calculation
	const bind_exclusive_calc = (base_field, exclusive_field) => {
		if (d.fields_dict[base_field] && d.fields_dict[exclusive_field]) {
			d.fields_dict[base_field].$input.on('input', () => {
				let val = flt(d.get_value(base_field) || 0);
				d.set_value(exclusive_field, flt(val / 1.16));
			});
		}
	};

	bind_exclusive_calc('retail_rate', 'retail_exclusive');
	bind_exclusive_calc('wholesale_rate', 'wholesale_exclusive');
	bind_exclusive_calc('special_rate', 'special_exclusive');
}

function mi_mm_to_inches(mm) {
	mm = parseFloat(mm);
	if (isNaN(mm)) return '';
	return (mm / 25.4).toFixed(2);
}

function open_intervals_modal(page) {
	let active_category = $(page.body).find('.mi-tab.active').data('category');
	let default_interval_set = get_interval_set_for_category(active_category);
	let d = new frappe.ui.Dialog({
		title: 'Glass Dimension Intervals',
		fields: [
			{
				fieldtype: 'Select',
				fieldname: 'interval_set',
				label: 'Interval Set',
				options: `${MI_STANDARD_INTERVAL_SET}\n${MI_TOUGHENED_INTERVAL_SET}`,
				default: default_interval_set,
				reqd: 1
			},
			{ fieldtype: 'HTML', fieldname: 'grid' }
		],
		primary_action_label: 'Save Intervals',
		primary_action: function() {
			let data = [];
			d.$wrapper.find('.mi-interval-row').each(function() {
				let min = $(this).find('.min_mm').val();
				let max = $(this).find('.max_mm').val();
				let ft = $(this).find('.equivalent_ft').val();
				let inches_min = $(this).find('.equivalent_inches_min').val();
				let inches_max = $(this).find('.equivalent_inches_max').val();
				if (min && max && ft && inches_min && inches_max) {
					data.push({
						min_mm: min,
						max_mm: max,
						equivalent_ft: ft,
						equivalent_inches_min: inches_min,
						equivalent_inches_max: inches_max
					});
				}
			});

			frappe.call({
				method: 'crystal_alluminium_works.api.save_dimension_intervals',
				args: {
					intervals: JSON.stringify(data),
					interval_set: d.get_value('interval_set')
				},
				freeze: true,
				callback: function(r) {
					if (!r.exc) {
						frappe.show_alert({message: 'Intervals saved!', indicator: 'green'});
						d.hide();
					}
				}
			});
		}
	});

	function render_intervals_grid(intervals) {
		let rows = intervals && intervals.length
			? intervals
			: [{
				min_mm: 150,
				max_mm: 305,
				equivalent_ft: 1.0,
				equivalent_inches_min: 5.91,
				equivalent_inches_max: 12.0
			}];

		let html = `
			<div class="mi-intervals-scroll" style="max-height: 520px; overflow-y: auto; border: 1px solid var(--border-color); margin-bottom: 8px;">
			<table class="table table-bordered mi-intervals-table" style="margin-bottom: 0;">
				<thead>
					<tr>
						<th style="position: sticky; top: 0; background: var(--fg-color); z-index: 1;">Min (mm)</th>
						<th style="position: sticky; top: 0; background: var(--fg-color); z-index: 1;">Max (mm)</th>
						<th style="position: sticky; top: 0; background: var(--fg-color); z-index: 1;">Equivalent (ft)</th>
						<th style="position: sticky; top: 0; background: var(--fg-color); z-index: 1;">Min (in)</th>
						<th style="position: sticky; top: 0; background: var(--fg-color); z-index: 1;">Max (in)</th>
						<th style="position: sticky; top: 0; background: var(--fg-color); z-index: 1; width: 40px;"></th>
					</tr>
				</thead>
				<tbody>
		`;

		rows.forEach(i => {
			let minMm = i.min_mm || '';
			let maxMm = i.max_mm || '';
			let minInches = minMm !== '' ? mi_mm_to_inches(minMm) : (i.equivalent_inches_min || i.equivalent_inches || '');
			let maxInches = maxMm !== '' ? mi_mm_to_inches(maxMm) : (i.equivalent_inches_max || i.equivalent_inches || '');
			html += `
				<tr class="mi-interval-row">
					<td><input type="number" class="form-control min_mm" value="${minMm}"></td>
					<td><input type="number" class="form-control max_mm" value="${maxMm}"></td>
					<td><input type="number" step="0.5" class="form-control equivalent_ft" value="${i.equivalent_ft || ''}"></td>
					<td><input type="number" step="0.01" class="form-control equivalent_inches_min" value="${minInches}" readonly></td>
					<td><input type="number" step="0.01" class="form-control equivalent_inches_max" value="${maxInches}" readonly></td>
					<td style="text-align:center;"><button class="btn btn-xs btn-danger mi-del-row">✕</button></td>
				</tr>
			`;
		});

		html += `
				</tbody>
			</table>
			</div>
			<button class="btn btn-default btn-xs mi-add-row">+ Add Row</button>
		`;

		d.get_field('grid').$wrapper.html(html);
	}

	function load_interval_set(interval_set) {
		d.get_field('grid').$wrapper.html('<div style="padding:16px;color:var(--text-muted);">Loading intervals...</div>');
		frappe.call({
			method: 'crystal_alluminium_works.api.get_dimension_intervals',
			args: { interval_set: interval_set },
			callback: function(r) {
				render_intervals_grid(r.message || []);
			}
		});
	}

	d.show();
	load_interval_set(default_interval_set);

	d.fields_dict.interval_set.$input.on('change', function() {
		load_interval_set(d.get_value('interval_set'));
	});

	d.$wrapper.on('click', '.mi-add-row', function() {
		d.$wrapper.find('tbody').append(`
			<tr class="mi-interval-row">
				<td><input type="number" class="form-control min_mm"></td>
				<td><input type="number" class="form-control max_mm"></td>
				<td><input type="number" step="0.5" class="form-control equivalent_ft"></td>
				<td><input type="number" step="0.01" class="form-control equivalent_inches_min" readonly></td>
				<td><input type="number" step="0.01" class="form-control equivalent_inches_max" readonly></td>
				<td style="text-align:center;"><button class="btn btn-xs btn-danger mi-del-row">✕</button></td>
			</tr>
		`);
	});

	d.$wrapper.on('click', '.mi-del-row', function() {
		$(this).closest('tr').remove();
	});

	d.$wrapper.on('input', '.min_mm', function() {
		$(this).closest('tr').find('.equivalent_inches_min').val(mi_mm_to_inches($(this).val()));
	});

	d.$wrapper.on('input', '.max_mm', function() {
		$(this).closest('tr').find('.equivalent_inches_max').val(mi_mm_to_inches($(this).val()));
	});
}

function open_sheets_modal(page) {
	const FIXED_SHEET_SIZE = '1 x 1';

	function parse_sheet_size(size) {
		let parts = String(size || '')
			.split(/x/i)
			.map(part => (part || '').trim())
			.filter(Boolean);
		return {
			width: parts[0] || '',
			height: parts[1] || ''
		};
	}

	let d = new frappe.ui.Dialog({
		title: 'Glass Sheet Sizes',
		fields: [
			{ fieldtype: 'HTML', fieldname: 'grid' }
		],
		primary_action_label: 'Save Sheets',
		primary_action: function() {
			let rows = [];
			d.$wrapper.find('.mi-sheet-row').each(function() {
				let width = ($(this).find('.sheet_width').val() || '').trim();
				let height = ($(this).find('.sheet_height').val() || '').trim();
				let sft = $(this).find('.sheet_sft').val();
				if (width && height && sft) {
					rows.push({
						size: `${width} x ${height}`,
						sft: sft
					});
				}
			});

			frappe.call({
				method: 'crystal_alluminium_works.api.save_glass_sheet_configs',
				args: {
					rows: JSON.stringify(rows)
				},
				freeze: true,
				callback: function(r) {
					if (!r.exc) {
						frappe.show_alert({ message: 'Sheet sizes saved!', indicator: 'green' });
						d.hide();
					}
				}
			});
		}
	});

	function render_sheets_grid(rows) {
		let data = rows && rows.length ? rows : [{ size: '', sft: '' }];
		let html = `
			<div style="color:var(--text-muted);margin-bottom:12px;">
				Add the sheet size and its matching square foot value. Example size: <b>1220 x 1830</b>
			</div>
			<table class="table table-bordered mi-sheets-table">
				<thead>
					<tr>
						<th>Size</th>
						<th>SFT</th>
						<th style="width: 40px;"></th>
					</tr>
				</thead>
				<tbody>
		`;

		data.forEach(row => {
			let dimensions = parse_sheet_size(row.size);
			let is_fixed = row.size === FIXED_SHEET_SIZE;
			let disabled = is_fixed ? 'disabled' : '';
			html += `
				<tr class="mi-sheet-row ${is_fixed ? 'mi-sheet-row-fixed' : ''}">
					<td>
						<div style="display:flex;align-items:center;gap:8px;">
							<input type="number" class="form-control sheet_width" placeholder="1220" value="${frappe.utils.escape_html(dimensions.width)}" ${disabled}>
							<span style="font-weight:600;color:var(--text-muted);">x</span>
							<input type="number" class="form-control sheet_height" placeholder="1830" value="${frappe.utils.escape_html(dimensions.height)}" ${disabled}>
						</div>
					</td>
					<td><input type="number" step="0.01" class="form-control sheet_sft" value="${row.sft || ''}" ${disabled}></td>
					<td style="text-align:center;">
						${is_fixed
							? `<span class="text-muted" title="Permanent size, cannot be edited or removed">🔒</span>`
							: `<button class="btn btn-xs btn-danger mi-del-sheet-row">✕</button>`}
					</td>
				</tr>
			`;
		});

		html += `
				</tbody>
			</table>
			<button class="btn btn-default btn-xs mi-add-sheet-row">+ Add Row</button>
		`;

		d.get_field('grid').$wrapper.html(html);
	}

	function load_sheet_rows() {
		d.get_field('grid').$wrapper.html('<div style="padding:16px;color:var(--text-muted);">Loading sheet sizes...</div>');
		frappe.call({
			method: 'crystal_alluminium_works.api.get_glass_sheet_configs',
			callback: function(r) {
				render_sheets_grid(r.message || []);
			}
		});
	}

	d.show();
	load_sheet_rows();

	d.$wrapper.on('click', '.mi-add-sheet-row', function() {
		d.$wrapper.find('tbody').append(`
			<tr class="mi-sheet-row">
				<td>
					<div style="display:flex;align-items:center;gap:8px;">
						<input type="number" class="form-control sheet_width" placeholder="1220">
						<span style="font-weight:600;color:var(--text-muted);">x</span>
						<input type="number" class="form-control sheet_height" placeholder="1830">
					</div>
				</td>
				<td><input type="number" step="0.01" class="form-control sheet_sft"></td>
				<td style="text-align:center;"><button class="btn btn-xs btn-danger mi-del-sheet-row">✕</button></td>
			</tr>
		`);
	});

	d.$wrapper.on('click', '.mi-del-sheet-row', function() {
		$(this).closest('tr').remove();
	});
}

function get_hole_rate_fields() {
	let fields = [
		{ fieldtype: 'Section Break', label: 'Hole Rates' }
	];

	MI_HOLE_RATE_TYPES.forEach((type, index) => {
		if (index > 0) {
			fields.push({ fieldtype: 'Section Break' });
		}
		fields.push(
			{ fieldtype: 'Currency', fieldname: type.fieldname, label: `${type.label} Hole Rate`, reqd: 1, default: 0 },
			{ fieldtype: 'Column Break' },
			{ fieldtype: 'Currency', fieldname: `${type.fieldname}_exclusive`, label: `${type.label} Hole Exclusive`, read_only: 1, default: 0 }
		);
	});

	return fields;
}

function get_polish_rate_fields() {
	let fields = [
		{ fieldtype: 'Section Break', label: 'Polish Rates' }
	];

	MI_POLISH_RATE_TYPES.forEach((type, index) => {
		if (index > 0) {
			fields.push({ fieldtype: 'Section Break' });
		}
		fields.push(
			{ fieldtype: 'Currency', fieldname: type.fieldname, label: `${type.label} Polish Rate`, reqd: 1, default: 0 },
			{ fieldtype: 'Column Break' },
			{ fieldtype: 'Currency', fieldname: `${type.fieldname}_exclusive`, label: `${type.label} Polish Exclusive`, read_only: 1, default: 0 }
		);
	});

	return fields;
}

function get_notch_rate_fields() {
	let fields = [
		{ fieldtype: 'Section Break', label: 'Notch Rates' }
	];

	MI_NOTCH_RATE_TYPES.forEach((type, index) => {
		if (index > 0) {
			fields.push({ fieldtype: 'Section Break' });
		}
		fields.push(
			{ fieldtype: 'Currency', fieldname: type.fieldname, label: `${type.label} Notch Rate`, reqd: 1, default: 0 },
			{ fieldtype: 'Column Break' },
			{ fieldtype: 'Currency', fieldname: `${type.fieldname}_exclusive`, label: `${type.label} Notch Exclusive`, read_only: 1, default: 0 }
		);
	});

	return fields;
}

function get_sandblast_rate_fields() {
	return [
		{ fieldtype: 'Section Break', label: 'Sandblast Rates' },
		{ fieldtype: 'Currency', fieldname: 'sandblast_rate', label: 'Sandblast Rate (per sqft)', reqd: 1 },
		{ fieldtype: 'Column Break' },
		{ fieldtype: 'Currency', fieldname: 'sandblast_exclusive', label: 'Sandblast Exclusive', read_only: 1, default: 0 },
		{ fieldtype: 'Section Break' },
		{ fieldtype: 'Currency', fieldname: 'half_sandblast_rate', label: 'Half Sandblast Rate', read_only: 1, default: 0 },
		{ fieldtype: 'Column Break' },
		{ fieldtype: 'Currency', fieldname: 'half_sandblast_exclusive', label: 'Half Sandblast Exclusive', read_only: 1, default: 0 }
	];
}

function open_service_rates_modal(page) {
	let d = new frappe.ui.Dialog({
		title: 'Global Glass Service Rates',
		fields: [
			...get_polish_rate_fields(),
			...get_hole_rate_fields(),
			...get_notch_rate_fields(),
			...get_sandblast_rate_fields()
		],
		primary_action_label: 'Save Rates',
		primary_action: function(values) {
			let field_values = {
				polishing_rate: values.polishing_rate_4_6,
				hole_rate: values.hole_rate_5mm,
				notch_rate: values.notch_rate_standard,
				sandblast_rate: values.sandblast_rate
			};
			MI_POLISH_RATE_TYPES.forEach(type => {
				field_values[type.fieldname] = values[type.fieldname];
			});
			MI_HOLE_RATE_TYPES.forEach(type => {
				field_values[type.fieldname] = values[type.fieldname];
			});
			MI_NOTCH_RATE_TYPES.forEach(type => {
				field_values[type.fieldname] = values[type.fieldname];
			});

			frappe.call({
				method: 'frappe.client.set_value',
				args: {
					doctype: 'Glass Pricing Settings',
					name: 'Glass Pricing Settings',
					fieldname: field_values
				},
				freeze: true,
				callback: function(r) {
					if (!r.exc) {
						frappe.show_alert({message: 'Service Rates saved!', indicator: 'green'});
						d.hide();
					}
				}
			});
		}
	});

	d.show();
	d.set_message("Loading rates...");
	d.$wrapper.find('.modal-dialog').css('max-width', '900px');
	d.$wrapper.find('.modal-body').css({
		'max-height': '70vh',
		'overflow-y': 'auto'
	});

	// Bind dynamic exclusive rate calculation
	const bind_service_exclusive = (base_field, exclusive_field) => {
		if (d.fields_dict[base_field] && d.fields_dict[exclusive_field]) {
			d.fields_dict[base_field].$input.on('input', () => {
				let val = flt(d.get_value(base_field) || 0);
				d.set_value(exclusive_field, flt(val / 1.16));
			});
		}
	};
	bind_service_exclusive('sandblast_rate', 'sandblast_exclusive');
	MI_POLISH_RATE_TYPES.forEach(type => {
		bind_service_exclusive(type.fieldname, `${type.fieldname}_exclusive`);
	});
	MI_HOLE_RATE_TYPES.forEach(type => {
		bind_service_exclusive(type.fieldname, `${type.fieldname}_exclusive`);
	});
	MI_NOTCH_RATE_TYPES.forEach(type => {
		bind_service_exclusive(type.fieldname, `${type.fieldname}_exclusive`);
	});

	if (d.fields_dict.sandblast_rate && d.fields_dict.half_sandblast_rate) {
		d.fields_dict.sandblast_rate.$input.on('input', () => {
			let val = flt(d.get_value('sandblast_rate') || 0);
			let half_rate = flt(val / 2);
			d.set_value('half_sandblast_rate', half_rate);
			d.set_value('half_sandblast_exclusive', flt(half_rate / 1.16));
		});
	}

	frappe.call({
		method: 'frappe.client.get',
		args: { doctype: 'Glass Pricing Settings', name: 'Glass Pricing Settings' },
		callback: function(r) {
			if (d.clear_message) {
				d.clear_message();
			} else {
				d.hide_message(); // Fallback
			}
			
			if (r.message) {
				let values = {
					sandblast_rate: r.message.sandblast_rate || 0,
					sandblast_exclusive: flt((r.message.sandblast_rate || 0) / 1.16),
					half_sandblast_rate: flt((r.message.sandblast_rate || 0) / 2),
					half_sandblast_exclusive: flt(((r.message.sandblast_rate || 0) / 2) / 1.16)
				};
				MI_POLISH_RATE_TYPES.forEach(type => {
					let rate = r.message[type.fieldname];
					if (type.fieldname === 'polishing_rate_4_6' && (rate === undefined || rate === null || rate === '')) {
						rate = r.message.polishing_rate || 0;
					}
					values[type.fieldname] = rate || 0;
					values[`${type.fieldname}_exclusive`] = flt((rate || 0) / 1.16);
				});
				MI_HOLE_RATE_TYPES.forEach(type => {
					let rate = r.message[type.fieldname];
					if (type.fieldname === 'hole_rate_5mm' && (rate === undefined || rate === null || rate === '')) {
						rate = r.message.hole_rate || 0;
					}
					values[type.fieldname] = rate || 0;
					values[`${type.fieldname}_exclusive`] = flt((rate || 0) / 1.16);
				});
				MI_NOTCH_RATE_TYPES.forEach(type => {
					let rate = r.message[type.fieldname];
					if (type.fieldname === 'notch_rate_standard' && (rate === undefined || rate === null || rate === '')) {
						rate = r.message.notch_rate || 0;
					}
					values[type.fieldname] = rate || 0;
					values[`${type.fieldname}_exclusive`] = flt((rate || 0) / 1.16);
				});
				d.set_values(values);
			}
		},
		error: function(r) {
			if (d.clear_message) d.clear_message();
			console.log(r);
			// Fallback to 0 if the doctype hasn't been saved yet
			let values = {
				sandblast_rate: 0,
				sandblast_exclusive: 0,
				half_sandblast_rate: 0,
				half_sandblast_exclusive: 0
			};
			MI_POLISH_RATE_TYPES.forEach(type => {
				values[type.fieldname] = 0;
				values[`${type.fieldname}_exclusive`] = 0;
			});
			MI_HOLE_RATE_TYPES.forEach(type => {
				values[type.fieldname] = 0;
				values[`${type.fieldname}_exclusive`] = 0;
			});
			MI_NOTCH_RATE_TYPES.forEach(type => {
				values[type.fieldname] = 0;
				values[`${type.fieldname}_exclusive`] = 0;
			});
			d.set_values(values);
		}
	});
}

function open_aluminium_colors_modal(page) {
	let d = new frappe.ui.Dialog({
		title: 'Aluminium Colors',
		fields: [
			{ fieldtype: 'HTML', fieldname: 'grid' }
		],
		primary_action_label: 'Save Colors',
		primary_action: function() {
			let colors = [];
			let seen = new Set();
			let has_duplicate = false;

			// Each row carries the name it was loaded with (data-original), so the server can tell
			// an edited name (renamed, quotations follow it) from a removed one (refused while in
			// use) — see api.py save_aluminium_colors.
			d.$wrapper.find('.mi-color-row').each(function() {
				let $input = $(this).find('.mi-color-name');
				let color_name = ($input.val() || '').trim();
				let original = $input.attr('data-original') || '';
				if (!color_name) {
					if (original) colors.push({ original: original, color_name: '' });
					return;
				}

				let normalized = color_name.toLowerCase();
				if (seen.has(normalized)) {
					has_duplicate = true;
					return;
				}
				seen.add(normalized);
				colors.push({ original: original, color_name: color_name });
			});

			if (has_duplicate) {
				frappe.msgprint('Each aluminium color should only appear once.');
				return;
			}

			frappe.call({
				method: 'crystal_alluminium_works.api.save_aluminium_colors',
				args: { colors: JSON.stringify(colors) },
				freeze: true,
				freeze_message: 'Saving colors...',
				callback: function(r) {
					if (!r.exc) {
						frappe.show_alert({message: 'Aluminium colors saved!', indicator: 'green'});
						d.hide();
					}
				}
			});
		}
	});

	function render_colors_grid(colors) {
		let rows = colors && colors.length ? colors : [''];
		let html = `
			<div style="margin-bottom:12px;color:var(--text-muted);">
				Add the aluminium colors you want available in the system.
			</div>
			<table class="table table-bordered">
				<thead>
					<tr>
						<th>Color</th>
						<th style="width:40px;"></th>
					</tr>
				</thead>
				<tbody>
		`;

		rows.forEach(color => {
			html += `
				<tr class="mi-color-row">
					<td><input type="text" class="form-control mi-color-name" value="${frappe.utils.escape_html(color || '')}" data-original="${frappe.utils.escape_html(color || '')}" placeholder="e.g. Bronze"></td>
					<td style="text-align:center;"><button class="btn btn-xs btn-danger mi-del-color-row">✕</button></td>
				</tr>
			`;
		});

		html += `
				</tbody>
			</table>
			<button class="btn btn-default btn-xs mi-add-color-row">+ Add Color</button>
		`;

		d.get_field('grid').$wrapper.html(html);
	}

	d.show();
	d.get_field('grid').$wrapper.html('<div style="padding:16px;color:var(--text-muted);">Loading colours...</div>');

	frappe.call({
		method: 'crystal_alluminium_works.api.get_aluminium_colors',
		callback: function(r) {
			render_colors_grid(r.message || []);
		}
	});

	d.$wrapper.on('click', '.mi-add-color-row', function() {
		d.$wrapper.find('tbody').append(`
			<tr class="mi-color-row">
				<td><input type="text" class="form-control mi-color-name" placeholder="e.g. Champagne"></td>
				<td style="text-align:center;"><button class="btn btn-xs btn-danger mi-del-color-row">✕</button></td>
			</tr>
		`);
	});

	d.$wrapper.on('click', '.mi-del-color-row', function() {
		let $rows = d.$wrapper.find('.mi-color-row');
		if ($rows.length === 1) {
			$rows.find('.mi-color-name').val('');
			return;
		}
		$(this).closest('tr').remove();
	});
}

function get_manage_items_html() {
	return `
	<style>
		.mi-container {
			max-width: 100%;
			margin: 0 auto;
			padding: 20px 16px;
			font-family: var(--font-stack);
		}
		
		.mi-header {
			display: flex;
			justify-content: space-between;
			align-items: center;
			margin-bottom: 24px;
		}

		.mi-tabs {
			display: flex;
			gap: 8px;
			border-bottom: 1px solid var(--border-color);
			margin-bottom: 24px;
		}

		.mi-tab {
			padding: 12px 24px;
			cursor: pointer;
			font-weight: 600;
			color: var(--text-muted);
			border-bottom: 2px solid transparent;
			transition: all 0.2s;
		}

		.mi-tab:hover {
			color: var(--text-color);
			background: var(--subtle-fg);
			border-radius: 8px 8px 0 0;
		}

		.mi-tab.active {
			color: var(--primary);
			border-bottom-color: var(--primary);
		}

		.mi-table-card {
			background: var(--card-bg);
			border: 1px solid var(--border-color);
			border-radius: 12px;
			overflow: hidden;
		}

		.mi-table {
			width: 100%;
			border-collapse: collapse;
		}

		.mi-table thead th {
			padding: 12px 16px;
			font-size: 12px;
			font-weight: 600;
			color: var(--text-muted);
			text-transform: uppercase;
			letter-spacing: 0.5px;
			border-bottom: 1px solid var(--border-color);
			background: var(--subtle-fg);
		}

		.mi-table tbody tr:not(:last-child) td {
			border-bottom: 1px solid var(--border-color);
		}

		.mi-table tbody tr:hover {
			background: var(--subtle-fg);
		}
	</style>

	<div class="mi-container">
		<div class="mi-header">
			<h2 style="margin:0;font-weight:600;">Product Catalog</h2>
			<div style="display:flex; gap:8px;">
				<button class="btn btn-default mi-color-btn" style="display:none;">⚙️ Configure Color</button>
				<button class="btn btn-default mi-export-aluminium-btn" style="display:none;">Export Aluminium</button>
				<button class="btn btn-default mi-export-glass-btn" style="display:none;">Export Glass</button>
				<button class="btn btn-default mi-export-standard-btn" style="display:none;">Export Items</button>
				<button class="btn btn-default mi-config-btn" style="display:none;">⚙️ Configure Intervals</button>
				<button class="btn btn-default mi-sheets-btn" style="display:none;">⚙️ Configure Sheets</button>
				<button class="btn btn-default mi-service-btn" style="display:none;">⚙️ Configure Service Rates</button>
				<button class="btn btn-danger mi-mass-delete-btn" style="display:none;">Delete Selected</button>
				<button class="btn btn-primary mi-add-btn">+ Add New Item</button>
			</div>
		</div>

			<div class="mi-search-wrap" style="display:block; margin-bottom:16px;">
				<input
					type="text"
					class="form-control mi-search-input"
					placeholder="Search item name, item code, or product code..."
					style="max-width:360px;"
				>
			</div>

		<div class="mi-tabs">
			${get_visible_tabs().map((tab, index) => `
				<div class="mi-tab ${index === 0 ? 'active' : ''}" data-category="${tab.category}">${tab.label}</div>
			`).join('')}
		</div>

		<div class="mi-table-card">
			<table class="mi-table">
					<thead>
						<tr>
							<th style="width: 40px; text-align:center;"><input type="checkbox" class="mi-select-all"></th>
							<th>Item</th>
							<th>Product Code</th>
							<th class="mi-code-head">Item Code</th>
							<th>Stock</th>
							<th style="text-align:center;">UOM</th>
							<th class="mi-primary-price-head" style="text-align:right;">Retail Price</th>
							<th class="mi-price-lists-head" style="text-align:right;">Price Lists</th>
						<th style="text-align:center;">Actions</th>
					</tr>
				</thead>
				<tbody class="mi-table-body">
					<!-- Loaded via JS -->
				</tbody>
			</table>
			<div class="mi-more-bar" style="padding:10px 16px;display:flex;justify-content:space-between;align-items:center;gap:12px;font-size:13px;color:var(--text-muted);"></div>
			<div class="mi-sentinel" style="height:1px;"></div>
		</div>
	</div>
	`;
}
