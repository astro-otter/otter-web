"""
Logic behind the OTTER x Redback page: which models to show, slider
specifications, model evaluation, OTTER photometry preparation and fitting.

This module does not touch the database or NiceGUI so it can be tested and
used by scripts/audit_redback_models.py on its own.
"""
from __future__ import annotations

import fnmatch
import functools
import inspect
import logging
import re
import time as _time
from dataclasses import dataclass, field, replace

import numpy as np
import pandas as pd
from scipy.optimize import curve_fit

import redback
from bilby.core.prior import DeltaFunction, LogUniform, Normal

if __package__:
    from . import redback_exclusions as excl
else:  # loaded by file path from tests or scripts
    import redback_exclusions as excl

C_ANGSTROM_PER_S = 2.99792458e18
H_KEV_S = 4.135667696e-18
CGS_TO_MJY = 1e26  # erg/s/cm^2/Hz -> mJy
DEFAULT_REDSHIFT = 0.05  # redshift slider default when no transient is loaded

# bands offered for light curves (Hz), sorted by frequency
STANDARD_BANDS = {
    "1.4 GHz": 1.4e9, "3 GHz": 3e9, "6 GHz": 6e9, "10 GHz": 1e10, "15 GHz": 1.5e10,
    "100 GHz": 1e11, "K": 1.39e14, "H": 1.81e14, "J": 2.40e14, "z": 3.32e14,
    "i": 3.93e14, "r": 4.81e14, "g": 6.29e14, "u": 8.36e14, "UVW1": 1.15e15,
    "UVM2": 1.34e15, "UVW2": 1.55e15, "1 keV": 2.418e17, "10 keV": 2.418e18,
}
# default frequencies (Hz) for light curves when no data is loaded
OPTICAL_BANDS = {k: STANDARD_BANDS[k] for k in ("g", "r", "i")}
RADIO_BANDS = {k: STANDARD_BANDS[k] for k in ("3 GHz", "6 GHz", "15 GHz")}
XRAY_BANDS = {"1 keV": STANDARD_BANDS["1 keV"]}

# light curve time axis (days) when no data is loaded, and whether it is log
DEFAULT_TMAX = {"Afterglow": 1000, "Synchrotron": 1000, "Kilonova": 30, "Shock-powered": 30,
                "Combined": 100, "TDE": 400}
DEFAULT_TMAX_OTHER = 200
LOG_TIME_CATEGORIES = {"Afterglow", "Synchrotron", "Kilonova", "Combined", "Shock-powered"}

RADIO_CATEGORIES = {"Synchrotron"}
BROADBAND_CATEGORIES = {"Afterglow", "Combined"}

# frequency range (Hz) of the SED view, by the kind of model
SED_RANGE_HZ = {
    "radio": (1e8, 1e12),
    "broadband": (1e8, 1e19),
    "optical": (1e14, 3e15),
    "angstrom": (1.2e14, 3e15),
    "kev": (2.4e16, 2.4e20),
}

T0_RANGE = {"Afterglow": (-5.0, 5.0), "Combined": (-5.0, 5.0)}
T0_DEFAULT_RANGE = (-100.0, 10.0)

logger = logging.getLogger(__name__)


class ModelError(Exception):
    """Raised when a redback model cannot be evaluated."""


@dataclass(frozen=True)
class ModelInfo:
    name: str
    module: str
    category: str
    xkind: str  # "time", "angstrom" or "kev"
    views: tuple  # subset of ("lightcurve", "sed")
    default_view: str
    slow: bool
    min_time_days: float  # source frame
    max_time_days: float | None  # source frame
    citations: tuple
    summary: str
    takes_time: bool  # spectral models that also need an epoch

    @property
    def domain(self):
        if self.xkind in ("angstrom", "kev"):
            return self.xkind
        if self.category in RADIO_CATEGORIES:
            return "radio"
        if self.category in BROADBAND_CATEGORIES:
            return "broadband"
        return "optical"


