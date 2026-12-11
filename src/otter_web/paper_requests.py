"""
Paper requests: a visitor asks OTTER to read a published paper's photometry.

A visitor pastes a DOI, arXiv ID or ADS link on the upload page. The site reads
an identifier out of it (it never fetches the link itself), looks the paper up in
NASA ADS, and, if the paper is refereed and has an arXiv source, saves a request
for an admin to approve. After approval, otterbot reads the paper's tables and
uploads what it finds to the vetting collection.

Requests live in otterbot's ledger: one entry per paper, keyed by its arXiv ID,
so a request's ID is the paper's ledger key and a paper otterbot has already
handled needs no new request (see "otterbot's ledger" below).

This module has no NiceGUI or database code, so it can be tested on its own; the
site registers the ledger it uses (set_ledger).

What the visitor sees (status, then the possible reasons):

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
import logging
import os
import re
from dataclasses import asdict, dataclass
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
# otterbot's ledger: where requests are stored
#
# A request is part of the paper's entry in otterbot_ledger (one document per
# paper, _key = the arXiv ID without version, see ledger_key). It adds three
# ledger statuses before otterbot's own, and a `request` field:
#
#   requested          a visitor asked; waiting for an admin
#   request_declined   an admin declined
#   request_approved   an admin approved; otterbot's requests job will read it
#
#   request: {submitted_text, identifier, paper, created, submitter,
#             decided_by, decided_at, note}
#   submitter: {name, email, is_author}: who asked. Only admins see it (on
#             /vetting); the status page is public, so it never shows it.
#
# After approval otterbot's own statuses take over (candidate ... uploaded), and
# visitor_status() works out what the visitor sees from the entry. The ledger is
# reached through a store the site registers (set_ledger, see ledger_store.py).
# ---------------------------------------------------------------------------

REQUESTED = "requested"
REQUEST_DECLINED = "request_declined"
REQUEST_APPROVED = "request_approved"
REQUEST_STATUSES = (REQUESTED, REQUEST_DECLINED, REQUEST_APPROVED)
# every ledger status this module understands; otterbot's must all be in here
KNOWN_LEDGER_STATUSES = set(LEDGER_TO_REQUEST) | set(REQUEST_STATUSES) | {"awaiting_refereed"}

# otterbot's weekly run retries a paper it found itself and failed on; a request
# runs once, and its failure is final
_RETRIED_NOTE = "otterbot hit an error on this paper earlier and will retry it on its next run."

_ledger = None


class LedgerUnavailable(RuntimeError):
    """otterbot's ledger could not be read or written"""


def set_ledger(store) -> None:
    """The ledger store to use (see ledger_store.py); the site sets it at startup"""
    global _ledger
    _ledger = store


def _store():
    if _ledger is None:
        raise LedgerUnavailable("no ledger store is set up")
    return _ledger


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def ledger_key(arxiv_id: str) -> str:
    """The ledger key for an arXiv ID; as otterbot.ledger.key_for"""
    return (
        arxiv_id.split("v")[0].replace("/", "_")
        if "." in arxiv_id
        else arxiv_id.replace("/", "_")
    )


def visitor_status(
    ledger_status: str | None, request: dict | None = None
) -> tuple[str, str | None, str | None] | None:
    """(status, reason, note) the visitor sees for a ledger status, or None if none fits"""
    if ledger_status == REQUESTED:
        return PENDING_REVIEW, None, None
    if ledger_status == REQUEST_DECLINED:
        return DECLINED, "admin", (request or {}).get("note")
    if ledger_status == REQUEST_APPROVED:
        return PROCESSING, None, None
    if ledger_status == "failed":
        if request:
            return FAILED, "error", None
        return PROCESSING, None, _RETRIED_NOTE
    mapped = status_from_ledger(ledger_status) if ledger_status else None
    return (mapped[0], mapped[1], None) if mapped else None


def _paper_details(entry: dict) -> dict:
    """The paper's details: from the request, or what otterbot recorded"""
    req = entry.get("request") or {}
    if req.get("paper"):
        return req["paper"]
    return {
        "bibcode": entry.get("bibcode"),
        "arxiv_id": entry.get("arxiv_id") or entry.get("_key"),
        "title": entry.get("title") or "",
        "refereed": entry.get("refereed"),
    }


def view(entry: dict, private: bool = False) -> dict:
    """
    What the pages show for a ledger entry. private adds who asked, for the
    admin section; the public status page must never get it.
    """
    req = entry.get("request") or {}
    # a status otterbot added after this code was written: assume it is working
    status, reason, note = visitor_status(entry.get("status"), req) or (PROCESSING, None, None)

    history = []
    for h in entry.get("history") or []:
        vs = visitor_status(h.get("status"), req)
        if vs is None:
            continue
        if history and (history[-1]["status"], history[-1]["reason"]) == vs[:2]:
            continue  # e.g. candidate then extracted: both "processing"
        by = h.get("by") or ("otterbot" if h.get("status") not in REQUEST_STATUSES else None)
        history.append({"status": vs[0], "reason": vs[1], "at": h.get("at"), "by": by})

    return {
        "id": entry["_key"],
        "status": status,
        "reason": reason,
        "note": note,
        "paper": _paper_details(entry),
        "submitted_text": req.get("submitted_text"),
        "created": req.get("created") or (history[0]["at"] if history else None),
        "updated": entry.get("updated"),
        "history": history,
        "requested": bool(req),
        **({"submitter": req.get("submitter")} if private else {}),
    }


