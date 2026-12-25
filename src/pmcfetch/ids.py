"""Article identifiers: PMC ids, PubMed ids, DOIs and titles.

Corpus files key papers inconsistently: bare digits (``"10007932"``), lowercase
(``"pmc10007932"``), or canonical (``"PMC10007932"``). S3 object prefixes use the
canonical form, so everything is normalised on the way in.

The bucket only knows PMC ids. Anything else :func:`parse_id` recognises has to
be looked up first, which is what :class:`pmcfetch.IdResolver` does.
"""

from __future__ import annotations

import re
import unicodedata
import urllib.parse
from dataclasses import dataclass

from pmcfetch.errors import InvalidPMCIDError

# PMC ids are sequential integers with no minimum width, so match any digit run.
# Leading zeros are stripped so "PMC0010007932" and "PMC10007932" collapse.
# [0-9], not \d, which also matches digits of other scripts that NCBI rejects.
_PMCID_RE = re.compile(r"^(?:pmc)?0*([0-9]+)$", re.IGNORECASE)
_PMID_RE = re.compile(r"^pmid\s*:?\s*0*([0-9]+)$", re.IGNORECASE)
_DOI_RE = re.compile(
    r"^(?:doi\s*:?\s*)?(?P<url>(?:https?://)?(?:(?:dx|www)\.)?doi\.org/)?"
    r"(?P<doi>10\.[0-9]{3,}(?:\.[0-9]+)*/\S+)$",
    re.IGNORECASE,
)
_TITLE_RE = re.compile(r"^title\s*:\s*(.+)$", re.IGNORECASE)

#: How to read an id that does not say what it is. Bare numbers are PMC ids
#: unless ``"pmid"``; other text is unusable unless ``"title"``.
ID_TYPES = ("pmcid", "pmid", "title")


@dataclass(frozen=True)
class ArticleId:
    """One identifier; *kind* is ``pmcid``, ``pmid``, ``doi`` or ``title``."""

    kind: str
    value: str

    def __str__(self) -> str:
        """A form :func:`parse_id` reads back under every id type, so failure logs can be retried."""
        prefix = {"pmid": "PMID:", "title": "title:"}.get(self.kind, "")
        return prefix + self.value


def normalize_pmcid(raw: object) -> str:
    """Return the canonical ``PMC<digits>`` form.

    Raises :class:`InvalidPMCIDError` for anything that is not a PMC id, so a
    malformed corpus key fails loudly instead of producing a 404 at fetch time.
    """
    s = str(raw or "").strip()
    if not s:
        raise InvalidPMCIDError("empty PMC id")
    m = _PMCID_RE.match(s)
    if not m:
        raise InvalidPMCIDError(f"not a PMC id: {s!r}")
    return f"PMC{m.group(1)}"


def try_normalize_pmcid(raw: object) -> str | None:
    """Non-raising variant; returns ``None`` when *raw* is not a PMC id."""
    try:
        return normalize_pmcid(raw)
    except InvalidPMCIDError:
        return None


def parse_id(raw: object, id_type: str = "pmcid") -> ArticleId | None:
    """Recognise *raw* as an article identifier, or return ``None``.

    ``PMC10007932``, ``PMID:36915464``, ``title:Burn scars`` and DOIs (bare,
    ``doi:...`` or a doi.org link) say what they are, so they are read the same
    way under every *id_type*.
    """
    if id_type not in ID_TYPES:
        raise ValueError(f"id_type must be one of {list(ID_TYPES)}, not {id_type!r}")
    s = str(raw or "")
    if not s.isascii():  # text copied from web pages carries zero-width spaces and the like
        s = "".join(ch for ch in s if unicodedata.category(ch) != "Cf")
    s = " ".join(s.split())
    if not s:
        return None
    if m := _DOI_RE.match(s):
        doi = urllib.parse.unquote(m["doi"]) if m["url"] else m["doi"]
        doi = re.sub(r"[\s.,;]+$", "", doi)  # copied along with it from a sentence or a list
        # An escaped space or line break in a link would break up requests and failure logs.
        if _DOI_RE.match(doi) and doi.isprintable():
            return ArticleId("doi", doi.lower())  # DOIs are case-insensitive
        return None
    if m := _PMID_RE.match(s):
        return ArticleId("pmid", m.group(1))
    if m := _TITLE_RE.match(s):
        return ArticleId("title", m.group(1))
    if re.fullmatch("[0-9]+", s) and id_type != "pmcid":
        return ArticleId("title", s) if id_type == "title" else ArticleId("pmid", s.lstrip("0") or "0")
    if pmcid := try_normalize_pmcid(s):
        return ArticleId("pmcid", pmcid)
    return ArticleId("title", s) if id_type == "title" else None


__all__ = ["ID_TYPES", "ArticleId", "normalize_pmcid", "parse_id", "try_normalize_pmcid"]
