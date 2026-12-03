app_name = "crystal_alluminium_works"
app_title = "Crystal Alluminium Works"
app_publisher = "Venum"
app_description = "Crystal Alluminium Works App"
app_email = "admin@example.com"
app_license = "mit"

# Apps
# ------------------

# required_apps = []
fixtures = [
	# Workspace commented out — replaced by custom Page
	# {"dt": "Workspace", "filters": [["name", "in", ["Crystal Alluminium Works"]]]},
	{"dt": "Desktop Icon", "filters": [["name", "in", ["Crystal Alluminium Works"]]]},
	{"dt": "Custom Field", "filters": [["module", "in", ["Crystal Alluminium Works"]]]},
	{"dt": "Letter Head", "filters": [["name", "in", ["Company Letterhead"]]]},
	{"dt": "Sales Taxes and Charges Template", "filters": [["name", "in", ["Kenya Tax - CAW"]]]},
	{
		"dt": "Print Format",
		"filters": [
			[
				"name",
				"in",
				[
					"Crystal Quotation",
					"Crystal Sales Invoice",
					"Crystal Credit Note",
					"Crystal Sales Order",
					"Crystal Job Card",
					"Crystal Statement of Accounts",
				],
			]
		],
	},
	# Role permission overrides (Role Permissions Manager) live in Custom DocPerm and are
	# NOT captured by any doctype's own JSON — without this they silently diverge between
	# local and staging/prod. Covers permissions granted to the Sales User role on any
	# doctype (core or custom), e.g. Sales Invoice, CAW Job Card, Payments.
	{"dt": "Custom DocPerm", "filters": [["role", "=", "Sales User"]]},
]

# Each item in the list will be shown as an app in the apps page
add_to_apps_screen = [
	{
		"name": "crystal_alluminium_works",
		"logo": "/assets/crystal_alluminium_works/images/crystal-alluminium-works-logo.png",
		"title": "Crystal Alluminium Works",
		"route": "/app/crystal-aluminium-wo",
	}
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/crystal_alluminium_works/css/crystal_alluminium_works.css"
app_include_js = [
	# Frappe adds no version to these URLs, and assets are served with a 12 hour cache, so a changed
	# file is not fetched again until the cache runs out. Bump the ?v= on a file when you edit it.
	"/assets/crystal_alluminium_works/js/workspace_sidebar_accordion.js",
	"/assets/crystal_alluminium_works/js/caw_approval_badge.js?v=20261206",
	# Shared infinite-scroll helper for the list pages (Sales Invoices, Quotations, Job Cards, ...).
	"/assets/crystal_alluminium_works/js/caw_lazy_list.js?v=20261204",
	# Shared category-aware "add item" modal (ported from Quotation Builder), used by the
	# Sales Invoice Manager edit-items flow so items get quotation-builder-grade entry & pricing.
	"/assets/crystal_alluminium_works/js/caw_item_builder.js?v=20261202",
	# Shared "Create Payment" dialog (moved out of the Payments page), used by Quotation
	# Manager's Record/Refund Deposit actions so they open in place instead of navigating away.
	"/assets/crystal_alluminium_works/js/caw_payment_dialog.js?v=20261202",
	# Account controls: the dialog shown when an account limit, overdue balance or hold stops a
	# job card, release or invoice (credit_control.CreditControlBlock), on every page.
	"/assets/crystal_alluminium_works/js/caw_credit_control.js?v=20261203",
	# Adds a Customer Billing Type filter to the standard Customer Ledger Summary report.
	"/assets/crystal_alluminium_works/js/customer_ledger_summary_filter.js",
	# Bank Reconciliation Statement: Payment Document links open their own document again.
	"/assets/crystal_alluminium_works/js/bank_reconciliation_statement_links.js",
]

# include js, css files in header of web template
# web_include_css = "/assets/crystal_alluminium_works/css/crystal_alluminium_works.css"
# web_include_js = "/assets/crystal_alluminium_works/js/crystal_alluminium_works.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "crystal_alluminium_works/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	"Quotation" : "public/js/quotation.js",
	"Sales Order" : "public/js/sales_order.js",
	"Sales Invoice" : "public/js/sales_invoice.js",
	# Same file on all four procurement doctypes — glass sheet / ceiling piece
	# entry behaves identically whether you start at the request, the order, the
	# receipt, or a stock-updating purchase invoice.
	"Material Request" : "public/js/procurement_sheet_items.js",
	"Purchase Order" : "public/js/procurement_sheet_items.js",
	"Purchase Receipt" : "public/js/procurement_sheet_items.js",
	"Purchase Invoice" : "public/js/procurement_sheet_items.js",
	# Material Issue: the same category-first glass sheet / ceiling piece entry.
	"Stock Entry" : "public/js/stock_entry.js",
	# FIFO cost basis of the USD bank accounts: one script derives the exchange
	# rate as currency is paid out, the other shows which lots it consumed.
	"Payment Entry" : [
		"public/js/payment_entry_fifo_rate.js",
		"public/js/payment_entry_forex_fifo.js",
	],
	# Crystal Statement of Accounts print format is portrait; default the
	# Orientation field to match instead of erpnext's unset (Landscape) default.
	"Process Statement Of Accounts" : "public/js/process_statement_of_accounts.js",
	# Ship No rebuilds the whole voucher -- receipts, vendor invoices, charges.
	"Landed Cost Voucher" : "public/js/landed_cost_voucher.js"
}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "crystal_alluminium_works/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "crystal_alluminium_works.utils.jinja_methods",
# 	"filters": "crystal_alluminium_works.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "crystal_alluminium_works.install.before_install"
after_install = "crystal_alluminium_works.patches.refresh_workspace_sidebar_links.execute"