def get(request_id: str) -> dict | None:
    """The request (or otterbot's record) for this ledger key, as the pages show it"""
    try:
        entry = _store().get(request_id)
    except LedgerUnavailable:
        raise
    except Exception as e:
        raise LedgerUnavailable(str(e)) from e
    return view(entry) if entry else None


def list_requests(status: str | None = None) -> list[dict]:
    """
    Requests made by visitors, newest first, optionally only with this visitor
    status. For admins: each includes who asked.
    """
    try:
        entries = _store().requests()
    except LedgerUnavailable:
        raise
    except Exception as e:
        raise LedgerUnavailable(str(e)) from e
    views = [view(e, private=True) for e in entries]
    return [v for v in views if status is None or v["status"] == status]


# ---------------------------------------------------------------------------
# a visitor submits a paper
# ---------------------------------------------------------------------------


_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def check_submitter(name: str | None, email: str | None, is_author) -> tuple[dict | None, str | None]:
    """
    (submitter, None) for the details the form asked for, or (None, what to fix).
    The email is only checked for its format: nothing is sent to it.
    """
    name = (name or "").strip()
    email = (email or "").strip()
    if not name:
        return None, "Please enter your name."
    if not email:
        return None, "Please enter your email address."
    if len(email) > 254 or not _EMAIL.match(email):
        return None, "Please enter a valid email address."
    if is_author not in (True, False):
        return None, "Please say whether you are an author of this paper."
    return {"name": name[:200], "email": email, "is_author": is_author}, None


@dataclass
class Submission:
    """What happened to a submission: an error, or the request to show"""

    request: dict | None = None
    error: str | None = None
    # a new request was saved (counts towards the visitor's daily limit)
    created: bool = False
    # someone had already asked for this paper
    earlier: bool = False
    # otterbot had already handled the paper; nothing was saved
    from_ledger: bool = False


_UNAVAILABLE = "OTTER cannot take paper requests right now. Please try again later."


def _existing(entry: dict) -> Submission:
    has_request = bool(entry.get("request"))
    return Submission(request=view(entry), earlier=has_request, from_ledger=not has_request)


def submit(
    text: str, token: str | None = None, session=None, *, submitter: dict | None = None
) -> Submission:
    """
    Handle the text a visitor pasted, with who they are (name, email, is_author;
    see check_submitter): read the identifier, look the paper up in ADS, then in
    this order

      1. no arXiv version                       -> say so; nothing is saved
      2. the paper is in otterbot's ledger      -> show that entry (an earlier
         request, or what otterbot found); nothing is saved
      3. not refereed                           -> say so; nothing is saved
      4. otherwise                              -> save a request for review
    """
    who = submitter or {}
    submitter, problem = check_submitter(who.get("name"), who.get("email"), who.get("is_author"))
    if problem:
        return Submission(error=problem)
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
    if not info.arxiv_id:
        return Submission(error=f"{info.title}: {ineligible_reason(info)}")

    key = ledger_key(info.arxiv_id)
    try:
        store = _store()
        entry = store.get(key)
        # awaiting_refereed: otterbot saw the preprint; the request takes it over
        if entry is not None and entry.get("status") != "awaiting_refereed":
            return _existing(entry)

        why = ineligible_reason(info)
        if why:
            return Submission(error=f"{info.title}: {why}")

        now = _now()
        request = {
            "submitted_text": text.strip()[:500],
            "identifier": asdict(ident),
            "paper": asdict(info),
            "created": now,
            "submitter": submitter,
            "decided_by": None,
            "decided_at": None,
            "note": None,
        }
        step = {"status": REQUESTED, "at": now, "by": None}
        if entry is None:
            doc = {
                "_key": key,
                "arxiv_id": key,
                "bibcode": info.bibcode,
                "title": info.title,
                "refereed": info.refereed,
                "status": REQUESTED,
                "history": [step],
                "updated": now,
                "request": request,
            }
            saved = doc if store.insert(doc) else None
        else:
            saved = store.transition(key, "awaiting_refereed", REQUESTED, step, request, now)
        if saved is None:  # someone else asked for it at the same moment
            return _existing(store.get(key))
    except LedgerUnavailable:
        log.warning("No ledger store is set up for paper requests")
        return Submission(error=_UNAVAILABLE)
    except Exception as e:
        log.warning(f"Paper request for {key} failed in the ledger: {e}")
        return Submission(error=_UNAVAILABLE)

    log.info(f"New paper request {key} ({info.bibcode})")
    return Submission(request=view(saved), created=True)


# ---------------------------------------------------------------------------
# admin decisions
# ---------------------------------------------------------------------------


def _decide(request_id: str, status: str, by: str | None, note: str | None = None) -> dict:
    now = _now()
    fields = {"decided_by": by, "decided_at": now}
    if note is not None:
        fields["note"] = note
    store = _store()
    new = store.transition(
        request_id, REQUESTED, status, {"status": status, "at": now, "by": by}, fields, now
    )
    if new is None:
        entry = store.get(request_id)
        if entry is None:
            raise KeyError(f"no paper request {request_id!r}")
        current = view(entry)
        raise ValueError(f"request is already {STATUS_LABELS[current['status']].lower()}")
    return view(new)


def approve(request_id: str, by: str | None = None) -> dict:
    """
    An admin approved the request. otterbot's requests job (every 4 hours,
    except Mondays, when the weekly run happens) picks up request_approved entries.
    """
    return _decide(request_id, REQUEST_APPROVED, by)


def decline(request_id: str, note: str | None = None, by: str | None = None) -> dict:
    note = (note or "").strip()[:1000] or None
    return _decide(request_id, REQUEST_DECLINED, by, note)
