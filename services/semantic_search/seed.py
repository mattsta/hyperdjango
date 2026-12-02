"""
Seed data for the semantic search example.

Seeds articles with real dense embeddings from the configured OpenAI-compatible API.
Batch-embeds (up to ``MAX_BATCH`` texts per call). Idempotent by natural key:
an article is its (title, body) under the ``demo`` author, and a run writes
only the seed articles not present yet — it never deletes one, so an article
someone wrote survives a re-seed and a full seed re-embeds nothing.

Articles need EMBEDDINGS_API_KEY; without it only the accounts are seeded.

Accounts are platform users created through ``PermissionChecker`` — the same
verbs registration uses, so the configured password policy judges every seeded
password too. Passwords come from ``HYPER_ADMIN_PASSWORD`` / ``seed_password()``
(generated and logged when unset); none is written here.

    admin  superuser + ``staff`` role (``ensure_admin_user``): may remove articles
    demo   a plain account; author of the seeded articles

Called by: uv run hyper setup --app services.semantic_search.app:app --seed services.semantic_search.seed:run
"""

import random
from collections import Counter
from datetime import timedelta

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from services.semantic_search.app import Article, Category
from services.semantic_search.embeddings import (
    MAX_BATCH,
    embed_texts,
    embeddings_configured,
)

# 30 hand-written articles showcasing HyperDjango features
CURATED_ARTICLES = [
    (
        "Introduction to Python Web Frameworks",
        "Python web frameworks like Django and Flask make building web applications fast. HyperDjango extends this with native Zig performance.",
        "web",
    ),
    (
        "PostgreSQL Performance Tuning",
        "Optimize PostgreSQL with indexing, query planning, and connection pooling. pg.zig speaks the wire protocol natively, with prepared-statement caching and pipelining.",
        "database",
    ),
    (
        "Building REST APIs",
        "REST APIs use HTTP methods for CRUD operations. HyperDjango's REST framework provides ModelSerializer, ViewSet, and pagination.",
        "api",
    ),
    (
        "Machine Learning with Neural Networks",
        "Deep learning uses neural networks to learn complex patterns. Embeddings transform text into dense vector representations.",
        "ml",
    ),
    (
        "Natural Language Processing",
        "NLP combines machine learning with language understanding. pgvector stores embeddings with HNSW indexes for fast search.",
        "ml",
    ),
    (
        "Container Deployment with Docker",
        "Docker containers package applications with dependencies. Kubernetes orchestrates deployment and scaling.",
        "devops",
    ),
    (
        "Database Migration Strategies",
        "Schema migrations track database changes. HyperDjango supports squashing, offline SQL generation, and async runners.",
        "database",
    ),
    (
        "Async Python and Concurrency",
        "Python asyncio enables concurrent I/O. HyperDjango's Zig server runs 24 OS threads without the GIL at 13K req/s.",
        "python",
    ),
    (
        "Web Security Best Practices",
        "Protect applications with HTTPS, CSRF tokens, and input validation. Use argon2id for password hashing.",
        "security",
    ),
    (
        "Vector Search and Similarity",
        "pgvector adds vector types and HNSW indexes to PostgreSQL. HyperDjango provides VectorField and native Zig SIMD ops.",
        "ml",
    ),
    (
        "Caching Strategies",
        "Multi-tier caching with L1 memory and L2 database caches. HyperDjango provides TwoTierCache and ConsistentHashRing.",
        "web",
    ),
    (
        "Monitoring and Observability",
        "Prometheus metrics and structured logging provide production visibility. hyperdjango.telemetry exports native counters + histograms to /metrics.",
        "devops",
    ),
    (
        "GraphQL vs REST",
        "GraphQL lets clients request exact data. HyperDjango's REST framework includes HMAC-signed cursor pagination.",
        "api",
    ),
    (
        "Python Type Annotations",
        "Type hints enable static analysis. HyperDjango's Zig validator processes 1.6M models/sec with SIMD batch validation.",
        "python",
    ),
    (
        "SQL Query Optimization",
        "Proper indexes and query rewrites improve performance. DataLoader batches async lookups to prevent N+1 queries.",
        "database",
    ),
    (
        "Template Engine Performance",
        "HyperDjango's Zig template engine renders in 41us cached, 220x faster compile than Jinja2.",
        "web",
    ),
    (
        "OAuth2 Authentication",
        "OAuth2 with authorization codes and PKCE. HyperDjango supports Google, GitHub, and Auth0 providers.",
        "security",
    ),
    (
        "Time Series Analytics",
        "PostgreSQL range types and window functions for analytics. HyperDjango's metering engine tracks multi-dimensional usage.",
        "database",
    ),
    (
        "Microservices Communication",
        "REST APIs, message queues, and gRPC. HyperDjango channels provide pub/sub over PostgreSQL LISTEN/NOTIFY.",
        "devops",
    ),
    (
        "Full-Text Search",
        "PostgreSQL tsvector/tsquery with GIN indexes. Combine with pgvector for hybrid keyword plus semantic search.",
        "database",
    ),
    (
        "Rate Limiting",
        "Per-IP, per-user, per-tier limits. HyperDjango's rule-based rate limiter supports path patterns and cost multipliers.",
        "security",
    ),
    (
        "WebSocket Communication",
        "HyperDjango's Zig server handles WebSocket upgrades with SIMD XOR unmasking. Channels provide pub/sub rooms.",
        "web",
    ),
    (
        "Connection Pool Management",
        "pg.zig pool provides thread-owned pinning, prepared statement caching, and background health heartbeats.",
        "database",
    ),
    (
        "Admin Interface Generation",
        "HyperAdmin provides CRUD views, search, filters, bulk actions, inline editing, RBAC, and dark mode themes.",
        "web",
    ),
    (
        "Multi-Tenant Architecture",
        "Row-level isolation with automatic query filtering. TenantMixin auto-injects tenant context.",
        "api",
    ),
    (
        "Embedding Models",
        "OpenAI text-embedding-3-small produces 1536-dim vectors. HNSW indexes trade recall for speed at scale.",
        "ml",
    ),
    (
        "Database Backup and Recovery",
        "PostgreSQL point-in-time recovery with WAL archiving. Test recovery procedures before production.",
        "database",
    ),
    (
        "CI/CD Pipelines",
        "HyperDjango's benchmark command detects query regressions in CI with EXPLAIN ANALYZE comparison.",
        "devops",
    ),
    (
        "Form Validation",
        "12 field types, cross-field clean methods, and ModelForm auto-generation from Model definitions.",
        "web",
    ),
    (
        "Structured Logging",
        "HyperDjango's loguru-compatible logger with non-blocking background writing and Zig-accelerated timestamps.",
        "devops",
    ),
]