# Uninstallation
# ------------

# before_uninstall = "crystal_alluminium_works.uninstall.before_uninstall"
# after_uninstall = "crystal_alluminium_works.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "crystal_alluminium_works.utils.before_app_install"
# after_app_install = "crystal_alluminium_works.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "crystal_alluminium_works.utils.before_app_uninstall"
# after_app_uninstall = "crystal_alluminium_works.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "crystal_alluminium_works.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "crystal_alluminium_works.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# Document Events
# ---------------
# Hook on document methods and events

doc_events = {
	# One Customer per KRA PIN — re-registering an existing customer under another name
	# split its quotations/invoices across two records. Same names are fine.
	"Customer": {
		"validate": "crystal_alluminium_works.customer_handler.validate",
		"after_insert": "crystal_alluminium_works.credit_control.log_new_customer"
	},
	"Quotation": {
		"before_insert": "crystal_alluminium_works.quotation_handler.before_insert",
		"validate": "crystal_alluminium_works.quotation_handler.on_validate",
		"on_submit": "crystal_alluminium_works.quotation_handler.on_submit"
	},
	"Sales Order": {
		"validate": "crystal_alluminium_works.sales_order_handler.on_validate"
	},
	"Sales Invoice": {
		"before_insert": "crystal_alluminium_works.sales_invoice_handler.before_insert",
		"autoname": "crystal_alluminium_works.sales_invoice_handler.autoname",
		"validate": "crystal_alluminium_works.sales_invoice_handler.on_validate",
		"on_submit": "crystal_alluminium_works.api.on_sales_invoice_submit"
	},
	"Payments": {
		"on_trash": "crystal_alluminium_works.api.on_payments_trash"
	},
	# Safaricom confirmations (Navari frappe_mpsa_payments) that arrive after staff already
	# recorded the Paybill payment get linked to it — see mpesa_link.py.
	"Mpesa C2B Payment Register": {
		"after_insert": "crystal_alluminium_works.mpesa_link.link_late_confirmation"
	},
	# Currency leaving a USD account is credited at what those dollars cost,
	# oldest lots first, rather than at a rate someone types. before_validate so
	# ERPNext derives every downstream figure from the rate we set.
	"Payment Entry": {
		"before_validate": "crystal_alluminium_works.payment_entry_forex_rate.set_fifo_exchange_rate",
		"on_cancel": "crystal_alluminium_works.payment_entry_forex_rate.sync_workflow_state_on_cancel"
	},
	# CBK rates are typed by hand, so a blank New Exchange Rate reads as zero and
	# would revalue the USD banks to nothing.
	"Exchange Rate Revaluation": {
		"validate": "crystal_alluminium_works.exchange_rate_revaluation_handler.validate_rates"
	},
	# Glass sheet / ceiling piece quantities are derived server-side at every
	# procurement step so they cannot drift from what was entered, whichever
	# document the flow starts at.
	"Material Request": {
		"validate": "crystal_alluminium_works.purchase_handler.recompute_sheet_quantities"
	},
	"Purchase Order": {
		"validate": "crystal_alluminium_works.purchase_handler.recompute_sheet_quantities"
	},
	"Purchase Receipt": {
		"validate": "crystal_alluminium_works.purchase_handler.recompute_sheet_quantities"
	},
	# A Purchase Invoice with "Update Stock" ticked takes stock in without a
	# receipt, so it needs the same derivation. The handler only touches
	# received/rejected quantities when that flag is set.
	"Purchase Invoice": {
		"validate": "crystal_alluminium_works.purchase_handler.recompute_sheet_quantities"
	},
	# Glass items keep a separate sheet-size ledger (see api.get_glass_stock_ledger)
	# that a plain Stock Reconciliation can't update, so it silently desyncs the SFT
	# balance from the sheet counts. Block it here and point to the Stock Adjustment
	# page instead, which posts the equivalent Stock Entry with matching sheet tags.
	"Stock Reconciliation": {
		"validate": "crystal_alluminium_works.api.block_glass_stock_reconciliation"
	},
	# Material Issue rows entered category-first in the desk form: glass by sheet size +
	# sheets (tagged for the sheet-count ledger), ceiling by pieces. See stock_entry_handler.
	"Stock Entry": {
		"before_validate": "crystal_alluminium_works.stock_entry_handler.recompute_material_issue_rows"
	}
}

