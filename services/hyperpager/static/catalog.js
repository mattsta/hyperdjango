// The services page's forms: create a service (then go to its setup page,
// where its integration key is minted), create a team, put a member on one.
// Each posts the catalog API's JSON; a refusal shows its detail.
(function () {
  "use strict";
  var catalog = document.getElementById("catalog");
  if (!catalog) { return; }
  var status = document.getElementById("catalog-status");

  function post(path, payload) {
    return fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": catalog.dataset.csrf },
      body: JSON.stringify(payload)
    }).then(function (response) {
      return response.json().then(function (answer) { return { ok: response.ok, answer: answer }; });
    });
  }

  function refused(r) { status.textContent = r.answer.detail || "Refused"; }

  document.getElementById("new-service").addEventListener("submit", function (event) {
    event.preventDefault();
    var team = this.team_id.value;
    post("/api/services", {
      name: this.name.value,
      description: this.description.value,
      team_id: team ? Number(team) : null
    }).then(function (r) {
      if (!r.ok) { refused(r); return; }
      window.location.assign("/services/" + r.answer.id);
    });
  });

  document.getElementById("new-team").addEventListener("submit", function (event) {
    event.preventDefault();
    post("/api/teams", { name: this.name.value, description: this.description.value })
      .then(function (r) { if (!r.ok) { refused(r); return; } window.location.reload(); });
  });

  document.getElementById("add-member").addEventListener("submit", function (event) {
    event.preventDefault();
    post("/api/teams/" + this.team_id.value + "/members", {
      username: this.username.value,
      role: this.role.value
    }).then(function (r) {
      if (!r.ok) { refused(r); return; }
      status.textContent = r.answer.username + " is on the team (" + r.answer.role + ")";
    });
  });
})();
