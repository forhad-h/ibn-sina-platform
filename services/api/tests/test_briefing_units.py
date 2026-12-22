"""Pure functions behind briefings: claim checks, request parsing, dates, cron, classification, figures."""

from datetime import UTC, date, datetime

import pytest

from ibn_sina.briefing import classification as cls
from ibn_sina.briefing.claims import best_sentences, split_claims, support
from ibn_sina.briefing.cron import Cron
from ibn_sina.briefing.dates import dated_sentences, find_dates
from ibn_sina.briefing.figures import bar_chart_svg
from ibn_sina.briefing.templates import get_template, parse_request


def test_split_claims_attaches_markers_and_finds_uncited_sentences():
    claims = split_claims("Alpha rose 10 percent [1]. Beta fell. [2] Gamma held [1, 3].\n\n- Delta [4]\n- Echo")
    assert [(c.text, c.markers) for c in claims] == [
        ("Alpha rose 10 percent.", [1]), ("Beta fell.", [2]), ("Gamma held.", [1, 3]), ("Delta", [4]), ("Echo", []),
    ]
    assert claims[3].paragraph != claims[0].paragraph


def test_split_claims_handles_emphasis_headings_and_not_covered():
    claims = split_claims("## Heading\n**Bold** claim [2].")
    assert [(c.text, c.markers) for c in claims] == [("Bold claim.", [2])]
    assert split_claims("NOT COVERED") == []
    assert split_claims("not covered.") == []


def test_support_measures_word_overlap_with_cited_passages():
    assert support("Incidents rose to 61", ["Dark-vessel incidents rose to 61 in 2025."]) == 1.0
    assert support("Incidents fell to 12 in Norway", ["Dark-vessel incidents rose to 61 in 2025."]) < 0.5


def test_best_sentences_quotes_what_the_claims_rely_on():
    passage = "# Title\n\nFirst line about ports. The fine is 25,000 credits. Unrelated closing remark."
    assert best_sentences(passage, ["The fine is 25,000 credits."]) == "The fine is 25,000 credits."


@pytest.mark.parametrize(("text", "topic", "days", "template"), [
    ("Brief me on GNSS spoofing in the strait for the next 30 days", "GNSS spoofing in the strait", 30, "standard"),
    ("brief me on dark vessels over the next 2 weeks", "dark vessels", 14, "standard"),
    ("Daily brief on drone sightings near ports", "drone sightings near ports", None, "daily"),
    ("Give me a briefing about ransomware for the coming 3 months", "ransomware", 90, "standard"),
    ("smuggling", "smuggling", None, "standard"),
])
def test_parse_request(text, topic, days, template):
    req = parse_request(text)
    assert (req.topic, req.horizon_days, req.template) == (topic, days, template)


def test_unknown_template_is_rejected():
    with pytest.raises(ValueError):
        get_template("weekly-poetry")


def test_dates_are_found_in_several_formats_without_crossing_headings():
    assert find_dates("on 1 April 2026, April 2, 2026 and 2026-04-03; not 31 February 2026") == [
        date(2026, 4, 1), date(2026, 4, 2), date(2026, 4, 3)]
    found = dated_sentences("*Policy X, effective 1 March 2026.*\n\n## Purpose\n\nThis policy sets duties.")
    assert found == [(date(2026, 3, 1), "Policy X, effective 1 March 2026.")]


def test_cron_next_runs():
    start = datetime(2026, 12, 18, 16, 34, tzinfo=UTC)  # a Friday
    assert Cron.parse("0 6 * * mon-fri").next_after(start) == datetime(2026, 12, 21, 6, 0, tzinfo=UTC)
    assert Cron.parse("*/15 * * * *").next_after(start) == datetime(2026, 12, 18, 16, 45, tzinfo=UTC)
    assert Cron.parse("@daily").next_after(start) == datetime(2026, 12, 19, 6, 0, tzinfo=UTC)
    assert Cron.parse("0 9 1,15 * *").next_after(start) == datetime(2027, 1, 1, 9, 0, tzinfo=UTC)
    # Day-of-month and day-of-week both restricted: either one matches, as in standard cron.
    assert Cron.parse("0 6 13 * fri").next_after(start) == datetime(2026, 12, 25, 6, 0, tzinfo=UTC)
    assert Cron.parse("0 0 * * 7").next_after(start).weekday() == 6  # 7 is Sunday too


@pytest.mark.parametrize("bad", ["* * *", "60 * * * *", "a * * * *", "*/0 * * * *", "5-1 * * * *"])
def test_cron_rejects_bad_expressions(bad):
    with pytest.raises(ValueError):
        Cron.parse(bad)


def test_classification_takes_the_highest_marking():
    assert cls.highest(["UNCLASS", "secret", "CONFIDENTIAL"]) == "SECRET"
    assert cls.highest([]) == "UNCLASSIFIED" and cls.normalize("top-secret") == "TOP_SECRET"
    assert cls.normalize("FOUO") == "CUI" and cls.highest(["TS", "NOFORN"]) == "NOFORN"
    assert cls.portion_mark("TOP SECRET") == "(TS)" and cls.portion_mark("UNCLASS") == "(U)"
    # An unknown marking is never treated as lower than a known one, and is shown as written.
    assert cls.highest(["SECRET", "RESTRICTED"]) == "RESTRICTED"
    assert cls.banner("RESTRICTED") == "RESTRICTED"


def test_bar_chart_svg_escapes_labels():
    svg = bar_chart_svg([("<Doc & Co>", 3), ("Other", 1)], "claims")
    assert svg.startswith("<svg") and "&lt;Doc &amp; Co&gt;" in svg and "<Doc" not in svg
