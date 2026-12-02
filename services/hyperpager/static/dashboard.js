// The incident dashboard (row D1): live refresh, keyboard, bulk actions.
// Needs static/live.js loaded first.
(function () {
  "use strict";
  var rows = document.getElementById("rows");
  var filters = document.getElementById("filters");
  var status = document.getElementById("bulk-status");
  if (!rows || !filters) { return; }
  var current = -1;

  function rowList() { return rows.querySelectorAll("tr[data-incident]"); }

  var keep = [];

  function refresh() {
    keep = selected();
    var params = new URLSearchParams(new FormData(filters)).toString();
    htmx.ajax("GET", "/incidents/rows?" + params, { target: "#rows", swap: "innerHTML" });
  }

  // A refresh keeps what was selected: a move elsewhere must not drop it.
  rows.addEventListener("htmx:afterSwap", function () {
    keep.forEach(function (id) {
      var box = rows.querySelector("input[name=incident_ids][value='" + id + "']");
      if (box) { box.checked = true; }
    });
    keep = [];
  });

  function focusRow(index) {
    var list = rowList();
    if (!list.length) { return; }
    current = Math.max(0, Math.min(index, list.length - 1));
    list[current].focus();
  }

  function selected() {
    var ids = [];
    rows.querySelectorAll("input[name=incident_ids]:checked").forEach(function (box) {
      ids.push(parseInt(box.value, 10));
    });
    return ids;
  }

  function bulk(action) {
    var ids = selected();
    if (!ids.length) { status.textContent = "Select incidents first (x)."; return; }
    fetch("/incidents/bulk", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": rows.dataset.csrf },
      body: JSON.stringify({ action: action, incident_ids: ids })
    }).then(function (response) { return response.json(); }).then(function (answer) {
      status.textContent = answer.action + ": " + answer.moved.length + " moved, " +
        answer.skipped.length + " skipped.";
      refresh();
    });
  }

  document.querySelectorAll("[data-bulk]").forEach(function (button) {
    button.addEventListener("click", function () { bulk(button.dataset.bulk); });
  });

  document.addEventListener("keydown", function (event) {
    var tag = (event.target.tagName || "").toLowerCase();
    if (tag === "select" || tag === "input" && event.target.type !== "checkbox") { return; }
    if (event.key === "j") { focusRow(current + 1); }
    else if (event.key === "k") { focusRow(current - 1); }
    else if (event.key === "x") {
      var list = rowList();
      if (current >= 0 && list[current]) {
        var box = list[current].querySelector("input[type=checkbox]");
        box.checked = !box.checked;
      }
    }
    else if (event.key === "a") { bulk("acknowledge"); }
    else if (event.key === "r") { bulk("resolve"); }
    else if (event.key === "/") { event.preventDefault(); document.getElementById("filter-service").focus(); }
    else { return; }
  });

  // Live (static/live.js): a move refreshes the rows, and so does a
  // reconnect (a move made while the stream was away is not replayed).
  window.pagerLive(document.getElementById("live-status"), refresh, refresh);
})();
