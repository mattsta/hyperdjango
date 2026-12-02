"""
HyperManager grants: which subjects an identity may publish and subscribe to.

Authentication (signed bearer token or network-verified mTLS client
certificate), scopes, the per-identity grant cache and the audited gate are the
platform's service-identity authority (``hyperdjango.auth.service_identity``).
What is this hub's own is the grant: a subject prefix with publish and/or
subscribe rights, matched by ``subject_matches``. ``load_topic_grants`` is the
snapshot the authority caches per identity.
"""

from dataclasses import dataclass

from hyperdjango.auth.service_identity import ServicePrincipal

from .models import TopicGrant, subject_matches


@dataclass(slots=True, frozen=True)
class TopicGrants:
    """One identity's prefix grants, split by right."""

    publish_prefixes: tuple[str, ...]
    subscribe_prefixes: tuple[str, ...]

    def may_publish(self, subject: str) -> bool:
        return any(subject_matches(p, subject) for p in self.publish_prefixes)

    def may_subscribe(self, subject: str) -> bool:
        return any(subject_matches(p, subject) for p in self.subscribe_prefixes)


#: A hub caller: a platform service principal carrying its topic grants.
type Caller = ServicePrincipal[TopicGrants]


async def load_topic_grants(identity_id: int) -> TopicGrants:
    """The grant snapshot the authority caches for ``identity_id``."""
    grants = await TopicGrant.objects.filter(identity_id=identity_id).all()
    return TopicGrants(
        publish_prefixes=tuple(g.prefix for g in grants if g.can_publish),
        subscribe_prefixes=tuple(g.prefix for g in grants if g.can_subscribe),
    )
