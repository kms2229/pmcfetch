"""Turn PubMed ids, DOIs and titles into PMC ids, via NCBI.

PubMed ids and DOIs go to NCBI's ID Converter, up to 200 per request and one id
type per request.

Titles go to ESearch one at a time. It finds titles that *contain* the words, so
"Cancer statistics, 2023" also finds "Release notice - Canadian Cancer Statistics
2023". The titles found are therefore read back with ESummary and compared with the
one asked for.

DOIs never go to ESearch: it treats ``"<doi>"[doi]`` as a search of all fields,
so it also returns papers that merely cite the DOI.
"""

from __future__ import annotations

import difflib
import html
import json
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator, Sequence

from pmcfetch.errors import DownloadError, HTTPStatusError, SearchError, TransportError
from pmcfetch.ids import ArticleId, try_normalize_pmcid
from pmcfetch.manifest import CorpusRecord, PendingRecord
from pmcfetch.ratelimit import MinIntervalLimiter
from pmcfetch.search import PMCSearch

IDCONV_URL = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
ESUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"

#: The ID Converter rejects a request with more ids than this.
MAX_IDS_PER_REQUEST = 200

#: It also answers HTTP 414 somewhere above 13,000 characters of URL, which 200
#: long DOIs can reach.
_MAX_IDS_CHARS = 8000

#: Error codes that blame the ids, as opposed to, say, the email address.
_BAD_ID_CODES = {"parse_error", "invalid_pmids"}

#: Titles containing the words asked for that are worth reading back.
_MAX_TITLE_MATCHES = 100

#: Requests in a row, each already retried, that must fail before a service counts as down.
_MAX_STRIKES = 3


@dataclass(frozen=True)
class Lookup:
    """The outcome for one id: a PMC id, or the reason there is none."""

    id: ArticleId
    pmcid: str | None = None
    reason: str = ""


@dataclass
class Resolution:
    """Records ready to download, and the ids that led to none."""

    records: list[CorpusRecord] = field(default_factory=list)
    failures: list[Lookup] = field(default_factory=list)
    #: ``{pmcid: the id it was looked up from}``.
    sources: dict[str, ArticleId] = field(default_factory=dict)


def _load_json(raw: bytes, service: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise TransportError(f"malformed {service} response: {raw[:80]!r}") from exc


def _parse_records(raw: bytes) -> list[dict[str, Any]]:
    doc = _load_json(raw, "ID Converter")
    records = doc.get("records") if isinstance(doc, dict) else None
    if not isinstance(records, list):
        raise SearchError(f"unexpected ID Converter response: {str(doc)[:200]}")
    return [r for r in records if isinstance(r, dict)]


def _parse_titles(raw: bytes) -> dict[str, str]:
    """``{uid: title}`` from an ESummary response."""
    doc = _load_json(raw, "ESummary")
    result = doc.get("result") if isinstance(doc, dict) else None
    if not isinstance(result, dict):
        raise SearchError(f"unexpected ESummary response: {str(doc)[:200]}")
    return {uid: str(d.get("title") or "") for uid, d in result.items() if isinstance(d, dict)}


def _rejection(body: bytes) -> tuple[str, bool]:
    """What an HTTP 400 body says, and whether it blames the ids."""
    try:
        errors = json.loads(body)["errors"]
        message = "; ".join(" ".join(str(e["message"]).split()) for e in errors)
        return message, any(e.get("code") in _BAD_ID_CODES for e in errors)
    except (ValueError, KeyError, TypeError, AttributeError):
        return "HTTP 400", False


def _words(title: str) -> list[str]:
    """The words and numbers in *title*, without markup, punctuation or symbols."""
    text = re.sub(r"</?[a-zA-Z][^>]*>", "", html.unescape(title))
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text))


def _title_key(title: str) -> str:
    """What two spellings of one title have in common: letters and digits, ignoring case."""
    return "".join(_words(title)).casefold()


