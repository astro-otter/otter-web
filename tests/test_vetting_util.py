import json
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# load the module directly: importing otter_web.client connects to the database
_spec = importlib.util.spec_from_file_location(
    "vetting_util", ROOT / "otter-web/src/otter_web/client/vetting_util.py"
)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
parse_submitter, is_approved, summarize = (
    _mod.parse_submitter, _mod.is_approved, _mod.summarize
)


@pytest.mark.parametrize(
    "comment, expected",
    [
        ("Uploader:Jane Doe | Email:jane@x.edu",
         {"source": "web", "name": "Jane Doe", "email": "jane@x.edu"}),
        ("Uploader:Jane Doe | Email:jane@x.edu | approved",
         {"source": "web", "name": "Jane Doe", "email": "jane@x.edu"}),
        ("otterbot 0.1.0; from 2024ApJ...974..241A",
         {"source": "otterbot", "bibcode": "2024ApJ...974..241A", "in_otter": False}),
        ("otterbot 0.1.0; from 2024ApJ...974..241A; object already in OTTER | approved",
         {"source": "otterbot", "bibcode": "2024ApJ...974..241A", "in_otter": True}),
        ("Copied from sn.space", {"source": "unknown", "comment": "Copied from sn.space"}),
        ("", {"source": "unknown", "comment": ""}),
    ],
)
def test_parse_submitter(comment, expected):
    assert parse_submitter(comment) == expected


def test_is_approved():
    assert is_approved("Uploader:a | Email:b | approved")
    assert is_approved("otterbot 0.1.0; from X | Approved ")
    assert not is_approved("Uploader:Approved Person | Email:b")
    assert not is_approved(None)


def test_summarize_otterbot_doc():
    path = ROOT / "otterbot/runs/opus8-rb3/2024ApJ___974__241A/002.json"
    if not path.exists():
        pytest.skip("otterbot sample output not available")
    doc = json.loads(path.read_text())
    doc["_key"] = "123"
    row = summarize(doc)
    assert row["_key"] == "123"
    assert row["name"] == "2019azh"
    assert row["source"] == "otterbot"
    assert row["bibcode"] == "2024ApJ...974..241A"
    assert row["n_points"] > 0
    assert "radio" in row["obs_types"]
    assert "2024ApJ...974..241A" in row["refs"]
    assert row["approved"] is False


def test_summarize_unknown_doc():
    doc = {
        "schema_version": {"comment": "whatever"},
        "name": {"default_name": "SN X"},
        "photometry": [
            {"raw": [1, 2, 3], "obs_type": ["uvoir"] * 3, "reference": ["A"]},
            {"raw": 5, "obs_type": "radio", "reference": "B"},
        ],
    }
    row = summarize(doc)
    assert row["n_points"] == 4
    assert row["obs_types"] == "radio, uvoir"
    assert row["refs"] == "A, B"
    assert row["source"] == "unknown"


def test_photometry_rows():
    doc = {
        "photometry": [
            {
                "raw": [1.0, 2.0], "raw_err": [0.1, 0.2], "raw_units": "mJy",
                "date": [1, 2], "date_format": "mjd", "filter_key": ["3GHz", "5GHz"],
                "obs_type": "radio", "upperlimit": [True, False],
                "reference": "B", "provenance": [{"field": "raw", "quote": "T1"}],
            }
        ]
    }
    rows = _mod.photometry_rows(doc)
    assert [r["value"] for r in rows] == [1.0, 2.0]
    assert rows[0]["upperlimit"] == "yes" and rows[1]["upperlimit"] == ""
    assert rows[1]["units"] == "mJy" and rows[1]["filter"] == "5GHz"
    assert rows[0]["reference"] == "B" and rows[0]["source"] == "T1"
