"""semantic_search against a provider it can reach: the seed, and every failure.

What was wrong:

1. The seed cleared EVERY article when the table held fewer than its target
   (``Article.objects.delete()`` on a short count) and wrote the whole set
   again — deleting what anyone had written and paying to re-embed a thousand
   texts. The seed-idempotency gate compared row counts only, and the delete
   and re-insert keep the count.
2. The embeddings client was a raw ``httpx`` client beside the platform's
   outbound one: a refused connection, a timeout or a body that was not JSON
   escaped as a 500 instead of the promised 502; the answer was never checked,
   so a provider returning the wrong vector length failed later at the INSERT,
   and a short answer paired texts with the wrong vectors (``zip``).

What the fix is: the seed writes only the seed articles missing by natural key
(title and body under its author), never deleting one; embeddings go through
``hyperdjango.outbound.request`` under a settings-named ``TargetPolicy``, the
answer is validated (one row per text, each index once, each vector
``EMBEDDINGS_VECTOR_DIM`` floats), and every failure is a 502 naming its kind.

What this proves, with a fake OpenAI-compatible provider on loopback (and a
small vector dimension, so it is quick):

* a first seed writes every seed article; a second writes none and moves no
  id; after half the seed articles are deleted and one of the author's own is
  added, a seed writes back exactly the missing half and keeps the author's;
* ``POST /api/embed`` answers 200 with one vector of the configured length;
  a provider answering 500, a non-JSON body, the wrong vector length, the
  wrong number of rows, a closed connection or no answer within the deadline
  is each a 502 with the unified body — never a 500.

Peak RSS: about 320 MB.

# hyper-test: e2e
"""

import asyncio
import os
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from e2e_helper import (
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    Session,
    service_app,
    service_seed,
)

from hyperdjango.database import Database
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import arr, obj
from hyperdjango.testkit.reads import field as read_field

PORT = TEST_PORTS["semantic_search_embeddings"]
PROVIDER_PORT = TEST_PORTS["semantic_search_provider"]
DIM = 8
#: The seed's whole set: 30 curated articles and 970 generated ones.
SEED_TOTAL = 1000
FORM = "application/x-www-form-urlencoded"


@dataclass(slots=True)
class _Provider:
    """What the fake provider answers next, and how many calls it took."""

    mode: str = "ok"
    calls: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


_PROVIDER = _Provider()


def _vector(text: str) -> list[float]:
    """A deterministic vector for ``text`` (its bytes folded into DIM floats)."""
    data = text.encode("utf-8")
    return [((sum(data[i::DIM]) % 97) + 1) / 97.0 for i in range(DIM)]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        request = fast_json_loads(self.rfile.read(length).decode("utf-8"))
        texts = request["input"]
        with _PROVIDER.lock:
            _PROVIDER.calls += 1
            mode = _PROVIDER.mode
        if mode == "close":
            self.connection.close()
            return
        if mode == "hang":
            threading.Event().wait(5)
            return
        status, body = 200, b""
        rows = [
            {"object": "embedding", "index": i, "embedding": _vector(t)}
            for i, t in enumerate(texts)
        ]
        if mode == "ok":
            body = fast_json_dumps({"object": "list", "data": rows})
        elif mode == "status":
            status, body = 500, b'{"error": "provider is down"}'
        elif mode == "not_json":
            body = b"<html>gateway error</html>"
        elif mode == "short_vector":
            rows[0]["embedding"] = rows[0]["embedding"][:-1]
            body = fast_json_dumps({"data": rows})
        elif mode == "extra_row":
            rows.append({"index": len(rows), "embedding": _vector("extra")})
            body = fast_json_dumps({"data": rows})
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _set_mode(mode: str) -> None:
    with _PROVIDER.lock:
        _PROVIDER.mode = mode


async def _seed_state() -> tuple[int, int]:
    """(seed articles, largest article id)."""
    db = Database(isolated_database_url())
    await db.connect()
    try:
        count = await db.query_val(
            "SELECT count(*) FROM vs_articles a JOIN hyper_users u "
            "ON u.id = a.author_id WHERE u.username = 'demo'"
        )
        top = await db.query_val("SELECT coalesce(max(id), 0) FROM vs_articles")
    finally:
        await db.disconnect()
    return int(count), int(top)


