import io
import json
import urllib.error
from email.message import Message

import pytest
from conftest import FakeNCBI

from pmcfetch.errors import HTTPStatusError, SearchError
from pmcfetch.idconv import IdResolver
from pmcfetch.ids import ArticleId
from pmcfetch.manifest import load_ids
from pmcfetch.ratelimit import NullLimiter
from pmcfetch.search import PMCSearch


def resolver(fake, *, retries=0, **kw):
    search = PMCSearch(http_get=fake, limiter=NullLimiter(), sleep=lambda s: None, retries=retries, **kw)
    return IdResolver(search)


def pmid(n):
    return ArticleId("pmid", str(n))


def doi(s):
    return ArticleId("doi", s)


def title(s):
    return ArticleId("title", s)


def test_each_id_type_gets_its_own_request():
    fake = FakeNCBI(pmids={"7": "PMC70"}, dois={"10.1000/x": "PMC80"}, titles={90: "Burn scars"})
    ids = [doi("10.1000/x"), pmid(7), title("Burn scars"), ArticleId("pmcid", "PMC1")]
    found = resolver(fake).lookup(ids)
    assert {str(k): v.pmcid for k, v in found.items()} == {
        "PMID:7": "PMC70",
        "10.1000/x": "PMC80",
        "title:Burn scars": "PMC90",
        "PMC1": "PMC1",
    }
    assert [(c.get("idtype"), c.get("ids")) for c in fake.calls[:2]] == [("pmid", "7"), ("doi", "10.1000/x")]
    assert len(fake.calls) == 4  # a title takes two: find it, then read it back
    assert all(c["tool"] == "pmcfetch" and "email" not in c for c in fake.calls)


def test_ids_go_out_in_batches_of_200_and_repeats_once():
    fake = FakeNCBI(pmids={str(i): f"PMC{i}" for i in range(1, 451)})
    seen = []
    found = resolver(fake).lookup(
        [pmid(i) for i in range(1, 451)] + [pmid(1)], progress=lambda d, t: seen.append((d, t))
    )
    assert [len(c["ids"].split(",")) for c in fake.calls] == [200, 200, 50]
    assert all(found[pmid(i)].pmcid == f"PMC{i}" for i in range(1, 451))
    assert seen == [(200, 450), (400, 450), (450, 450)]


def test_long_dois_are_split_before_the_url_gets_too_long():
    dois = [f"10.1000/{'(x)' * 30}{i:03d}" for i in range(200)]
    fake = FakeNCBI(dois={d: f"PMC{i}" for i, d in enumerate(dois, start=1)})  # the fake checks URL length
    found = resolver(fake).lookup([doi(d) for d in dois])
    assert all(v.pmcid for v in found.values())
    assert len(fake.calls) > 1


def test_an_id_outside_pmc_carries_ncbis_reason():
    found = resolver(FakeNCBI()).lookup([pmid(1)])
    assert (found[pmid(1)].pmcid, found[pmid(1)].reason) == (None, "Identifier not found in PMC")


def test_one_malformed_id_does_not_fail_the_rest_of_its_batch():
    dois = [f"10.1000/{i}" for i in range(20)]
    fake = FakeNCBI(dois={d: f"PMC{i + 1}" for i, d in enumerate(dois)}, malformed={"10.1000/13"})
    found = resolver(fake).lookup([doi(d) for d in dois])
    assert [str(k) for k, v in found.items() if v.pmcid is None] == ["10.1000/13"]
    assert "NCBI rejected this id" in found[doi("10.1000/13")].reason


def test_one_malformed_id_in_a_large_batch_is_still_found(monkeypatch):
    """NCBI's rejection repeats every id, so here it is too long to be read only in part."""
    dois = [f"10.1000/journal.pone.{i:07d}" for i in range(150)]
    fake = FakeNCBI(dois={d: f"PMC{i + 1}" for i, d in enumerate(dois)}, malformed={dois[77]})
    lengths = []

    def urlopen(req, timeout):
        try:
            return io.BytesIO(fake(req.full_url))
        except HTTPStatusError as exc:
            lengths.append(len(exc.body))
            body = io.BytesIO(exc.body)
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", Message(), body) from None

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    found = IdResolver(PMCSearch(limiter=NullLimiter(), retries=0)).lookup([doi(d) for d in dois])
    assert [str(k) for k, v in found.items() if v.pmcid is None] == [dois[77]]
    assert lengths[0] > 5_000


