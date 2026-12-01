// whatsapp.ui.AlertEditor — one window to create, edit, look at and try a scheduled alert (a report or a
// message that goes out daily, weekly, monthly…). The alert is written as four short answers, each
// in its own card that ticks itself green once it is complete:
//
//   1 When     every day / week / month / quarter / year — weekday chips, a 28-day grid, month
//              chips and a time with quick picks — read back as one sentence with the next runs.
//   2 What     a report (searched), its filters as rows (a fixed value or a date that moves: today,
//              month start, last N days…) and the file it attaches; or only a message. The text is
//              custom with insertable variables, or a saved template.
//   3 To whom  users, roles, numbers, or a column of the report (one message per value), as chips.
//   4 From     the device that sends it, as cards with their state.
//
// Beside them, a live preview of the unsaved draft — the message as the first recipient gets it,
// the file it attaches, how many rows and recipients, the next runs, and what is still missing —
// refreshed as you type. Under it, "Send a test" sends the draft once to one number; a saved alert
// also shows what it sent last and can run now.
//
// Portable: it knows nothing about the host app. The host passes the data source as functions —
// see README.md. Colours are the product tokens (`--whatsapp-*`); offsets are logical, so RTL needs nothing.

frappe.provide("whatsapp.ui");

(function () {
	const escape_html = (v) => whatsapp.ui.escape(v == null ? "" : v);
	const WEEK_ORDER = ["Saturday", "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday"];
	const JS_DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
	const PERIOD_LABEL = () => ({
		Daily: __("Every day"),
		Weekly: __("Every week"),
		Monthly: __("Every month"),
		Quarterly: __("Every quarter"),
		Yearly: __("Every year"),
	});
	const TYPE_META = () => ({
		User: { icon: "user", label: __("User"), hint: __("Their mobile number from their user profile") },
		Role: { icon: "users", label: __("Role", null, "alert recipient"), hint: __("Every enabled user with this role") },
		Phone: { icon: "chat", label: __("Number"), hint: __("Any WhatsApp number") },
		"Report Column": { icon: "table", label: __("Report column"), hint: __("One message per number in this column, with only that number's rows") },
	});

	class AlertEditor {
		/**
		 * @param {Object} opts
		 * @param {string|null} opts.name — the alert to open; empty for a new one
		 * @param {Function} opts.load — `(name) → {alert, stats, recent[], options, devices[], templates[], tokens[], variables[], png_available, me, can_write, can_delete}`
		 * @param {Function} opts.preview — `(payload) → {problem, next_runs[], row_count, recipients[], recipients_count, message, attachment, error}`
		 * @param {Function} opts.save — `(payload) → {name}`
		 * @param {Function} [opts.remove] — `(name)`
		 * @param {Function} [opts.set_enabled] — `(name, enabled)`
		 * @param {Function} [opts.send_test] — `(payload, phone) → {phone_e164}`
		 * @param {Function} [opts.run_now] — `(name)`
		 * @param {Function} opts.search — `(kind, txt, extra) → [{value, label, description}]`; kinds report · user · role · print_format · letter_head · language; a print format's `extra` is `{report}`, the report it prints
		 * @param {Function} [opts.report_columns] — `(report, filters) → [{fieldname, label}]`
		 * @param {Function} [opts.on_saved] — `(result)` after a save, a switch or a delete
		 * @param {Function} [opts.on_close]
		 */
		constructor(opts = {}) {
			this.opts = opts;
			this.ui = {
				add_q: "",
				tpl_q: "",
				results: [],
				pick_open: null, // "report" | "recipient" | "print_format" | "letter_head" | "language"
				json_mode: false,
				preview: null,
				previewing: false,
				saving: false,
				testing: false,
				test_phone: "",
				columns: null,
				columns_for: null,
				labels: {},
			};
			this.data = null;
			this.draft = null;
			this.clean = null;
			this.build_editor_shell();
			this.load_alert(opts.name || null);
		}

		// ---- shell ---------------------------------------------------------------------------------

		build_editor_shell() {
			this.id = whatsapp.ui.unique_dom_id("whatsapp-kit-alert-editor");
			this.previous_focus = document.activeElement;
			this.$root = $(`
				<div class="whatsapp-kit whatsapp-kit-alert-editor-layer" role="presentation">
					<div class="whatsapp-kit-alert-editor-backdrop" data-act="close"></div>
					<div class="whatsapp-kit-alert-editor" role="dialog" aria-modal="true" aria-labelledby="${this.id}-title">
						<div class="whatsapp-kit-alert-editor__loading">${escape_html(__("Loading…"))}</div>
					</div>
				</div>`).appendTo(document.body);
			this.$dlg = this.$root.find(".whatsapp-kit-alert-editor");
			$("body").addClass("whatsapp-kit-alert-editor-open");
			this.$root.on("click", "[data-act]", (e) => this.on_act(e));
			// a Link drop-down that opens near the bottom (the device picker) is brought into view by
			// scrolling the column it is in; the window itself never scrolls (owner, 2026-11-10)
			this.$root.on("awesomplete-open", "input", (e) => {
				const list = e.target.parentElement && e.target.parentElement.querySelector("ul");
				if (list) window.requestAnimationFrame(() => list.scrollIntoView({ block: "nearest" }));
			});
			this.$root.on("input", "[data-in]", (e) => this.on_input(e));
			this.$root.on("change", "[data-ch]", (e) => this.on_change(e));
			this.$root.on("keydown", (e) => this.on_key(e));
			// a picker lists its first choices as soon as it is focused
			this.$root.on("focusin", "[data-in=pick_q]", (e) => {
				const kind = $(e.currentTarget).data("kind");
				if (this.ui.pick_open === kind) return;
				this.ui.pick_open = kind;
				this.ui.add_q = $(e.currentTarget).val() || "";
				this.ui.searching = true;
				this.run_search();
			});
			this.$root.on("mousedown", (e) => {
				if (this.ui.pick_open && !$(e.target).closest(".whatsapp-kit-alert-editor__pick").length) this.close_pick();
			});
			this.untrap = whatsapp.ui.trap_focus(this.$root);
			this.install_report_shim();
			this.refresh_preview = whatsapp.ui.debounce(() => this.run_preview(), 600);
			this.search_later = whatsapp.ui.debounce(() => this.run_search(), 250);
		}

		close(force = false) {
			if (!force && this.is_dirty()) {
				frappe.confirm(__("Discard unsaved changes?"), () => this.close(true));
				return;
			}
			this.untrap && this.untrap();
			frappe.query_report = this._prev_query_report;
			$("body").removeClass("whatsapp-kit-alert-editor-open");
			this.$root.remove();
			if (this.previous_focus && this.previous_focus.focus) this.previous_focus.focus();
			this.opts.on_close && this.opts.on_close();
		}

		async load_alert(name) {
			try {
				this.data = await this.opts.load(name);
				this.draft = this.build_draft_from_alert(this.data.alert);
				this.clean = JSON.stringify(this.draft);
				this.ui.test_phone = whatsapp.ui.test_phone.get() || (this.data.me && this.data.me.phone) || "";
				this.render();
				const $name = this.$root.find("[data-in=alert_name]");
				if (!this.draft.name) $name.trigger("focus");
				this.run_preview();
				if (this.draft.report) {
					this.load_report_filters();
					this.load_columns();
				}
			} catch (err) {
				this.$dlg.html(`
					<div class="whatsapp-kit-alert-editor__loading" role="alert">
						<span>${escape_html(err && err.message ? err.message : __("Something went wrong. Please try again."))}</span>
						<button type="button" class="whatsapp-kit-alert-editor__button" data-act="close">${escape_html(__("Close"))}</button>
					</div>`);
			}
		}

		build_draft_from_alert(a) {
			const filters = this.parse_filters(a.filters_json, a.dynamic_filters_json);
			return {
				name: a.name || null,
				alert_name: a.alert_name || "",
				enabled: cint(a.enabled),
				periodicity: a.periodicity || "Daily",
				day_of_week: a.day_of_week || "Sunday",
				day_of_month: cint(a.day_of_month) || 1,
				month_of_year: a.month_of_year || "January",
				notification_time: a.notification_time || "08:00",
				content_type: a.content_type || "Report",
				report: a.report || null,
				filters: filters.rows,
				filters_raw: filters.raw,
				rf: this.parse_report_filters(a.filters_json, a.dynamic_filters_json),
				builder: this.parse_builder(a.filters_json),
				template: a.template || null,
				message: a.message || "",
				body_mode: a.template ? "template" : "custom",
				attachment_format: a.attachment_format || "PDF",
				print_format: a.print_format || null,
				letter_head: a.letter_head || null,
				language: a.language || null,
				device: a.device || null,
				recipients: (a.recipients || []).map((r) => ({
					recipient_type: r.recipient_type,
					user: r.user || null,
					role: r.role || null,
					phone: r.phone || r.phone_e164 || null,
					report_column: r.report_column || null,
				})),
			};
		}

		/** A report's own filters: `{values{field: value}, tokens{field: "today" | "last_days:7"}}`. */
		parse_report_filters(static_json, dynamic_json) {
			const parse_json_object = (t) => {
				try {
					const v = typeof t === "string" ? JSON.parse(t) : t;
					return v && typeof v === "object" && !Array.isArray(v) ? v : {};
				} catch (e) {
					return {};
				}
			};
			return { values: parse_json_object(static_json), tokens: parse_json_object(dynamic_json) };
		}

		/** A Report Builder report's filters, as Frappe list filters, or null. */
		parse_builder(static_json) {
			try {
				const v = typeof static_json === "string" ? JSON.parse(static_json) : static_json;
				return Array.isArray(v) ? v : null;
			} catch (e) {
				return null;
			}
		}

		/** Filters as rows `{field, mode: "value"|"token", value, token, n}`; `raw` when they do not fit rows. */
		parse_filters(static_json, dynamic_json) {
			const parse_json_or_null = (t) => {
				if (!t) return {};
				try {
					return typeof t === "string" ? JSON.parse(t) : t;
				} catch (e) {
					return null;
				}
			};
			const st = parse_json_or_null(static_json);
			const dy = parse_json_or_null(dynamic_json);
			const raw = { filters_json: static_json || "", dynamic_filters_json: dynamic_json || "" };
			if (st === null || dy === null || Array.isArray(st) || Array.isArray(dy)) return { rows: [], raw };
			const rows = [];
			Object.entries(st || {}).forEach(([field, value]) => {
				if (value !== null && typeof value === "object") return;
				rows.push({ field, mode: "value", value: value == null ? "" : String(value), token: "today", n: 7 });
			});
			Object.entries(dy || {}).forEach(([field, token]) => {
				const m = /^(\w+):(\d+)$/.exec(String(token));
				rows.push({ field, mode: "token", value: "", token: m ? `${m[1]}:N` : String(token), n: m ? cint(m[2]) : 7 });
			});
			const lossless = Object.values(st || {}).every((v) => v === null || typeof v !== "object");
			return { rows, raw: lossless ? null : raw };
		}

		payload() {
			const draft = this.draft;
			const out = {
				alert_name: draft.alert_name,
				enabled: draft.enabled,
				periodicity: draft.periodicity,
				day_of_week: draft.day_of_week,
				day_of_month: draft.day_of_month,
				month_of_year: draft.month_of_year,
				notification_time: draft.notification_time,
				content_type: draft.content_type,
				report: draft.content_type === "Report" ? draft.report : null,
				template: draft.body_mode === "template" ? draft.template : null,
				message: draft.body_mode === "custom" ? draft.message : draft.message || null,
				attachment_format: draft.content_type === "Report" ? draft.attachment_format : "None",
				print_format: draft.print_format,
				letter_head: draft.letter_head,
				language: draft.language,
				device: draft.device,
				recipients: draft.recipients.filter((r) => draft.content_type === "Report" || r.recipient_type !== "Report Column"),
			};
			if (draft.name) out.name = draft.name;
			const mode = this.ui.filter_mode;
			if (mode === "builder") {
				out.filters_json = draft.builder && draft.builder.length ? JSON.stringify(draft.builder) : null;
				out.dynamic_filters_json = null;
			} else if (mode === "report") {
				const values = {};
				Object.entries(draft.rf.values || {}).forEach(([k, v]) => {
					if (draft.rf.tokens[k] || v === "" || v == null || (Array.isArray(v) && !v.length)) return;
					values[k] = v;
				});
				out.filters_json = Object.keys(values).length ? JSON.stringify(values) : null;
				out.dynamic_filters_json = Object.keys(draft.rf.tokens || {}).length ? JSON.stringify(draft.rf.tokens) : null;
			} else if (this.ui.json_mode || draft.filters_raw) {
				const raw = draft.filters_raw || {};
				out.filters_json = raw.filters_json || null;
				out.dynamic_filters_json = raw.dynamic_filters_json || null;
			} else {
				const st = {};
				const dy = {};
				draft.filters.forEach((f) => {
					const field = (f.field || "").trim();
					if (!field) return;
					if (f.mode === "token") dy[field] = f.token.endsWith(":N") ? f.token.replace(":N", `:${cint(f.n) || 1}`) : f.token;
					else st[field] = f.value;
				});
				out.filters_json = Object.keys(st).length ? JSON.stringify(st) : null;
				out.dynamic_filters_json = Object.keys(dy).length ? JSON.stringify(dy) : null;
			}
			if (draft.content_type !== "Report") {
				out.filters_json = null;
				out.dynamic_filters_json = null;
			}
			return out;
		}

		is_dirty() {
			return !!this.draft && this.clean !== JSON.stringify(this.draft);
		}

		/** A change to the draft: redraw what depends on it and ask for a new preview. */
		changed({ redraw = [], preview = true } = {}) {
			redraw.forEach((part) => this[`draw_${part}`] && this[`draw_${part}`]());
			this.draw_head_state();
			this.draw_foot();
			if (preview) {
				this.ui.previewing = true;
				this.draw_status();
				this.refresh_preview();
			}
		}

		// ---- render --------------------------------------------------------------------------------

		render() {
			const draft = this.draft;
			this.$dlg.html(`
				<header class="whatsapp-kit-alert-editor__head">
					<span class="whatsapp-kit-alert-editor__mark" aria-hidden="true">${whatsapp.ui.inline_icon_html("clock", "md")}</span>
					<div class="whatsapp-kit-alert-editor__heading">
						<h2 id="${this.id}-title" class="sr-only">${escape_html(draft.name ? __("Edit alert") : __("New alert"))}</h2>
						<input type="text" class="whatsapp-kit-alert-editor__name" data-in="alert_name" data-whatsapp-bare maxlength="140"
							value="${escape_html(draft.alert_name)}" placeholder="${escape_html(__("Name this alert…"))}" aria-label="${escape_html(__("Alert name"))}">
						<p class="whatsapp-kit-alert-editor__sentence" data-slot="sentence"></p>
					</div>
					<span class="whatsapp-kit-alert-editor__dirty" data-slot="dirty" hidden>${escape_html(__("Not saved"))}</span>
					<label class="whatsapp-toggle whatsapp-kit-alert-editor__enabled" title="${escape_html(__("The alert runs on its schedule only when it is on"))}">
						<input type="checkbox" data-ch="enabled" ${draft.enabled ? "checked" : ""}>
						<span class="whatsapp-toggle__track"></span>
						<span class="whatsapp-toggle__label" data-slot="enabled-label"></span>
					</label>
					${this.opts.form_doctype && draft.name ? whatsapp.ui.form_button_html() : ""}
					<button type="button" class="whatsapp-kit-alert-editor__icon" data-act="close" aria-label="${escape_html(__("Close"))}" title="${escape_html(__("Close (Esc)"))}">${whatsapp.ui.inline_icon_html("x", "md")}</button>
				</header>
				<div class="whatsapp-kit-alert-editor__main">
					<div class="whatsapp-kit-alert-editor__build">
						<section class="whatsapp-kit-alert-editor__step" data-step="when"></section>
						<section class="whatsapp-kit-alert-editor__step" data-step="what"></section>
						<section class="whatsapp-kit-alert-editor__step" data-step="who"></section>
						<section class="whatsapp-kit-alert-editor__step" data-step="from"></section>
					</div>
					<aside class="whatsapp-kit-alert-editor__side" aria-label="${escape_html(__("Preview"))}">
						<div data-slot="preview"></div>
						<div data-slot="test"></div>
						<div data-slot="history"></div>
					</aside>
				</div>
				<footer class="whatsapp-kit-alert-editor__foot" data-slot="foot"></footer>`);
			this.draw_when();
			this.draw_what();
			this.draw_who();
			this.draw_from();
			this.draw_preview();
			this.draw_test();
			this.draw_history();
			this.draw_head_state();
			this.draw_foot();
		}

		step_head(n, key, title, done, note) {
			return `
				<header class="whatsapp-kit-alert-editor__step-head">
					<span class="whatsapp-kit-alert-editor__number${done ? " is-done" : ""}" aria-hidden="true">${done ? whatsapp.ui.inline_icon_html("tick", "sm") : n}</span>
					<span class="whatsapp-kit-alert-editor__step-title"><strong>${escape_html(title)}</strong>${note ? `<span>${escape_html(note)}</span>` : ""}</span>
					<span class="sr-only">${escape_html(done ? __("Complete") : __("Not complete yet"))}</span>
				</header>`;
		}

		toggle_chip_html(label, { act, value, on, disabled, title, wide } = {}) {
			return `<button type="button" class="whatsapp-kit-alert-editor__chip${on ? " is-on" : ""}${wide ? " whatsapp-kit-alert-editor__chip--wide" : ""}" data-act="${escape_html(act)}" data-value="${escape_html(value)}" aria-pressed="${on ? "true" : "false"}"${disabled ? " disabled" : ""}${title ? ` title="${escape_html(title)}"` : ""}>${escape_html(label)}</button>`;
		}

		segmented_control_html(act, options, value, label) {
			return `<div class="whatsapp-segmented whatsapp-kit-alert-editor__segment" role="radiogroup" aria-label="${escape_html(label)}">${options
				.map(
					(o) =>
						`<button type="button" class="whatsapp-segmented__option" role="radio" aria-checked="${o.value === value}" data-act="${escape_html(act)}" data-value="${escape_html(o.value)}"${o.disabled ? " disabled" : ""}${o.title ? ` title="${escape_html(o.title)}"` : ""}>${o.icon ? whatsapp.ui.inline_icon_html(o.icon, "xs") : ""}<span>${escape_html(o.label)}</span></button>`
				)
				.join("")}</div>`;
		}

		// 1 — when -------------------------------------------------------------------------------------

		draw_when() {
			const draft = this.draft;
			const o = this.data.options || {};
			const labels = PERIOD_LABEL();
			const select = (key, options, value, label) =>
				`<select class="whatsapp-select whatsapp-kit-alert-editor__inline" data-ch="${escape_html(key)}" aria-label="${escape_html(label)}">${options
					.map((opt) => `<option value="${escape_html(opt.value)}"${String(opt.value) === String(value) ? " selected" : ""}>${escape_html(opt.label)}</option>`)
					.join("")}</select>`;
			const days = Array.from({ length: 28 }, (_, i) => ({ value: i + 1, label: String(i + 1) }));
			const parts = [
				`<span class="whatsapp-kit-alert-editor__word">${escape_html(__("Send it", null, "alert schedule"))}</span>`,
				select("periodicity", (o.periodicity || Object.keys(labels)).map((p) => ({ value: p, label: labels[p] || __(p) })), draft.periodicity, __("Periodicity")),
			];
			if (draft.periodicity === "Weekly") {
				parts.push(`<span class="whatsapp-kit-alert-editor__word">${escape_html(__("on", null, "alert schedule"))}</span>`);
				parts.push(select("day_of_week", WEEK_ORDER.filter((w) => (o.day_of_week || WEEK_ORDER).includes(w)).map((w) => ({ value: w, label: __(w) })), draft.day_of_week, __("Day of the week")));
			}
			if (["Monthly", "Quarterly", "Yearly"].includes(draft.periodicity)) {
				parts.push(`<span class="whatsapp-kit-alert-editor__word">${escape_html(__("on day", null, "alert schedule"))}</span>`);
				parts.push(select("day_of_month", days, draft.day_of_month, __("Day of the month")));
			}
			if (draft.periodicity === "Yearly") {
				parts.push(`<span class="whatsapp-kit-alert-editor__word">${escape_html(__("of", null, "alert schedule"))}</span>`);
				parts.push(select("month_of_year", (o.month_of_year || []).map((m) => ({ value: m, label: __(m) })), draft.month_of_year, __("Month")));
			}
			parts.push(`<span class="whatsapp-kit-alert-editor__word">${escape_html(__("at", null, "alert schedule"))}</span>`);
			parts.push(`<input type="time" class="whatsapp-input whatsapp-kit-alert-editor__inline whatsapp-kit-alert-editor__time-in" data-in="notification_time" value="${escape_html(draft.notification_time)}" aria-label="${escape_html(__("Time"))}">`);
			const note =
				draft.periodicity === "Quarterly"
					? __("In the first month of each quarter. Days 29–31 are left out so that every month has the day.")
					: ["Monthly", "Yearly"].includes(draft.periodicity)
						? __("Days 29–31 are left out so that every month has the day.")
						: "";
			this.$root.find("[data-step=when]").html(`
				${this.step_head(1, "when", __("When does it go out?"), !!draft.notification_time)}
				<div class="whatsapp-kit-alert-editor__step-body">
					<div class="whatsapp-kit-alert-editor__sentence-line">${parts.join("")}</div>
					${note ? `<p class="whatsapp-kit-alert-editor__hint">${escape_html(note)}</p>` : ""}
					<div class="whatsapp-kit-alert-editor__next" data-slot="next"></div>
				</div>`);
			this.draw_next();
			this.draw_sentence();
		}

		draw_next() {
			const runs = (this.ui.preview && this.ui.preview.next_runs) || [];
			const $n = this.$root.find("[data-slot=next]");
			if (!runs.length) return $n.html("");
			$n.html(`
				<span class="whatsapp-kit-alert-editor__next-label">${escape_html(__("Next runs"))}</span>
				<ol class="whatsapp-kit-alert-editor__runs">${runs
					.map((r, i) => `<li class="${i === 0 ? "is-first" : ""}"><span class="whatsapp-kit-alert-editor__dot"></span>${escape_html(this.when_text(r))}</li>`)
					.join("")}</ol>`);
		}

		when_text(value) {
			const dt = frappe.datetime.str_to_obj(value);
			if (!dt) return value;
			const day = __(JS_DAYS[dt.getDay()]);
			const date = frappe.datetime.str_to_user(frappe.datetime.obj_to_str(dt).slice(0, 10));
			const time = `${String(dt.getHours()).padStart(2, "0")}:${String(dt.getMinutes()).padStart(2, "0")}`;
			return `${day} ${date} · ${time}`;
		}

		schedule_sentence() {
			const draft = this.draft;
			const t = draft.notification_time || "—";
			switch (draft.periodicity) {
				case "Weekly":
					return __("Every {0} at {1}", [__(draft.day_of_week), t]);
				case "Monthly":
					return __("On day {0} of every month at {1}", [draft.day_of_month, t]);
				case "Quarterly":
					return __("On day {0} of every quarter at {1}", [draft.day_of_month, t]);
				case "Yearly":
					return __("Every year on {0} {1} at {2}", [draft.day_of_month, __(draft.month_of_year), t]);
				default:
					return __("Every day at {0}", [t]);
			}
		}

		draw_sentence() {
			const draft = this.draft;
			const what =
				draft.content_type === "Report"
					? draft.report
						? __("the report {0}", [__(draft.report)])
						: __("a report")
					: __("a message");
			const recipient_count = draft.recipients.length;
			const who = recipient_count ? whatsapp.ui.plural(recipient_count, { one: __("{0} recipient"), other: __("{0} recipients") }) : __("no one yet");
			this.$root.find("[data-slot=sentence]").text(`${this.schedule_sentence()} — ${what} → ${who}`);
		}

		// 2 — what -------------------------------------------------------------------------------------

		draw_what() {
			const draft = this.draft;
			const is_report = draft.content_type === "Report";
			const done = (is_report ? !!draft.report : true) && (draft.body_mode === "template" ? !!draft.template : !!(draft.message || "").trim());
			const png_off = !this.data.png_available && draft.attachment_format !== "PNG";
			this.$root.find("[data-step=what]").html(`
				${this.step_head(2, "what", __("What does it send?"), done)}
				<div class="whatsapp-kit-alert-editor__step-body">
					${this.segmented_control_html(
						"content",
						[
							{ value: "Report", label: __("A report"), icon: "table" },
							{ value: "Static Message", label: __("A message only"), icon: "chat" },
						],
						draft.content_type,
						__("Content")
					)}
					${
						is_report
							? `
						<div class="whatsapp-kit-alert-editor__field">
							<span class="whatsapp-kit-alert-editor__label">${escape_html(__("Report"))}</span>
							${this.picker("report", draft.report, __("Search reports…"), draft.report ? __(draft.report) : null, this.ui.labels[`report:${draft.report}`])}
						</div>
						<div class="whatsapp-kit-alert-editor__field">
							<div class="whatsapp-kit-alert-editor__field-line">
								<span class="whatsapp-kit-alert-editor__label">${escape_html(__("Filters"))}</span>
								${
									["report", "builder", "loading"].includes(this.ui.filter_mode)
										? `<span class="whatsapp-kit-alert-editor__subtitle">${escape_html(this.ui.filter_mode === "builder" ? __("The report's list filters") : this.ui.filter_mode === "report" ? __("The report's own filters") : "")}</span>`
										: `<button type="button" class="whatsapp-kit-alert-editor__link" data-act="json">${escape_html(this.ui.json_mode || draft.filters_raw ? __("Edit as rows") : __("Edit as JSON"))}</button>`
								}
							</div>
							<div data-slot="filters"></div>
						</div>
						<div class="whatsapp-kit-alert-editor__field">
							<span class="whatsapp-kit-alert-editor__label">${escape_html(__("Attach the report as"))}</span>
							${this.segmented_control_html(
								"format",
								[
									{ value: "None", label: __("No file") },
									{ value: "PDF", label: __("PDF"), icon: "doc" },
									{
										value: "PNG",
										label: __("Image"),
										disabled: png_off,
										title: png_off ? __("An image needs wkhtmltoimage on the server") : "",
									},
								],
								draft.attachment_format,
								__("Attachment")
							)}
							${
								draft.attachment_format !== "None" && this.opts.make_file
									? `<div class="whatsapp-kit-notification-editor__template-actions"><button type="button" class="whatsapp-kit-alert-editor__button" data-act="make_file"${this.ui.making ? " disabled" : ""}${draft.report ? "" : ` disabled title="${escape_html(__("Choose the report first"))}"`}>${whatsapp.ui.inline_icon_html("doc", "sm")}${escape_html(this.ui.making ? __("Making the file…") : draft.attachment_format === "PNG" ? __("Create the image") : __("Create PDF"))}</button></div>`
									: ""
							}
							${
								draft.attachment_format !== "None"
									? `<details class="whatsapp-kit-alert-editor__more"${draft.print_format || draft.letter_head || draft.language ? " open" : ""}>
										<summary>${escape_html(__("File options"))}</summary>
										<div class="whatsapp-kit-alert-editor__columns">
											<div class="whatsapp-kit-alert-editor__field"><span class="whatsapp-kit-alert-editor__label">${escape_html(__("Print format"))}</span>${this.picker("print_format", draft.print_format, __("Default"), draft.print_format)}</div>
											<div class="whatsapp-kit-alert-editor__field"><span class="whatsapp-kit-alert-editor__label">${escape_html(__("Letter head"))}</span>${this.picker("letter_head", draft.letter_head, __("None"), draft.letter_head)}</div>
											<div class="whatsapp-kit-alert-editor__field"><span class="whatsapp-kit-alert-editor__label">${escape_html(__("Language"))}</span>${this.picker("language", draft.language, __("The site's"), draft.language)}</div>
										</div>
									</details>`
									: ""
							}
						</div>`
							: ""
					}
					<div class="whatsapp-kit-alert-editor__field">
						<div class="whatsapp-kit-alert-editor__field-line">
							<span class="whatsapp-kit-alert-editor__label">${escape_html(is_report && draft.attachment_format !== "None" ? __("Caption") : __("Message"))}</span>
							${this.segmented_control_html(
								"body",
								[
									{ value: "template", label: __("From a template"), icon: "cards" },
									{ value: "custom", label: __("Written here"), icon: "note" },
								],
								draft.body_mode,
								__("Message source")
							)}
						</div>
						<div data-slot="body">${this.body_html()}</div>
					</div>
				</div>`);
			this.draw_filters();
			this.draw_sentence();
		}

		/** The message: a template, as the notification editor shows them (owner, 2026-11-10), or
		 * text written here with the alert's variables. */
		body_html() {
			const draft = this.draft;
			if (draft.body_mode === "template")
				return whatsapp.ui.template_cards({
					templates: this.data.templates,
					chosen: draft.template,
					query: this.ui.tpl_q,
					can_open: !!this.opts.open_template,
					empty_note: __("No template yet. Create one, or write the message here."),
				});
			return `<div class="whatsapp-kit-alert-editor__variables" role="group" aria-label="${escape_html(__("Insert a variable"))}">
					${(this.data.variables || [])
						.map((v, i) => `<button type="button" class="whatsapp-kit-alert-editor__variable" data-act="var" data-value="${i}" title="${escape_html(v.code)}">${whatsapp.ui.inline_icon_html("plus", "xs")}${escape_html(v.label)}</button>`)
						.join("")}
				</div>
				<textarea class="whatsapp-textarea whatsapp-kit-alert-editor__message" data-in="message" rows="4" dir="auto" placeholder="${escape_html(__("What the message says…"))}" aria-label="${escape_html(__("Message"))}">${escape_html(draft.message)}</textarea>
				${this.opts.open_template ? `<div class="whatsapp-kit-notification-editor__template-actions"><button type="button" class="whatsapp-kit-alert-editor__link" data-act="tpl_from_text"${(draft.message || "").trim() ? "" : " disabled"}>${whatsapp.ui.inline_icon_html("cards", "xs")} ${escape_html(__("Save this text as a template"))}</button></div>` : ""}`;
		}

		draw_body() {
			this.$root.find("[data-slot=body]").html(this.body_html());
		}

		/** "Create PDF": the file the draft attaches, made now and opened in a new tab. The tab opens
		 * in this click, before the server answers (later it would be blocked as a pop-up). */
		make_file() {
			if (!this.opts.make_file || this.ui.making) return;
			this.ui.making = true;
			this.draw_what();
			return whatsapp.ui
				.open_file_in_tab(() => this.opts.make_file(this.payload()))
				.catch((err) => whatsapp.ui.Toast.error(err))
				.finally(() => {
					this.ui.making = false;
					this.draw_what();
				});
		}

		/** A double-clicked card is the one used (its first click may have toggled it off), and opens. */
		edit_template(name) {
			if (!name || !this.opts.open_template) return;
			if (this.draft.template !== name) {
				this.draft.template = name;
				this.changed({ redraw: ["what"] });
			}
			this.open_template(name);
		}

		/** The template window, over this one; what it saved is chosen and the cards re-read. */
		open_template(name, defaults) {
			if (!this.opts.open_template) return;
			this.opts.open_template(name, {
				defaults,
				on_saved: async (r) => {
					if (!r || r.deleted) {
						if (r && r.deleted && r.name === this.draft.template) this.draft.template = null;
					} else {
						this.draft.template = r.name;
						this.draft.body_mode = "template";
					}
					try {
						const fresh = await this.opts.load(this.draft.name || null);
						this.data.templates = (fresh && fresh.templates) || this.data.templates;
					} catch (err) {
						// the cards keep what they had; the choice itself is saved with the alert
					}
					this.changed({ redraw: ["what"] });
				},
			});
		}

		/** The report's filters: its own controls (script / query report), Frappe's filter component
		 * (Report Builder — a list of one DocType), or key / value rows when it defines none. */
		draw_filters() {
			const $f = this.$root.find("[data-slot=filters]");
			if (!$f.length) return;
			const mode = this.ui.filter_mode;
			if (mode === "loading") return $f.html(`<p class="whatsapp-kit-alert-editor__hint">${escape_html(__("Reading the report's filters…"))}</p>`);
			if (mode === "builder") return this.draw_builder($f);
			if (mode === "report") return this.draw_report_controls($f);
			return this.draw_filter_rows();
		}

		draw_builder($f) {
			const draft = this.draft;
			const info = this.ui.report_info || {};
			$f.html(`<div class="whatsapp-kit-alert-editor__field-group"></div><p class="whatsapp-kit-alert-editor__hint">${escape_html(
				__("Filters on {0}. For a date that moves, choose the \"Timespan\" condition (today, this week, last month…).", [__(info.ref_doctype)])
			)}</p>`);
			try {
				this.fg = new frappe.ui.FilterGroup({
					parent: $f.find(".whatsapp-kit-alert-editor__field-group"),
					doctype: info.ref_doctype,
					on_change: () => {
						draft.builder = this.fg.get_filters().map((f) => f.slice(0, 4));
						this.changed();
					},
				});
				this.fg.wrapper.find(".apply-filters").hide();
				this.fg.add_filters_to_filter_group(draft.builder || []);
			} catch (e) {
				$f.html(`<p class="whatsapp-kit-alert-editor__hint">${escape_html(__("The filters of this report could not be shown."))}</p>`);
			}
		}

		draw_report_controls($f) {
			const draft = this.draft;
			const tokens = this.data.tokens || [];
			const defs = (this.ui.report_defs || []).filter((df) => df.fieldname && !["Section Break", "Column Break", "Tab Break", "HTML", "Button"].includes(df.fieldtype) && !df.hidden);
			$f.html(`<div class="whatsapp-kit-alert-editor__report-filters"></div>`);
			const $wrap = $f.find(".whatsapp-kit-alert-editor__report-filters");
			this.rf_controls = {};
			defs.forEach((def) => {
				const field = def.fieldname;
				const is_date = ["Date", "Datetime"].includes(def.fieldtype);
				const token = draft.rf.tokens[field];
				const m = token ? /^(\w+):(\d+)$/.exec(token) : null;
				const token_key = m ? `${m[1]}:N` : token;
				const $row = $(`<div class="whatsapp-kit-alert-editor__report-filter${token ? " is-moving" : ""}" data-field="${escape_html(field)}">
					<div class="whatsapp-kit-alert-editor__report-filter-head">
						<span class="whatsapp-kit-alert-editor__report-filter-label">${escape_html(__(def.label || field))}${def.reqd ? '<span class="whatsapp-field__required"> *</span>' : ""}</span>
						${is_date ? this.segmented_control_html(`rf_mode:${field}`, [{ value: "fixed", label: __("Fixed") }, { value: "moving", label: __("Moves") }], token ? "moving" : "fixed", __("Date kind")) : ""}
					</div>
					<div class="whatsapp-kit-alert-editor__report-filter-in"></div>
				</div>`).appendTo($wrap);
				const $in = $row.find(".whatsapp-kit-alert-editor__report-filter-in");
				if (token) {
					$in.html(`<span class="whatsapp-kit-alert-editor__token">
						<select class="whatsapp-select" data-ch="rf_token" data-field="${escape_html(field)}" aria-label="${escape_html(__(def.label || field))}">${tokens
							.map((t) => `<option value="${escape_html(t.name)}"${t.name === token_key ? " selected" : ""}>${escape_html(this.token_label(t.name))} — ${escape_html(t.example)}</option>`)
							.join("")}</select>
						${token_key && token_key.endsWith(":N") ? `<input type="number" min="1" max="3660" class="whatsapp-input whatsapp-kit-alert-editor__count" data-in="rf_n" data-field="${escape_html(field)}" value="${escape_html(m ? m[2] : 7)}" aria-label="${escape_html(__("Number of days"))}">` : ""}
					</span>`);
					return;
				}
				const df = Object.assign({}, def, { label: "", reqd: 0, on_change: null, onchange: null });
				delete df.default;
				df.change = () => {
					draft.rf.values[field] = control.get_value();
					this.changed();
				};
				const control = frappe.ui.form.make_control({ df, parent: $in, render_input: true, only_input: def.fieldtype !== "Check" });
				control.refresh();
				if (draft.rf.values[field] != null) control.set_value(draft.rf.values[field]);
				if (control.$input) control.$input.attr("aria-label", __(def.label || field));
				this.rf_controls[field] = control;
			});
			if (!defs.length) $wrap.html(`<p class="whatsapp-kit-alert-editor__hint">${escape_html(__("This report has no filters."))}</p>`);
		}

		/** Load the picked report's filter definitions and draw them. */
		async load_report_filters() {
			const draft = this.draft;
			if (!draft.report || !this.opts.report_info) {
				this.ui.filter_mode = null;
				return this.draw_filters();
			}
			const report = draft.report;
			this.ui.filter_mode = "loading";
			this.draw_filters();
			try {
				const info = await this.opts.report_info(report);
				if (this.draft.report !== report) return;
				this.ui.report_info = info;
				if (info.report_type === "Report Builder") {
					await new Promise((resolve) => frappe.model.with_doctype(info.ref_doctype, resolve));
					if (!draft.builder) draft.builder = info.saved_filters || [];
					this.ui.filter_mode = "builder";
				} else {
					// a report the user may not run: Frappe would refuse its script with a popup of its own
					if (info.can_run === false) throw new Error("not permitted");
					const defs = await this.report_defs(report, info);
					if (this.draft.report !== report) return;
					this.ui.report_defs = defs;
					this.ui.filter_mode = defs.length ? "report" : "rows";
					if (defs.length && !this.draft.name) this.apply_defaults(defs);
				}
			} catch (e) {
				this.ui.filter_mode = "rows";
			}
			this.draw_what();
			this.run_preview();
		}

		/** A script / query report's filter definitions, from its own script (as Frappe's report view loads it). */
		async report_defs(report, info) {
			const known = frappe.query_reports && frappe.query_reports[report];
			if (known && known.filters) return known.filters;
			const r = await frappe.xcall("frappe.desk.query_report.get_script", { report_name: report });
			const before = new Set(Object.keys(frappe.query_reports || {}));
			try {
				frappe.dom.eval((r && r.script) || "");
			} catch (e) {
				// a script that needs its report page around it: fall back to the filters saved on the report
			}
			frappe.query_reports = frappe.query_reports || {};
			const added = Object.keys(frappe.query_reports).filter((k) => !before.has(k));
			const settings = frappe.query_reports[report] || (added.length ? frappe.query_reports[added[added.length - 1]] : null);
			const defs = (settings && settings.filters) || (r && r.filters) || [];
			return defs.map((f) => Object.assign({}, f, { fieldtype: f.fieldtype || "Data", reqd: f.reqd || f.mandatory }));
		}

		apply_defaults(defs) {
			const draft = this.draft;
			defs.forEach((def) => {
				if (!def.fieldname || draft.rf.values[def.fieldname] != null || draft.rf.tokens[def.fieldname]) return;
				let default_value = def.default;
				try {
					if (typeof default_value === "function") default_value = default_value();
				} catch (e) {
					default_value = null;
				}
				if (default_value == null || default_value === "") return;
				// a date the report defaults to today keeps moving with the alert
				if (["Date", "Datetime"].includes(def.fieldtype) && default_value === frappe.datetime.get_today()) draft.rf.tokens[def.fieldname] = "today";
				else draft.rf.values[def.fieldname] = default_value;
			});
		}

		/** Report filter scripts ask `frappe.query_report` for each other's values (`get_query`); answer from the draft. */
		install_report_shim() {
			const me = this;
			this._prev_query_report = frappe.query_report;
			frappe.query_report = {
				get_filter_value: (f) => me.draft && me.draft.rf.values[f],
				get_filter: (f) => ({ get_value: () => me.draft && me.draft.rf.values[f], set_value: () => {}, set_input: () => {}, refresh: () => {}, df: {} }),
				set_filter_value: () => {},
				get_values: () => Object.assign({}, me.draft && me.draft.rf.values),
				refresh: () => {},
				filters: [],
			};
		}

		draw_filter_rows() {
			const draft = this.draft;
			const $f = this.$root.find("[data-slot=filters]");
			if (!$f.length) return;
			const mode = this.ui.filter_mode;
			if (mode === "builder") {
				out.filters_json = draft.builder && draft.builder.length ? JSON.stringify(draft.builder) : null;
				out.dynamic_filters_json = null;
			} else if (mode === "report") {
				const values = {};
				Object.entries(draft.rf.values || {}).forEach(([k, v]) => {
					if (draft.rf.tokens[k] || v === "" || v == null || (Array.isArray(v) && !v.length)) return;
					values[k] = v;
				});
				out.filters_json = Object.keys(values).length ? JSON.stringify(values) : null;
				out.dynamic_filters_json = Object.keys(draft.rf.tokens || {}).length ? JSON.stringify(draft.rf.tokens) : null;
			} else if (this.ui.json_mode || draft.filters_raw) {
				const raw = draft.filters_raw || { filters_json: "", dynamic_filters_json: "" };
				$f.html(`
					<div class="whatsapp-kit-alert-editor__columns">
						<label class="whatsapp-kit-alert-editor__field"><span class="whatsapp-kit-alert-editor__subtitle">${escape_html(__("Fixed filters (JSON)"))}</span>
							<textarea class="whatsapp-textarea whatsapp-input--mono" rows="3" data-in="raw_static" dir="ltr">${escape_html(raw.filters_json || "")}</textarea></label>
						<label class="whatsapp-kit-alert-editor__field"><span class="whatsapp-kit-alert-editor__subtitle">${escape_html(__("Moving dates (JSON)"))}</span>
							<textarea class="whatsapp-textarea whatsapp-input--mono" rows="3" data-in="raw_dynamic" dir="ltr">${escape_html(raw.dynamic_filters_json || "")}</textarea></label>
					</div>`);
				return;
			}
			const tokens = this.data.tokens || [];
			const rows = draft.filters
				.map(
					(f, i) => `
					<div class="whatsapp-kit-alert-editor__filter" data-i="${i}">
						<input type="text" class="whatsapp-input whatsapp-input--mono" data-in="f_field" data-i="${i}" value="${escape_html(f.field)}" placeholder="${escape_html(__("field"))}" aria-label="${escape_html(__("Filter field"))}" dir="ltr">
						${this.segmented_control_html(`f_mode:${i}`, [{ value: "value", label: __("Value") }, { value: "token", label: __("Date that moves") }], f.mode, __("Filter kind"))}
						${
							f.mode === "token"
								? `<span class="whatsapp-kit-alert-editor__token">
									<select class="whatsapp-select" data-ch="f_token" data-i="${i}" aria-label="${escape_html(__("Date"))}">${tokens
										.map((t) => `<option value="${escape_html(t.name)}"${t.name === f.token ? " selected" : ""}>${escape_html(this.token_label(t.name))} — ${escape_html(t.example)}</option>`)
										.join("")}</select>
									${f.token.endsWith(":N") ? `<input type="number" min="1" max="3660" class="whatsapp-input whatsapp-kit-alert-editor__count" data-in="f_n" data-i="${i}" value="${escape_html(f.n)}" aria-label="${escape_html(__("Number of days"))}">` : ""}
								</span>`
								: `<input type="text" class="whatsapp-input" data-in="f_value" data-i="${i}" value="${escape_html(f.value)}" placeholder="${escape_html(__("value"))}" aria-label="${escape_html(__("Filter value"))}" dir="auto">`
						}
						<button type="button" class="whatsapp-kit-alert-editor__icon whatsapp-kit-alert-editor__icon--sm" data-act="f_remove" data-i="${i}" aria-label="${escape_html(__("Remove filter"))}">${whatsapp.ui.inline_icon_html("x", "sm")}</button>
					</div>`
				)
				.join("");
			$f.html(`
				${rows || `<p class="whatsapp-kit-alert-editor__hint">${escape_html(__("No filters: the report runs with its own defaults."))}</p>`}
				<button type="button" class="whatsapp-kit-alert-editor__add" data-act="f_add">${whatsapp.ui.inline_icon_html("plus", "sm")}${escape_html(__("Add a filter"))}</button>`);
		}

		token_label(token) {
			return (
				{
					today: __("Today"),
					yesterday: __("Yesterday"),
					tomorrow: __("Tomorrow"),
					week_start: __("Start of this week"),
					week_end: __("End of this week"),
					month_start: __("Start of this month"),
					month_end: __("End of this month"),
					quarter_start: __("Start of this quarter"),
					quarter_end: __("End of this quarter"),
					year_start: __("Start of this year"),
					year_end: __("End of this year"),
					fiscal_year_start: __("Start of the fiscal year"),
					fiscal_year_end: __("End of the fiscal year"),
					"last_days:N": __("N days back (range)"),
					"days_ago:N": __("N days ago"),
					"days_ahead:N": __("N days ahead"),
				}[token] || token
			);
		}

		/** A searchable single-value picker: the value as a chip, or a search field with results. */
		picker(kind, value, placeholder, label, description) {
			if (value) {
				return `<div class="whatsapp-kit-alert-editor__picked">
					<span class="whatsapp-kit-alert-editor__picked-text"><strong>${escape_html(label || value)}</strong>${description ? `<span>${escape_html(description)}</span>` : ""}</span>
					<button type="button" class="whatsapp-kit-alert-editor__link" data-act="unpick" data-kind="${escape_html(kind)}">${escape_html(__("Change"))}</button>
				</div>`;
			}
			const open = this.ui.pick_open === kind;
			return `<div class="whatsapp-kit-alert-editor__pick">
				<span class="whatsapp-kit-alert-editor__pick-icon" aria-hidden="true">${whatsapp.ui.inline_icon_html("search", "sm")}</span>
				<input type="search" class="whatsapp-input" data-in="pick_q" data-kind="${escape_html(kind)}" autocomplete="off" placeholder="${escape_html(placeholder)}" aria-label="${escape_html(placeholder)}" aria-expanded="${open}" value="${open ? escape_html(this.ui.add_q) : ""}">
				${open ? this.results_html(kind) : ""}
			</div>`;
		}

		results_html(kind) {
			const rows = this.ui.results || [];
			return `<div class="whatsapp-kit-alert-editor__results" role="listbox">${
				rows.length
					? rows
							.map(
								(r, i) =>
									`<button type="button" role="option" class="whatsapp-kit-alert-editor__option" data-act="pick" data-kind="${escape_html(kind)}" data-i="${i}"><strong>${escape_html(r.label)}</strong>${r.description ? `<span>${escape_html(r.description)}</span>` : ""}</button>`
							)
							.join("")
					: `<p class="whatsapp-kit-alert-editor__none">${escape_html(this.ui.searching ? __("Searching…") : __("Nothing matches"))}</p>`
			}</div>`;
		}

		// 3 — who --------------------------------------------------------------------------------------

		draw_who() {
			const draft = this.draft;
			const meta = TYPE_META();
			const is_report = draft.content_type === "Report";
			const chips = draft.recipients
				.map((r, i) => {
					if (!is_report && r.recipient_type === "Report Column") return "";
					const m = meta[r.recipient_type] || meta.Phone;
					const value = r.user || r.role || r.phone || r.report_column || "";
					const label = this.ui.labels[`${r.recipient_type}:${value}`] || (r.recipient_type === "Role" ? __(value) : value);
					const sub = r.recipient_type === "Phone" && label !== value ? value : m.label;
					return `<li class="whatsapp-kit-alert-editor__who whatsapp-kit-alert-editor__who--${escape_html(frappe.scrub(r.recipient_type))}">
						<span class="whatsapp-kit-alert-editor__who-icon" aria-hidden="true">${whatsapp.ui.inline_icon_html(m.icon, "sm")}</span>
						<span class="whatsapp-kit-alert-editor__who-text"><strong>${escape_html(label)}${r.recipient_type === "Phone" ? whatsapp.ui.group_tag(value) : ""}</strong><span dir="auto">${escape_html(sub)}</span></span>
						<button type="button" class="whatsapp-kit-alert-editor__icon whatsapp-kit-alert-editor__icon--sm" data-act="r_remove" data-i="${i}" aria-label="${escape_html(__("Remove {0}", [label]))}">${whatsapp.ui.inline_icon_html("x", "sm")}</button>
					</li>`;
				})
				.join("");
			const phones = draft.recipients.filter((r) => r.recipient_type === "Phone").length;
			let columns = "";
			if (is_report) {
				const cols = this.ui.columns;
				columns = `<div class="whatsapp-kit-alert-editor__column-picker">
					<span class="whatsapp-kit-alert-editor__subtitle">${escape_html(__("Or one message per number in a report column"))}</span>
					${
						!draft.report
							? `<p class="whatsapp-kit-alert-editor__hint">${escape_html(__("Choose the report first; its columns are listed here."))}</p>`
							: cols === null
								? `<p class="whatsapp-kit-alert-editor__hint">${escape_html(__("Reading the report's columns…"))}</p>`
								: cols.length
									? `<div class="whatsapp-kit-alert-editor__chips">${cols
											.map((c) => this.toggle_chip_html(__(c.label || c.fieldname), { act: "add_column", value: c.fieldname, on: draft.recipients.some((r) => r.report_column === c.fieldname) }))
											.join("")}</div>`
									: `<p class="whatsapp-kit-alert-editor__hint">${escape_html(__("The report returned no columns with these filters."))}</p>`
					}
				</div>`;
			}
			this.$root.find("[data-step=who]").html(`
				${this.step_head(3, "who", __("Who gets it?"), draft.recipients.length > 0)}
				<div class="whatsapp-kit-alert-editor__step-body">
					<div class="whatsapp-kit-alert-editor__who-bar">
						<button type="button" class="whatsapp-kit-alert-editor__button whatsapp-kit-alert-editor__button--primary" data-act="pick_contacts"${this.opts.pick_recipients ? "" : " disabled"}>${whatsapp.ui.inline_icon_html("users", "sm")}${escape_html(__("Choose from contacts"))}</button>
						<span class="whatsapp-kit-alert-editor__hint">${escape_html(__("Contact groups, contacts, system screens, a file or typed numbers."))}</span>
						${phones ? `<button type="button" class="whatsapp-kit-alert-editor__link" data-act="r_clear">${escape_html(__("Remove all numbers"))}</button>` : ""}
					</div>
					${draft.recipients.length ? `<ul class="whatsapp-kit-alert-editor__recipient-chips">${chips}</ul>` : `<p class="whatsapp-kit-alert-editor__empty">${escape_html(__("Nobody yet."))}</p>`}
					${is_report ? `<p class="whatsapp-kit-alert-editor__hint">${escape_html(__("Each user gets the rows they may see in the system; a number gets the rows the alert's creator may see."))}</p>` : ""}
					${columns}
				</div>`);
			this.draw_sentence();
		}

		async pick_contacts() {
			if (!this.opts.pick_recipients) return;
			const draft = this.draft;
			const existing = draft.recipients.filter((r) => r.recipient_type === "Phone").map((r) => r.phone);
			const rows = (await this.opts.pick_recipients({ existing })) || [];
			let added = 0;
			rows.forEach((row) => {
				const phone = row.phone_e164 || row.phone;
				if (!phone || draft.recipients.some((r) => r.recipient_type === "Phone" && r.phone === phone)) return;
				draft.recipients.push({ recipient_type: "Phone", phone });
				if (row.display_name) this.ui.labels[`Phone:${phone}`] = row.display_name;
				added += 1;
			});
			if (added) {
				frappe.show_alert({ message: whatsapp.ui.plural(added, { one: __("{0} number added"), other: __("{0} numbers added") }), indicator: "green" });
				this.changed({ redraw: ["who"] });
			}
		}

		// 4 — from -------------------------------------------------------------------------------------

		/** The device as a Link field (the host sets the DocType and which records it offers). */
		draw_from() {
			const draft = this.draft;
			const cfg = this.opts.device_link || {};
			const dev = (this.data.devices || []).find((x) => x.name === draft.device);
			this.$root.find("[data-step=from]").html(`
				${this.step_head(4, "from", __("From which device?"), !!draft.device, draft.device ? null : __("Without one, the default device sends it"))}
				<div class="whatsapp-kit-alert-editor__step-body">
					<div class="whatsapp-kit-alert-editor__device-link"></div>
					${
						dev
							? `<p class="whatsapp-kit-alert-editor__hint whatsapp-kit-alert-editor__device-state"><span class="whatsapp-kit-alert-editor__device-dot whatsapp-kit-alert-editor__device-dot--${dev.status === "Connected" ? "ok" : "warn"}"></span>${escape_html(__(dev.status))}${dev.phone_e164 ? ` · <span dir="ltr">${escape_html(dev.phone_e164)}</span>` : ""}</p>`
							: ""
					}
				</div>`);
			if (!cfg.doctype) return;
			const control = frappe.ui.form.make_control({
				df: {
					fieldtype: "Link",
					fieldname: "device",
					options: cfg.doctype,
					placeholder: cfg.placeholder || __("Choose a connected device…"),
					get_query: () => ({ filters: cfg.filters || {} }),
					change: () => {
						const v = control.get_value() || null;
						if (v === draft.device) return;
						draft.device = v;
						this.changed();
						this.draw_from();
					},
				},
				parent: this.$root.find(".whatsapp-kit-alert-editor__device-link"),
				render_input: true,
				only_input: true,
			});
			control.refresh();
			if (draft.device) control.set_value(draft.device);
			if (control.$input) {
				control.$input.attr("aria-label", __("Device"));
				// its list opens under it: bring the field up so the choices are in sight
				control.$input.on("focus", () => control.$input.get(0).scrollIntoView({ block: "center", behavior: "smooth" }));
			}
		}

		// ---- the side: preview, test, history -------------------------------------------------------

		draw_status() {
			const $s = this.$root.find("[data-slot=pv-status]");
			$s.toggleClass("is-busy", !!this.ui.previewing).text(this.ui.previewing ? __("Updating…") : __("Up to date"));
		}

		draw_preview() {
			const preview = this.ui.preview;
			const draft = this.draft;
			const dev = (this.data.devices || []).find((x) => x.name === draft.device) || (this.data.devices || []).find((x) => cint(x.is_default)) || {};
			const first = preview && preview.recipients && preview.recipients[0];
			let bubble;
			if (!preview) bubble = `<div class="whatsapp-kit-alert-editor__bubble is-ghost">${whatsapp.ui.skeleton(2)}</div>`;
			else if (!preview.message && !preview.attachment)
				bubble = `<p class="whatsapp-kit-alert-editor__preview-empty">${escape_html(draft.content_type === "Report" && !draft.report ? __("Choose a report to see the message.") : __("Write the message to see it here."))}</p>`;
			else {
				const file = preview.attachment
					? `<div class="whatsapp-kit-alert-editor__file"><span class="whatsapp-kit-alert-editor__file-icon" aria-hidden="true">${whatsapp.ui.inline_icon_html(preview.attachment.message_type === "Image" ? "image" : "doc", "md")}</span><span><strong dir="ltr">${escape_html(preview.attachment.file_name)}</strong><span>${escape_html(preview.attachment.message_type === "Image" ? __("Image") : "PDF")} · ${escape_html(__("built when it runs"))}</span></span></div>`
					: "";
				bubble = `<div class="whatsapp-kit-alert-editor__bubble">${file}${preview.message ? `<div class="whatsapp-kit-alert-editor__bubble-text" dir="auto">${escape_html(preview.message)}</div>` : ""}<span class="whatsapp-kit-alert-editor__bubble-time">${escape_html(draft.notification_time || "")} ${whatsapp.ui.inline_icon_html("read", "xs")}</span></div>`;
			}
			const facts = preview
				? `<dl class="whatsapp-kit-alert-editor__facts">
					${draft.content_type === "Report" ? `<div><dt>${escape_html(__("Rows"))}</dt><dd>${escape_html(whatsapp.ui.format_integer(preview.row_count || 0))}</dd></div>` : ""}
					<div><dt>${escape_html(__("Recipients"))}</dt><dd>${escape_html(whatsapp.ui.format_integer(preview.recipients_count || 0))}</dd></div>
					<div><dt>${escape_html(__("Next run"))}</dt><dd>${escape_html(preview.next_runs && preview.next_runs[0] ? this.when_text(preview.next_runs[0]) : "—")}</dd></div>
				</dl>`
				: "";
			const notes = [];
			if (preview && preview.problem) notes.push(`<div class="whatsapp-kit-alert-editor__note whatsapp-kit-alert-editor__note--warn" role="status">${whatsapp.ui.inline_icon_html("warn", "sm")}<span>${escape_html(preview.problem)}</span></div>`);
			if (preview && preview.error) notes.push(`<div class="whatsapp-kit-alert-editor__note whatsapp-kit-alert-editor__note--danger" role="alert">${whatsapp.ui.inline_icon_html("error", "sm")}<span>${escape_html(preview.error)}</span></div>`);
			this.$root.find("[data-slot=preview]").html(`
				<div class="whatsapp-kit-alert-editor__side-head"><strong>${escape_html(__("Preview"))}</strong><span class="whatsapp-kit-alert-editor__status" data-slot="pv-status" aria-live="polite"></span></div>
				<div class="whatsapp-kit-alert-editor__phone">
					<div class="whatsapp-kit-alert-editor__phone-bar">
						<span class="whatsapp-kit-alert-editor__phone-avatar" aria-hidden="true">${whatsapp.ui.inline_icon_html("whatsapp", "sm")}</span>
						<span><strong>${escape_html(dev.device_name || __("Device"))}</strong><span dir="ltr">${escape_html(first ? whatsapp.ui.phone(first.phone_e164) : __("to the first recipient"))}</span></span>
					</div>
					<div class="whatsapp-kit-alert-editor__chat">${bubble}</div>
				</div>
				${facts}
				${notes.join("")}`);
			this.draw_status();
		}

		draw_test() {
			if (!this.opts.send_test) return;
			const draft = this.draft;
			this.$root.find("[data-slot=test]").html(`
				<div class="whatsapp-kit-alert-editor__test">
					<strong>${escape_html(__("Try it"))}</strong>
					<p>${escape_html(__("Sends this draft once to one number — nothing is saved, the schedule and the counters do not change."))}</p>
					<div class="whatsapp-kit-alert-editor__add-line">
						<div class="whatsapp-kit-alert-editor__test-phone" data-slot="test-phone"></div>
						<button type="button" class="whatsapp-kit-alert-editor__button whatsapp-kit-alert-editor__button--primary" data-act="test"${this.ui.testing ? " disabled" : ""}>${whatsapp.ui.inline_icon_html("send", "sm")}${escape_html(this.ui.testing ? __("Sending…") : __("Send a test"))}</button>
					</div>
					${draft.name && this.opts.run_now ? `<button type="button" class="whatsapp-kit-alert-editor__link" data-act="run_now">${escape_html(__("Run it now for every recipient"))}</button>` : ""}
				</div>`);
			// the kit's phone field, as in the notification editor: it opens on the site's country
			// (Global Defaults), so a local number takes that key without it being typed
			new whatsapp.ui.PhoneField({
				wrapper: this.$root.find("[data-slot=test-phone]"),
				label: "",
				value: this.ui.test_phone,
				on_change: (v) => {
					this.ui.test_phone = (v && (v.phone_e164 || v.phone)) || "";
				},
			});
		}

		draw_history() {
			const s = this.data.stats || {};
			const recent = this.data.recent || [];
			if (!this.draft.name) return this.$root.find("[data-slot=history]").html("");
			const tone = { Read: "ok", Delivered: "ok", Sent: "info", Queued: "muted", Sending: "muted", Failed: "danger", Cancelled: "muted" };
			this.$root.find("[data-slot=history]").html(`
				<div class="whatsapp-kit-alert-editor__history">
					<div class="whatsapp-kit-alert-editor__side-head"><strong>${escape_html(__("What it has done"))}</strong></div>
					<dl class="whatsapp-kit-alert-editor__facts">
						<div><dt>${escape_html(__("Sent"))}</dt><dd>${escape_html(whatsapp.ui.format_integer(s.send_count || 0))}</dd></div>
						<div><dt>${escape_html(__("Last sent"))}</dt><dd>${escape_html(s.last_sent_at ? frappe.datetime.str_to_user(s.last_sent_at) : "—")}</dd></div>
					</dl>
					${s.last_error ? `<div class="whatsapp-kit-alert-editor__note whatsapp-kit-alert-editor__note--danger">${whatsapp.ui.inline_icon_html("error", "sm")}<span>${escape_html(s.last_error)}</span></div>` : ""}
					${
						recent.length
							? `<ul class="whatsapp-kit-alert-editor__recent">${recent
									.map(
										(r) => `<li><span dir="ltr">${escape_html(r.display_name || whatsapp.ui.phone(r.phone_e164))}</span>${whatsapp.ui.group_tag(r.phone_e164)}${whatsapp.ui.badge(__(r.status), tone[r.status] || "muted")}<time title="${escape_html(frappe.datetime.str_to_user(r.creation))}">${escape_html(whatsapp.ui.format_time_ago(r.creation))}</time></li>`
									)
									.join("")}</ul>`
							: ""
					}
				</div>`);
		}

		draw_head_state() {
			const draft = this.draft;
			this.$root.find("[data-slot=dirty]").prop("hidden", !this.is_dirty());
			this.$root.find("[data-slot=enabled-label]").text(draft.enabled ? __("On") : __("Off"));
		}

		draw_foot() {
			const draft = this.draft;
			const preview = this.ui.preview;
			const hint = preview && preview.problem ? preview.problem : this.is_dirty() ? __("Changes are not saved yet") : draft.name ? __("Saved") : "";
			this.$root.find("[data-slot=foot]").html(`
				${draft.name && this.data.can_delete && this.opts.remove ? `<button type="button" class="whatsapp-kit-alert-editor__button whatsapp-kit-alert-editor__button--danger" data-act="delete">${whatsapp.ui.inline_icon_html("trash", "sm")}${escape_html(__("Delete"))}</button>` : ""}
				<span class="whatsapp-kit-alert-editor__foot-hint${preview && preview.problem ? " is-warn" : ""}">${escape_html(hint)}</span>
				<button type="button" class="whatsapp-kit-alert-editor__button" data-act="close">${escape_html(__("Cancel"))}</button>
				<button type="button" class="whatsapp-kit-alert-editor__button whatsapp-kit-alert-editor__button--primary" data-act="save"${(!this.is_dirty() && draft.name) || this.ui.saving || !this.data.can_write ? " disabled" : ""}>${escape_html(this.ui.saving ? __("Saving…") : draft.name ? __("Save") : __("Create alert"))}</button>`);
		}

		// ---- events --------------------------------------------------------------------------------

		on_act(e) {
			const $t = $(e.currentTarget);
			const act = $t.data("act");
			const value = $t.attr("data-value");
			const i = cint($t.attr("data-i"));
			const draft = this.draft;
			if (act.startsWith("rf_mode:")) {
				const field = act.slice(8);
				if (value === "moving") {
					draft.rf.tokens[field] = "today";
					delete draft.rf.values[field];
				} else delete draft.rf.tokens[field];
				return this.changed({ redraw: ["filters"] });
			}
			if (act.startsWith("f_mode:")) {
				draft.filters[cint(act.split(":")[1])].mode = value;
				return this.changed({ redraw: ["filters"] });
			}
			switch (act) {
				case "close":
					return this.close();
				case "open_form":
					return whatsapp.ui.open_form(this, this.opts.form_doctype, this.draft && this.draft.name);
				case "content":
					draft.content_type = value;
					return this.changed({ redraw: ["what", "who"] });
				case "format":
					draft.attachment_format = value;
					return this.changed({ redraw: ["what"] });
				case "body":
					draft.body_mode = value;
					return this.changed({ redraw: ["what"] });
				case "make_file":
					return this.make_file();
				case "template":
					// the second click of a double click opens the card to edit (owner, 2026-11-10); the
					// cards are redrawn after each click, so a `dblclick` would not reach them
					if (e.originalEvent && e.originalEvent.detail === 2) return this.edit_template(value);
					draft.template = draft.template === value ? null : value;
					return this.changed({ redraw: ["what"] });
				case "tpl_new":
					return this.open_template(null, {});
				case "tpl_edit":
					return this.open_template(draft.template);
				case "tpl_from_text":
					return this.open_template(null, { body: draft.message, template_name: draft.alert_name });
				case "json":
					const mode = this.ui.filter_mode;
			if (mode === "builder") {
				out.filters_json = draft.builder && draft.builder.length ? JSON.stringify(draft.builder) : null;
				out.dynamic_filters_json = null;
			} else if (mode === "report") {
				const values = {};
				Object.entries(draft.rf.values || {}).forEach(([k, v]) => {
					if (draft.rf.tokens[k] || v === "" || v == null || (Array.isArray(v) && !v.length)) return;
					values[k] = v;
				});
				out.filters_json = Object.keys(values).length ? JSON.stringify(values) : null;
				out.dynamic_filters_json = Object.keys(draft.rf.tokens || {}).length ? JSON.stringify(draft.rf.tokens) : null;
			} else if (this.ui.json_mode || draft.filters_raw) {
						const back = this.parse_filters((draft.filters_raw || {}).filters_json, (draft.filters_raw || {}).dynamic_filters_json);
						if (back.raw) return frappe.show_alert({ message: __("These filters use operators that rows cannot show; keep them as JSON."), indicator: "orange" });
						draft.filters = back.rows;
						draft.filters_raw = null;
						this.ui.json_mode = false;
					} else {
						const p = this.payload();
						draft.filters_raw = { filters_json: p.filters_json || "", dynamic_filters_json: p.dynamic_filters_json || "" };
						this.ui.json_mode = true;
					}
					return this.changed({ redraw: ["what"], preview: false });
				case "f_add":
					draft.filters.push({ field: "", mode: "value", value: "", token: "today", n: 7 });
					this.changed({ redraw: ["filters"], preview: false });
					return this.$root.find(`[data-in=f_field][data-i=${draft.filters.length - 1}]`).trigger("focus");
				case "f_remove":
					draft.filters.splice(i, 1);
					return this.changed({ redraw: ["filters"] });
				case "var":
					return this.insert_var((this.data.variables || [])[cint(value)]);
				case "unpick":
					draft[$t.data("kind")] = null;
					if ($t.data("kind") === "report") {
						this.ui.columns = null;
						this.ui.columns_for = null;
						this.ui.filter_mode = null;
					}
					this.ui.pick_open = $t.data("kind");
					this.ui.add_q = "";
					this.ui.results = [];
					this.changed({ redraw: ["what", "who"] });
					this.$root.find(`[data-in=pick_q][data-kind=${$t.data("kind")}]`).trigger("focus");
					return this.run_search();
				case "pick":
					return this.apply_picked_result($t.data("kind"), this.ui.results[i]);
				case "add_column":
					if (draft.recipients.some((r) => r.report_column === value)) return;
					draft.recipients.push({ recipient_type: "Report Column", report_column: value });
					this.ui.labels[`Report Column:${value}`] = __(((this.ui.columns || []).find((c) => c.fieldname === value) || {}).label || value);
					return this.changed({ redraw: ["who"] });
				case "pick_contacts":
					return this.pick_contacts();
				case "r_clear":
					draft.recipients = draft.recipients.filter((r) => r.recipient_type !== "Phone");
					return this.changed({ redraw: ["who"] });
				case "r_remove":
					draft.recipients.splice(i, 1);
					return this.changed({ redraw: ["who"] });
				case "test":
					return this.send_test();
				case "run_now":
					return this.run_now();
				case "save":
					return this.save_alert();
				case "delete":
					return this.delete_alert();
			}
		}

		on_input(e) {
			const $t = $(e.currentTarget);
			const key = $t.data("in");
			const i = cint($t.attr("data-i"));
			const draft = this.draft;
			const v = $t.val();
			switch (key) {
				case "alert_name":
					draft.alert_name = v;
					return this.changed();
				case "notification_time":
					draft.notification_time = v;
					this.draw_sentence();
					return this.changed();
				case "message":
					draft.message = v;
					this.$root.find('[data-act="tpl_from_text"]').prop("disabled", !v.trim());
					return this.changed();
				case "tpl_q": {
					this.ui.tpl_q = v;
					this.draw_body();
					const el = this.$root.find("[data-in=tpl_q]").trigger("focus").get(0);
					if (el) el.selectionStart = el.selectionEnd = el.value.length;
					return;
				}
				case "f_field":
					draft.filters[i].field = v;
					return this.changed();
				case "f_value":
					draft.filters[i].value = v;
					return this.changed();
				case "rf_n": {
					const field = $t.data("field");
					draft.rf.tokens[field] = String(draft.rf.tokens[field] || "last_days:7").replace(/:\d+$/, `:${Math.max(1, cint(v))}`);
					return this.changed();
				}
				case "f_n":
					draft.filters[i].n = cint(v);
					return this.changed();
				case "raw_static":
				case "raw_dynamic":
					draft.filters_raw = draft.filters_raw || { filters_json: "", dynamic_filters_json: "" };
					draft.filters_raw[key === "raw_static" ? "filters_json" : "dynamic_filters_json"] = v;
					return this.changed();
				case "pick_q":
					this.ui.pick_open = $t.data("kind");
					this.ui.add_q = v;
					this.ui.searching = true;
					return this.search_later();
				case "test_phone":
					this.ui.test_phone = v;
					return;
			}
		}

		on_change(e) {
			const $t = $(e.currentTarget);
			const key = $t.data("ch");
			const draft = this.draft;
			if (["periodicity", "day_of_week", "day_of_month", "month_of_year"].includes(key)) {
				draft[key] = key === "day_of_month" ? cint($t.val()) : $t.val();
				this.changed({ redraw: key === "periodicity" ? ["when"] : [] });
				return this.draw_sentence();
			}
			if (key === "enabled") {
				draft.enabled = $t.is(":checked") ? 1 : 0;
				return this.changed({ preview: false });
			}
			if (key === "rf_token") {
				const v = $t.val();
				draft.rf.tokens[$t.data("field")] = v.endsWith(":N") ? v.replace(":N", ":7") : v;
				return this.changed({ redraw: ["filters"] });
			}
			if (key === "f_token") {
				draft.filters[cint($t.attr("data-i"))].token = $t.val();
				return this.changed({ redraw: ["filters"] });
			}
		}

		on_key(e) {
			if (e.key === "Escape") {
				if (this.ui.pick_open) {
					e.stopPropagation();
					return this.close_pick();
				}
				if ($(".modal.show").length) return;
				e.stopPropagation();
				return this.close();
			}
			if (e.key === "Enter") {
				const $t = $(e.target);
				if ($t.is("[data-in=pick_q]") && this.ui.results.length) {
					e.preventDefault();
					return this.apply_picked_result($t.data("kind"), this.ui.results[0]);
				}
				if ($t.is("[data-in=test_phone]")) {
					e.preventDefault();
					return this.send_test();
				}
			}
			if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
				e.preventDefault();
				return this.save_alert();
			}
			if (e.key === "ArrowDown" && $(e.target).is("[data-in=pick_q]")) {
				e.preventDefault();
				this.$root.find(".whatsapp-kit-alert-editor__option").first().trigger("focus");
			}
		}

		// ---- actions -------------------------------------------------------------------------------

		close_pick() {
			const kind = this.ui.pick_open;
			this.ui.pick_open = null;
			this.ui.results = [];
			this.$root.find(`[data-in=pick_q][data-kind=${kind}]`).attr("aria-expanded", "false").siblings(".whatsapp-kit-alert-editor__results").remove();
		}

		async run_search() {
			const kind = this.ui.pick_open;
			if (!kind) return;
			const search_kind = kind;
			const add_query = this.ui.add_q;
			try {
				// a print format is one of the chosen report's own
				const extra = search_kind === "print_format" ? { report: (this.draft && this.draft.report) || "" } : undefined;
				const rows = await this.opts.search(search_kind, add_query, extra);
				if (this.ui.pick_open !== kind || this.ui.add_q !== add_query) return;
				this.ui.results = rows || [];
			} catch (err) {
				this.ui.results = [];
			}
			this.ui.searching = false;
			const $pick = this.$root.find(`[data-in=pick_q][data-kind=${kind}]`).closest(".whatsapp-kit-alert-editor__pick");
			$pick.find(".whatsapp-kit-alert-editor__results").remove();
			$pick.append(this.results_html(kind));
			$pick.find("input").attr("aria-expanded", "true");
		}

		apply_picked_result(kind, row) {
			if (!row) return;
			const draft = this.draft;
			this.ui.pick_open = null;
			this.ui.results = [];
			this.ui.add_q = "";
			draft[kind] = row.value;
			this.ui.labels[`${kind}:${row.value}`] = row.description;
			if (kind === "report") {
				// a new report brings its own filters
				draft.rf = { values: {}, tokens: {} };
				draft.builder = null;
				draft.filters = [];
				draft.filters_raw = null;
				// another report's print format cannot print this one
				draft.print_format = null;
				this.ui.json_mode = false;
				this.ui.report_defs = null;
				this.ui.filter_mode = "loading";
				this.load_report_filters();
				if (!draft.alert_name.trim()) {
					draft.alert_name = row.label;
					this.$root.find("[data-in=alert_name]").val(row.label);
				}
				this.load_columns();
			}
			this.changed({ redraw: ["what", "who"] });
		}

		insert_var(v) {
			if (!v) return;
			const el = this.$root.find("[data-in=message]").get(0);
			if (!el) return;
			const start = el.selectionStart ?? el.value.length;
			const end = el.selectionEnd ?? el.value.length;
			el.value = el.value.slice(0, start) + v.code + el.value.slice(end);
			el.focus();
			el.selectionStart = el.selectionEnd = start + v.code.length;
			this.draft.message = el.value;
			this.changed();
		}

		async load_columns() {
			const draft = this.draft;
			if (!draft.report || !this.opts.report_columns) return;
			if (this.ui.columns_for === draft.report && this.ui.columns) return;
			this.ui.columns = null;
			this.ui.columns_for = draft.report;
			try {
				const filters = JSON.parse(this.payload().filters_json || "{}");
				this.ui.columns = (await this.opts.report_columns(draft.report, filters)) || [];
			} catch (err) {
				this.ui.columns = [];
			}
			this.draw_who();
		}

		async run_preview() {
			if (!this.draft) return;
			const seq = (this.preview_seq = (this.preview_seq || 0) + 1);
			this.ui.previewing = true;
			this.draw_status();
			try {
				const result = await this.opts.preview(this.payload());
				if (seq !== this.preview_seq) return;
				this.ui.preview = result || {};
			} catch (err) {
				if (seq !== this.preview_seq) return;
				this.ui.preview = { problem: err && err.message ? err.message : __("The preview could not run"), next_runs: [] };
			}
			this.ui.previewing = false;
			this.draw_preview();
			this.draw_next();
			this.draw_foot();
			// the step header of "who" carries how many numbers the recipients became
			const $who = this.$root.find("[data-step=who] .whatsapp-kit-alert-editor__step-title");
			const count = this.ui.preview.recipients_count;
			$who.find("span").remove();
			if (count != null && this.draft.recipients.length) {
				$who.append(`<span>${escape_html(whatsapp.ui.plural(count, { one: __("Reaches {0} number"), other: __("Reaches {0} numbers") }))}</span>`);
			}
		}

		async send_test() {
			const phone = (this.ui.test_phone || "").trim();
			if (!phone) {
				this.$root.find("[data-in=test_phone]").trigger("focus");
				return frappe.show_alert({ message: __("Enter the number to send the test to"), indicator: "orange" });
			}
			this.ui.testing = true;
			this.draw_test();
			try {
				const r = await this.opts.send_test(this.payload(), phone);
				whatsapp.ui.test_phone.set(r && r.phone_e164 ? r.phone_e164 : phone);
				frappe.show_alert({ message: __("Test sent to {0}", [whatsapp.ui.phone(r && r.phone_e164 ? r.phone_e164 : phone)]), indicator: "green" });
			} catch (err) {
				frappe.show_alert({ message: err && err.message ? escape_html(err.message) : __("The test could not be sent"), indicator: "red" });
			}
			this.ui.testing = false;
			this.draw_test();
		}

		run_now() {
			const draft = this.draft;
			if (this.is_dirty()) return frappe.show_alert({ message: __("Save the changes first; a run uses the saved alert."), indicator: "orange" });
			frappe.confirm(__("Run {0} now for every recipient? The schedule is not changed.", [escape_html(draft.alert_name)]), async () => {
				try {
					await this.opts.run_now(draft.name);
					frappe.show_alert({ message: __("The alert is running in the background"), indicator: "green" });
				} catch (err) {
					frappe.show_alert({ message: err && err.message ? escape_html(err.message) : __("Something went wrong. Please try again."), indicator: "red" });
				}
			});
		}

		async save_alert() {
			if (this.ui.saving || !this.data.can_write) return;
			const draft = this.draft;
			if (!draft.alert_name.trim()) {
				this.$root.find("[data-in=alert_name]").trigger("focus");
				return frappe.show_alert({ message: __("Name the alert first"), indicator: "orange" });
			}
			this.ui.saving = true;
			this.draw_foot();
			try {
				const r = await this.opts.save(this.payload());
				const was_new = !draft.name;
				draft.name = r.name;
				draft.alert_name = r.name;
				this.clean = JSON.stringify(draft);
				frappe.show_alert({ message: was_new ? __("Alert created") : __("Alert saved"), indicator: "green" });
				this.opts.on_saved && this.opts.on_saved(r);
				// the saved alert's own state (next run, counters, what it can do)
				this.data = await this.opts.load(r.name);
				this.draft = this.build_draft_from_alert(this.data.alert);
				this.clean = JSON.stringify(this.draft);
				this.ui.saving = false;
				this.ui.filter_mode = null;
				this.render();
				this.run_preview();
				if (this.draft.report) this.load_report_filters();
			} catch (err) {
				this.ui.saving = false;
				this.draw_foot();
				frappe.show_alert({ message: err && err.message ? escape_html(err.message) : __("Could not save"), indicator: "red" });
			}
		}

		delete_alert() {
			const draft = this.draft;
			frappe.confirm(__("Delete {0}? The messages it already sent stay in the log.", [escape_html(draft.alert_name)]), async () => {
				try {
					await this.opts.remove(draft.name);
					frappe.show_alert({ message: __("Alert deleted"), indicator: "green" });
					this.opts.on_saved && this.opts.on_saved({ name: draft.name, deleted: true });
					this.close(true);
				} catch (err) {
					frappe.show_alert({ message: err && err.message ? escape_html(err.message) : __("Could not delete"), indicator: "red" });
				}
			});
		}
	}

	whatsapp.ui.AlertEditor = AlertEditor;
})();
