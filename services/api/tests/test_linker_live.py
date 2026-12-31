"""The Wikidata linker against the real wikidata.org, which CI runs and a developer can run with

    IBN_SINA_LIVE_WIKIDATA=1 pytest tests/test_linker_live.py

The other linker tests use a stand-in transport, so nothing else here checks that the real API still answers the
way the linker reads it, or that the linker is cautious enough on real data. Entities in the sample corpus are
fictional, so these use real places and organisations.
"""

from __future__ import annotations

import os

import pytest

from ibn_sina.entities.linker import WikidataLinker
from ibn_sina.entities.models import Entity

pytestmark = pytest.mark.skipif(not os.environ.get("IBN_SINA_LIVE_WIKIDATA"),
                                reason="set IBN_SINA_LIVE_WIKIDATA=1 to reach wikidata.org")


@pytest.fixture(scope="module")
def linker() -> WikidataLinker:
    return WikidataLinker(timeout=20.0)


def test_what_wikidata_answers_for_these_names(linker, capsys):
    """Prints the candidates the linker sees, so a run's log shows why a name linked or did not."""
    names = ["Oman", "Strait of Hormuz", "Muscat", "Maersk", "John Smith", "MV Kestrel Dawn"]
    with capsys.disabled():
        for name in names:
            found = linker._search(name)
            print(f"\n{name}:")
            for r in found:
                print(f"  {r.get('id'):10} label={r.get('label')!r} match={r.get('match', {}).get('text')!r} "
                      f"desc={(r.get('description') or '')[:70]!r}")
        assert found is not None


def test_a_country_a_strait_and_a_capital_link_to_their_own_items(linker):
    assert linker.link(Entity("1", "Oman", "location")) == "Q842"
    assert linker.link(Entity("2", "Strait of Hormuz", "location")) == "Q79883"
    assert linker.link(Entity("3", "Muscat", "location")) == "Q3826"  # the capital, not the grape or the surname


def test_a_well_known_organisation_links(linker):
    assert linker.link(Entity("4", "Maersk", "organization")) == "Q18224"


def test_a_name_that_could_mean_many_people_stays_unlinked(linker):
    assert linker.link(Entity("4", "John Smith", "person")) is None


def test_a_name_wikidata_has_never_heard_of_stays_unlinked(linker):
    assert linker.link(Entity("5", "MV Kestrel Dawn", "vessel")) is None
    assert linker.link(Entity("6", "Varrow Shipping Ltd", "organization")) is None


def test_the_type_has_to_fit(linker):
    # Oman is a country, so it must not be linked to an entity the corpus calls a vessel
    assert linker.link(Entity("7", "Oman", "vessel")) is None


def test_the_same_name_is_only_looked_up_once(linker):
    first = linker.link(Entity("8", "Muscat", "location"))
    calls = len(linker._cache)
    assert linker.link(Entity("9", "muscat", "location")) == first
    assert len(linker._cache) == calls
