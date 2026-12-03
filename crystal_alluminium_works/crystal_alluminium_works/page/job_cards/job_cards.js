frappe.pages['job-cards'].on_page_load = function(wrapper) {
	var page = frappe.ui.make_app_page({
		parent: wrapper,
		title: 'Job Cards',
		single_column: true
	});

	page.set_primary_action('New Job Card', function() {
		frappe.new_doc('CAW Job Card');
	});
	page.set_secondary_action('Back to Dashboard', function() {
		frappe.set_route('crystal-aluminium-wo');
	});

	wrapper.job_cards_page = page;
	$(page.body).html(get_job_cards_html());
	bind_job_cards_events(page);
	page.caw_skip_next_show = true;
	load_job_cards(page, 1);
};

// Reload when returning to this page (e.g. after converting a quotation in another page), keeping
// the current filters and page number. on_page_load already loaded the first view, so the show
// that immediately follows it is skipped.
frappe.pages['job-cards'].on_page_show = function(wrapper) {
	let page = wrapper.job_cards_page;
	if (!page) return;
	if (page.caw_skip_next_show) {
		page.caw_skip_next_show = false;
		return;
	}
	load_job_cards(page, 1);
};


function bind_job_cards_events(page) {
	let $body = $(page.body);

	$body.on('click', '.jc-list-apply', function() {
		load_job_cards(page, 1);
	});

	$body.on('keydown', '.jc-list-filters input', function(e) {
		if (e.key === 'Enter') {
			e.preventDefault();
			load_job_cards(page, 1);
		}
	});

	$body.on('click', '.jc-list-clear', function() {
		$body.find('[data-filter="search"]').val('');
		$body.find('[data-filter="status"]').val('All');
		load_job_cards(page, 1);
	});

	$body.on('change', '[data-filter="status"]', function() {
		load_job_cards(page, 1);
	});

	$body.on('click', '.jc-export-layout', function(e) {
		e.stopPropagation();
		let name = $(this).closest('.jc-row').attr('data-name');
		if (name) {
			window.open(frappe.urllib.get_full_url(
				`/api/method/crystal_alluminium_works.api.export_job_card_layout?name=${encodeURIComponent(name)}`
			), '_blank');
		}
	});

	$body.on('click', '.jc-row', function() {
		let name = $(this).attr('data-name');
		if (name) {
			frappe.set_route('job-card-detail', name);
		}
	});

	$body.on('click', '.jc-list-more', function() {
		let state = get_job_cards_state(page);
		load_job_cards(page, state.page + 1);
	});
}

function get_job_cards_state(page) {
	if (!page.job_cards_state) {
		page.job_cards_state = { page: 1, has_next: false, loading: false, total_count: 0, request_id: 0 };
	}
	return page.job_cards_state;
}

// Lazy loading: 30 job cards at a time; the next 30 are appended as the end of the list scrolls into view.
function load_job_cards(page, page_no) {
	page_no = page_no || 1;
	let state = get_job_cards_state(page);
	let append = page_no > 1;
	if (append && (state.loading || !state.has_next)) return;
	let request_id = ++state.request_id;
	state.loading = true;
	state.page = page_no;
	let $body = $(page.body);
	let $tbody = $body.find('.jc-list-body');
	let filters = {
		search: $body.find('[data-filter="search"]').val() || '',
		status: $body.find('[data-filter="status"]').val() || 'All',
		page: page_no,
		page_length: 30
	};

	if (append) {
		render_job_card_pagination(page);
	} else {
		state.has_next = false;
		$tbody.html('<tr><td colspan="9" style="padding:24px;text-align:center;color:var(--text-muted);">Loading job cards...</td></tr>');
	}

	frappe.call({
		method: 'crystal_alluminium_works.api.get_job_cards_page',
		args: filters,
		error: function() {
			if (request_id !== state.request_id) return;
			state.loading = false;
			render_job_card_pagination(page);
		},
		callback: function(r) {
			if (request_id !== state.request_id) return;
			state.loading = false;
			let message = r.message || {};
			let rows = message.rows || [];
			state.page = message.page || page_no;
			state.has_next = !!message.has_next;
			state.total_count = message.total_count || 0;

			if (!rows.length && !append) {
				$tbody.html('<tr><td colspan="9" style="padding:24px;text-align:center;color:var(--text-muted);">No job cards found.</td></tr>');
				$body.find('.jc-list-pagination').html('');
				return;
			}

			let html = rows.map(row => render_job_card_row(row)).join('');
			if (append) {
				$tbody.append(html);
			} else {
				$tbody.html(html);
			}
			render_job_card_pagination(page);
		}
	});
}

