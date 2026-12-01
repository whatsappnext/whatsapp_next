# Module role: WhatsApp Notification Alert runs (D-016, backend-plan §11): due-alert selection
# (cron `*/15`), report execution through `frappe.desk.query_report.run` with static + dynamic
# filters, HTML → PDF/PNG attachment, body from Template or inline message, recipients expanded
# from User / Role / Phone / Report Column, one outbound per recipient at priority 3. A User or
# Role recipient's report is run with that user's permissions (owner, 2026-11-18), a number's or a
# report column's with the alert owner's. Never blocks: every failure lands in `last_error` and an
# Error Log without report rows.

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from whatsapp_next.exceptions import WAValidationError
from whatsapp_next.services import alerts_dates, attachments, dispatch, report_render, templates
from whatsapp_next.services.dispatch import OutboundSpec
from whatsapp_next.services.phone import normalize_phone_to_e164

MAX_COLUMN_RECIPIENTS = 200
MAX_BUILDER_ROWS = 1000
PNG_BINARY = "wkhtmltoimage"
# A report filter a ready-made alert cannot know: "the site's default company". The hub's alerts
# carry it; it becomes the company when the alert is installed, or when it runs on a site that had
# none then.
COMPANY_TOKEN = "__default_company__"
# Until 2026-11-09 the app shipped four alerts itself (fixtures), each kept with a fingerprint under
# this parent in `tabDefaultValue`. They all ran for the default company, and a site that set its
# company after its last migrate has them without one.
SHIPPED_PARENT = "__whatsapp_next_standards"


@dataclass
class Recipient:
	phone_e164: str
	display_name: str | None = None
	contact: str | None = None
	source: str = "Phone"
	column_value: Any = None  # for Report Column recipients: rows are filtered to this value
	user: str | None = None  # a User / Role recipient: the report is run with this user's permissions


@dataclass
class AlertRun:
	alert: str
	preview: bool
	recipients: list[dict[str, Any]] = field(default_factory=list)
	outbound: list[str] = field(default_factory=list)
	rows: int = 0
	columns: int = 0
	body: str | None = None
	attachment: str | None = None
	error: str | None = None
	next_run_at: Any = None


# ---- schedule ----------------------------------------------------------------------------


def compute_next_run(alert) -> Any:
	"""Delegates to the controller (single source of the periodicity rules)."""
	doc = (
		alert if hasattr(alert, "compute_next_run") else frappe.get_doc("WhatsApp Notification Alert", alert)
	)
	return doc.compute_next_run()


def run_due_alerts() -> list[str]:
	"""Cron `*/15`: enqueue `run_alert` for every enabled alert whose `next_run_at` has passed."""
	due = frappe.get_all(
		"WhatsApp Notification Alert",
		filters={"enabled": 1, "next_run_at": ("<=", now_datetime())},
		pluck="name",
	)
	for name in due:
		frappe.enqueue(
			"whatsapp_next.services.alerts.run_alert",
			name=name,
			queue="long",
			job_id=f"wa-alert-{name}",
			deduplicate=True,
			timeout=900,
		)
	return due


# ---- filters -----------------------------------------------------------------------------


def _load_json(value: Any) -> Any:
	if not value:
		return None
	if isinstance(value, str):
		try:
			return json.loads(value)
		except ValueError:
			frappe.throw(_("Filters must be valid JSON"), WAValidationError)
	return value


