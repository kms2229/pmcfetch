"""Read corpus JSON files into a uniform record stream.

Three JSON shapes are supported, matching what corpus tooling commonly emits:

* assignment map -- ``{"<id>": {"metadata": {"namespace": "cardiology"}}}``
* full-text dump  -- ``{"<id>": "<full text>"}``
* extraction out  -- ``{"pmc10007932": {"paper_id": ..., "sections": [...]}}``

A plain JSON array of ids and a newline-delimited ``.txt`` id list also work.
Ids may be PMC ids, ``PMID:<n>``, DOIs or ``title:<title>``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any, Iterable, Iterator

from pmcfetch.ids import ArticleId, parse_id, try_normalize_pmcid

DEFAULT_NAMESPACE = "general"

# UTF-8, with or without the byte-order mark that Excel and Notepad put first.
_ENCODING = "utf-8-sig"


@dataclass(frozen=True)
class CorpusRecord:
    """One downloadable article."""

    pmcid: str
    namespace: str = DEFAULT_NAMESPACE
    source_key: str = ""


@dataclass(frozen=True)
class PendingRecord:
    """An article known by PubMed id, DOI or title, whose PMC id must be looked up."""

    id: ArticleId
    namespace: str = DEFAULT_NAMESPACE
    source_key: str = ""
    #: Place among all the usable ids in the corpus, counting from 0.
    position: int = 0


@dataclass
class LoadResult:
    """Records, ids still to be looked up, and the keys that are neither."""

    records: list[CorpusRecord] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    pending: list[PendingRecord] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.records)

    @property
    def namespaces(self) -> dict[str, list[str]]:
        """``{namespace: [pmcid, ...]}`` preserving first-seen order."""
        out: dict[str, list[str]] = {}
        for rec in self.records:
            out.setdefault(rec.namespace, []).append(rec.pmcid)
        return out

    def for_namespace(self, namespace: str | None) -> list[CorpusRecord]:
        """Records in *namespace*; all records when *namespace* is falsy."""
        if not namespace:
            return list(self.records)
        want = str(namespace).strip()
        return [r for r in self.records if r.namespace == want]

    def entries(self, namespace: str | None = None) -> list[CorpusRecord | PendingRecord]:
        """``records`` and ``pending`` together, in corpus order, for :class:`pmcfetch.IdResolver`."""
        merged: list[CorpusRecord | PendingRecord] = []
        records = iter(self.records)
        for item in self.pending:
            merged.extend(islice(records, item.position - len(merged)))
            merged.append(item)
        merged.extend(records)
        want = str(namespace or "").strip()
        return [e for e in merged if e.namespace == want] if want else merged


def _namespace_of(value: Any, default: str) -> str:
    """Pull ``metadata.namespace`` (or a top-level ``namespace``) from a record."""
    if not isinstance(value, dict):
        return default
    meta = value.get("metadata")
    if isinstance(meta, dict):
        ns = str(meta.get("namespace") or "").strip()
        if ns:
            return ns
    ns = str(value.get("namespace") or "").strip()
    return ns or default


def iter_records(data: Any, *, default_namespace: str = DEFAULT_NAMESPACE) -> Iterator[CorpusRecord]:
    """Yield :class:`CorpusRecord` for every recognisable PMC id in *data*."""
    if isinstance(data, dict):
        items: Iterable[tuple[Any, Any]] = data.items()
    elif isinstance(data, list):
        items = ((x, None) for x in data)
    else:
        return

    for key, value in items:
        pmcid = try_normalize_pmcid(key)
        if pmcid is None:
            continue
        yield CorpusRecord(
            pmcid=pmcid,
            namespace=_namespace_of(value, default_namespace),
            source_key=str(key),
        )


def _collect(items: Iterable[tuple[Any, str, str]], id_type: str) -> LoadResult:
    """Sort ``(id, namespace, source key)`` items into records, pending lookups and skips."""
    result = LoadResult()
    seen: set[ArticleId] = set()
    for raw, namespace, source_key in items:
        ref = parse_id(raw, id_type)
        if ref is None:
            result.skipped.append(source_key)
        elif ref not in seen:
            seen.add(ref)
            if ref.kind == "pmcid":
                result.records.append(CorpusRecord(ref.value, namespace, source_key))
            else:
                position = len(result.records) + len(result.pending)
                result.pending.append(PendingRecord(ref, namespace, source_key, position))
    return result


def load_records(
    path: str | Path,
    *,
    default_namespace: str = DEFAULT_NAMESPACE,
    id_type: str = "pmcid",
) -> LoadResult:
    """Load a corpus file into a :class:`LoadResult`. Makes no requests.

    ``.txt`` inputs are treated as newline-delimited id lists; anything else is
    parsed as JSON. Unparseable keys are collected in ``skipped`` rather than
    raising, so one bad key does not abort a 20k-paper batch.

    PubMed ids (``PMID:36915464``), DOIs and titles (``title:Burn scars``) land in
    ``pending``, for :class:`pmcfetch.IdResolver` to look up. *id_type* says how to
    read keys that do not say what they are: ``"pmid"`` makes bare numbers PubMed
    ids instead of PMC ids, and ``"title"`` makes any other text a title.
    """
    p = Path(path).expanduser()
    if p.suffix.lower() == ".txt":
        return _load_id_list(p, default_namespace=default_namespace, id_type=id_type)

    data = json.loads(p.read_text(encoding=_ENCODING))
    if isinstance(data, dict):
        items = [(k, _namespace_of(v, default_namespace), str(k)) for k, v in data.items()]
    elif isinstance(data, list):
        items = [(k, default_namespace, str(k)) for k in data]
    else:
        items = []
    return _collect(items, id_type)


def load_ids(
    ids: Iterable[Any],
    *,
    default_namespace: str = DEFAULT_NAMESPACE,
    id_type: str = "pmcid",
) -> LoadResult:
    """:func:`load_records` for ids already in memory."""
    if isinstance(ids, str):  # one id, not a sequence of characters
        ids = [ids]
    return _collect(((raw, default_namespace, str(raw)) for raw in ids), id_type)


def _load_id_list(path: Path, *, default_namespace: str, id_type: str) -> LoadResult:
    items = []
    for line in path.read_text(encoding=_ENCODING).splitlines():
        s = line.strip()
        if id_type == "title":  # a title can start with "#" ("#MeToo in ..."), so be stricter
            ignored = s == "#" or s.startswith("# ") or (s.startswith("---") and s.endswith("---"))
        else:
            ignored = s.startswith(("#", "---"))
        if not s or ignored:
            continue
        # tolerate "PMC123 | Reason: ..." lines, so a failure log works as input
        token = s.split("|", 1)[0].strip()
        ref = parse_id(token, id_type)
        if ref is not None and ref.kind == "title":  # a title may contain "|" itself
            token = s.split(" | Reason:", 1)[0].strip()
        items.append((token, default_namespace, s))
    return _collect(items, id_type)


def save_records(records: Iterable[CorpusRecord], path: str | Path) -> Path:
    """Write *records* as an assignment-map corpus file that :func:`load_records` reads back."""
    p = Path(path).expanduser()
    data = {r.pmcid: {"metadata": {"namespace": r.namespace}} for r in records}
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    return p


__all__ = [
    "DEFAULT_NAMESPACE",
    "CorpusRecord",
    "LoadResult",
    "PendingRecord",
    "iter_records",
    "load_ids",
    "load_records",
    "save_records",
]
