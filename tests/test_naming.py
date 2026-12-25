import hashlib
import threading

import pytest
from conftest import pdf_bytes

from pmcfetch.article import ArticleInfo
from pmcfetch.batch import FailureLog, Outcome, _named_path, download_many, download_one
from pmcfetch.errors import HTTPStatusError
from pmcfetch.manifest import CorpusRecord
from pmcfetch.naming import MAX_NAME_BYTES, FileNamer, NameTemplateError


def info(**kw):
    base = {"pmcid": "PMC1", "pmid": "7", "doi": "10.1000/a:b", "title": "Burn scars", "year": 2023}
    return ArticleInfo(**{**base, **kw})


def test_every_field_can_be_used():
    assert FileNamer("{year} {title} [{pmid}, {doi}] {pmcid}").stem(info()) == (
        "2023 Burn scars [7, 10.1000_a_b] PMC1"
    )


def test_missing_details_are_spelled_out():
    bare = info(pmid=None, doi=None, title=None, year=None)
    assert FileNamer("{year} {title} {pmid} {doi}").stem(bare) == "no-year untitled no-pmid no-doi"


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Drug trapping: (not) a matter of size?", "Drug trapping (not) a matter of size"),
        ("IL-6/TNF at 2:3 and/or <less>", "IL-6-TNF at 2-3 and-or less"),
        ('The "burn" | a\\b * c', "The burn a-b c"),
        ("line\nbreak\tand \x07bell\u200b \u202eflip", "line break and bell flip"),
        ("..hidden and trailing...", "hidden and trailing"),
        ("Cafe\u0301 \u03b2-Catenin", "Caf\u00e9 \u03b2-Catenin"),
        ("../../etc/passwd", "-..-etc-passwd"),
        ("???", "untitled"),
        ("glyph \ue000 and \u0378 unassigned", "glyph and unassigned"),
    ],
)
def test_titles_become_safe_file_names(title, expected):
    assert FileNamer("{title}").stem(info(title=title)) == expected


@pytest.mark.parametrize("title", ["word " * 100, "\u6f22" * 300, "x" * 500])
def test_long_titles_are_cut_but_ids_after_them_survive(title):
    stem = FileNamer("{title} {doi} {pmcid}").stem(info(title=title, doi="10.1000/" + "d" * 90))
    assert len(stem.encode()) <= MAX_NAME_BYTES
    assert stem.endswith("d PMC1")
    assert not FileNamer("{title}").stem(info(title="word " * 100)).endswith("wor")


def test_a_doi_cannot_put_odd_characters_in_a_name():
    assert FileNamer("{doi}").stem(info(doi="10.1000/a\x1a\udfff b")) == "10.1000_a_b"


def test_a_name_with_nothing_left_in_it_becomes_the_pmc_id():
    assert FileNamer("{title}").stem(info(title="...")) == "PMC1"


def test_a_pdf_extension_in_the_template_is_not_doubled():
    assert FileNamer("{pmcid}.PDF").stem(info()) == "PMC1"


@pytest.mark.parametrize(
    "template",
    ["", "paper", "{author}", "{title", "{title!r}", "{year:>9}", "{title.x}", "{}", "a/{title}", "{year}:"],
)
def test_bad_templates_are_rejected(template):
    with pytest.raises(NameTemplateError):
        FileNamer(template)


# ── naming files in a batch ───────────────────────────────────────────────

class Library:
    """A PdfSource with metadata; *titles* maps PMC id -> title. Each paper's PDF is distinct."""

    def __init__(self, titles, *, checksums=True):
        self.titles = titles
        self.checksums = checksums
        self.fetched = []
        self._lock = threading.Lock()

    @staticmethod
    def pdf(pmcid):
        return pdf_bytes(1500) + pmcid.encode()

    def metadata(self, pmcid):
        if pmcid not in self.titles:
            raise HTTPStatusError(404)
        md5 = hashlib.md5(self.pdf(pmcid)).hexdigest()
        url = f"s3://b/{pmcid}.pdf" + (f"?md5={md5}" if self.checksums else "")
        return {"pmcid": pmcid, "title": self.titles[pmcid], "pdf_url": url}

    def fetch_pdf(self, pmcid):
        with self._lock:
            self.fetched.append(pmcid)
        return self.pdf(pmcid)


BOTH_REVIEWS = {"Book Reviews.pdf": Library.pdf("PMC1"), "Book Reviews PMC2.pdf": Library.pdf("PMC2")}


