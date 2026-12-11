"""
Model Context Protocol (MCP) server that lets AI agents query OTTER.

It is served over streamable HTTP at ``/mcp`` by the NiceGUI app (see start.py).
The tools wrap ``Otter.query`` and ``Transient.clean_photometry`` and add the
filters that ``Otter.query`` does not have (discovery date known, redshift known,
UV/optical/IR coverage, peak magnitude).
"""

import json
import re
import time
import uuid
from pathlib import Path
from typing import Literal

import anyio
import astropy.units as u
import pandas as pd
from astropy.coordinates import SkyCoord
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from otter.exceptions import FailedQueryError

from .config import OTTER_WEB_PUBLIC_URL

# UV/optical/IR boundaries (nm) used to split OTTER's single "uvoir" obs_type
UV_MAX_NM = 320
OPTICAL_MAX_NM = 1000

DEFAULT_FLUX_UNIT = {
    "radio": "mJy",
    "xray": "erg/(s cm2)",
    "uvoir": "mag(AB)",
    "uv": "mag(AB)",
    "optical": "mag(AB)",
    "ir": "mag(AB)",
}

PHOT_COLUMNS = [
    "name",
    "converted_flux",
    "converted_flux_err",
    "converted_flux_unit",
    "converted_date",
    "converted_date_unit",
    "converted_wave",
    "converted_wave_unit",
    "converted_freq",
    "converted_freq_unit",
    "filter_name",
    "telescope",
    "obs_type",
    "upperlimit",
    "reference",
    "human_readable_refs",
]

TMPDIR = Path(__file__).parent / "tmp"
CSV_MAX_AGE_S = 24 * 3600

_UNSAFE = re.compile(r"[\"'`\\]")
_AQL_WRITE = re.compile(r"\b(INSERT|UPDATE|REPLACE|REMOVE|UPSERT)\b", re.IGNORECASE)

Regime = Literal["radio", "uvoir", "xray", "uv", "optical", "ir"]

mcp = FastMCP(
    "OTTER",
    instructions=(
        "OTTER (Open mulTiwavelength Transient Event Repository) is a catalog of "
        "~25,000 astronomical transients (supernovae, TDEs, GRBs, ...) with "
        "metadata and published radio, UV/optical/IR and X-ray photometry. Use "
        "search_transients to find objects, get_photometry for their light "
        "curves, find_by_peak_magnitude for brightness cuts, and run_aql only "
        "when the other tools cannot express the query."
    ),
    stateless_http=True,
    json_response=True,
    streamable_http_path="/mcp",
    # this is a public, read-only server behind a reverse proxy, so the
    # localhost-only Host header check FastMCP enables by default must be off
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


def _db():
    # imported lazily so the module can be imported (and tested) without a
    # database connection
    from .client.search_util import db

    return db


def _check_safe(value, what):
    # Otter.query pastes its string arguments straight into AQL
    if value is not None and _UNSAFE.search(value):
        raise ValueError(f"{what} may not contain quotes or backslashes: {value!r}")
    return value


def _as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def _filter_wave_nm(alias):
    """Effective wavelength in nm of one filter_alias entry, or None."""
    try:
        if alias.get("wave_eff") is not None:
            unit = alias.get("wave_units") or "nm"
            return (float(alias["wave_eff"]) * u.Unit(unit)).to(u.nm).value
        if alias.get("freq_eff") is not None:
            unit = alias.get("freq_units") or "GHz"
            freq = float(alias["freq_eff"]) * u.Unit(unit)
            return freq.to(u.nm, equivalencies=u.spectral()).value
    except (ValueError, TypeError, u.UnitsError):
        return None
    return None


def _in_regime(wave_nm, regime):
    if regime == "uv":
        return wave_nm < UV_MAX_NM
    if regime == "optical":
        return UV_MAX_NM <= wave_nm <= OPTICAL_MAX_NM
    if regime == "ir":
        return wave_nm > OPTICAL_MAX_NM
    raise ValueError(f"not a uvoir sub-regime: {regime}")


def _photometry_regimes(t):
    """Set of regimes (radio, uvoir, xray, uv, optical, ir) with non-ignored data."""
    waves = {a["filter_key"]: _filter_wave_nm(a) for a in t.get("filter_alias", [])}
    regimes = set()
    for p in t.get("photometry", []):
        if p.get("ignore"):
            continue
        obs_types = p.get("obs_type")
        keys = p.get("filter_key")
        if not isinstance(obs_types, list):
            obs_types = [obs_types] * len(_as_list(p.get("raw")))
        if not isinstance(keys, list):
            keys = [keys] * len(obs_types)
        for obs_type, key in zip(obs_types, keys):
            regimes.add(obs_type)
            if obs_type == "uvoir" and waves.get(key) is not None:
                for sub in ("uv", "optical", "ir"):
                    if _in_regime(waves[key], sub):
                        regimes.add(sub)
    regimes.discard(None)
    return regimes


def _redshift(t):
    try:
        return t.get_redshift()
    except (KeyError, ValueError, TypeError):
        return None


def _discovery_date(t):
    try:
        return t.get_discovery_date()
    except (KeyError, ValueError, TypeError):
        return None


def _find_transients(
    names=None,
    ra=None,
    dec=None,
    radius_arcsec=5.0,
    classification=None,
    min_redshift=None,
    max_redshift=None,
    min_dec=None,
    max_dec=None,
    spectroscopically_classified=False,
    unambiguous=False,
    has_photometry_in=None,
    require_discovery_date=False,
    require_redshift=False,
):
    """Run Otter.query and apply the filters it lacks. Returns full Transients."""
    names = [_check_safe(n, "name") for n in _as_list(names)]
    _check_safe(classification, "classification")
    has_photometry_in = _as_list(has_photometry_in)
    if (ra is None) != (dec is None):
        raise ValueError("give both ra and dec for a cone search")

    kwargs = {}
    if names:
        kwargs["names"] = names
    if ra is not None:
        kwargs["coords"] = SkyCoord(ra, dec, unit="deg")
        kwargs["radius"] = radius_arcsec
    if classification:
        kwargs["classification"] = classification
    if min_redshift is not None:
        kwargs["minz"] = min_redshift
    if max_redshift is not None:
        kwargs["maxz"] = max_redshift
    if min_dec is not None:
        kwargs["mindec"] = min_dec
    if max_dec is not None:
        kwargs["maxdec"] = max_dec
    if spectroscopically_classified:
        kwargs["spec_classed"] = True
    if not kwargs and not (unambiguous or require_discovery_date or require_redshift):
        raise ValueError(
            "give at least one object filter besides has_photometry_in; "
            "OTTER has ~25,000 transients"
        )
    for regime in ("radio", "uvoir", "xray"):
        if regime in has_photometry_in:
            kwargs[f"has_{regime}_phot"] = True
    if {"uv", "optical", "ir"} & set(has_photometry_in):
        kwargs["has_uvoir_phot"] = True

    transients = _db().query(**kwargs)

    out, seen = [], set()
    for t in transients:
        # classification matching returns one row per matching class entry
        if t.default_name in seen:
            continue
        seen.add(t.default_name)
        # applied here rather than in Otter.query, which builds invalid AQL
        # when spec_classed and unambiguous are both set
        if unambiguous and not t.get("classification", {}).get("unambiguous"):
            continue
        if require_redshift and _redshift(t) is None:
            continue
        if require_discovery_date and _discovery_date(t) is None:
            continue
        if has_photometry_in and not set(has_photometry_in) <= _photometry_regimes(t):
            continue
        out.append(t)
    return out


def _summarize(t):
    cls = t.get_classification() if "classification" in t else None
    disc = _discovery_date(t)
    aliases = sorted({a["value"] for a in t.get("name", {}).get("alias", [])})
    return {
        "name": t.default_name,
        "aliases": aliases,
        "ra_deg": t.get("_ra"),
        "dec_deg": t.get("_dec"),
        "redshift": _redshift(t),
        "classification": cls[0] if cls else None,
        "class_confidence": cls[1] if cls else None,
        "spec_classed": t.get("classification", {}).get("spec_classed"),
        "unambiguous": t.get("classification", {}).get("unambiguous"),
        "discovery_date": disc.isot if disc is not None else None,
        "discovery_mjd": float(disc.mjd) if disc is not None else None,
        "photometry_regimes": sorted(_photometry_regimes(t)),
        "otter_url": f"{OTTER_WEB_PUBLIC_URL.rstrip('/')}/transient/{t.default_name}",
    }


def _clean_photometry(transients, regime, flux_unit):
    """Concatenated cleaned photometry for one regime, like Otter.get_phot."""
    obs_type = "uvoir" if regime in ("uv", "optical", "ir") else regime
    frames = []
    for t in transients:
        try:
            phot = t.clean_photometry(flux_unit=flux_unit, obs_type=obs_type)
        except FailedQueryError:
            continue
        if len(phot) == 0:
            continue
        phot["name"] = t.default_name
        frames.append(phot)
    if not frames:
        return pd.DataFrame(columns=PHOT_COLUMNS)
    phot = pd.concat(frames, ignore_index=True)
    phot = phot[[c for c in PHOT_COLUMNS if c in phot]]
    if obs_type != regime:
        waves = pd.to_numeric(phot["converted_wave"], errors="coerce")
        phot = phot[waves.map(lambda w: pd.notna(w) and _in_regime(w, regime))]
    return phot


def _jsonable(o):
    return o.item() if hasattr(o, "item") else str(o)


def _records(df):
    # NaN -> None and numpy scalars -> Python; not df.to_json, which rounds
    # to 10 decimal places and zeroes X-ray fluxes (~1e-12 erg/s/cm2)
    records = df.astype(object).where(df.notna(), None).to_dict("records")
    return json.loads(json.dumps(records, default=_jsonable))


def _write_csv(df):
    TMPDIR.mkdir(exist_ok=True)
    now = time.time()
    for old in TMPDIR.glob("mcp-*.csv"):
        if now - old.stat().st_mtime > CSV_MAX_AGE_S:
            old.unlink(missing_ok=True)
    path = TMPDIR / f"mcp-{uuid.uuid4().hex}.csv"
    df.to_csv(path, index=False)
    return f"{OTTER_WEB_PUBLIC_URL.rstrip('/')}/tmp/{path.name}"


# --------------------------------------------------------------------------
# tools
# --------------------------------------------------------------------------

_FILTER_DOC = """
    Object filters (all optional, but give at least one):
        names: transient names or aliases, matched exactly (e.g. "AT2018hyz",
            "ASASSN-14li").
        ra, dec, radius_arcsec: cone search, ICRS degrees, radius in arcsec.
        classification: class root, matched as a substring, e.g. "TDE", "SN"
            (all supernovae), "SN Ia", "SN II", "SLSN", "GRB", "AGN", "FRB".
        min_redshift, max_redshift: redshift range (objects without a redshift
            are excluded when either is set).
        min_dec, max_dec: declination range in degrees. Observatory limits:
            VLA dec > -40, ALMA/MeerKAT/ATCA dec < +40 (roughly).
        spectroscopically_classified: only objects with a spectroscopic
            classification (OTTER spec_classed >= 1).
        unambiguous: only objects whose classifications all agree.
        has_photometry_in: require data in each listed regime: "radio",
            "uvoir" (any UV/optical/IR), "xray", or the uvoir sub-ranges "uv"
            (< 320 nm), "optical" (320-1000 nm), "ir" (> 1000 nm).
        require_discovery_date: only objects with a known discovery date.
        require_redshift: only objects with a known redshift.
"""


@mcp.tool()
async def search_transients(
    names: list[str] | None = None,
    ra: float | None = None,
    dec: float | None = None,
    radius_arcsec: float = 5.0,
    classification: str | None = None,
    min_redshift: float | None = None,
    max_redshift: float | None = None,
    min_dec: float | None = None,
    max_dec: float | None = None,
    spectroscopically_classified: bool = False,
    unambiguous: bool = False,
    has_photometry_in: list[Regime] | None = None,
    require_discovery_date: bool = False,
    require_redshift: bool = False,
    limit: int = 100,
) -> dict:
    """Find OTTER transients and return their metadata.

    Each result has name, aliases, ra_deg, dec_deg, redshift, default
    classification and its confidence, spec_classed, discovery date (ISO and
    MJD), the photometry regimes with data, and a link to its OTTER page.
    """

    def run():
        found = _find_transients(
            names=names,
            ra=ra,
            dec=dec,
            radius_arcsec=radius_arcsec,
            classification=classification,
            min_redshift=min_redshift,
            max_redshift=max_redshift,
            min_dec=min_dec,
            max_dec=max_dec,
            spectroscopically_classified=spectroscopically_classified,
            unambiguous=unambiguous,
            has_photometry_in=has_photometry_in,
            require_discovery_date=require_discovery_date,
            require_redshift=require_redshift,
        )
        n = max(1, min(limit, 1000))
        return {
            "count": len(found),
            "truncated": len(found) > n,
            "results": [_summarize(t) for t in found[:n]],
        }

    return await anyio.to_thread.run_sync(run)


@mcp.tool()
async def get_photometry(
    regime: Regime,
    names: list[str] | None = None,
    ra: float | None = None,
    dec: float | None = None,
    radius_arcsec: float = 5.0,
    classification: str | None = None,
    min_redshift: float | None = None,
    max_redshift: float | None = None,
    min_dec: float | None = None,
    max_dec: float | None = None,
    spectroscopically_classified: bool = False,
    unambiguous: bool = False,
    has_photometry_in: list[Regime] | None = None,
    require_discovery_date: bool = False,
    require_redshift: bool = False,
    flux_unit: str | None = None,
    include_upper_limits: bool = True,
    max_rows: int = 500,
) -> dict:
    """Get cleaned, unit-converted photometry for the matching transients.

    regime: "radio", "xray", "uvoir" (all UV/optical/IR), or one of its
        sub-ranges "uv" (< 320 nm), "optical" (320-1000 nm), "ir" (> 1000 nm).
    flux_unit: astropy unit string. Defaults: mag(AB) for UV/optical/IR, mJy
        for radio, erg/(s cm2) for X-ray.
    Dates are MJD, wavelengths nm, frequencies GHz. UV/optical/IR data are
    corrected for Milky Way extinction. Points flagged as bad in OTTER are
    dropped.

    Returns a summary (number of points per object and per filter), up to
    max_rows rows inline, and csv_url: a link to the full table as CSV (kept
    for a day). If truncated is true, give the user the csv_url rather than
    paging.
    """

    def run():
        found = _find_transients(
            names=names,
            ra=ra,
            dec=dec,
            radius_arcsec=radius_arcsec,
            classification=classification,
            min_redshift=min_redshift,
            max_redshift=max_redshift,
            min_dec=min_dec,
            max_dec=max_dec,
            spectroscopically_classified=spectroscopically_classified,
            unambiguous=unambiguous,
            has_photometry_in=(has_photometry_in or []) + [regime],
            require_discovery_date=require_discovery_date,
            require_redshift=require_redshift,
        )
        phot = _clean_photometry(found, regime, flux_unit or DEFAULT_FLUX_UNIT[regime])
        if not include_upper_limits:
            phot = phot[~phot["upperlimit"].astype(bool)]
        n = max(0, min(max_rows, 5000))
        return {
            "n_objects": int(phot["name"].nunique()),
            "n_rows": len(phot),
            "truncated": len(phot) > n,
            "points_per_object": phot["name"].value_counts().to_dict(),
            "points_per_filter": phot["filter_name"].astype(str).value_counts().to_dict(),
            "csv_url": _write_csv(phot) if len(phot) else None,
            "rows": _records(phot.head(n)),
        }

    return await anyio.to_thread.run_sync(run)


@mcp.tool()
async def find_by_peak_magnitude(
    max_peak_mag: float,
    filters: list[str] | None = None,
    names: list[str] | None = None,
    ra: float | None = None,
    dec: float | None = None,
    radius_arcsec: float = 5.0,
    classification: str | None = None,
    min_redshift: float | None = None,
    max_redshift: float | None = None,
    min_dec: float | None = None,
    max_dec: float | None = None,
    spectroscopically_classified: bool = False,
    unambiguous: bool = False,
    require_discovery_date: bool = False,
    require_redshift: bool = False,
    limit: int = 100,
) -> dict:
    """Find transients whose brightest observed UV/optical/IR magnitude is
    brighter (numerically smaller) than max_peak_mag.

    The peak is the brightest detection (upper limits excluded) in apparent AB
    magnitudes, corrected for Milky Way extinction, taken from the observed
    points (no light-curve fit), so sparsely sampled objects may have a
    fainter peak than their true one. filters: only consider these filter
    names (e.g. ["g", "r"]); default is all filters.

    Results are sorted brightest first, with the filter and MJD of the peak.
    """

    def run():
        found = _find_transients(
            names=names,
            ra=ra,
            dec=dec,
            radius_arcsec=radius_arcsec,
            classification=classification,
            min_redshift=min_redshift,
            max_redshift=max_redshift,
            min_dec=min_dec,
            max_dec=max_dec,
            spectroscopically_classified=spectroscopically_classified,
            unambiguous=unambiguous,
            has_photometry_in=["uvoir"],
            require_discovery_date=require_discovery_date,
            require_redshift=require_redshift,
        )
        phot = _clean_photometry(found, "uvoir", "mag(AB)")
        phot = phot[~phot["upperlimit"].astype(bool)]
        if filters:
            phot = phot[phot["filter_name"].isin(filters)]
        phot = phot.assign(mag=pd.to_numeric(phot["converted_flux"], errors="coerce"))
        phot = phot.dropna(subset=["mag"])
        peaks = phot.loc[phot.groupby("name")["mag"].idxmin()] if len(phot) else phot
        peaks = peaks[peaks["mag"] < max_peak_mag].sort_values("mag")
        n = max(1, min(limit, 1000))
        results = [
            {
                "name": row["name"],
                "peak_mag_ab": row["mag"],
                "peak_filter": row["filter_name"],
                "peak_mjd": row["converted_date"],
                "reference": row["reference"],
            }
            for row in _records(peaks.head(n))
        ]
        return {"count": len(peaks), "truncated": len(peaks) > n, "results": results}

    return await anyio.to_thread.run_sync(run)


@mcp.tool()
async def run_aql(query: str, bind_vars: dict | None = None, limit: int = 200) -> dict:
    """Run a read-only ArangoDB AQL query against the OTTER database.

    Use only when the other tools cannot express the question. The collection
    is `transients`; each document has (among others):
        name.default_name, name.alias[*].value
        _ra, _dec (degrees)
        classification.value[*].{object_class, confidence, default},
            classification.spec_classed (0-3), classification.unambiguous
        distance[*].{value, distance_type ("redshift", "luminosity", ...)}
        date_reference[*].{value, date_format, date_type ("discovery", ...)}
        photometry[*].{raw, raw_err, raw_units, date, filter_key, obs_type
            ("radio"|"uvoir"|"xray"), upperlimit, telescope, reference}
        filter_alias[*].{filter_key, filter_name, wave_eff, wave_units}
    Example: FOR t IN transients FILTER t._dec > -40 LIMIT 10
             RETURN t.name.default_name
    Returns at most `limit` results (max 1000).
    """
    if _AQL_WRITE.search(query):
        raise ValueError("run_aql is read-only; INSERT/UPDATE/REPLACE/REMOVE/UPSERT are not allowed")
    n = max(1, min(limit, 1000))

    def run():
        cursor = _db().AQLQuery(query, bindVars=bind_vars or {}, rawResults=True, batchSize=n + 1)
        results = []
        for r in cursor:
            results.append(r)
            if len(results) > n:
                break
        return {"truncated": len(results) > n, "results": results[:n]}

    return await anyio.to_thread.run_sync(run)
