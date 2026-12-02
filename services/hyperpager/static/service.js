// The integration setup page (row D7): copy URLs, mint a key (shown once),
// send a test event.
(function () {
  "use strict";
  var setup = document.getElementById("setup");
  if (!setup) { return; }
  var id = setup.dataset.service;
  var status = document.getElementById("setup-status");

  function copy(text) {
    if (navigator.clipboard) { navigator.clipboard.writeText(text); }
  }

  document.querySelectorAll("[data-copy]").forEach(function (button) {
    button.addEventListener("click", function () { copy(button.dataset.copy); });
  });

  function post(path, payload) {
    return fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": setup.dataset.csrf },
      body: JSON.stringify(payload)
    }).then(function (response) {
      return response.json().then(function (answer) { return { ok: response.ok, answer: answer }; });
    });
  }

  document.getElementById("mint").addEventListener("submit", function (event) {
    event.preventDefault();
    post("/api/services/" + id + "/keys", { name: this.name.value }).then(function (r) {
      if (!r.ok) { status.textContent = r.answer.detail || "Refused"; return; }
      document.getElementById("minted-key").textContent = r.answer.key;
      document.getElementById("minted").hidden = false;
    });
  });

  document.getElementById("copy-minted").addEventListener("click", function () {
    copy(document.getElementById("minted-key").textContent);
  });

  document.getElementById("test-event").addEventListener("click", function () {
    post("/services/" + id + "/test", {}).then(function (r) {
      status.textContent = r.ok ? "Test event recorded: " + r.answer.summary : (r.answer.detail || "Refused");
    });
  });
})();
