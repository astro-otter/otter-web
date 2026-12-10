"""
Helpers for the vetting pages that do not touch the UI, so they can be unit tested.
"""
import re
import logging
from copy import deepcopy

from otter import Transient
from otter.exceptions import OtterLimitationError

log = logging.getLogger("otter-log")

APPROVED_TAG = " | approved"
_APPROVED_RE = re.compile(r"\|\s*approved\s*$", re.IGNORECASE)
_OTTERBOT_RE = re.compile(r"^otterbot\s+\S+;\s*from\s+([^\s;]+)(.*)$")


def is_approved(comment: str) -> bool:
    return bool(_APPROVED_RE.search(comment or ""))


def parse_submitter(comment: str) -> dict:
    """
    Work out who submitted a vetting document from its schema_version.comment.

    Web uploads look like "Uploader:<name> | Email:<email>" and otterbot documents
    look like "otterbot <version>; from <bibcode>[; object already in OTTER]". Either
    may end in " | approved" once a vetter has approved it.
    """
    comment = _APPROVED_RE.sub("", comment or "").strip()

    m = _OTTERBOT_RE.match(comment)
    if m:
        return {
            "source": "otterbot",
            "bibcode": m.group(1),
            "in_otter": "already in otter" in m.group(2).lower(),
        }

    if comment.startswith("Uploader:"):
        parts = [p.strip() for p in comment.split("|")]
        name = parts[0].replace("Uploader:", "", 1).strip()
        email = parts[1].replace("Email:", "", 1).strip() if len(parts) > 1 else ""
        return {"source": "web", "name": name, "email": email}

    return {"source": "unknown", "comment": comment}


def _as_list(x):
    if x is None:
        return []
    return list(x) if isinstance(x, (list, tuple)) else [x]


def references(doc: dict) -> list[str]:
    """Every reference used by the photometry, falling back to reference_alias"""
    refs = []
    for p in doc.get("photometry", []):
        refs += _as_list(p.get("reference"))
    if not refs:
        refs = [r["name"] for r in doc.get("reference_alias", []) if "name" in r]
    return sorted(set(refs))


def summarize(doc: dict) -> dict:
    """One table row for a vetting document, read straight from the JSON"""
    comment = doc.get("schema_version", {}).get("comment", "")
    sub = parse_submitter(comment)

    n_points = 0
    obs_types = set()
    for p in doc.get("photometry", []):
        n_points += len(_as_list(p.get("raw")))
        obs_types.update(_as_list(p.get("obs_type")))

    if sub["source"] == "web":
        submitter = f"{sub['name']} <{sub['email']}>"
    elif sub["source"] == "otterbot":
        submitter = sub["bibcode"]
    else:
        submitter = sub.get("comment", "")

    return {
        "_key": doc.get("_key"),
        "name": doc.get("name", {}).get("default_name", "?"),
        "source": sub["source"],
        "submitter": submitter,
        "bibcode": sub.get("bibcode", ""),
        "refs": ", ".join(references(doc)),
        "n_points": n_points,
        "obs_types": ", ".join(sorted(obs_types)),
        "in_otter": "yes" if sub.get("in_otter") else "",
        "approved": is_approved(comment),
    }


def find_match(doc: dict, otter):
    """The OTTER transient(s) within the default cone of this document"""
    return otter.query(coords=Transient(deepcopy(doc)).get_skycoord())


def approve_dataset(doc: dict, otter, testing=False) -> str:
    """
    Merge a vetting document into the transients collection (or add it as a new
    transient) and return a short description of what happened. Raises on failure;
    the caller should only tag the vetting document as approved after this returns.
    """
    t = deepcopy(doc)
    for k in ("_id", "_key", "_rev", "_ra", "_dec"):
        t.pop(k, None)

    res = find_match(t, otter)
    if len(res) > 1:
        raise OtterLimitationError(
            "Multiple OTTER objects match these coordinates: "
            + ", ".join(r["name"]["default_name"] for r in res)
        )

    if len(res) == 1:
        existing = res[0]
        _key = existing["_key"]
        _id = str(existing["_id"])
        for k in ("_ra", "_dec", "_key", "_id", "_rev"):
            existing.pop(k, None)

        merged = Transient(t) + existing
        merged["_key"] = _key
        merged["_id"] = _id
        outcome = f"merged into {existing['name']['default_name']}"
    else:
        merged = t
        outcome = "added as a new transient"

    # with _id set this is a full overwrite (PUT) of the existing document,
    # otherwise a new document
    otter.upload(merged, collection="transients", testing=testing)
    log.info(f"Vetting document {doc.get('_key')}: {outcome}")
    return outcome


def _pick(v, i):
    if isinstance(v, (list, tuple)):
        return v[i] if i < len(v) else None
    return v


def photometry_rows(doc: dict) -> list[dict]:
    """Flatten the raw photometry blocks into one row per point, as uploaded"""
    rows = []
    for b, p in enumerate(doc.get("photometry", [])):
        source = "; ".join(
            pv.get("quote") or pv.get("source", "")
            for pv in p.get("provenance", [])
            if pv.get("field") == "raw"
        )
        for i in range(len(_as_list(p.get("raw")))):
            rows.append(
                {
                    "id": f"{b}-{i}",
                    "block": b,
                    "date": _pick(p.get("date"), i),
                    "date_format": _pick(p.get("date_format"), i),
                    "filter": _pick(p.get("filter_key"), i),
                    "value": _pick(p.get("raw"), i),
                    "error": _pick(p.get("raw_err"), i),
                    "units": _pick(p.get("raw_units"), i),
                    "upperlimit": "yes" if _pick(p.get("upperlimit"), i) else "",
                    "obs_type": _pick(p.get("obs_type"), i),
                    "telescope": _pick(p.get("telescope"), i),
                    # the reference applies to the whole block
                    "reference": ", ".join(_as_list(p.get("reference"))),
                    "source": source,
                }
            )
    return rows
