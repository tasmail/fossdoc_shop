// The owner's page for the Manual hand-over of a paid server (System Manager only): the orders by state, the files and
// the values of one order, and the marks that the owner gives after the server is started by hand.
frappe.pages["hosting-handover"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Hosting hand-over"), single_column: true });
	const body = $('<div class="hosting-handover"></div>').appendTo(page.main);
	const method = (name) => "fossdoc_shop.hosting.desk." + name;
	const esc = frappe.utils.escape_html;

	function call(name, args, done) {
		frappe.call({ method: method(name), type: "POST", args: args, callback: done });
	}

	function mark(order, result, attempt) {
		const needsReason = result === "refused" || result === "failed";
		const send = (reason) =>
			call("mark", { order: order, result: result, reason: reason || "", attempt: attempt }, (r) => {
				frappe.show_alert({ message: r.message ? __("Done") : __("Nothing changed"), indicator: r.message ? "green" : "orange" });
				refresh();
			});
		if (needsReason) {
			frappe.prompt({ fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1 }, (v) => send(v.reason), __("Mark: {0}", [result]));
		} else {
			frappe.confirm(__("Mark {0} as {1}?", [order, result]), () => send(""));
		}
	}

	function showPackage(order) {
		frappe.call({
			method: method("get_package"),
			args: { order: order },
			callback: (r) => {
				const p = r.message;
				const inputs = Object.keys(p.inputs).map((k) => esc(k) + " = " + esc(p.inputs[k])).join("\n");
				const links = p.names
					.map((n) => '<a href="/api/method/' + method("download") + "?order=" + encodeURIComponent(order) + "&name=" + encodeURIComponent(n) + '">' + esc(n) + " (" + p.sizes[n] + " B)</a>")
					.join("<br>");
				const guide = p.result_guide.map((g) => "<li><b>" + esc(g.mark) + "</b>: " + esc(g.text) + "</li>").join("");
				const html =
					"<p>" + esc(p.file_mode_note) + "</p>" +
					(p.missing_tags.length ? "<p class='text-danger'><b>" + __("Tags missing: set them in Hosting Settings ({0}).", [p.missing_tags.join(", ")]) + "</b> " + __("There is no command to start the run until both are set.") + "</p>" : "") +
					(p.extension ? "<p class='text-warning'>" + __("This is a new licence of a server that already runs: start the same deploy with the new licence file and the tags that server runs now (the image tags in the summary of its last deploy run). New tags would update the server. The host also refuses a new non-commercial licence whose LicenseOwner differs from the current one.") + "</p>" : "") +
					(p.department ? "<p>" + __("The main department of a new server is named after the licence owner: {0}", [esc(p.department)]) + "</p>" : "") +
					"<p><b>" + __("Files") + "</b><br>" + links + "</p>" +
					(p.init_text ? "<p><b>" + __("Init file") + "</b></p><pre>" + esc(p.init_text) + "</pre>" : "") +
					"<p><b>" + __("Values of the workflow") + "</b></p><pre>" + esc(inputs) + "</pre>" +
					"<p><b>" + __("Commands") + "</b></p><pre>" + esc(p.commands.join("\n")) + "</pre>" +
					"<p><b>" + __("The result of the run, and the mark to give") + "</b></p><ul>" + guide + "</ul><pre>" + esc(p.follow_commands.join("\n")) + "</pre>" +
					(p.account_has_signed_in ? "" : "<p class='text-warning'>" + __("The account of the order has never signed in.") + "</p>");
				frappe.msgprint({ title: esc(order), message: html, wide: true });
			},
		});
	}

	function row(group, item) {
		const flag = item.attention ? ' <span class="indicator-pill red">' + esc(item.attention) + "</span>" : "";
		const actions = [];
		if (["handed_over", "started", "unknown", "failed", "done", "paid", "handing_over"].includes(group) && group !== "done") {
			actions.push('<button class="btn btn-xs btn-default" data-act="package">' + __("Package") + "</button>");
		}
		if (["handed_over", "started", "unknown", "handing_over"].includes(group)) {
			["started", "done", "refused", "failed"].forEach((m) => actions.push('<button class="btn btn-xs btn-default" data-act="mark" data-result="' + m + '">' + m + "</button>"));
		}
		if (["failed", "unknown"].includes(group)) {
			actions.push('<button class="btn btn-xs btn-default" data-act="requeue">' + __("Hand over again") + "</button>");
			actions.push('<button class="btn btn-xs btn-default" data-act="mark" data-result="done">done</button>');
		}
		if (group === "done") {
			if (item.hosting_ready_state === "failed") actions.push('<button class="btn btn-xs btn-default" data-act="ready">' + __("Send the e-mail again") + "</button>");
			["suspended", "removed", ""].forEach((v) => actions.push('<button class="btn btn-xs btn-default" data-act="instance" data-value="' + v + '">' + (v || __("active")) + "</button>"));
		}
		return (
			'<tr data-order="' + esc(item.name) + '" data-attempt="' + (item.hosting_attempt || 0) + '"><td>' +
			'<a href="/app/sales-order/' + encodeURIComponent(item.name) + '">' + esc(item.name) + "</a>" + flag + "</td><td>" +
			esc(item.hosting_subdomain || "") + "</td><td>" + esc(item.hosting_paid_at || "") + "</td><td>" +
			esc(item.hosting_note || "") + "</td><td>" + actions.join(" ") + "</td></tr>"
		);
	}

	function refresh() {
		frappe.call({
			method: method("orders"),
			callback: (r) => {
				const d = r.message;
				let html = "";
				if (d.transport_fallback) html += '<p class="text-warning">' + __("The chosen transport is not available: the manual way is used.") + "</p>";
				html += "<p>" + __("Orders that need you: {0}", [d.attention]) + "</p>";
				d.order.forEach((g) => {
					const items = d.groups[g] || [];
					if (!items.length) return;
					html += "<h5>" + esc(g) + " (" + items.length + ")</h5><table class='table table-bordered'><thead><tr><th>" + __("Order") + "</th><th>" + __("Address") + "</th><th>" + __("Paid at (UTC)") + "</th><th>" + __("Note") + "</th><th></th></tr></thead><tbody>";
					items.forEach((i) => (html += row(g, i)));
					html += "</tbody></table>";
				});
				body.html(html || "<p class='text-muted'>" + __("No orders yet.") + "</p>");
			},
		});
	}

	body.on("click", "button[data-act]", function () {
		const tr = $(this).closest("tr");
		const order = tr.data("order");
		const act = $(this).data("act");
		if (act === "package") showPackage(order);
		else if (act === "mark") mark(order, $(this).data("result"), tr.data("attempt"));
		else if (act === "requeue") call("requeue", { order: order }, refresh);
		else if (act === "ready") call("send_ready_again", { order: order }, refresh);
		else if (act === "instance") call("set_instance", { order: order, value: $(this).data("value") }, refresh);
	});

	page.set_primary_action(__("Refresh"), refresh);
	refresh();
};
