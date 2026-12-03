// Account Approvals follows the internal flow of a credit account:
//   Sales collects the documents  ->  Accounts checks them  ->  an Admin approves the account.
// The three tiles at the top are the overview and the tabs at once: how many items sit at each step,
// and a click shows them. One-time limit / overdue override requests are decided on the customer's page
// in Customer Manager, not here.
// Data: customer_documents.get_approvals_overview. It returns the three tab counts and one page (30) of
// the open tab's rows; the next 30 are appended as the end of the list scrolls into view.
frappe.pages['account-approvals'].on_page_load = function (wrapper) {
	let page = frappe.ui.make_app_page({
		parent: wrapper,
		title: 'Account Approvals',
		single_column: true,
	});
	wrapper.account_approvals_page = page;
	page.aa_tab = null;           // chosen by the user; otherwise the first step with work waiting
	page.aa_open = {};            // customers whose document list is expanded

	page.set_secondary_action('Refresh', () => load_account_approvals(page));
	$(page.body).html(`
		<style>
			.aa-page { max-width: 1200px; margin: 0 auto; padding: 20px 16px; }
			.aa-tiles { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 20px; }
			.aa-tile { text-align: left; background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 10px; padding: 14px 16px; cursor: pointer; position: relative; }
			.aa-tile:hover { border-color: var(--gray-500); }
			.aa-tile.active { border-color: #111; box-shadow: 0 0 0 1px #111; }
			.aa-tile-step { font-size: 11px; text-transform: uppercase; letter-spacing: .04em; color: var(--text-muted); }
			.aa-tile-count { font-size: 28px; font-weight: 700; line-height: 1.2; color: var(--heading-color); }
			.aa-tile-count.alert { color: var(--red-600); }
			.aa-tile-label { font-size: 13px; font-weight: 600; }
			.aa-tile-sub { font-size: 12px; color: var(--text-muted); min-height: 16px; }
			.aa-tile-sub.bad { color: var(--red-600); }
			@media (max-width: 700px) { .aa-tiles { grid-template-columns: 1fr; } }
			.aa-card { background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 10px; padding: 16px 18px; margin-bottom: 12px; }
			.aa-card-top { display: flex; justify-content: space-between; gap: 16px; flex-wrap: wrap; }
			.aa-name { font-size: 16px; font-weight: 700; }
			.aa-name a { color: var(--heading-color); }
			.aa-ask { text-align: right; }
			.aa-ask-main { font-size: 18px; font-weight: 700; }
			.aa-facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px 16px; margin: 14px 0; }
			.aa-fact-label { font-size: 11px; text-transform: uppercase; letter-spacing: .03em; color: var(--text-muted); }
			.aa-fact-value { font-size: 13px; font-weight: 600; }
			.aa-actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
			.aa-link { background: none; border: none; padding: 0; color: var(--text-muted); font-size: 12px; cursor: pointer; }
			.aa-link:hover { color: var(--heading-color); text-decoration: underline; }
			.aa-docs-list { margin-top: 12px; border-top: 1px solid var(--border-color); }
			.aa-doc-row { display: flex; justify-content: space-between; gap: 12px; padding: 7px 0; border-bottom: 1px solid var(--border-color); font-size: 13px; }
			.aa-doc-row:last-child { border-bottom: none; }
			.aa-pill { display: inline-block; padding: 1px 9px; border-radius: 10px; font-size: 11px; font-weight: 600; background: var(--gray-100); color: var(--gray-700); }
			.aa-pill.good { background: #e9f8ef; color: #1e8449; }
			.aa-pill.warn { background: #fff4e0; color: #b9770e; }
			.aa-pill.bad { background: #fdecea; color: #c0392b; }
			.aa-muted { color: var(--text-muted); font-size: 12px; }
			.aa-bad { color: var(--red-600); font-weight: 600; }
			.aa-row { display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap; padding: 12px 16px; background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 10px; margin-bottom: 8px; }
			.aa-empty { text-align: center; padding: 36px 16px; color: var(--text-muted); }
		</style>
		<div class="aa-page">
			<div class="aa-tiles"></div>
			<div class="aa-content"></div>
		</div>
	`);

	let $body = $(page.body);
	$body.on('click', '[data-tab]', function () {
		page.aa_tab = $(this).attr('data-tab');
		load_account_approvals(page);
	});
	$body.on('click', '.aa-load-more', function () {
		load_account_approvals(page, (page.aa_state || {}).page + 1);
	});
	$body.on('click', '[data-toggle-docs]', function () {
		let customer = $(this).attr('data-toggle-docs');
		page.aa_open[customer] = !page.aa_open[customer];
		render_account_approvals(page);
	});
	$body.on('click', '[data-approve-account]', function () {
		approve_application(page, $(this).attr('data-approve-account'));
	});
	$body.on('click', '[data-decline-account]', function () {
		decline_application(page, $(this).attr('data-decline-account'));
	});
	$body.on('click', '[data-check-doc]', function () {
		check_document(page, $(this).attr('data-check-doc'), $(this).attr('data-customer'));
	});
	$body.on('click', '[data-reject-doc]', function () {
		reject_document(page, $(this).attr('data-reject-doc'));
	});
	$body.on('click', '[data-view-doc]', function (e) {
		e.preventDefault();
		CAWDocViewer.open($(this).attr('data-view-doc'), $(this).attr('data-title'));
	});
	$body.on('click', '[data-open-customer]', function (e) {
		e.preventDefault();
		frappe.set_route('customer-manager', $(this).attr('data-open-customer'));
	});
};