function render_job_card_row(row) {
	return `
		<tr class="jc-row" data-name="${frappe.utils.escape_html(row.name || '')}">
			<td style="font-weight:600;">${frappe.utils.escape_html(row.name || '')}</td>
			<td>${frappe.utils.escape_html(row.quotation || '-')}</td>
			<td>${frappe.utils.escape_html(row.customer_name || row.customer || '-')}</td>
			<td>${frappe.utils.escape_html(row.payment_option || '-')}</td>
			<td style="text-align:right;">${format_currency(row.quotation_amount || 0, 'KES')}</td>
			<td style="text-align:right;">${format_currency(row.payment_amount || 0, 'KES')}</td>
			<td style="text-align:right;font-weight:600;">${format_currency(row.balance_amount || 0, 'KES')}</td>
			<td>${render_job_card_status_pill(row.status)}</td>
			<td><button class="btn btn-default btn-xs jc-export-layout" title="Export the Glass Cut Size table as xlsx"><i class="fa fa-download"></i> Export</button></td>
		</tr>
	`;
}

function render_job_card_status_pill(status) {
	let label = status || 'Draft';
	let colors = get_job_card_status_colors(label);

	return `
		<span class="jc-status-pill" style="background:${colors.background}; color:${colors.text};">
			<span class="jc-status-dot" style="background:${colors.dot};"></span>
			${frappe.utils.escape_html(label)}
		</span>
	`;
}

function get_job_card_status_colors(status) {
	let palette = {
		'Draft': {
			background: '#fef3c7',
			text: '#b45309',
			dot: '#f59e0b'
		},
		'In Progress': {
			background: '#dbeafe',
			text: '#1d4ed8',
			dot: '#3b82f6'
		},
		'Completed': {
			background: '#dcfce7',
			text: '#166534',
			dot: '#22c55e'
		},
		'Cancelled': {
			background: '#fee2e2',
			text: '#b91c1c',
			dot: '#ef4444'
		}
	};

	return palette[status] || {
		background: 'var(--subtle-fg)',
		text: 'var(--text-color)',
		dot: 'var(--text-muted)'
	};
}

function render_job_card_pagination(page) {
	let state = get_job_cards_state(page);
	let shown = $(page.body).find('.jc-list-body tr[data-name]').length;
	let status = state.loading && shown
		? 'Loading more job cards...'
		: `Showing ${shown} of ${state.total_count || 0} job cards`;
	$(page.body).find('.jc-list-pagination').html(`
		<div style="display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap;">
			<div style="font-size:13px; color:var(--text-muted);">${status}</div>
			${state.has_next && !state.loading ? '<button class="btn btn-default btn-sm jc-list-more">Load more</button>' : ''}
		</div>
		<div class="jc-list-sentinel" style="height:1px;"></div>
	`);
	// The sentinel is re-created on every render, so watch the new one.
	if (window.CAWLazyList) {
		CAWLazyList.arm(page, {
			sentinel: '.jc-list-sentinel',
			can_load: () => state.has_next && !state.loading,
			load_next: () => load_job_cards(page, state.page + 1),
		});
	}
}

