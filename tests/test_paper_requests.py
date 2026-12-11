import importlib.util
import json
import sys
from pathlib import Path

import pytest

# load the module directly: importing otter_web.client connects to the database
_path = Path(__file__).resolve().parents[1] / "src/otter_web/paper_requests.py"
_spec = importlib.util.spec_from_file_location("paper_requests", _path)
pr = importlib.util.module_from_spec(_spec)
sys.modules["paper_requests"] = pr  # dataclasses look the module up
_spec.loader.exec_module(pr)

Identifier = pr.Identifier


# ---------------------------------------------------------------------------
# identify
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, kind, value",
    [
        # DOIs, bare and as links; stored lower case
        ("10.3847/1538-4357/ac1234", "doi", "10.3847/1538-4357/ac1234"),
        ("  doi:10.3847/1538-4357/AC1234 ", "doi", "10.3847/1538-4357/ac1234"),
        ("https://doi.org/10.1093/mnras/stab1234", "doi", "10.1093/mnras/stab1234"),
        ("doi.org/10.1093/mnras/stab1234", "doi", "10.1093/mnras/stab1234"),
        ("http://dx.doi.org/10.1038/s41586-022-05465-8", "doi", "10.1038/s41586-022-05465-8"),
        ("<https://doi.org/10.1051/0004-6361/202346123>", "doi", "10.1051/0004-6361/202346123"),
        # a DOI read out of a publisher address, which is never fetched
        ("https://iopscience.iop.org/article/10.3847/2041-8213/ad1234", "doi",
         "10.3847/2041-8213/ad1234"),
        ("https://iopscience.iop.org/article/10.3847/2041-8213/ad1234/pdf", "doi",
         "10.3847/2041-8213/ad1234"),
        ("https://onlinelibrary.wiley.com/doi/full/10.1002/asna.20230001", "doi",
         "10.1002/asna.20230001"),
        ("https://example.org/view?doi=10.1093%2Fmnras%2Fstab1234", "doi",
         "10.1093/mnras/stab1234"),
        # arXiv's own DOI becomes the arXiv ID
        ("10.48550/arXiv.2401.01234", "arxiv", "2401.01234"),
        # arXiv IDs, versions dropped
        ("2401.01234", "arxiv", "2401.01234"),
        ("2401.01234v3", "arxiv", "2401.01234"),
        ("arXiv:1905.0123", "arxiv", "1905.0123"),
        ("https://arxiv.org/abs/2401.01234v2", "arxiv", "2401.01234"),
        ("https://arxiv.org/pdf/2401.01234.pdf", "arxiv", "2401.01234"),
        ("arxiv.org/pdf/2401.01234v1", "arxiv", "2401.01234"),
        ("https://arxiv.org/abs/astro-ph/0601001", "arxiv", "astro-ph/0601001"),
        ("astro-ph/0601001v2", "arxiv", "astro-ph/0601001"),
        # bibcodes, bare and as ADS links
        ("2021ApJ...908....4V", "bibcode", "2021ApJ...908....4V"),
        ("2024A&A...689A.350C", "bibcode", "2024A&A...689A.350C"),
        ("https://ui.adsabs.harvard.edu/abs/2021ApJ...908....4V/abstract", "bibcode",
         "2021ApJ...908....4V"),
        ("https://ui.adsabs.harvard.edu/abs/2024A%26A...689A.350C/abstract", "bibcode",
         "2024A&A...689A.350C"),
    ],
)
def test_identify(text, kind, value):
    assert pr.identify(text) == Identifier(kind, value)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "hello world",
        "AT2018hyz",
        "https://academic.oup.com/mnras/article/528/2/1234/7512345",  # no DOI in it
        "https://arxiv.org/list/astro-ph.HE/new",
        "https://ui.adsabs.harvard.edu/search/q=tde",
        "arXiv:not-an-id",
        "x" * 600,
    ],
)
def test_identify_rejects(text):
    with pytest.raises(pr.InvalidIdentifier):
        pr.identify(text)


# ---------------------------------------------------------------------------
# ADS lookup
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, docs, status=200):
        self.docs, self.status = docs, status

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    def json(self):
        return {"response": {"docs": self.docs, "numFound": len(self.docs)}}


