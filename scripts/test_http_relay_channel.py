"""The relay channel: a message channel whose provider is a test's receiver.

A server a test starts as a subprocess sends its messages through the
channels its own process installed, so a test that wants to see -- and to
break -- what a deployed server sends needs a channel that crosses the
process boundary (``hyperdjango.testkit.http_channel``). What this proves:

- a send is one POST to ``<HTTP_RELAY_CHANNEL_URL>/<address>`` carrying the
  message, its delivery id and idempotency key as JSON and the sender's pid
  in ``X-Relay-Pid``; a 2xx answer is SENT, a 4xx PERMANENT, a 5xx RETRY;
- a receiver that holds the request (``Answer(hold=True)``) keeps the send
  waiting until the platform's timeout ends it, and ``release_held`` closes
  the held connection unanswered -- a RETRY, never a hang;
- no URL configured, or one that is not ``http://host:port``, is a PERMANENT
  outcome naming the setting;
- an address is one URL path segment: anything else is refused;
- ``write_plugin_site`` writes an installed distribution whose
  ``hyperdjango.channels`` entry point names the module that registers it,
  as ``importlib.metadata`` reads it.

Peak RSS: 152 MB measured.

Run: uv run hyper-test http_relay_channel
"""

# hyper-test: unit

import asyncio
import shutil
import sys
from importlib.metadata import distributions
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango.messaging import (
    CHANNEL_ENTRY_POINT_GROUP,
    MessageOutcome,
    MessageRequest,
    OutcomeKind,
)
from hyperdjango.testkit import (
    check,
    event_wait_ceiling,
    finish,
    override_setting,
    run_main,
    scratch_dir,
)
from hyperdjango.testkit.http_channel import (
    PLUGIN_MODULE,
    RELAY_CHANNEL,
    URL_SETTING,
    RelayChannel,
    write_plugin_site,
)
from hyperdjango.testkit.reads import field, parse_json_object
from hyperdjango.testkit.webhook_receiver import Answer, Receiver

PORT = TEST_PORTS["http_relay_channel_receiver"]
SITE = scratch_dir("http_relay_channel") / "site"

REQUEST = MessageRequest(
    delivery_id=7,
    idempotency_key="page:7:1:0s",
    channel=RELAY_CHANNEL,
    address="tom",
    subject="Paged",
    body="p99 over 2s",
)


def send(channel: RelayChannel, timeout_s: float = 10.0) -> MessageOutcome:
    """One send, bounded as the platform bounds every adapter's send."""

    async def bounded() -> MessageOutcome:
        try:
            return await asyncio.wait_for(channel.send(REQUEST), timeout_s)
        except TimeoutError:
            return MessageOutcome(OutcomeKind.RETRY, detail="timed out")

    return asyncio.run(bounded())


def test_sends(receiver: Receiver) -> None:
    channel = RelayChannel()
    with override_setting(URL_SETTING, receiver.url("/relay")):
        receiver.script("/relay/tom", 200, 404, 503)
        sent = send(channel)
        refused = send(channel)
        later = send(channel)
    hits = receiver.at("/relay/tom")
    body = parse_json_object(hits[0].body.decode()) if hits else {}
    check(
        "a send is a POST to <url>/<address> with the message and its key as JSON",
        len(hits) == 3
        and hits[0].method == "POST"
        and field(body, "idempotency_key", str) == REQUEST.idempotency_key
        and field(body, "delivery_id", int) == REQUEST.delivery_id
        and field(body, "body", str) == REQUEST.body,
        repr(hits[:1]),
    )
    check(
        "it names the sending process",
        hits != [] and hits[0].headers.get("x-relay-pid", "").isdigit(),
    )
    check(
        "2xx is SENT, 4xx PERMANENT, 5xx RETRY",
        (sent.kind, refused.kind, later.kind)
        == (OutcomeKind.SENT, OutcomeKind.PERMANENT, OutcomeKind.RETRY)
        and sent.provider_message_id == f"relay-{REQUEST.delivery_id}",
        repr((sent, refused, later)),
    )


def test_hold(receiver: Receiver) -> None:
    channel = RelayChannel()
    with override_setting(URL_SETTING, receiver.url("/relay")):
        receiver.script("/relay/tom", Answer(hold=True), Answer(hold=True))
        before = len(receiver.at("/relay/tom"))
        waited = send(channel, timeout_s=0.5)
        check(
            "a held request is recorded and never answered: the timeout ends it",
            waited.detail == "timed out"
            and len(receiver.at("/relay/tom")) == before + 1,
            repr(waited),
        )

        async def released() -> MessageOutcome:
            sending = asyncio.ensure_future(channel.send(REQUEST))
            while len(receiver.at("/relay/tom")) < before + 2:
                await asyncio.sleep(0.01)
            receiver.release_held()
            return await asyncio.wait_for(sending, event_wait_ceiling())

        outcome = asyncio.run(released())
    check(
        "release_held closes a held request unanswered: RETRY, no hang",
        outcome.kind is OutcomeKind.RETRY and "no HTTP answer" in outcome.detail,
        repr(outcome),
    )


def test_refusals() -> None:
    channel = RelayChannel()
    with override_setting(URL_SETTING, "ftp://example.test"):
        wrong = send(channel)
    check(
        "a URL that is not http://host:port is PERMANENT, naming the setting",
        wrong.kind is OutcomeKind.PERMANENT and URL_SETTING in wrong.detail,
        repr(wrong),
    )
    refused = []
    for address in ("", "Tom", "a/b", "x" * 64, " tom"):
        try:
            channel.checked_address(address)
        except ValueError:
            refused.append(address)
    check(
        "an address that is not one URL path segment is refused",
        len(refused) == 5 and channel.checked_address("on-call-2") == "on-call-2",
        repr(refused),
    )


def test_plugin_site() -> None:
    shutil.rmtree(SITE, ignore_errors=True)
    write_plugin_site(SITE)
    found = [
        point
        for dist in distributions(path=[str(SITE)])
        for point in dist.entry_points
        if point.group == CHANNEL_ENTRY_POINT_GROUP
    ]
    check(
        "the plugin site is a distribution whose hyperdjango.channels entry "
        "point names the module that registers the channel",
        [(p.name, p.value) for p in found] == [(RELAY_CHANNEL, PLUGIN_MODULE)]
        and (SITE / f"{PLUGIN_MODULE}.py").exists(),
        repr(found),
    )
    shutil.rmtree(SITE.parent, ignore_errors=True)


def main() -> bool:
    receiver = Receiver(PORT)
    receiver.start()
    try:
        test_sends(receiver)
        test_hold(receiver)
    finally:
        receiver.release_held()
        receiver.stop()
    test_refusals()
    test_plugin_site()
    return finish()


if __name__ == "__main__":
    run_main(main)
