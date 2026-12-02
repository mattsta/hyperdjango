"""
End-to-end tests for Bookstore API service.

# hyper-test: e2e

Tests the full REST framework showcase:
- ModelViewSet CRUD (list, create, retrieve, update, partial_update, destroy)
- Custom @action endpoints (publish, feature, featured, stats)
- Pagination (PageNumber for books, Cursor for reviews)
- Filtering (FieldFilter, SearchFilter, OrderingFilter)
- Authentication (session login, unauthenticated access, API key)
- ETag / conditional caching (304 Not Modified)
- Nested router (authors/{id}/books)
- OpenAPI / Swagger UI
- Validation and error handling
"""

import json
import sys
import time

from e2e_helper import (
    ADMIN_PASSWORD,
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    Session,
    http_get,
    service_app,
    service_seed,
)

from hyperdjango.testkit import hyper_setup
from hyperdjango.testkit.reads import field, nullable, obj, objs

PASS = 0
FAIL = 0
ERRORS: list[str] = []


def check(name: str, response: E2EResponse, expected_status: int = 200) -> bool:
    global PASS, FAIL
    if response.status == expected_status:
        PASS += 1
        print(f"  PASS  {name} ({response.status})")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}: expected {expected_status}, got {response.status}"
    print(msg)
    ERRORS.append(msg)
    if response.body:
        print(f"        body: {response.body[:300]}")
    return False


def check_val(name: str, actual, expected) -> bool:
    global PASS, FAIL
    if actual == expected:
        PASS += 1
        print(f"  PASS  {name}")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}: expected {expected!r}, got {actual!r}"
    print(msg)
    ERRORS.append(msg)
    return False


