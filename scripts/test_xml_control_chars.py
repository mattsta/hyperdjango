"""XML 1.0 character-range enforcement in the feed and sitemap emitters.

XML 1.0's Char production admits \\t, \\n, \\r and then nothing below \\x20.
There is no escape for the others — `&#x0;` is itself invalid — so a single
such character reaching an emitter does not corrupt its own element, it makes
the ENTIRE document unparseable. One stray byte in one item's title takes the
whole feed or sitemap offline for every conforming reader.

Every value the emitters interpolate is proven here to survive a round trip
through xml.etree.ElementTree, in element content AND in attributes:
  - RSS:  <title>, <link>, <description>, <category>, <guid>, <enclosure url=>
  - Atom: <title>, <link href=>, <summary>, <id>, <category term=>
  - Sitemap: <loc>, <changefreq>

\\t, \\n and \\r are legal XML and must SURVIVE — dropping them would mangle
legitimate multi-line descriptions.

Usage:
    uv run hyper-test xml_control_chars
"""

# hyper-test: unit

import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from xml.etree import ElementTree

from hyperdjango.request import Request
from hyperdjango.sitemaps import Sitemap, _render_sitemap_xml, xml_escape
from hyperdjango.syndication import Feed, _render_atom, _render_rss, _xml_escape
from hyperdjango.xmltext import strip_xml_illegal_chars, xml_text

passed = 0
failed = 0
errors: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  PASS: {name}")
    else:
        failed += 1
        errors.append(name)
        msg = f"  FAIL: {name}"
        if detail:
            msg += f" -- {detail}"
        print(msg)


# Every character XML 1.0 forbids, by class: NUL, the rest of the low C0 block,
# the two vertical-space controls that look like whitespace but are not legal,
# and the upper C0 block including ESC.
ILLEGAL = ["\x00", "\x01", "\x08", "\x0b", "\x0c", "\x0e", "\x1b", "\x1f"]

# The three control characters XML 1.0 DOES allow. These must survive.
LEGAL_CONTROLS = ["\t", "\n", "\r"]


# ---------------------------------------------------------------------------
# The helper itself
# ---------------------------------------------------------------------------


def test_xml_text_helper() -> None:
    print("\n--- xml_text ---")
    for char in ILLEGAL:
        out = xml_text(f"a{char}b")
        check(f"xml_text strips {char!r}", out == "ab", f"got {out!r}")
    for char in LEGAL_CONTROLS:
        out = xml_text(f"a{char}b")
        check(f"xml_text keeps {char!r}", out == f"a{char}b", f"got {out!r}")

    check("xml_text escapes &", xml_text("a&b") == "a&amp;b")
    check("xml_text escapes <", xml_text("a<b") == "a&lt;b")
    check("xml_text escapes >", xml_text("a>b") == "a&gt;b")
    check('xml_text escapes "', xml_text('a"b') == "a&quot;b")
    check("xml_text escapes '", xml_text("a'b") == "a&apos;b")
    # Ampersand must be escaped before the entities that introduce one, or the
    # output double-escapes into &amp;lt;.
    check("xml_text does not double-escape", xml_text("<") == "&lt;")
    check("xml_text on empty string", xml_text("") == "")
    check(
        "strip_xml_illegal_chars leaves markup alone",
        strip_xml_illegal_chars("a<b&c") == "a<b&c",
    )

    # Both module-level escapers now route through the same helper.
    for char in ILLEGAL:
        check(
            f"syndication._xml_escape strips {char!r}",
            _xml_escape(f"x{char}y") == "xy",
        )
        check(
            f"sitemaps.xml_escape strips {char!r}",
            xml_escape(f"x{char}y") == "xy",
        )


# ---------------------------------------------------------------------------
# Feeds
# ---------------------------------------------------------------------------


@dataclass
class _Item:
    title: str
    url: str
    summary: str
    category: str
    enclosure_url: str


@dataclass
class _HostileFeed(Feed):
    """A feed whose every value carries the same control character."""

    language: str = "en"
    feed_type: str = "rss"
    poison: str = ""

    def _p(self, base: str) -> str:
        return f"{base}{self.poison}"

    def title(self) -> str:
        return self._p("Feed Title")

    def link(self) -> str:
        return self._p("https://example.com/")

    def description(self) -> str:
        return self._p("Feed description")

    def feed_url(self) -> str:
        return self._p("https://example.com/feed/")

    def items(self) -> list[_Item]:
        return [
            _Item(
                title=self._p("Item Title"),
                url=self._p("https://example.com/item"),
                summary=self._p("Item summary"),
                category=self._p("news"),
                enclosure_url=self._p("https://example.com/audio.mp3"),
            )
        ]

    def item_title(self, item: object) -> str:
        assert isinstance(item, _Item)
        return item.title

    def item_description(self, item: object) -> str:
        assert isinstance(item, _Item)
        return item.summary

    def item_link(self, item: object) -> str:
        assert isinstance(item, _Item)
        return item.url

    def item_pubdate(self, item: object) -> datetime | None:
        return datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)

    def item_author_name(self, item: object) -> str | None:
        return self._p("Author Name")

    def item_categories(self, item: object) -> list[str] | None:
        assert isinstance(item, _Item)
        return [item.category]

    def item_enclosure_url(self, item: object) -> str | None:
        assert isinstance(item, _Item)
        return item.enclosure_url

    def item_enclosure_length(self, item: object) -> int | None:
        return 12345

    def item_enclosure_mime_type(self, item: object) -> str | None:
        return self._p("audio/mpeg")

    def item_guid(self, item: object) -> str | None:
        assert isinstance(item, _Item)
        return item.url


