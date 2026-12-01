// The product's name in the Desk sidebar header is drawn as its wordmark (`desk/brand.js`). Desk
// rebuilds the sidebar when the workspace changes, so the wordmark is put back whenever the header
// is drawn — and only on this app's header, recognised by the subtitle Desk writes there (the app
// title from `hooks.py`). The app no longer shows a «Beta» tag beside its name (owner, 2026-12-01).

(function () {
	const APP_TITLE = "WhatsappNext";

	function draw_wordmark_in_sidebar_header() {
		document.querySelectorAll(".body-sidebar .sidebar-header .header-subtitle").forEach((sub) => {
			if (sub.querySelector(".wn-wordmark")) return;
			// the module's name ("WhatsApp Next") reaches the header too, depending on the route
			const ours = [APP_TITLE, "WhatsApp Next"].flatMap((n) => [n, __(n)]);
			if (!ours.includes(sub.textContent.trim())) return;
			sub.innerHTML = whatsapp_next.brand.wordmark();
		});
	}

	let pending = null;
	const schedule = () => {
		window.clearTimeout(pending);
		pending = window.setTimeout(draw_wordmark_in_sidebar_header, 50);
	};

	$(document).on("page-change", schedule);
	$(() => {
		schedule();
		const root = document.querySelector(".body-sidebar-container") || document.body;
		new MutationObserver(schedule).observe(root, { childList: true, subtree: true });
	});
})();
