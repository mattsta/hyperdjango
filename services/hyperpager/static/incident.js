// The incident detail page (row D2): its actions post to the incident API;
// the page reloads itself when the incident moves. Needs static/live.js
// loaded first.
(function () {
  "use strict";
  var actions = document.getElementById("actions");
  if (!actions) { return; }
  var id = actions.dataset.incident;
  var status = document.getElementById("action-status");

  function post(path, body) {
    return fetch("/api/incidents/" + id + path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": actions.dataset.csrf },
      body: JSON.stringify(body || {})
    }).then(function (response) {
      return response.json().then(function (answer) {
        if (!response.ok) { status.textContent = answer.detail || ("Refused: " + response.status); return; }
        window.location.reload();
      });
    });
  }

  actions.querySelectorAll("[data-action]").forEach(function (button) {
    button.addEventListener("click", function () { post("/" + button.dataset.action); });
  });

  function onSubmit(formId, path, read) {
    var form = document.getElementById(formId);
    if (!form) { return; }
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      post(path, read(form));
    });
  }
  onSubmit("snooze", "/snooze", function (form) { return { minutes: parseInt(form.minutes.value, 10) }; });
  onSubmit("reassign", "/reassign", function (form) { return { user_id: parseInt(form.user_id.value, 10) }; });
  onSubmit("note", "/notes", function (form) { return { body: form.body.value }; });

  // Live (static/live.js): this incident's move reloads the page, and so
  // does a reconnect (a move made while the stream was away is not replayed).
  window.pagerLive(document.getElementById("live-status"), function (hint) {
    if (String(hint.incident_id) === id) { window.location.reload(); }
  }, function () { window.location.reload(); });
})();
