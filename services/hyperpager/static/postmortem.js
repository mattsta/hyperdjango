// The postmortem editor (row D12): saves the text through the API.
(function () {
  "use strict";
  var form = document.getElementById("postmortem");
  if (!form) { return; }
  var status = document.getElementById("pm-status");
  form.addEventListener("submit", function (event) {
    event.preventDefault();
    fetch("/api/incidents/" + form.dataset.incident + "/postmortem", {
      method: "PUT",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": form.dataset.csrf },
      body: JSON.stringify({ body: form.body.value })
    }).then(function (response) {
      return response.json().then(function (answer) {
        status.textContent = response.ok ? "Saved " + answer.updated_at + "." : (answer.detail || "Refused");
      });
    });
  });
})();