class FakeSession:
    def __init__(self, docs=(), status=200, exc=None):
        self.docs, self.status, self.exc = list(docs), status, exc
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": params, "headers": headers})
        if self.exc:
            raise self.exc
        return FakeResponse(self.docs, self.status)


REFEREED = {
    "bibcode": "2021ApJ...908....4V",
    "title": ["Seventeen Tidal Disruption Events"],
    "pub": "The Astrophysical Journal",
    "year": "2021",
    "first_author": "van Velzen, S.",
    "identifier": ["2021ApJ...908....4V", "arXiv:2001.01409", "10.3847/1538-4357/aba123"],
    "property": ["ARTICLE", "REFEREED", "EPRINT_OPENACCESS"],
    "doi": ["10.3847/1538-4357/aba123"],
}
EPRINT = {
    "bibcode": "2020arXiv200101409V",
    "title": ["Seventeen Tidal Disruption Events"],
    "pub": "arXiv e-prints",
    "identifier": ["arXiv:2001.01409"],
    "property": ["EPRINT_OPENACCESS", "NOT REFEREED"],
    "doi": ["10.48550/arXiv.2001.01409"],
}


@pytest.mark.parametrize(
    "ident, query",
    [
        (Identifier("doi", "10.3847/x"), 'doi:"10.3847/x"'),
        (Identifier("arxiv", "2001.01409"), 'identifier:"arXiv:2001.01409"'),
        (Identifier("bibcode", "2021ApJ...908....4V"), 'identifier:"2021ApJ...908....4V"'),
    ],
)
def test_lookup_query(ident, query):
    s = FakeSession([REFEREED])
    pr.lookup(ident, token="tok", session=s)
    call = s.calls[0]
    assert call["params"]["q"] == query
    assert call["headers"]["Authorization"] == "Bearer tok"


def test_lookup_parses_and_prefers_refereed():
    s = FakeSession([EPRINT, REFEREED])
    info = pr.lookup(Identifier("arxiv", "2001.01409"), token="tok", session=s)
    assert info.bibcode == "2021ApJ...908....4V"
    assert info.refereed
    assert info.arxiv_id == "2001.01409"
    assert info.doi == "10.3847/1538-4357/aba123"
    assert info.title == "Seventeen Tidal Disruption Events"
    assert info.pub == "The Astrophysical Journal"


def test_lookup_eprint_only():
    info = pr.lookup(Identifier("arxiv", "2001.01409"), token="t", session=FakeSession([EPRINT]))
    assert not info.refereed
    assert info.doi is None  # arXiv's DOI is not the journal DOI


def test_lookup_not_found():
    assert pr.lookup(Identifier("doi", "10.1/none"), token="t", session=FakeSession([])) is None


@pytest.mark.parametrize(
    "session", [FakeSession(status=500), FakeSession(exc=ConnectionError("down"))]
)
def test_lookup_failure(session):
    with pytest.raises(pr.LookupFailed):
        pr.lookup(Identifier("doi", "10.1/x"), token="t", session=session)


def test_lookup_offline_samples(monkeypatch):
    monkeypatch.delenv("ADS_DEV_KEY", raising=False)
    ok = pr.lookup(pr.identify("10.0000/otter.sample.1"))
    assert ok.refereed and ok.arxiv_id
    assert pr.lookup(pr.identify("9901.00001")) is ok
    assert pr.lookup(pr.identify("10.1093/mnras/stab1234")) is None


def test_ineligible_reason():
    info = pr._paper(REFEREED)
    assert pr.ineligible_reason(info) is None
    assert "not refereed" in pr.ineligible_reason(pr._paper(EPRINT))
    no_arxiv = pr._paper({**REFEREED, "identifier": [REFEREED["bibcode"]]})
    assert "no arXiv version" in pr.ineligible_reason(no_arxiv)


# ---------------------------------------------------------------------------
# statuses
# ---------------------------------------------------------------------------


def test_every_status_and_reason_has_a_message():
    for status, reasons in pr.REASONS.items():
        for reason in reasons or [None]:
            assert pr.message(status, reason), (status, reason)
        assert status in pr.STATUS_LABELS


