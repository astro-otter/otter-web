import asyncio
import json

import pytest
from otter import Transient

from otter_web import mcp_server as m


def make(name, z=None, disc=None, cls="TDE", conf=3.3, unambiguous=True,
         phot=(), filters=(), dec=10.0):
    d = {
        "name": {"default_name": name, "alias": [{"value": name}, {"value": "AT" + name}]},
        "_ra": 150.0,
        "_dec": dec,
        "classification": {
            "spec_classed": 3 if conf >= 3 else 0,
            "unambiguous": unambiguous,
            "value": [{"object_class": cls, "confidence": conf, "default": True,
                       "reference": ["ref"]}],
        },
        "filter_alias": list(filters),
        "photometry": list(phot),
    }
    if z is not None:
        d["distance"] = [{"value": z, "distance_type": "redshift", "default": True,
                          "reference": ["ref"]}]
    if disc is not None:
        d["date_reference"] = [{"value": disc, "date_format": "mjd",
                                "date_type": "discovery", "default": True,
                                "reference": ["ref"]}]
    return Transient(d)


UVW2 = {"filter_key": "UVW2", "filter_name": "UVW2", "wave_eff": 2030, "wave_units": "AA"}
R = {"filter_key": "r", "filter_name": "r", "wave_eff": 620, "wave_units": "nm"}
J = {"filter_key": "J", "filter_name": "J", "wave_eff": 1.25, "wave_units": "um"}
VLA = {"filter_key": "6GHz", "filter_name": "6GHz", "freq_eff": 6, "freq_units": "GHz"}


def phot(keys, obs_type="uvoir", ignore=False):
    return {"raw": [1.0] * len(keys), "filter_key": list(keys), "obs_type": obs_type,
            "ignore": ignore, "reference": "ref", "date": [1] * len(keys)}


class FakeDB:
    def __init__(self, transients=(), aql=()):
        self.transients, self.aql = list(transients), list(aql)
        self.kwargs = None

    def query(self, **kwargs):
        self.kwargs = kwargs
        return self.transients

    def AQLQuery(self, query, **kwargs):
        self.aql_query = query
        return iter(self.aql)


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(m, "_db", lambda: fake)
    return fake


def call(tool, **args):
    content = asyncio.run(m.mcp.call_tool(tool, args))
    return json.loads(content[0].text)


def test_filter_wave_units():
    assert m._filter_wave_nm(UVW2) == pytest.approx(203)
    assert m._filter_wave_nm(J) == pytest.approx(1250)
    assert m._filter_wave_nm(VLA) == pytest.approx(5e7, rel=0.01)
    assert m._filter_wave_nm({"filter_key": "x"}) is None


def test_photometry_regimes():
    t = make("a", filters=[UVW2, R, J, VLA],
             phot=[phot(["UVW2", "r"]), phot(["J"], ignore=True), phot(["6GHz"], "radio")])
    assert m._photometry_regimes(t) == {"uvoir", "uv", "optical", "radio"}


def test_find_passes_query_kwargs(db):
    m._find_transients(classification="TDE", max_redshift=0.1, min_dec=-40,
                       spectroscopically_classified=True, unambiguous=True,
                       has_photometry_in=["uv", "radio"])
    assert db.kwargs == {"classification": "TDE", "maxz": 0.1, "mindec": -40,
                         "spec_classed": True, "has_radio_phot": True,
                         "has_uvoir_phot": True}
    # unambiguous is a post-filter, not passed to Otter.query
    assert "unambiguous" not in db.kwargs


def test_find_dedups_and_post_filters(db):
    uv = make("uv", z=0.05, disc=58400, filters=[UVW2], phot=[phot(["UVW2"])])
    db.transients = [
        uv, uv,                                             # duplicate class match
        make("noz", disc=58400, filters=[UVW2], phot=[phot(["UVW2"])]),
        make("nodisc", z=0.05, filters=[UVW2], phot=[phot(["UVW2"])]),
        make("optonly", z=0.05, disc=58400, filters=[R], phot=[phot(["r"])]),
        make("ambig", z=0.05, disc=58400, unambiguous=False, filters=[UVW2],
             phot=[phot(["UVW2"])]),
    ]
    found = m._find_transients(classification="TDE", require_redshift=True,
                               require_discovery_date=True, unambiguous=True,
                               has_photometry_in=["uv"])
    assert [t.default_name for t in found] == ["uv"]


