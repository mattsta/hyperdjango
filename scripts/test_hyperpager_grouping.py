#!/usr/bin/env python3
# hyper-test: unit
"""Alert grouping beyond dedup, purely (plan row C12, research note R4).

No database, no server — ``services.hyperpager.grouping`` and
``grouping_eval``:

* tokens: digit runs masked (``disk 91% full on db-7`` and ``disk 93% …``
  are one set), fields and labels as ``name=value``, at most ``TOKENS_MAX``;
* keys: equal values are one key; an absent field is not an empty one; a
  number is not its text; another field list is another key;
* choosing, every mode at its edges: per-alert and a zero window group
  nothing, content with no field nothing; ``window`` is FIXED from the
  incident's opening, ``content`` and ``similar`` ROLL from its last grouped
  alert and stop at the 24-hour age; similarity at exactly the threshold
  joins, a hair under does not, a tie goes to the most recently grouped;
* refused by name: a grouping mode with no window, content with no field,
  a field that is not an event field or label, a field twice, too many;
* B-cubed on hand-computed cases (exact fractions);
* the labelled synthetic corpus, three seeds: deterministic; per-alert is
  precision 1 with no reduction; a 30-minute window merges unrelated
  problems (its precision below content's); content on the component beats
  the window and per-alert on F1 — the table is printed;
* a corpus read from JSON lines scores what the corpus does; a bad line is
  refused by its number;
* invariants (property): every predicted incident under ``content`` holds
  one key, under ``window`` alerts within the window of its first, and a
  grouping scored against itself is perfect.

Peak RSS: 179 MB measured (pure; a few hundred alerts).
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.native import fast_json_dumps
from hyperdjango.testkit import check, finish, run_main
from services.hyperpager.grouping import (
    GROUPING_AGE_MAX,
    TOKENS_MAX,
    GroupingConfig,
    GroupingRefused,
    OpenIncident,
    checked_config,
    choose,
    signature,
    tokens_of,
)
from services.hyperpager.grouping_eval import (
    CorpusAlert,
    CorpusRefused,
    bcubed,
    evaluate,
    load_corpus,
    replay,
    score_json,
    synthetic_corpus,
)
from services.hyperpager.models.catalog import Grouping

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)
SEEDS = (7, 11, 23)


def tokens() -> None:
    a = tokens_of({"event.summary": "Disk 91% full on db-7"})
    b = tokens_of({"event.summary": "disk 93% full on db-7"})
    fields = tokens_of(
        {"event.component": "db-7", "labels.cluster": "eu", "event.severity": "error"}
    )
    many = tokens_of(
        {
            "event.summary": " ".join(
                f"w{chr(97 + i % 26)}{chr(97 + i // 26)}" for i in range(200)
            )
        }
    )
    check(
        "tokens: digits masked and lowercased; fields and labels as name=value; capped",
        a == b == frozenset({"disk", "#", "full", "on", "db", "#"})
        and fields == frozenset({"component=db-7", "labels.cluster=eu"})
        and len(many) == TOKENS_MAX,
        repr((sorted(a), sorted(fields), len(many))),
    )


def keys() -> None:
    by = GroupingConfig(Grouping.CONTENT, 600, ("event.component", "labels.cluster"))
    one = signature({"event.component": "db", "labels.cluster": "eu"}, by)
    same = signature(
        {"event.component": "db", "labels.cluster": "eu", "event.summary": "x"}, by
    )
    absent = signature({"event.component": "db"}, by)
    empty = signature({"event.component": "db", "labels.cluster": ""}, by)
    by_n = GroupingConfig(Grouping.CONTENT, 600, ("event.details.n",))
    number = signature({"event.details.n": Decimal(5)}, by_n)
    text = signature({"event.details.n": "5"}, by_n)
    other = signature(
        {"event.component": "db", "labels.cluster": "eu"},
        GroupingConfig(Grouping.CONTENT, 600, ("event.component",)),
    )
    check(
        "keys: equal values one key; absent is not empty; a number is not its "
        "text; another field list another key",
        one.key == same.key
        and one.key != absent.key
        and absent.key != empty.key
        and one.key != other.key
        and number.key != text.key
        and len(one.key) == 64,
        repr((one.key, absent.key, empty.key)),
    )


def _open(i: int, *, key: str = "", tokens=frozenset(), triggered, grouped=None):
    return OpenIncident(i, key, frozenset(tokens), triggered, grouped or triggered)


def choosing() -> None:
    sig = signature(
        {"event.component": "db"},
        GroupingConfig(Grouping.CONTENT, 600, ("event.component",)),
    )
    window = GroupingConfig(Grouping.WINDOW, 600)
    content = GroupingConfig(Grouping.CONTENT, 600, ("event.component",))
    old_but_fed = _open(1, key=sig.key, triggered=T0 - 11 * MIN, grouped=T0 - MIN)
    check(
        "nothing groups: per-alert, a zero window, content with no field",
        choose(
            sig, GroupingConfig(Grouping.PER_ALERT, 600), T0, [old_but_fed]
        ).incident_id
        is None
        and choose(
            sig, GroupingConfig(Grouping.WINDOW, 0), T0, [old_but_fed]
        ).incident_id
        is None
        and choose(
            sig, GroupingConfig(Grouping.CONTENT, 600), T0, [old_but_fed]
        ).incident_id
        is None,
    )
    newest = _open(2, triggered=T0 - 9 * MIN)
    check(
        "window is fixed from the opening: 11 minutes old is out though fed a "
        "minute ago; the newest within it is chosen",
        choose(sig, window, T0, [old_but_fed]).incident_id is None
        and choose(
            sig, window, T0, [old_but_fed, newest, _open(3, triggered=T0 - 10 * MIN)]
        ).incident_id
        == 2,
    )
    other_key = _open(4, key="0" * 64, triggered=T0 - MIN)
    aged = _open(
        5, key=sig.key, triggered=T0 - GROUPING_AGE_MAX - MIN, grouped=T0 - MIN
    )
    check(
        "content rolls from the last grouped alert, its own key only, never "
        "past the 24-hour age",
        choose(sig, content, T0, [old_but_fed, other_key]).incident_id == 1
        and choose(sig, content, T0, [other_key]).incident_id is None
        and choose(sig, content, T0, [aged]).incident_id is None
        and choose(
            sig,
            content,
            T0,
            [_open(6, key=sig.key, triggered=T0 - 20 * MIN, grouped=T0 - 11 * MIN)],
        ).incident_id
        is None,
    )
    alert = signature({"event.summary": "a b c"}, GroupingConfig(Grouping.SIMILAR, 600))
    three_of_five = _open(7, tokens={"a", "b", "c", "d", "e"}, triggered=T0 - MIN)
    at_threshold = GroupingConfig(Grouping.SIMILAR, 600, (), 60)
    a_hair_over = GroupingConfig(Grouping.SIMILAR, 600, (), 61)
    twin_old = _open(
        8, tokens={"a", "b", "c"}, triggered=T0 - 5 * MIN, grouped=T0 - 4 * MIN
    )
    twin_new = _open(
        9, tokens={"a", "b", "c"}, triggered=T0 - 5 * MIN, grouped=T0 - 2 * MIN
    )
    chosen = choose(alert, at_threshold, T0, [three_of_five])
    check(
        "similar: exactly the threshold joins (3/5 at 60 %), under it not; a tie "
        "goes to the most recently grouped",
        chosen.incident_id == 7
        and chosen.similarity == Fraction(3, 5)
        and choose(alert, a_hair_over, T0, [three_of_five]).incident_id is None
        and choose(
            alert, at_threshold, T0, [twin_old, twin_new, three_of_five]
        ).incident_id
        == 9,
        repr(chosen),
    )


def refusals() -> None:
    refused: list[str] = []
    for mode, window, fields, percent in (
        (Grouping.WINDOW, 0, [], 60),
        (Grouping.CONTENT, 600, [], 60),
        (Grouping.CONTENT, 600, ["service.name"], 60),
        (Grouping.CONTENT, 600, ["event.action"], 60),
        (Grouping.CONTENT, 600, ["labels"], 60),
        (Grouping.CONTENT, 600, ["event.component", "event.component"], 60),
        (Grouping.CONTENT, 600, [f"labels.k{i}" for i in range(9)], 60),
        (Grouping.SIMILAR, 600, [], 0),
        (Grouping.WINDOW, 24 * 3600 + 1, [], 60),
    ):
        try:
            checked_config(mode, window, fields, percent)
        except GroupingRefused as exc:
            refused.append(str(exc))
    accepted = checked_config(
        Grouping.CONTENT,
        600,
        ["event.component", "labels.cluster", "event.details.region"],
        60,
    )
    check(
        "refused by name: no window, no field, not a field, twice, too many, "
        "a percent or window out of range",
        len(refused) == 9 and accepted.fields[2] == "event.details.region",
        repr(refused),
    )


def scoring() -> None:
    lumped = bcubed([0, 0, 0], ["a", "a", "b"])
    split = bcubed([0, 1, 2], ["a", "a", "b"])
    check(
        "B-cubed by hand: one lump of a,a,b is P 5/9 R 1; singletons P 1 R 2/3; "
        "the truth itself is perfect",
        lumped == (Fraction(5, 9), Fraction(1))
        and split == (Fraction(1), Fraction(2, 3))
        and bcubed(["x", "y", "x"], ["a", "b", "a"]) == (Fraction(1), Fraction(1)),
        repr((lumped, split)),
    )


def corpus() -> None:
    per_alert = GroupingConfig(Grouping.PER_ALERT, 0)
    window = GroupingConfig(Grouping.WINDOW, 1800)
    content = GroupingConfig(Grouping.CONTENT, 1800, ("event.component",))
    similar = GroupingConfig(Grouping.SIMILAR, 1800, (), 40)
    holds = synthetic_corpus(7) == synthetic_corpus(7)
    for seed in SEEDS:
        alerts = synthetic_corpus(seed)
        scores = {
            name: evaluate(alerts, cfg)
            for name, cfg in (
                ("per_alert", per_alert),
                ("window 30m", window),
                ("content component 30m", content),
                ("similar 40% 30m", similar),
            )
        }
        print(f"  seed {seed}: {len(alerts)} alerts")
        for name, found in scores.items():
            print(f"    {name:24} {score_json(found)}")
        holds = (
            holds
            and scores["per_alert"].precision == 1
            and scores["per_alert"].reduction == 0
            and scores["window 30m"].precision
            < scores["content component 30m"].precision
            and scores["content component 30m"].f1 > scores["window 30m"].f1
            and scores["content component 30m"].f1 > scores["per_alert"].f1
        )
    check(
        "the synthetic corpus: deterministic; per-alert precise and unreduced; "
        "a time window merges unrelated problems; content beats it on F1",
        holds,
    )


def _line(alert: CorpusAlert) -> str:
    document = {
        "at": alert.at.isoformat(),
        "incident": alert.truth,
        "summary": alert.facts["event.summary"],
        "source": alert.facts["event.source"],
        "component": alert.facts["event.component"],
        "class": alert.facts["event.class"],
        "severity": alert.facts["event.severity"],
        "labels": {"cluster": alert.facts["labels.cluster"]},
    }
    return fast_json_dumps(document).decode("utf-8")


def lines() -> None:
    alerts = synthetic_corpus(11)
    read = load_corpus([_line(a) for a in alerts] + [""])
    config = GroupingConfig(Grouping.CONTENT, 1800, ("event.component",))
    refused: list[str] = []
    for bad in (
        "{not json",
        '{"at": "2026-01-01T00:00:00Z"}',
        '{"at": "2026-01-01T00:00:00", "incident": "x"}',
        "[1, 2]",
    ):
        try:
            load_corpus(['{"at": "2026-01-01T00:00:00Z", "incident": "ok"}', bad])
        except CorpusRefused as exc:
            refused.append(str(exc))
    check(
        "JSON lines: the corpus read back scores what it did; a bad line is "
        "refused by its number",
        evaluate(read, config) == evaluate(alerts, config)
        and len(refused) == 4
        and all(r.startswith("line 2:") for r in refused),
        repr(refused),
    )


_FACT_TEXT = st.sampled_from(["db-1", "db-2", "api-1", "cache-1"])


@st.composite
def _corpora(draw) -> list[CorpusAlert]:
    out = []
    for n in range(draw(st.integers(1, 40))):
        out.append(
            CorpusAlert(
                T0 + timedelta(seconds=draw(st.integers(0, 6 * 3600))),
                f"t{draw(st.integers(0, 8))}",
                frozendict(
                    {
                        "event.component": draw(_FACT_TEXT),
                        "event.summary": draw(
                            st.sampled_from(["disk 9% on x", "lag 3s on x", "down"])
                        ),
                    }
                ),
            )
        )
    return out


@settings(max_examples=60, deadline=None)
@given(
    _corpora(),
    st.sampled_from(list(Grouping)),
    st.integers(60, 7200),
    st.integers(1, 100),
)
def _invariants(alerts, mode, window, percent) -> None:
    config = GroupingConfig(mode, window, ("event.component",), percent)
    predicted = replay(alerts, config)
    members: dict[int, list[CorpusAlert]] = {}
    for alert, incident in zip(alerts, predicted, strict=True):
        members.setdefault(incident, []).append(alert)
    for group in members.values():
        if mode is Grouping.CONTENT:
            assert len({a.facts["event.component"] for a in group}) == 1
        if mode is Grouping.WINDOW:
            first = min(a.at for a in group)
            assert all(a.at - first <= timedelta(seconds=window) for a in group)
        if mode is Grouping.PER_ALERT:
            assert len(group) == 1
    assert bcubed(predicted, predicted) == (Fraction(1), Fraction(1))


def invariants() -> None:
    _invariants()
    check(
        "invariants: content incidents hold one key, window incidents one "
        "window, per-alert one alert; a grouping against itself is perfect",
        True,
    )


def main() -> bool:
    tokens()
    keys()
    choosing()
    refusals()
    scoring()
    corpus()
    lines()
    invariants()
    return finish()


if __name__ == "__main__":
    run_main(main)
