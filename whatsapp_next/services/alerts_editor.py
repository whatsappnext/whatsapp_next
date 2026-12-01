# Module role: the notification alert editor (D-139) — what `whatsapp.ui.AlertEditor` opens with,
# saves and deletes, plus the live preview of the unsaved draft and the test send to one number.
# The controller keeps every rule (content, schedule, JSON, recipients, next run); this module maps
# an allow-listed payload onto the document and runs it through `alerts.execute`. The API layer
# (`api/v1/alerts.py`) only checks the role and calls in here.

from __future__ import annotations

import json
import shutil
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from whatsapp_next.exceptions import WANotFoundError, WAValidationError
from whatsapp_next.services import alerts, alerts_dates, audit, editor_payload
from whatsapp_next.services.phone import normalize_phone_to_e164
from whatsapp_next.whatsapp_next.doctype.whatsapp_notification_alert.whatsapp_notification_alert import (
	_as_time,
)

DOCTYPE = "WhatsApp Notification Alert"

# the only fields a payload may carry — never a client fieldname beyond these
FIELDS: tuple[str, ...] = (
	"alert_name",
	"enabled",
	"periodicity",
	"day_of_week",
	"day_of_month",
	"month_of_year",
	"notification_time",
	"content_type",
	"report",
	"filters_json",
	"dynamic_filters_json",
	"template",
	"message",
	"attachment_format",
	"print_format",
	"letter_head",
	"language",
	"device",
)
RECIPIENT_FIELDS: tuple[str, ...] = ("recipient_type", "user", "role", "phone", "report_column")
STAT_FIELDS: tuple[str, ...] = ("send_count", "last_sent_at", "next_run_at", "last_error")
PAYLOAD_KEYS = frozenset({"name", *FIELDS, "recipients"})
NEXT_RUNS = 3
RECENT_SENDS = 5

# what a message body may use — the context `alerts.execute` renders with
VARIABLES: tuple[tuple[str, str], ...] = (
	("{{ row_count }}", "Rows in the report"),
	("{{ report }}", "Report name"),
	("{{ alert.alert_name }}", "Alert name"),
	("{{ frappe.utils.nowdate() }}", "Today's date"),
	("{% for r in rows %}{{ loop.index }}. {{ r }}\n{% endfor %}", "One line per row"),
)


# ---- reads ---------------------------------------------------------------------------------


def _get_alert_doc(name: str):
	if not frappe.db.exists(DOCTYPE, name):
		frappe.throw(_("Notification alert {0} not found").format(name), WANotFoundError)
	return frappe.get_doc(DOCTYPE, name)


def _alert_doc_to_editor_values(doc) -> dict[str, Any]:
	out = {f: doc.get(f) for f in FIELDS}
	out["notification_time"] = (
		_as_time(doc.notification_time).strftime("%H:%M") if doc.notification_time else None
	)
	out["recipients"] = [
		{f: row.get(f) for f in (*RECIPIENT_FIELDS, "phone_e164")} for row in doc.get("recipients") or []
	]
	return out


