import json

import pytest

from pmcfetch.ids import ID_TYPES, ArticleId
from pmcfetch.manifest import CorpusRecord, PendingRecord, load_ids, load_records, save_records

ASSIGNMENTS = {
    "10007932": {"metadata": {"namespace": "cardiology"}},
    "10011620": {"metadata": {"namespace": "cardiology"}},
    "10017269": {"metadata": {"namespace": "neurology"}},
    "not-a-pmcid": {"metadata": {"namespace": "neurology"}},
}

FULL_TEXT = {"11273038": "1. Introduction ...", "11270198": "Abstract ..."}

EXTRACTED = {
    "pmc10007932": {"paper_id": "pmc10007932", "sections": []},
    "pmc10011620": {"paper_id": "pmc10011620", "sections": []},
}


def write(tmp_path, name, obj):
    p = tmp_path / name
    p.write_text(json.dumps(obj), encoding="utf-8")
    return p


def test_reads_assignment_shape_with_namespaces(tmp_path):
    loaded = load_records(write(tmp_path, "assignments.json", ASSIGNMENTS))
    assert loaded.namespaces == {
        "cardiology": ["PMC10007932", "PMC10011620"],
        "neurology": ["PMC10017269"],
    }
    assert loaded.skipped == ["not-a-pmcid"]


def test_reads_flat_full_text_shape(tmp_path):
    loaded = load_records(write(tmp_path, "full_text.json", FULL_TEXT))
    assert [r.pmcid for r in loaded.records] == ["PMC11273038", "PMC11270198"]
    assert all(r.namespace == "general" for r in loaded.records)


def test_reads_extracted_corpus_lowercase_keys(tmp_path):
    loaded = load_records(write(tmp_path, "extracted.json", EXTRACTED))
    assert [r.pmcid for r in loaded.records] == ["PMC10007932", "PMC10011620"]


def test_reads_plain_json_array(tmp_path):
    loaded = load_records(write(tmp_path, "ids.json", ["PMC1", "2", "junk"]))
    assert [r.pmcid for r in loaded.records] == ["PMC1", "PMC2"]
    assert loaded.skipped == ["junk"]


def test_reads_its_own_failure_log(tmp_path):
    p = tmp_path / "failed.txt"
    p.write_text(
        "--- Failed Downloads Log ---\n"
        "PMC10007932 | Reason: HTTPStatusError: HTTP 404\n"
        "PMC10011620 | Reason: NotAPDFError: response body is not a PDF\n"
        "\n",
        encoding="utf-8",
    )
    loaded = load_records(p)
    assert [r.pmcid for r in loaded.records] == ["PMC10007932", "PMC10011620"]


def test_duplicate_ids_are_collapsed(tmp_path):
    loaded = load_records(write(tmp_path, "dupes.json", ["PMC1", "pmc1", "1"]))
    assert [r.pmcid for r in loaded.records] == ["PMC1"]


def test_for_namespace_filters_and_none_returns_all(tmp_path):
    loaded = load_records(write(tmp_path, "assignments.json", ASSIGNMENTS))
    assert [r.pmcid for r in loaded.for_namespace("neurology")] == ["PMC10017269"]
    assert len(loaded.for_namespace(None)) == 3


def test_namespace_falls_back_to_top_level_key(tmp_path):
    loaded = load_records(write(tmp_path, "x.json", {"1": {"namespace": "virology"}}))
    assert loaded.records == [
        CorpusRecord(pmcid="PMC1", namespace="virology", source_key="1")
    ]


def test_saved_records_load_back_with_their_namespaces(tmp_path):
    records = [CorpusRecord("PMC2", "burns"), CorpusRecord("PMC1", "burns"), CorpusRecord("PMC3")]
    path = save_records(records, tmp_path / "sub" / "corpus.json")
    loaded = load_records(path)
    assert [(r.pmcid, r.namespace) for r in loaded.records] == [
        ("PMC2", "burns"),
        ("PMC1", "burns"),
        ("PMC3", "general"),
    ]
    assert loaded.skipped == []


