// Small count on the sidebar's "Account Approvals" item (and its "Customers" section): customers waiting
// for a decision — an application ready to approve, documents to check, or a one-time override request.
(function () {
	const NS = ".cawApprovalBadge";
	let count = 0;

	function paint() {
		$(".caw-approval-badge").remove();
		if (!count) return;
		const badge = `<span class="caw-approval-badge" title="${count} customer(s) waiting for a decision">${count}</span>`;
		$('.body-sidebar [data-id="Account Approvals"] > .standard-sidebar-item .sidebar-item-label').after(badge);
		// The Customers section only carries the count while it is collapsed; once it is open the
		// Account Approvals item inside it shows the count.
		const $section = $('.body-sidebar [data-id="Customers"]');
		const collapsed = $section.find(".nested-container").first().hasClass("hidden");
		if (collapsed) $section.find("> .standard-sidebar-item .sidebar-item-label").after(badge);
	}

	function refresh() {
		if (!frappe.session || frappe.session.user === "Guest") return;
		frappe.xcall("crystal_alluminium_works.customer_documents.get_awaiting_approval_count")
			.then((n) => { count = cint(n); paint(); })
			.catch(() => {});
	}

	if (!document.getElementById("caw-approval-badge-style")) {
		$("<style id='caw-approval-badge-style'>.caw-approval-badge{display:inline-block;min-width:18px;margin-left:8px;padding:0 6px;border-radius:9px;background:#e74c3c;color:#fff;font-size:11px;font-weight:600;line-height:18px;text-align:center;}</style>").appendTo("head");
	}

	// Pages call this after anything that changes the queue (check a document, approve an account).
	window.CAWApprovalBadge = { refresh: refresh };

	$(document)
		.off(NS)
		.on(`sidebar_setup${NS} page-change${NS}`, function () {
			paint();
			setTimeout(paint, 300);
			refresh();
		});
	// Opening or closing the section changes where the count belongs.
	$(document).on(`click${NS}`, '.body-sidebar [data-id="Customers"] > .standard-sidebar-item', function () {
		setTimeout(paint, 50);
	});
	if (frappe.realtime) frappe.realtime.on('caw_approvals_changed', refresh);
	setInterval(refresh, 60000);
	$(function () { setTimeout(refresh, 1500); });
})();
