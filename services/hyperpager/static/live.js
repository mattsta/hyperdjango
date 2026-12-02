// The live incident stream (/incidents/events) a page follows, and what the
// page says when the server ends or refuses it (dashboard.py's module
// docstring is the server's side):
//
//   moved       -> onMoved(hint)
//   ready       -> after a reconnect, onResumed() (a hint sent while the page
//                  was away is not replayed), and the status clears
//   ended session    -> "signed out", a sign-in link; closed for good
//   ended membership -> "no longer a member of <org>"; closed for good
//   ended channel    -> "reconnecting": the browser reconnects by itself after
//                       the server's retry hint
//   ended shutdown   -> "the server is restarting": the platform ended the
//                       stream before its drain (hyperdjango.shutdown); the
//                       browser reconnects by itself after the retry hint
//   refused person   -> "too many dashboards open", a Retry control; closed,
//                       reconnected when the person asks or once by itself
//                       after the server's retry_ms
//   refused replica  -> "this server is full": the browser reconnects by
//                       itself after the server's retry hint
//
// window.pagerLive(statusElement, onMoved, onResumed) opens the stream.
(function () {
  "use strict";

  function say(status, tone, text, control) {
    status.textContent = "";
    if (!tone) { status.hidden = true; status.className = ""; return; }
    status.className = tone;
    status.appendChild(document.createTextNode(text));
    if (control) { status.appendChild(control); }
    status.hidden = false;
  }

  function reasonOf(event) {
    try { return JSON.parse(event.data); } catch (error) { return {}; }
  }

  window.pagerLive = function (status, onMoved, onResumed) {
    if (!window.EventSource || !status) { return; }
    var source = null;
    var opened = false;
    var retriedOnce = false;
    var retryTimer = null;

    function connect() {
      if (retryTimer !== null) { clearTimeout(retryTimer); retryTimer = null; }
      source = new EventSource("/incidents/events");
      source.addEventListener("ready", function () {
        if (opened && onResumed) { onResumed(); }
        opened = true;
        retriedOnce = false;
        say(status, null);
      });
      source.addEventListener("moved", function (event) { onMoved(reasonOf(event)); });
      source.addEventListener("ended", function (event) {
        var why = reasonOf(event);
        if (why.reason === "channel") {
          say(status, "muted", "Live updates paused: reconnecting.");
          return;
        }
        if (why.reason === "shutdown") {
          say(status, "muted", "Live updates paused: the server is restarting, reconnecting.");
          return;
        }
        source.close();
        if (why.reason === "session") {
          var signIn = document.createElement("a");
          signIn.href = "/login";
          signIn.textContent = "Sign in";
          say(status, "error", "You are signed out, so this page no longer updates. ", signIn);
        } else if (why.reason === "membership") {
          say(status, "error", "You are no longer a member of " +
            (why.org || "this organization") + ", so this page no longer updates.");
        } else {
          say(status, "error", "Live updates stopped. Reload the page to resume them.");
        }
      });
      source.addEventListener("refused", function (event) {
        var why = reasonOf(event);
        if (why.reason !== "person") {
          say(status, "muted", "This server has no room for another live page: retrying.");
          return;
        }
        source.close();
        var retry = document.createElement("button");
        retry.type = "button";
        retry.className = "btn";
        retry.textContent = "Retry";
        retry.addEventListener("click", function () { say(status, null); connect(); });
        say(status, "error", "Too many dashboards open: this page does not update. " +
          "Close another one, then ", retry);
        if (!retriedOnce && why.retry_ms > 0) {
          retriedOnce = true;
          retryTimer = setTimeout(connect, why.retry_ms);
        }
      });
    }

    connect();
  };
})();