@pytest.mark.parametrize("kwargs", [
    {}, {"has_photometry_in": ["radio"]}, {"ra": 10.0},
    {"classification": "TDE' OR 1==1"}, {"names": ['x"']},
])
def test_find_rejects_bad_input(db, kwargs):
    with pytest.raises(ValueError):
        m._find_transients(**kwargs)


def test_search_tool(db):
    db.transients = [make(f"t{i}", z=0.01 * i, disc=58400) for i in range(5)]
    out = call("search_transients", classification="TDE", max_redshift=0.1, limit=3)
    assert out["count"] == 5 and out["truncated"]
    r = out["results"][0]
    assert r["name"] == "t0" and r["classification"] == "TDE"
    assert r["discovery_mjd"] == 58400 and r["dec_deg"] == 10.0
    assert r["otter_url"].endswith("/transient/t0")


def test_photometry_and_peak(db, monkeypatch, tmp_path):
    import pandas as pd

    monkeypatch.setattr(m, "TMPDIR", tmp_path)
    tables = {
        "a": pd.DataFrame({"converted_flux": [18.5, 17.9, 17.0], "upperlimit": [False, False, True],
                           "filter_name": ["g", "r", "r"], "converted_date": [1, 2, 3],
                           "converted_wave": [480, 620, 620], "reference": "ref"}),
        "b": pd.DataFrame({"converted_flux": [19.5, 18.0], "upperlimit": [False, False],
                           "filter_name": ["UVW2", "g"], "converted_date": [1, 2],
                           "converted_wave": [203, 480], "reference": "ref"}),
    }
    db.transients = [make("a", filters=[R], phot=[phot(["r"])]),
                     make("b", filters=[UVW2, R], phot=[phot(["UVW2", "r"])])]
    for t in db.transients:
        monkeypatch.setattr(t, "clean_photometry",
                            lambda tab=tables[t.default_name], **kw: tab.copy(), raising=False)

    out = call("find_by_peak_magnitude", classification="SN", max_peak_mag=18.2)
    assert [(r["name"], r["peak_mag_ab"], r["peak_filter"]) for r in out["results"]] == [
        ("a", 17.9, "r"), ("b", 18.0, "g")]
    out = call("find_by_peak_magnitude", classification="SN", max_peak_mag=18.2, filters=["g"])
    assert [r["name"] for r in out["results"]] == ["b"]

    out = call("get_photometry", regime="uv", classification="TDE")
    assert out["n_rows"] == 1 and out["rows"][0]["filter_name"] == "UVW2"
    assert out["csv_url"].endswith(".csv") and len(list(tmp_path.glob("mcp-*.csv"))) == 1
    out = call("get_photometry", regime="uvoir", classification="TDE",
               include_upper_limits=False, max_rows=2)
    assert out["n_rows"] == 4 and out["truncated"] and len(out["rows"]) == 2
    assert out["points_per_object"] == {"a": 2, "b": 2}


def test_records_keep_small_floats():
    import numpy as np
    import pandas as pd

    df = pd.DataFrame({"f": [1.5e-13, np.nan], "ul": [True, False], "ref": [["a", "b"], "c"]})
    assert m._records(df) == [{"f": 1.5e-13, "ul": True, "ref": ["a", "b"]},
                              {"f": None, "ul": False, "ref": "c"}]


def test_run_aql(db):
    db.aql = [{"n": i} for i in range(10)]
    out = call("run_aql", query="FOR t IN transients RETURN t", limit=3)
    assert out == {"truncated": True, "results": [{"n": 0}, {"n": 1}, {"n": 2}]}
    with pytest.raises(Exception, match="read-only"):
        call("run_aql", query="FOR t IN transients REMOVE t IN transients")
