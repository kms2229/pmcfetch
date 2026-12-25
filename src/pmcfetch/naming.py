"""File names built from paper details, e.g. ``2023 Drug-eluting bead ....pdf``."""

from __future__ import annotations

import re
import string
import threading
import unicodedata
from pathlib import Path

from pmcfetch.article import ArticleInfo
from pmcfetch.errors import PMCFetchError

NAME_FIELDS = ("pmcid", "pmid", "doi", "year", "title")

#: Longest name built, in UTF-8 bytes. File systems stop at 255, and the PMC id,
#: ``.pdf`` and the temporary ``.part`` suffix still have to fit.
MAX_NAME_BYTES = 200
MAX_TITLE_BYTES = 150

_FORBIDDEN_RE = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f]')


class NameTemplateError(PMCFetchError, ValueError):
    """A file name template is malformed."""


def _drop_invisible(text: str) -> str:
    """*text* without control, formatting, private-use and unassigned characters.

    macOS refuses to create a file whose name holds an unassigned one.
    """
    return "".join(ch for ch in text if not unicodedata.category(ch).startswith("C"))


def _clean_title(title: str) -> str:
    """*title* without the characters file systems reject."""
    s = unicodedata.normalize("NFC", title)
    s = re.sub(r"(?<=\S)[/\\:|](?=\S)", "-", s)  # "IL-6/TNF" -> "IL-6-TNF", not "IL-6TNF"
    return _drop_invisible(" ".join(re.sub(r'[/\\:*?"<>|]', "", s).split()))


def _shorten(text: str, max_bytes: int) -> str:
    """Cut *text* to *max_bytes* of UTF-8, at a word boundary when one is near."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = raw[: max(0, max_bytes)].decode("utf-8", errors="ignore")
    head, space, _ = cut.rpartition(" ")
    if space and len(head) >= len(cut) // 2:
        cut = head
    return cut.rstrip(" .,;-")


class FileNamer:
    """Turns article details into file names, and keeps names unique within a run.

    *template* mixes text with ``{pmcid}``, ``{pmid}``, ``{doi}``, ``{year}`` and
    ``{title}``, e.g. ``"{year} {title}"``. A detail the article lacks becomes
    ``no-pmid``, ``no-doi``, ``no-year`` or ``untitled``.
    """

    def __init__(self, template: str) -> None:
        self.template = re.sub(r"\.pdf$", "", str(template).strip(), flags=re.IGNORECASE)
        try:
            self._parts = list(string.Formatter().parse(self.template))
        except ValueError as exc:
            raise NameTemplateError(f"bad file name template {template!r}: {exc}") from None
        allowed = ", ".join(f"{{{f}}}" for f in NAME_FIELDS)
        for literal, name, spec, conversion in self._parts:
            bad = _FORBIDDEN_RE.search(literal)
            if bad:
                raise NameTemplateError(f"a file name cannot contain {bad.group()!r}: {template!r}")
            if name is not None and (name not in NAME_FIELDS or spec or conversion):
                raise NameTemplateError(f"unknown field in {template!r}; use {allowed}")
        self._title_count = sum(1 for part in self._parts if part[1] == "title")
        if not any(part[1] for part in self._parts):
            raise NameTemplateError(f"{template!r} would give every paper the same name; use {allowed}")
        self._lock = threading.Lock()
        self._claimed: dict[str, str] = {}

    def stem(self, info: ArticleInfo) -> str:
        """The file name for *info*, without ``.pdf``."""
        values = {
            "pmcid": info.pmcid,
            "pmid": info.pmid or "no-pmid",
            "doi": _drop_invisible(re.sub(r'[/\\:*?"<>|\s]+', "_", info.doi)) if info.doi else "no-doi",
            "year": str(info.year) if info.year else "no-year",
            "title": "",
        }
        if self._title_count:
            # The title gives way first, so an id later in the template survives.
            room = (MAX_NAME_BYTES - len(self._render(values).encode("utf-8"))) // self._title_count
            title = _clean_title(info.title or "") or "untitled"
            values["title"] = _shorten(title, min(MAX_TITLE_BYTES, room))
        name = _shorten(" ".join(self._render(values).split()), MAX_NAME_BYTES)
        # A leading dot hides the file, and Windows drops trailing dots and spaces.
        return name.strip(" .") or info.pmcid

    def _render(self, values: dict[str, str]) -> str:
        return "".join(literal + (values[name] if name else "") for literal, name, _, _ in self._parts)

    def claim(self, path: Path, pmcid: str) -> bool:
        """Reserve *path* for *pmcid*; ``False`` when another article already has it.

        Case is ignored: macOS and Windows treat ``A.pdf`` and ``a.pdf`` as one file.
        """
        with self._lock:
            return self._claimed.setdefault(str(path).casefold(), pmcid) == pmcid


__all__ = ["NAME_FIELDS", "FileNamer", "NameTemplateError"]