class IdResolver:
    """Looks up PMC ids for PubMed ids, DOIs and titles.

    The NCBI settings (email, API key, retries, pacing) are those of *search*,
    so ``IdResolver(PMCSearch(email=...))`` keeps both within one rate limit.
    """

    def __init__(self, search: PMCSearch | None = None, *, batch_size: int = MAX_IDS_PER_REQUEST) -> None:
        self._search = search if search is not None else PMCSearch()
        self.batch_size = max(1, min(int(batch_size), MAX_IDS_PER_REQUEST))
        # An API key raises the limit of E-utilities, not of the ID Converter.
        has_key = "api_key" in self._search._params
        self._converter_limiter = MinIntervalLimiter(min_interval=0.34) if has_key else self._search.limiter

    def lookup(
        self,
        ids: Iterable[ArticleId],
        *,
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[ArticleId, Lookup]:
        """Look up every id. One that leads nowhere gets a reason rather than raising.

        If NCBI stops answering, the ids not yet looked up fail with that reason.
        Raises :class:`SearchError` only when NCBI rejects the settings, such as
        a malformed email address. *progress* gets ``(done, total)``.
        """
        out: dict[ArticleId, Lookup] = {}
        todo: dict[str, list[ArticleId]] = {"pmid": [], "doi": [], "title": []}
        for ref in dict.fromkeys(ids):
            if ref.kind == "pmcid":
                out[ref] = Lookup(ref, ref.value)
            elif ref.kind == "doi" and re.search(r"[,\s]", ref.value):
                # NCBI splits a request at commas and spaces, even escaped ones.
                out[ref] = Lookup(ref, reason="NCBI's ID Converter cannot look up a DOI containing a comma")
            else:
                todo[ref.kind].append(ref)

        done, total = 0, sum(len(refs) for refs in todo.values())
        for kind, refs in todo.items():
            ask = self._ask_title if kind == "title" else self._ask_converter
            strikes, reason = 0, ""
            for batch in self._batches(refs, 1 if kind == "title" else self.batch_size):
                if strikes < _MAX_STRIKES:
                    try:
                        ask(batch, out)
                        strikes = 0
                    except SearchError as exc:
                        cause, reason = exc.__cause__, str(exc)
                        status = cause.status_code if isinstance(cause, HTTPStatusError) else 0
                        if status == 400:
                            raise
                        # A rejected search or a title too long for a URL (HTTP 414) says
                        # nothing about the ids after it.
                        unreachable = isinstance(cause, DownloadError) and status != 414
                        strikes = strikes + 1 if unreachable else 0
                for ref in batch:
                    out.setdefault(ref, Lookup(ref, reason=reason))
                done += len(batch)
                if progress:
                    progress(done, total)
        return out

    def resolve(
        self,
        entries: Iterable[CorpusRecord | PendingRecord],
        *,
        progress: Callable[[int, int], None] | None = None,
    ) -> Resolution:
        """Turn corpus *entries* into downloadable records, keeping their order.

        Ids for the same article collapse into the first one.
        """
        items = list(entries)
        found = self.lookup((e.id for e in items if isinstance(e, PendingRecord)), progress=progress)
        result = Resolution()
        seen: set[str] = set()
        for entry in items:
            if isinstance(entry, PendingRecord):
                hit = found[entry.id]
                if hit.pmcid is None:
                    result.failures.append(hit)
                    continue
                entry = CorpusRecord(hit.pmcid, entry.namespace, entry.source_key)
                if entry.pmcid not in seen:
                    result.sources[entry.pmcid] = hit.id
            if entry.pmcid not in seen:
                seen.add(entry.pmcid)
                result.records.append(entry)
        return result

    @staticmethod
    def _batches(refs: Sequence[ArticleId], size: int) -> Iterator[list[ArticleId]]:
        batch: list[ArticleId] = []
        chars = 0
        for ref in refs:
            n = len(urllib.parse.quote_plus(ref.value)) + 3  # the comma, escaped
            if batch and (len(batch) >= size or chars + n > _MAX_IDS_CHARS):
                yield batch
                batch, chars = [], 0
            batch.append(ref)
            chars += n
        if batch:
            yield batch

    def _ask_converter(self, batch: list[ArticleId], out: dict[ArticleId, Lookup]) -> None:
        """One ID Converter request, split in two when NCBI rejects an id in it.

        Answers go straight into *out*, so a later failure cannot lose them.
        """
        params = {"ids": ",".join(r.value for r in batch), "idtype": batch[0].kind, "format": "json"}
        params.update({k: v for k, v in self._search._params.items() if k in ("tool", "email")})
        url = f"{IDCONV_URL}?{urllib.parse.urlencode(params)}"
        try:
            records = self._search._request(
                url, _parse_records, "ID Converter", limiter=self._converter_limiter
            )
        except SearchError as exc:
            cause = exc.__cause__
            if not (isinstance(cause, HTTPStatusError) and cause.status_code == 400):
                raise
            message, blames_ids = _rejection(cause.body)
            if not blames_ids:
                raise SearchError(f"NCBI's ID Converter rejected the request: {message}") from cause
            if len(batch) == 1:
                out[batch[0]] = Lookup(batch[0], reason=f"NCBI rejected this id: {message}")
                return
            # One malformed id fails the whole request, so isolate it.
            mid = len(batch) // 2
            self._ask_converter(batch[:mid], out)
            self._ask_converter(batch[mid:], out)
            return

        answers = {str(r.get("requested-id", "")).lower(): r for r in records}
        for ref in batch:
            answer = answers.get(ref.value.lower(), {})
            pmcid = try_normalize_pmcid(answer.get("pmcid"))
            reason = "" if pmcid else str(answer.get("errmsg") or "NCBI returned no PMC id")
            out[ref] = Lookup(ref, pmcid, reason)

    def _ask_title(self, batch: list[ArticleId], out: dict[ArticleId, Lookup]) -> None:
        """Find the one article with exactly this title."""
        (ref,) = batch
        # Words only: to ESearch a quote of any kind ends the phrase and "*" is a wildcard.
        words = _words(ref.value)
        # The phrase misses titles with formulas or numbers that NCBI splits differently
        # ("MoS2", "21st", "1,3,4-oxadiazole"). Their longest plain words still find them.
        plain = dict.fromkeys(w for w in words if w.isalpha() and len(w) > 3)
        count, uids = self._titles_with([" ".join(words)] if words else [])
        if not count:
            count, uids = self._titles_with(sorted(plain, key=len, reverse=True)[:5])
        if not count:
            out[ref] = Lookup(ref, reason="NCBI found no article in PMC with this title")
            return
        if count > len(uids):
            out[ref] = Lookup(ref, reason=f"{count:,} titles in PMC contain these words; use an id instead")
            return

        params = {**self._search._params, "id": ",".join(uids)}
        url = f"{ESUMMARY_URL}?{urllib.parse.urlencode(params)}"
        titles = self._search._request(url, _parse_titles, "ESummary")
        wanted = _title_key(ref.value)
        keys = {uid: _title_key(titles.get(uid, "")) for uid in uids}
        same = [uid for uid in uids if keys[uid] == wanted]
        if len(same) == 1:
            out[ref] = Lookup(ref, try_normalize_pmcid(same[0]))
        elif same:
            ids = ", ".join(f"PMC{uid}" for uid in same[:5]) + (", ..." if len(same) > 5 else "")
            out[ref] = Lookup(ref, reason=f"{len(same)} articles in PMC have this title: {ids}")
        else:
            uid = max(uids, key=lambda u: difflib.SequenceMatcher(None, keys[u], wanted, False).ratio())
            closest = f"PMC{uid}, {titles.get(uid, '')!r}"
            out[ref] = Lookup(ref, reason=f"no article in PMC has exactly this title; closest: {closest}")

    def _titles_with(self, phrases: list[str]) -> tuple[int, list[str]]:
        """How many titles contain all *phrases*, and the uids of up to ``_MAX_TITLE_MATCHES``."""
        if not phrases:
            return 0, []
        term = " AND ".join(f'"{phrase}"[Title]' for phrase in phrases)
        result = self._search._esearch(term, retmax=_MAX_TITLE_MATCHES)
        return int(result.get("count", 0)), [str(uid) for uid in result.get("idlist") or []]


__all__ = ["IDCONV_URL", "MAX_IDS_PER_REQUEST", "IdResolver", "Lookup", "Resolution"]
