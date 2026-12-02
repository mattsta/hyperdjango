"""The generation of an organization's pager configuration (plan D23, F5).

Every decision HyperPager makes about an event or an incident reads the same
configuration: the organization's services and teams (a service's settings
are its default rules, its team names its team's rules) and its published
rule sets. A decision must not pay a round trip per event to learn none of
that moved, so the configuration has ONE generation per organization:

* every write of it raises :data:`CONFIG_WATCH` in the write's own
  transaction — the catalog writer's verbs (``services.hyperpager.catalog``)
  and the rule store's publish and purge (``services.hyperpager.rules.store``);
* a reader keeps what it read per generation in its own thread
  (``rules.held``, ``decide``) and reads again only when the generation
  moved.

The process that wrote uses the new configuration at once (adopted on
COMMIT); every other process within :data:`CONFIG_RECHECK_SECONDS`. A
decision's trace names the rule versions it actually used, so an
explanation is exact either way.
"""

from hyperdjango.generations import KeyedGenerationWatch

CONFIG_RECHECK_SECONDS = 1.0
"""How long another process may decide with the configuration it last read."""

CONFIG_WATCH = KeyedGenerationWatch(
    "pager-config", recheck_seconds=CONFIG_RECHECK_SECONDS
)
"""Each organization's configuration generation, keyed by organization id."""

__all__ = ["CONFIG_RECHECK_SECONDS", "CONFIG_WATCH"]
