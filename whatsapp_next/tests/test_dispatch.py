# Tests for services/dispatch.py, reconcile.py and quick_send.py (build order B-10): create /
# enqueue validation, claim ordering and gating, batch outcomes (accepted, held, hard error,
# transient, auth), forward-only status application, pause / resume / delete-as-state / retry,
# global pause, test send, reconcile checks and quick-send composition.

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, now_datetime

from whatsapp_next.exceptions import (
	WABlacklistedError,
	WAInvalidPhoneError,
	WAStateConflictError,
	WAUnknownNumberPolicyError,
	WAValidationError,
)
from whatsapp_next.providers import exceptions as pex
from whatsapp_next.providers.schemas import MessageStatus
from whatsapp_next.services import dispatch, quick_send, reconcile
from whatsapp_next.services.dispatch import OutboundSpec
from whatsapp_next.services.guards import status_writer
from whatsapp_next.tests.conftest_frappe import (
	as_user,
	delete_all,
	delete_test_rows,
	ensure_device,
	ensure_settings,
	fake_provider,
)

P1, P2, P3 = "+967784499996", "+967777999579", "+967777667663"
BLACKLIST = "DispatchTest Blacklist"


def _build_outbound_spec(**kw) -> OutboundSpec:
	base = {"phone": P1, "body": "dispatch-test hello", "source_type": "Quick Send"}
	base.update(kw)
	return OutboundSpec(**base)


