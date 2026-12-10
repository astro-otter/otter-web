"""
Audit the Redback models shown on the OTTER x Redback page.

Evaluates every candidate model (including ones already listed in
EXCLUDED_MODELS, so fixed models are noticed) in its own subprocess with a
timeout, then prints suggested updates for
src/otter_web/client/redback_exclusions.py.

Usage (from the otter-web directory, in the otter-web environment):

    python scripts/audit_redback_models.py [--jobs 8] [--timeout 60] [--json out.json]
"""
import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CLIENT_DIR = Path(__file__).resolve().parents[1] / "src" / "otter_web" / "client"
SLOW_SECONDS = 0.5  # one 200-point light curve slower than this -> SLOW_MODELS
MIN_TIME_CANDIDATES = [0.001, 0.01, 0.03, 0.1, 0.3, 1.0]  # source-frame days
MAX_TIME_CANDIDATES = [1000, 500, 300, 200, 150, 100, 80, 60, 40, 30, 20, 10, 6, 5, 2, 1]


def audit_one(name):
    """Evaluate one model; returns a dict. Runs inside the subprocess."""
    import numpy as np

    sys.path.insert(0, str(CLIENT_DIR))
    import redback_util as ru
    import redback_exclusions as excl

    out = {"name": name, "listed_broken": excl.BROKEN_MODELS.get(name)}
    reg = ru.build_registry(explicit=False)
    if name not in reg:
        out["error"] = "no usable priors"
        return out
    info = reg[name]
    try:
        specs, fixed = ru.parameter_specs(name)
    except Exception as exc:
        out["error"] = f"priors: {exc!r}"[:300]
        return out
    params = ru.to_model_params(specs, {s.name: s.default for s in specs}, fixed)

    if info.xkind != "time":
        def finite_fraction(p):
            return float(np.isfinite(ru.evaluate_sed(info, p, ru.sed_grid(info), time=10.0)).mean())

        try:
            t = time.time()
            out["finite"] = finite_fraction(params)
            out["seconds"] = time.time() - t
        except Exception as exc:
            out["error"] = str(exc)[:300]
            return out
        if out["finite"] < 0.5:
            _search_defaults(name, params, finite_fraction, out)
        out["sed_ok"] = "error" not in out
        return out

    # light curve: narrow the time range until it evaluates
    freqs = list(ru.default_frequencies(info).values())
    tmins, tmaxs = iter(MIN_TIME_CANDIDATES), iter(MAX_TIME_CANDIDATES)
    tmin, tmax = next(tmins), next(tmaxs)
    while True:
        info = ru.replace(info, min_time_days=tmin, max_time_days=None)
        times = ru.model_time_grid(info, 0, tmax, redshift=params.get("redshift", 0))
        try:
            t = time.time()
            fluxes = [ru.evaluate_lightcurve(info, params, nu, times) for nu in freqs]
            out["seconds"] = (time.time() - t) / len(freqs)
            out["min_time"], out["max_time"] = tmin, tmax
            break
        except ru.ModelError as exc:
            msg = str(exc)
            out["error"] = msg[:300]
            try:
                if "below" in msg or "minimum" in msg or "larger than" in msg:
                    tmin = next(tmins)
                elif "above" in msg or "maximum" in msg or "out of bounds" in msg:
                    tmax = next(tmaxs)
                else:
                    return out
            except StopIteration:
                return out
    out.pop("error", None)
    out["finite"] = float(np.mean([np.isfinite(f).mean() for f in fluxes]))
    if len(fluxes) > 1:
        a, b = fluxes[0], fluxes[-1]
        ok = np.isfinite(a) & np.isfinite(b)
        out["achromatic"] = bool(ok.any() and np.allclose(a[ok], b[ok], rtol=1e-6, atol=0))

    if out["finite"] < 0.5:
        def finite_fraction(p):
            return float(np.mean([np.isfinite(ru.evaluate_lightcurve(info, p, nu, times)).mean()
                                  for nu in freqs]))

        params = _search_defaults(name, params, finite_fraction, out)
        if "error" in out:
            return out

    # SED at a single epoch
    try:
        epoch = min(10.0, out["max_time"] / 2)
        sed = ru.evaluate_sed(info, params, ru.sed_grid(info), time=epoch)
        out["sed_ok"] = bool(np.isfinite(sed).mean() > 0.5)
    except Exception as exc:
        out["sed_ok"] = False
        out["sed_error"] = str(exc)[:200]
    return out