def resolve_filters(alert) -> dict[str, Any]:
	"""Static `filters_json` (object) merged with `dynamic_filters_json` (`{field: token}`,
	tokens per `alerts_dates.TOKENS`); dynamic values win. A company left as `COMPANY_TOKEN`, or
	missing from an alert the app used to ship, is the site's default company."""
	filters: dict[str, Any] = {}
	static = _load_json(getattr(alert, "filters_json", None))
	if isinstance(static, dict):
		filters.update(static)
	elif isinstance(static, list):
		for item in static:
			if isinstance(item, list | tuple) and len(item) >= 3:
				filters[item[-3] if len(item) == 4 else item[0]] = item[-1]
	dynamic = _load_json(getattr(alert, "dynamic_filters_json", None))
	if isinstance(dynamic, dict):
		for filter_name, v in dynamic.items():
			filters[filter_name] = alerts_dates.resolve(v)
	if filters.get("company") == COMPANY_TOKEN:
		filters.pop("company")
		wants_company = True
	else:
		wants_company = not filters.get("company") and _shipped_by_the_app(alert)
	if wants_company:
		company = default_company()
		if company:
			filters["company"] = company
	return filters


def default_company() -> str | None:
	"""The company a ready-made report alert runs for: the site's default one, or its only one."""
	company = None
	if frappe.db.exists("DocType", "Global Defaults"):
		company = frappe.db.get_single_value("Global Defaults", "default_company")
	company = company or frappe.defaults.get_global_default("company")
	if company and frappe.db.exists("Company", company):
		return company
	if frappe.db.exists("DocType", "Company"):
		only = frappe.get_all("Company", pluck="name", limit=2)
		if len(only) == 1:
			return only[0]
	return None


def installed_filters(filters_json: Any) -> Any:
	"""An alert's static filters as a site installs them from the hub: `COMPANY_TOKEN` becomes the
	site's default company, so the alert's editor shows a real one. A site with none keeps the
	token, and `resolve_filters` fills it in at run time once the site has a company."""
	filters = filters_json
	if isinstance(filters, str):
		try:
			filters = json.loads(filters) if filters.strip() else None
		except ValueError:
			return filters_json
	if not isinstance(filters, dict) or filters.get("company") != COMPANY_TOKEN:
		return filters_json
	company = default_company()
	if not company:
		return filters_json
	return json.dumps({**filters, "company": company}, ensure_ascii=False)


def _shipped_by_the_app(alert) -> bool:
	name = getattr(alert, "name", None)
	return bool(
		name
		and frappe.db.exists(
			"DefaultValue", {"parent": SHIPPED_PARENT, "defkey": f"WhatsApp Notification Alert::{name}"}
		)
	)


# ---- recipients --------------------------------------------------------------------------


def _user_phone(user: str) -> str | None:
	row = frappe.db.get_value("User", user, ["mobile_no", "phone", "enabled"], as_dict=True)
	if not row or not cint(row.enabled):
		return None
	return normalize_phone_to_e164(row.mobile_no) or normalize_phone_to_e164(row.phone)


def expand_recipients(
	alert, rows: list[Any] | None = None, columns: list[Any] | None = None
) -> list[Recipient]:
	"""User → `User.mobile_no`; Role → enabled users of the role; Phone → the number; Report
	Column → one recipient per distinct value of that column (rows filtered later)."""
	out: list[Recipient] = []
	seen: set[tuple[str, Any]] = set()

	def add_recipient(
		phone: str | None,
		source: str,
		display_name: str | None = None,
		column_value: Any = None,
		user: str | None = None,
	) -> None:
		if not phone or (phone, column_value) in seen:
			return
		seen.add((phone, column_value))
		out.append(
			Recipient(
				phone_e164=phone, display_name=display_name, source=source, column_value=column_value, user=user
			)
		)

	for row in alert.get("recipients") or []:
		if row.recipient_type == "User" and row.user:
			add_recipient(
				_user_phone(row.user), "User", frappe.db.get_value("User", row.user, "full_name"), user=row.user
			)
		elif row.recipient_type == "Role" and row.role:
			# one query for the role's enabled users (two lookups per user before)
			members = frappe.get_all(
				"Has Role", filters={"role": row.role, "parenttype": "User"}, pluck="parent"
			)
			for user in frappe.get_all(
				"User",
				filters={"name": ("in", members or [""]), "enabled": 1},
				fields=["name", "full_name", "mobile_no", "phone"],
				order_by="name asc",
			):
				add_recipient(
					normalize_phone_to_e164(user.mobile_no) or normalize_phone_to_e164(user.phone),
					"Role",
					user.full_name,
					user=user.name,
				)
		elif row.recipient_type == "Phone":
			add_recipient(row.phone_e164 or normalize_phone_to_e164(row.phone), "Phone")
		elif row.recipient_type == "Report Column" and row.report_column and rows is not None:
			cols = report_render.normalize_columns(columns or [])
			column_index = next(
				(
					i
					for i, c in enumerate(cols)
					if c["fieldname"] == row.report_column or c["label"] == row.report_column
				),
				None,
			)
			values: list[Any] = []
			for r in rows:
				cell_value = (
					r.get(row.report_column)
					if isinstance(r, dict)
					else (r[column_index] if column_index is not None and column_index < len(r) else None)
				)
				if cell_value not in (None, "") and cell_value not in values:
					values.append(cell_value)
			for cell_value in values[:MAX_COLUMN_RECIPIENTS]:
				add_recipient(
					normalize_phone_to_e164(str(cell_value)), "Report Column", column_value=cell_value
				)
	return out