# Templates for generating additional articles
_TEMPLATES = [
    "Understanding {topic} in {domain}",
    "A Guide to {topic} with {tool}",
    "Best Practices for {topic}",
    "How {topic} Improves {domain}",
    "{topic} Patterns for {domain}",
    "Advanced {topic} Techniques",
    "Getting Started with {topic}",
    "Scaling with {topic}",
    "{topic} Architecture Guide",
    "Practical {topic} for Engineers",
]

_TOPICS = [
    "Connection Pooling",
    "Query Caching",
    "Schema Design",
    "Index Optimization",
    "Error Handling",
    "Input Validation",
    "Rate Limiting",
    "Authentication",
    "Data Modeling",
    "API Versioning",
    "Load Testing",
    "Memory Management",
    "Configuration",
    "Health Checks",
    "Graceful Shutdown",
    "Batch Processing",
    "Event Sourcing",
    "Dependency Injection",
    "Middleware Chains",
    "Response Caching",
    "ORM Queries",
    "Prepared Statements",
    "SSL Configuration",
    "CORS Setup",
    "Password Security",
    "Session Management",
    "Token Rotation",
    "Vector Indexing",
    "Embedding Generation",
    "Similarity Search",
    "Model Serving",
    "Data Pipelines",
]

_DOMAINS = [
    "Web Applications",
    "API Services",
    "Database Systems",
    "Cloud Infrastructure",
    "Machine Learning",
    "DevOps",
    "Security Engineering",
    "Python Development",
]

_TOOLS = ["PostgreSQL", "Python", "Docker", "Kubernetes", "Prometheus", "HyperDjango"]

_BODIES = [
    "Reduces latency by eliminating unnecessary database round-trips.",
    "Proper configuration ensures the system handles peak traffic.",
    "Monitoring key metrics helps identify bottlenecks early.",
    "Automated testing catches regressions in the development cycle.",
    "Security best practices protect against injection and XSS attacks.",
    "Connection pooling amortizes the cost of establishing connections.",
    "Async processing handles thousands of concurrent requests.",
    "Index selection dramatically affects query performance.",
    "Cache invalidation balances freshness with performance.",
    "Structured logging enables efficient searching in production.",
    "Template compilation at startup eliminates per-request overhead.",
    "Rate limiting protects services from abuse.",
    "Schema migrations enable safe rollbacks when issues arise.",
    "Health endpoints enable load balancers to route traffic correctly.",
    "Graceful shutdown ensures in-flight requests complete.",
    "Background tasks offload expensive computations.",
    "HNSW indexes provide sub-millisecond nearest neighbor search.",
    "Password hashing with argon2id resists brute-force attacks.",
    "Session-based auth avoids the security issues of JWT tokens.",
    "Vector similarity search finds semantically related content.",
]