@dataclass(frozen=True)
class ParamSpec:
    """A slider. min, max and default are in slider units (log10 for log)."""

    name: str
    label: str
    scale: str  # "log" or "linear"
    min: float
    max: float
    default: float
    description: str = ""

    @property
    def step(self):
        return (self.max - self.min) / 200

    def to_model(self, value):
        return 10**value if self.scale == "log" else value

    def to_slider(self, value):
        return float(np.log10(value)) if self.scale == "log" else float(value)


@dataclass
class FitResult:
    values: dict  # slider units, every parameter
    errors: dict  # slider units, free parameters only
    chi2: float
    dof: int
    nfev: int
    message: str
    converged: bool

    @property
    def redchi2(self):
        return self.chi2 / self.dof if self.dof > 0 else float("nan")


class _quiet:
    """Silence redback/bilby INFO logging while building priors."""

    def __enter__(self):
        self._levels = {}
        for name in ("redback", "bilby"):
            lg = logging.getLogger(name)
            self._levels[name] = lg.level
            lg.setLevel(logging.WARNING)

    def __exit__(self, *exc):
        for name, level in self._levels.items():
            logging.getLogger(name).setLevel(level)


# ---------------------------------------------------------------------------
# model registry
# ---------------------------------------------------------------------------


def _metadata(name):
    lib = redback.model_library
    md = getattr(lib, "model_metadata_dict", None)
    if md is None:
        md = getattr(getattr(redback, "model_metadata", None), "BUILTIN_MODEL_METADATA", {})
    return md.get(name)


def exclusion_reason(name, explicit=True):
    """Why a model is excluded from the page, or None if it is not.

    explicit=False skips BROKEN_MODELS, which the audit script uses to
    re-check models that used to fail.
    """
    func = redback.model_library.all_models_dict.get(name)
    if func is None:
        return "not in redback.model_library"
    if name.startswith("_"):
        return "private"
    if not getattr(func, "__module__", "").startswith("redback.transient_models"):
        return "helper function, not a model"
    for pattern in excl.EXCLUDED_PATTERNS:
        if fnmatch.fnmatch(name, pattern):
            return f"matches excluded pattern {pattern!r}"
    md = _metadata(name)
    if md is not None and md.default_output_format in ("luminosity", "counts"):
        return f"outputs {md.default_output_format}"
    if name in excl.EXCLUDED_MODELS:
        return excl.EXCLUDED_MODELS[name]
    if explicit and name in excl.BROKEN_MODELS:
        return excl.BROKEN_MODELS[name]
    return None


def _citations(func):
    cite = getattr(func, "citation", "") or ""
    return tuple(c.strip() for c in cite.split(",") if c.strip().startswith("http"))


def _docstring_summary(func):
    """The docstring's description, i.e. the text before the first :param."""
    lines = []
    for line in (inspect.getdoc(func) or "").splitlines():
        line = line.strip()
        if line.startswith(":"):
            break
        if line:
            lines.append(line)
    return " ".join(lines)


def _param_docs(func):
    docs = {}
    for match in re.finditer(r":param (\w+):\s*(.+)", inspect.getdoc(func) or ""):
        docs.setdefault(match.group(1), match.group(2).strip())
    return docs


def _xkind(func):
    try:
        first = next(iter(inspect.signature(func).parameters))
    except (StopIteration, TypeError, ValueError):
        return "time"
    if first in ("angstroms", "wavelength", "wavelengths"):
        return "angstrom"
    if first.startswith("energies"):
        return "kev"
    return "time"


def candidate_models(explicit=True):
    """Yield (name, module) for every model in the included modules."""
    seen = set()
    for module in excl.INCLUDED_MODULES:
        for name in redback.model_library.modules_dict.get(module, []):
            if name in seen or exclusion_reason(name, explicit=explicit):
                continue
            seen.add(name)
            yield name, module