def test_ledger_mapping_uses_valid_statuses():
    for ledger_status, (status, reason) in pr.LEDGER_TO_REQUEST.items():
        allowed = pr.REASONS[status]
        assert (reason is None) if allowed is None else (reason in allowed), ledger_status
    assert pr.status_from_ledger("uploaded") == ("in_vetting", None)
    assert pr.status_from_ledger("rejected_triage") == ("declined", "rejected_triage")
    assert pr.status_from_ledger("awaiting_refereed") is None


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "requests.json"
    monkeypatch.setenv("OTTER_WEB_REQUESTS_FILE", str(path))
    return path


def _new(text="10.0000/otter.sample.1"):
    ident = pr.identify(text)
    return pr.create(text, ident, pr.SAMPLE_PAPERS[ident])


def test_create_and_get(store):
    req = _new()
    assert req["status"] == "pending_review"
    assert req["reason"] is None
    assert len(req["history"]) == 1
    assert pr.get(req["id"]) == req
    assert json.loads(store.read_text())[req["id"]]["paper"]["arxiv_id"] == "9901.00001"
    assert pr.get("nope") is None


def test_find_by_paper(store):
    req = _new()
    same = pr.SAMPLE_PAPERS[Identifier("arxiv", "9901.00001")]
    assert pr.find_by_paper(same)["id"] == req["id"]
    other = pr.SAMPLE_PAPERS[Identifier("doi", "10.0000/otter.sample.2")]
    assert pr.find_by_paper(other) is None


def test_list_requests(store):
    a = _new()
    b = _new("10.0000/otter.sample.2")
    pr.decline(a["id"], by="admin")
    assert {r["id"] for r in pr.list_requests()} == {a["id"], b["id"]}
    assert [r["id"] for r in pr.list_requests("pending_review")] == [b["id"]]
    assert [r["id"] for r in pr.list_requests("declined")] == [a["id"]]


def test_approve(store):
    req = _new()
    out = pr.approve(req["id"], by="vetting-user")
    assert out["status"] == "processing"
    assert out["history"][-1]["by"] == "vetting-user"
    with pytest.raises(ValueError, match="already processing"):
        pr.approve(req["id"])
    with pytest.raises(ValueError):
        pr.decline(req["id"])


def test_decline_with_note(store):
    req = _new()
    out = pr.decline(req["id"], note="  data is only in a figure ", by="vetting-user")
    assert (out["status"], out["reason"], out["note"]) == (
        "declined", "admin", "data is only in a figure"
    )
    assert pr.message(out["status"], out["reason"])


def test_set_status_validates(store):
    req = _new()
    with pytest.raises(ValueError, match="unknown status"):
        pr.set_status(req["id"], "uploaded")
    with pytest.raises(ValueError, match="needs a reason"):
        pr.set_status(req["id"], "declined")
    with pytest.raises(ValueError, match="needs a reason"):
        pr.set_status(req["id"], "failed", reason="no_machine_data")
    with pytest.raises(ValueError, match="takes no reason"):
        pr.set_status(req["id"], "in_vetting", reason="admin")
    with pytest.raises(KeyError):
        pr.set_status("nope", "processing")
    # what otterbot will do in stage 3
    pr.set_status(req["id"], "processing")
    out = pr.set_status(req["id"], *pr.status_from_ledger("no_machine_data"), by="otterbot")
    assert (out["status"], out["reason"]) == ("declined", "no_machine_data")
    assert [h["status"] for h in out["history"]] == ["pending_review", "processing", "declined"]


@pytest.mark.parametrize("doc", [REFEREED, EPRINT, {"bibcode": "2026ApJ...1....2B"}])
def test_parsing_matches_otterbot(doc):
    """Our ADS record parsing must agree with otterbot's (skipped without otterbot)"""
    ads = pytest.importorskip("otterbot.ads")
    ours, theirs = pr._paper(doc), ads._paper(doc)
    for f in ("bibcode", "arxiv_id", "title", "refereed", "pub", "doi", "first_author"):
        assert getattr(ours, f) == getattr(theirs, f), f


# ---------------------------------------------------------------------------
# otterbot's ledger
# ---------------------------------------------------------------------------

LEDGER_KEYS = [
    ("2401.01234", "2401.01234"),
    ("2401.01234v3", "2401.01234"),
    ("astro-ph/0601001", "astro-ph_0601001"),
]


@pytest.mark.parametrize("arxiv_id, key", LEDGER_KEYS)
def test_ledger_key(arxiv_id, key):
    assert pr.ledger_key(arxiv_id) == key


