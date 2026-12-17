"""Normalization and masking before storage (docs/specs/week-4.md, PR 19a, "Privacy")."""

from hypothesis import given
from hypothesis import strategies as st

from job_radar.rag.text import mask, normalize, residual_counts

PHONES = [
    "+381 64 123 4567",
    "+7 (999) 123-45-67",
    "8 999 123 45 67",
    "+1-202-555-0143",
    "+44 20 7946 0958",
    "+381641234567",
    "+49 (0) 30 1234 5678",
    "064 7654321",
    "+1 202.555.0143",
    "+381\u00a064\u00a0123\u00a04567",
    "+381\u201364\u2013123\u20134567",
    "+381\u201164\u2011123\u20114567",
    "064/123-4567",
]
KEEP = [
    "2026-12-17",
    "2026-12-17 10:43",
    "17.12.2026",
    "2021\u20132024",
    "2019-2021-2023",
    "v3.52.0",
    "version 1.2.3.4",
    "€4 000",
    "290 000 ₽",
    "$120,000",
    "2.5\u00d7",
    "3.2x faster",
    "40 support agents",
    "ISBN 978-3-16",
    "gh_jid 4000123456",
    "posting 700000123456789",
    "VAT 12345678901",
    "(03.2020-07.2021)",
    "12/2022 - 05/2024",
    "120 000 - 150 000 EUR",
    "recall 0.912 0.854 0.771",
    "1.5 2.5 3.5 4.5 5.5",
    "0.123456789",
    "3.14159265358979",
    "1 234 567 890",
    "ISBN 978-3-16-148410-0",
    "17-12-2026 10 43",
    "@app.get",
]


def test_each_phone_format_is_masked() -> None:
    for phone in PHONES:
        out = mask(f"call me at {phone}, thanks")
        assert out.text == "call me at [phone], thanks", phone
        assert out.counts["phone"] == 1


def test_dates_versions_prices_and_ratios_stay() -> None:
    for value in KEEP:
        assert mask(f"note: {value} end").text == f"note: {value} end", value


def test_emails_handles_and_profile_links_are_masked() -> None:
    raw = (
        "mail jane.example+hr@mail.example.org or @jane_example_hr; "
        "https://www.linkedin.com/in/jane-example-123/ and t.me/janeexample and https://github.com/janedoe"
    )
    out = mask(raw)
    assert "@" not in out.text and "linkedin" not in out.text and "t.me" not in out.text
    assert "github.com/janedoe" not in out.text
    assert out.counts == {"email": 1, "handle": 1, "url": 3}


def test_a_repository_link_and_the_owners_handles_stay() -> None:
    raw = "repo github.com/someone/project; me: github.com/owner-x and @owner_handle; other @someone_else"
    out = mask(raw, owner_handles=("https://github.com/owner-x/", "@owner_handle"))
    assert "github.com/someone/project" in out.text
    assert "github.com/owner-x" in out.text and "@owner_handle" in out.text
    assert "@someone_else" not in out.text


def test_an_email_is_never_half_masked_as_a_handle() -> None:
    assert mask("write to team@example.com").text == "write to [email]"


@given(
    cc=st.integers(1, 99),
    groups=st.lists(st.integers(10, 9999), min_size=3, max_size=4),
    sep=st.sampled_from([" ", "-", "\u00a0", "\u2011"]),
)
def test_generated_international_phones_are_masked(cc: int, groups: list[int], sep: str) -> None:
    """Dot-separated groups are left out here: "+1 10.10.1900" is a date to the masker, on purpose. The dotted
    format has its own fixed case in PHONES."""
    phone = f"+{cc} " + sep.join(str(g) for g in groups)
    digits = sum(c.isdigit() for c in phone)
    out = mask(f"tel {phone} ok")
    if digits >= 9:  # over 15 digits, the longest valid prefix is masked: privacy first
        assert "[phone]" in out.text and phone not in out.text
    else:
        assert out.text == f"tel {phone} ok"


@given(st.dates())
def test_generated_iso_dates_with_a_time_stay(d: object) -> None:
    value = f"{d} 10:43"
    assert mask(value).text == value


