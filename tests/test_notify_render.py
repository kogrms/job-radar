"""Message rendering, the Telegram client and the "certainly not delivered" whitelist (spec PR 9; no
network). Expected values are written out here, never imported from the code under test (review 2026-12-07:
an oracle built from `LINK_CHARS` let a shrunken set pass)."""

import asyncio
import logging
import traceback
import unicodedata
from datetime import UTC, datetime

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from job_radar.notify import render as render_module
from job_radar.notify import sender as sender_module
from job_radar.notify.render import (
    WORD_JOINER,
    Card,
    defang,
    reference,
    render_summary,
    render_vacancy,
    safe_link,
)
from job_radar.notify.sender import Outcome, classify
from job_radar.notify.telegram import (
    TelegramAPIError,
    TelegramBadResponse,
    TelegramClient,
    TelegramNotSent,
    TelegramTransportError,
)
from tests.notify_fakes import TOKEN, FakeTelegram

LINKABLE = [
    "see https://evil.example/x now",
    "bare domain evil.example and www.evil.example",
    "mail jobs@evil.example",
    "ping @someone",
    "type /start or /cmd@bot",
    "price $USD $X",
    "tag #hiring",
    "call +1 555 0100 or +44 20 7946 0958",
    "tg://resolve?domain=x",
]


def card(**kwargs: str) -> Card:
    fields = {
        "title": "Engineer",
        "company": "Acme",
        "location": "Belgrade",
        "url": "https://jobs.example/1",
        **kwargs,
    }
    return Card(source="ashby", first_seen_at=datetime(2026, 12, 1, tzinfo=UTC), **fields)


# What Telegram builds links, mentions, commands, hashtags, cashtags and phone numbers from.
ENTITY_CHARS = frozenset(".@/:#$+")


def inert(text: str) -> bool:
    """Every character Telegram builds an entity from is followed by a word joiner; nothing is hidden."""
    for i, ch in enumerate(text):
        if ch in ENTITY_CHARS and (i + 1 >= len(text) or text[i + 1] != WORD_JOINER):
            return False
        if ch != WORD_JOINER and unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp"):
            return False
    return True


@pytest.mark.parametrize("value", LINKABLE)
def test_untrusted_fields_are_inert(value: str) -> None:
    text = render_vacancy(card(title=value, company=value, location=value), 1)
    head = text.split("\n")[:3]
    assert all(inert(line) for line in head)
    assert [line.replace(WORD_JOINER, "") for line in head] == [value] * 3  # still readable


@given(
    st.text(
        alphabet=st.characters(codec="utf-8") | st.sampled_from(list(".@/:#$+\n\u202e\u200b")), max_size=400
    )
)
def test_defang_fuzz(value: str) -> None:
    out = defang(value, 300)
    assert inert(out)
    assert "\n" not in out
    assert len(out.replace(WORD_JOINER, "")) <= 300


@pytest.mark.parametrize("ch", sorted(ENTITY_CHARS))
def test_each_entity_character_gets_a_word_joiner(ch: str) -> None:
    assert defang(f"a{ch}b", 10) == f"a{ch}{WORD_JOINER}b"


def test_fullwidth_forms_are_normalized_then_defanged() -> None:
    assert defang("\uff20someone \uff0fstart evil\uff0eexample", 100) == (
        f"@{WORD_JOINER}someone /{WORD_JOINER}start evil.{WORD_JOINER}example"
    )


def test_whitespace_collapses_to_one_line() -> None:
    assert defang("a \n\t\u2028 b\r\nc", 20) == "a b c"


def test_private_use_and_unassigned_characters_are_dropped() -> None:
    assert defang("a\ue000b\u0378c", 10) == "abc"


@pytest.mark.parametrize(("field", "limit"), [("title", 200), ("company", 120), ("location", 300)])
def test_untrusted_fields_are_cut_to_fixed_lengths(field: str, limit: int) -> None:
    lines = render_vacancy(card(**{field: "y" * 1000}), 1).split("\n")
    line = lines[("title", "company", "location").index(field)]
    assert line == "y" * limit


def test_control_and_bidi_characters_are_dropped() -> None:
    assert defang("a\u202eb\u200bc\x00d\ne", 100) == "abcd e"


