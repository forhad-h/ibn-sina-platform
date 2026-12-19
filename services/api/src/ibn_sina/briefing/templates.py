"""Briefing templates (the section structure) and the ad-hoc request parser.

A template is data: each section says what it is for (instructions for model writers), which queries
fetch its evidence, and which cue words an extractive writer should favour. Adding a template means
adding an entry to TEMPLATES; the renderers lay out whatever sections a briefing has.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ibn_sina.briefing.models import BriefingRequest


@dataclass(frozen=True)
class SectionSpec:
    key: str
    title: str
    purpose: str  # what the section must do, for model writers
    queries: tuple[str, ...]  # retrieval queries; {topic} is replaced by the briefing topic
    cues: tuple[str, ...] = ()  # words that mark a good sentence for this section (extractive writer)
    style: str = "prose"  # 'prose' or 'bullets'
    max_statements: int = 4
    top_k: int = 8
    summary: bool = False  # written last, from the evidence gathered for the other sections


@dataclass(frozen=True)
class Template:
    key: str
    name: str
    description: str
    sections: tuple[SectionSpec, ...]
    figures: tuple[str, ...] = ("evidence-by-source",)
    # Parts of the full Phase 4 design that this template would carry once upstream data exists.
    deferred: tuple[str, ...] = field(default=())


KEY_JUDGMENTS = SectionSpec(
    key="key-judgments", title="Key Judgments", style="bullets", max_statements=4, summary=True,
    purpose="State the three or four most important conclusions about the topic, bottom line first.",
    queries=("{topic}", "{topic} assessment key judgements"),
    cues=("assess", "assessed", "judge", "judges", "expects", "threat", "level", "increase", "rose", "fastest"),
)

STANDARD = Template(
    key="standard",
    name="Intelligence briefing",
    description="Key judgments, situation, background, assessment and recommendations.",
    sections=(
        KEY_JUDGMENTS,
        SectionSpec(
            key="situation", title="Situation",
            purpose="Describe the current situation: what is happening now, with figures, places and dates.",
            queries=("{topic} current situation incidents recorded", "{topic} latest figures"),
            cues=("recorded", "reported", "incidents", "rose", "increase", "current", "now", "percent", "sightings"),
        ),
        SectionSpec(
            key="background", title="Background",
            purpose="Give the background the reader needs: the rules, policies, history and definitions involved.",
            queries=("{topic} policy rules requirements", "{topic} background definition history"),
            cues=("policy", "requires", "required", "must", "defined", "means", "applies", "established", "under"),
        ),
        SectionSpec(
            key="assessment", title="Assessment",
            purpose="Assess what the evidence means: trends, likely developments, risks and confidence.",
            queries=("{topic} assessment risk threat trend", "{topic} expected outlook likely"),
            cues=("assess", "assesses", "judges", "likely", "expects", "confidence", "risk", "threat", "trend",
                  "outlook", "rising", "keep"),
        ),
        SectionSpec(
            key="recommendations", title="Recommendations", style="bullets", max_statements=4,
            purpose="List actions the documents recommend or require that bear on the topic.",
            queries=("{topic} recommended actions measures", "{topic} should must advised plans"),
            cues=("recommend", "recommends", "advised", "should", "must", "plans", "trial", "funding", "report",
                  "cross-check", "required"),
        ),
    ),
    deferred=("Situation map from the al-Idrisi data lake", "Activity charts from live telemetry and OSINT feeds"),
)

DAILY = Template(
    key="daily",
    name="Daily brief",
    description="A short brief: key judgments, current situation and items to watch.",
    sections=(
        KEY_JUDGMENTS,
        STANDARD.sections[1],
        SectionSpec(
            key="watch", title="Watch Items", style="bullets", max_statements=4,
            purpose="List the developments, deadlines and indicators the reader should watch next.",
            queries=("{topic} upcoming planned expected", "{topic} watch indicators deadlines"),
            cues=("plans", "expected", "expects", "will", "from", "until", "trial", "deadline", "by", "next"),
        ),
    ),
    deferred=STANDARD.deferred,
)

TEMPLATES: dict[str, Template] = {t.key: t for t in (STANDARD, DAILY)}


def get_template(key: str) -> Template:
    try:
        return TEMPLATES[key]
    except KeyError:
        raise ValueError(f"unknown briefing template {key!r}; choose one of {', '.join(TEMPLATES)}") from None


_LEAD = re.compile(
    r"^\s*(?:please\s+)?(?:(?P<daily>daily|weekly)\s+)?"
    r"(?:(?:give|prepare|write|generate|make|produce|create)\s+(?:me\s+)?(?:a|an|the)?\s*)?"
    r"(?:(?:daily|weekly)\s+)?(?:brief(?:ing)?|report|sitrep)(?:\s+me)?\s+(?:on|about|regarding|for)\s+",
    re.IGNORECASE,
)
_HORIZON = re.compile(
    r"[\s,;:-]*(?:(?:for|over|in|during|covering|across)\s+)?(?:the\s+)?(?:next|coming|following)\s+"
    r"(?P<n>\d+|a|one|two|three|four|six|twelve)\s+(?P<unit>days?|weeks?|months?)\s*[.?!]*\s*$",
    re.IGNORECASE,
)
_WORDS = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "six": 6, "twelve": 12}
_UNIT_DAYS = {"day": 1, "week": 7, "month": 30}


def parse_request(text: str) -> BriefingRequest:
    """Turn "Brief me on X for the next 30 days" into a request (topic X, 30-day horizon).

    Text that doesn't follow the pattern becomes the topic as written.
    """
    raw = " ".join(text.split())
    if not raw:
        raise ValueError("the briefing request is empty")
    template = "standard"
    topic = raw
    lead = _LEAD.match(topic)
    if lead:
        if (lead.group("daily") or "").lower() == "daily" or re.search(r"\bdaily\b", lead.group(0), re.I):
            template = "daily"
        topic = topic[lead.end():]
    horizon = None
    m = _HORIZON.search(topic)
    if m:
        n = m.group("n").lower()
        count = int(n) if n.isdigit() else _WORDS[n]
        horizon = count * _UNIT_DAYS[m.group("unit").lower().rstrip("s")]
        topic = topic[: m.start()]
    topic = topic.strip(" .?!,;:")
    if not topic:
        raise ValueError("the briefing request has no topic")
    return BriefingRequest(topic=topic, template=template, horizon_days=horizon)