def _rows_for(recipient: Recipient, rows: list[Any], columns: list[Any], column: str | None) -> list[Any]:
	if recipient.source != "Report Column" or not column:
		return rows
	cols = report_render.normalize_columns(columns)
	column_index = next(
		(i for i, c in enumerate(cols) if c["fieldname"] == column or c["label"] == column), None
	)
	return [
		r
		for r in rows
		if (
			r.get(column)
			if isinstance(r, dict)
			else (r[column_index] if column_index is not None and column_index < len(r) else None)
		)
		== recipient.column_value
	]


# ---- run ---------------------------------------------------------------------------------


def report_kind(report: str | None) -> frappe._dict | None:
	"""`{report_type, ref_doctype, json}` of a Report, or None."""
	if not report:
		return None
	return frappe.db.get_value("Report", report, ["report_type", "ref_doctype", "json"], as_dict=True)


def builder_filters(alert, saved: Any = None) -> list[list[Any]]:
	"""A Report Builder alert's filters as Frappe list filters `[doctype, field, operator, value]`:
	the alert's own `filters_json` when it is a list (Frappe's filter component writes that — moving
	dates are its own `Timespan` operator), else the report's saved filters."""
	own = _load_json(getattr(alert, "filters_json", None))
	rows = own if isinstance(own, list) else (saved or [])
	return [list(f[:4]) for f in rows if isinstance(f, list | tuple) and len(f) >= 4]


def _run_report_builder(kind, alert) -> tuple[list[Any], list[Any]]:
	"""A Report Builder report is a saved list of one DocType: run it with `frappe.get_list`, so the
	caller's permissions apply; its own columns of that DocType, at most MAX_BUILDER_ROWS rows."""
	data = _load_json(kind.json) or {}
	doctype = kind.ref_doctype
	meta = frappe.get_meta(doctype)
	fields = [
		c[0]
		for c in data.get("columns") or []
		if isinstance(c, list | tuple) and len(c) >= 2 and c[1] == doctype
	]
	fields = [f for f in fields if f == "name" or meta.get_field(f) or f in frappe.model.default_fields] or [
		"name"
	]
	order_by = data.get("order_by") or "modified desc"
	if isinstance(order_by, dict):
		order_by = f"{order_by.get('order_by', 'modified')} {order_by.get('sort_order', 'desc')}"
	rows = frappe.get_list(
		doctype,
		fields=fields,
		filters=builder_filters(alert, data.get("filters")),
		order_by=order_by,
		limit_page_length=MAX_BUILDER_ROWS,
	)
	columns = []
	for f in fields:
		df = meta.get_field(f)
		columns.append(
			{
				"fieldname": f,
				"label": _(df.label) if df else (_("ID") if f == "name" else _(frappe.unscrub(f))),
				"fieldtype": df.fieldtype if df else "Data",
				"options": df.options if df else None,
			}
		)
	return columns, [dict(r) for r in rows]


