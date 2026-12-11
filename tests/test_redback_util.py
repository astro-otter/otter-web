import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# import by path: importing otter_web.client connects to the database
CLIENT_DIR = Path(__file__).resolve().parents[1] / "src" / "otter_web" / "client"
sys.path.insert(0, str(CLIENT_DIR))
import redback_exclusions as excl  # noqa: E402
import redback_util as ru  # noqa: E402

REGISTRY = ru.build_registry()


def _defaults(name, redshift=None):
    specs, fixed = ru.parameter_specs(name, redshift=redshift)
    values = {s.name: s.default for s in specs}
    return specs, fixed, values, ru.to_model_params(specs, values, fixed)


def test_registry_has_only_models():
    assert len(REGISTRY) > 50
    for name, info in REGISTRY.items():
        assert not name.startswith("_")
        assert name not in excl.EXCLUDED_MODELS
        assert name not in excl.BROKEN_MODELS
        assert "bolometric" not in name
        assert info.category in excl.INCLUDED_MODULES.values()
        assert info.views and info.default_view in info.views
    for helper in ("namedtuple", "lambda_to_nu", "citation_wrapper", "fred", "basic_magnetar"):
        assert helper not in REGISTRY


def test_views():
    assert REGISTRY["arnett"].views == ("lightcurve", "sed")
    assert REGISTRY["arnett"].default_view == "lightcurve"
    assert REGISTRY["synchrotron_ism"].default_view == "sed"
    assert REGISTRY["blackbody_spectrum_at_z"].views == ("sed",)
    assert REGISTRY["blackbody_spectrum_at_z"].xkind == "angstrom"
    assert REGISTRY["band_function_high_energy"].xkind == "kev"


def test_exclusion_reason():
    assert ru.exclusion_reason("arnett") is None
    assert ru.exclusion_reason("arnett_bolometric")
    assert ru.exclusion_reason("namedtuple") == "helper function, not a model"
    assert ru.exclusion_reason("salt2")
    assert ru.exclusion_reason("salt2", explicit=False) is None
    assert ru.exclusion_reason("voigt_profile", explicit=False)


def test_parameter_specs_scales_and_t0():
    specs, fixed = ru.parameter_specs("arnett")
    by_name = {s.name: s for s in specs}
    assert by_name["mej"].scale == "log"
    assert by_name["mej"].label.startswith("log10")
    assert by_name["redshift"].scale == "linear"
    assert by_name["redshift"].default == pytest.approx(ru.DEFAULT_REDSHIFT)
    assert "t0" in by_name
    assert by_name["mej"].to_model(by_name["mej"].to_slider(3.0)) == pytest.approx(3.0)
    # spectral models have no time axis, so no t0
    assert "t0" not in {s.name for s in ru.parameter_specs("blackbody_spectrum_at_z")[0]}


def test_parameter_specs_known_redshift():
    z = 0.002  # below the prior minimum of 0.01
    specs, _ = ru.parameter_specs("arnett", redshift=z)
    zspec = next(s for s in specs if s.name == "redshift")
    assert zspec.default == z
    assert zspec.min <= z <= zspec.max


def test_default_overrides():
    _, _, values, _ = _defaults("csm_interaction")
    assert values["eta"] == 2.0


def test_latex_to_text():
    assert ru.latex_to_text(r"$M_{\mathrm{ej}}~(M_\odot)$") == "M_ej (M_☉)"
    assert ru.latex_to_text(r"$\log_{10}~n_{\mathrm{ism}}$") == "log10 n_ism"


@pytest.mark.parametrize("name", list(REGISTRY))
def test_every_model_evaluates(name):
    """Every model on the page gives a finite flux at its defaults."""
    info = REGISTRY[name]
    specs, fixed, values, params = _defaults(name)
    if "lightcurve" in info.views:
        tmax = min(info.max_time_days or 300, 300)
        times = ru.model_time_grid(info, 0.0, tmax, n=50, redshift=params.get("redshift", 0))
        flux = ru.evaluate_lightcurve(info, params, list(ru.default_frequencies(info).values())[0], times)
    else:
        epoch = 10.0 if info.takes_time else None
        flux = ru.evaluate_sed(info, params, ru.sed_grid(info, n=50), time=epoch)
    assert np.isfinite(flux).any()