@pytest.mark.parametrize("bad", ["10.1000/a,b", "10.1000/a b"])
def test_a_doi_ncbi_would_split_fails_without_being_sent(bad):
    fake = FakeNCBI(dois={"10.1000/x": "PMC1"})
    found = resolver(fake).lookup([doi(bad), doi("10.1000/x")])
    assert "comma" in found[doi(bad)].reason
    assert found[doi("10.1000/x")].pmcid == "PMC1"
    assert [c["ids"] for c in fake.calls] == ["10.1000/x"]


def test_email_is_sent_and_a_bad_one_stops_the_lookup():
    fake = FakeNCBI(pmids={"7": "PMC70"})
    resolver(fake, email="me@example.org").lookup([pmid(7)])
    assert fake.calls[0]["email"] == "me@example.org"

    fake = FakeNCBI(pmids={"7": "PMC70"})
    with pytest.raises(SearchError, match="valid email"):
        resolver(fake, email="nope").lookup([pmid(i) for i in range(50)])
    assert len(fake.calls) == 1  # not blamed on the ids, so not split


def test_busy_and_garbled_answers_are_retried():
    fake = FakeNCBI(pmids={"7": "PMC70"}, fail_first=[HTTPStatusError(503), b"<html>busy</html>"])
    assert resolver(fake, retries=2).lookup([pmid(7)])[pmid(7)].pmcid == "PMC70"
    assert len(fake.calls) == 3


def test_an_api_key_goes_only_to_e_utilities_and_does_not_speed_up_the_id_converter():
    """The key raises the limit of E-utilities. The ID Converter keeps to 3 requests per second."""
    fake = FakeNCBI(pmids={"1": "PMC1"}, titles={90: "Burn scars"})
    slept = []
    search = PMCSearch(http_get=fake, sleep=slept.append, api_key="k3y")
    IdResolver(search, batch_size=1).lookup([pmid(1), pmid(2), title("Burn scars")])
    assert ["api_key" in c for c in fake.calls] == [False, False, True, True]
    assert slept[0] > 0.3  # between the two ID Converter requests
    assert slept[1] < 0.2  # between the two for the title


def test_when_ncbi_is_down_the_remaining_ids_fail_without_more_requests():
    fake = FakeNCBI(fail_first=[HTTPStatusError(503)] * 9)
    found = resolver(fake).lookup([pmid(i) for i in range(1, 1001)])
    assert len(found) == 1000
    assert all(v.pmcid is None and "HTTP 503" in v.reason for v in found.values())
    assert len(fake.calls) == 3


def test_titles_are_still_searched_when_the_id_converter_is_gone():
    fake = FakeNCBI(titles={90: "Burn scars"}, fail_first=[HTTPStatusError(404)] * 3)
    found = resolver(fake).lookup([pmid(i) for i in range(1, 1001)] + [title("Burn scars")])
    assert "HTTP 404" in found[pmid(1000)].reason
    assert found[title("Burn scars")].pmcid == "PMC90"
    assert len(fake.calls) == 5


def test_a_failure_that_passes_costs_only_its_own_batch():
    fake = FakeNCBI(
        pmids={str(i): f"PMC{i}" for i in range(1, 1001)},
        fail_first=[HTTPStatusError(503), HTTPStatusError(503), None, HTTPStatusError(503)],
    )
    found = resolver(fake).lookup([pmid(i) for i in range(1, 1001)])
    assert [i for i in range(1, 1001) if found[pmid(i)].pmcid] == [*range(401, 601), *range(801, 1001)]


def test_answers_survive_a_failure_later_in_the_same_batch():
    dois = [f"10.1000/{i:02d}" for i in range(20)]
    fake = FakeNCBI(
        dois={d: f"PMC{i + 1}" for i, d in enumerate(dois)},
        malformed={dois[13]},
        # The whole batch is rejected, its first half answered, then NCBI fails.
        fail_first=[None, None, HTTPStatusError(503)],
    )
    found = resolver(fake).lookup([doi(d) for d in dois])
    assert [found[doi(d)].pmcid for d in dois[:10]] == [f"PMC{i}" for i in range(1, 11)]
    assert all("HTTP 503" in found[doi(d)].reason for d in dois[10:])


