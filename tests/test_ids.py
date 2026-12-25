import pytest

from pmcfetch.errors import InvalidPMCIDError
from pmcfetch.ids import ID_TYPES, ArticleId, normalize_pmcid, parse_id, try_normalize_pmcid


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("PMC10007932", "PMC10007932"),
        ("pmc10007932", "PMC10007932"),
        ("10007932", "PMC10007932"),
        ("  PMC10007932  ", "PMC10007932"),
        ("Pmc11273038", "PMC11273038"),
        ("PMC1", "PMC1"),
        ("PMC0010007932", "PMC10007932"),  # leading zeros collapse
    ],
)
def test_normalize_accepts_every_corpus_key_shape(raw, expected):
    assert normalize_pmcid(raw) == expected


@pytest.mark.parametrize(
    "raw", ["", "   ", None, "not-an-id", "PMC", "10.1234/abc", "PMC12ab", "PMC\uff11\uff12"]
)
def test_normalize_rejects_junk(raw):
    with pytest.raises(InvalidPMCIDError):
        normalize_pmcid(raw)


def test_try_normalize_returns_none_instead_of_raising():
    assert try_normalize_pmcid("nope") is None
    assert try_normalize_pmcid("PMC123456") == "PMC123456"


@pytest.mark.parametrize("id_type", ID_TYPES)
@pytest.mark.parametrize(
    "raw,kind,value",
    [
        ("PMC10007932", "pmcid", "PMC10007932"),
        ("PMID:36915464", "pmid", "36915464"),
        ("pmid 036915464", "pmid", "36915464"),
        ("10.21037/JGO-23-76", "doi", "10.21037/jgo-23-76"),
        ("doi: 10.21037/jgo-23-76", "doi", "10.21037/jgo-23-76"),
        ("https://doi.org/10.21037/jgo-23-76", "doi", "10.21037/jgo-23-76"),
        ("http://dx.doi.org/10.1002/a%3C1::b%3E2", "doi", "10.1002/a<1::b>2"),
        ("10.1016/S0140-6736(20)30183-5", "doi", "10.1016/s0140-6736(20)30183-5"),
        ("DOI: https://doi.org/10.1186/cc6800", "doi", "10.1186/cc6800"),
        ("https://www.doi.org/10.1186/cc6800", "doi", "10.1186/cc6800"),
        ("doi:10.1186/cc6800.", "doi", "10.1186/cc6800"),  # the end of a sentence
        ("https://doi.org/10.1186/cc6800%2E,", "doi", "10.1186/cc6800"),
        ("https://doi.org/10.1186/cc6800%20", "doi", "10.1186/cc6800"),
        ("\u200b10.1186/cc\u200b6800\ufeff", "doi", "10.1186/cc6800"),  # copied from a web page
        ("PMC\u200b1", "pmcid", "PMC1"),
        ("title: Burn  scars", "title", "Burn scars"),
        ("Title:1984", "title", "1984"),
        ("title:PMC1", "title", "PMC1"),
    ],
)
def test_ids_that_say_what_they_are_read_the_same_under_every_id_type(raw, kind, value, id_type):
    ref = parse_id(raw, id_type)
    assert ref == ArticleId(kind, value)
    assert parse_id(str(ref), id_type) == ref  # so a failure log can be read back


@pytest.mark.parametrize(
    "id_type,expected",
    [
        ("pmcid", ArticleId("pmcid", "PMC1984")),
        ("pmid", ArticleId("pmid", "1984")),
        ("title", ArticleId("title", "1984")),
    ],
)
def test_bare_numbers_are_pmc_ids_unless_told_otherwise(id_type, expected):
    assert parse_id("1984", id_type) == expected


def test_free_text_is_a_title_only_when_asked():
    assert parse_id("Burn  scar\tcontracture") is None
    assert parse_id("Burn scar contracture", "pmid") is None
    assert parse_id("Burn  scar\tcontracture", "title") == ArticleId("title", "Burn scar contracture")
    assert parse_id("  ", "title") is None
    for fullwidth in ("\uff11\uff12", "PMID:\uff11\uff12"):  # digits that NCBI cannot read
        assert parse_id(fullwidth, "pmid") is None
    with pytest.raises(ValueError, match="id_type"):
        parse_id("1", "doi")


@pytest.mark.parametrize("rest", ["a%0Ab", "a%20b", "%00", ".", "%20"])
def test_a_link_that_does_not_hold_a_whole_doi_is_refused(rest):
    """An escaped space or line break would split a request, or a line of the failure log."""
    raw = f"https://doi.org/10.1000/{rest}"
    assert parse_id(raw) is None
    assert parse_id(raw, "title") is None
