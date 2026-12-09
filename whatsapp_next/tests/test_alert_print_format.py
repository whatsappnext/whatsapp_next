# A notification alert prints its report with the print format and letter head chosen on it (owner,
# 2026-12-01: the alert ignored its «Print Format» and always sent the plain table). Only the
# report's own Jinja print formats can be chosen — in the editor's picker, the Desk form and on
# save — and a PNG alert with a print format sends that format's page as a picture.

from __future__ import annotations

import io
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from whatsapp_next.services import alerts, alerts_editor

# Reports of Frappe's own, so the tests also run on a site without ERPNext: the report is never
# run here, only named.
REPORT = "ToDo"
OTHER_REPORT = "Permitted Documents For User"
COLUMNS = [{"label": "Account", "fieldname": "account", "fieldtype": "Data"}]
ROWS = [{"account": "Cash"}, {"account": "Bank"}]


class TestAlertPrintFormat(IntegrationTestCase):
	def _print_format(
		self,
		name,
		report=REPORT,
		kind="Jinja",
		html="<p>ALERT-ROWS={{ data|length }} {{ report_name }}</p>{{ letter_head }}",
	):
		if frappe.db.exists("Print Format", name):
			frappe.delete_doc("Print Format", name, force=True, ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "Print Format",
				"name": name,
				"print_format_for": "Report",
				"report": report,
				"module": "Desk",
				"custom_format": 1,
				"print_format_type": kind,
				"html": html,
				"standard": "No",
				**(
					{"pdf_generator": "wkhtmltopdf"}
					if frappe.get_meta("Print Format").has_field("pdf_generator")
					else {}
				),
			}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.delete_doc, "Print Format", name, force=True, ignore_permissions=True)
		return name

	def _letter_head(self):
		"""A letter head of the test's own, removed afterwards with the site's default put back: on a
		site with no other letter head, Frappe makes the first one the default, and a default left
		pointing at a deleted letter head broke every other alert test (Frappe 15 container)."""
		name = "AlertPF Letter Head"
		default_before = frappe.db.get_value("Letter Head", {"is_default": 1}, "name")
		if not frappe.db.exists("Letter Head", name):
			frappe.get_doc(
				{
					"doctype": "Letter Head",
					"letter_head_name": name,
					"source": "HTML",
					"content": "<div>LH-ALERT</div>",
					"is_default": 0,
				}
			).insert(ignore_permissions=True)
		self.addCleanup(self._remove_letter_head, name, default_before)
		return name

	@staticmethod
	def _remove_letter_head(name, default_before):
		frappe.db.delete("Letter Head", {"name": name})
		if default_before and frappe.db.exists("Letter Head", default_before):
			frappe.db.set_value("Letter Head", default_before, "is_default", 1)
			frappe.db.set_default("letter_head", default_before)
		elif frappe.db.get_default("letter_head") == name:
			frappe.db.set_default("letter_head", None)

	def _alert(self, **values):
		alert = frappe._dict(
			name="ALERT-TEST",
			alert_name="Daily sales",
			report=REPORT,
			attachment_format="PDF",
			print_format=None,
			letter_head=None,
		)
		alert.update(values)
		return alert

	# ---- sending -------------------------------------------------------------------------------

	def test_a_pdf_alert_prints_with_its_print_format_and_letter_head(self):
		pf = self._print_format("AlertPF GL")
		pages = []
		with patch(
			"frappe.utils.pdf.get_pdf", side_effect=lambda html, options=None: pages.append(html) or b"%PDF-x"
		):
			content, file_name, mime, message_type = alerts.report_file(
				self._alert(print_format=pf, letter_head=self._letter_head()), COLUMNS, ROWS, {}
			)
		self.assertEqual(
			(content, file_name, mime, message_type),
			(b"%PDF-x", "daily_sales.pdf", "application/pdf", "Document"),
		)
		self.assertIn(f"ALERT-ROWS=2 {REPORT}", pages[0])
		self.assertIn("LH-ALERT", pages[0])

	def test_the_print_format_really_draws_the_rows(self):
		from pypdf import PdfReader

		pf = self._print_format("AlertPF GL Real")
		content, *_ = alerts.report_file(self._alert(print_format=pf), COLUMNS, ROWS, {})
		text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(content)).pages)
		self.assertIn("ALERT-ROWS=2", text)

	def test_a_png_alert_with_a_print_format_sends_its_page_as_a_picture(self):
		from whatsapp_next.services import report_file as report_files

		pf = self._print_format("AlertPF GL PNG")
		with patch.object(
			report_files,
			"render_report_with_print_format",
			wraps=report_files.render_report_with_print_format,
		) as drawn:
			content, file_name, mime, message_type = alerts.report_file(
				self._alert(print_format=pf, attachment_format="PNG"), COLUMNS, ROWS, {}
			)
		self.assertEqual(drawn.call_args.args[0], pf, "the picture is the print format's page")
		self.assertEqual((file_name, mime, message_type), ("daily_sales.png", "image/png", "Image"))
		self.assertTrue(content.startswith(b"\x89PNG"))

	def test_letter_head_alone_heads_the_plain_table(self):
		pages = []
		with patch(
			"frappe.utils.pdf.get_pdf", side_effect=lambda html, options=None: pages.append(html) or b"%PDF-y"
		):
			alerts.report_file(self._alert(letter_head=self._letter_head()), COLUMNS, ROWS, {})
		self.assertIn("LH-ALERT", pages[0])

	def test_a_print_format_that_cannot_draw_falls_back_to_the_table_and_is_logged(self):
		pf = self._print_format("AlertPF GL Broken", html="{{ data.no_such_thing() }}")
		before = frappe.db.count("Error Log", {"method": "WhatsApp alert: print format"})
		with patch("frappe.utils.pdf.get_pdf", return_value=b"%PDF-table"):
			content, *_ = alerts.report_file(self._alert(print_format=pf), COLUMNS, ROWS, {})
		self.assertEqual(content, b"%PDF-table")
		self.assertEqual(frappe.db.count("Error Log", {"method": "WhatsApp alert: print format"}), before + 1)

	# ---- choosing ------------------------------------------------------------------------------

	def test_the_picker_offers_only_the_reports_own_jinja_formats(self):
		mine = self._print_format("AlertPF GL Pick")
		js = self._print_format("AlertPF GL Pick JS", kind="JS")
		other = (
			self._print_format("AlertPF AR Pick", report=OTHER_REPORT)
			if frappe.db.exists("Report", OTHER_REPORT)
			else None
		)
		offered = {
			r["value"]
			for r in alerts_editor.search_editor_picker_options("print_format", "AlertPF", report=REPORT)
		}
		self.assertIn(mine, offered)
		self.assertNotIn(js, offered, "a JS format is drawn by the browser")
		if other:
			self.assertNotIn(other, offered, "another report's format")
		self.assertEqual(
			alerts_editor.search_editor_picker_options("print_format", "AlertPF"), [], "no report chosen yet"
		)

	def test_saving_refuses_a_format_of_another_report(self):
		if not frappe.db.exists("Report", OTHER_REPORT):
			self.skipTest(f"no {OTHER_REPORT} report on this site")
		other = self._print_format("AlertPF AR Save", report=OTHER_REPORT)
		doc = frappe.new_doc("WhatsApp Notification Alert")
		doc.update(
			{"content_type": "Report", "report": REPORT, "attachment_format": "PDF", "print_format": other}
		)
		with self.assertRaises(frappe.ValidationError):
			doc.check_print_format_belongs_to_report()
		doc.print_format = self._print_format("AlertPF GL Save")
		doc.check_print_format_belongs_to_report()  # the report's own: accepted