def _run_report(alert, filters: dict[str, Any]) -> tuple[list[Any], list[Any]]:
	from frappe.desk.query_report import run

	kind = report_kind(alert.report)
	if kind and kind.report_type == "Report Builder":
		return _run_report_builder(kind, alert)
	result = run(alert.report, filters=filters, ignore_prepared_report=True)
	return list(result.get("columns") or []), list(result.get("result") or [])


def report_viewer(alert, recipient: Recipient | None = None) -> str:
	"""Whose permissions a recipient's report is run with (owner, 2026-11-18: a user sees only the
	rows they may see in the system): a User or Role recipient's own; a number or a report column,
	who has no account, the alert's owner's — not the scheduler's, which sees everything."""
	if recipient is not None and recipient.user:
		return recipient.user
	return alert.get("owner") or frappe.session.user


def _run_report_as(user: str, alert, filters: dict[str, Any]) -> tuple[list[Any], list[Any]]:
	"""`_run_report` with `user`'s permissions: `frappe.get_list` and the report's own checks read
	the session user. The caller's session comes back whatever happens."""
	caller = frappe.session.user
	if user == caller:
		return _run_report(alert, filters)
	frappe.set_user(user)
	try:
		return _run_report(alert, filters)
	finally:
		frappe.set_user(caller)


def run_alert(name: str, *, preview: bool = False) -> AlertRun:
	"""Job (`long`, `wa-alert-{name}`): execute, render, attach, send. `preview=True` renders
	everything and returns it without creating outbound rows or touching counters."""
	alert = frappe.get_doc("WhatsApp Notification Alert", name)
	run = execute(alert, preview=preview)
	if not preview:
		run.next_run_at = alert.compute_next_run()
		values: dict[str, Any] = {"next_run_at": run.next_run_at, "last_error": run.error}
		if run.outbound:
			values.update(
				{"send_count": cint(alert.send_count) + len(run.outbound), "last_sent_at": now_datetime()}
			)
		frappe.db.set_value("WhatsApp Notification Alert", name, values, update_modified=False)
	return run


def execute(alert, *, preview: bool = False, test_phone: str | None = None) -> AlertRun:
	"""Run one alert document — saved or a draft the editor built — and return what it did.
	`preview` renders everything without creating outbound rows. `test_phone` sends to that one
	number only, what the first recipient would receive (their rows, when the recipient is a report
	column). Never touches the alert's counters; `run_alert` does that for a scheduled run.

	Everything is written in the alert's own `language` when it has one — column labels, the
	report's title and filters, `_()` in the message: the scheduler runs the job as whoever, and an
	Arabic alert came out half in the language of that user."""
	if alert.get("language"):
		from frappe.translate import print_language

		with print_language(alert.language):
			return _render_and_send_alert(alert, preview=preview, test_phone=test_phone)
	return _render_and_send_alert(alert, preview=preview, test_phone=test_phone)


