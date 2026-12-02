"""
HyperSecret grants: which namespaces an identity may read or write.

Authentication (signed bearer token or network-verified mTLS client
certificate), the coarse scopes on the identity, the per-identity grant cache
and the audited gate are the platform's service-identity authority
(``hyperdjango.auth.service_identity``); every route funnels through it, and
every gate fails closed:

    authority.gate()               Bearer token / cert → active identity or 401
    scope=                         coarse capability on the identity or 403
    check_namespace()              explicit grant row for the namespace or 403

What is this store's own is the grant: an explicit identity → namespace row with
read and/or write, no wildcards, no policy language. ``load_namespace_grants``
is the snapshot the authority caches per identity, so the fetch hot path does
one cache probe instead of a query; revocations propagate within
HYPERSECRET_GRANT_CACHE_TTL_SECONDS seconds (default 15), immediately when made through
the admin API.
"""

from dataclasses import dataclass

from hyperdjango import HTTPException
from hyperdjango.auth.service_identity import ServicePrincipal

from .models import Namespace, NamespaceGrant


@dataclass(slots=True, frozen=True)
class NamespaceGrants:
    """One identity's grants: {namespace name: (read, write)} and the ids the
    handlers query by."""

    namespaces: dict[str, tuple[bool, bool]]
    namespace_ids: dict[str, int]


#: A store caller: a platform service principal carrying its namespace grants.
type Caller = ServicePrincipal[NamespaceGrants]


async def load_namespace_grants(identity_id: int) -> NamespaceGrants:
    """The grant snapshot the authority caches for ``identity_id``."""
    grants = await NamespaceGrant.objects.filter(identity_id=identity_id).all()
    namespaces: dict[str, tuple[bool, bool]] = {}
    namespace_ids: dict[str, int] = {}
    if grants:
        ns_by_id = {
            ns.id: ns
            for ns in await Namespace.objects.filter(
                id__in=[g.namespace_id for g in grants]
            ).all()
        }
        for g in grants:
            ns = ns_by_id.get(g.namespace_id)
            if ns is None:
                continue
            namespaces[ns.name] = (g.can_read, g.can_write)
            namespace_ids[ns.name] = ns.id
    return NamespaceGrants(namespaces=namespaces, namespace_ids=namespace_ids)


def check_namespace(caller: Caller, namespace: str, *, write: bool) -> None:
    """Explicit grant or 403. Unknown namespace and missing grant are the
    same denial — no existence oracle for ungranted namespaces."""
    grant = caller.grants.namespaces.get(namespace)
    if grant is None:
        raise HTTPException(403, f"No grant for namespace {namespace!r}")
    can_read, can_write = grant
    if write and not can_write:
        raise HTTPException(403, f"No write grant for namespace {namespace!r}")
    if not write and not can_read:
        raise HTTPException(403, f"No read grant for namespace {namespace!r}")
