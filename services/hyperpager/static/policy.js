// The escalation policy editor (row D6): levels of targets, saved through
// the policy API — a definition that reaches nobody is refused with the
// level and the range.
(function () {
  "use strict";
  var form = document.getElementById("policy-form");
  if (!form) { return; }
  var levels = document.getElementById("levels");
  var template = document.getElementById("level-template");
  var status = document.getElementById("policy-status");
  var maxLevels = parseInt(form.dataset.maxLevels, 10);

  function select(selectElement, targets) {
    var wanted = targets.map(function (t) { return t.kind + ":" + t.id; });
    Array.prototype.forEach.call(selectElement.options, function (option) {
      option.selected = wanted.indexOf(option.value) >= 0;
    });
  }

  function chosen(selectElement) {
    return Array.prototype.filter.call(selectElement.options, function (o) { return o.selected; })
      .map(function (o) { var parts = o.value.split(":"); return { kind: parts[0], id: parseInt(parts[1], 10) }; });
  }

  function renumber() {
    levels.querySelectorAll("fieldset.level").forEach(function (fieldset, index) {
      fieldset.querySelector("legend").textContent = "Level " + (index + 1);
    });
  }

  function addLevel(level) {
    if (levels.querySelectorAll("fieldset.level").length >= maxLevels) { return; }
    var fieldset = template.content.firstElementChild.cloneNode(true);
    if (level) {
      fieldset.querySelector("[name=timeout_minutes]").value = level.timeout_minutes;
      select(fieldset.querySelector("[name=targets]"), level.targets);
    }
    fieldset.querySelector("[data-remove]").addEventListener("click", function () {
      fieldset.remove();
      renumber();
    });
    levels.appendChild(fieldset);
    renumber();
  }

  var definition = JSON.parse(form.dataset.definition);
  if (definition) {
    form.name.value = definition.name;
    form.description.value = definition.description;
    form.repeat_count.value = definition.repeat_count;
    definition.levels.forEach(addLevel);
    select(form.fallback, definition.fallback);
  } else {
    addLevel(null);
  }
  document.getElementById("add-level").addEventListener("click", function () { addLevel(null); });

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var payload = {
      name: form.name.value,
      description: form.description.value,
      repeat_count: parseInt(form.repeat_count.value, 10),
      levels: Array.prototype.map.call(levels.querySelectorAll("fieldset.level"), function (fieldset) {
        return {
          timeout_minutes: parseInt(fieldset.querySelector("[name=timeout_minutes]").value, 10),
          targets: chosen(fieldset.querySelector("[name=targets]"))
        };
      }),
      fallback: chosen(form.fallback)
    };
    var existing = form.dataset.policy;
    fetch(existing ? "/api/escalation-policies/" + existing : "/api/escalation-policies", {
      method: existing ? "PUT" : "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": form.dataset.csrf },
      body: JSON.stringify(payload)
    }).then(function (response) {
      return response.json().then(function (answer) {
        if (!response.ok) {
          status.textContent = (answer.detail || "Refused") + (answer.errors ? " — " + JSON.stringify(answer.errors) : "");
          return;
        }
        window.location.href = "/policies/" + answer.id;
      });
    });
  });
})();
