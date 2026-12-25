import json
import re
import sys
import urllib.parse
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def pdf_bytes(size: int = 2000) -> bytes:
    """A body that passes the PDF magic + minimum-size checks."""
    head = b"%PDF-1.4\n"
    return head + b"0" * max(0, size - len(head))


class FakeSource:
    """Scripted :class:`pmcfetch.pdf.PdfSource`.

    ``download_one`` needs nothing but ``fetch_pdf``, so the batch layer is
    exercised against this rather than a full network client.
    """

    def __init__(self, results):
        self.queue = list(results)
        self.calls: list[str] = []
        self.closed = False

    def fetch_pdf(self, pmcid: str) -> bytes:
        self.calls.append(pmcid)
        if not self.queue:
            raise AssertionError(f"FakeSource ran out of results at call {len(self.calls)}")
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


def relevance_order(uids):
    """The fake's "relevance" ranking: any fixed order that differs from newest first."""
    return sorted(uids, key=lambda u: ((u * 7919) % 1009, u))


class FakeESearch:
    """Scripted NCBI ESearch endpoint over a fixed set of PMC uids.

    Mirrors what pmcfetch relies on: ``lo:hi[uid]`` narrows the set,
    ``sort=relevance`` changes the order, the default order is newest (highest
    uid) first, and one query yields at most ``cap`` ids. *fail_first* items
    are returned (bytes) or raised (exceptions) before any normal response.
    """

    def __init__(self, uids, *, cap=9999, fail_first=()):
        self.uids = sorted(set(uids))
        self.cap = cap
        self.failures = list(fail_first)
        self.calls: list[dict[str, str]] = []

    def __call__(self, url: str, *, timeout: float = 0.0) -> bytes:  # noqa: ARG002
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.calls.append(params)
        if self.failures:
            item = self.failures.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        if int(params.get("retstart", 0)) > self.cap - 1 or int(params["retmax"]) > self.cap:
            return json.dumps({"esearchresult": {"ERROR": "retstart/retmax past the cap"}}).encode()
        m = re.search(r" AND (\d+):(\d+)\[uid\]$", params["term"])
        hits = [u for u in self.uids if not m or int(m.group(1)) <= u <= int(m.group(2))]
        hits = relevance_order(hits) if params.get("sort") == "relevance" else sorted(hits, reverse=True)
        ids = hits[: int(params["retmax"])]
        return json.dumps(
            {
                "esearchresult": {
                    "count": str(len(hits)),
                    "idlist": [str(u) for u in ids],
                    "querytranslation": params["term"],
                }
            }
        ).encode()


class FakeNCBI:
    """Scripted ID Converter, plus ESearch and ESummary for titles, with the real services' limits.

    The ID Converter takes at most 200 ids of one type, splits them at every comma
    and space, leaves out repeats, and answers HTTP 400 for the whole request when
    one id or the email is malformed, repeating every id in that answer.

    ESearch finds the *titles* (uid -> title) that contain each phrase. Like the
    real index it splits "MoS2" in two, so the phrase "MoS2" finds nothing.
    """

    def __init__(self, *, pmids=None, dois=None, titles=None, fail_first=(), malformed=()):
        self.known = {"pmid": dict(pmids or {}), "doi": dict(dois or {})}
        self.titles = {str(uid): title for uid, title in (titles or {}).items()}
        self.failures = list(fail_first)
        self.malformed = set(malformed)
        self.calls: list[dict[str, str]] = []

    @staticmethod
    def _bad_request(message, code, params):
        from pmcfetch.errors import HTTPStatusError

        answer = {
            "status": "error",
            "errors": [{"message": message, "code": code}],
            "request": {"ids": params["ids"].split(","), "echo": urllib.parse.urlencode(params)},
        }
        return HTTPStatusError(400, body=json.dumps(answer).encode())

    def __call__(self, url: str, *, timeout: float = 0.0) -> bytes:  # noqa: ARG002
        parts = urllib.parse.urlsplit(url)
        params = dict(urllib.parse.parse_qsl(parts.query))
        self.calls.append(params)
        if self.failures:
            item = self.failures.pop(0)
            if isinstance(item, Exception):
                raise item
            if item is not None:  # None lets one request through
                return item
        if "esearch" in parts.path:
            return self._esearch(params)
        if "esummary" in parts.path:
            found = {uid: {"uid": uid, "title": self.titles[uid]} for uid in params["id"].split(",")}
            return json.dumps({"result": {"uids": list(found), **found}}).encode()

        assert len(url) < 13_000, "the real service answers HTTP 414"
        kind, ids = params["idtype"], re.split(r"[,\s]", params["ids"])
        if "@" not in params.get("email", "@"):
            raise self._bad_request("email: Enter a valid email address.", "invalid", params)
        if len(ids) > 200:
            raise self._bad_request("Your maximum number of identifiers is 200.", "invalid", params)
        shape = r"[0-9]+" if kind == "pmid" else r"10\.[0-9]+/\S+"
        if any(i in self.malformed or not re.fullmatch(shape, i) for i in ids):
            raise self._bad_request("not matching known patterns", "parse_error", params)
        records = []
        for i in dict.fromkeys(ids):
            pmcid = self.known[kind].get(i)
            missing = {"status": "error", "errmsg": "Identifier not found in PMC"}
            records.append({"requested-id": i, **({"pmcid": pmcid} if pmcid else missing)})
        return json.dumps({"status": "ok", "records": records}).encode()

    def _esearch(self, params):
        # A quote would end the phrase early and "*" is a wildcard, so neither may get this far.
        assert re.fullmatch(r'"[\w ]+"\[Title\]( AND "[\w ]+"\[Title\])*', params["term"]), params["term"]
        phrases = [f" {p.lower()} " for p in re.findall(r'"([^"]*)"', params["term"])]
        hits = []
        for uid, title in self.titles.items():
            index = " ".join(re.findall(r"[^\W\d_]+|\d+", title.lower()))
            if all(phrase in f" {index} " for phrase in phrases):
                hits.append(uid)
        result = {"count": str(len(hits)), "idlist": hits[: int(params["retmax"])]}
        return json.dumps({"esearchresult": result}).encode()


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    """Settings pmcfetch reads from the environment, which a cluster job or a user may have set."""
    for var in ("NCBI_API_KEY", "NCBI_EMAIL", "SGE_TASK_ID"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def fake_pdf() -> bytes:
    return pdf_bytes()
