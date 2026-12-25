"""Typed view of the metadata JSON the bucket holds for each article."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

# The citation is the only place a year appears, straight after the journal name:
# "J Gastrointest Oncol. 2023 Feb 22;14(1):302-11. ...". Author manuscripts read
# "Curr Biol. Author manuscript; Available in PMC 2024 Nov 18." instead. That is
# when PMC released the paper, not when it was published, so it must not match.
_YEAR_RE = re.compile(r"\.\s+((?:1[6-9]|2[01])\d\d)\b")
_MD5_RE = re.compile(r"[?&]md5=([0-9a-f]{32})\b", re.IGNORECASE)


@dataclass(frozen=True)
class ArticleInfo:
    """What the bucket says about one article. Missing values are ``None``."""

    pmcid: str
    version: int | None = None
    pmid: str | None = None
    doi: str | None = None
    title: str | None = None
    #: Publication year. ``None`` for author manuscripts, whose citation has none.
    year: int | None = None
    citation: str | None = None
    license_code: str | None = None
    is_retracted: bool = False
    has_pdf: bool = False
    #: Checksum of the article PDF, which tells whose PDF a file on disk is.
    pdf_md5: str | None = None

    @classmethod
    def from_metadata(cls, meta: Mapping[str, Any]) -> "ArticleInfo":
        """Build from :meth:`pmcfetch.S3OpenAccessClient.metadata` output."""

        def text(key: str) -> str | None:
            return " ".join(str(meta.get(key) or "").split()) or None

        citation = text("citation")
        year = _YEAR_RE.search(citation or "")
        pdf_url = text("pdf_url")
        md5 = _MD5_RE.search(pdf_url or "")
        return cls(
            pmcid=str(meta["pmcid"]),
            version=meta.get("version"),
            pmid=text("pmid"),
            doi=text("doi"),
            title=text("title"),
            year=int(year.group(1)) if year else None,
            citation=citation,
            license_code=text("license_code"),
            is_retracted=bool(meta.get("is_retracted")),
            has_pdf=pdf_url is not None,
            pdf_md5=md5.group(1).lower() if md5 else None,
        )


__all__ = ["ArticleInfo"]