def _make_info(name, module):
    func = redback.model_library.all_models_dict[name]
    category = excl.INCLUDED_MODULES[module]
    xkind = _xkind(func)
    if module in excl.SPECTRAL_MODULES or xkind != "time":
        views = ("sed",)
    elif name in excl.LIGHTCURVE_ONLY:
        views = ("lightcurve",)
    else:
        views = ("lightcurve", "sed")
    default_view = "sed" if (module in excl.SED_DEFAULT_MODULES and "sed" in views) else views[0]

    max_time = excl.MAX_TIME_DAYS.get(name)
    md = _metadata(name)
    if max_time is None and md is not None:
        max_time = md.max_time_days
    slow = name in excl.SLOW_MODELS or (md is not None and md.speed == "slow")

    try:
        sig = inspect.signature(func).parameters
        prior_names = {s.name for s in _base_specs(name)[0]} | set(_base_specs(name)[1])
        takes_time = xkind != "time" and "time" in sig and "time" not in prior_names
    except (TypeError, ValueError):
        takes_time = False

    return ModelInfo(
        name=name,
        module=module,
        category=category,
        xkind=xkind,
        views=views,
        default_view=default_view,
        slow=slow,
        min_time_days=excl.MIN_TIME_DAYS.get(name, 0.0),
        max_time_days=max_time,
        citations=_citations(func),
        summary=_docstring_summary(func),
        takes_time=takes_time,
    )


@functools.lru_cache(maxsize=None)
def build_registry(explicit=True):
    """Return {name: ModelInfo} for every model the page should show.

    Models whose priors cannot be built, or have no free parameters, are
    dropped. This does not evaluate any model, so it is cheap.
    """
    registry = {}
    for name, module in candidate_models(explicit=explicit):
        try:
            specs, _ = _base_specs(name)
        except Exception as exc:  # broken prior file
            logger.debug(f"skipping {name}: {exc!r}")
            continue
        if not specs:
            continue
        registry[name] = _make_info(name, module)
    return dict(sorted(registry.items(), key=lambda kv: (kv[1].category, kv[0].lower())))


def categories(registry):
    return sorted({info.category for info in registry.values()})


# ---------------------------------------------------------------------------
# parameters
# ---------------------------------------------------------------------------

_GREEK = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε",
    "eta": "η", "theta": "θ", "kappa": "κ", "lambda": "λ", "mu": "μ",
    "nu": "ν", "xi": "ξ", "rho": "ρ", "sigma": "σ", "tau": "τ", "phi": "φ",
    "chi": "χ", "psi": "ψ", "omega": "ω", "Gamma": "Γ", "Delta": "Δ",
    "odot": "☉", "sun": "☉", "rm": "", "mathrm": "", "rm ": "",
}