def run(lib, out, ids, *, template="{title}", **kw):
    recs = [CorpusRecord(i, "ns") for i in ids]
    return download_many(recs, out, client=lib, workers=kw.pop("workers", 1), namer=FileNamer(template), **kw)


def on_disk(out):
    # macOS keeps "._" companion files on disks that cannot store its file attributes.
    return {p.name: p.read_bytes() for p in (out / "ns").iterdir() if not p.name.startswith("._")}


def test_files_are_named_from_the_template_and_skipped_next_time(tmp_path):
    lib = Library({"PMC1": "Burn scars", "PMC2": "Wounds"})
    assert run(lib, tmp_path, ["PMC1", "PMC2"]).downloaded == 2
    assert sorted(on_disk(tmp_path)) == ["Burn scars.pdf", "Wounds.pdf"]
    again = run(lib, tmp_path, ["PMC1", "PMC2"])
    assert (again.skipped, again.downloaded) == (2, 0)
    assert len(lib.fetched) == 2


def test_papers_sharing_a_title_each_keep_their_own_file(tmp_path):
    lib = Library({"PMC1": "Book Reviews", "PMC2": "Book reviews", "PMC3": "Book Reviews"})
    ids = ["PMC1", "PMC2", "PMC3"]
    run(lib, tmp_path, ids)
    files = on_disk(tmp_path)
    # Case differs only, which is the same file on macOS and Windows.
    assert sorted(files) == ["Book Reviews PMC3.pdf", "Book Reviews.pdf", "Book reviews PMC2.pdf"]
    assert sorted(files.values()) == sorted(lib.pdf(i) for i in ids)
    # Any order finds every paper again.
    assert run(lib, tmp_path, ids[::-1]).skipped == 3


def test_a_later_run_does_not_mistake_another_papers_file_for_its_own(tmp_path):
    lib = Library({"PMC1": "Book Reviews", "PMC2": "Book Reviews"})
    run(lib, tmp_path, ["PMC1"])
    for _ in range(2):
        report = run(lib, tmp_path, ["PMC2"])
    assert report.skipped == 1
    assert on_disk(tmp_path) == BOTH_REVIEWS


def test_overwrite_never_replaces_another_papers_file(tmp_path):
    lib = Library({"PMC1": "Book Reviews", "PMC2": "Book Reviews"})
    run(lib, tmp_path, ["PMC1"])
    assert run(lib, tmp_path, ["PMC2"], overwrite=True).downloaded == 1
    assert run(lib, tmp_path, ["PMC1"], overwrite=True).downloaded == 1
    assert on_disk(tmp_path) == BOTH_REVIEWS


def test_without_a_checksum_only_a_name_with_the_pmc_id_counts_as_the_paper(tmp_path):
    lib = Library({"PMC1": "Book Reviews", "PMC12": "Book Reviews"}, checksums=False)
    run(lib, tmp_path, ["PMC12", "PMC1"], template="{title} {pmcid}")
    assert run(lib, tmp_path, ["PMC1", "PMC12"], template="{title} {pmcid}").skipped == 2
    assert sorted(on_disk(tmp_path)) == ["Book Reviews PMC1.pdf", "Book Reviews PMC12.pdf"]


def test_a_longer_pmc_id_in_a_shared_title_is_not_taken_for_this_paper(tmp_path):
    lib = Library({"PMC1": "Reply to PMC12", "PMC3": "Reply to PMC12"})
    run(lib, tmp_path, ["PMC3"])
    assert run(lib, tmp_path, ["PMC1"]).downloaded == 1
    assert sorted(on_disk(tmp_path)) == ["Reply to PMC12 PMC1.pdf", "Reply to PMC12.pdf"]


def test_names_differing_only_in_case_are_one_claim(tmp_path):
    namer = FileNamer("{title}")
    assert namer.claim(tmp_path / "Burn Scars.pdf", "PMC1")
    assert namer.claim(tmp_path / "Burn Scars.pdf", "PMC1")
    assert not namer.claim(tmp_path / "burn scars.pdf", "PMC2")


def test_a_file_it_cannot_identify_is_left_alone(tmp_path):
    lib = Library({"PMC1": "Burn scars"})
    (tmp_path / "ns").mkdir()
    (tmp_path / "ns" / "Burn scars.pdf").write_bytes(b"%PDF my notes")
    assert run(lib, tmp_path, ["PMC1"]).downloaded == 1
    assert run(lib, tmp_path, ["PMC1"]).skipped == 1
    assert on_disk(tmp_path) == {"Burn scars.pdf": b"%PDF my notes", "Burn scars PMC1.pdf": lib.pdf("PMC1")}