def lookup_title(text, titles, **kw):
    fake = FakeNCBI(titles=titles, **kw)
    return resolver(fake).lookup([title(text)])[title(text)]


def test_a_title_inside_a_longer_one_is_not_that_article():
    longer = {90: "Non viral gene therapy in arthritis by DNA", 91: "Gene therapy in arthritis: why"}
    found = lookup_title("Gene therapy in arthritis", longer)
    assert found.pmcid is None
    assert "closest: PMC91, 'Gene therapy in arthritis: why'" in found.reason
    # Nor do papers quoting a title hide the one that has it.
    quoted = {**longer, 92: "Gene Therapy in Arthritis."}
    assert lookup_title("Gene therapy in arthritis", quoted).pmcid == "PMC92"


def test_a_title_must_match_exactly_one_article():
    reviews = {1: "Book Reviews", 2: "Book reviews.", 3: "More book reviews"}
    assert lookup_title("Book Reviews", reviews).reason == "2 articles in PMC have this title: PMC1, PMC2"
    assert lookup_title("Nothing", reviews).reason == "NCBI found no article in PMC with this title"
    assert lookup_title("???", reviews).reason == "NCBI found no article in PMC with this title"
    many = {i: f"Letter to the editor {i}" for i in range(1, 1235)}
    assert "1,234 titles" in lookup_title("Letter to the Editor", many).reason
    assert lookup_title("Preface", dict.fromkeys(range(1, 41), "Preface")).reason.endswith("PMC5, ...")


@pytest.mark.parametrize(
    "typed,real",
    [
        ('The so-called "burn"', "The so-called &quot;burn&quot;"),
        ("Corrigendum to \u201cHeat\u201d [Heliyon 9]", "Corrigendum to \u201cHeat\u201d [Heliyon 9]"),
        ("\u201eHeat\u201c, \u00abice\u00bb, 5\u2033 and \uff02fire\uff02", "'Heat', 'ice', 5 and 'fire'"),
        ("The HLA-B*57:01 haplotype", "The HLA-B*57:01 Haplotype."),
        ("IL\u22126 in burns", "IL-6 in burns"),
        ("Cafe\u0301 e\ufb00ects", "Caf\u00e9 effects"),
        ("Activated MoS2/CdS photocatalyst", "Activated MoS<sub>2</sub>/CdS photocatalyst"),
        ("The 21st-century <i>Staphylococcus</i>", "The 21<sup>st</sup>-century Staphylococcus"),
    ],
)
def test_punctuation_markup_and_formulas_do_not_hide_a_title(typed, real):
    assert lookup_title(typed, {9: real, 10: "Something else"}).pmcid == "PMC9"


@pytest.mark.parametrize(
    "problem,reason",
    [
        (json.dumps({"esearchresult": {"ERROR": "Search Backend failed"}}).encode(), "Search Backend failed"),
        (HTTPStatusError(414), "HTTP 414"),  # a title too long for a URL
    ],
)
def test_titles_ncbi_refuses_do_not_stop_the_others(problem, reason):
    fake = FakeNCBI(titles={2: "Burn scars"}, fail_first=[problem] * 4)
    refused = [title(f"Refused {i}") for i in range(4)]
    found = resolver(fake).lookup([*refused, title("Burn scars")])
    assert all(reason in found[ref].reason for ref in refused)
    assert found[title("Burn scars")].pmcid == "PMC2"


def test_resolve_keeps_corpus_order_and_collapses_the_same_article():
    fake = FakeNCBI(pmids={"7": "PMC70", "8": "PMC1"}, dois={"10.1000/x": "PMC70"})
    loaded = load_ids(["PMID:7", "PMC1", "10.1000/x", "PMID:9", "PMID:8", "PMC2"], default_namespace="burns")
    result = resolver(fake).resolve(loaded.entries())
    assert [(r.pmcid, r.namespace) for r in result.records] == [
        ("PMC70", "burns"),
        ("PMC1", "burns"),
        ("PMC2", "burns"),
    ]
    assert [str(f.id) for f in result.failures] == ["PMID:9"]
    assert {k: str(v) for k, v in result.sources.items()} == {"PMC70": "PMID:7"}


def test_resolve_without_lookups_makes_no_request():
    fake = FakeNCBI()
    assert len(resolver(fake).resolve(load_ids(["1", "2"]).entries()).records) == 2
    assert fake.calls == []
