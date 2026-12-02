// The schedule editor (row D3): preview a layer — the exact checker's
// intervals and gaps over the coming weeks — before saving it.
(function () {
  "use strict";
  var editor = document.getElementById("editor");
  if (!editor) { return; }
  var id = editor.dataset.schedule;
  var form = document.getElementById("layer-form");
  var result = document.getElementById("preview-result");
  var status = document.getElementById("editor-status");
  var memberIds = {};
  var memberNames = {};
  document.querySelectorAll("#members option").forEach(function (option) {
    memberIds[option.value] = parseInt(option.dataset.id, 10);
    memberNames[option.dataset.id] = option.value;
  });

  function minutes(text) {
    var parts = text.trim().split(":");
    return parseInt(parts[0], 10) * 60 + parseInt(parts[1] || "0", 10);
  }

  function hhmm(total) {
    var h = Math.floor(total / 60), m = total % 60;
    return (h < 10 ? "0" : "") + h + ":" + (m < 10 ? "0" : "") + m;
  }

  function body() {
    var members = form.members.value.split(",").map(function (name) { return name.trim(); })
      .filter(function (name) { return name; });
    var restrictions = form.restrictions.value.split(",").map(function (span) { return span.trim(); })
      .filter(function (span) { return span; }).map(function (span) {
        var ends = span.split("-");
        return { start_minute: parseInt(ends[0], 10), end_minute: parseInt(ends[1], 10) };
      });
    return {
      name: form.name.value,
      zone: form.zone.value,
      start_date: form.start_date.value,
      handoff_minutes: form.handoffs.value.split(",").map(minutes),
      boundaries_per_turn: parseInt(form.boundaries_per_turn.value, 10),
      start_index: parseInt(form.start_index.value, 10),
      member_user_ids: members.map(function (name) { return memberIds[name] || 0; }),
      restrictions: restrictions
    };
  }

  function send(method, path, payload) {
    return fetch("/api/schedules/" + id + path, {
      method: method,
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": editor.dataset.csrf },
      body: JSON.stringify(payload)
    }).then(function (response) {
      return response.json().then(function (answer) { return { ok: response.ok, answer: answer }; });
    });
  }

  function refusal(answer) {
    var text = answer.detail || "Refused";
    if (answer.errors) { text += " — " + JSON.stringify(answer.errors); }
    return text;
  }

  function show(answer) {
    result.textContent = "";
    var heading = document.createElement("p");
    heading.textContent = answer.gaps.length
      ? answer.gaps.length + " gap(s): nobody would be on call" +
        (answer.would_refuse ? " — this published schedule refuses the save." : ".")
      : "Covered throughout." + (answer.thin.length ? " " + answer.thin.length + " span(s) have no second layer behind them." : "");
    heading.className = answer.gaps.length ? "error" : "muted";
    result.appendChild(heading);
    var list = document.createElement("ol");
    var rows = answer.covers.map(function (c) { return { start: c.start, text: (memberNames[c.user_id] || ("user " + c.user_id)) + " — " + c.start + " to " + c.end + " (" + c.kind + ")", gap: false }; })
      .concat(answer.gaps.map(function (g) { return { start: g.start, text: "GAP — nobody from " + g.start + " to " + g.end, gap: true }; }));
    rows.sort(function (a, b) { return a.start < b.start ? -1 : a.start > b.start ? 1 : 0; });
    rows.forEach(function (row) {
      var item = document.createElement("li");
      item.textContent = row.text;
      if (row.gap) { item.className = "gap"; }
      list.appendChild(item);
    });
    result.appendChild(list);
  }

  document.getElementById("preview").addEventListener("click", function () {
    send("POST", "/layers/" + form.position.value + "/preview?days=" + form.days.value, body())
      .then(function (r) { if (r.ok) { show(r.answer); } else { result.textContent = refusal(r.answer); } });
  });

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    send("PUT", "/layers/" + form.position.value, body()).then(function (r) {
      if (r.ok) { window.location.reload(); } else { status.textContent = refusal(r.answer); }
    });
  });

  document.getElementById("publish-form").addEventListener("submit", function (event) {
    event.preventDefault();
    send("POST", "/publish", { coverage_days: parseInt(this.coverage_days.value, 10) }).then(function (r) {
      if (r.ok) { window.location.reload(); } else { status.textContent = refusal(r.answer); }
    });
  });

  document.querySelectorAll("[data-edit]").forEach(function (button) {
    button.addEventListener("click", function () {
      var layer = JSON.parse(button.closest(".layer").dataset.layer);
      form.position.value = layer.position;
      form.name.value = layer.name;
      form.zone.value = layer.zone;
      form.start_date.value = layer.start_date;
      form.handoffs.value = layer.handoff_minutes.map(hhmm).join(", ");
      form.boundaries_per_turn.value = layer.boundaries_per_turn;
      form.start_index.value = layer.start_index;
      form.members.value = layer.member_user_ids.map(function (u) { return memberNames[u] || u; }).join(", ");
      form.restrictions.value = layer.restrictions.map(function (r) { return r.start_minute + "-" + r.end_minute; }).join(", ");
      form.scrollIntoView();
    });
  });
})();