async def _drop_half_and_add_one() -> int:
    """Delete every other seed article and write one of demo's own: the shape
    of a database a short seed, or an author, left. Returns the own one's id."""
    db = Database(isolated_database_url())
    await db.connect()
    try:
        await db.execute("DELETE FROM vs_articles WHERE id % 2 = 0")
        demo = await db.query_val("SELECT id FROM hyper_users WHERE username = 'demo'")
        vector = "[" + ",".join(["0.5"] * DIM) + "]"
        own = await db.query_val(
            "INSERT INTO vs_articles (title, body, category, author_id, embedding, "
            "created_at, updated_at) VALUES ('My own note', 'kept', 'general', $1, "
            "$2::vector, now(), now()) RETURNING id",
            demo,
            vector,
        )
        return int(own)
    finally:
        await db.disconnect()


async def _exists(article_id: int) -> bool:
    db = Database(isolated_database_url())
    await db.connect()
    try:
        return bool(
            await db.query_val(
                "SELECT count(*) FROM vs_articles WHERE id = $1", article_id
            )
        )
    finally:
        await db.disconnect()


def test_seed_is_idempotent_by_natural_key() -> None:
    print("\n── the seed writes only what is missing ──")
    app, seed = service_app("semantic_search"), service_seed("semantic_search")
    hyper_setup(app, seed=seed, drop=True)
    count, top = asyncio.run(_seed_state())
    check("a first seed writes every seed article", count == SEED_TOTAL, str(count))
    calls = _PROVIDER.calls

    hyper_setup(app, seed=seed, drop=False)
    again, again_top = asyncio.run(_seed_state())
    check(
        "a second seed writes nothing and moves no id",
        (again, again_top) == (count, top),
        f"{again} rows, largest id {again_top} (was {count}, {top})",
    )
    check("…and embeds nothing", _PROVIDER.calls == calls, str(_PROVIDER.calls - calls))

    own = asyncio.run(_drop_half_and_add_one())
    halved, _ = asyncio.run(_seed_state())
    hyper_setup(app, seed=seed, drop=False)
    restored, _ = asyncio.run(_seed_state())
    check(
        "a seed after half were deleted writes back exactly the missing ones",
        restored == SEED_TOTAL + 1,
        f"{halved} -> {restored}",
    )
    check("…and keeps the author's own article", asyncio.run(_exists(own)))


def _login(base: str) -> Session:
    session = Session(base)
    session.get("/login")
    session.post("/login", f"username=demo&password={SEED_PASSWORD}", FORM)
    return session


def test_embed_failures_are_502(base: str) -> None:
    print("\n── /api/embed: one vector, or a 502 naming the failure ──")
    s = _login(base)
    _set_mode("ok")
    r = s.post("/api/embed", body={"text": "machine learning"})
    check(
        "a good answer is one vector of the configured length",
        r.status == 200 and len(arr(r.expect(200), "vector")) == DIM,
        r.body[:200],
    )
    for mode, what in (
        ("status", "a provider answering 500"),
        ("not_json", "a body that is not JSON"),
        ("short_vector", "a vector of the wrong length"),
        ("extra_row", "more rows than texts"),
        ("close", "a closed connection"),
        ("hang", "no answer within the deadline"),
    ):
        _set_mode(mode)
        r = s.post("/api/embed", body={"text": "machine learning"})
        detail = read_field(obj(r.expect(502)), "detail", str)
        check(f"{what} is a 502 naming the provider", "embeddings provider" in detail)
    _set_mode("ok")


def main() -> bool:
    os.environ.update(
        {
            "DATABASE_URL": isolated_database_url(),
            "HYPER_EMBEDDINGS_API_KEY": "test-key",
            "HYPER_EMBEDDINGS_API_URL": f"http://127.0.0.1:{PROVIDER_PORT}/v1",
            "HYPER_EMBEDDINGS_VECTOR_DIM": str(DIM),
            "HYPER_EMBEDDINGS_ALLOW_HTTP": "1",
            "HYPER_EMBEDDINGS_ALLOWED_PRIVATE_NETWORKS": "127.0.0.1/32",
            "HYPER_EMBEDDINGS_TIMEOUT_MS": "1000",
        }
    )
    provider = ThreadingHTTPServer(("127.0.0.1", PROVIDER_PORT), _Handler)
    provider.daemon_threads = True
    thread = threading.Thread(target=provider.serve_forever, daemon=True)
    thread.start()
    try:
        test_seed_is_idempotent_by_natural_key()
        with AppRunner(
            service_app("semantic_search"),
            host="127.0.0.1",
            port=PORT,
            readiness_path="/health",
        ) as runner:
            test_embed_failures_are_502(runner.url())
    finally:
        provider.shutdown()
        provider.server_close()
    return finish()


if __name__ == "__main__":
    run_main(main)
