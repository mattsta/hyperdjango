"""The features a HyperPager plan grants (``Plan.entitlements``, ``app.PLANS``).

Each name is checked where the feature is used, by the platform's guard
(``Require.entitlement``): an organization whose plan lacks it is refused with
the 403 that names its plan and the feature, before the handler runs, so a
refused request writes nothing.

* :data:`ANALYTICS` — ``/analytics`` and ``/api/analytics/*``.
* :data:`AUTOMATION` — changing what fires on an incident's moves: registering,
  changing, rotating or switching on/off a webhook endpoint, a runbook action
  or a chat channel, and sending a webhook delivery again. Reading them and
  removing them is not gated (an organization that left the plan can see and
  delete what it configured), nor is re-arming a dead outbound call (a ticket's
  call is one, and ticketing is every plan's), nor a chat button (a member
  moving an incident).

Organization keys are every plan's: no plan names them, so nothing checks a
name nobody can lack.
"""

ANALYTICS = "analytics"
AUTOMATION = "automation"

__all__ = ["ANALYTICS", "AUTOMATION"]