// Live: an upload, approval or decision anywhere reloads the stages here.
if (!window.caw_aa_realtime) {
	window.caw_aa_realtime = true;
	frappe.realtime.on('caw_approvals_changed', function () {
		let wrapper = frappe.pages['account-approvals'];
		let page = wrapper && wrapper.account_approvals_page;
		if (page && $(page.body).is(':visible')) load_account_approvals(page);
		else if (window.CAWApprovalBadge) window.CAWApprovalBadge.refresh();
	});
}

frappe.pages['account-approvals'].on_page_show = function (wrapper) {
	if (wrapper.account_approvals_page) {
		load_account_approvals(wrapper.account_approvals_page);
	}
};

function aa_text(value) {
	return frappe.utils.escape_html(value === null || value === undefined || value === '' ? '-' : String(value));
}
function aa_attr(value) { return frappe.utils.escape_html(value || ''); }
function aa_money(value) { return format_currency(value || 0); }
function aa_date(value) { return value ? frappe.datetime.str_to_user(value) : '-'; }

// Page 1 (re)loads the open tab and its counts; later pages append rows to it. An unchosen tab is
// picked by the server: the first step with work waiting, nearest the decision first.
async function load_account_approvals(page, page_no) {
	page_no = page_no || 1;
	let state = page.aa_state = page.aa_state || { page: 1, has_next: false, loading: false, request_id: 0, total_count: 0 };
	let append = page_no > 1;
	if (append && (state.loading || !state.has_next)) return;
	let request_id = ++state.request_id;
	state.loading = true;
	let $content = $(page.body).find('.aa-content');
	if (!page.aa_data) $content.html('<div class="aa-empty">Loading...</div>');
	if (append) render_account_approvals(page);

	let result;
	try {
		result = (await frappe.xcall('crystal_alluminium_works.customer_documents.get_approvals_overview', {
			tab: page.aa_tab || 'auto',
			page: page_no,
			page_length: 30,
		})) || {};
	} catch (e) {
		if (request_id === state.request_id) {
			state.loading = false;
			if (page.aa_data) render_account_approvals(page);
		}
		throw e;
	}
	if (request_id !== state.request_id) return;
	state.loading = false;
	state.page = result.page || page_no;
	state.has_next = !!result.has_next;
	state.total_count = result.total_count || 0;
	page.aa_tab = result.tab;
	page.aa_rows = append ? (page.aa_rows || []).concat(result.rows || []) : (result.rows || []);
	page.aa_data = result;
	if (window.CAWApprovalBadge) window.CAWApprovalBadge.refresh();
	render_account_approvals(page);
}

