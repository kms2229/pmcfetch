# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/).

## [0.3.0] - 2026-12-24

### Added

- `pmcfetch download` accepts PubMed ids (`PMID:36915464`) and DOIs as well as
  PMC ids, in corpus files or typed on the command line
  (`pmcfetch download PMC10007932 10.1186/cc6800 --out pdfs/`). Ids with no copy
  in PMC count as failures and go to the failure log with the reason.
- `--id-type pmid` reads bare numbers as PubMed ids, and `--id-type title` reads
  lines as exact article titles. Bare numbers are still PMC ids by default. A
  title can also be marked `title:...`, as failure logs do.
- `--name TEMPLATE` for `download` and `search` names files from `{pmcid}`,
  `{pmid}`, `{doi}`, `{year}` and `{title}`. Papers that share a name each keep
  their own file.
- `pmcfetch info ID...` shows a paper's title, PubMed id, DOI, year, licence,
  retraction status and whether it has a PDF, with `--json` for scripts.
- From Python: `IdResolver`, `load_ids()`, `parse_id()`, `FileNamer`,
  `ArticleInfo` and `S3OpenAccessClient.info()`.

### Changed

- PubMed ids and DOIs in a corpus file are now downloaded instead of skipped. In
  Python they moved from `LoadResult.skipped` to the new `LoadResult.pending`,
  and `LoadResult.entries()` lists them with the records in corpus order.
- `pmcfetch namespaces` counts them too, and so does `--task-id`. In a corpus
  where a namespace holds only PubMed ids or DOIs, task numbers can shift; pass
  `--namespaces` to fix their order.

### Fixed

- `pmcfetch download` exits `2` when every entry in a corpus file is unusable. It
  used to say there was nothing to do and exit `0`. An empty file still does.
- A corpus file saved with a byte-order mark, as Excel and Notepad do, loads
  normally. A `.txt` list used to lose its first id.
- A corpus file that is not UTF-8 exits `2` with a message instead of a traceback.
- Output sent to a file on Windows no longer stops the run at a letter its
  encoding lacks. "β" is written as `\u03b2`.

## [0.2.1] - 2026-10-28

### Changed

- The README, which is also the PyPI page, now opens with the three things
  pmcfetch does: download papers by PMC id, search by keyword, and download
  all or some of the matches.

No code changes.

## [0.2.0] - 2026-10-28

### Added

- `pmcfetch search QUERY` shows how many open-access articles match a PMC
  search query, then downloads all of them or the first N. `--download N|all`
  answers without asking; in a terminal it asks. `--sort relevance|newest`
  picks which come first. `--save` writes the chosen ids to a corpus file for
  `pmcfetch download`; without `--download`, it saves every match and
  downloads none.
- `PMCSearch` does the same from Python: `summarize()` and `count()` for the
  match count, `ids()` and `records()` for the matches. Result sets above
  NCBI's 9,999-per-query cap are collected by splitting the query into PMC id
  ranges.
- `save_records()` writes records as a corpus file that `load_records()` reads
  back.

### Changed

- `--rps` now defaults to `0`, so downloads are not paced unless you ask. The
  PMC S3 bucket is not rate limited, and the Python API already defaulted to
  no pacing. `--rps 2` restores the old behaviour.

### Fixed

- `--json` now keeps stdout to the JSON summary alone. Progress lines go to
  stderr, and `--dry-run` and runs with nothing to download print JSON too.

## [0.1.1] - 2026-10-26

### Added

- This changelog, plus `Source` and `Changelog` links on the PyPI page.

No code changes.

## [0.1.0] - 2026-10-20

First release.

- `S3OpenAccessClient` fetches article PDFs from the PMC Open Access Subset
  bucket (`s3://pmc-oa-opendata`) over anonymous HTTPS. It resolves the latest
  article version, picks the article PDF over supplementary PDFs, and reads
  licence and retraction metadata.
- `download_many` and `pmcfetch download` run concurrent batches with resume,
  atomic writes, retries with jittered backoff and `Retry-After`, optional rate
  limiting, per-namespace folders, and a failure log that doubles as a retry
  list.
- `load_records` reads corpus JSON in several shapes, or a plain list of ids.
- `pmcfetch namespaces` summarises a corpus file, and `--task-id` (defaulting to
  `$SGE_TASK_ID`) selects a namespace in HPC array jobs.

[0.3.0]: https://github.com/kms2229/pmcfetch/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/kms2229/pmcfetch/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/kms2229/pmcfetch/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/kms2229/pmcfetch/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/kms2229/pmcfetch/releases/tag/v0.1.0