@pytest.mark.parametrize("arxiv_id", [a for a, _ in LEDGER_KEYS] + ["math.GT/0309136"])
def test_ledger_key_matches_otterbot(arxiv_id):
    ledger = pytest.importorskip("otterbot.ledger")
    assert pr.ledger_key(arxiv_id) == ledger.key_for(arxiv_id)


@pytest.mark.parametrize(
    "ledger_status, start",
    [
        ("uploaded", ("in_vetting", None)),
        ("rejected_triage", ("declined", "rejected_triage")),
        ("no_machine_data", ("declined", "no_machine_data")),
        ("needs_human", ("failed", "needs_human")),
        ("candidate", ("processing", None)),
        ("extracted", ("processing", None)),
        ("failed", ("processing", None)),  # otterbot retries it on its next run
        ("awaiting_refereed", None),
        ("something_new", None),
        (None, None),
    ],
)
def test_status_at_submit(ledger_status, start):
    got = pr.status_at_submit(ledger_status)
    assert (got[:2] if got else None) == start
    if ledger_status == "failed":
        assert "retry" in got[2]


# ---------------------------------------------------------------------------
# submit
# ---------------------------------------------------------------------------

S1 = "10.0000/otter.sample.1"  # refereed, arXiv 9901.00001


@pytest.fixture
def offline(store, monkeypatch):
    """Offline ADS samples, an empty request store, and a fake ledger"""
    monkeypatch.delenv("ADS_DEV_KEY", raising=False)
    ledger = {}
    monkeypatch.setattr(pr, "_ledger_reader", ledger.get)
    return ledger


def test_submit_errors(offline):
    assert "recognise" in pr.submit("hello").error
    assert "has no paper" in pr.submit("10.1093/mnras/stab1234").error
    assert "no arXiv version" in pr.submit("10.0000/otter.sample.2").error
    assert "not refereed" in pr.submit("10.0000/otter.sample.3").error
    assert pr.list_requests() == []  # nothing saved


def test_submit_ads_down(store):
    s = FakeSession(exc=ConnectionError("down"))
    assert "could not reach NASA ADS" in pr.submit(S1, token="t", session=s).error


def test_submit_new_then_earlier(offline):
    first = pr.submit(S1)
    assert first.request["status"] == "pending_review"
    assert not first.earlier and not first.from_ledger
    again = pr.submit("arxiv.org/abs/9901.00001v2")
    assert again.earlier and again.request["id"] == first.request["id"]
    assert len(pr.list_requests()) == 1


@pytest.mark.parametrize(
    "ledger_status, status, reason",
    [
        ("uploaded", "in_vetting", None),
        ("rejected_triage", "declined", "rejected_triage"),
        ("no_machine_data", "declined", "no_machine_data"),
        ("needs_human", "failed", "needs_human"),
        ("candidate", "processing", None),
        ("failed", "processing", None),
    ],
)
def test_submit_paper_in_ledger(offline, ledger_status, status, reason):
    offline["9901.00001"] = {"_key": "9901.00001", "status": ledger_status}
    res = pr.submit(S1)
    req = res.request
    assert res.from_ledger and not res.earlier
    assert (req["status"], req["reason"]) == (status, reason)
    assert req["history"] == [
        {"status": status, "reason": reason, "at": req["created"], "by": "otterbot"}
    ]
    assert pr.list_requests("pending_review") == []  # never sent for review
    # a second visitor lands on the same request
    assert pr.submit("9901.00001").request["id"] == req["id"]


def test_submit_ledger_awaiting_refereed_goes_to_review(offline):
    offline["9901.00001"] = {"status": "awaiting_refereed"}
    assert pr.submit(S1).request["status"] == "pending_review"


def test_submit_ledger_unreadable_goes_to_review(offline, monkeypatch):
    def broken(key):
        raise RuntimeError("collection not found")

    monkeypatch.setattr(pr, "_ledger_reader", broken)
    res = pr.submit(S1)
    assert res.request["status"] == "pending_review" and not res.from_ledger


def test_submit_without_ledger_reader(offline, monkeypatch):
    monkeypatch.setattr(pr, "_ledger_reader", None)
    assert pr.submit(S1).request["status"] == "pending_review"


def test_create_checks_status(store):
    ident = pr.identify(S1)
    with pytest.raises(ValueError):
        pr.create(S1, ident, pr.SAMPLE_PAPERS[ident], status="declined")