def get_alert_editor_data(name: str | None = None) -> dict[str, Any]:
	"""Everything the editor opens with: `{alert, stats, options, devices[], templates[], tokens[],
	variables[], recent[], png_available, me{phone}}` — the alert (defaults for a new one), what it
	has done, the choices every control offers and the sends it made last. E: `WANotFoundError`."""
	if name:
		doc = _get_alert_doc(name)
		doc.check_permission("read")
		alert = {"name": doc.name, **_alert_doc_to_editor_values(doc)}
		stats = {f: doc.get(f) for f in STAT_FIELDS}
		recent = frappe.get_all(
			"WhatsApp Log",
			filters={"notification_alert": doc.name},
			fields=["name", "phone_e164", "display_name", "status", "message_type", "creation"],
			order_by="creation desc",
			limit=RECENT_SENDS,
		)
	else:
		frappe.has_permission(DOCTYPE, "create", throw=True)
		alert = {
			"name": None,
			"alert_name": "",
			"enabled": 1,
			"periodicity": "Daily",
			"day_of_week": "Sunday",
			"day_of_month": 1,
			"month_of_year": "January",
			"notification_time": "08:00",
			"content_type": "Report",
			"report": None,
			"filters_json": None,
			"dynamic_filters_json": None,
			"template": None,
			"message": _("{{ report }}: {{ row_count }} rows"),
			"attachment_format": "PDF",
			"print_format": None,
			"letter_head": None,
			"language": None,
			"device": frappe.db.get_value("WhatsApp Device", {"is_default": 1, "disabled": 0}, "name"),
			"recipients": [],
		}
		stats, recent = {}, []
	devices = frappe.get_all(
		"WhatsApp Device",
		filters={"disabled": 0},
		fields=["name", "device_name", "phone_e164", "status", "is_default"],
		order_by="is_default desc, device_name asc",
	)
	# the cards the notification editor shows (owner, 2026-11-10): name, category, the document type
	# it was written for, its kind and the start of its text
	from whatsapp_next.services.notifications_editor import templates_for

	templates = templates_for(None)
	current_user_phones = (
		frappe.db.get_value("User", frappe.session.user, ["mobile_no", "phone"], as_dict=True) or {}
	)
	return {
		"alert": alert,
		"stats": stats,
		"recent": recent,
		"options": {
			"periodicity": editor_payload.select_options(DOCTYPE, "periodicity"),
			"day_of_week": editor_payload.select_options(DOCTYPE, "day_of_week"),
			"month_of_year": editor_payload.select_options(DOCTYPE, "month_of_year"),
			"content_type": editor_payload.select_options(DOCTYPE, "content_type"),
			"attachment_format": editor_payload.select_options(DOCTYPE, "attachment_format"),
			"recipient_type": editor_payload.select_options(
				"WhatsApp Notification Alert Recipient", "recipient_type"
			),
		},
		"devices": devices,
		"templates": templates,
		"tokens": [
			{"name": t, "example": str(alerts_dates.resolve(t.replace(":N", ":7")))}
			for t in alerts_dates.TOKENS
		],
		"variables": [{"code": code, "label": _(label)} for code, label in VARIABLES],
		"png_available": bool(shutil.which(alerts.PNG_BINARY)),
		"me": {
			"phone": normalize_phone_to_e164(current_user_phones.get("mobile_no"))
			or normalize_phone_to_e164(current_user_phones.get("phone"))
		},
		"can_write": bool(frappe.has_permission(DOCTYPE, "write")),
		"can_delete": bool(name and frappe.has_permission(DOCTYPE, "delete", name)),
	}


# ---- the draft -----------------------------------------------------------------------------


def _json_text(value: Any) -> str | None:
	if value in (None, "", {}, []):
		return None
	if isinstance(value, str):
		return value
	return json.dumps(value, ensure_ascii=False)


def _apply_editor_payload_to_alert(doc, payload: dict) -> None:
	editor_payload.reject_unknown(payload, PAYLOAD_KEYS)
	for f in FIELDS:
		if f not in payload:
			continue
		value = payload[f]
		if f in ("filters_json", "dynamic_filters_json"):
			value = _json_text(value)
		elif f in ("enabled", "day_of_month"):
			value = cint(value)
		elif isinstance(value, str):
			value = value.strip() or None if f != "message" else value
		doc.set(f, value)
	if doc.alert_name:
		doc.alert_name = doc.alert_name.strip()
	if "recipients" in payload:
		editor_payload.replace_recipients(doc, payload.get("recipients"), RECIPIENT_FIELDS)


def _build_draft_alert(payload: dict):
	"""The editor's alert as an unsaved document: the saved one with the payload over it, or new."""
	editor_payload.require_object(payload)
	name = payload.get("name")
	# a saved alert is loaded and changed in memory only — nothing here calls save
	doc = _get_alert_doc(name) if name else frappe.new_doc(DOCTYPE)
	if name:
		# what `save` compares against: without it every field reads as changed, and the report
		# access check (made only when the report changes) refused a draft `save` would accept
		doc._doc_before_save = frappe.get_doc(DOCTYPE, name)
	_apply_editor_payload_to_alert(doc, payload)
	return doc


def _find_first_validation_problem(doc) -> str | None:
	"""The first rule the draft breaks, in words, or None — the controller's own validation."""
	queued = len(frappe.local.message_log or [])
	try:
		doc.run_method("validate")
	except frappe.ValidationError as exc:
		return str(exc) or _("Check the alert")
	finally:
		if frappe.local.message_log:
			del frappe.local.message_log[queued:]
	return None


def _next_runs(doc) -> list[str]:
	"""The next three occurrences, or none while the schedule is incomplete."""
	try:
		next_run_at, out = now_datetime(), []
		for _i in range(NEXT_RUNS):
			next_run_at = doc.compute_next_run(next_run_at)
			out.append(str(next_run_at))
		return out
	except Exception:
		return []