def latex_to_text(label):
    """Turn a bilby latex_label into readable plain text."""
    if not label:
        return ""
    s = label.replace("$", "")
    s = re.sub(r"\\(?:mathrm|rm|text|mathit|textrm)\s*\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"\\log_\{?10\}?", "log10", s)
    s = re.sub(r"\\(?:mathrm|rm|text|mathit|textrm)\s*\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"\\([A-Za-z]+)", lambda m: _GREEK.get(m.group(1), m.group(1)), s)
    s = s.replace("~", " ").replace("\\,", " ").replace("\\", "")
    s = re.sub(r"_\{([^{}]*)\}", r"_\1", s)
    s = re.sub(r"\^\{([^{}]*)\}", r"^\1", s)
    s = s.replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", s).strip()


@functools.lru_cache(maxsize=None)
def _base_specs(name):
    """Slider specs and fixed values from the redback prior, cached."""
    with _quiet():
        priors = redback.priors.get_priors(name)
    func = redback.model_library.all_models_dict[name]
    docs = _param_docs(func)
    overrides = {**excl.GLOBAL_DEFAULTS, **excl.DEFAULT_OVERRIDES.get(name, {})}

    specs, fixed = [], {}
    for pname, prior in priors.items():
        if not hasattr(prior, "sample") or getattr(prior, "is_fixed", False) or isinstance(prior, DeltaFunction):
            if hasattr(prior, "peak"):
                fixed[pname] = float(prior.peak)
            continue
        if isinstance(prior, LogUniform):
            lo, hi, scale = np.log10(prior.minimum), np.log10(prior.maximum), "log"
        elif isinstance(prior, Normal):
            lo, hi, scale = prior.mu - 3 * prior.sigma, prior.mu + 3 * prior.sigma, "linear"
        else:
            lo, hi, scale = prior.minimum, prior.maximum, "linear"
        if not (np.isfinite(lo) and np.isfinite(hi)) or hi <= lo:
            continue
        default = (lo + hi) / 2
        if pname == "redshift":
            default = float(np.clip(DEFAULT_REDSHIFT, lo, hi))
        if pname in overrides:
            v = overrides[pname]
            default = float(np.clip(np.log10(v) if scale == "log" else v, lo, hi))
        text = latex_to_text(getattr(prior, "latex_label", "")) or pname
        label = f"log10 {text}" if scale == "log" and not text.startswith("log") else text
        specs.append(
            ParamSpec(
                name=pname, label=label, scale=scale,
                min=float(lo), max=float(hi), default=float(default),
                description=docs.get(pname, ""),
            )
        )
    return tuple(specs), fixed


def parameter_specs(name, redshift=None):
    """Slider specs for a model.

    Adds a t0 slider (explosion time relative to the discovery date) for
    time-domain models, and puts the redshift slider at `redshift` when it is
    known, widening its range if needed.

    Returns (list of ParamSpec, dict of fixed parameter values).
    """
    base, fixed = _base_specs(name)
    specs = list(base)
    for i, s in enumerate(specs):
        if s.name == "redshift" and redshift is not None and redshift > 0:
            z = float(redshift)
            specs[i] = replace(s, min=min(s.min, z / 2), max=max(s.max, z * 1.5), default=z)
    info = build_registry().get(name) or _make_info(name, _module_of(name))
    if info.xkind == "time":
        lo, hi = T0_RANGE.get(info.category, T0_DEFAULT_RANGE)
        specs.append(
            ParamSpec(
                name="t0", label="t0: explosion time − discovery (days)",
                scale="linear", min=lo, max=hi, default=0.0,
                description="Model time zero relative to the OTTER discovery date. "
                            "Only used to line the model up with OTTER data.",
            )
        )
    return specs, dict(fixed)


def _module_of(name):
    for module in excl.INCLUDED_MODULES:
        if name in redback.model_library.modules_dict.get(module, []):
            return module
    raise KeyError(name)


def to_model_params(specs, values, fixed=None):
    """Slider values -> keyword arguments for the redback model (no t0)."""
    params = dict(fixed or {})
    for s in specs:
        if s.name == "t0":
            continue
        params[s.name] = s.to_model(values.get(s.name, s.default))
    return params


# ---------------------------------------------------------------------------
# evaluation
# ---------------------------------------------------------------------------


def _clean(flux):
    flux = np.asarray(flux, dtype=float)
    if flux.ndim != 1:
        flux = flux.reshape(-1)
    return np.where(np.isfinite(flux) & (flux > 0), flux, np.nan)


def _call(name, *args, **kwargs):
    func = redback.model_library.all_models_dict[name]
    try:
        with np.errstate(all="ignore"):
            return func(*args, **kwargs)
    except Exception as exc:
        raise ModelError(f"{type(exc).__name__}: {exc}") from exc


def evaluate_at(info, params, times, freqs):
    """Flux density (mJy) at matched arrays of model time (days since
    explosion, observer frame) and frequency (Hz).

    Times outside the model's valid range give NaN.
    """
    times = np.atleast_1d(np.asarray(times, dtype=float))
    freqs = np.broadcast_to(np.asarray(freqs, dtype=float), times.shape)
    out = np.full(times.shape, np.nan)

    if info.xkind != "time":
        for t in np.unique(times) if info.takes_time else [None]:
            sel = slice(None) if t is None else (times == t)
            out[sel] = evaluate_sed(info, params, freqs[sel], time=t)
        return out

    ok = valid_times(info, params, times)
    if not ok.any():
        return out
    for nu in np.unique(freqs[ok]):
        sel = ok & (freqs == nu)
        idx = np.where(sel)[0]
        order = np.argsort(times[idx])
        t = times[idx][order]
        flux = _clean(_call(info.name, t, frequency=np.full_like(t, nu),
                            output_format="flux_density", **params))
        if flux.shape != t.shape:
            raise ModelError(f"{info.name} returned {flux.shape} values for {t.shape} times")
        out[idx[order]] = flux
    return out


def evaluate_lightcurve(info, params, freq, times):
    """Flux density (mJy) at one frequency over an array of model times."""
    return evaluate_at(info, params, times, np.full(np.shape(times), freq))


def evaluate_sed(info, params, freqs, time=None):
    """Flux density (mJy) over frequencies (Hz) at one model time (days)."""
    freqs = np.asarray(freqs, dtype=float)
    out = np.full(freqs.shape, np.nan)
    if freqs.size == 0:
        return out
    order = np.argsort(freqs)
    nu = freqs[order]
    extra = {"time": time} if (info.takes_time and time is not None) else {}

    if info.xkind == "angstrom":
        lam = C_ANGSTROM_PER_S / nu  # descending
        flam = np.asarray(_call(info.name, lam[::-1], **params, **extra), dtype=float)[::-1]
        flux = flam * lam**2 / C_ANGSTROM_PER_S * CGS_TO_MJY
    elif info.xkind == "kev":
        flux = np.asarray(_call(info.name, nu * H_KEV_S, **params, **extra), dtype=float)
    else:
        if time is None or not valid_times(info, params, np.array([time]))[0]:
            return out
        flux = _call(info.name, np.full_like(nu, time), frequency=nu,
                     output_format="flux_density", **params)
    flux = _clean(flux)
    if flux.shape != nu.shape:
        raise ModelError(f"{info.name} returned {flux.shape} values for {nu.shape} frequencies")
    out[order] = flux
    return out


def valid_times(info, params, times):
    """Which observer-frame model times the model can be evaluated at."""
    z = float(params.get("redshift", 0.0) or 0.0)
    ok = times > max(info.min_time_days * (1 + z) * 1.001, 0)
    if info.max_time_days:
        # observer time >= source time, so this is conservative
        ok &= times <= info.max_time_days
    return ok


def model_time_grid(info, xmin, xmax, t0=0.0, n=200, log=True, redshift=0.0):
    """Model times (days since explosion) covering plot phases xmin..xmax."""
    tmin = max(xmin - t0, info.min_time_days * (1 + redshift) * 1.01, 1e-3)
    tmax = xmax - t0
    if info.max_time_days:
        tmax = min(tmax, info.max_time_days)
    if tmax <= tmin:
        return np.array([])
    if log:
        return np.logspace(np.log10(tmin), np.log10(tmax), n)
    return np.linspace(tmin, tmax, n)


def sed_grid(info, data_freqs=None, n=200):
    lo, hi = SED_RANGE_HZ[info.domain]
    if data_freqs is not None and len(data_freqs) and info.xkind == "time":
        lo = min(lo, np.nanmin(data_freqs) / 2)
        hi = max(hi, np.nanmax(data_freqs) * 2)
    return np.logspace(np.log10(lo), np.log10(hi), n)


def default_frequencies(info):
    """{label: Hz} to draw light curves at when no data is loaded."""
    if info.category in RADIO_CATEGORIES:
        return dict(RADIO_BANDS)
    if info.category in BROADBAND_CATEGORIES:
        return {"6 GHz": 6e9, "r": OPTICAL_BANDS["r"], **XRAY_BANDS}
    return dict(OPTICAL_BANDS)


def band_colors(freqs):
    """{freq: colour} for the frequencies on one plot, spread over a
    red (low frequency) to blue (high frequency) colour scale."""
    from plotly.colors import sample_colorscale
    freqs = sorted({float(f) for f in freqs if f})
    if not freqs:
        return {}
    pos = [0.5] if len(freqs) == 1 else list(np.linspace(0.92, 0.08, len(freqs)))
    return dict(zip(freqs, sample_colorscale("Turbo", pos)))


def mjy_to_abmag(flux):
    with np.errstate(all="ignore"):
        return -2.5 * np.log10(np.asarray(flux, dtype=float) * 1e-3 / 3631.0)


# ---------------------------------------------------------------------------
# OTTER photometry
# ---------------------------------------------------------------------------

DATA_COLUMNS = ["phase", "freq", "flux", "err", "upperlimit", "band", "obs_type", "telescope", "ref"]


def prepare_data(phot, ref_mjd):
    """Tidy OTTER clean_photometry output (flux in mJy, freq in Hz, date in
    MJD) into the columns in DATA_COLUMNS, with phase in days since ref_mjd.
    """
    if phot is None or len(phot) == 0:
        return pd.DataFrame(columns=DATA_COLUMNS)
    df = pd.DataFrame({
        "phase": pd.to_numeric(phot["converted_date"], errors="coerce") - ref_mjd,
        "freq": pd.to_numeric(phot["converted_freq"], errors="coerce"),
        "flux": pd.to_numeric(phot["converted_flux"], errors="coerce"),
        "err": pd.to_numeric(phot["converted_flux_err"], errors="coerce"),
        "upperlimit": phot["upperlimit"].fillna(False).astype(bool) if "upperlimit" in phot else False,
        "band": phot["filter_name"].astype(str) if "filter_name" in phot else "",
        "obs_type": phot["obs_type"].astype(str) if "obs_type" in phot else "",
        "telescope": phot["telescope"].astype(str) if "telescope" in phot else "",
        "ref": phot["human_readable_refs"].astype(str) if "human_readable_refs" in phot else "",
    })
    df = df[np.isfinite(df.phase) & np.isfinite(df.freq) & np.isfinite(df.flux) & (df.flux > 0) & (df.freq > 0)]
    df["err"] = df["err"].fillna(0).clip(lower=0)
    # bands with the same name but very different frequencies (e.g. radio
    # receivers) are split by frequency
    band_freq = df.groupby("band")["freq"].transform("median")
    off = np.abs(np.log10(df.freq / band_freq)) > 0.05
    df.loc[off, "band"] = [_freq_label(f) for f in df.loc[off, "freq"]]
    return df.reset_index(drop=True)


def _freq_label(freq):
    if freq < 1e12:
        return f"{freq / 1e9:.3g} GHz"
    if freq > 1e16:
        return f"{freq * H_KEV_S:.3g} keV"
    return f"{C_ANGSTROM_PER_S / freq:.0f} Å"


def summarize_bands(df):
    """One row per band: band, freq (median Hz), n, n_det, obs_type; sorted by freq."""
    if len(df) == 0:
        return pd.DataFrame(columns=["band", "freq", "n", "n_det", "obs_type"])
    g = df.groupby("band")
    out = pd.DataFrame({
        "freq": g.freq.median(),
        "n": g.size(),
        "n_det": g.upperlimit.apply(lambda s: int((~s).sum())),
        "obs_type": g.obs_type.agg(lambda s: s.mode().iat[0]),
    }).reset_index()
    return out.sort_values("freq").reset_index(drop=True)


DOMAIN_OBS_TYPES = {
    "radio": {"radio"},
    "optical": {"uvoir"},
    "angstrom": {"uvoir"},
    "kev": {"xray"},
    "broadband": {"radio", "uvoir", "xray"},
}


def default_bands(bands, info, max_n=5):
    """The best-sampled bands in the model's wavelength domain."""
    if len(bands) == 0:
        return []
    allowed = DOMAIN_OBS_TYPES[info.domain]
    pool = bands[bands.obs_type.isin(allowed) & (bands.n_det > 0)]
    if len(pool) == 0:
        pool = bands[bands.n_det > 0]
    return list(pool.sort_values("n_det", ascending=False).band.head(max_n))


def sed_window(df, epoch, width):
    """Rows of df within +/- width days of epoch."""
    return df[np.abs(df.phase - epoch) <= width]


OBS_TYPE_LABELS = {"radio": "Radio", "uvoir": "UV/optical/IR", "xray": "X-ray"}


def fit_selection(df, view, plotted_bands, epoch=None, window=None, excluded=()):
    """The rows of df a fit uses: the plotted bands (light curve) or the
    points within the epoch window (SED), minus any excluded bands."""
    if view == "lightcurve":
        sel = df[df.band.isin(list(plotted_bands))]
    else:
        sel = sed_window(df, epoch, window)
    return sel[~sel.band.isin(set(excluded))]


def data_epochs(df, frac=0.1, min_width=1.0, min_points=2):
    """Group detections into observing epochs for the SED view.

    Sorted phases are split so that no group spans more than
    max(min_width, frac * |phase of its first point|). Returns a list of dicts (epoch, window,
    n) for groups with at least min_points detections, sorted by phase;
    epoch +/- window covers every point in the group.
    """
    det = np.sort(df.loc[~df.upperlimit, "phase"].to_numpy(float))
    groups, start = [], 0
    for i in range(1, len(det) + 1):
        if i == len(det) or det[i] - det[start] > max(min_width, frac * abs(det[start])):
            groups.append(det[start:i])
            start = i
    out = []
    for g in groups:
        if len(g) >= min_points:
            epoch = float(np.median(g))
            window = max(float(max(epoch - g.min(), g.max() - epoch)), 0.5)
            out.append(dict(epoch=round(epoch, 2), window=round(window * 1.01 + 0.01, 2), n=len(g)))
    return out


def bands_outside(bands, obs_types):
    """Bands (from summarize_bands) whose obs_type is not in obs_types; used
    to fit only e.g. the radio data."""
    if bands is None or len(bands) == 0:
        return []
    return sorted(bands[~bands.obs_type.isin(set(obs_types))].band)


# ---------------------------------------------------------------------------
# fitting
# ---------------------------------------------------------------------------


class _FitTimeout(Exception):
    pass


def fit(info, specs, fixed, values, locked, data, view="lightcurve",
        epoch=None, timeout=20.0, max_nfev=None, sigma_floor_dex=0.05, n_starts=30, seed=0):
    """Least-squares fit of a model to OTTER detections with curve_fit.

    Fits log10(flux) in slider units (log10 for log parameters), bounded by
    the slider ranges, starting from `values`. Parameters named in `locked`
    are held fixed. Upper limits are ignored. In the SED view the model is
    evaluated at the single `epoch` (plot phase) for all points.

    Before curve_fit, `n_starts` random points within the bounds are tried
    and the fit starts from the best of those and `values`, which makes it
    much less sensitive to a poor starting point.

    Returns a FitResult; if the fit hits `timeout` seconds or `max_nfev`
    evaluations, the best point found so far is returned with
    converged=False.
    """
    det = data[~data.upperlimit]
    free = [s for s in specs if s.name not in locked]
    if not free:
        raise ValueError("Every parameter is locked; unlock at least one to fit.")
    if len(det) < 2:
        raise ValueError("Need at least two detections in the selected bands to fit.")

    phase = det.phase.to_numpy(float)
    freq = det.freq.to_numpy(float)
    y = np.log10(det.flux.to_numpy(float))
    err = det.err.to_numpy(float) / (det.flux.to_numpy(float) * np.log(10))
    sigma = np.sqrt(np.nan_to_num(err) ** 2 + sigma_floor_dex**2)

    base = {s.name: values.get(s.name, s.default) for s in specs}
    deadline = _time.monotonic() + timeout
    best = {"chi2": np.inf, "theta": None}
    nfev = [0]
    max_nfev = max_nfev or 100 * (len(free) + 1)
    floor = y.min() - 10  # stand-in for a model that is zero or undefined

    def logflux(_x, *theta):
        if _time.monotonic() > deadline:
            raise _FitTimeout()
        nfev[0] += 1
        vals = dict(base)
        vals.update(zip((s.name for s in free), theta))
        params = to_model_params(specs, vals, fixed)
        t0 = vals.get("t0", 0.0)
        try:
            if view == "sed":
                t = (epoch if epoch is not None else np.median(phase)) - t0
                model = evaluate_at(info, params, np.full_like(phase, t), freq)
            else:
                model = evaluate_at(info, params, phase - t0, freq)
        except ModelError:
            model = np.full_like(y, np.nan)
        out = np.log10(model)
        # outside the model's valid time range: unconstrained, no residual
        if info.xkind == "time" and view != "sed":
            out = np.where(valid_times(info, params, phase - t0) | (phase - t0 <= 0), out, y)
        out = np.where(np.isfinite(out), out, floor)
        chi2 = float(np.sum(((out - y) / sigma) ** 2))
        if chi2 < best["chi2"]:
            best.update(chi2=chi2, theta=np.array(theta, dtype=float))
        return out

    lo = np.array([s.min for s in free])
    hi = np.array([s.max for s in free])
    pad = (hi - lo) * 1e-6
    p0 = np.clip([base[s.name] for s in free], lo + pad, hi - pad)

    message, converged, errors = "converged", True, {}
    try:
        # coarse multi-start: logflux records the best point it sees
        rng = np.random.default_rng(seed)
        logflux(None, *p0)
        for _ in range(n_starts):
            logflux(None, *rng.uniform(lo, hi))
        p0 = np.clip(best["theta"], lo + pad, hi - pad)

        popt, pcov = curve_fit(
            logflux, np.arange(len(y)), y, p0=p0, sigma=sigma, absolute_sigma=True,
            bounds=(lo, hi), method="trf", max_nfev=max_nfev, x_scale="jac",
        )
        perr = np.sqrt(np.clip(np.diag(pcov), 0, None))
        # an error larger than the slider range means the data do not constrain it
        errors = {s.name: (float(e) if np.isfinite(e) and e < (s.max - s.min) else float("inf"))
                  for s, e in zip(free, perr)}
        theta = popt
        if best["chi2"] < float(np.sum(((logflux(None, *popt) - y) / sigma) ** 2)) - 1e-6:
            theta = best["theta"]
    except _FitTimeout:
        message, converged, theta = f"stopped after {timeout:g} s; showing best so far", False, best["theta"]
    except RuntimeError as exc:  # max_nfev reached
        message, converged, theta = f"did not converge ({exc}); showing best so far", False, best["theta"]

    if theta is None:
        raise ModelError("The model could not be evaluated at any parameter values tried.")
    vals = dict(base)
    vals.update({s.name: float(v) for s, v in zip(free, theta)})
    # recompute chi2 at the returned point
    deadline = np.inf
    resid = (logflux(None, *theta) - y) / sigma
    chi2 = float(np.sum(resid**2))
    return FitResult(
        values=vals, errors=errors, chi2=chi2, dof=len(y) - len(free),
        nfev=nfev[0], message=message, converged=converged,
    )


# ---------------------------------------------------------------------------
# export helpers
# ---------------------------------------------------------------------------


def python_snippet(info, params, view, freqs=None, epoch=None):
    """Python code that reproduces the plotted model with redback."""
    lines = [
        "import numpy as np",
        "import redback",
        "",
        f'model = redback.model_library.all_models_dict["{info.name}"]',
        "params = {",
        *[f"    {k!r}: {float(v):.6g}," for k, v in params.items()],
        "}",
    ]
    if info.xkind == "angstrom":
        extra = f", time={epoch:.6g}" if info.takes_time and epoch is not None else ""
        lines += ["angstroms = np.linspace(1000, 25000, 500)",
                  f"flux_lambda = model(angstroms{extra}, **params)  # erg/s/cm^2/Angstrom"]
    elif info.xkind == "kev":
        extra = f", time={epoch:.6g}" if info.takes_time and epoch is not None else ""
        lines += ["energies_keV = np.logspace(-1, 3, 500)",
                  f"flux_density = model(energies_keV{extra}, **params)  # mJy"]
    elif view == "sed":
        lines += ["frequency = np.logspace(8, 19, 500)  # Hz",
                  f"time = np.full_like(frequency, {epoch:.6g})  # days since explosion",
                  'flux_density = model(time, frequency=frequency, output_format="flux_density", **params)  # mJy']
    else:
        lines += ["time = np.logspace(-1, 2.5, 500)  # days since explosion (observer frame)"]
        for nu in (freqs or [5e14]):
            lines.append(f'flux_density_{_safe(nu)} = model(time, frequency=np.full_like(time, {nu:.4g}), '
                         f'output_format="flux_density", **params)  # mJy')
    lines += [
        "",
        "# For a full fit, see https://redback.readthedocs.io (redback.fit_model)",
        f'# with priors from redback.priors.get_priors("{info.name}").',
    ]
    return "\n".join(lines)


def _safe(nu):
    return f"{nu:.3g}".replace(".", "p").replace("+", "")