class TestDispatch(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.device = ensure_device()
		if not frappe.db.exists("WhatsApp Contact Group", BLACKLIST):
			frappe.get_doc(
				{
					"doctype": "WhatsApp Contact Group",
					"group_name": BLACKLIST,
					"kind": "Blacklist",
					"source": "Manual",
				}
			).insert(ignore_permissions=True)
		ensure_settings(
			global_blacklist_group=BLACKLIST,
			send_only_to_known_numbers=0,
			queue_paused=0,
			messages_per_minute=20,
			max_attempts=3,
			retry_backoff_seconds=300,
			default_device=cls.device,
		)

	@classmethod
	def tearDownClass(cls):
		cls._delete_test_messages_and_queue()
		ensure_settings(global_blacklist_group=None, queue_paused=0, send_only_to_known_numbers=0)
		delete_all("WhatsApp Contact Group", {"group_name": BLACKLIST})
		super().tearDownClass()

	def setUp(self):
		self._delete_test_messages_and_queue()
		ensure_settings(queue_paused=0, send_only_to_known_numbers=0, messages_per_minute=20)

	@staticmethod
	def _delete_test_messages_and_queue():
		delete_test_rows("WhatsApp Queue Item")
		delete_all("WhatsApp Log", {"body": ("like", "dispatch-test%")})
		delete_all("WhatsApp Log", {"caption": ("like", "dispatch-test%")})  # file messages carry no body
		delete_all("WhatsApp Inbound Message", {"body": ("like", "dispatch-test%")})
		delete_all(
			"WhatsApp Audit Log",
			{
				"action": (
					"in",
					[
						"Queue Paused",
						"Queue Resumed",
						"Queue Items Deleted",
						"Queue Items Retried",
						"Queue Rate Changed",
					],
				)
			},
		)
		if frappe.db.exists("WhatsApp Contact Group", BLACKLIST):
			g = frappe.get_doc("WhatsApp Contact Group", BLACKLIST)
			g.set("members", [])
			g.save(ignore_permissions=True)
		# dispatch_device_batch commits mid-job, so the cleanup must be committed too — otherwise
		# the base class rollback resurrects rows and pollutes later modules.
		frappe.db.commit()

	def _get_outbound_log(self, name):
		return frappe.db.get_value(
			"WhatsApp Log",
			name,
			[
				"status",
				"queue_item",
				"attempts",
				"error_code",
				"platform_queue_id",
				"held_reason",
				"provider_message_id",
				"queued_at",
			],
			as_dict=True,
		)

	def _get_queue_item(self, name):
		return frappe.db.get_value(
			"WhatsApp Queue Item",
			name,
			[
				"status",
				"attempts",
				"next_attempt_at",
				"last_error_code",
				"platform_queue_id",
				"priority",
				"dead_letter_reason",
				"completed_at",
			],
			as_dict=True,
		)

	# -- create / enqueue --------------------------------------------------------------

	def test_create_outbound_validation(self):
		with self.assertRaises(WAInvalidPhoneError):
			dispatch.create_outbound(_build_outbound_spec(phone="abc"))
		with self.assertRaises(WAValidationError):
			dispatch.create_outbound(_build_outbound_spec(body=""))
		with self.assertRaises(WAValidationError):
			dispatch.create_outbound(_build_outbound_spec(message_type="Image", attachment=None))
		with self.assertRaises(WAValidationError):
			dispatch.create_outbound(
				_build_outbound_spec(message_type="Poll", poll_question="Q", poll_options="one")
			)
		with self.assertRaises(WAValidationError):
			dispatch.create_outbound(_build_outbound_spec(message_type="Location", location={"latitude": 1}))
		g = frappe.get_doc("WhatsApp Contact Group", BLACKLIST)
		g.append("members", {"phone": P2, "source_type": "Manual"})
		g.save(ignore_permissions=True)
		with self.assertRaises(WABlacklistedError):
			dispatch.create_outbound(_build_outbound_spec(phone=P2))
		ensure_settings(send_only_to_known_numbers=1)
		with self.assertRaises(WAUnknownNumberPolicyError):
			dispatch.create_outbound(_build_outbound_spec(phone=P3))
		# campaigns and explicit skip bypass the policy; group JIDs are never subject to it
		name = dispatch.create_outbound(_build_outbound_spec(phone=P3, skip_policy=True))
		self.assertEqual(self._get_outbound_log(name).status, "Unsent")
		grp = dispatch.create_outbound(_build_outbound_spec(phone=None, jid="120363000000000009@g.us"))
		row = frappe.db.get_value("WhatsApp Log", grp, ["recipient_type", "jid", "phone_e164"], as_dict=True)
		# for groups the controller stores the JID in `phone_e164` too (the Number key)
		self.assertEqual(
			(row.recipient_type, row.jid, row.phone_e164),
			("Group", "120363000000000009@g.us", "120363000000000009@g.us"),
		)

	def test_a_one_page_pdf_goes_out_as_an_image(self):
		"""Settings → Policy → "Send a one-page PDF as an image" (owner, 2026-11-09): one page
		becomes a PNG sent as an Image; two pages, or the setting off, stay a PDF Document."""
		from whatsapp_next.services import attachments

		pymupdf = attachments._pymupdf()
		if pymupdf is None:
			self.skipTest("PyMuPDF is not installed")

		def save_pdf_with_pages(pages: int) -> str:
			with pymupdf.open() as doc:
				for i in range(pages):
					doc.new_page().insert_text((72, 72), f"page {i + 1}")
				content = doc.tobytes()
			return attachments.save_private_file(
				content, f"wa-test-pages-{pages}.pdf", ("Role", "System Manager")
			)

		def cleanup():
			for name in frappe.get_all(
				"File", filters={"file_name": ("like", "wa-test-pages-%")}, pluck="name"
			):
				frappe.delete_doc("File", name, ignore_permissions=True, force=True)

		self.addCleanup(cleanup)
		fields = ["message_type", "attachment", "file_name", "mime_type", "caption"]

		def get_outbound_message_fields(name):
			return frappe.db.get_value("WhatsApp Log", name, fields, as_dict=True)

		one, two = save_pdf_with_pages(1), save_pdf_with_pages(2)
		spec = dict(
			message_type="Document",
			caption="Invoice",
			reference_doctype="Role",
			reference_name="System Manager",
		)
		ensure_settings(single_page_pdf_as_image=1)
		row = get_outbound_message_fields(
			dispatch.create_outbound(_build_outbound_spec(attachment=one, **spec))
		)
		self.assertEqual(
			(row.message_type, row.mime_type, row.file_name), ("Image", "image/png", "wa-test-pages-1.png")
		)
		self.assertTrue(attachments.as_bytes(row.attachment).startswith(b"\x89PNG"))
		self.assertEqual(row.caption, "Invoice")
		row = get_outbound_message_fields(
			dispatch.create_outbound(_build_outbound_spec(attachment=two, **spec))
		)
		self.assertEqual((row.message_type, row.attachment), ("Document", two))
		ensure_settings(single_page_pdf_as_image=0)
		row = get_outbound_message_fields(
			dispatch.create_outbound(_build_outbound_spec(attachment=one, **spec))
		)
		self.assertEqual((row.message_type, row.attachment), ("Document", one))
		ensure_settings(single_page_pdf_as_image=1)

	def test_create_with_template_poll_and_enqueue_priority(self):
		tpl = frappe.get_doc(
			{
				"doctype": "WhatsApp Template",
				"template_name": "dispatch-test tpl",
				"message_type": "Text",
				"body": "dispatch-test Hi {{ recipient.display_name }}",
			}
		).insert(ignore_permissions=True)
		try:
			name = dispatch.create_outbound(
				_build_outbound_spec(
					body=None,
					template=tpl.name,
					template_context={"recipient": {"display_name": "Ali"}},
					display_name="Ali",
				)
			)
			self.assertEqual(frappe.db.get_value("WhatsApp Log", name, "body"), "dispatch-test Hi Ali")
			self.assertEqual(frappe.db.get_value("WhatsApp Template", tpl.name, "use_count"), 1)
			poll = dispatch.create_outbound(
				_build_outbound_spec(
					message_type="Poll",
					poll_question="dispatch-test?",
					poll_options="a, b",
					body="dispatch-test",
				)
			)
			self.assertEqual(frappe.db.get_value("WhatsApp Log", poll, "poll_options"), '["a", "b"]')
			notif = dispatch.create_outbound(_build_outbound_spec(source_type="Notification"))
			items = dispatch.enqueue([name, poll, notif, name])  # duplicate ignored
			self.assertEqual(len(items), 3)
			self.assertEqual(self._get_queue_item(items[0]).priority, 1)
			self.assertEqual(self._get_queue_item(items[2]).priority, 3)
			log = self._get_outbound_log(name)
			self.assertEqual((log.status, log.queue_item), ("Queued", items[0]))
			self.assertIsNotNone(log.queued_at)
			self.assertEqual(dispatch.enqueue([name]), [])  # already queued
		finally:
			delete_test_rows("WhatsApp Queue Item")
			delete_all("WhatsApp Log", {"template": tpl.name})
			tpl.delete(ignore_permissions=True)

	# -- claim -------------------------------------------------------------------------

	def test_enqueue_asks_for_the_device_batch_at_once(self):
		# a message due now does not wait for the minute tick; a scheduled one does
		frappe.flags.wa_kick_dispatch_in_test = True
		try:
			with patch.object(frappe, "enqueue") as enqueue:
				now_name = dispatch.create_outbound(_build_outbound_spec(body="dispatch-test now"))
				dispatch.enqueue([now_name])
				device = frappe.db.get_value("WhatsApp Log", now_name, "device")
				self.assertEqual(enqueue.call_count, 1)
				kwargs = enqueue.call_args.kwargs
				self.assertEqual(kwargs["device"], device)
				self.assertEqual(kwargs["queue"], "short")
				self.assertEqual(kwargs["job_id"], f"wa-dispatch-{device}")
				self.assertTrue(kwargs["deduplicate"] and kwargs["enqueue_after_commit"])

				enqueue.reset_mock()
				later = dispatch.create_outbound(_build_outbound_spec(body="dispatch-test later"))
				dispatch.enqueue([later], scheduled_at=add_to_date(now_datetime(), hours=1))
				enqueue.assert_not_called()
		finally:
			frappe.flags.wa_kick_dispatch_in_test = False

	def test_a_full_job_queue_leaves_the_message_to_the_minute_tick(self):
		"""Security review 2026-11-16 (medium): asking for the device's batch raised QueueOverloaded
		when the job queue was full, and the send that queued the message failed with it."""
		frappe.flags.wa_kick_dispatch_in_test = True

		def full(*args, **kwargs):
			frappe.throw("Too many queued background jobs", exc=frappe.QueueOverloaded)

		try:
			with patch.object(frappe, "enqueue", side_effect=full):
				name = dispatch.create_outbound(_build_outbound_spec(body="dispatch-test queue full"))
				dispatch.enqueue([name])
		finally:
			frappe.flags.wa_kick_dispatch_in_test = False
		self.assertEqual(frappe.db.get_value("WhatsApp Log", name, "status"), "Queued")

	def test_batch_asks_for_another_when_a_message_arrived_meanwhile(self):
		"""A row queued while a batch runs cannot start one (the job id is taken): the batch asks for
		a follow-up when it sent something and a non-campaign row is due — and only then."""
		frappe.flags.wa_kick_dispatch_in_test = True
		try:
			with patch.object(frappe, "enqueue") as enqueue:
				first = dispatch.create_and_enqueue(_build_outbound_spec(body="dispatch-test first"))
				device = frappe.db.get_value("WhatsApp Log", first[0], "device")
				enqueue.reset_mock()
				dispatch._kick_followup(device, {"claimed": 0})  # sent nothing: the tick's business
				dispatch._kick_followup(device, {"claimed": 1, "call_failure": 1})  # the call failed: no loop
				enqueue.assert_not_called()
				dispatch._kick_followup(device, {"claimed": 1})  # `first` is still waiting
				self.assertEqual(enqueue.call_count, 1)
				kwargs = enqueue.call_args.kwargs
				self.assertEqual((kwargs["device"], kwargs["job_id"]), (device, f"wa-dispatch-{device}-next"))
				self.assertTrue(kwargs["deduplicate"] and kwargs["enqueue_after_commit"])
				delete_test_rows("WhatsApp Queue Item")
				later = dispatch.create_outbound(_build_outbound_spec(body="dispatch-test later"))
				dispatch.enqueue([later], scheduled_at=add_to_date(now_datetime(), hours=1))
				enqueue.reset_mock()
				dispatch._kick_followup(device, {"claimed": 1})  # nothing due now
				enqueue.assert_not_called()
		finally:
			frappe.flags.wa_kick_dispatch_in_test = False

	def test_claim_orders_and_gates(self):
		low = dispatch.create_and_enqueue(_build_outbound_spec(source_type="Notification"))
		high = dispatch.create_and_enqueue(_build_outbound_spec(phone=P2))
		future = dispatch.create_and_enqueue(
			_build_outbound_spec(phone=P3, scheduled_at=add_to_date(now_datetime(), hours=1))
		)
		claimed = dispatch.claim_batch(self.device, 10)
		self.assertEqual([c.outbound_message for c in claimed], [high[0], low[0]])
		self.assertEqual(self._get_queue_item(high[1]).status, "Sending")
		self.assertEqual(self._get_outbound_log(high[0]).status, "Sending")
		self.assertEqual(self._get_queue_item(future[1]).status, "Queued")
		self.assertEqual(dispatch.claim_batch(self.device, 10), [])  # nothing left due
		self.assertEqual(dispatch.claim_batch(self.device, 0), [])
		# a retry scheduled in the future is not claimable
		with status_writer():
			frappe.db.set_value(
				"WhatsApp Queue Item",
				high[1],
				{"status": "Queued", "next_attempt_at": add_to_date(now_datetime(), minutes=5)},
			)
		self.assertEqual(dispatch.claim_batch(self.device, 10), [])

	# -- batch outcomes -----------------------------------------------------------------

	def _queued(self, n=2):
		return [dispatch.create_and_enqueue(_build_outbound_spec(phone=p)) for p in (P1, P2, P3)[:n]]

	def test_automatic_attempts_stop_at_three(self):
		"""Whatever a row or Settings says, the dispatcher gives up after the third try."""
		_out, item = self._queued(1)[0]
		frappe.db.set_value("WhatsApp Queue Item", item, {"max_attempts": 9, "attempts": 2})
		row = frappe.db.get_value(
			"WhatsApp Queue Item",
			item,
			["name", "outbound_message", "campaign", "attempts", "max_attempts", "status", "device"],
			as_dict=True,
		)
		self.assertEqual(
			dispatch._retry_later(row, "gateway timeout", "timeout", at=now_datetime()), "Dead Letter"
		)
		self.assertEqual(self._get_queue_item(item).status, "Dead Letter")
		with self.assertRaises(WAValidationError):
			ensure_settings(max_attempts=5)

	def test_batch_accepted_and_held(self):
		rows = self._queued(2)
		with fake_provider() as fp:
			counts = dispatch.dispatch_device_batch(self.device)
			self.assertEqual((counts["claimed"], counts["accepted"]), (2, 2))
			self.assertEqual(fp.calls[-1][0], "send_batch")
			for out, item in rows:
				self.assertEqual(self._get_queue_item(item).status, "Completed")
				log = self._get_outbound_log(out)
				self.assertEqual(log.status, "Sending")
				self.assertTrue(log.platform_queue_id.startswith("MQ-"))
			# the second tick has nothing to do
			self.assertEqual(dispatch.dispatch_device_batch(self.device), {"claimed": 0})
		held = self._queued(1)[0]
		with fake_provider() as fp:
			fp.batch_mode = "held"
			counts = dispatch.dispatch_device_batch(self.device)
			self.assertEqual(counts["held"], 1)
			self.assertEqual(self._get_outbound_log(held[0]).status, "Held")
			self.assertEqual(self._get_queue_item(held[1]).status, "Completed")

	def test_batch_hard_error_dead_letters(self):
		out, item = self._queued(1)[0]
		with fake_provider() as fp:
			fp.batch_mode = "error"
			counts = dispatch.dispatch_device_batch(self.device)
		self.assertEqual(counts["dead"], 1)
		qi, log = self._get_queue_item(item), self._get_outbound_log(out)
		self.assertEqual((qi.status, qi.last_error_code), ("Dead Letter", "invalid_phone"))
		self.assertEqual((log.status, log.error_code, log.attempts), ("Failed", "invalid_phone", 1))
		# manager retry
		self.assertEqual(dispatch.retry_dead_letter([item]), 1)
		self.assertEqual(
			(
				self._get_queue_item(item).status,
				self._get_queue_item(item).attempts,
				self._get_outbound_log(out).status,
			),
			("Queued", 0, "Queued"),
		)
		# the give-up stamp goes with it: a row back in the queue has not completed anything
		self.assertIsNone(self._get_queue_item(item).completed_at)
		# a second click (or a second manager) finds nothing left to retry
		self.assertEqual(dispatch.retry_dead_letter([item]), 0)

	def test_batch_transient_backs_off_then_dead_letters(self):
		out, item = self._queued(1)[0]
		with fake_provider() as fp:
			fp.batch_mode = "transient"
			counts = dispatch.dispatch_device_batch(self.device)
		self.assertEqual(counts["call_failure"], 1)
		qi = self._get_queue_item(item)
		self.assertEqual((qi.status, qi.attempts, qi.last_error_code), ("Queued", 0, "timeout"))
		self.assertGreater(qi.next_attempt_at, now_datetime())
		self.assertEqual(self._get_outbound_log(out).status, "Queued")
		# per-message transient errors count attempts; the third one dead-letters
		with status_writer():
			frappe.db.set_value("WhatsApp Queue Item", item, {"attempts": 2, "next_attempt_at": None})
		with fake_provider() as fp:
			fp.batch_mode = "accepted"
			fp.send_batch = lambda messages, batch_id: __import__(
				"whatsapp_next.providers.schemas", fromlist=["BatchResult"]
			).BatchResult(
				batch_id=batch_id,
				errors=tuple(
					__import__("whatsapp_next.providers.schemas", fromlist=["BatchError"]).BatchError(
						client_ref=m.client_ref, error="gateway timeout", code="TIMEOUT"
					)
					for m in messages
				),
			)
			counts = dispatch.dispatch_device_batch(self.device)
		self.assertEqual(counts["dead"], 1)
		self.assertEqual(self._get_queue_item(item).status, "Dead Letter")

	def test_a_send_the_platform_already_has_is_not_failed(self):
		"""Security review 2026-11-16 (high): a batch accepted by the platform whose answer was lost
		(a timeout, a dead worker) is sent again with the same client_ref; a platform that refuses
		the repeat answers CLIENT_REF_DUPLICATE with the first send's queue id. That was a final
		failure: the message, sent, was marked Failed for ever."""
		from whatsapp_next.providers.schemas import BatchError, BatchResult

		out, item = self._queued(1)[0]
		with fake_provider() as fp:
			fp.send_batch = lambda messages, batch_id: BatchResult(
				batch_id=batch_id,
				errors=tuple(
					BatchError(client_ref=m.client_ref, error="client_ref is already queued or sent", code="CLIENT_REF_DUPLICATE", queue_id="WAQ-FIRST-SEND")
					for m in messages
				),
			)
			counts = dispatch.dispatch_device_batch(self.device)
		self.assertEqual(counts.get("dead", 0), 0)
		qi = self._get_queue_item(item)
		self.assertEqual((qi.status, qi.platform_queue_id), ("Completed", "WAQ-FIRST-SEND"))
		self.assertNotEqual(self._get_outbound_log(out).status, "Failed")

	def test_a_stale_claim_the_platform_already_sent_is_not_sent_again(self):
		"""Security review 2026-11-16 (high): the worker died after the platform accepted the batch
		and before it recorded the answer; the receipts had moved the message to Delivered.
		Reconcile put it back to Queued (overwriting Delivered) and it was sent again."""
		from whatsapp_next.services import reconcile

		out, item = dispatch.create_and_enqueue(_build_outbound_spec(phone=P3))
		dispatch.claim_batch(self.device, 10)
		frappe.db.set_value("WhatsApp Queue Item", item, "claimed_at", add_to_date(now_datetime(), minutes=-20), update_modified=False)
		with status_writer():
			frappe.db.set_value("WhatsApp Log", out, "status", "Delivered")
		reconcile.requeue_stale_claims()
		self.assertEqual(self._get_outbound_log(out).status, "Delivered")
		self.assertEqual(self._get_queue_item(item).status, "Completed")

	def test_an_automatic_reply_waits_in_the_queue_while_the_platform_is_unreachable(self):
		"""Security review 2026-11-16 (medium): a reply sent at once (a command's receipt or help)
		was Failed for good when the platform could not be reached; it now waits in the queue and
		goes when the platform is back."""
		out = dispatch.create_outbound(_build_outbound_spec(body="dispatch-test reply"))
		with fake_provider() as fp:
			def unreachable(message):
				raise pex.TransientError("Platform connection failed", code="CONNECTION")

			fp.send_message = unreachable
			result = dispatch.send_now(out)
		self.assertFalse(result.ok)
		self.assertEqual(self._get_outbound_log(out).status, "Queued")
		self.assertTrue(frappe.db.exists("WhatsApp Queue Item", {"outbound_message": out}))

	def test_a_batch_carries_no_more_file_than_its_budget(self):
		"""Security review 2026-11-16 (medium): every message of a batch carries its own copy of its
		file, so a 20 MB video to 20 recipients built a ~530 MB request in the worker. A batch takes
		the messages whose files fit the budget (one at least); the others wait for the next run."""
		file_doc = frappe.get_doc(
			{"doctype": "File", "file_name": "dispatch-test-budget.txt", "content": "x" * 60, "is_private": 1}
		).insert(ignore_permissions=True)
		outs = [
			dispatch.create_and_enqueue(
				_build_outbound_spec(phone=p, body=None, message_type="Document", caption="dispatch-test file", attachment=file_doc.file_url)
			)
			for p in (P1, P2, P3)
		]
		sent = []
		with fake_provider() as fp, patch.object(dispatch, "BATCH_FILE_BUDGET_BYTES", 100):
			real = fp.send_batch

			def record(messages, batch_id):
				sent.append(len(messages))
				return real(messages, batch_id)

			fp.send_batch = record
			dispatch.dispatch_device_batch(self.device)
		self.assertEqual(sent, [1], "one 60-byte file fits a 100-byte budget, two do not")
		waiting = [self._get_queue_item(item).status for _out, item in outs]
		self.assertEqual(sorted(waiting), ["Completed", "Queued", "Queued"])
		self.assertTrue(all(self._get_queue_item(item).attempts == 0 for _o, item in outs if self._get_queue_item(item).status == "Queued"))

	def test_a_sign_in_failure_is_logged_once_not_every_minute(self):
		"""Security review 2026-11-16 (low): every failed call while the platform refused the keys
		wrote an Error Log entry per device, every minute and on every new message."""
		title = "WhatsApp dispatch: provider auth failed"
		ensure_settings(connection_status="OK")
		before = frappe.db.count("Error Log", {"method": title})
		self._queued(1)
		for _ in range(3):
			with fake_provider() as fp:
				fp.batch_mode = "auth"
				dispatch.dispatch_device_batch(self.device)
			frappe.db.set_value("WhatsApp Queue Item", {"status": "Queued"}, "next_attempt_at", None)
		self.assertEqual(frappe.db.count("Error Log", {"method": title}) - before, 1)
		ensure_settings(connection_status="Untested")

	def test_the_coherence_check_reads_only_pairs_that_drift(self):
		"""Security review 2026-11-16 (low): every 5 minutes the check read every Queue Item with its
		message for 7 days (Completed included) into Python, to find the few that drift."""
		from whatsapp_next.services import reconcile

		_coherent, item = self._queued(1)[0]
		drifting, item2 = dispatch.create_and_enqueue(_build_outbound_spec(phone=P3))
		with status_writer():
			frappe.db.set_value("WhatsApp Log", drifting, "status", "Read")  # Queued item, Read message
		pairs = {r.queue_item for r in reconcile._drifting_pairs()}
		self.assertIn(item2, pairs)
		self.assertNotIn(item, pairs)

	def test_batch_auth_failure_marks_settings(self):
		_out, item = self._queued(1)[0]
		with fake_provider() as fp:
			fp.batch_mode = "auth"
			counts = dispatch.dispatch_device_batch(self.device)
		self.assertEqual(counts["error_code"], "auth")
		self.assertEqual(self._get_queue_item(item).status, "Queued")
		self.assertEqual(frappe.db.get_single_value("WhatsApp Settings", "connection_status"), "Failed")
		ensure_settings(connection_status="Untested")

	# -- status application ----------------------------------------------------------

	def test_apply_status_reads_the_row_under_a_lock(self):
		"""Live E2E 2026-10-01: `message.sent` and `message.delivered` landed 100 ms apart on two
		workers, both read `Sending`, and the later write put a delivered message back to `Sent`.
		The status is read with `FOR UPDATE`, so the second receipt waits and sees the first."""
		out = dispatch.create_outbound(_build_outbound_spec())
		seen = []
		real = frappe.db.get_value

		def record_status_read_locks(doctype, *args, **kwargs):
			if doctype == "WhatsApp Log" and "status" in (args[1] if len(args) > 1 else []):
				seen.append(bool(kwargs.get("for_update")))
			return real(doctype, *args, **kwargs)

		with patch.object(frappe.db, "get_value", side_effect=record_status_read_locks):
			self.assertTrue(dispatch.apply_status(out, "Delivered"))
			self.assertFalse(dispatch.apply_status(out, "Sent"))  # the overtaken receipt
		self.assertEqual(seen, [True, True])
		row = frappe.db.get_value("WhatsApp Log", out, ["status", "sent_at", "delivered_at"], as_dict=True)
		self.assertEqual(row.status, "Delivered")
		self.assertTrue(row.sent_at and row.delivered_at)

	def test_the_document_a_message_is_about_gets_a_comment(self):
		"""The reference document's timeline says the message went out — once, not per receipt —
		and says so when it fails; a test send writes nothing there (owner, 2026-10-08)."""
		todo = frappe.get_doc({"doctype": "ToDo", "description": "dispatch-test comment"}).insert(
			ignore_permissions=True
		)
		comments = lambda: frappe.get_all(  # noqa: E731
			"Comment",
			filters={"reference_doctype": "ToDo", "reference_name": todo.name, "comment_type": "Info"},
			pluck="content",
		)
		try:
			out = dispatch.create_outbound(
				_build_outbound_spec(reference_doctype="ToDo", reference_name=todo.name)
			)
			dispatch.apply_status(out, "Sent", provider_message_id="pm-comment")
			dispatch.apply_status(out, "Delivered")
			dispatch.apply_status(out, "Read")
			self.assertEqual(len(comments()), 1)
			self.assertIn(out, comments()[0])

			failed = dispatch.create_outbound(
				_build_outbound_spec(reference_doctype="ToDo", reference_name=todo.name)
			)
			dispatch.apply_status(failed, "Failed", error_code="x", reason="number is not on WhatsApp")
			self.assertEqual(len(comments()), 2)
			self.assertTrue(any("number is not on WhatsApp" in c for c in comments()))

			test = dispatch.create_outbound(
				_build_outbound_spec(reference_doctype="ToDo", reference_name=todo.name, is_test=True)
			)
			dispatch.apply_status(test, "Sent", provider_message_id="pm-comment-test")
			self.assertEqual(len(comments()), 2)
		finally:
			frappe.db.delete("Comment", {"reference_doctype": "ToDo", "reference_name": todo.name})
			frappe.delete_doc("ToDo", todo.name, force=True, ignore_permissions=True)

	def test_the_comment_names_the_recipient_and_says_what_was_sent(self):
		"""The line reads «<name>: <the message>» — the Contact's name, else the name WhatsApp
		Numbers knows, else the number — with no "WhatsApp message sent to"; and it is the
		messaging service user's when one is set (owner, 2026-10-28)."""
		from whatsapp_next.tests import function_fixtures as ff

		todo = frappe.get_doc({"doctype": "ToDo", "description": "dispatch-test named comment"}).insert(
			ignore_permissions=True
		)
		rows = lambda: frappe.get_all(  # noqa: E731
			"Comment",
			filters={"reference_doctype": "ToDo", "reference_name": todo.name, "comment_type": "Info"},
			fields=["content", "owner"],
			order_by="creation asc",
		)
		number = frappe.db.get_value(
			"WhatsApp Number", {"phone_e164": P2}, ["name", "saved_name", "display_name"], as_dict=True
		)
		try:
			ensure_settings(enable_commands=0, command_service_user=None)
			out = dispatch.create_outbound(
				_build_outbound_spec(
					phone=P1, body="Your invoice is paid", reference_doctype="ToDo", reference_name=todo.name
				)
			)
			dispatch.apply_status(out, "Sent", provider_message_id="pm-named-1")
			first = rows()[-1]
			self.assertNotIn("WhatsApp message sent to", first.content)
			self.assertIn("Your invoice is paid", first.content)
			self.assertIn(P1, first.content)  # no contact and no known name: the number

			if number:
				frappe.db.set_value("WhatsApp Number", number.name, "saved_name", "Test Contact")
			else:
				frappe.get_doc(
					{"doctype": "WhatsApp Number", "phone_e164": P2, "phone": P2, "saved_name": "Test Contact"}
				).insert(ignore_permissions=True)
			user = ff.ensure_service_user()
			ensure_settings(command_service_user=user)
			named = dispatch.create_outbound(
				_build_outbound_spec(
					phone=P2, body="Second", reference_doctype="ToDo", reference_name=todo.name
				)
			)
			dispatch.apply_status(named, "Sent", provider_message_id="pm-named-2")
			second = rows()[-1]
			self.assertIn("<b>Test Contact</b>: Second", second.content)
			self.assertNotIn(P2, second.content)
			self.assertEqual(second.owner, user)
		finally:
			if number:
				frappe.db.set_value("WhatsApp Number", number.name, "saved_name", number.saved_name)
			else:
				frappe.db.delete("WhatsApp Number", {"phone_e164": P2, "saved_name": "Test Contact"})
			frappe.db.delete("Comment", {"reference_doctype": "ToDo", "reference_name": todo.name})
			frappe.delete_doc("ToDo", todo.name, force=True, ignore_permissions=True)

	def test_the_document_hears_of_a_message_the_queue_sent_or_gave_up_on(self):
		"""The queue path writes the same timeline lines as a webhook: a message sent through
		`dispatch_device_batch` gets its "sent" line on the platform's receipt, and one the queue
		dead-letters (rejected at hand-over) gets its "could not be sent" line, once."""
		todo = frappe.get_doc({"doctype": "ToDo", "description": "dispatch-test queue comment"}).insert(
			ignore_permissions=True
		)
		comments = lambda: frappe.get_all(  # noqa: E731
			"Comment",
			filters={"reference_doctype": "ToDo", "reference_name": todo.name, "comment_type": "Info"},
			pluck="content",
		)
		try:
			ok, _item = dispatch.create_and_enqueue(
				_build_outbound_spec(phone=P1, reference_doctype="ToDo", reference_name=todo.name)
			)
			with fake_provider():
				self.assertEqual(dispatch.dispatch_device_batch(self.device)["accepted"], 1)
			self.assertEqual(comments(), [])  # handed over, not sent yet
			dispatch.apply_status(ok, "Sent", provider_message_id="pm-queue-comment")
			self.assertEqual(len(comments()), 1)
			self.assertIn(ok, comments()[0])

			bad, item = dispatch.create_and_enqueue(
				_build_outbound_spec(phone=P2, reference_doctype="ToDo", reference_name=todo.name)
			)
			with fake_provider() as fp:
				fp.batch_mode = "error"
				self.assertEqual(dispatch.dispatch_device_batch(self.device)["dead"], 1)
			self.assertEqual(self._get_queue_item(item).status, "Dead Letter")
			self.assertEqual(len(comments()), 2)
			failed = [c for c in comments() if bad in c]
			self.assertEqual(len(failed), 1)
			reason = frappe.db.get_value("WhatsApp Log", bad, "error_message")
			self.assertIn(frappe.utils.escape_html(reason), failed[0])
		finally:
			frappe.db.delete("Comment", {"reference_doctype": "ToDo", "reference_name": todo.name})
			frappe.delete_doc("ToDo", todo.name, force=True, ignore_permissions=True)
			frappe.db.commit()

	def test_poll_keeps_the_id_its_results_are_asked_by(self):
		"""The provider message id of a poll is the poll's id: stored on `Sent`, so the campaign's
		poll results find the polls that went out (nothing wrote it before; results read "sent 0")."""
		out = dispatch.create_outbound(
			_build_outbound_spec(
				message_type="Poll", body=None, poll_question="dispatch-test?", poll_options=["a", "b"]
			)
		)
		self.assertTrue(dispatch.apply_status(out, "Sent", provider_message_id="poll-pm-1"))
		self.assertEqual(frappe.db.get_value("WhatsApp Log", out, "poll_id"), "poll-pm-1")
		text = dispatch.create_outbound(_build_outbound_spec())
		dispatch.apply_status(text, "Sent", provider_message_id="pm-text")
		self.assertFalse(frappe.db.get_value("WhatsApp Log", text, "poll_id"))

	def test_apply_status_forward_only(self):
		out = dispatch.create_outbound(_build_outbound_spec())
		self.assertTrue(dispatch.apply_status(out, "Sent", provider_message_id="pm-1"))
		self.assertTrue(dispatch.apply_status(out, "Read"))
		self.assertFalse(dispatch.apply_status(out, "Delivered"))  # backwards
		self.assertEqual(self._get_outbound_log(out).status, "Read")
		self.assertTrue(
			dispatch.apply_status(out, "Failed", error_code="platform_rejected", reason="late failure")
		)
		self.assertFalse(dispatch.apply_status(out, "Sent"))  # final
		self.assertEqual(self._get_outbound_log(out).error_code, "platform_rejected")
		held = dispatch.create_outbound(_build_outbound_spec(phone=P2))
		dispatch.apply_status(held, "Held", reason="quota")
		self.assertEqual(self._get_outbound_log(held).held_reason, "quota")
		dispatch.apply_status(held, "Sent")
		self.assertEqual(
			(self._get_outbound_log(held).status, self._get_outbound_log(held).held_reason), ("Sent", None)
		)
		self.assertFalse(dispatch.apply_status("no-such-row", "Sent"))

	def test_a_read_that_overtakes_delivered_fills_delivered_at(self):
		out = dispatch.create_outbound(_build_outbound_spec())
		dispatch.apply_status(out, "Sent", provider_message_id="pm-read")
		self.assertTrue(dispatch.apply_status(out, "Read"))
		self.assertFalse(dispatch.apply_status(out, "Delivered"))  # backwards, but not lost:
		row = frappe.db.get_value("WhatsApp Log", out, ["delivered_at", "read_at"], as_dict=True)
		self.assertEqual(row.delivered_at, row.read_at)

	def test_a_repeated_receipt_keeps_the_first_time(self):
		"""The platform retries a receipt under a new event id: the second copy changes nothing,
		and a `delivered` that arrives with no `sent` before it still says when it was sent."""
		out = dispatch.create_outbound(_build_outbound_spec())
		first = add_to_date(now_datetime(), minutes=-5)
		self.assertTrue(dispatch.apply_status(out, "Delivered", at=first, provider_message_id="pm-rep"))
		self.assertFalse(
			dispatch.apply_status(out, "Delivered", at=now_datetime(), provider_message_id="pm-rep")
		)
		row = frappe.db.get_value("WhatsApp Log", out, ["sent_at", "delivered_at"], as_dict=True)
		self.assertEqual((row.sent_at, row.delivered_at), (first, first))
		# a repeat that brings an id the row lacked completes it, still without moving the time
		self.assertTrue(
			dispatch.apply_status(out, "Delivered", at=now_datetime(), platform_message_log="PML-rep")
		)
		self.assertEqual(frappe.db.get_value("WhatsApp Log", out, "delivered_at"), first)

	def test_a_late_failure_closes_its_queue_item(self):
		"""Taken by the platform (`Completed`), failed later: the queue item says so, with the
		platform's error, instead of `Completed` beside a failed message."""
		out, item = self._queued(1)[0]
		frappe.db.set_value(
			"WhatsApp Queue Item",
			item,
			{"status": "Completed", "last_error_code": "timeout"},
			update_modified=False,
		)
		self.assertTrue(
			dispatch.apply_status(
				out, "Failed", error_code="recipient_not_registered", reason="Personal ID is Not Registered"
			)
		)
		row = self._get_queue_item(item)
		self.assertEqual(
			(row.status, row.last_error_code, row.dead_letter_reason),
			("Dead Letter", "recipient_not_registered", "Personal ID is Not Registered"),
		)
		self.assertEqual(reconcile.assert_coherence(), [])

	def test_status_of_a_campaign_message_recounts_its_campaign(self):
		"""The hand-off counts rows still `Sending`; the platform's answer must count them again."""
		refresh = "whatsapp_next.services.campaign_runner.refresh_counters"
		out = dispatch.create_outbound(_build_outbound_spec())
		frappe.db.set_value("WhatsApp Log", out, "campaign", "WA-CAMP-TEST-CNT", update_modified=False)
		with patch.object(frappe, "enqueue") as enq:
			self.assertTrue(dispatch.apply_status(out, "Sent", provider_message_id="pm-cnt"))
		calls = [c for c in enq.call_args_list if c.args and c.args[0] == refresh]
		self.assertEqual(len(calls), 1)
		self.assertEqual(calls[0].kwargs["campaign"], "WA-CAMP-TEST-CNT")
		self.assertTrue(calls[0].kwargs["enqueue_after_commit"])
		plain = dispatch.create_outbound(_build_outbound_spec(phone=P2))
		with patch.object(frappe, "enqueue") as enq:
			dispatch.apply_status(plain, "Sent")
		self.assertFalse([c for c in enq.call_args_list if c.args and c.args[0] == refresh])

	def test_a_nameless_message_takes_the_name_the_system_knows(self):
		"""A reply to a sender WhatsApp sent without a push name: the number's contact names it."""
		from whatsapp_next.services.guards import status_writer
		from whatsapp_next.tests.conftest_frappe import delete_all, ensure_contact

		contact = ensure_contact("Dispatch Named Contact", P3)
		delete_all("WhatsApp Number", {"name": P3})
		with status_writer():
			frappe.get_doc(
				{
					"doctype": "WhatsApp Number",
					"phone_e164": P3,
					"contact": contact,
					"display_name": "Dispatch Named Contact",
				}
			).insert(ignore_permissions=True)
		try:
			out = dispatch.create_outbound(
				_build_outbound_spec(phone=P3, source_type="Command Reply", skip_policy=True)
			)
			row = frappe.db.get_value("WhatsApp Log", out, ["display_name", "contact"], as_dict=True)
			self.assertEqual((row.display_name, row.contact), ("Dispatch Named Contact", contact))
			given = dispatch.create_outbound(_build_outbound_spec(phone=P3, display_name="Given Name"))
			self.assertEqual(frappe.db.get_value("WhatsApp Log", given, "display_name"), "Given Name")
		finally:
			delete_all("WhatsApp Number", {"name": P3})
			delete_all("Contact", {"first_name": "Dispatch Named Contact"})

	def test_send_test_message(self):
		out = dispatch.create_outbound(_build_outbound_spec(is_test=True))
		with fake_provider():
			result = dispatch.send_test_message(out)
		self.assertTrue(result.ok)
		log = self._get_outbound_log(out)
		self.assertEqual((log.status, log.attempts), ("Sent", 1))
		self.assertTrue(log.provider_message_id.startswith("pm-"))
		out2 = dispatch.create_outbound(_build_outbound_spec(is_test=True, phone=P2))
		with fake_provider() as fp:
			fp.send_mode = "rejected"
			result = dispatch.send_test_message(out2)
		self.assertFalse(result.ok)
		self.assertEqual(
			(self._get_outbound_log(out2).status, self._get_outbound_log(out2).error_code),
			("Failed", "insufficient_balance"),
		)

	# -- queue management ------------------------------------------------------------

	def test_pause_resume_delete_rows(self):
		(_o1, i1), (o2, i2) = self._queued(2)
		with as_user("WhatsApp Manager"):
			self.assertEqual(dispatch.pause_items([i1, i2], reason="hold"), 2)
			self.assertEqual(self._get_queue_item(i1).status, "Paused")
			self.assertEqual(dispatch.claim_batch(self.device, 10), [])
			self.assertEqual(dispatch.resume_items([i1]), 1)
			self.assertEqual(self._get_queue_item(i1).status, "Queued")
			claimed = dispatch.claim_batch(self.device, 10)
			self.assertEqual([c.name for c in claimed], [i1])
			with self.assertRaises(WAStateConflictError):
				dispatch.delete_items([i1, i2], reason="x")
			self.assertEqual(dispatch.delete_items([i2], reason="no longer needed"), 1)
			self.assertEqual(
				(self._get_queue_item(i2).status, self._get_outbound_log(o2).status), ("Deleted", "Cancelled")
			)
			self.assertEqual(frappe.db.count("WhatsApp Queue Item", {"name": i2}), 1)  # never removed
		actions = [
			r.action
			for r in frappe.get_all(
				"WhatsApp Audit Log",
				filters={"action": ("in", ["Queue Paused", "Queue Resumed", "Queue Items Deleted"])},
				fields=["action"],
			)
		]
		self.assertEqual(sorted(actions), ["Queue Items Deleted", "Queue Paused", "Queue Resumed"])

	def test_global_pause_and_rate(self):
		self._queued(1)
		with as_user("WhatsApp Manager"):
			dispatch.pause_queue(reason="maintenance")
			self.assertEqual(dispatch.dispatch_tick(), [])
			self.assertEqual(dispatch.dispatch_device_batch(self.device), {"skipped": 1})
			summary = dispatch.queue_summary(self.device)
			self.assertTrue(summary["paused_globally"])
			self.assertEqual(summary["queued"], 1)
			dispatch.resume_queue()
			self.assertFalse(dispatch.queue_summary()["paused_globally"])
			self.assertEqual(dispatch.set_rate(30), 30)
			with self.assertRaises(WAValidationError):
				dispatch.set_rate(2)
			ensure_settings(plan_messages_per_minute=10, messages_per_minute=10)
			with self.assertRaises(WAValidationError):
				dispatch.set_rate(20)
			ensure_settings(plan_messages_per_minute=0, messages_per_minute=20)

	# -- reconcile -------------------------------------------------------------------

	def test_reconcile_handed_over_and_stale(self):
		(o1, _i1), (o2, i2) = self._queued(2)
		with fake_provider() as fp:
			dispatch.dispatch_device_batch(self.device)
			old = add_to_date(now_datetime(), minutes=-15)
			frappe.db.set_value("WhatsApp Log", o1, "modified", old, update_modified=False)
			frappe.db.set_value("WhatsApp Log", o2, "modified", old, update_modified=False)
			fp.statuses[o1] = MessageStatus(
				client_ref=o1, queue_id="MQ-x", status="Sent", provider_message_id="pm-9"
			)
			fp.statuses.pop(o2)  # unknown to the platform
			counts = reconcile.reconcile_handed_over()
			self.assertEqual((counts["resolved"], counts["requeued"]), (1, 1))
			self.assertEqual(
				(self._get_outbound_log(o1).status, self._get_outbound_log(o1).provider_message_id),
				("Sent", "pm-9"),
			)
			self.assertEqual(
				(self._get_outbound_log(o2).status, self._get_queue_item(i2).status), ("Queued", "Queued")
			)
			# second unknown → Failed
			dispatch.dispatch_device_batch(self.device)
			frappe.db.set_value("WhatsApp Log", o2, "modified", old, update_modified=False)
			fp.statuses.pop(o2, None)
			counts = reconcile.reconcile_handed_over()
			self.assertEqual(counts["failed_unknown"], 1)
			self.assertEqual(self._get_outbound_log(o2).status, "Failed")
		# stale claim
		o3, i3 = dispatch.create_and_enqueue(_build_outbound_spec(phone=P3))
		dispatch.claim_batch(self.device, 10)
		frappe.db.set_value(
			"WhatsApp Queue Item",
			i3,
			"claimed_at",
			add_to_date(now_datetime(), minutes=-20),
			update_modified=False,
		)
		self.assertEqual(reconcile.requeue_stale_claims(), 1)
		self.assertEqual(
			(self._get_queue_item(i3).status, self._get_outbound_log(o3).status), ("Queued", "Queued")
		)
		# coherence: drift fixed from the queue item
		with status_writer():
			frappe.db.set_value("WhatsApp Log", o3, "status", "Sending")
		drifts = reconcile.assert_coherence(fix=True)
		self.assertEqual(
			[(d.queue_status, d.outbound_status, d.fixed_to) for d in drifts],
			[("Queued", "Sending", "Queued")],
		)
		self.assertEqual(reconcile.assert_coherence(), [])

	def test_a_message_failed_by_the_coherence_fix_tells_its_document(self):
		"""A dead-lettered queue item beside a message still `Sending` is fixed to `Failed`; the
		document the message was about gets its "could not be sent" line, as for any failure."""
		todo = frappe.get_doc({"doctype": "ToDo", "description": "dispatch-test coherence"}).insert(
			ignore_permissions=True
		)
		try:
			out, item = dispatch.create_and_enqueue(
				_build_outbound_spec(phone=P3, reference_doctype="ToDo", reference_name=todo.name)
			)
			with status_writer():
				frappe.db.set_value("WhatsApp Queue Item", item, "status", "Dead Letter")
				frappe.db.set_value("WhatsApp Log", out, "status", "Sending")
			drifts = reconcile.assert_coherence(fix=True)
			self.assertIn(
				("Dead Letter", "Sending", "Failed"),
				[(d.queue_status, d.outbound_status, d.fixed_to) for d in drifts],
			)
			comments = frappe.get_all(
				"Comment",
				filters={"reference_doctype": "ToDo", "reference_name": todo.name, "comment_type": "Info"},
				pluck="content",
			)
			self.assertEqual(len(comments), 1)
			self.assertIn(out, comments[0])
		finally:
			frappe.db.delete("Comment", {"reference_doctype": "ToDo", "reference_name": todo.name})
			frappe.delete_doc("ToDo", todo.name, force=True, ignore_permissions=True)

	# -- quick send ------------------------------------------------------------------

	def test_quick_send_compose_and_helpers(self):
		_out, item = quick_send.compose(_build_outbound_spec())
		self.assertEqual(self._get_queue_item(item).priority, 1)
		with self.assertRaises(WAValidationError):
			quick_send.compose(_build_outbound_spec(source_type="Campaign"))
		ensure_settings(queue_paused=1)
		self.assertEqual(quick_send.warnings_for(self.device), ["queue_paused"])
		ensure_settings(queue_paused=0)
		self.assertEqual(quick_send.warnings_for("no-such-device"), ["device_offline"])
		rec = quick_send.resolve_recipient(phone="+967784499996")
		self.assertEqual((rec["phone_e164"], rec["known"], rec["blacklisted"]), (P1, True, False))
		with self.assertRaises(WAInvalidPhoneError):
			quick_send.resolve_recipient(phone="abc")
		pv = quick_send.preview_message_body(body="dispatch-test {{ recipient.display_name }}")
		self.assertTrue(pv["body"].startswith("dispatch-test"))
		self.assertEqual(
			quick_send.preview_message_body(body="{{ x ")["errors"][0][:19], "TemplateSyntaxError"
		)