def test_a_truncated_file_with_the_papers_own_id_is_replaced(tmp_path):
    lib = Library({"PMC1": "Burn scars"})
    (tmp_path / "ns").mkdir()
    (tmp_path / "ns" / "PMC1 Burn scars.pdf").write_bytes(b"%PDF")
    assert run(lib, tmp_path, ["PMC1"], template="{pmcid} {title}").downloaded == 1
    assert on_disk(tmp_path) == {"PMC1 Burn scars.pdf": lib.pdf("PMC1")}


def test_raising_the_size_limit_does_not_put_another_papers_file_at_risk(tmp_path):
    lib = Library({"PMC1": "Book Reviews", "PMC2": "Book Reviews"})
    run(lib, tmp_path, ["PMC1"])
    lib.pdf = lambda pmcid: pdf_bytes(9000) + pmcid.encode()  # PMC2's is larger than PMC1's
    assert run(lib, tmp_path, ["PMC2"], min_pdf_bytes=5000).downloaded == 1
    assert on_disk(tmp_path) == {
        "Book Reviews.pdf": Library.pdf("PMC1"),
        "Book Reviews PMC2.pdf": lib.pdf("PMC2"),
    }


def test_concurrent_papers_with_one_title_lose_nothing(tmp_path):
    ids = [f"PMC{i}" for i in range(1, 61)]
    lib = Library(dict.fromkeys(ids, "Editorial"))
    assert run(lib, tmp_path, ids, workers=16).downloaded == 60
    assert sorted(on_disk(tmp_path).values()) == sorted(lib.pdf(i) for i in ids)


class Overtaken(Library):
    """Another run saves *rival* under the shared name while this one is still downloading."""

    def __init__(self, titles, out, rival):
        super().__init__(titles)
        self.out, self.rival = out, rival

    def fetch_pdf(self, pmcid):
        name = f"{self.titles[self.rival]}.pdf"
        (self.out / "ns").mkdir(exist_ok=True)
        (self.out / "ns" / name).write_bytes(self.pdf(self.rival))
        return super().fetch_pdf(pmcid)


def test_a_file_another_run_just_saved_is_not_replaced(tmp_path):
    lib = Overtaken({"PMC1": "Book Reviews", "PMC2": "Book Reviews"}, tmp_path, rival="PMC1")
    report = run(lib, tmp_path, ["PMC2"])
    assert report.downloaded == 1
    assert report.results[0].path.name == "Book Reviews PMC2.pdf"
    assert on_disk(tmp_path) == BOTH_REVIEWS


def test_two_runs_saving_the_same_paper_keep_one_file(tmp_path):
    lib = Overtaken({"PMC1": "Burn scars"}, tmp_path, rival="PMC1")
    assert run(lib, tmp_path, ["PMC1"]).downloaded == 1
    assert on_disk(tmp_path) == {"Burn scars.pdf": lib.pdf("PMC1")}


@pytest.mark.parametrize("error", [OSError(45, "Not supported"), PermissionError(1, "Not permitted")])
def test_disks_without_hard_links_still_work(tmp_path, monkeypatch, error):
    def link(_src, _dst):
        raise error

    monkeypatch.setattr("pmcfetch.batch.os.link", link)
    lib = Library({"PMC1": "Book Reviews", "PMC2": "Book Reviews"})
    assert run(lib, tmp_path, ["PMC1", "PMC2"]).downloaded == 2
    assert on_disk(tmp_path) == BOTH_REVIEWS


def test_papers_in_one_run_never_choose_the_same_name(tmp_path):
    """Even before either file exists, when both are still downloading."""
    namer = FileNamer("{title}")
    chosen = [
        _named_path(tmp_path, info(pmcid=pmcid), namer, min_bytes=1000, verify_magic=True)[0].name
        for pmcid in ("PMC1", "PMC2", "PMC1")
    ]
    assert chosen == ["Burn scars.pdf", "Burn scars PMC2.pdf", "Burn scars.pdf"]


def test_metadata_failures_are_reported_like_download_failures(tmp_path):
    log = FailureLog(tmp_path / "failed.txt")
    namer = FileNamer("{title}")
    res = download_one(Library({}), CorpusRecord("PMC9"), tmp_path, namer=namer, failure_log=log)
    assert (res.outcome, res.reason) == (Outcome.FAILED, "HTTPStatusError: HTTP 404")
    assert "PMC9 | Reason: HTTPStatusError: HTTP 404" in log.path.read_text(encoding="utf-8")
