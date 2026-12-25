import io
import json
import shlex
import sys

import pytest
from conftest import FakeESearch, FakeNCBI

import pmcfetch.cli as cli
from pmcfetch.article import ArticleInfo
from pmcfetch.batch import BatchReport, DownloadResult, Outcome
from pmcfetch.cli import _build_limiter, _build_parser, _resolve_namespace, main
from pmcfetch.manifest import load_records
from pmcfetch.ratelimit import MinIntervalLimiter, NullLimiter
from pmcfetch.s3source import ArticleNotInOASubsetError
from pmcfetch.search import PMCSearch

CORPUS = {
    "1": {"metadata": {"namespace": "cardiology"}},
    "2": {"metadata": {"namespace": "cardiology"}},
    "3": {"metadata": {"namespace": "virology"}},
}


@pytest.fixture
def corpus_file(tmp_path):
    p = tmp_path / "corpus.json"
    p.write_text(json.dumps(CORPUS), encoding="utf-8")
    return p


def test_namespaces_command_lists_counts(corpus_file, capsys):
    rc = main(["namespaces", "--corpus", str(corpus_file), "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"cardiology": 2, "virology": 1}


def test_dry_run_makes_no_requests_and_exits_clean(corpus_file, tmp_path, capsys):
    rc = main(
        [
            "download",
            "--corpus",
            str(corpus_file),
            "--out",
            str(tmp_path / "pdfs"),
            "--namespace",
            "cardiology",
            "--dry-run",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "namespace=cardiology n=2" in out
    assert "would fetch PMC1" in out
    assert not (tmp_path / "pdfs").exists()


def test_dry_run_json_lists_what_would_be_fetched(corpus_file, tmp_path, capsys):
    argv = ["download", "--corpus", str(corpus_file), "--out", str(tmp_path / "pdfs")]
    assert main(argv + ["--namespace", "cardiology", "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert (plan["total"], plan["dry_run"]) == (2, True)
    assert [a["pmcid"] for a in plan["would_fetch"]] == ["PMC1", "PMC2"]
    assert not (tmp_path / "pdfs").exists()


@pytest.fixture
def fake_downloads(monkeypatch):
    """The CLI's downloader swapped for one that reports progress like the real one."""
    seen = {"records": None}

    def _download_many(records, dest_root, progress=None, **kwargs):
        seen["records"] = list(records)
        seen["dest_root"] = dest_root
        results = [DownloadResult(r.pmcid, Outcome.DOWNLOADED) for r in records]
        for i, res in enumerate(results, 1):
            if progress:
                progress(res, i, len(results))
        return BatchReport(results)

    monkeypatch.setattr(cli, "download_many", _download_many)
    return seen


def test_download_json_keeps_progress_off_stdout(corpus_file, fake_downloads, tmp_path, capsys):
    assert main(["download", "--corpus", str(corpus_file), "--out", str(tmp_path), "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "namespace": "ALL",
        "total": 3,
        "downloaded": 3,
        "skipped": 0,
        "failed": 0,
    }
    assert "[3/3] ok" in captured.err


def test_download_json_with_nothing_to_fetch_still_prints_json(corpus_file, tmp_path, capsys):
    argv = ["download", "--corpus", str(corpus_file), "--out", str(tmp_path), "--namespace", "nephrology"]
    assert main(argv + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 0


def _args(**kw):
    base = {"namespace": None, "task_id": None, "namespaces": ""}
    base.update(kw)
    return type("A", (), base)()


def test_explicit_namespace_wins_over_task_id():
    assert _resolve_namespace(_args(namespace="virology", task_id=1), ["a", "b"]) == "virology"


def test_task_id_indexes_the_namespace_list():
    args = _args(task_id=2, namespaces="general,cardiology,immunology")
    assert _resolve_namespace(args, []) == "cardiology"


def test_task_id_falls_back_to_corpus_namespaces():
    assert _resolve_namespace(_args(task_id=1), ["virology", "cardiology"]) == "virology"


def test_sge_task_id_env_is_used_when_flag_absent(monkeypatch):
    monkeypatch.setenv("SGE_TASK_ID", "3")
    args = _args(namespaces="a,b,c")
    assert _resolve_namespace(args, []) == "c"


def test_out_of_range_task_id_is_an_error():
    from pmcfetch.errors import PMCFetchError

    with pytest.raises(PMCFetchError, match="out of range"):
        _resolve_namespace(_args(task_id=9, namespaces="a,b"), [])


def test_no_namespace_selector_means_all_records():
    assert _resolve_namespace(_args(), ["a", "b"]) is None


@pytest.mark.parametrize("argv", [["download", "--corpus", "c.json", "--out", "o"], ["search", "q"]])
def test_parser_defaults_match_documented_behaviour(argv):
    args = _build_parser().parse_args(argv)
    assert args.workers == 4
    assert args.rps == 0.0  # the S3 bucket is not rate limited, so no pacing unless asked
    assert isinstance(_build_limiter(args.rps, args.jitter), NullLimiter)
    assert args.retries == 4
    assert args.flat is False


def test_rps_zero_disables_pacing_even_with_the_default_jitter():
    args = _build_parser().parse_args(["download", "--corpus", "c", "--out", "o", "--rps", "0"])
    assert isinstance(_build_limiter(args.rps, args.jitter), NullLimiter)


def test_positive_rps_paces_with_jitter():
    limiter = _build_limiter(4.0, 0.1)
    assert isinstance(limiter, MinIntervalLimiter)
    assert (limiter.min_interval, limiter.jitter) == (0.25, 0.1)


def test_missing_corpus_is_a_clean_error(tmp_path, capsys):
    assert main(["namespaces", "--corpus", str(tmp_path / "nope.json")]) == 2
    assert "nope.json" in capsys.readouterr().err


def test_malformed_corpus_is_a_clean_error(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert main(["namespaces", "--corpus", str(bad)]) == 2
    assert "not valid JSON" in capsys.readouterr().err


@pytest.fixture
def search_cli(monkeypatch, fake_downloads):
    """`pmcfetch search` wired to a fake NCBI and a fake downloader; records what each saw."""
    seen = fake_downloads
    seen["search_kwargs"] = None
    fake = FakeESearch([11, 22, 33, 44, 55])

    def _search(**kwargs):
        seen["search_kwargs"] = kwargs
        return PMCSearch(http_get=fake, limiter=NullLimiter(), sleep=lambda s: None)

    monkeypatch.setattr(cli, "PMCSearch", _search)
    monkeypatch.setattr(cli, "_interactive", lambda: False)
    return seen


def test_search_alone_only_reports_the_count(search_cli, capsys):
    assert main(["search", "burn scar"]) == 0
    out = capsys.readouterr().out
    assert "5 open-access article(s) match 'burn scar'" in out
    assert "--download N" in out
    assert search_cli["records"] is None


def test_search_download_n_fetches_the_first_n(search_cli, tmp_path, capsys):
    rc = main(["search", "burn", "--download", "2", "--out", str(tmp_path), "--json"])
    assert rc == 0
    assert len(search_cli["records"]) == 2
    captured = capsys.readouterr()
    summary = json.loads(captured.out)  # progress lines must not leak into the JSON
    assert (summary["query"], summary["matches"], summary["downloaded"]) == ("burn", 5, 2)
    assert "[2/2] ok" in captured.err


def test_search_download_all_and_save(search_cli, tmp_path):
    saved = tmp_path / "corpus.json"
    args = ["search", "burn", "--download", "all", "--out", str(tmp_path), "--namespace", "burns"]
    assert main(args + ["--save", str(saved)]) == 0
    assert len(search_cli["records"]) == 5
    loaded = load_records(saved)
    assert sorted(r.pmcid for r in loaded.records) == ["PMC11", "PMC22", "PMC33", "PMC44", "PMC55"]
    assert {r.namespace for r in loaded.records} == {"burns"}


def test_search_save_without_download_saves_every_match_and_downloads_none(search_cli, tmp_path, capsys):
    saved = tmp_path / "burns.json"
    assert main(["search", "burn", "--namespace", "burns", "--save", str(saved)]) == 0
    assert search_cli["records"] is None
    loaded = load_records(saved)
    assert sorted(r.pmcid for r in loaded.records) == ["PMC11", "PMC22", "PMC33", "PMC44", "PMC55"]
    assert {r.namespace for r in loaded.records} == {"burns"}
    out = capsys.readouterr().out
    assert "pmcfetch download --corpus" in out and str(saved) in out


def test_search_save_without_download_does_not_ask(search_cli, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked how many to download"))
    assert main(["search", "burn", "--save", str(tmp_path / "ids.json")]) == 0
    assert search_cli["records"] is None
    assert len(load_records(tmp_path / "ids.json").records) == 5


def test_search_save_writes_a_file_even_with_no_matches(search_cli, monkeypatch, tmp_path, capsys):
    empty = FakeESearch([])
    monkeypatch.setattr(
        cli, "PMCSearch", lambda **kw: PMCSearch(http_get=empty, limiter=NullLimiter(), sleep=lambda s: None)
    )
    saved = tmp_path / "ids.json"
    assert main(["search", "nothing", "--save", str(saved), "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert (info["matches"], info["saved"]) == (0, 0)
    assert len(load_records(saved).records) == 0


def test_search_asks_how_many_in_a_terminal(search_cli, monkeypatch, tmp_path):
    answers = iter(["lots", "3"])
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert main(["search", "burn", "--out", str(tmp_path)]) == 0
    assert len(search_cli["records"]) == 3


def test_search_prompt_enter_downloads_nothing(search_cli, monkeypatch):
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert main(["search", "burn"]) == 0
    assert search_cli["records"] is None


def test_search_reads_ncbi_credentials_from_the_environment(search_cli, monkeypatch):
    monkeypatch.setenv("NCBI_API_KEY", "envkey")
    monkeypatch.setenv("NCBI_EMAIL", "me@example.org")
    main(["search", "burn"])
    assert search_cli["search_kwargs"]["api_key"] == "envkey"
    assert search_cli["search_kwargs"]["email"] == "me@example.org"


@pytest.mark.parametrize("text, expected", [("all", "all"), ("ALL", "all"), ("1,000", 1000), ("0", 0)])
def test_download_amounts(text, expected):
    args = _build_parser().parse_args(["search", "q", "--download", text])
    assert args.download == expected


@pytest.mark.parametrize("text", ["-1", "some", ""])
def test_bad_download_amounts_are_rejected(text):
    with pytest.raises(SystemExit) as exc:
        _build_parser().parse_args(["search", "q", "--download", text])
    assert exc.value.code == 2


# ── PubMed ids, DOIs and titles ───────────────────────────────────────────

@pytest.fixture
def ncbi(monkeypatch, fake_downloads):
    """Id lookups answered by a fake NCBI, downloads by the fake downloader."""
    fake = FakeNCBI(
        pmids={"7": "PMC70"},
        dois={"10.1000/x": "PMC80", "10.1000/seven": "PMC70"},
        titles={90: "Burn scars"},
    )
    fake.settings = []

    def _search(**kwargs):
        fake.settings.append(kwargs)
        return PMCSearch(http_get=fake, limiter=NullLimiter(), sleep=lambda s: None, retries=0)

    monkeypatch.setattr(cli, "PMCSearch", _search)
    fake.downloads = fake_downloads
    return fake


def test_download_ids_from_the_command_line(ncbi, tmp_path, capsys):
    argv = ["download", "PMC1", "PMID:7", "https://doi.org/10.1000/X", "--out", str(tmp_path)]
    assert main(argv) == 0
    assert [(r.pmcid, r.namespace) for r in ncbi.downloads["records"]] == [
        ("PMC1", "general"),
        ("PMC70", "general"),
        ("PMC80", "general"),
    ]
    out = capsys.readouterr().out
    assert "[2/3] ok   PMC70 (PMID:7)" in out  # says which id it came from
    assert "found a PMC id for 2 of 2 id(s)" in out


def test_namespace_names_the_folder_for_command_line_ids(ncbi, monkeypatch, tmp_path):
    monkeypatch.setenv("SGE_TASK_ID", "4")  # only picks from a corpus
    assert main(["download", "1", "PMID:7", "--namespace", "burns", "--out", str(tmp_path)]) == 0
    assert {r.namespace for r in ncbi.downloads["records"]} == {"burns"}


def test_pmc_ids_alone_never_ask_ncbi(ncbi, tmp_path):
    assert main(["download", "10007932", "PMC2", "--out", str(tmp_path)]) == 0
    assert [r.pmcid for r in ncbi.downloads["records"]] == ["PMC10007932", "PMC2"]
    assert ncbi.calls == [] and ncbi.settings == []


def test_ids_outside_pmc_fail_the_run_and_are_logged(ncbi, tmp_path, capsys):
    corpus, log = tmp_path / "ids.txt", tmp_path / "failed.txt"
    corpus.write_text("PMID:8\nPMC1\n10.1000/none\n", encoding="utf-8")
    argv = ["download", "--corpus", str(corpus), "--out", str(tmp_path), "--failed-log", str(log), "--json"]
    assert main(argv) == 1
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert (summary["total"], summary["downloaded"], summary["failed"]) == (3, 1, 2)
    assert "[1/3] FAIL PMID:8  IdLookup: Identifier not found in PMC" in captured.err
    assert "[3/3] ok   PMC1" in captured.err
    assert [str(e.id) for e in load_records(log).pending] == ["PMID:8", "10.1000/none"]


def test_a_run_where_no_id_is_in_pmc_still_fails(ncbi, tmp_path):
    assert main(["download", "PMID:8", "--out", str(tmp_path)]) == 1


def test_id_type_reads_bare_numbers_as_pmids_and_text_as_titles(ncbi, tmp_path):
    corpus = tmp_path / "ids.txt"
    corpus.write_text("7\n", encoding="utf-8")
    argv = ["download", "--corpus", str(corpus), "--out", str(tmp_path), "--id-type"]
    assert main(argv + ["pmid"]) == 0
    assert [r.pmcid for r in ncbi.downloads["records"]] == ["PMC70"]
    assert main(["download", "Burn scars", "--id-type", "title", "--out", str(tmp_path)]) == 0
    assert [r.pmcid for r in ncbi.downloads["records"]] == ["PMC90"]


def test_limit_and_namespace_apply_before_the_lookup(ncbi, tmp_path):
    corpus = tmp_path / "c.json"
    corpus.write_text(
        json.dumps(
            {
                "PMID:7": {"namespace": "burns"},
                "PMID:8": {"namespace": "other"},
                "10.1000/x": {"namespace": "burns"},
                "10.1000/none": {"namespace": "burns"},
            }
        ),
        encoding="utf-8",
    )
    argv = ["download", "--corpus", str(corpus), "--out", str(tmp_path)]
    assert main(argv + ["--namespace", "burns", "--limit", "2"]) == 0
    assert [c["ids"] for c in ncbi.calls] == ["7", "10.1000/x"]


def test_dry_run_and_namespaces_count_ids_without_looking_them_up(ncbi, tmp_path, capsys):
    corpus = tmp_path / "ids.json"
    corpus.write_text(json.dumps(["PMC1", "PMID:7"]), encoding="utf-8")
    argv = ["download", "--corpus", str(corpus), "--out", str(tmp_path / "o"), "--dry-run"]
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert "would fetch PMC1" in out and "would look up PMID:7" in out
    assert main(argv + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["would_fetch"] == [
        {"pmcid": "PMC1", "namespace": "general"},
        {"pmcid": None, "lookup": "PMID:7", "namespace": "general"},
    ]
    assert main(["namespaces", "--corpus", str(corpus), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"general": 2}
    assert ncbi.calls == []


def test_download_passes_ncbi_settings_on(ncbi, monkeypatch, tmp_path):
    monkeypatch.setenv("NCBI_EMAIL", "me@example.org")
    main(["download", "PMID:7", "--api-key", "k3y", "--out", str(tmp_path)])
    assert (ncbi.settings[0]["email"], ncbi.settings[0]["api_key"]) == ("me@example.org", "k3y")


@pytest.mark.parametrize(
    "argv,message",
    [
        (["download", "--out", "o"], "either ids or --corpus"),
        (["download", "PMC1", "--corpus", "c.json", "--out", "o"], "not both"),
        (["download", "PMC1", "burn scars", "--out", "o"], "'burn scars'"),
        (["download", "PMC1", "--task-id", "2", "--out", "o"], "needs --corpus"),
        (["info", "burn scars"], "--id-type title"),
    ],
)
def test_unusable_command_line_ids_are_a_clean_error(ncbi, argv, message, capsys):
    assert main(argv) == 2
    assert message in capsys.readouterr().err
    assert ncbi.downloads["records"] is None


@pytest.mark.parametrize("encoding", ["utf-16", "cp1252"])
def test_a_corpus_that_is_not_utf8_is_a_clean_error(tmp_path, capsys, encoding):
    corpus = tmp_path / "titles.txt"
    corpus.write_text("Caf\u00e9 au lait spots\n", encoding=encoding)
    assert main(["download", "--corpus", str(corpus), "--id-type", "title", "--out", str(tmp_path)]) == 2
    assert "not UTF-8" in capsys.readouterr().err


def test_a_corpus_with_no_usable_id_is_an_error_not_a_quiet_success(tmp_path, capsys):
    corpus = tmp_path / "titles.txt"
    corpus.write_text("Burn scars\nWounds\n", encoding="utf-8")
    assert main(["download", "--corpus", str(corpus), "--out", str(tmp_path), "--quiet"]) == 2
    assert "no usable ids" in capsys.readouterr().err
    corpus.write_text("--- Failed Downloads Log ---\n", encoding="utf-8")  # nothing left to retry
    assert main(["download", "--corpus", str(corpus), "--out", str(tmp_path)]) == 0


# ── file names and info ───────────────────────────────────────────────────

def test_name_reaches_the_downloader_from_both_commands(monkeypatch, search_cli, tmp_path):
    names = []
    real = cli.download_many
    monkeypatch.setattr(cli, "download_many", lambda *a, namer, **kw: names.append(namer) or real(*a, **kw))
    main(["download", "PMC1", "--out", str(tmp_path), "--name", "{year} {title}"])
    main(["search", "burn", "--download", "1", "--out", str(tmp_path), "--name", "{pmid}"])
    main(["download", "PMC1", "--out", str(tmp_path)])
    assert [n and n.template for n in names] == ["{year} {title}", "{pmid}", None]


def test_name_is_part_of_the_suggested_download_command(search_cli, tmp_path, capsys):
    main(["search", "burn", "--save", str(tmp_path / "ids.json"), "--name", "{year} {title}"])
    suggested = capsys.readouterr().out.split("to download them: ")[1]
    args = _build_parser().parse_args(shlex.split(suggested)[1:])
    assert (args.corpus, args.name.template) == (str(tmp_path / "ids.json"), "{year} {title}")


def test_progress_shows_the_file_name_even_where_the_output_cannot(monkeypatch, tmp_path):
    """Redirected output on Windows is often cp1252, which has no Greek letters."""

    def _download_many(records, dest_root, progress, **kwargs):
        res = DownloadResult("PMC1", Outcome.DOWNLOADED, path=dest_root / "\u03b2-Catenin caf\u00e9.pdf")
        progress(res, 1, 1)
        return BatchReport([res])

    monkeypatch.setattr(cli, "download_many", _download_many)
    out = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(out, encoding="cp1252", write_through=True))
    assert main(["download", "PMC1", "--out", str(tmp_path), "--name", "{title}"]) == 0
    assert "[1/1] ok   PMC1  \\u03b2-Catenin caf\u00e9.pdf" in out.getvalue().decode("cp1252")


def test_a_bad_name_template_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["download", "PMC1", "--out", "o", "--name", "{author}"])
    assert exc.value.code == 2
    assert "{title}" in capsys.readouterr().err


@pytest.fixture
def bucket(monkeypatch, ncbi):
    """`pmcfetch info` reading from a bucket that holds PMC1 (retracted) and PMC70 (no PDF)."""
    held = {
        "PMC1": ArticleInfo("PMC1", 1, "11", "10.1000/one", "Burn scars", 2023, None, "CC BY", True, True),
        "PMC70": ArticleInfo("PMC70", 1, "7", None, "Wounds"),
    }

    def info(self, pmcid):
        if pmcid not in held:
            raise ArticleNotInOASubsetError(f"{pmcid} is not in the PMC Open Access Subset")
        return held[pmcid]

    monkeypatch.setattr("pmcfetch.s3source.S3OpenAccessClient.info", info)
    return held


def test_info_prints_the_details(bucket, capsys):
    assert main(["info", "PMC1", "PMID:7"]) == 0
    out = capsys.readouterr().out
    first, second = out.split("PMC70\n")
    assert first.startswith("PMC1\n")
    for row in ("title:     Burn scars", "year:      2023", "licence:   CC BY", "retracted: YES"):
        assert row in first
    assert "PDF:       yes" in first
    for row in ("DOI:       none", "year:      unknown", "retracted: no", "PDF:       no"):
        assert row in second


def test_info_json_has_one_object_per_article_and_fails_when_one_does(bucket, capsys):
    assert main(["info", "doi:10.1000/SEVEN", "PMID:8", "5", "PMC1", "pmc1", "--json"]) == 1
    rows = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in rows] == ["doi:10.1000/SEVEN", "PMID:8", "5", "PMC1"]  # as typed
    assert (rows[0]["pmcid"], rows[0]["has_pdf"]) == ("PMC70", False)
    assert rows[1]["error"] == "Identifier not found in PMC"
    assert "not in the PMC Open Access Subset" in rows[2]["error"]
    assert (rows[3]["is_retracted"], rows[3]["license_code"]) == (True, "CC BY")


@pytest.mark.parametrize(
    "flagged,title,shown",
    [
        (True, "Burn scars", "YES"),
        (False, "RETRACTED ARTICLE: Burn scars", "not flagged by PMC, but the title says so"),
        (False, "[Retracted] Burn scars", "not flagged by PMC, but the title says so"),
        (False, "Why retracted papers are still cited", "no"),
    ],
)
def test_info_does_not_deny_a_retraction_the_title_announces(bucket, capsys, flagged, title, shown):
    bucket["PMC1"] = ArticleInfo("PMC1", title=title, is_retracted=flagged)
    assert main(["info", "PMC1"]) == 0
    assert f"retracted: {shown}\n" in capsys.readouterr().out


def test_info_survives_metadata_it_cannot_read(monkeypatch, ncbi, capsys):
    def metadata(self, pmcid):
        return ["not", "a", "dict"] if pmcid == "PMC1" else {"pmcid": pmcid, "title": "Wounds"}

    monkeypatch.setattr("pmcfetch.s3source.S3OpenAccessClient.metadata", metadata)
    assert main(["info", "PMC1", "PMC2"]) == 1
    captured = capsys.readouterr()
    assert "PMC1: unreadable metadata" in captured.err
    assert "Wounds" in captured.out