# Scheduled Tasks
# ---------------

# Each morning, remind Accounts of cheques that have reached their banking date, credit
# applications whose documents are late, and company documents about to expire.
scheduler_events = {
	"daily": [
		"crystal_alluminium_works.cheque_register.send_banking_reminders",
		"crystal_alluminium_works.customer_documents.send_document_reminders"
	],
}

# scheduler_events = {
# 	"all": [
# 		"crystal_alluminium_works.tasks.all"
# 	],
# 	"daily": [
# 		"crystal_alluminium_works.tasks.daily"
# 	],
# 	"hourly": [
# 		"crystal_alluminium_works.tasks.hourly"
# 	],
# 	"weekly": [
# 		"crystal_alluminium_works.tasks.weekly"
# 	],
# 	"monthly": [
# 		"crystal_alluminium_works.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "crystal_alluminium_works.install.before_tests"

after_migrate = [
	"crystal_alluminium_works.patches.refresh_workspace_sidebar_links.execute",
	# Keep the M-Pesa register read-only for staff roles — see mpesa_link.py.
	"crystal_alluminium_works.mpesa_link.apply_mpesa_register_permissions",
]

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "crystal_alluminium_works.custom.task.CustomTaskMixin"
# }

# Overriding Methods
# ------------------------------
#
# Redirect the Process Statement Of Accounts "Download"/"Send Emails" buttons
# through our ageing patch (see process_statement_of_accounts_override.py) so
# statements get a genuine not-yet-due "current" bucket.
override_whitelisted_methods = {
	"erpnext.accounts.doctype.process_statement_of_accounts.process_statement_of_accounts.download_statements": "crystal_alluminium_works.process_statement_of_accounts_override.download_statements",
	"erpnext.accounts.doctype.process_statement_of_accounts.process_statement_of_accounts.send_emails": "crystal_alluminium_works.process_statement_of_accounts_override.send_emails",
}
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "crystal_alluminium_works.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# Patches Customer Ledger Summary to honour the Customer Billing Type filter (see
# customer_ledger_summary_override.py). before_job covers prepared/background reports.
before_request = ["crystal_alluminium_works.customer_ledger_summary_override.apply"]
# after_request = ["crystal_alluminium_works.utils.after_request"]

# Job Events
# ----------
before_job = ["crystal_alluminium_works.customer_ledger_summary_override.apply"]
# after_job = ["crystal_alluminium_works.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"crystal_alluminium_works.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []
