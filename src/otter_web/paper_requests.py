"""
Paper requests: a visitor asks OTTER to read a published paper's photometry.

A visitor pastes a DOI, arXiv ID or ADS link on the upload page. The site reads
an identifier out of it (it never fetches the link itself), looks the paper up in
NASA ADS, and, if the paper is refereed and has an arXiv source, saves a request
for an admin to approve. After approval, otterbot reads the paper's tables and
uploads what it finds to the vetting collection. A paper otterbot has already
handled (it is in otterbot's ledger) gets no new review: its request starts at
the ledger's outcome instead (see submit()).

This module has no NiceGUI or database code, so it can be tested on its own.
Requests are kept in a JSON file for now (OTTER_WEB_REQUESTS_FILE); only the five
storage functions at the bottom know that.

Statuses (status, then the possible reasons):

  pending_review   waiting for an admin
  declined         admin | rejected_triage | no_machine_data
  processing       approved; queued for or being read by otterbot
  in_vetting       otterbot's documents are in the vetting collection
  failed           needs_human | error

The reason names reuse otterbot's ledger statuses where there is one, see
LEDGER_TO_REQUEST.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import tempfile
import threading
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests

log = logging.getLogger("otter-log")

# ---------------------------------------------------------------------------
# statuses
# ---------------------------------------------------------------------------

PENDING_REVIEW = "pending_review"
DECLINED = "declined"
PROCESSING = "processing"
IN_VETTING = "in_vetting"
FAILED = "failed"

STATUSES = (PENDING_REVIEW, DECLINED, PROCESSING, IN_VETTING, FAILED)
# statuses after which nothing more happens to a request
FINAL = {DECLINED, IN_VETTING, FAILED}
# the reasons each status allows; None means the status takes no reason
REASONS = {
    PENDING_REVIEW: None,
    DECLINED: {"admin", "rejected_triage", "no_machine_data"},
    PROCESSING: None,
    IN_VETTING: None,
    FAILED: {"needs_human", "error"},
}

# otterbot ledger status -> (request status, reason)
LEDGER_TO_REQUEST = {
    "candidate": (PROCESSING, None),
    "extracted": (PROCESSING, None),
    "uploaded": (IN_VETTING, None),
    "rejected_triage": (DECLINED, "rejected_triage"),
    "no_machine_data": (DECLINED, "no_machine_data"),
    "needs_human": (FAILED, "needs_human"),
    "failed": (FAILED, "error"),
}

STATUS_LABELS = {
    PENDING_REVIEW: "Waiting for review",
    DECLINED: "Declined",
    PROCESSING: "Processing",
    IN_VETTING: "In vetting",
    FAILED: "Failed",
}

# what the person who asked sees on the status page
MESSAGES = {
    (PENDING_REVIEW, None): (
        "Thanks! An OTTER admin will review this request. Once it is approved, otterbot will read the photometry tables in the paper's arXiv source."
    ),
    (PROCESSING, None): (
        "otterbot is reading this paper's tables, or will on its next run, and will send what it finds to the OTTER vetting team."
    ),
    (IN_VETTING, None): (
        "otterbot found photometry in this paper and sent it to the OTTER vetting team. It will appear on the site once a vetter approves it."
    ),
    (DECLINED, "admin"): "An OTTER admin declined this request.",
    (DECLINED, "rejected_triage"): (
        "otterbot judged that this paper does not present new photometry of a transient, so nothing was extracted."
    ),
    (DECLINED, "no_machine_data"): (
        "otterbot could not find machine-readable photometry tables in this paper's arXiv source or its linked data, so nothing was extracted. Data that is only in figures, or only on the journal's website, cannot be read yet. You can still upload it yourself with the other forms on the upload page."
    ),
    (FAILED, "needs_human"): (
        "otterbot read the paper but could not build a dataset it was confident in. An OTTER team member will need to look at it."
    ),
    (FAILED, "error"): (
        "Something went wrong while otterbot was reading this paper. The OTTER team has been notified in the processing log."
    ),
}


def message(status: str, reason: str | None = None) -> str:
    return MESSAGES.get((status, reason)) or MESSAGES.get((status, None), "")


def status_from_ledger(ledger_status: str) -> tuple[str, str | None] | None:
    """The request (status, reason) for an otterbot ledger status, if it has one"""
    return LEDGER_TO_REQUEST.get(ledger_status)


# ---------------------------------------------------------------------------
# reading an identifier out of what the visitor pasted
# ---------------------------------------------------------------------------


class InvalidIdentifier(ValueError):
    """The text is not a DOI, arXiv ID or bibcode we can read"""


@dataclass(frozen=True)
class Identifier:
    kind: str  # "doi", "arxiv" or "bibcode"
    value: str


_DOI = re.compile(r"10\.\d{4,9}/[^\s?#\"<>]+")
_ARXIV_NEW = re.compile(r"^(\d{4}\.\d{4,5})(v\d+)?$")
_ARXIV_OLD = re.compile(r"^([a-z][a-z\-]*(?:\.[a-z]{2})?/\d{7})(v\d+)?$", re.I)
_BIBCODE = re.compile(r"^\d{4}[A-Za-z&][\w&.]{13}[A-Za-z.]$")
_ARXIV_DOI = re.compile(r"^10\.48550/arxiv\.(.+)$", re.I)

ARXIV_HOSTS = {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}
DOI_HOSTS = {"doi.org", "dx.doi.org", "www.doi.org"}
ADS_HOSTS = {"ui.adsabs.harvard.edu", "adsabs.harvard.edu", "www.adsabs.harvard.edu"}

# trailing path parts publisher sites add after the DOI (".../pdf", ".../full")
_DOI_TAIL = re.compile(
    r"/(pdf|epdf|full|fulltext|abstract|meta|html|references|figures|supplemental)/?$",
    re.I,
)

_HINT = (
    "Paste a DOI (like 10.3847/1538-4357/abc123), an arXiv ID (like 2401.01234), "
    "an ADS bibcode, or a link to the paper on doi.org, arxiv.org or ADS."
)


def _arxiv(value: str) -> Identifier | None:
    value = value.strip().removesuffix(".pdf")
    for pat in (_ARXIV_NEW, _ARXIV_OLD):
        m = pat.match(value)
        if m:
            return Identifier("arxiv", m.group(1).lower() if pat is _ARXIV_OLD else m.group(1))
    return None


def _doi(value: str) -> Identifier:
    value = _DOI_TAIL.sub("", value.strip().rstrip("/.,;"))
    m = _ARXIV_DOI.match(value)
    if m:  # arXiv's own DOI: use the arXiv ID
        ident = _arxiv(m.group(1))
        if ident:
            return ident
    # DOIs are case-insensitive; keep one spelling so repeats are found
    return Identifier("doi", value.lower())


def _from_url(text: str) -> Identifier:
    u = urlparse(text)
    host = (u.hostname or "").lower()
    path = unquote(u.path)

    if host in DOI_HOSTS:
        return _doi(path.lstrip("/"))

    if host in ARXIV_HOSTS:
        m = re.match(r"^/(?:abs|pdf|html|format|e-print)/(.+?)/?$", path)
        ident = _arxiv(m.group(1)) if m else None
        if ident:
            return ident
        raise InvalidIdentifier("That arXiv link does not contain a paper ID. " + _HINT)

    if host in ADS_HOSTS:
        m = re.match(r"^/(?:abs|link_gateway)/([^/]+)", path)
        if m and _BIBCODE.match(m.group(1)):
            return Identifier("bibcode", m.group(1))
        raise InvalidIdentifier("That ADS link does not contain a bibcode. " + _HINT)

    # A publisher page. Read a DOI out of the address; the page is never fetched.
    m = _DOI.search(path) or _DOI.search(unquote(u.query))
    if m:
        return _doi(m.group(0))
    raise InvalidIdentifier(
        "We could not find a DOI in that link. Please paste the paper's DOI, "
        "arXiv ID, or ADS link instead."
    )


def identify(text: str) -> Identifier:
    """
    The paper identifier in `text`: a DOI, arXiv ID or ADS bibcode, given bare or
    as a link. Raises InvalidIdentifier with a message for the visitor.
    """
    text = (text or "").strip().strip("<>").strip()
    if not text:
        raise InvalidIdentifier("Please enter a DOI, arXiv ID, or ADS link.")
    if len(text) > 500:
        raise InvalidIdentifier("That is too long to be a paper identifier.")

    if re.match(r"^https?://", text, re.I) or re.match(
        r"^(www\.|doi\.org/|dx\.doi\.org/|arxiv\.org/|ui\.adsabs)", text, re.I
    ):
        if not re.match(r"^https?://", text, re.I):
            text = "https://" + text
        return _from_url(text)

    low = text.lower()
    if low.startswith("doi:"):
        return _doi(text[4:])
    if low.startswith("arxiv:"):
        ident = _arxiv(text[6:])
        if ident:
            return ident
        raise InvalidIdentifier("That is not a valid arXiv ID. " + _HINT)
    if _DOI.fullmatch(text):
        return _doi(text)
    ident = _arxiv(text)
    if ident:
        return ident
    if _BIBCODE.match(text):
        return Identifier("bibcode", text)
    raise InvalidIdentifier("We could not recognise that identifier. " + _HINT)


# ---------------------------------------------------------------------------
# NASA ADS lookup
#
# Kept in step with otterbot/ads.py (Paper, _paper, FIELDS): same endpoint, same
# field names, and the same rules for the arXiv ID, the journal DOI and the
# refereed flag. otterbot is not imported, so the website does not depend on it.
# Differences on purpose: otter-web also looks papers up by DOI and bibcode,
# prefers the refereed record when several match, keeps only the fields the
# pages need (plus `year`), and has offline samples for local previews. otterbot
# looks the paper up again by arXiv ID before processing it.
# ---------------------------------------------------------------------------

ADS_API = "https://api.adsabs.harvard.edu/v1/search"
ADS_FIELDS = "bibcode,first_author,identifier,title,property,pub,doi,year"
ADS_ABS_URL = "https://ui.adsabs.harvard.edu/abs/{}/abstract"
ARXIV_ABS_URL = "https://arxiv.org/abs/{}"


class LookupFailed(RuntimeError):
    """ADS could not be reached or returned an error"""


@dataclass
class Paper:
    """The fields of otterbot's ads.Paper that the pages use, plus year"""

    bibcode: str
    arxiv_id: str | None
    title: str
    refereed: bool
    pub: str | None = None
    doi: str | None = None
    first_author: str | None = None
    year: str | None = None


def _paper(doc: dict) -> Paper:
    # as otterbot.ads._paper
    arxiv = [i for i in doc.get("identifier", []) if i.startswith("arXiv:")]
    return Paper(
        bibcode=doc["bibcode"],
        arxiv_id=arxiv[0].removeprefix("arXiv:") if arxiv else None,
        title=(doc.get("title") or [""])[0],
        refereed="REFEREED" in doc.get("property", []),
        pub=doc.get("pub"),
        # the journal DOI, not the arXiv one (10.48550/...)
        doi=next(
            (d for d in doc.get("doi") or [] if not d.startswith("10.48550/")), None
        ),
        first_author=doc.get("first_author"),
        year=doc.get("year"),
    )


def _ads_query(ident: Identifier) -> str:
    if ident.kind == "doi":
        return f'doi:"{ident.value}"'
    if ident.kind == "arxiv":
        # as otterbot.ads.ADS.by_arxiv
        return f'identifier:"arXiv:{ident.value}"'
    # identifier: also finds a paper by its arXiv bibcode (2024arXiv...)
    return f'identifier:"{ident.value}"'


def ads_token() -> str | None:
    return os.environ.get("ADS_DEV_KEY") or None


def lookup(
    ident: Identifier, token: str | None = None, session=None
) -> Paper | None:
    """
    The paper in ADS, or None if ADS does not know it. When several records match
    (an e-print and its journal version), the refereed one wins. Without an ADS
    token, a few offline sample papers are used (see SAMPLE_PAPERS).
    """
    token = token or ads_token()
    if token is None:
        return SAMPLE_PAPERS.get(ident)

    session = session or requests
    try:
        r = session.get(
            f"{ADS_API}/query",
            params={"q": _ads_query(ident), "fl": ADS_FIELDS, "rows": 5},
            headers={"Authorization": f"Bearer {token}"},
            timeout=20,
        )
        r.raise_for_status()
        docs = r.json()["response"]["docs"]
    except Exception as e:
        raise LookupFailed(f"{type(e).__name__}: {e}") from e

    papers = [_paper(d) for d in docs]
    if not papers:
        return None
    return next((p for p in papers if p.refereed), papers[0])


def ineligible_reason(info: Paper) -> str | None:
    """Why otterbot cannot take this paper, or None if it can"""
    if not info.refereed:
        return (
            "This paper is not refereed yet. OTTER only takes data from refereed "
            "papers; please submit it again once it is published."
        )
    if not info.arxiv_id:
        return (
            "This paper has no arXiv version, and otterbot can only read tables "
            "from a paper's arXiv source. You can still upload its data yourself "
            "with the other forms on this page."
        )
    return None


# Offline samples, used only when no ADS token is set, so the pages can be tried
# without network access. The 10.0000 prefix is not a real DOI registrant.
SAMPLE_PAPERS = {
    Identifier("doi", "10.0000/otter.sample.1"): Paper(
        bibcode="2099Sampl.001..001A",
        title="Sample paper: refereed, with an arXiv source",
        pub="Offline Sample Journal",
        year="2099",
        first_author="Sample, A.",
        arxiv_id="9901.00001",
        doi="10.0000/otter.sample.1",
        refereed=True,
    ),
    Identifier("doi", "10.0000/otter.sample.2"): Paper(
        bibcode="2099Sampl.002..002B",
        title="Sample paper: refereed, no arXiv version",
        pub="Offline Sample Journal",
        year="2099",
        first_author="Sample, B.",
        arxiv_id=None,
        doi="10.0000/otter.sample.2",
        refereed=True,
    ),
    Identifier("doi", "10.0000/otter.sample.3"): Paper(
        bibcode="2099arXiv990100003C",
        title="Sample paper: not refereed yet",
        pub="arXiv e-prints",
        year="2099",
        first_author="Sample, C.",
        arxiv_id="9901.00003",
        doi=None,
        refereed=False,
    ),
    # scripts/preview_pages.py puts this one in its fake otterbot ledger
    Identifier("doi", "10.0000/otter.sample.4"): Paper(
        bibcode="2099Sampl.004..004D",
        title="Sample paper: refereed, with an arXiv source, already read by otterbot",
        pub="Offline Sample Journal",
        year="2099",
        first_author="Sample, D.",
        arxiv_id="9901.00004",
        doi="10.0000/otter.sample.4",
        refereed=True,
    ),
}
# every sample can also be found by its arXiv ID and bibcode
for _p in list(SAMPLE_PAPERS.values()):
    if _p.arxiv_id:
        SAMPLE_PAPERS[Identifier("arxiv", _p.arxiv_id)] = _p
    SAMPLE_PAPERS[Identifier("bibcode", _p.bibcode)] = _p
del _p


def ads_url(bibcode: str) -> str:
    return ADS_ABS_URL.format(bibcode)


def arxiv_url(arxiv_id: str) -> str:
    return ARXIV_ABS_URL.format(arxiv_id)


# ---------------------------------------------------------------------------
# storage: the only part that knows requests live in a JSON file
# ---------------------------------------------------------------------------

_lock = threading.Lock()


def requests_file() -> Path:
    default = Path.home() / ".otter-web" / "paper_requests.json"
    return Path(os.environ.get("OTTER_WEB_REQUESTS_FILE") or default)


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _read() -> dict:
    path = requests_file()
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def _write(data: dict) -> None:
    path = requests_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".paper_requests.")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _check(status: str, reason: str | None) -> None:
    if status not in REASONS:
        raise ValueError(f"unknown status {status!r}")
    allowed = REASONS[status]
    if allowed is None and reason is not None:
        raise ValueError(f"status {status!r} takes no reason")
    if allowed is not None and reason not in allowed:
        raise ValueError(f"status {status!r} needs a reason from {sorted(allowed)}")


def create(
    text: str,
    ident: Identifier,
    info: Paper,
    status: str = PENDING_REVIEW,
    reason: str | None = None,
    note: str | None = None,
    by: str | None = None,
) -> dict:
    """
    Save a new request and return it. It waits for review unless given another
    starting status (a paper otterbot has already handled).
    """
    _check(status, reason)
    now = _now()
    req = {
        "id": uuid.uuid4().hex,
        "submitted_text": text.strip()[:500],
        "identifier": asdict(ident),
        "paper": asdict(info),
        "status": status,
        "reason": reason,
        "note": note,
        "created": now,
        "updated": now,
        "history": [{"status": status, "reason": reason, "at": now, "by": by}],
    }
    with _lock:
        data = _read()
        data[req["id"]] = req
        _write(data)
    return req


def get(request_id: str) -> dict | None:
    with _lock:
        return _read().get(request_id)


def find_by_paper(info: Paper) -> dict | None:
    """The most recent request for the same paper (by bibcode or arXiv ID)"""
    with _lock:
        reqs = list(_read().values())
    same = [
        r
        for r in reqs
        if r["paper"]["bibcode"] == info.bibcode
        or (info.arxiv_id and r["paper"].get("arxiv_id") == info.arxiv_id)
    ]
    return max(same, key=lambda r: r["created"]) if same else None


def list_requests(status: str | None = None) -> list[dict]:
    """Requests, newest first, optionally only those with this status"""
    with _lock:
        reqs = list(_read().values())
    if status is not None:
        reqs = [r for r in reqs if r["status"] == status]
    return sorted(reqs, key=lambda r: r["created"], reverse=True)


def set_status(
    request_id: str,
    status: str,
    reason: str | None = None,
    note: str | None = None,
    by: str | None = None,
    expect: str | None = None,
) -> dict:
    """
    Move a request to a new status, recording who did it and when. With `expect`,
    refuse unless the request currently has that status (checked under the same
    lock as the write, so two admins cannot both decide the same request).
    """
    _check(status, reason)

    with _lock:
        data = _read()
        req = data.get(request_id)
        if req is None:
            raise KeyError(f"no paper request {request_id!r}")
        if expect is not None and req["status"] != expect:
            raise ValueError(f"request is already {req['status']}")
        now = _now()
        req.update(status=status, reason=reason, note=note, updated=now)
        req["history"].append({"status": status, "reason": reason, "at": now, "by": by})
        _write(data)
    return req


# ---------------------------------------------------------------------------
# otterbot's ledger
#
# The ledger is read through a function the site registers at startup
# (set_ledger_reader), so this module needs no database code and the preview and
# tests can use a fake. Without a reader every paper counts as not in the ledger.
# ---------------------------------------------------------------------------

_ledger_reader = None

# otterbot will retry a paper that failed on its next run, so a new request
# for it is already in hand rather than failed
_RETRIED_NOTE = "otterbot hit an error on this paper earlier and will retry it on its next run."


def set_ledger_reader(reader) -> None:
    """reader(key) returns the otterbot_ledger document with that _key, or None"""
    global _ledger_reader
    _ledger_reader = reader