def _render_and_send_alert(alert, *, preview: bool = False, test_phone: str | None = None) -> AlertRun:
	name = alert.name if not alert.is_new() else None
	run = AlertRun(alert=name or alert.alert_name, preview=preview)
	try:
		filters = resolve_filters(alert)
		columns: list[Any] = []
		rows: list[Any] = []
		# each viewer's report, run once: the alert owner's (numbers, report columns), then each user's
		reports: dict[str, tuple[list[Any], list[Any]] | Exception] = {}

		def report_for(viewer: str):
			if viewer not in reports:
				try:
					reports[viewer] = _run_report_as(viewer, alert, filters)
				except frappe.PermissionError as exc:
					reports[viewer] = exc
			return reports[viewer]

		owner = report_viewer(alert)
		if alert.content_type == "Report":
			owned = report_for(owner)
			if isinstance(owned, Exception):
				raise owned
			columns, rows = owned
		run.rows, run.columns = len(rows), len(columns)
		recipients = expand_recipients(alert, rows, columns)
		if test_phone:
			first = recipients[0] if recipients else Recipient(phone_e164=test_phone)
			# what the first recipient would receive: their rows, with their permissions
			recipients = [Recipient(phone_e164=test_phone, source="Test", column_value=first.column_value, user=first.user)]
			if first.source == "Report Column":
				recipients[0].source = "Report Column"
		column = next(
			(r.report_column for r in alert.get("recipients") or [] if r.recipient_type == "Report Column"),
			None,
		)
		source = frappe.db.get_value("WhatsApp Template", alert.template, "body") if alert.template else None
		source = source or alert.message
		for recipient in recipients:
			r_columns, r_rows = columns, rows
			if alert.content_type == "Report" and recipient.user:
				theirs = report_for(report_viewer(alert, recipient))
				if isinstance(theirs, Exception):
					# no permission on the report: they get nothing, and the run says why
					run.recipients.append(
						{
							"phone_e164": recipient.phone_e164,
							"source": recipient.source,
							"rows": 0,
							"skipped": _("{0} may not see this report").format(recipient.display_name or recipient.user),
						}
					)
					continue
				r_columns, r_rows = theirs
			r_rows = _rows_for(recipient, r_rows, r_columns, column)
			template_context = templates.context_for(
				None,
				None,
				{
					"rows": r_rows,
					"columns": report_render.normalize_columns(r_columns),
					"report": alert.report,
					"alert": alert.as_dict(),
					"filters": filters,
					"row_count": len(r_rows),
				},
				doc=frappe._dict(),
				recipient={"phone_e164": recipient.phone_e164, "display_name": recipient.display_name},
			)
			rendered = templates.render_message_template(source, template_context)
			body = rendered.text if rendered.ok else _("Report {0}").format(alert.report or alert.alert_name)
			attach: dict[str, Any] = {"message_type": "Text"}
			if preview and alert.content_type == "Report" and alert.attachment_format in ("PDF", "PNG"):
				# a preview names the file it would attach; building it is the run's job
				png = alert.attachment_format == "PNG" and bool(shutil.which(PNG_BINARY))
				attach = {
					"message_type": "Image" if png else "Document",
					"file_name": f"{frappe.scrub(alert.alert_name or 'alert')}.{'png' if png else 'pdf'}",
					"mime_type": "image/png" if png else "application/pdf",
				}
			elif alert.content_type == "Report" and alert.attachment_format in ("PDF", "PNG"):
				content, file_name, mime, mtype = report_file(alert, r_columns, r_rows, filters)
				if preview:
					attach = {
						"message_type": mtype,
						"file_name": file_name,
						"mime_type": mime,
						"size": len(content),
					}
				else:
					url = attachments.save_private_file(
						content, file_name, ("WhatsApp Notification Alert", name) if name else None
					)
					attach = {
						"message_type": mtype,
						"attachment": url,
						"file_name": file_name,
						"mime_type": mime,
					}
			run.recipients.append(
				{
					"phone_e164": recipient.phone_e164,
					"source": recipient.source,
					"rows": len(r_rows),
					"body": body,
					**{k: v for k, v in attach.items() if k != "attachment"},
				}
			)
			run.body = run.body or body
			if preview:
				continue
			spec = OutboundSpec(
				device=alert.device or None,
				phone=recipient.phone_e164,
				body=body if attach["message_type"] == "Text" else None,
				caption=body if attach["message_type"] != "Text" else None,
				source_type="Notification Alert",
				notification_alert=name,
				display_name=recipient.display_name,
				message_type=attach["message_type"],
				attachment=attach.get("attachment"),
				file_name=attach.get("file_name"),
				mime_type=attach.get("mime_type"),
			)
			outbound = dispatch.create_outbound(spec)
			dispatch.enqueue([outbound], priority=3)
			run.outbound.append(outbound)
			run.attachment = attach.get("attachment") or run.attachment
	except Exception as exc:
		run.error = f"{type(exc).__name__}: {str(exc)[:300]}"
		frappe.log_error(title="WhatsApp alert failed", message=f"alert={name} {type(exc).__name__}")
	return run


