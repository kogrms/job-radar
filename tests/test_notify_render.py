"""Message rendering and the Telegram client (spec PR 9, "Verify: Message"; no network)."""

import asyncio
import unicodedata
from datetime import UTC, datetime

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from job_radar.notify.render import (
    LINK_CHARS,
    TEXT_CHARS,
    WORD_JOINER,
    Card,
    defang,
    reference,
    render_summary,
    render_vacancy,
    safe_link,
)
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


def inert(text: str) -> bool:
    """Every character Telegram builds an entity from is followed by a word joiner; nothing is hidden."""
    for i, ch in enumerate(text):
        if ch in LINK_CHARS and (i + 1 >= len(text) or text[i + 1] != WORD_JOINER):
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


@given(st.text(alphabet=st.characters(codec="utf-8") | st.sampled_from(list(".@/:#$+\n‮​")), max_size=400))
def test_defang_fuzz(value: str) -> None:
    out = defang(value, 300)
    assert inert(out)
    assert "\n" not in out
    assert len(out.replace(WORD_JOINER, "")) <= 300


def test_control_and_bidi_characters_are_dropped() -> None:
    assert defang("a‮b​c\x00d\ne", 100) == "abcd e"


def test_only_an_https_url_is_shown_after_its_real_host() -> None:
    assert safe_link("https://good.com@evil.com/x") == ("evil.com", "https://good.com@evil.com/x")
    text = render_vacancy(card(url="https://good.com@evil.com/x"), 1)
    assert f"evil.{WORD_JOINER}com: https://good.com@evil.com/x" in text
    for bad in (
        "http://jobs.example/1",
        "javascript:alert(1)",
        "https://",
        "https://a b.example/",
        "ftp://x/y",
    ):
        assert safe_link(bad) is None
        assert "(no link)" in render_vacancy(card(url=bad), 1)


def test_the_reference_survives_the_cut() -> None:
    long = "x" * 5000
    text = render_vacancy(card(title=long, company=long, location=long), 123456)
    assert text.endswith("\nref 2n9c")
    assert len(text) <= TEXT_CHARS + len("\nref 2n9c")
    assert reference(0) == "0" and reference(35) == "z" and reference(36) == "10"


def test_the_summary_names_the_causes_and_the_commands() -> None:
    text = render_summary({"llm_failed": 2, "held_pending": 0, "absent": 1, "rules_failed": 0}, 5)
    assert text.startswith("Daily summary: 3 vacancies")
    assert "eligibility_llm failed: 2" in text and "pending" not in text
    assert text.endswith("\nref 5")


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
        assert caught.value.__suppress_context__ or caught.value.__cause__ is None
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