def test_only_an_https_url_is_shown_after_its_real_host() -> None:
    url = "https://jobs.example:8443/job/1?ref=x#apply"
    assert safe_link(url) == ("jobs.example", url)
    assert f"jobs.{WORD_JOINER}example: {url}" in render_vacancy(card(url=url), 1)
    for bad in (
        "http://jobs.example/1",
        "javascript:alert(1)",
        "https://",
        "https://a b.example/",
        "ftp://x/y",
        "https://good.com@evil.com/x",  # userinfo: the classic fake host
        "https://evil.com\\@good.com/x",  # urlsplit says good.com, a browser goes to evil.com
        "https://evil.com\\good.com/x",
        "https://jobs.example/\u200bx",
        "https://jobs.example/" + "x" * 2000,
    ):
        assert safe_link(bad) is None
        assert "(no link)" in render_vacancy(card(url=bad), 1)


def test_the_text_is_cut_at_3800_before_the_reference() -> None:
    # The field limits keep a vacancy under ~2700 characters; the cut is the last guard (Telegram: 4096).
    assert render_module._finish("x" * 5000, 36) == "x" * 3800 + "\nref 10"


def test_the_reference_survives_the_cut() -> None:
    long = "x" * 5000
    text = render_vacancy(card(title=long, company=long, location=long), 123456)
    assert text.endswith("\nref 2n9c")
    assert len(text) <= 3800 + len("\nref 2n9c")
    assert reference(0) == "0" and reference(35) == "z" and reference(36) == "10"


def test_the_summary_names_the_causes_and_the_commands() -> None:
    text = render_summary({"llm_failed": 2, "held_pending": 0, "absent": 1, "rules_failed": 0}, 5)
    assert text.startswith("Daily summary: 3 vacancies")
    assert "eligibility_llm failed: 2" in text and "pending" not in text
    assert text.endswith("\nref 5")


@pytest.mark.parametrize(
    ("cause", "shown"),
    [
        ("fit_failed", "fit failed: 3"),
        ("extract_failed", "extract failed (fit has no input): 3"),
        ("fit_held", "no fit an hour after the eligibility decision (budget cap, profile re-run?): 3"),
        ("no_fit_step", "no fit step: the profile is missing or empty, nothing is sent: 3"),
    ],
)
def test_the_summary_names_each_fit_gate_cause(cause: str, shown: str) -> None:
    """Spec PR 18b: the gate's causes, with retry hints for every step and the profile hint when it is
    missing."""
    text = render_summary({"llm_failed": 0, cause: 3}, 5)
    assert text.startswith("Daily summary: 3 vacancies are waiting for a decision.")
    assert f"- {shown}" in text
    for step in ("eligibility_rules", "eligibility_llm", "extract", "fit"):
        assert f"job-radar steps retry-failed --step {step}" in text
    assert ("Mount PROFILE_FILE" in text) == (cause == "no_fit_step")


# -- the client ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "error"),
    [
        ("connect_error", TelegramNotSent),
        ("pool_timeout", TelegramNotSent),
        ("read_timeout_after_delivery", TelegramTransportError),
        ("raise", TelegramTransportError),
        ("broken_body", TelegramBadResponse),
        (("status", 429, "Too Many Requests", 3), TelegramAPIError),
    ],
)
def test_client_errors_carry_no_url(action: object, error: type[Exception]) -> None:
    async def run() -> None:
        client = FakeTelegram(script=[action]).client()
        try:
            with pytest.raises(error) as caught:
                await client.send_message(1, "hi")
        finally:
            await client.close()
        assert TOKEN not in str(caught.value) and "telegram.test" not in str(caught.value)
        # `from None`: no cause, context suppressed, so a printed traceback never shows the httpx request.
        exc = caught.value
        assert exc.__cause__ is None and (exc.__context__ is None or exc.__suppress_context__)
        printed = "".join(traceback.format_exception(caught.value))
        assert TOKEN not in printed and "telegram.test" not in printed
        if isinstance(caught.value, TelegramAPIError):
            assert (caught.value.status, caught.value.retry_after) == (429, 3)

    asyncio.run(run())


def test_client_sends_plain_text_without_previews() -> None:
    async def run() -> None:
        tg = FakeTelegram()
        client = tg.client()
        try:
            message = await client.send_message(7, "hello")
        finally:
            await client.close()
        assert message["message_id"] == 1001
        assert tg.calls == [{"chat_id": 7, "text": "hello", "link_preview_options": {"is_disabled": True}}]
        assert tg.urls == [f"https://telegram.test/bot{TOKEN}/sendMessage"]

    asyncio.run(run())


def test_a_real_connect_timeout_is_not_sent() -> None:
    async def run() -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("timed out", request=request)

        client = TelegramClient(
            TOKEN, base_url="https://telegram.test", transport=httpx.MockTransport(refuse)
        )
        try:
            with pytest.raises(TelegramNotSent):
                await client.call("getMe", {})
        finally:
            await client.close()

    asyncio.run(run())