@given(st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=200))
def test_crlf_and_nfd_give_the_same_text_as_lf_and_nfc(s: str) -> None:
    import unicodedata

    lf = s.replace("\r", "")
    assert normalize(unicodedata.normalize("NFD", lf).replace("\n", "\r\n")) == normalize(lf)


def test_normalized_offsets_do_not_depend_on_line_endings() -> None:
    nfd = "Café notes\r\nsecond line"
    nfc = "Café notes\nsecond line"
    a, b = mask(normalize(nfd)).text, mask(normalize(nfc)).text
    assert a == b and a.index("second") == b.index("second")


def test_residual_scan_counts_only_and_skips_code_and_the_owner() -> None:
    text = "left: @someone\n```python\n@dataclass\n```\n1234567890123 t.me/x linkedin.com/in/me"
    counts = residual_counts(text, owner_handles=("linkedin.com/in/me",))
    assert counts == {"at_sign": 1, "digit_runs": 1, "profile_links": 1}


def test_phones_after_a_colon_and_in_tel_links_are_masked_whole() -> None:
    assert mask("Phone:+381 64 123 4567.").text == "Phone:[phone]."
    assert mask("call tel:+14155552671 now").text == "call tel:[phone] now"


def test_unicode_and_uppercase_emails_are_masked() -> None:
    for email in (
        "иван@яндекс.рф",
        "first.last@münchen.de",
        "a@xn--d1acpjx3f.xn--p1ai",
        "JOHN@EXAMPLE.COM",
        "Jane@x.com",
    ):
        assert mask(f"to {email} ok").text == "to [email] ok", email


def test_every_telegram_link_form_and_uppercase_urls_are_masked() -> None:
    for link in (
        "telegram.me/someone",
        "telegram.dog/someone",
        "tg://resolve?domain=someone",
        "HTTPS://WWW.LINKEDIN.COM/IN/JANE-DOE",
        "T.ME/SOMEONE",
    ):
        assert mask(f"see {link} ok").text == "see [url] ok", link


def test_short_at_words_stay_and_telegram_length_handles_go() -> None:
    assert mask("use @app and ping @team1").text == "use @app and ping [handle]"


def test_the_owners_handles_match_regardless_of_case() -> None:
    out = mask(
        "me: @Owner_Handle and LinkedIn.com/in/Owner-X",
        owner_handles=("@owner_handle", "linkedin.com/in/owner-x"),
    )
    assert out.text == "me: @Owner_Handle and LinkedIn.com/in/Owner-X"


def test_a_stray_fence_does_not_hide_a_handle_in_prose() -> None:
    raw = "```\nstray\n\nprose contact @realperson_x here\n\n```py\nx = 1\n```\n"
    assert "@realperson_x" not in mask(raw).text


def test_only_decorator_lines_in_closed_fences_keep_their_at() -> None:
    raw = '```python\n@dataclass\n@app.get("/x")\n# ask @someone_else here\n```\n'
    out = mask(raw).text
    assert "@dataclass" in out and '@app.get("/x")' in out and "@someone_else" not in out
    assert residual_counts(out)["at_sign"] == 0


def test_a_phone_wrapped_across_a_line_is_masked() -> None:
    assert mask("Belgrade · +381 64\n1234567, then").text == "Belgrade · [phone], then"
    assert mask("call +44 20\n7946 0958").text == "call [phone]"


def test_two_line_breaks_or_a_wrap_without_a_country_code_are_not_a_phone() -> None:
    for value in ("in 2021\n2024 we", "ids 12345\n67890 here", "+381 64\n123\n4567 x"):
        assert mask(value).text == value, value


def test_a_phone_followed_by_another_number_is_still_masked() -> None:
    assert mask("Phone +381 64 123 4567 2026 entries").text == "Phone [phone] 2026 entries"
    # 15 digits in all: the whole run is one valid phone, and the masker errs on the side of masking.
    assert mask("tel +7 999 123 45 67 1 234").text == "tel [phone]"