#: How many generated articles join the curated ones.
GENERATED_COUNT = 970

#: How many titles one presence query names.
TITLE_BATCH = 500


def seed_articles() -> list[tuple[str, str, str]]:
    """Every article the seed writes, as (title, body, category): the curated
    ones and the generated ones, the same list on every run (a fixed RNG)."""
    rng = random.Random(42)
    generated: list[tuple[str, str, str]] = []
    for _ in range(GENERATED_COUNT):
        topic = rng.choice(_TOPICS)
        domain = rng.choice(_DOMAINS)
        tool = rng.choice(_TOOLS)
        title = rng.choice(_TEMPLATES).format(topic=topic, domain=domain, tool=tool)
        body = " ".join(rng.sample(_BODIES, k=rng.randint(3, 5)))
        category = rng.choice([c.value for c in Category])
        generated.append((title, body, category))
    return [*CURATED_ARTICLES, *generated]


def missing_articles(
    wanted: list[tuple[str, str, str]], present: Counter[tuple[str, str]]
) -> list[tuple[str, str, str]]:
    """The seed articles not in the database yet, by natural key.

    An article is its (title, body) under the seed's author; the seed list
    may hold one key more than once, so it is matched as a multiset: two
    wanted copies and one present leave one to write. Nothing present is
    ever removed — an article someone wrote stays, and a re-run of a full
    seed writes (and pays to embed) nothing.
    """
    left = Counter(present)
    missing: list[tuple[str, str, str]] = []
    for article in wanted:
        key = (article[0], article[1])
        if left[key] > 0:
            left[key] -= 1
        else:
            missing.append(article)
    return missing


async def _embed_and_insert(
    articles: list[tuple[str, str, str]], author_id: int
) -> None:
    """Embed ``articles`` in batches of :data:`MAX_BATCH` and save each one.

    Seeds use ``Model(...).save()`` so TimestampMixin, validation and enum
    coercion run; the ORM formats the vector for the pgvector column. The
    spread of ``created_at`` (up to 90 days back) is set explicitly —
    TimestampMixin fills only an unset one.
    """
    now = utc_now()
    for start in range(0, len(articles), MAX_BATCH):
        chunk = articles[start : start + MAX_BATCH]
        vectors = await embed_texts([f"{title} {body}" for title, body, _ in chunk])
        for (title, body, category), vec in zip(chunk, vectors, strict=True):
            await Article(
                title=title,
                body=body,
                category=category,
                author_id=author_id,
                embedding=vec,
                created_at=now - timedelta(days=random.randint(0, 90)),
            ).save()


async def run(db=None) -> None:
    """Seed the accounts, then any seed article not written yet (with real
    embeddings from the configured provider)."""
    if db is None:
        db = get_db()

    # Accounts — always created (the site works without the embeddings API).
    checker = PermissionChecker(db)
    await checker.ensure_tables()
    await checker.ensure_admin_user()
    demo = await User.objects.filter(username="demo").first()
    if demo is None:
        demo = await checker.create_user("demo", seed_password("demo"))
    logger.info("    accounts: admin (staff), demo")

    if not embeddings_configured():
        logger.warning(
            "EMBEDDINGS_API_KEY not set — skipping article seeding. "
            "Set it and re-run: export EMBEDDINGS_API_KEY=sk-..."
        )
        return

    wanted = seed_articles()
    titles = sorted({title for title, _, _ in wanted})
    present: Counter[tuple[str, str]] = Counter()
    for start in range(0, len(titles), TITLE_BATCH):
        rows = (
            await Article.objects.filter(
                author_id=demo.id, title__in=titles[start : start + TITLE_BATCH]
            )
            .values("title", "body")
            .limit(len(wanted))
            .all()
        )
        present.update((row["title"], row["body"]) for row in rows)
    missing = missing_articles(wanted, present)
    if not missing:
        logger.info("  vs_articles: already seeded ({n} articles)", n=len(wanted))
        return
    logger.info(
        "  Embedding {n} of {total} seed articles (batch size {bs})...",
        n=len(missing),
        total=len(wanted),
        bs=MAX_BATCH,
    )
    await _embed_and_insert(missing, demo.id)

    # Planner statistics for the HNSW index, now that the rows exist.
    await Article.objects.analyze()
    logger.success("  vs_articles: {n} seed articles written", n=len(missing))