def _request() -> Request:
    return Request(method="GET", path="/feed/", headers={})


def test_feeds_parse_with_control_chars() -> None:
    print("\n--- feeds survive every illegal control character ---")
    for char in ILLEGAL:
        feed = _HostileFeed(poison=char)
        for label, render in (("rss", _render_rss), ("atom", _render_atom)):
            body = render(feed, _request())
            try:
                root = ElementTree.fromstring(body.decode("utf-8"))
            except ElementTree.ParseError as e:
                check(f"{label} parses with {char!r}", False, str(e))
                continue
            check(f"{label} parses with {char!r}", root is not None)
            check(
                f"{label} body carries no {char!r}",
                char not in body.decode("utf-8"),
            )


def test_feeds_keep_legal_controls() -> None:
    print("\n--- feeds keep the control characters XML allows ---")
    for char in LEGAL_CONTROLS:
        feed = _HostileFeed(poison=char)
        body = _render_rss(feed, _request()).decode("utf-8")
        try:
            ElementTree.fromstring(body)
        except ElementTree.ParseError as e:
            check(f"rss parses with legal {char!r}", False, str(e))
            continue
        check(f"rss parses with legal {char!r}", True)
        # \r is normalized to \n by the XML line-ending rules on the way back
        # out, so assert on the serialized body rather than the parsed text.
        check(f"rss body preserves legal {char!r}", char in body)


def test_feed_content_is_intact() -> None:
    print("\n--- feed content is otherwise unchanged ---")
    body = _render_rss(_HostileFeed(poison="\x00"), _request()).decode("utf-8")
    root = ElementTree.fromstring(body)
    channel = root.find("channel")
    assert channel is not None
    check("title survives stripping", channel.findtext("title") == "Feed Title")
    item = channel.find("item")
    assert item is not None
    check("item title survives", item.findtext("title") == "Item Title")
    check("item category survives", item.findtext("category") == "news")
    enclosure = item.find("enclosure")
    assert enclosure is not None
    check(
        "enclosure url attribute survives",
        enclosure.get("url") == "https://example.com/audio.mp3",
    )

    atom = _render_atom(_HostileFeed(poison="\x00"), _request()).decode("utf-8")
    atom_root = ElementTree.fromstring(atom)
    ns = "{http://www.w3.org/2005/Atom}"
    entry = atom_root.find(f"{ns}entry")
    assert entry is not None
    category = entry.find(f"{ns}category")
    assert category is not None
    check("atom category term attribute survives", category.get("term") == "news")
    link = entry.find(f"{ns}link")
    assert link is not None
    check(
        "atom link href attribute survives",
        link.get("href") == "https://example.com/item",
    )


# ---------------------------------------------------------------------------
# Sitemaps
# ---------------------------------------------------------------------------


class _HostileSitemap(Sitemap):
    changefreq = "daily"
    priority = 0.8
    poison = ""

    def items(self) -> list[str]:
        return [f"/articles/one{self.poison}", f"/articles/two{self.poison}"]

    def location(self, item: object) -> str:
        assert isinstance(item, str)
        return item


def test_sitemaps_parse_with_control_chars() -> None:
    print("\n--- sitemaps survive every illegal control character ---")
    for char in ILLEGAL:
        sitemap = _HostileSitemap()
        sitemap.poison = char
        body = _render_sitemap_xml(sitemap, 1, f"example.com{char}").decode("utf-8")
        try:
            root = ElementTree.fromstring(body)
        except ElementTree.ParseError as e:
            check(f"sitemap parses with {char!r}", False, str(e))
            continue
        check(f"sitemap parses with {char!r}", root is not None)
        check(f"sitemap body carries no {char!r}", char not in body)
        ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        locs = [u.findtext(f"{ns}loc") for u in root.findall(f"{ns}url")]
        check(
            f"sitemap loc survives stripping of {char!r}",
            locs
            == [
                "https://example.com/articles/one",
                "https://example.com/articles/two",
            ],
            f"got {locs!r}",
        )


def main() -> int:
    print("=" * 60)
    print("XML 1.0 control-character enforcement")
    print("=" * 60)
    test_xml_text_helper()
    test_feeds_parse_with_control_chars()
    test_feeds_keep_legal_controls()
    test_feed_content_is_intact()
    test_sitemaps_parse_with_control_chars()

    total = passed + failed
    print("\n" + "=" * 60)
    print(f"RESULTS: {passed}/{total} passed, {failed} failed")
    if errors:
        print(f"FAILED: {', '.join(errors)}")
    print("=" * 60)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
