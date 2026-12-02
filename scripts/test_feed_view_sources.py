# hyper-test: unit
"""``feed_view`` renders a feed built for the request, not only a feed class.

What was wrong. ``syndication.feed_view(request, feed_class)`` built the feed
with ``feed_class()``: no argument, no request, no data read beforehand. A feed
whose title or items depend on the request — a per-forum or per-user feed, or
posts an async handler has just read — could not be expressed, so hypernews
hand-wrote its RSS: ``str(datetime)`` as ``pubDate`` (not RFC 822, which RSS 2.0
requires and feed readers parse), ``html.escape`` instead of the XML text rule
(which also drops XML-1.0-illegal control characters that make a whole feed
unparseable), no guid, no conditional GET.

What this proves. ``feed_view`` accepts a built ``Feed`` instance and a factory
``(request) -> Feed`` as well as a class; the factory is handed the request it
serves; each renders with RFC 822 dates, XML-escaped text with control
characters dropped, and an ETag that answers a matching ``If-None-Match`` with
304; a class that is not a ``Feed`` and a factory that returns something else
are refused by name.
"""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from hyperdjango.request import Request
from hyperdjango.syndication import Feed, feed_view
from hyperdjango.testkit import check, finish, run_main

RFC822 = re.compile(
    r"[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} [+-]\d{4}"
)


@dataclass
class Entry:
    title: str
    at: datetime


@dataclass
class EntryFeed(Feed):
    heading: str = ""
    entries: list[Entry] = field(default_factory=list)

    def title(self) -> str:
        return self.heading

    def link(self) -> str:
        return "/"

    def items(self) -> list[Entry]:
        return self.entries

    def item_title(self, item: Entry) -> str:
        return item.title

    def item_link(self, item: Entry) -> str:
        return f"/e/{item.title}"

    def item_pubdate(self, item: Entry) -> datetime | None:
        return item.at


def request(path: str, headers: dict[str, str] | None = None) -> Request:
    return Request(method="GET", path=path, headers=headers or {})


def body(response) -> str:
    return response.body.decode("utf-8")


def main() -> int:
    when = datetime(2026, 3, 15, 14, 30, tzinfo=UTC)
    hostile = EntryFeed(
        heading="Tom & <Jerry>\x01",
        entries=[Entry(title="a<b>&c\x0b", at=when)],
    )

    built = feed_view(request("/feed"), hostile)
    text = body(built)
    check("a built Feed instance renders", built.status == 200, str(built.status))
    dates = re.findall(r"<pubDate>([^<]*)</pubDate>", text)
    check(
        "its pubDate is RFC 822",
        dates == ["Sun, 15 Mar 2026 14:30:00 +0000"]
        and all(RFC822.fullmatch(d) for d in dates),
        str(dates),
    )
    check(
        "its text is XML-escaped with control characters dropped",
        "<title>Tom &amp; &lt;Jerry&gt;</title>" in text
        and "<title>a&lt;b&gt;&amp;c</title>" in text
        and "\x01" not in text
        and "\x0b" not in text,
        text,
    )

    seen: list[str] = []

    def per_path(req: Request) -> Feed:
        seen.append(req.path)
        return EntryFeed(heading=f"feed of {req.path}", entries=[])

    made = feed_view(request("/f/python/feed"), per_path)
    check(
        "a factory is handed the request and its feed rendered",
        seen == ["/f/python/feed"]
        and "<title>feed of /f/python/feed</title>" in body(made),
        f"{seen} {body(made)[:200]!r}",
    )

    etag = built.headers["ETag"]
    again = feed_view(request("/feed", {"if-none-match": etag}), hostile)
    check(
        "a built feed answers a matching If-None-Match with 304",
        again.status == 304 and again.body == b"",
        str(again.status),
    )

    class NotAFeed:
        pass

    try:
        feed_view(request("/feed"), NotAFeed)
        refused = ""
    except TypeError as exc:
        refused = str(exc)
    check("a class that is not a Feed is refused by name", "NotAFeed" in refused)

    try:
        feed_view(request("/feed"), lambda req: "not a feed")
        refused = ""
    except TypeError as exc:
        refused = str(exc)
    check(
        "a factory that returns something else is refused by name",
        "str" in refused,
        refused,
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