def test_evaluate_respects_time_limits():
    info = REGISTRY["two_component_kilonova_model"]
    _, _, _, params = _defaults(info.name)
    times = np.array([0.5, 2.0, info.max_time_days * 3])
    flux = ru.evaluate_lightcurve(info, params, 4.8e14, times)
    assert np.isfinite(flux[:2]).all() and np.isnan(flux[2])


def test_evaluate_at_matches_lightcurve():
    info = REGISTRY["arnett"]
    _, _, _, params = _defaults("arnett")
    times = np.array([5.0, 20.0, 10.0, 40.0])
    freqs = np.array([4.8e14, 6.3e14, 4.8e14, 6.3e14])
    flux = ru.evaluate_at(info, params, times, freqs)
    r = ru.evaluate_lightcurve(info, params, 4.8e14, np.array([5.0, 10.0]))
    assert flux[[0, 2]] == pytest.approx(r)


def test_spectral_unit_conversion():
    """A blackbody in f_lambda, converted to f_nu, peaks where Wien says."""
    info = REGISTRY["blackbody_spectrum_at_z"]
    specs, fixed, values, params = _defaults(info.name)
    params.update(redshift=0.01, temp=10000.0)
    nu = np.logspace(13, 16, 400)
    flux = ru.evaluate_sed(info, params, nu)
    peak = nu[np.nanargmax(flux)] * (1 + 0.01)
    assert peak == pytest.approx(5.879e10 * 10000.0, rel=0.05)


def _fake_phot():
    rows = []
    for band, freq, obs in [("r", 4.8e14, "uvoir"), ("g", 6.3e14, "uvoir"), ("L", 1.5e9, "radio")]:
        for mjd in [60000, 60005, 60010]:
            rows.append(dict(converted_date=mjd, converted_freq=freq, converted_flux=1.0,
                             converted_flux_err=0.1, upperlimit=False, filter_name=band,
                             obs_type=obs, telescope="T", human_readable_refs="Ref"))
    rows.append(dict(converted_date=60020, converted_freq=1.5e9, converted_flux=0.5,
                     converted_flux_err=0, upperlimit=True, filter_name="L",
                     obs_type="radio", telescope="T", human_readable_refs="Ref"))
    rows.append(dict(converted_date=60001, converted_freq=4.8e14, converted_flux=np.nan,
                     converted_flux_err=0.1, upperlimit=False, filter_name="r",
                     obs_type="uvoir", telescope="T", human_readable_refs="Ref"))
    return pd.DataFrame(rows)


def test_prepare_data_and_bands():
    df = ru.prepare_data(_fake_phot(), ref_mjd=60000)
    assert list(df.columns) == ru.DATA_COLUMNS
    assert len(df) == 10  # NaN flux dropped
    assert df.phase.min() == 0 and df.phase.max() == 20
    bands = ru.summarize_bands(df)
    assert list(bands.band) == ["L", "r", "g"]
    assert bands.set_index("band").loc["L", "n_det"] == 3
    assert ru.default_bands(bands, REGISTRY["arnett"]) == ["r", "g"] or \
        ru.default_bands(bands, REGISTRY["arnett"]) == ["g", "r"]
    assert ru.default_bands(bands, REGISTRY["synchrotron_ism"]) == ["L"]
    assert len(ru.sed_window(df, 5, 1)) == 3


