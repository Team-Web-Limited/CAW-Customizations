// Shared lazy loading for list pages. A page renders a 1px sentinel under its list; when the
// sentinel comes within 300px of the viewport, load_next() fetches the next server page. The
// sentinel is re-created on every render, so the page calls arm() again each time.
//
//   CAWLazyList.arm(page, {
//     sentinel: '.si-list-sentinel',      // selector inside page.body
//     root: '.pay-table-scroll',          // optional: the list's own scroll box (omit to use the window)
//     can_load: () => state.has_next && !state.loading,
//     load_next: () => load_sales_invoices(page, state.page + 1),
//   });
window.CAWLazyList = {
	arm: function (page, opts) {
		let key = '_caw_lazy_' + (opts.key || 'list');
		if (page[key]) {
			page[key].disconnect();
			page[key] = null;
		}
		let sentinel = $(page.body).find(opts.sentinel)[0];
		let root = opts.root ? $(page.body).find(opts.root)[0] : null;
		if (!sentinel || !('IntersectionObserver' in window)) return;
		// observe() reports the initial state straight away, so a tall screen keeps filling until the
		// sentinel is pushed out of view.
		page[key] = new IntersectionObserver(function (entries) {
			if (entries.some(function (e) { return e.isIntersecting; }) && opts.can_load()) {
				opts.load_next();
			}
		}, { root: root || null, rootMargin: '300px 0px' });
		page[key].observe(sentinel);
	},
};