def _search_defaults(name, params, finite_fraction, out, ndraws=40):
    """The model gives NaN at the prior midpoint: try random prior draws and
    record the first that evaluates as suggested DEFAULT_OVERRIDES."""
    import numpy as np
    import redback

    np.random.seed(1)
    priors = redback.priors.get_priors(name)
    for _ in range(ndraws):
        draw = {k: float(v) for k, v in priors.sample().items() if k in params and k != "redshift"}
        trial = dict(params, **draw)
        try:
            frac = finite_fraction(trial)
        except Exception:
            continue
        if frac >= 0.9:
            out["suggested_defaults"] = {k: float(f"{v:.3g}") for k, v in draw.items()}
            out["finite"] = frac
            return trial
    out["error"] = f"no finite output at the prior midpoint or {ndraws} prior draws"
    return params


def run_subprocess(name, timeout):
    try:
        proc = subprocess.run(
            [sys.executable, __file__, "--one", name],
            capture_output=True, text=True, timeout=timeout,
        )
        lines = [l for l in proc.stdout.splitlines() if l.startswith("{")]
        if lines:
            return json.loads(lines[-1])
        return {"name": name, "error": (proc.stderr.strip().splitlines() or ["crashed"])[-1][:300]}
    except subprocess.TimeoutExpired:
        return {"name": name, "error": f"timed out after {timeout} s"}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--one", help=argparse.SUPPRESS)
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--json", help="also write the raw results here")
    args = parser.parse_args()

    if args.one:
        import logging
        import warnings
        warnings.filterwarnings("ignore")
        logging.disable(logging.CRITICAL)
        print(json.dumps(audit_one(args.one)))
        return

    sys.path.insert(0, str(CLIENT_DIR))
    import redback_util as ru
    import redback_exclusions as excl

    names = list(ru.build_registry(explicit=False))
    print(f"Auditing {len(names)} candidate models with {args.jobs} jobs...", file=sys.stderr)
    with ThreadPoolExecutor(args.jobs) as pool:
        results = list(pool.map(lambda n: run_subprocess(n, args.timeout), names))
    results.sort(key=lambda r: r["name"])
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=1))

    broken = {r["name"]: r["error"] for r in results if "error" in r}
    achromatic = sorted(r["name"] for r in results if r.get("achromatic"))
    min_time = {r["name"]: r["min_time"] for r in results
                if "error" not in r and r.get("min_time", MIN_TIME_CANDIDATES[0]) > MIN_TIME_CANDIDATES[0]}
    max_time = {r["name"]: r["max_time"] for r in results
                if "error" not in r and r.get("max_time", MAX_TIME_CANDIDATES[0]) < MAX_TIME_CANDIDATES[0]}
    slow = sorted(r["name"] for r in results if r.get("seconds", 0) > SLOW_SECONDS)
    lc_only = sorted(r["name"] for r in results
                     if "error" not in r and "max_time" in r and not r.get("sed_ok"))
    fixed_now = sorted(r["name"] for r in results if r.get("listed_broken") and "error" not in r)

    def show(title, body):
        print(f"\n# --- {title} ---")
        print(body)

    show("BROKEN_MODELS: new failures (not yet listed)",
         "\n".join(f'    "{n}": "{e}",' for n, e in broken.items()
                   if n not in excl.BROKEN_MODELS) or "    (none)")
    show("BROKEN_MODELS entries that now work (consider removing)",
         "\n".join(f"    {n}" for n in fixed_now) or "    (none)")
    show("achromatic output (same at every frequency; probably bolometric)",
         "\n".join(f'    "{n}": "achromatic output",' for n in achromatic) or "    (none)")
    overrides = {r["name"]: r["suggested_defaults"] for r in results
                 if "suggested_defaults" in r and r["name"] not in excl.DEFAULT_OVERRIDES}
    show("DEFAULT_OVERRIDES: models that give NaN at the prior midpoint (new entries)",
         "".join(f'    "{n}": {v},\n' for n, v in overrides.items()) or "    (none)")
    show("MIN_TIME_DAYS", "MIN_TIME_DAYS = {\n" + "".join(f'    "{n}": {t},\n' for n, t in min_time.items()) + "}")
    show("MAX_TIME_DAYS", "MAX_TIME_DAYS = {\n" + "".join(f'    "{n}": {t},\n' for n, t in max_time.items()) + "}")
    show("SLOW_MODELS", "SLOW_MODELS = {\n" + "".join(f'    "{n}",\n' for n in slow) + "}")
    show("LIGHTCURVE_ONLY (SED view fails)", "LIGHTCURVE_ONLY = {\n" + "".join(f'    "{n}",\n' for n in lc_only) + "}")
    ok = sum("error" not in r for r in results)
    print(f"\n{ok}/{len(results)} candidate models evaluate.", file=sys.stderr)


if __name__ == "__main__":
    main()