def preview_alert_draft(payload: dict) -> dict[str, Any]:
	"""Run the draft — saved or not — without sending: `{problem, next_runs[], row_count, columns[],
	recipients[{phone_e164, source, rows}], recipients_count, message, attachment{file_name,
	mime_type, message_type}, error}`. Nothing is saved, nothing is sent."""
	doc = _build_draft_alert(payload)
	problem = _find_first_validation_problem(doc)
	out: dict[str, Any] = {"problem": problem, "next_runs": _next_runs(doc)}
	if doc.content_type == "Report" and not doc.report:
		out.update({"row_count": 0, "recipients": [], "recipients_count": 0, "message": None})
		return out
	queued = len(frappe.local.message_log or [])
	try:
		run = alerts.execute(doc, preview=True)
	finally:
		if frappe.local.message_log:
			del frappe.local.message_log[queued:]
	first = run.recipients[0] if run.recipients else {}
	out.update(
		{
			"row_count": run.rows,
			"column_count": run.columns,
			"recipients": [
				{k: r.get(k) for k in ("phone_e164", "source", "rows")} for r in run.recipients[:50]
			],
			"recipients_count": len(run.recipients),
			"message": run.body,
			"attachment": {k: first.get(k) for k in ("file_name", "mime_type", "message_type")}
			if first.get("file_name")
			else None,
			"error": run.error,
		}
	)
	return out


def make_file(payload: dict) -> dict[str, Any]:
	"""The editor's "Create PDF": the file the draft would attach for its first recipient, made now
	from the report as it stands, to open in a new tab → `{file_name, mime_type, content_b64}`.
	Nothing is saved or sent."""
	import base64

	doc = _build_draft_alert(payload)
	content, file_name, mime_type = alerts.sample_file(doc)
	return {"file_name": file_name, "mime_type": mime_type, "content_b64": base64.b64encode(content).decode()}


def send_test(payload: dict, phone: str) -> dict[str, Any]:
	"""Send the draft once to `phone` — what its first recipient would receive — and nothing else:
	no counters, no schedule. Audited `Alert Test Sent`. Returns `{outbound, phone_e164, error}`."""
	phone_e164 = normalize_phone_to_e164(phone)
	if not phone_e164:
		frappe.throw(_("Enter a valid phone number"), WAValidationError)
	doc = _build_draft_alert(payload)
	problem = _find_first_validation_problem(doc)
	if problem and not doc.get("recipients"):
		# a test needs no recipients of its own: the number is the recipient
		doc.append("recipients", {"recipient_type": "Phone", "phone": phone_e164})
		problem = _find_first_validation_problem(doc)
	if problem:
		frappe.throw(problem, WAValidationError)
	run = alerts.execute(doc, test_phone=phone_e164)
	if run.error:
		if "wkhtmlto" in run.error:
			frappe.throw(
				_(
					'The report file could not be built: wkhtmltopdf is not installed on the server. Send the test with "No file", or install it.'
				),
				WAValidationError,
			)
		frappe.throw(_("The test could not be sent: {0}").format(run.error), WAValidationError)
	audit.record_audit_entry(
		"Alert Test Sent",
		reference=(DOCTYPE, doc.name) if not doc.is_new() else None,
		details={"alert": doc.alert_name, "message_type": (run.recipients or [{}])[0].get("message_type")},
		count=len(run.outbound),
	)
	return {"outbound": run.outbound[0] if run.outbound else None, "phone_e164": phone_e164, "error": None}


# ---- writes --------------------------------------------------------------------------------


def save_alert_from_editor(payload: dict) -> dict[str, Any]:
	"""Create or update the alert from the payload; a changed name renames it. Returns
	`{name, next_run_at}`. The controller validates everything."""
	editor_payload.require_object(payload)
	name = payload.get("name")
	if name:
		doc = _get_alert_doc(name)
		doc.check_permission("write")
		new_name = (payload.get("alert_name") or "").strip()
		_apply_editor_payload_to_alert(doc, payload)
		doc.save()
		if new_name and new_name != doc.name:
			if frappe.db.exists(DOCTYPE, new_name):
				frappe.throw(_("An alert named {0} already exists").format(new_name), WAValidationError)
			doc.name = frappe.rename_doc(DOCTYPE, doc.name, new_name, force=True)
	else:
		frappe.has_permission(DOCTYPE, "create", throw=True)
		doc = frappe.new_doc(DOCTYPE)
		_apply_editor_payload_to_alert(doc, payload)
		if doc.alert_name and frappe.db.exists(DOCTYPE, doc.alert_name):
			frappe.throw(_("An alert named {0} already exists").format(doc.alert_name), WAValidationError)
		doc.insert()
	return {"name": doc.name, "next_run_at": frappe.db.get_value(DOCTYPE, doc.name, "next_run_at")}


def set_enabled(name: str, enabled: int) -> dict[str, Any]:
	"""Switch the alert on or off; `next_run_at` is recomputed by the controller."""
	doc = _get_alert_doc(name)
	doc.check_permission("write")
	doc.enabled = 1 if cint(enabled) else 0
	doc.save()
	return {"name": doc.name, "enabled": doc.enabled, "next_run_at": doc.next_run_at}