def test_pmids_and_dois_wait_for_a_lookup_in_corpus_order(tmp_path):
    corpus = {
        "PMID:7": {"metadata": {"namespace": "burns"}},
        "1": {"metadata": {"namespace": "burns"}},
        "junk": {},
        "10.1000/X": {},
        "2": {"metadata": {"namespace": "burns"}},
        "doi:10.1000/x": {},
    }
    loaded = load_records(write(tmp_path, "mixed.json", corpus))
    assert [r.pmcid for r in loaded.records] == ["PMC1", "PMC2"]
    assert loaded.skipped == ["junk"]
    assert [p.id for p in loaded.pending] == [ArticleId("pmid", "7"), ArticleId("doi", "10.1000/x")]

    def shown(entries):
        return [str(e.id) if isinstance(e, PendingRecord) else e.pmcid for e in entries]

    assert shown(loaded.entries()) == ["PMID:7", "PMC1", "10.1000/x", "PMC2"]
    assert shown(loaded.entries("burns")) == ["PMID:7", "PMC1", "PMC2"]


def test_id_type_applies_to_a_whole_text_file(tmp_path):
    p = tmp_path / "ids.txt"
    p.write_text("# my list\n7\nPMC1\n", encoding="utf-8")
    assert [r.pmcid for r in load_records(p).records] == ["PMC7", "PMC1"]
    as_pmids = load_records(p, id_type="pmid")
    assert [e.id for e in as_pmids.pending] == [ArticleId("pmid", "7")]
    assert [r.pmcid for r in as_pmids.records] == ["PMC1"]


@pytest.mark.parametrize("id_type", ID_TYPES)
def test_a_failure_log_with_looked_up_ids_reads_back(tmp_path, id_type):
    p = tmp_path / "failed.txt"
    p.write_text(
        "--- Failed Downloads Log ---\n"
        "PMID:7 | Reason: IdLookup: Identifier not found in PMC\n"
        "10.1000/x | Reason: IdLookup: HTTP 503\n"
        "title:A | B testing | Reason: IdLookup: 2 articles in PMC have this title: PMC1, PMC2\n"
        "title:1984 | Reason: IdLookup: HTTP 503\n"
        "PMC1 | Reason: HTTPStatusError: HTTP 404\n",
        encoding="utf-8",
    )
    loaded = load_records(p, id_type=id_type)
    assert [str(e.id) for e in loaded.pending] == ["PMID:7", "10.1000/x", "title:A | B testing", "title:1984"]
    assert [r.pmcid for r in loaded.records] == ["PMC1"]


def test_titles_that_look_like_comments_are_kept(tmp_path):
    p = tmp_path / "titles.txt"
    p.write_text(
        "--- Failed Downloads Log ---\n# my list\n#\n\n"
        "#MeToo - a concern for general practice?\n--- and other dashes\nA | B testing\n",
        encoding="utf-8",
    )
    titles = ["#MeToo - a concern for general practice?", "--- and other dashes", "A | B testing"]
    assert [e.id.value for e in load_records(p, id_type="title").pending] == titles


def test_notes_after_a_bar_are_not_part_of_an_id(tmp_path):
    p = tmp_path / "ids.txt"
    p.write_text("PMC5|first\n10.1000/x|second\nPMID:7 | third | fourth\njunk | PMC6\n", encoding="utf-8")
    for id_type in ID_TYPES[:2]:
        loaded = load_records(p, id_type=id_type)
        assert [r.pmcid for r in loaded.records] == ["PMC5"]
        assert [str(e.id) for e in loaded.pending] == ["10.1000/x", "PMID:7"]
        assert loaded.skipped == ["junk | PMC6"]


def test_one_id_is_not_read_letter_by_letter():
    assert [r.pmcid for r in load_ids("PMC10007932").records] == ["PMC10007932"]


def test_load_ids_takes_ids_from_memory():
    loaded = load_ids(["PMC1", 2, "PMID:3", "??"], default_namespace="burns")
    assert [(r.pmcid, r.namespace) for r in loaded.records] == [("PMC1", "burns"), ("PMC2", "burns")]
    assert [(str(e.id), e.namespace) for e in loaded.pending] == [("PMID:3", "burns")]
    assert loaded.skipped == ["??"]


@pytest.mark.parametrize("name,text", [("ids.txt", "PMC1\nPMC2\n"), ("ids.json", '["PMC1", "PMC2"]')])
def test_a_byte_order_mark_does_not_hide_the_first_id(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8-sig")
    assert [r.pmcid for r in load_records(p).records] == ["PMC1", "PMC2"]