function render_account_approvals(page) {
	let d = page.aa_data || {};
	let c = d.counts || {};
	let rows = page.aa_rows || [];
	let tiles = [
		{ key: 'sales', step: '1 · Sales', label: 'Collecting documents', count: c.sales || 0,
		  sub: c.late ? `${c.late} past the deadline` : (c.sales ? 'Within the deadline' : ''), bad: !!c.late },
		{ key: 'docs', step: '2 · Accounts', label: 'Documents to approve', count: c.docs || 0,
		  sub: c.docs ? 'All uploaded, waiting for approval' : 'Opens once Sales has all documents', locked: !c.docs },
		{ key: 'ready', step: '3 · Admin', label: 'Ready to approve', count: c.ready || 0,
		  sub: c.ready ? (d.is_admin ? 'Your decision' : 'Waiting for an Admin') : '', alert: (c.ready || 0) > 0 },
	];
	$(page.body).find('.aa-tiles').html(tiles.map(t => `
		<button type="button" class="aa-tile ${page.aa_tab === t.key ? 'active' : ''}" data-tab="${t.key}"${t.locked ? ' disabled style="opacity:.55;cursor:not-allowed;"' : ''}>
			<div class="aa-tile-step">${t.step}</div>
			<div class="aa-tile-count ${t.alert ? 'alert' : ''}">${t.count}</div>
			<div class="aa-tile-label">${t.label}</div>
			<div class="aa-tile-sub ${t.bad ? 'bad' : ''}">${t.sub || ''}</div>
		</button>`).join(''));

	let html = '';
	if (page.aa_tab === 'ready') html = aa_ready_html(page, rows);
	else if (page.aa_tab === 'docs') html = aa_docs_html(page, rows);
	else html = aa_sales_html(page, rows);

	let state = page.aa_state || {};
	if (rows.length) {
		let status = state.loading ? 'Loading more...' : `Showing ${rows.length} of ${state.total_count || rows.length}`;
		html += `<div class="aa-muted" style="display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px 4px;">
			<span>${status}</span>
			${state.has_next && !state.loading ? '<button class="btn btn-default btn-sm aa-load-more">Load more</button>' : ''}
		</div><div class="aa-sentinel" style="height:1px;"></div>`;
	}
	$(page.body).find('.aa-content').html(html);

	// The sentinel is re-created on every render, so watch the new one.
	if (window.CAWLazyList) {
		CAWLazyList.arm(page, {
			sentinel: '.aa-sentinel',
			can_load: () => state.has_next && !state.loading,
			load_next: () => load_account_approvals(page, state.page + 1),
		});
	}
}

// ── Step 3: ready to approve ─────────────────────────────────────────────────────────────────
function aa_doc_state_pill(doc) {
	let tone = { Checked: 'good', Approved: 'good', 'Pending review': 'warn', Rejected: 'bad', 'Not uploaded': 'bad' }[doc.status] || '';
	return `<span class="aa-pill ${tone}">${aa_text(doc.status)}</span>`;
}

function aa_docs_list_html(a) {
	return `<div class="aa-docs-list">${a.documents.map(doc => `
		<div class="aa-doc-row">
			<div>${aa_text(doc.document_type)}${doc.required ? '' : ' <span class="aa-muted">(optional)</span>'}
				${doc.pin_on_document ? `<span class="aa-muted"> · PIN ${aa_text(doc.pin_on_document)}</span>` : ''}
				${doc.expiry_date ? `<span class="aa-muted"> · expires ${aa_text(aa_date(doc.expiry_date))}</span>` : ''}
				${doc.status === 'Rejected' && doc.rejection_reason ? `<div class="aa-bad">${aa_text(doc.rejection_reason)}</div>` : ''}</div>
			<div style="white-space:nowrap;">
				${doc.checked_by ? `<span class="aa-muted">${aa_text(doc.checked_by)} · ${aa_text(aa_date(doc.checked_on))}</span> ` : ''}
				${aa_doc_state_pill(doc)}
				${doc.file ? ` <a href="#" data-view-doc="${aa_attr(doc.file)}" data-title="${aa_attr(a.customer_name + ' · ' + doc.document_type)}">View</a>` : ''}
			</div>
		</div>`).join('')}</div>`;
}

function aa_application_facts(a) {
	let fact = (label, value, cls) => `<div><div class="aa-fact-label">${label}</div><div class="aa-fact-value ${cls || ''}">${value}</div></div>`;
	return `<div class="aa-facts">
		${fact('KRA PIN', aa_text(a.tax_id) + (a.pin_ok === false ? ' <span class="aa-pill bad">≠ certificate</span>' : (a.pin_ok ? ' <span class="aa-pill good">matches</span>' : '')))}
		${fact('Entity', aa_text(a.entity_type))}
		${fact('Introduced by', aa_text(a.introduced_by))}
		${fact('Customer since', aa_text(aa_date(a.customer_since)))}
		${fact('Billed to date', a.billed_count ? `${aa_money(a.billed_total)} <span class="aa-muted">(${a.billed_count} invoices)</span>` : 'Nothing invoiced yet')}
		${fact('Owes now', aa_money(a.outstanding), a.outstanding ? '' : '')}
		${fact('Overdue', a.overdue ? aa_money(a.overdue) : 'None', a.overdue ? 'aa-bad' : '')}
	</div>`;
}