def delete_alert(name: str) -> None:
	"""Delete the alert (its sent messages stay in the log)."""
	doc = _get_alert_doc(name)
	doc.check_permission("delete")
	frappe.delete_doc(DOCTYPE, doc.name)


# ---- reports -------------------------------------------------------------------------------


def report_info(report: str) -> dict[str, Any]:
	"""`{name, report_type, ref_doctype, saved_filters}` — what the editor needs to draw the report's
	own filters: a Script / Query / Custom report brings its filter definitions in its script (the
	editor loads it with Frappe's `get_script`); a Report Builder report is a list of `ref_doctype`,
	filtered with Frappe's filter component, starting from the filters saved with it."""
	if not frappe.db.exists("Report", report):
		frappe.throw(_("Report {0} not found").format(report), WANotFoundError)
	frappe.has_permission("Report", "read", report, throw=True)
	kind = alerts.report_kind(report)
	saved = []
	if kind.report_type == "Report Builder":
		data = alerts._load_json(kind.json) or {}
		saved = alerts.builder_filters(frappe._dict(), data.get("filters"))
	return {
		"name": report,
		"report_type": kind.report_type,
		"ref_doctype": kind.ref_doctype,
		"saved_filters": saved,
		"can_run": _can_run(report),
	}


def _can_run(report: str) -> bool:
	"""Whether the caller may run the report — the two checks `frappe.desk.query_report` makes, so
	the editor does not ask Frappe for a script it will refuse (with its own "Not permitted" popup)."""
	doc = frappe.get_doc("Report", report)
	return bool(
		doc.is_permitted() and (not doc.ref_doctype or frappe.has_permission(doc.ref_doctype, "report"))
	)


# ---- pickers -------------------------------------------------------------------------------


def search_editor_picker_options(
	kind: str, txt: str | None = None, report: str | None = None
) -> list[dict[str, Any]]:
	"""The editor's pickers: `report`, `user`, `role`, `print_format`, `letter_head`, `language` —
	`[{value, label, description}]`, through `frappe.get_list` so the caller's permissions apply. A
	print format is one of `report`'s own Jinja formats (the ones the server can print, as for a
	command's report reply); none before a report is chosen."""
	txt = (txt or "").strip()
	if kind == "print_format":
		from whatsapp_next.services.report_file import report_print_formats

		names = report_print_formats(report) if report else []
		lower = txt.lower()
		return [
			{"value": name, "label": _(name), "description": _(report)}
			for name in names
			if not lower or lower in name.lower() or lower in _(name).lower()
		][:20]
	like = ("like", f"%{txt}%") if txt else None
	if kind == "report":
		rows = frappe.get_list(
			"Report",
			filters={"disabled": 0, **({"name": like} if like else {})},
			fields=["name", "ref_doctype", "report_type"],
			order_by="name asc",
			limit_page_length=20,
		)
		return [
			{"value": r.name, "label": _(r.name), "description": f"{_(r.ref_doctype)} · {_(r.report_type)}"}
			for r in rows
		]
	if kind == "user":
		or_filters = {"full_name": like, "name": like, "mobile_no": like} if like else None
		rows = frappe.get_list(
			"User",
			filters={"enabled": 1, "user_type": "System User"},
			or_filters=or_filters,
			fields=["name", "full_name", "mobile_no"],
			order_by="full_name asc",
			limit_page_length=20,
		)
		return [
			{
				"value": r.name,
				"label": r.full_name or r.name,
				"description": r.mobile_no or _("No mobile number"),
			}
			for r in rows
		]
	if kind == "role":
		rows = frappe.get_list(
			"Role",
			filters={"disabled": 0, "desk_access": 1, **({"name": like} if like else {})},
			fields=["name"],
			order_by="name asc",
			limit_page_length=20,
		)
		return [{"value": r.name, "label": _(r.name), "description": None} for r in rows]
	if kind in ("letter_head", "language"):
		doctype, field = {
			"letter_head": ("Letter Head", "name"),
			"language": ("Language", "language_name"),
		}[kind]
		filters: dict[str, Any] = {}
		if kind == "letter_head":
			filters["disabled"] = 0
		or_filters = {"name": like, field: like} if like else None
		rows = frappe.get_list(
			doctype,
			filters=filters,
			or_filters=or_filters,
			fields=list({"name", field}),
			limit_page_length=20,
		)
		return [{"value": r.name, "label": r.get(field) or r.name, "description": None} for r in rows]
	frappe.throw(_("Unknown picker {0}").format(kind), WAValidationError)