def test_httpx_request_logging_is_held_at_warning() -> None:
    """httpx logs every request URL (the token in it) at INFO."""
    for name in ("httpx", "httpcore"):
        assert logging.getLogger(name).level >= logging.WARNING


# -- the whitelist of "certainly not delivered" --------------------------------------------------------------
# Widening it is the most dangerous one-line change this code can get: a request that may have been delivered
# would be sent again. Every transport error class httpx has is listed here with its expected verdict.

UNKNOWN_TRANSPORT = [
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.ReadError,
    httpx.WriteError,
    httpx.CloseError,
    httpx.RemoteProtocolError,
    httpx.LocalProtocolError,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
    httpx.NetworkError,
    httpx.TimeoutException,
    httpx.TransportError,
    httpx.DecodingError,
    httpx.TooManyRedirects,
]


async def _raised(exc_type: type[Exception]) -> Exception:
    def fail(request: httpx.Request) -> httpx.Response:
        raise (
            exc_type("boom", request=request)
            if issubclass(exc_type, httpx.RequestError)
            else exc_type("boom")
        )

    client = TelegramClient(TOKEN, base_url="https://telegram.test", transport=httpx.MockTransport(fail))
    try:
        await client.send_message(1, "hi")
    except Exception as exc:
        return exc
    finally:
        await client.close()
    raise AssertionError("no error")


@pytest.mark.parametrize("exc_type", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
def test_only_connection_failures_are_not_sent(exc_type: type[Exception]) -> None:
    outcome = classify(asyncio.run(_raised(exc_type)))
    assert (outcome.kind, outcome.doubling) == ("requeue", True)


@pytest.mark.parametrize("exc_type", UNKNOWN_TRANSPORT)
def test_every_other_transport_error_is_unknown(exc_type: type[Exception]) -> None:
    assert classify(asyncio.run(_raised(exc_type))).kind == "unknown"


def api(status: int, description: str = "x", retry_after: int | None = None) -> TelegramAPIError:
    return TelegramAPIError("sendMessage", status, description, retry_after)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (api(429, retry_after=7), Outcome("requeue", pause_s=7)),
        (api(429), Outcome("requeue", pause_s=60)),
        (api(429, retry_after=10**12), Outcome("requeue", pause_s=3600)),
        (api(429, retry_after=-5), Outcome("requeue", pause_s=1)),
        (api(401), Outcome("requeue", pause_s=3600)),
        (api(403), Outcome("requeue", pause_s=3600)),
        (api(404), Outcome("requeue", pause_s=3600)),
        (api(400, "Bad Request: chat not found"), Outcome("requeue", pause_s=3600)),
        (api(400, "Bad Request: message is too long"), Outcome("failed")),
        (api(409), Outcome("unknown", doubling=True)),
        (api(420), Outcome("unknown", doubling=True)),
        (api(500), Outcome("unknown", doubling=True)),
        (api(502), Outcome("unknown", doubling=True)),
        (api(503), Outcome("unknown", doubling=True)),
        (api(504), Outcome("unknown", doubling=True)),
        (TelegramBadResponse("sendMessage", "HTTP 200 without a result"), Outcome("unknown", doubling=True)),
        (TimeoutError(), Outcome("unknown", doubling=True)),
        (ValueError("anything else"), Outcome("unknown", doubling=True)),
    ],
)
def test_api_answers_and_other_errors(error: Exception, expected: Outcome) -> None:
    got = classify(error)
    assert (got.kind, got.pause_s, got.doubling) == (expected.kind, expected.pause_s, expected.doubling)


def test_the_spec_numbers() -> None:
    """The gate and timing values of the spec, and the pass budget they must fit in (arq kills at 60 s)."""
    m = sender_module
    assert (m.DAY_START.hour, m.DAY_END.hour, m.HOURLY_CAP) == (9, 21, 15)
    assert m.SPACING.total_seconds() == 1.1
    assert (m.SWEEP_AFTER.total_seconds(), m.SEND_DEADLINE_S, m.LAST_CLAIM_AFTER.total_seconds()) == (
        60,
        20,
        30,
    )
    assert (m.PAUSE_BASE_S, m.PAUSE_MAX_S, m.GLOBAL_PAUSE_S) == (60, 1800, 3600)
    worst_pass = m.LAST_CLAIM_AFTER.total_seconds() + m.TXN_TIMEOUT_S + m.SEND_DEADLINE_S + m.TXN_TIMEOUT_S
    assert worst_pass < 60