function aa_ready_html(page, apps) {
	if (!apps.length) return '<div class="aa-empty">No applications are waiting for approval.</div>';
	let is_admin = !!(page.aa_data || {}).is_admin;
	return apps.map(a => {
		let open = !!page.aa_open[a.customer];
		let checked = a.documents.filter(x => x.required && ['Checked', 'Approved'].includes(x.status));
		let last_check = checked.map(x => x.checked_on).filter(Boolean).sort().pop();
		return `
		<div class="aa-card">
			<div class="aa-card-top">
				<div>
					<div class="aa-name"><a href="#" data-open-customer="${aa_attr(a.customer)}">${aa_text(a.customer_name)}</a></div>
					<div class="aa-muted">Applied by ${aa_text(a.started_by)} · documents complete${last_check ? ' ' + aa_text(aa_date(last_check)) : ''}</div>
				</div>
				<div class="aa-ask">
					<div class="aa-fact-label">Asking for</div>
					<div class="aa-ask-main">${aa_text(a.requested_term)} · ${a.requested_limit ? aa_money(a.requested_limit) : 'no limit set'}</div>
				</div>
			</div>
			${aa_application_facts(a)}
			<div class="aa-actions">
				${is_admin
					? `<button class="btn btn-sm btn-primary" data-approve-account="${aa_attr(a.customer)}">Approve…</button>
					   <button class="btn btn-sm btn-default" data-decline-account="${aa_attr(a.customer)}">Decline</button>`
					: '<span class="aa-muted">Only an Admin can approve this account.</span>'}
				<button type="button" class="aa-link" data-toggle-docs="${aa_attr(a.customer)}">${open ? 'Hide' : 'Show'} documents (${checked.length} checked)</button>
			</div>
			${open ? aa_docs_list_html(a) : ''}
		</div>`;
	}).join('');
}

// ── Step 2: documents for Accounts to check ──────────────────────────────────────────────────
function aa_docs_html(page, docs) {
	if (!docs.length) return '<div class="aa-empty">No documents are waiting for approval. A customer appears here once Sales has uploaded every required document.</div>';
	return docs.map(d => {
		let pin = d.pin_on_document
			? `<div class="aa-muted">PIN ${aa_text(d.pin_on_document)} ${d.pin_match === false ? `<span class="aa-pill bad">account has ${aa_text(d.account_pin)}</span>` : (d.pin_match ? '<span class="aa-pill good">matches</span>' : '')}</div>`
			: '';
		return `<div class="aa-row">
			<div>
				<div><b><a href="#" data-open-customer="${aa_attr(d.customer)}">${aa_text(d.customer_name)}</a></b> · ${aa_text(d.document_type)}</div>
				${pin}
				<div class="aa-muted">Uploaded by ${aa_text(d.uploaded_by)} · ${aa_text(aa_date(d.uploaded_on))}${d.expiry_date ? ` · expires ${aa_text(aa_date(d.expiry_date))}` : ''}</div>
			</div>
			<div class="aa-actions">
				${d.file ? `<button class="btn btn-xs btn-default" data-view-doc="${aa_attr(d.file)}" data-title="${aa_attr(d.customer_name + ' · ' + d.document_type)}">View</button>` : ''}
				<button class="btn btn-xs btn-primary" data-check-doc="${aa_attr(d.name)}" data-customer="${aa_attr(d.customer)}">Approve</button>
				<button class="btn btn-xs btn-default" data-reject-doc="${aa_attr(d.name)}">Reject</button>
			</div>
		</div>`;
	}).join('');
}