def check_true(name: str, condition: bool) -> bool:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}: condition was False"
    print(msg)
    ERRORS.append(msg)
    return False


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("Bookstore API E2E Tests")
    print("=" * 60)

    port = TEST_PORTS["bookstore_api"]

    # Run setup + seed before starting the server
    hyper_setup(service_app("bookstore_api"), seed=service_seed("bookstore_api"))

    with AppRunner(
        service_app("bookstore_api"),
        host="127.0.0.1",
        port=port,
        readiness_path="/health",
    ) as runner:
        base = runner.url()
        print(f"\nServer running at {base}\n")

        # ── Health ──────────────────────────────────────────────
        print("--- Health ---")
        r = http_get(f"{base}/health")
        check("health endpoint", r, 200)
        if r.status == 200:
            check_true("health status ok", r.field("status", str) == "ok")

        # ── OpenAPI / Swagger ───────────────────────────────────
        print("\n--- OpenAPI & Swagger ---")
        r = http_get(f"{base}/openapi.json")
        check("openapi.json endpoint", r, 200)
        if r.status == 200:
            spec = r.expect(200)
            check_val("openapi version", field(spec, "openapi", str), "3.1.0")
            check_true("has paths", len(obj(spec, "paths")) > 0)
            check_val("has info title", field(spec, "info.title", str), "Bookstore API")

        r = http_get(f"{base}/docs")
        check("swagger UI page", r, 200)
        if r.status == 200:
            check_true("swagger UI has HTML", "swagger-ui" in r.body.lower())

        # ── API Root ────────────────────────────────────────────
        print("\n--- API Root ---")
        r = http_get(f"{base}/api/v1/")
        check("api root endpoint", r, 200)
        if r.status == 200:
            data = r.expect(200)
            endpoints = [field(data, name, str) for name in data]
            check_true("api root lists books", "/api/v1/books" in endpoints)

        # ── Books: List ─────────────────────────────────────────
        print("\n--- Books: List ---")
        r = http_get(f"{base}/api/v1/books/")
        check("list books", r, 200)
        if r.status == 200:
            data = r.expect(200)
            # Should be paginated
            check_true("has books in results", len(objs(data, "results")) > 0)
            check_true("count > 10 (multiple pages)", field(data, "count", int) > 10)
            check_true(
                "page 1 has a next link", nullable(data, "next", str) is not None
            )

        # ── Books: Pagination ───────────────────────────────────
        print("\n--- Books: Pagination ---")
        r = http_get(f"{base}/api/v1/books/?page=2")
        check("page 2", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_true("page 2 has results", len(objs(data, "results")) > 0)
            check_true(
                "page 2 has previous link", nullable(data, "previous", str) is not None
            )

        r = http_get(f"{base}/api/v1/books/?page=1&page_size=5")
        check("custom page size", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_val("page_size=5 returns 5", len(objs(data, "results")), 5)

        # ── Books: Filtering ────────────────────────────────────
        print("\n--- Books: Filtering ---")
        r = http_get(f"{base}/api/v1/books/?published=true")
        check("filter published=true", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            check_true("published filter returned books", len(results) > 0)
            check_true(
                "all published",
                all(field(b, "published", bool) for b in results),
            )

        r = http_get(f"{base}/api/v1/books/?featured=true")
        check("filter featured=true", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            check_true("featured filter returned books", len(results) > 0)
            check_true("all featured", all(field(b, "featured", bool) for b in results))

        r = http_get(f"{base}/api/v1/books/?published=false")
        check("filter unpublished", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            check_true("unpublished filter returned books", len(results) > 0)
            check_true(
                "none published",
                not any(field(b, "published", bool) for b in results),
            )

        # ── Books: Search ───────────────────────────────────────
        print("\n--- Books: Search ---")
        r = http_get(f"{base}/api/v1/books/?search=python")
        check("search 'python'", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            check_true("search returned results", len(results) > 0)
            check_true(
                "search relevant",
                any("python" in field(b, "title", str).lower() for b in results),
            )

        r = http_get(f"{base}/api/v1/books/?search=kubernetes")
        check("search 'kubernetes'", r, 200)
        if r.status == 200:
            check_true(
                "kubernetes search found results",
                len(objs(r.expect(200), "results")) > 0,
            )

        # ── Books: Ordering ─────────────────────────────────────
        print("\n--- Books: Ordering ---")
        r = http_get(f"{base}/api/v1/books/?ordering=title")
        check("ordering by title asc", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            check_true("title ordering returned a page", len(results) > 1)
            titles = [field(b, "title", str) for b in results]
            check_true("title ascending order", titles == sorted(titles))

        r = http_get(f"{base}/api/v1/books/?ordering=-pages")
        check("ordering by pages desc", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            check_true("pages ordering returned a page", len(results) > 1)
            pages = [field(b, "pages", int) for b in results]
            check_true("pages descending order", pages == sorted(pages, reverse=True))

        # ── Books: Retrieve ─────────────────────────────────────
        print("\n--- Books: Retrieve ---")
        r = http_get(f"{base}/api/v1/books/1")
        check("retrieve book 1", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_true("has title", field(data, "title", str) != "")
            check_true("author_name not empty", field(data, "author_name", str) != "")
            check_true(
                "category_name not empty", field(data, "category_name", str) != ""
            )
            # Book 1 is published in the seed, and every published book has
            # at least one review.
            check_true(
                "has review_count (computed)", field(data, "review_count", int) > 0
            )
            check_true(
                "has avg_rating (computed)", field(data, "avg_rating", float) > 0
            )

        r = http_get(f"{base}/api/v1/books/99999")
        check("retrieve nonexistent book → 404", r, 404)

        # ── Books: ETag Caching ─────────────────────────────────
        print("\n--- Books: ETag Caching ---")
        r = http_get(f"{base}/api/v1/books/1")
        etag = r.headers.get("etag", "")
        check_true("response has ETag header", len(etag) > 0)
        check_true("has Cache-Control header", "cache-control" in r.headers)

        if etag:
            r2 = http_get(f"{base}/api/v1/books/1", headers={"If-None-Match": etag})
            check("conditional GET returns 304", r2, 304)

        # Unique suffix for this test run to avoid conflicts on re-runs
        ts = str(int(time.time()) % 100000)

        # ── Auth: Login ─────────────────────────────────────────
        print("\n--- Authentication ---")
        s = Session(base)

        # Unauthenticated create should fail
        r = s.post(
            "/api/v1/books/",
            body={
                "title": "Test Book",
                "isbn": f"978-0-TEST-{ts}",
                "author_id": 1,
                "category_id": 1,
            },
        )
        check("unauthenticated create → 403", r, 403)

        # Login
        r = s.post(
            "/auth/login", body={"username": "admin", "password": ADMIN_PASSWORD}
        )
        check("admin login", r, 200)

        # ── Books: Create (authenticated) ───────────────────────
        print("\n--- Books: CRUD (authenticated) ---")
        test_isbn = f"978-0-E2E-{ts}"
        r = s.post(
            "/api/v1/books/",
            body={
                "title": "E2E Test Book",
                "isbn": test_isbn,
                "description": "Created by E2E test suite",
                "price": "29.99",
                "pages": 200,
                "author_id": 1,
                "category_id": 1,
            },
        )
        check("create book", r, 201)
        created_id = None
        if r.status == 201:
            created_id = r.field("id", int)
            check_true("created book has id", created_id > 0)

        # Update
        if created_id:
            r = s.put(
                f"/api/v1/books/{created_id}",
                body={
                    "title": "E2E Test Book (Updated)",
                    "isbn": test_isbn,
                    "description": "Updated by E2E test",
                    "price": "39.99",
                    "pages": 250,
                    "author_id": 1,
                    "category_id": 1,
                },
            )
            check("update book (PUT)", r, 200)
            if r.status == 200:
                check_val(
                    "updated title", r.field("title", str), "E2E Test Book (Updated)"
                )

        # Partial update
        if created_id:
            r = s.patch(f"/api/v1/books/{created_id}", body={"pages": 300})
            check("partial update (PATCH)", r, 200)
            if r.status == 200:
                check_val("patched pages", r.field("pages", int), 300)
            # An update names its references as a create does: an author that
            # does not exist is the 400 naming it (the foreign key's 500 before).
            r = s.patch(f"/api/v1/books/{created_id}", body={"author_id": 999999})
            check("an update to a missing author → 400", r, 400)
            check_true(
                "…naming author_id",
                r.status == 400 and "author_id" in obj(r.object(), "errors"),
            )

        # ── Custom Actions ──────────────────────────────────────
        print("\n--- Custom Actions ---")
        if created_id:
            r = s.post(f"/api/v1/books/{created_id}/publish")
            check("publish action", r, 200)
            if r.status == 200:
                check_true("book now published", r.field("published", bool) is True)

            # Publish again should fail
            r = s.post(f"/api/v1/books/{created_id}/publish")
            check("publish already-published → 400", r, 400)

            r = s.post(f"/api/v1/books/{created_id}/feature")
            check("feature action (toggle on)", r, 200)
            if r.status == 200:
                check_true("book now featured", r.field("featured", bool) is True)

            r = s.post(f"/api/v1/books/{created_id}/feature")
            check("feature action (toggle off)", r, 200)
            if r.status == 200:
                check_true("book unfeatured", r.field("featured", bool) is False)

        # Featured list
        r = http_get(f"{base}/api/v1/books/featured")
        check("list featured books", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            check_true("featured has results", len(results) > 0)
            check_true(
                "featured books are featured",
                all(field(b, "featured", bool) for b in results),
            )

        # Stats
        r = http_get(f"{base}/api/v1/books/stats")
        check("books stats", r, 200)
        if r.status == 200:
            data = r.expect(200)
            total_books = field(data, "total_books", int)
            check_true("stats has total_books", total_books > 10)
            check_true(
                "stats has published",
                0 < field(data, "published", int) <= total_books,
            )
            check_true("stats has avg_pages", field(data, "avg_pages", float) > 0)

        # ── StampedeProtection cached-stats ─────────────────────
        print("\n--- Cached Stats (StampedeProtection) ---")
        r = http_get(f"{base}/api/v1/books/cached-stats")
        check("cached-stats first call", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_true(
                "cached-stats has total_books", field(data, "total_books", int) > 0
            )
            check_val("first call is miss", field(data, "_cache", str), "miss")
            check_true("has compute_ms", field(data, "_compute_ms", float) >= 0)

        r = http_get(f"{base}/api/v1/books/cached-stats")
        check("cached-stats second call", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_val("second call is hit", field(data, "_cache", str), "hit")
            check_true("hit has total_books", field(data, "total_books", int) > 0)

        # ── TwoTierCache two-tier-stats ─────────────────────────
        print("\n--- Two-Tier Stats ---")
        r = http_get(f"{base}/api/v1/books/two-tier-stats")
        check("two-tier first call", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_true("two-tier has total_books", field(data, "total_books", int) > 0)
            check_val("two-tier first is miss", field(data, "_cache", str), "miss")
            check_true("two-tier has tier_stats", len(obj(data, "_tier_stats")) > 0)

        r = http_get(f"{base}/api/v1/books/two-tier-stats")
        check("two-tier second call", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_val("two-tier second is hit", field(data, "_cache", str), "hit")
            check_true(
                "tier stats l1_hits > 0", field(data, "_tier_stats.l1_hits", int) > 0
            )

        # ── DataLoader enriched endpoint ────────────────────────
        print("\n--- DataLoader Enriched ---")
        r = http_get(f"{base}/api/v1/books/enriched")
        check("enriched list", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            check_true("enriched has results", len(results) > 0)
            # Every row carries a non-empty author and category name (on a
            # non-empty page, so all() cannot pass vacuously).
            all_enriched = len(results) > 0 and all(
                field(row, "author_name", str) != ""
                and field(row, "category_name", str) != ""
                for row in results
            )
            check_true("all results enriched", all_enriched)

        # ── Delete ──────────────────────────────────────────────
        if created_id:
            r = s.delete(f"/api/v1/books/{created_id}")
            check("delete book", r, 204)

            r = http_get(f"{base}/api/v1/books/{created_id}")
            check("deleted book → 404", r, 404)

        # ── Authors ─────────────────────────────────────────────
        print("\n--- Authors ---")
        r = http_get(f"{base}/api/v1/authors/")
        check("list authors", r, 200)
        if r.status == 200:
            check_true("has authors", len(objs(r.expect(200), "results")) > 0)

        r = http_get(f"{base}/api/v1/authors/1")
        check("retrieve author", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_true("author has name", field(data, "name", str) != "")
            check_true("author has bio", field(data, "bio", str) != "")

        # Author search
        r = http_get(f"{base}/api/v1/authors/?search=Martin")
        check("search authors", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            check_true(
                "found Martin", any("Martin" in field(a, "name", str) for a in results)
            )

        # ── Nested Router: Author's Books ───────────────────────
        print("\n--- Nested Router: Author's Books ---")
        r = http_get(f"{base}/api/v1/authors/1/books/")
        check("list books by author 1", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            check_true("nested has results", len(results) > 0)
            check_true(
                "all books by author 1",
                all(field(b, "author_id", int) == 1 for b in results),
            )

        # ── Categories ──────────────────────────────────────────
        print("\n--- Categories ---")
        r = http_get(f"{base}/api/v1/categories/")
        check("list categories", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            check_true("has categories", len(results) > 0)
            if results:
                check_true("category has name", field(results[0], "name", str) != "")
                check_true("category has slug", field(results[0], "slug", str) != "")

        r = http_get(f"{base}/api/v1/categories/1")
        check("retrieve category", r, 200)

        # ── Reviews: Cursor Pagination ──────────────────────────
        print("\n--- Reviews: Cursor Pagination ---")
        r = http_get(f"{base}/api/v1/reviews/")
        check("list reviews (cursor paginated)", r, 200)
        if r.status == 200:
            data = r.expect(200)
            results = objs(data, "results")
            check_true("reviews returned", len(results) > 0)
            if results:
                check_true(
                    "review has rating", 1 <= field(results[0], "rating", int) <= 5
                )
                check_true(
                    "review has comment", field(results[0], "comment", str) != ""
                )

            # Follow cursor to next page: the seed writes more reviews than
            # one page holds, so a first page without a next cursor fails.
            next_url = nullable(data, "next", str)
            check_true("has next cursor", next_url is not None)
            if next_url is not None:
                # next_url is relative, append to base
                if next_url.startswith("http"):
                    r2 = http_get(next_url)
                else:
                    r2 = http_get(f"{base}{next_url}")
                check("cursor pagination page 2", r2, 200)
                if r2.status == 200:
                    data2 = r2.expect(200)
                    check_true("page 2 has results", len(objs(data2, "results")) > 0)
                    check_true(
                        "page 2 has previous",
                        nullable(data2, "previous", str) is not None,
                    )

        # Reviews: Filter by book_id
        r = http_get(f"{base}/api/v1/reviews/?book_id=1")
        check("filter reviews by book_id", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            # Book 1 is published in the seed, and every published book has
            # at least one review.
            check_true("book 1 has reviews", len(results) > 0)
            check_true(
                "filtered by book_id=1",
                all(field(rv, "book_id", int) == 1 for rv in results),
            )

        # Reviews: Filter by rating
        r = http_get(f"{base}/api/v1/reviews/?rating=5")
        check("filter reviews by rating=5", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            # The seed's review ratings come from a fixed-seed generator that
            # draws 5-star reviews.
            check_true("seed has 5-star reviews", len(results) > 0)
            check_true(
                "all rating 5", all(field(rv, "rating", int) == 5 for rv in results)
            )

        # Reviews: Create (authenticated)
        r = s.post(
            "/api/v1/reviews/",
            body={
                "book_id": 1,
                "rating": 5,
                "comment": "Great book for testing!",
            },
        )
        check("create review (authenticated)", r, 201)
        if r.status == 201:
            review = r.expect(201)
            check_true("review has id", field(review, "id", int) > 0)
            check_val("review rating", field(review, "rating", int), 5)

        # Reviews: Validation
        r = s.post(
            "/api/v1/reviews/",
            body={
                "book_id": 99999,
                "rating": 5,
                "comment": "Book doesn't exist",
            },
        )
        check("create review invalid book → 400", r, 400)

        r = s.post(
            "/api/v1/reviews/",
            body={
                "book_id": 1,
                "rating": 10,
                "comment": "Invalid rating",
            },
        )
        check("create review invalid rating → 400", r, 400)

        # ── Admin (API Key) ─────────────────────────────────────
        print("\n--- Admin (API Key) ---")
        r = http_get(f"{base}/api/admin/stats")
        check("admin stats without key → 401", r, 401)

        # A key is minted by the signed-in staff account, through the API, and
        # acts as that account; nothing is configured beside it.
        r = Session(base).post("/api/admin/keys", body={"name": "anon"})
        check("mint a key without a session → 401", r, 401)
        r = s.post("/api/admin/keys", body={"name": "e2e stats"})
        check("staff mints an API key", r, 201)
        minted = r.expect(201)
        key = field(minted, "key", str)
        minted_id = field(minted, "id", str)
        check_true("minted key carries the display prefix", key.startswith("sk_book_"))

        r = http_get(f"{base}/api/admin/stats", headers={"X-API-Key": key})
        check("admin stats with API key", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_true("admin stats has books", field(data, "books", int) > 0)
            check_true("admin stats has authors", field(data, "authors", int) > 0)
            check_true("admin stats has reviews", field(data, "reviews", int) > 0)

        r = http_get(
            f"{base}/api/admin/stats", headers={"X-API-Key": "sk_book_forged-key"}
        )
        check("admin stats with a forged key → 401", r, 401)

        r = s.delete(f"/api/admin/keys/{minted_id}")
        check("staff revokes the key", r, 204)
        r = http_get(f"{base}/api/admin/stats", headers={"X-API-Key": key})
        check("admin stats with the revoked key → 401", r, 401)

        # ── Unauthenticated Action Attempts ────────────────────
        # ViewSet's IsAuthenticatedOrReadOnly rejects POST with 403 before
        # @guard_action runs — tests that the overall auth stack works.
        print("\n--- Unauth Actions ---")
        if created_id:
            unauth = Session(base)
            r = unauth.post(f"/api/v1/books/{created_id}/publish")
            check("unauth publish → 403", r, 403)
            r = unauth.post(f"/api/v1/books/{created_id}/feature")
            check("unauth feature → 403", r, 403)

        # ── Bulk Operations ─────────────────────────────────────
        print("\n--- Bulk Operations ---")
        # Bulk create 3 books
        bulk_body = json.dumps(
            [
                {
                    "title": f"Bulk Book {i}",
                    "isbn": f"978-0-BULK-{ts}-{i}",
                    "description": f"Bulk created book {i}",
                    "author_id": 1,
                    "category_id": 1,
                }
                for i in range(3)
            ]
        )
        r = s.post("/api/v1/books/bulk", body=bulk_body)
        check("bulk create 3 books", r, 201)
        bulk_ids = []
        if r.status == 201:
            bulk_ids = [field(b, "id", int) for b in objs(r.expect_list(201))]
            check_true("3 books created", len(bulk_ids) == 3)

        # Unauthenticated bulk create → 403
        unauth2 = Session(base)
        r = unauth2.post(
            "/api/v1/books/bulk",
            body=json.dumps(
                [
                    {
                        "title": "Sneaky",
                        "isbn": "978-0-SNEAK-0",
                        "author_id": 1,
                        "category_id": 1,
                    }
                ]
            ),
        )
        check("unauth bulk create → 403", r, 403)

        # ── Validation Errors ───────────────────────────────────
        print("\n--- Validation ---")
        r = s.post(
            "/api/v1/books/",
            body={
                "title": "Missing Required Fields"
                # Missing isbn, author_id, category_id
            },
        )
        check("create book missing fields → 400", r, 400)

        r = s.post(
            "/api/v1/books/",
            body={
                "title": "Bad Author",
                "isbn": "978-0-BAD-AUTH-0",
                "author_id": 99999,
                "category_id": 1,
            },
        )
        check("create book invalid author → 400", r, 400)

        # ── Auth Flows ──────────────────────────────────────────
        print("\n--- Auth Flows ---")
        # Register new user
        s2 = Session(base)
        test_user = f"e2e_tester_{ts}"
        r = s2.post(
            "/auth/register",
            body={
                "username": test_user,
                "password": "test1234",
            },
        )
        check("register user", r, 201)

        # Login with new user
        r = s2.post(
            "/auth/login",
            body={
                "username": test_user,
                "password": "test1234",
            },
        )
        check("login new user", r, 200)

        # A new account is a reader: books are the staff's to write (it was
        # any signed-in account's, rewrite and delete included).
        r = s2.post(
            "/api/v1/books/",
            body={
                "title": "User Test Book",
                "isbn": f"978-0-USER-{ts}",
                "description": "Book by new user",
                "author_id": 1,
                "category_id": 1,
            },
        )
        check("a reader's book write is refused", r, 403)
        if created_id:
            r = s2.patch(f"/api/v1/books/{created_id}", body={"title": "rewritten"})
            check("…and so is a reader's rewrite of a book", r, 403)

        # A reader writes a review — as themselves, whatever a body claims —
        # and only they change it; the rating's bound holds on update too.
        r = s2.post(
            "/api/v1/reviews/",
            body={"book_id": 1, "rating": 4, "comment": "mine"},
        )
        check("a reader writes a review", r, 201)
        mine = field(r.expect(201), "id", int) if r.status == 201 else 0
        check_val(
            "…recorded under their own name",
            field(r.expect(201), "reviewer_name", str) if r.status == 201 else "",
            test_user,
        )
        r = s2.patch(f"/api/v1/reviews/{mine}", body={"rating": 99})
        check("a rating past 5 is refused on update", r, 400)
        r = s2.patch(f"/api/v1/reviews/{mine}", body={"rating": 2})
        check("its writer updates the review", r, 200)
        r = s.patch(f"/api/v1/reviews/{mine}", body={"rating": 1})
        check("another account cannot change it", r, 403)

        # Logout
        r = s2.post("/auth/logout")
        check("logout", r, 200)

        # Non-staff user cannot publish or feature books
        if created_id:
            r = s2.post(f"/api/v1/books/{created_id}/publish")
            check("non-staff publish → 403", r, 403)
            r = s2.post(f"/api/v1/books/{created_id}/feature")
            check("non-staff feature → 403", r, 403)

        # After logout, create should fail
        r = s2.post(
            "/api/v1/books/",
            body={
                "title": "After Logout",
                "isbn": "978-0-POST-LOGOUT",
                "author_id": 1,
                "category_id": 1,
            },
        )
        check("create after logout → 403", r, 403)

        # Duplicate registration
        s3 = Session(base)
        r = s3.post(
            "/auth/register",
            body={
                "username": "admin",
                "password": "duplicate123",
            },
        )
        check("duplicate registration → 409", r, 409)

        # The configured password policy is the only password rule: a short
        # password is refused by it, naming the field, and no account exists.
        r = s3.post(
            "/auth/register",
            body={"username": f"short_pw_{ts}", "password": "x7"},
        )
        check("policy-refused password → 400", r, 400)
        check_true(
            "the refusal names the password field",
            r.status == 400 and "password" in obj(r.object(), "errors"),
        )
        r = s3.post(
            "/auth/login",
            body={"username": f"short_pw_{ts}", "password": "x7"},
        )
        check("no account was created for it", r, 401)

        # Bad login
        r = s3.post(
            "/auth/login",
            body={
                "username": "admin",
                "password": "wrongpassword",
            },
        )
        check("bad login → 401", r, 401)

        # ── OpenAPI Spec ────────────────────────────────────────
        print("\n--- OpenAPI ---")
        r = http_get(f"{base}/openapi.json")
        check("openapi.json loads", r, 200)
        if r.status == 200:
            spec = r.expect(200)
            check_true("Has openapi version", field(spec, "openapi", str) != "")
            paths = obj(spec, "paths")
            check_true("Has paths", len(paths) > 0)
            check_true("Has /api/v1/books", "/api/v1/books" in paths)
            check_true("Has /api/v1/authors", "/api/v1/authors" in paths)
            check_true("Has /api/v1/reviews", "/api/v1/reviews" in paths)

        r = http_get(f"{base}/docs")
        check("Swagger UI loads", r, 200)
        check_true(
            "Swagger has HTML", "swagger" in r.body.lower() or "<html" in r.body.lower()
        )

        # ── Performance Dashboard ──────────────────────────────
        print("\n--- Performance Dashboard ---")

        # HTML dashboard
        r = http_get(f"{base}/debug/performance")
        check("perf dashboard HTML", r, 200)
        if r.status == 200:
            check_true("dashboard has Total Requests", "Total Requests" in r.body)
            check_true("dashboard has Total Queries", "Total Queries" in r.body)

        # JSON stats
        r = http_get(f"{base}/debug/performance/json")
        check("perf stats JSON", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_true("total_requests > 0", field(data, "total_requests", int) > 0)
            check_true(
                "stats has avg_queries",
                field(data, "avg_queries_per_request", float) >= 0,
            )

        # X-Query-Count header on regular endpoints — must show NON-ZERO queries
        # (validates that PerformanceMiddleware.record_query is wired into the
        # database layer; without this, X-Query-Count would always be 0)
        r = http_get(f"{base}/api/v1/books/")
        hdrs = {k.lower(): v for k, v in r.headers.items()}
        check_true("X-Query-Count header present", "x-query-count" in hdrs)
        qc = int(hdrs.get("x-query-count", "0"))
        check_true(f"X-Query-Count > 0 (got {qc})", qc > 0)
        check_true("X-Query-Time header present", "x-query-time" in hdrs)

        # Detail endpoint uses select_related + aggregate — should have >= 1 query
        r = http_get(f"{base}/api/v1/books/1")
        hdrs = {k.lower(): v for k, v in r.headers.items()}
        detail_qc = int(hdrs.get("x-query-count", "0"))
        check_true(f"Detail tracks queries (got {detail_qc})", detail_qc >= 1)

        # After several requests, dashboard should show non-zero query count
        r = http_get(f"{base}/debug/performance/json")
        check("perf stats JSON after traffic", r, 200)
        if r.status == 200:
            tq = r.field("total_queries", int)
            check_true(f"dashboard total_queries > 0 (got {tq})", tq > 0)

        # Flamegraph endpoint
        r = http_get(f"{base}/debug/performance/flamegraph")
        check("flamegraph endpoint", r, 200)

        # Profiles endpoint
        r = http_get(f"{base}/debug/performance/profiles")
        check("profiles JSON", r, 200)
        if r.status == 200:
            data = r.expect(200)
            profiles = objs(data, "profiles")
            total_stored = field(data, "total_stored", int)
            check_true("profiles has list", len(profiles) <= total_stored)
            check_true("profiles has total_stored", total_stored >= 0)

        # ── HyperAdmin ─────────────────────────────────────────
        print("\n--- HyperAdmin ---")

        # Admin login page
        r = http_get(f"{base}/admin/login/")
        check("admin login page", r, 200)
        check_true("admin login has form", "username" in r.body)

        # Admin dashboard (requires auth — should redirect to login)
        r = http_get(f"{base}/admin/")
        check_true(
            "admin dashboard requires auth",
            r.status in (302, 303) or "login" in r.body.lower(),
        )

        # Admin list pages (unauthenticated — redirect to login)
        r = http_get(f"{base}/admin/book/")
        check_true(
            "admin book list requires auth",
            r.status in (302, 303) or "login" in r.body.lower(),
        )

    # ── Summary ─────────────────────────────────────────────
    print("\n" + "=" * 60)
    print(f"Results: {PASS} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for err in ERRORS:
            print(f"  {err}")
    print("=" * 60)

    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