function get_job_cards_html() {
	return `
	<style>
		.jc-list-page { max-width: 100%; margin: 0 auto; padding: 24px 16px; }
		.jc-list-hero { margin-bottom: 24px; }
		.jc-list-hero h2 { margin: 0 0 6px; font-size: 24px; font-weight: 700; color: var(--heading-color); }
		.jc-list-hero p { margin: 0; font-size: 14px; color: var(--text-muted); }
		.jc-list-filters { padding: 18px; margin-bottom: 24px; background: var(--fg-color); border: 1px solid var(--border-color); border-radius: 8px; box-shadow: var(--shadow-xs); }
		.jc-list-filter-grid { display: grid; grid-template-columns: minmax(220px, 1fr) minmax(220px, 1fr) auto; align-items: end; gap: 16px; }
		.jc-list-filter-actions { display: flex; justify-content: flex-end; gap: 12px; white-space: nowrap; }
		.jc-list-table-wrap { background: var(--fg-color); border: 1px solid var(--border-color); border-radius: 8px; overflow: hidden; box-shadow: var(--shadow-xs); }
		.jc-list-table-scroller { height: 660px; overflow: auto; }
		.jc-list-table { width: 100%; min-width: 980px; border-collapse: separate; border-spacing: 0; }
		.jc-list-table th { position: sticky; top: 0; z-index: 2; padding: 12px 12px; font-size: 12px; font-weight: 600; color: var(--text-muted); text-transform: uppercase; text-align: left; letter-spacing: 0.5px; background: var(--subtle-fg); border-bottom: 1px solid var(--border-color); white-space: nowrap; }
		.jc-list-table td { padding: 12px 12px; font-size: 13px; color: var(--text-color); vertical-align: middle; white-space: nowrap; }
		.jc-list-table tbody tr { cursor: pointer; }
		.jc-list-table tbody tr:hover { background: var(--subtle-fg); }
		.jc-list-table tbody tr:not(:last-child) td { border-bottom: 1px solid var(--border-color); }
		.jc-status-pill { display:inline-flex; align-items:center; gap:6px; padding:4px 10px; border-radius:999px; font-size:12px; font-weight:700; line-height:1.2; white-space:nowrap; }
		.jc-status-dot { width:8px; height:8px; border-radius:50%; flex:0 0 auto; }
		.jc-list-pagination { padding: 16px 18px; border-top: 1px solid var(--border-color); text-align: center; }
		@media (max-width: 767px) { .jc-list-filter-grid { grid-template-columns: 1fr; } .jc-list-filter-actions { justify-content: flex-start; } }
	</style>

	<div class="jc-list-page">
		<div class="jc-list-hero">
			<h2>Job Cards</h2>
		</div>

		<div class="jc-list-filters">
			<div class="jc-list-filter-grid">
				<div>
					<label class="form-label">Search</label>
					<input type="text" class="form-control" data-filter="search" placeholder="Job card, quotation, customer">
				</div>
				<div>
					<label class="form-label">Status</label>
					<select class="form-control" data-filter="status">
						<option>All</option>
						<option>Draft</option>
						<option>In Progress</option>
						<option>Completed</option>
						<option>Cancelled</option>
					</select>
				</div>
				<div class="jc-list-filter-actions">
					<button class="btn btn-default jc-list-clear">Clear</button>
					<button class="btn btn-primary jc-list-apply">Apply Filters</button>
				</div>
			</div>
		</div>

		<div class="jc-list-table-wrap">
			<div class="jc-list-table-scroller">
				<table class="jc-list-table">
					<thead>
						<tr>
							<th>Job Card</th>
							<th>Quotation</th>
							<th>Customer</th>
							<th>Payment Option</th>
							<th style="text-align:right;">Quotation Amount</th>
							<th style="text-align:right;">Payment</th>
							<th style="text-align:right;">Balance</th>
							<th>Status</th>
							<th>Export</th>
						</tr>
					</thead>
					<tbody class="jc-list-body">
						<tr><td colspan="9" style="padding:24px;text-align:center;color:var(--text-muted);">Loading job cards...</td></tr>
					</tbody>
				</table>
			</div>
			<div class="jc-list-pagination"></div>
		</div>
	</div>
	`;
}