def test_fit_recovers_injected_parameters():
    info = REGISTRY["arnett"]
    specs, fixed, values, _ = _defaults("arnett", redshift=0.02)
    truth = dict(values)
    by_name = {s.name: s for s in specs}
    truth["mej"] = by_name["mej"].to_slider(2.0)
    truth["f_nickel"] = by_name["f_nickel"].to_slider(0.1)
    truth["t0"] = -3.0
    params = ru.to_model_params(specs, truth, fixed)
    phase = np.tile(np.linspace(2, 60, 15), 2)
    freq = np.repeat([4.8e14, 6.3e14], 15)
    flux = ru.evaluate_at(info, params, phase - truth["t0"], freq)
    data = pd.DataFrame(dict(phase=phase, freq=freq, flux=flux, err=0.02 * flux,
                             upperlimit=False, band="x", obs_type="uvoir", telescope="", ref=""))

    locked = {s.name for s in specs} - {"mej", "f_nickel", "t0"}
    start = dict(truth, mej=by_name["mej"].to_slider(0.5), f_nickel=by_name["f_nickel"].to_slider(0.3), t0=0.0)
    result = ru.fit(info, specs, fixed, start, locked, data, timeout=60)
    assert result.redchi2 < 1
    assert 10 ** result.values["mej"] == pytest.approx(2.0, rel=0.1)
    assert 10 ** result.values["f_nickel"] == pytest.approx(0.1, rel=0.1)
    assert result.values["t0"] == pytest.approx(-3.0, abs=0.5)
    assert set(result.errors) == {"mej", "f_nickel", "t0"}


def test_fit_requires_free_parameters_and_data():
    info = REGISTRY["arnett"]
    specs, fixed, values, _ = _defaults("arnett")
    data = ru.prepare_data(_fake_phot(), 60000)
    with pytest.raises(ValueError):
        ru.fit(info, specs, fixed, values, {s.name for s in specs}, data)
    with pytest.raises(ValueError):
        ru.fit(info, specs, fixed, values, set(), data.iloc[:1])


def test_python_snippet_runs():
    info = REGISTRY["arnett"]
    _, _, _, params = _defaults("arnett")
    code = ru.python_snippet(info, params, "lightcurve", freqs=[4.8e14])
    ns = {}
    exec(code, ns)
    assert np.isfinite(ns["flux_density_4p8e14"]).any()


def test_fit_selection_excludes_bands():
    df = ru.prepare_data(_fake_phot(), ref_mjd=60000)
    bands = ru.summarize_bands(df)
    # light curve: plotted bands minus excluded ones
    sel = ru.fit_selection(df, "lightcurve", ["r", "g", "L"], excluded=["g"])
    assert set(sel.band) == {"r", "L"}
    # SED: the epoch window minus excluded ones
    sel = ru.fit_selection(df, "sed", [], epoch=5, window=1, excluded=["L"])
    assert set(sel.band) == {"r", "g"} and len(sel) == 2
    # "fit only radio" excludes every non-radio band
    assert ru.bands_outside(bands, {"radio"}) == ["g", "r"]
    sel = ru.fit_selection(df, "sed", [], epoch=5, window=1, excluded=ru.bands_outside(bands, {"radio"}))
    assert set(sel.band) == {"L"}


def test_data_epochs_groups_observations():
    df = pd.DataFrame(dict(phase=[1.0, 1.2, 1.4, 50, 51, 52, 53, 200, 400], upperlimit=False))
    df.loc[8, "upperlimit"] = True
    epochs = ru.data_epochs(df)
    assert [e["n"] for e in epochs] == [3, 4]  # the lone 200 d point is dropped
    for e, (lo, hi) in zip(epochs, [(1.0, 1.4), (50, 53)]):
        assert e["epoch"] - e["window"] <= lo and hi <= e["epoch"] + e["window"]


def test_data_epochs_do_not_chain():
    """Regular monitoring must not merge into one huge epoch."""
    df = pd.DataFrame(dict(phase=np.arange(700, 2200, 50.0), upperlimit=False))
    for e in ru.data_epochs(df, min_points=1):
        assert e["window"] <= 0.1 * e["epoch"]