def report_file(
	alert, columns: list[Any], rows: list[Any], filters: dict[str, Any]
) -> tuple[bytes, str, str, str]:
	"""The file an alert attaches for these rows → `(content, file_name, mime_type, message_type)`:
	its own Print Format when it names one (a Jinja format of the alert's report, with the alert's
	letter head) — as a PDF, or for a PNG alert its one page as a picture (a longer page stays a
	PDF) — else the plain table: its PNG when it asks for one and `wkhtmltoimage` is there, else its
	PDF. A Print Format that cannot draw these rows is logged, and the alert still goes with the
	plain table (owner, 2026-12-01)."""
	stem = frappe.scrub(alert.alert_name or "alert")
	if alert.get("print_format") and alert.attachment_format in ("PDF", "PNG"):
		from whatsapp_next.services import report_file as report_files

		try:
			content = report_files.render_report_with_print_format(
				alert.print_format,
				alert.report,
				report_files._columns(columns),
				rows,
				filters,
				alert.get("letter_head"),
			)
			if alert.attachment_format == "PNG":
				from whatsapp_next.services.attachments import single_page_pdf_png

				picture = single_page_pdf_png(content)
				if picture:
					return picture, f"{stem}.png", "image/png", "Image"
			return content, f"{stem}.pdf", "application/pdf", "Document"
		except Exception:
			frappe.log_error(
				title="WhatsApp alert: print format",
				message=f"alert={alert.name} print_format={alert.print_format}\n{frappe.get_traceback()}",
			)
	html_text = report_render.report_html(columns, rows, alert, filters=filters)
	content = report_render.report_png(html_text) if alert.attachment_format == "PNG" else None
	if content:
		return content, f"{stem}.png", "image/png", "Image"
	return report_render.report_pdf(html_text, alert), f"{stem}.pdf", "application/pdf", "Document"


def sample_file(alert) -> tuple[bytes, str, str]:
	"""The file the alert would attach for its first recipient, made now and kept nowhere (the
	editor's "Create PDF") → `(content, file_name, mime_type)`. E: `WAValidationError` when the
	alert attaches no file."""
	if alert.content_type != "Report" or alert.attachment_format not in ("PDF", "PNG"):
		frappe.throw(_("This alert attaches no file"), WAValidationError)
	if not alert.report:
		frappe.throw(_("Choose the report first"), WAValidationError)
	filters = resolve_filters(alert)
	columns, rows = _run_report(alert, filters)
	recipients = expand_recipients(alert, rows, columns)
	column = next(
		(r.report_column for r in alert.get("recipients") or [] if r.recipient_type == "Report Column"),
		None,
	)
	if recipients:
		rows = _rows_for(recipients[0], rows, columns, column)
	content, file_name, mime, _mtype = report_file(alert, columns, rows, filters)
	return content, file_name, mime


def report_columns(report: str, filters: dict[str, Any] | list | None = None) -> list[dict[str, Any]]:
	"""Column choices for the Report Column recipient type (runs the report with `filters`, or
	none); an unrunnable report yields an empty list."""
	from frappe.desk.query_report import run

	try:
		kind = report_kind(report)
		if kind and kind.report_type == "Report Builder":
			draft = frappe._dict(filters_json=filters if isinstance(filters, list) else None)
			columns, _rows = _run_report_builder(kind, draft)
		else:
			columns = run(report, filters=filters or {}, ignore_prepared_report=True).get("columns") or []
	except Exception:
		# the editor shows no columns; the reason is kept, or a broken report looks like an empty one
		frappe.log_error(title=f"WhatsApp alert: columns of report {report}")
		return []
	return [
		{"fieldname": c["fieldname"], "label": c["label"], "fieldtype": c["fieldtype"]}
		for c in report_render.normalize_columns(columns)
	]