// ── Step 1: still with Sales ─────────────────────────────────────────────────────────────────
function aa_sales_html(page, apps) {
	if (!apps.length) return '<div class="aa-empty">No applications are waiting on Sales.</div>';
	return apps.map(a => {
		let rejected = a.documents.filter(x => x.required && x.status === 'Rejected').map(x => x.document_type);
		let absent = a.documents.filter(x => x.required && x.status === 'Not uploaded').map(x => x.document_type);
		let done = a.required_total - a.missing.length;
		let uploaded = a.documents.filter(x => x.required && !['Not uploaded', 'Rejected'].includes(x.status)).length;
		return `<div class="aa-row">
			<div>
				<div><b><a href="#" data-open-customer="${aa_attr(a.customer)}">${aa_text(a.customer_name)}</a></b>
					<span class="aa-muted"> · ${aa_text(a.requested_term)}${a.requested_limit ? ' · ' + aa_money(a.requested_limit) : ''} · ${aa_text(a.started_by)}</span></div>
				<div class="aa-muted"><b>${uploaded} of ${a.required_total}</b> uploaded · ${done} approved${absent.length ? ` · not uploaded: ${aa_text(absent.join(', '))}` : ''}</div>
				${rejected.length ? `<div class="aa-bad">Rejected, to re-upload: ${aa_text(rejected.join(', '))}</div>` : ''}
			</div>
			<div class="${a.late ? 'aa-bad' : 'aa-muted'}" style="text-align:right;">Due ${aa_text(aa_date(a.due_on))}${a.late ? '<div>past the deadline</div>' : ''}</div>
		</div>`;
	}).join('');
}

// ── Decisions on a credit application ────────────────────────────────────────────────────────
function approve_application(page, customer) {
	let data = page.aa_data || {};
	let a = (page.aa_rows || []).find(x => x.customer === customer);
	if (!a) return;
	let dialog = new frappe.ui.Dialog({
		title: `Approve ${a.customer_name}`,
		fields: [
			{ fieldtype: 'HTML', options: `<p class="text-muted">Asked for <b>${aa_text(a.requested_term)}</b> with a limit of <b>${a.requested_limit ? aa_money(a.requested_limit) : 'none'}</b>. Change either below if you are approving something different.</p>` },
			...CAWTerms.fields('term', data.terms, a.requested_term || '', {}),
			{ fieldtype: 'Currency', fieldname: 'limit', label: 'Account Limit', default: a.requested_limit || 0, reqd: 1 },
			{ fieldtype: 'Small Text', fieldname: 'reason', label: 'Note for the account history' }
		],
		primary_action_label: 'Approve Account',
		primary_action(values) {
			let term = CAWTerms.resolve(values, 'term');
			if (term === null) return;
			frappe.call({
				method: 'crystal_alluminium_works.customer_documents.approve_credit_account',
				args: { customer: customer, term: term, limit: values.limit, reason: values.reason || '' },
				freeze: true,
				callback: () => {
					dialog.hide();
					frappe.show_alert({ message: `${a.customer_name} approved`, indicator: 'green' });
					load_account_approvals(page);
				}
			});
		}
	});
	dialog.show();
}

function decline_application(page, customer) {
	let a = (page.aa_rows || []).find(x => x.customer === customer);
	frappe.prompt(
		{ fieldtype: 'Small Text', fieldname: 'reason', label: 'Why is the application declined?', reqd: 1,
		  description: 'The account stays Active on Payment must clear. The documents stay on file and Sales can apply again.' },
		(values) => frappe.call({
			method: 'crystal_alluminium_works.customer_documents.decline_credit_application',
			args: { customer: customer, reason: values.reason },
			freeze: true,
			callback: () => {
				frappe.show_alert({ message: 'Application declined', indicator: 'orange' });
				load_account_approvals(page);
			}
		}),
		`Decline ${a ? a.customer_name : 'application'}`,
		'Decline'
	);
}

// ── Document checks ──────────────────────────────────────────────────────────────────────────
function check_document(page, name, customer) {
	frappe.xcall('crystal_alluminium_works.customer_documents.check_certificate_pin', { name: name }).then(check => {
		if (check && check.match === false) {
			// A PIN that disagrees with the account needs the fix-or-reject choices on the customer's page.
			frappe.msgprint(`The PIN on this certificate (<b>${aa_text(check.certificate_pin)}</b>) doesn't match the account's (<b>${aa_text(check.account_pin)}</b>). Open the customer to correct one of them.`);
			return;
		}
		return frappe.xcall('crystal_alluminium_works.customer_documents.review_customer_document', { name: name, approve: 1 })
			.then(() => load_account_approvals(page));
	});
}

function reject_document(page, name) {
	frappe.prompt(
		{ fieldtype: 'Small Text', fieldname: 'reason', label: 'Why is it rejected? (Sales will see this)', reqd: 1 },
		(values) => frappe.xcall('crystal_alluminium_works.customer_documents.review_customer_document', { name: name, approve: 0, reason: values.reason })
			.then(() => load_account_approvals(page)),
		'Reject Document',
		'Reject'
	);
}