def ledger_key(arxiv_id: str) -> str:
    """The ledger key for an arXiv ID; as otterbot.ledger.key_for"""
    return (
        arxiv_id.split("v")[0].replace("/", "_")
        if "." in arxiv_id
        else arxiv_id.replace("/", "_")
    )


def ledger_entry(arxiv_id: str) -> dict | None:
    """
    otterbot's ledger entry for this paper, or None. If the ledger cannot be
    read the paper is treated as new: an admin still reviews it, and otterbot
    checks its own ledger before processing anything.
    """
    if _ledger_reader is None:
        return None
    try:
        return _ledger_reader(ledger_key(arxiv_id))
    except Exception as e:
        log.warning(f"Could not read the otterbot ledger for {arxiv_id}: {e}")
        return None


def status_at_submit(ledger_status: str | None) -> tuple[str, str | None, str | None] | None:
    """
    (status, reason, note) for a new request of a paper with this ledger status,
    or None if it should go to an admin as usual.
    """
    if ledger_status == "failed":
        return PROCESSING, None, _RETRIED_NOTE
    mapped = status_from_ledger(ledger_status) if ledger_status else None
    if mapped is None:  # not in the ledger, awaiting_refereed, or unknown
        return None
    return mapped[0], mapped[1], None


# ---------------------------------------------------------------------------
# a visitor submits a paper
# ---------------------------------------------------------------------------


@dataclass
class Submission:
    """What happened to a submission: an error, or the request to show"""

    request: dict | None = None
    error: str | None = None
    # the request already existed (someone asked for this paper before)
    earlier: bool = False
    # the request was created from otterbot's ledger, not sent for review
    from_ledger: bool = False


def submit(text: str, token: str | None = None, session=None) -> Submission:
    """
    Handle the text a visitor pasted: read the identifier, look the paper up in
    ADS, then in this order

      1. an earlier request for the same paper    -> show it
      2. otterbot has already handled the paper   -> new request at the ledger's outcome
      3. not refereed, or no arXiv version        -> say why; nothing is saved
      4. otherwise                                -> new request, waiting for review
    """
    try:
        ident = identify(text)
    except InvalidIdentifier as e:
        return Submission(error=str(e))

    try:
        info = lookup(ident, token, session)
    except LookupFailed as e:
        log.warning(f"ADS lookup failed for {ident}: {e}")
        return Submission(
            error="We could not reach NASA ADS to look up this paper. Please try again later."
        )
    if info is None:
        return Submission(
            error=f"NASA ADS has no paper with {ident.kind} {ident.value}. "
            "Please check it and try again."
        )

    earlier = find_by_paper(info)
    if earlier is not None:
        return Submission(request=earlier, earlier=True)

    if info.arxiv_id:
        entry = ledger_entry(info.arxiv_id)
        start = status_at_submit(entry.get("status")) if entry else None
        if start is not None:
            status, reason, note = start
            req = create(text, ident, info, status, reason, note, by="otterbot")
            log.info(f"Paper request {req['id']} for {info.bibcode} starts at {status} from the ledger")
            return Submission(request=req, from_ledger=True)

    why = ineligible_reason(info)
    if why:
        return Submission(error=f"{info.title}: {why}")

    req = create(text, ident, info)
    log.info(f"New paper request {req['id']} for {info.bibcode}")
    return Submission(request=req)


# ---------------------------------------------------------------------------
# admin decisions
# ---------------------------------------------------------------------------


def approve(request_id: str, by: str | None = None) -> dict:
    """
    An admin approved the request: it now waits for otterbot. How otterbot is
    told (start a job now, or the next scheduled run) is decided later; this is
    the one place it will be added.
    """
    return set_status(request_id, PROCESSING, by=by, expect=PENDING_REVIEW)


def decline(request_id: str, note: str | None = None, by: str | None = None) -> dict:
    note = (note or "").strip()[:1000] or None
    return set_status(
        request_id, DECLINED, reason="admin", note=note, by=by, expect=PENDING_REVIEW
    )
