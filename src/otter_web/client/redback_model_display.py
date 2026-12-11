"""
The OTTER x Redback page: plot Redback models on top of OTTER photometry.

The model list, slider specs, evaluation and fitting live in redback_util.py;
which models are shown is controlled by redback_exclusions.py.
"""
import asyncio
import io
import logging
import os
from urllib.parse import urlencode

import numpy as np
import pandas as pd
from nicegui import background_tasks, context, run, ui

from otter.exceptions import FailedQueryError

from ..config import WEB_BASE_URL
from ..theme import frame
from . import redback_util as ru
from .search_util import db

logger = logging.getLogger(__name__)

PAGE_URL = os.path.join(WEB_BASE_URL, "redback_interactive")
DEFAULT_MODEL = "arnett"
EVAL_TIMEOUT = 15  # seconds for one plot update
FIT_TIMEOUT = 30  # seconds for a fit
REDBACK_ADS = "https://ui.adsabs.harvard.edu/abs/2024MNRAS.531.1203S/abstract"
REDBACK_DOCS = "https://redback.readthedocs.io"

REGISTRY = ru.build_registry()
CATEGORIES = ru.categories(REGISTRY)


@ui.page(PAGE_URL)
async def redback_plot(model: str = "", transient: str = ""):
    page = RedbackPage()
    page.build(model if model in REGISTRY else DEFAULT_MODEL)
    if transient:
        try:
            await context.client.connected(timeout=30)
        except TimeoutError:
            return
        page.name_input.value = transient
        await page.load_transient()


def _load_photometry(t):
    """OTTER photometry in mJy / Hz / MJD, or None."""
    try:
        return t.clean_photometry(flux_unit="mJy", freq_unit="Hz", date_unit="MJD")
    except FailedQueryError:
        return None


def _transient_meta(t):
    try:
        z = t.get_redshift()
    except (KeyError, ValueError, TypeError):
        z = None
    try:
        disc = t.get_discovery_date()
    except (KeyError, ValueError, TypeError):
        disc = None
    return (float(z) if z is not None else None), disc


class RedbackPage:
    """State and widgets for one browser tab."""

    def __init__(self):
        self.info = None
        self.specs, self.fixed = [], {}
        self.sliders, self.numbers, self.locks = {}, {}, {}
        self.view = "lightcurve"
        self.selected_bands = []
        self.units = "mJy"
        self.log_time = True
        self.show_limits = True
        self.epoch = 10.0
        self.window = 2.0

        # OTTER data
        self.transient_name = None
        self.redshift = None
        self.discovery = None
        self.ref_mjd = None
        self.data = None
        self.bands = None
        self.fit_excluded = set()  # bands left out of the fit

        self._pending = False
        self._worker = None
        self.last_curves = []

    # ------------------------------------------------------------------
    # layout
    # ------------------------------------------------------------------

    def build(self, model_name):
        with frame():
            ui.label("OTTER x Redback").classes("text-h3")
            ui.markdown(
                f"Plot any of {len(REGISTRY)} [Redback]({REDBACK_DOCS}) models on top of OTTER "
                "photometry, and get a quick best-fit estimate. If this helps your work, please cite "
                f"[OTTER]({os.path.join(WEB_BASE_URL, 'citing')}), [Redback]({REDBACK_ADS}) "
                "and the model's own references (listed with each model)."
            )
            with ui.element("q-banner").props("dense rounded").classes("bg-amber-1 text-dark w-full") as banner:
                ui.label(
                    "This page is in beta. Please report models that look wrong to the OTTER and "
                    "Redback GitHub issue trackers."
                )
                with banner.add_slot("action"):
                    ui.button("Dismiss", on_click=banner.delete).props("flat dense color=dark")
            with ui.expansion("How to use this page", icon="help_outline").classes("w-full"):
                ui.markdown(
                    "1. Pick a model on the left. Search by name or filter by category.\n"
                    "2. Optionally load a transient from OTTER by name. Its redshift (if known) is put on "
                    "the redshift slider and locked, and its best-sampled bands are selected.\n"
                    "3. Move the sliders, or type values in the boxes. Log-scaled parameters are shown as "
                    "log10 of the value. **t0** shifts the model's explosion time relative to the OTTER "
                    "discovery date.\n"
                    "4. **Fit to data** runs a least-squares fit (scipy `curve_fit`) to the detections in "
                    "the plotted bands (light curve) or in the plotted time window (SED). Parameters with "
                    "*lock* ticked are held fixed. Upper limits are shown but not fit. This is a quick "
                    "estimate, not a posterior; use Redback itself for a full fit.\n"
                    "5. **Copy Redback code** gives a Python snippet that reproduces the plotted model.\n\n"
                    "Fluxes are flux densities in mJy (or AB magnitudes), times are observer-frame days. "
                    "The page URL links to the current model and transient."
                )

            with ui.element("div").classes("grid grid-cols-1 lg:grid-cols-4 gap-4 w-full"):
                with ui.card().classes("lg:col-span-1 w-full"):
                    self._build_model_browser()
                with ui.column().classes("lg:col-span-3 w-full gap-2"):
                    self.header = ui.column().classes("w-full gap-1")
                    self._build_transient_row()
                    with ui.card().classes("w-full"):
                        self.controls = ui.row().classes("w-full items-center gap-4")
                        self.plot = ui.plotly({"data": [], "layout": {"height": 520}}).classes("w-full")
                        self.message = ui.label("").classes("text-caption text-grey-8")
                        self.fit_controls = ui.row().classes("w-full items-center gap-2")
                        with ui.row().classes("items-center gap-2"):
                            self.fit_button = ui.button("Fit to data", icon="auto_graph", on_click=self.run_fit)
                            ui.button("Reset parameters", icon="restart_alt", on_click=self.reset_parameters).props("outline")
                            ui.button("Copy Redback code", icon="code", on_click=self.show_code).props("outline")
                            ui.button("Download CSV", icon="download", on_click=self.download_csv).props("outline")
                        self.fit_box = ui.column().classes("w-full")
                    with ui.card().classes("w-full"):
                        ui.label("Parameters").classes("text-h6")
                        self.params_box = ui.element("div").classes(
                            "grid grid-cols-1 md:grid-cols-2 gap-x-8 gap-y-1 w-full"
                        )
        self.select_model(model_name)
        # bring a deep-linked model into view in the list
        if getattr(self, "_selected_item", None) is not None:
            ui.run_javascript(
                f"setTimeout(() => document.getElementById('c{self._selected_item.id}')"
                f"?.scrollIntoView({{block: 'center'}}), 300)"
            )

    def _build_model_browser(self):
        ui.label("Models").classes("text-h6")
        self.search = ui.input(placeholder="Search models...", on_change=lambda: self.model_list.refresh()) \
            .props("dense clearable").classes("w-full")
        self.category = ui.select(["All"] + CATEGORIES, value="All", label="Category",
                                  on_change=lambda: self.model_list.refresh()).props("dense").classes("w-full")
        with ui.scroll_area().classes("w-full").style("height: 60vh"):
            self.model_list()

    @ui.refreshable_method
    def model_list(self):
        query = (self.search.value or "").lower()
        names = [
            n for n, info in REGISTRY.items()
            if query in n.lower() and self.category.value in ("All", info.category)
        ]
        if not names:
            ui.label("No models match.").classes("text-grey-7")
        with ui.list().props("dense separator").classes("w-full"):
            for n in names:
                info = REGISTRY[n]
                selected = self.info is not None and n == self.info.name
                with ui.item(on_click=lambda n=n: self.select_model(n)) \
                        .classes("bg-blue-1" if selected else "") as item:
                    with ui.item_section():
                        ui.item_label(n).classes("break-all" + (" text-weight-medium" if selected else ""))
                        ui.item_label(info.category).props("caption")
                if selected:
                    self._selected_item = item

    def _build_transient_row(self):
        with ui.card().classes("w-full"):
            with ui.row().classes("w-full items-center gap-2"):
                self.name_input = ui.input("OTTER transient name", placeholder="e.g. 2020zso") \
                    .props("dense clearable").classes("w-64").on("keydown.enter", self.load_transient)
                self.load_button = ui.button("Load data", icon="cloud_download", on_click=self.load_transient)
                ui.button("Clear", on_click=self.clear_transient).props("flat")
                self.transient_status = ui.markdown("No OTTER data loaded.").classes("text-body2")

    # ------------------------------------------------------------------
    # model selection and controls
    # ------------------------------------------------------------------

    def select_model(self, name, keep_values=False):
        old_values = self.values() if keep_values else {}
        self.info = info = REGISTRY[name]
        self.specs, self.fixed = ru.parameter_specs(name, redshift=self.redshift)
        if self.view not in info.views or not keep_values:
            self.view = info.default_view
        self.log_time = info.category in ru.LOG_TIME_CATEGORIES if not keep_values else self.log_time
        self.selected_bands = self._default_bands()
        self.epoch, self.window = self._default_epoch()
        self.fit_box.clear()

        self._build_header()
        self._build_params(old_values)
        self._build_controls()
        self._build_fit_controls()
        self.model_list.refresh()
        self._update_url()
        self.request_render()

    def _build_header(self):
        info = self.info
        self.header.clear()
        with self.header:
            with ui.row().classes("items-center gap-2"):
                ui.label(info.name).classes("text-h5")
                ui.badge(info.category).props("outline")
                if info.slow:
                    ui.badge("slow model").props("color=orange").tooltip(
                        "This model takes up to a second per update, so the plot may lag the sliders.")
                if info.max_time_days:
                    ui.badge(f"valid to {info.max_time_days:g} d").props("color=grey-7").tooltip(
                        "The model is only defined up to this (source-frame) time.")
            if info.summary:
                ui.label(info.summary).classes("text-body2")
            links = " · ".join(f"[{_ads_label(c)}]({c})" for c in info.citations)
            ui.markdown(f"**Cite:** {links + ' · ' if links else ''}[Redback]({REDBACK_ADS})").classes("text-body2")

    def _build_params(self, old_values=None):
        old_values = old_values or {}
        self.sliders, self.numbers, self.locks = {}, {}, {}
        self.params_box.clear()
        with self.params_box:
            for spec in self.specs:
                value = old_values.get(spec.name, spec.default)
                if spec.name == "redshift" and self.redshift is not None:
                    value = spec.default
                value = float(np.clip(value, spec.min, spec.max))
                with ui.column().classes("w-full gap-0"):
                    with ui.row().classes("w-full items-center no-wrap gap-2"):
                        label = ui.label(spec.label).classes("text-body2 grow")
                        if spec.description:
                            label.tooltip(spec.description)
                        number = ui.number(value=value, format="%.4g", step=spec.step,
                                           min=spec.min, max=spec.max) \
                            .props("dense borderless input-class=text-right").classes("w-24")
                        lock = ui.checkbox("lock").props("dense size=xs").tooltip("Hold fixed when fitting")
                    slider = ui.slider(min=spec.min, max=spec.max, step=spec.step, value=value) \
                        .props("dense").classes("w-full")
                number.bind_value(slider)
                slider.on_value_change(lambda _: self.request_render())
                self.sliders[spec.name], self.numbers[spec.name], self.locks[spec.name] = slider, number, lock
                if spec.name == "redshift" and self.redshift is not None:
                    lock.value = True
        self._update_t0_state()

    def _update_t0_state(self):
        if "t0" not in self.sliders:
            return
        has_data = self.data is not None
        for el in (self.sliders["t0"], self.numbers["t0"], self.locks["t0"]):
            el.set_enabled(has_data)
        if not has_data:
            self.sliders["t0"].tooltip("t0 is only used once OTTER data is loaded")

    def _build_controls(self):
        info = self.info
        self.controls.clear()
        with self.controls:
            if len(info.views) > 1:
                ui.toggle({"lightcurve": "Light curve", "sed": "SED"}, value=self.view,
                          on_change=lambda e: self._set_view(e.value))
            if self.view == "lightcurve":
                options = self._band_options()
                ui.select(options, multiple=True, value=[b for b in self.selected_bands if b in options],
                          label="Bands", on_change=lambda e: self._set("selected_bands", list(e.value))) \
                    .props("dense use-chips").classes("min-w-[16rem] max-w-[40rem]")
                ui.toggle(["mJy", "AB mag"], value=self.units, on_change=lambda e: self._set("units", e.value)) \
                    .props("dense")
                ui.checkbox("log time", value=self.log_time, on_change=lambda e: self._set("log_time", e.value))
            if self.view == "sed" and (info.xkind == "time" or info.takes_time or self.data is not None):
                epoch_label = "Epoch (days since discovery)" if self.data is not None else "Epoch (days since explosion)"
                ui.number(epoch_label, value=self.epoch, format="%.3g",
                          on_change=lambda e: self._set("epoch", e.value)).props("dense").classes("w-48")
                if self.data is not None:
                    ui.number("± window (days)", value=self.window, min=0, format="%.3g",
                              on_change=lambda e: self._set("window", e.value)).props("dense").classes("w-32") \
                        .tooltip("OTTER points within this many days of the epoch are plotted and fit")
                    epochs = ru.data_epochs(self._fit_pool())
                    if epochs:
                        options = {i: f"{e['epoch']:g} d ({e['n']} det.)" for i, e in enumerate(epochs)}
                        current = next((i for i, e in enumerate(epochs)
                                        if e["epoch"] == self.epoch and e["window"] == self.window), None)
                        ui.select(options, value=current, label="Epochs with data",
                                  on_change=lambda e, ep=epochs: self._jump_to_epoch(ep[e.value]) if e.value is not None else None) \
                            .props("dense").classes("w-44") \
                            .tooltip("Observing epochs with detections in the bands being fit")
            if self.data is not None:
                ui.checkbox("upper limits", value=self.show_limits,
                            on_change=lambda e: self._set("show_limits", e.value))

    def _build_fit_controls(self):
        """Choose which bands the fit uses; only shown when data is loaded."""
        self.fit_controls.clear()
        if self.bands is None or not len(self.bands):
            self.fit_count = None
            return
        det = self.bands[self.bands.n_det > 0]
        self.fit_excluded &= set(det.band)
        with self.fit_controls:
            options = {r.band: f"{r.band} ({ru.OBS_TYPE_LABELS.get(r.obs_type, r.obs_type)})"
                       for r in det.itertuples()}
            ui.select(options, multiple=True, value=sorted(self.fit_excluded), label="Exclude from fit",
                      on_change=lambda e: self._set_fit_excluded(e.value)) \
                .props("dense use-chips clearable").classes("min-w-[16rem] max-w-[36rem]") \
                .tooltip("Bands to leave out of 'Fit to data'. They stay on the plot, faded.")
            obs_types = [o for o in ru.OBS_TYPE_LABELS if o in set(det.obs_type)]
            if len(obs_types) > 1:
                ui.label("Fit only:").classes("text-body2")
                for o in obs_types:
                    ui.button(ru.OBS_TYPE_LABELS[o],
                              on_click=lambda o=o: self._set_fit_excluded(ru.bands_outside(det, {o}), rebuild=True)) \
                        .props("dense outline size=sm")
                ui.button("All", on_click=lambda: self._set_fit_excluded([], rebuild=True)).props("dense outline size=sm")
            self.fit_count = ui.label("").classes("text-caption text-grey-8")
        self._update_fit_count()

    def _set_fit_excluded(self, bands, rebuild=False):
        self.fit_excluded = set(bands or [])
        if rebuild:
            self._build_fit_controls()
        if self.view == "sed":
            # epochs with fittable data change; move off an epoch with none
            snap = self._snapshot()
            if snap is not None and not (~self._fit_data(snap).upperlimit).any():
                self.epoch, self.window = self._default_epoch()
            self._build_controls()
        self.request_render()

    def _jump_to_epoch(self, epoch):
        self.epoch, self.window = epoch["epoch"], epoch["window"]
        self._build_controls()
        self.request_render()

    def _fit_data(self, snap):
        return ru.fit_selection(self.data, snap["view"], [b for b, _ in snap["bands"]],
                                snap["epoch"], snap["window"], self.fit_excluded)

    def _update_fit_count(self):
        if getattr(self, "fit_count", None) is None or self.data is None:
            return
        snap = self._snapshot()
        if snap is None:
            return
        n = int((~self._fit_data(snap).upperlimit).sum())
        where = "in the plotted bands" if snap["view"] == "lightcurve" else "in the epoch window"
        self.fit_count.set_text(f"{n} detections {where} will be fit.")

    def _set(self, attr, value):
        if value is None:
            return
        setattr(self, attr, value)
        self.request_render()

    def _set_view(self, view):
        self.view = view
        self.fit_box.clear()
        self._build_controls()
        self.request_render()

    def _band_options(self):
        options = {}
        if self.bands is not None:
            for row in self.bands.itertuples():
                options[row.band] = f"{row.band} ({row.n_det} det.)"
        for label in ru.STANDARD_BANDS:
            options.setdefault(label, label)
        return options

    def _band_freq(self, label):
        if self.bands is not None and label in set(self.bands.band):
            return float(self.bands.set_index("band").loc[label, "freq"])
        return ru.STANDARD_BANDS.get(label)

    def _default_bands(self):
        if self.bands is not None:
            chosen = ru.default_bands(self.bands, self.info)
            if chosen:
                return chosen
        return list(ru.default_frequencies(self.info))

    def _fit_pool(self):
        """Data the SED fit can use: not excluded, and (unless that leaves
        nothing) in the model's own wavelength domain."""
        df = self.data[~self.data.band.isin(self.fit_excluded)]
        dom = df[df.obs_type.isin(ru.DOMAIN_OBS_TYPES[self.info.domain])]
        return dom if (~dom.upperlimit).any() else df

    def _default_epoch(self):
        if self.data is not None and len(self.data):
            epochs = ru.data_epochs(self._fit_pool())
            if epochs:
                best = max(epochs, key=lambda e: e["n"])
                return best["epoch"], best["window"]
            det = self.data[~self.data.upperlimit]
            epoch = float(np.median(det.phase)) if len(det) else float(np.median(self.data.phase))
            return round(epoch, 1), max(1.0, round(0.1 * abs(epoch), 1))
        return (1.0 if self.info.category in ru.BROADBAND_CATEGORIES else 10.0), 2.0

    def values(self):
        return {name: float(s.value) for name, s in self.sliders.items() if s.value is not None}

    # ------------------------------------------------------------------
    # OTTER data
    # ------------------------------------------------------------------

    async def load_transient(self):
        name = (self.name_input.value or "").strip()
        if not name:
            return
        self.load_button.props("loading")
        self.transient_status.set_content(f"Loading **{name}** from OTTER...")
        try:
            res = await run.io_bound(db.query, names=name)
            if not len(res):
                self.transient_status.set_content(f"No transient called **{name}** in OTTER.")
                return
            exact = [t for t in res if getattr(t, "default_name", "").lower() == name.lower()]
            t = (exact or list(res))[0]
            phot = await run.io_bound(_load_photometry, t)
            z, disc = _transient_meta(t)
        except Exception as exc:
            logger.exception("loading transient for the redback page")
            self.transient_status.set_content(f"Could not load **{name}**: {exc}")
            return
        finally:
            self.load_button.props(remove="loading")

        self.transient_name = getattr(t, "default_name", name)
        self.redshift = z if (z is not None and z > 0) else None
        self.discovery = disc
        if disc is not None:
            self.ref_mjd = float(disc.mjd)
        elif phot is not None and len(phot):
            self.ref_mjd = float(np.nanmin(pd.to_numeric(phot.converted_date, errors="coerce")))
        else:
            self.ref_mjd = 0.0
        self.data = ru.prepare_data(phot, self.ref_mjd)
        self.bands = ru.summarize_bands(self.data)
        self.fit_excluded = set()

        link = os.path.join(WEB_BASE_URL, "transient", self.transient_name)
        zs = f"z = {self.redshift:g}" if self.redshift is not None else "redshift unknown"
        ds = f"discovered {disc.iso[:10]}" if disc is not None else "no discovery date (phase from first point)"
        if len(self.data):
            ns = f"{len(self.data)} points in {len(self.bands)} bands"
        else:
            ns = "**no usable photometry**"
        self.transient_status.set_content(f"[**{self.transient_name}**]({link}): {zs}, {ds}, {ns}.")
        self.select_model(self.info.name, keep_values=True)

    def clear_transient(self):
        self.name_input.value = ""
        self.transient_name = self.redshift = self.discovery = self.ref_mjd = None
        self.data = self.bands = None
        self.fit_excluded = set()
        self.transient_status.set_content("No OTTER data loaded.")
        self.select_model(self.info.name, keep_values=True)

    def _update_url(self):
        query = {"model": self.info.name}
        if self.transient_name:
            query["transient"] = self.transient_name
        try:
            # query string only: keeps the current path, including any proxy prefix
            ui.navigate.history.replace(f"?{urlencode(query)}")
        except Exception:  # not critical
            pass

    # ------------------------------------------------------------------
    # rendering
    # ------------------------------------------------------------------

    def request_render(self):
        """Re-plot soon. While a model evaluation is running, only the most
        recent request is kept, so dragging a slider never queues up work."""
        self._pending = True
        self._update_fit_count()
        if self._worker is None or self._worker.done():
            self._worker = background_tasks.create(self._render_loop(), name="redback-render")

    async def _render_loop(self):
        while self._pending:
            self._pending = False
            snap = self._snapshot()
            if snap is None:
                return
            try:
                curves = await asyncio.wait_for(run.io_bound(_compute_curves, snap), EVAL_TIMEOUT)
                note = ""
            except asyncio.TimeoutError:
                curves, note = [], f"The model took longer than {EVAL_TIMEOUT} s to evaluate."
            except ru.ModelError as exc:
                curves, note = [], f"The model failed at these parameters: {exc}"
            except Exception as exc:
                logger.exception("redback page render")
                curves, note = [], f"Something went wrong: {exc}"
            self._draw(snap, curves, note)

    def _snapshot(self):
        if self.info is None or not self.sliders:
            return None
        has_data = self.data is not None and len(self.data) > 0
        bands = [(b, self._band_freq(b)) for b in self.selected_bands]
        bands = [(b, f) for b, f in bands if f]
        snap = dict(
            info=self.info, specs=self.specs, fixed=self.fixed, values=self.values(),
            view=self.view, bands=bands, units=self.units, log_time=self.log_time,
            show_limits=self.show_limits, epoch=float(self.epoch or 0), window=float(self.window or 0),
            has_data=has_data, data=self.data if has_data else None,
            fit_excluded=set(self.fit_excluded),
        )
        snap["xrange"] = self._xrange(snap)
        return snap

    def _xrange(self, snap):
        info = self.info
        if snap["view"] != "lightcurve":
            return None
        if snap["has_data"]:
            sel = self.data[self.data.band.isin([b for b, _ in snap["bands"]])]
            if (~sel.upperlimit).any():  # limits can span years; frame the detections
                sel = sel[~sel.upperlimit]
            if len(sel):
                # ignore a few stray early points (e.g. precursors) when framing
                lo = float(np.percentile(sel.phase, 2)) if len(sel) > 50 else float(sel.phase.min())
                hi = float(sel.phase.max())
                if snap["log_time"]:
                    return max(min(lo, hi / 10) * 0.7, 1e-2) if lo > 0 else 1e-2, hi * 1.5
                span = max(hi - lo, 1.0)
                return lo - 0.1 * span, hi + 0.1 * span
        tmax = ru.DEFAULT_TMAX.get(info.category, ru.DEFAULT_TMAX_OTHER)
        if info.max_time_days:
            tmax = min(tmax, info.max_time_days)
        return (1e-2 if snap["log_time"] else 0.0), tmax

    def _draw(self, snap, curves, note=""):
        self.last_curves = (snap, curves)
        traces = []
        mag = snap["view"] == "lightcurve" and snap["units"] == "AB mag"

        df = None
        if snap["has_data"]:
            df = snap["data"]
            if snap["view"] == "lightcurve":
                df = df[df.band.isin([b for b, _ in snap["bands"]])]
            else:
                df = ru.sed_window(df, snap["epoch"], snap["window"])
            if not snap["show_limits"]:
                df = df[~df.upperlimit]
        if snap["view"] == "lightcurve":
            colors = ru.band_colors(f for _, f in snap["bands"])
            band_color = {b: colors[float(f)] for b, f in snap["bands"]}
        else:
            medians = df.groupby("band").freq.median() if df is not None else pd.Series(dtype=float)
            colors = ru.band_colors(medians.values)
            band_color = {b: colors[float(f)] for b, f in medians.items()}

        # OTTER data
        if df is not None:
            for band, grp in df.groupby("band", sort=False):
                color = band_color.get(band, "#555555")
                excluded = band in snap["fit_excluded"]
                for is_limit, sub in grp.groupby("upperlimit"):
                    x = sub.phase if snap["view"] == "lightcurve" else sub.freq
                    y = ru.mjy_to_abmag(sub.flux) if mag else sub.flux
                    trace = dict(
                        type="scatter", mode="markers", x=list(x), y=list(y),
                        name=f"{band} (not fit)" if excluded else f"{band}",
                        legendgroup=band, showlegend=not is_limit, opacity=0.3 if excluded else 1.0,
                        marker=dict(color=color, size=8 if not is_limit else 9,
                                    symbol="triangle-down-open" if is_limit else "circle",
                                    line=dict(width=1, color="black") if not is_limit else dict(color=color)),
                        customdata=list(zip(sub.telescope, sub.ref, sub.phase)),
                        hovertemplate=(f"{band}{' (upper limit)' if is_limit else ''}<br>"
                                       "phase %{customdata[2]:.2f} d<br>%{y:.3g}<br>"
                                       "%{customdata[0]}<br>%{customdata[1]}<extra></extra>"),
                    )
                    if not is_limit:
                        err = sub.err.to_numpy()
                        if mag:
                            err = 1.0857 * err / sub.flux.to_numpy()
                        trace["error_y"] = dict(type="data", array=list(err), visible=True, thickness=1, width=0)
                    traces.append(trace)

        # model
        for label, freq, x, y in curves:
            yy = ru.mjy_to_abmag(y) if mag else y
            traces.append(dict(
                type="scatter", mode="lines", x=list(x), y=[None if not np.isfinite(v) else float(v) for v in yy],
                name=f"model {label}", legendgroup=label,
                line=dict(color=band_color.get(label, "#333333"), width=2.5),
                hovertemplate=f"model {label}<br>%{{x:.3g}}<br>%{{y:.3g}}<extra></extra>",
            ))

        if snap["view"] == "lightcurve":
            xtitle = "Days since discovery" if snap["has_data"] else "Days since explosion (observer frame)"
            xaxis = dict(title=xtitle, type="log" if snap["log_time"] else "linear")
            if snap["xrange"]:
                lo, hi = snap["xrange"]
                xaxis["range"] = [np.log10(lo), np.log10(hi)] if snap["log_time"] else [lo, hi]
        else:
            xaxis = dict(title="Frequency (Hz)", type="log", exponentformat="power")
        yaxis = dict(title="AB magnitude", autorange="reversed") if mag else \
            dict(title="Flux density (mJy)", type="log", exponentformat="power")
        if not mag:
            yaxis.update(_log_yrange(traces, curves))

        title = None
        if snap["view"] == "sed" and (snap["info"].xkind == "time" or snap["info"].takes_time or snap["has_data"]):
            title = f"SED at {snap['epoch']:g} days" + (" since discovery" if snap["has_data"] else "")
        self.plot.figure = {
            "data": traces,
            "layout": dict(
                height=520, margin=dict(l=60, r=20, t=40 if title else 20, b=50),
                title=dict(text=title, font=dict(size=14)) if title else None,
                xaxis=xaxis, yaxis=yaxis, legend=dict(orientation="h", y=-0.18),
                uirevision=f"{snap['info'].name}-{snap['view']}-{snap['units']}-{snap['log_time']}",
                template="plotly_white",
            ),
        }
        self.plot.update()

        if not note and not curves:
            note = "Choose at least one band." if snap["view"] == "lightcurve" else "Nothing to plot."
        if not note and all(not np.isfinite(y).any() for *_, y in curves):
            note = "The model gives no finite flux at these parameters or times."
        self.message.set_text(note)

    # ------------------------------------------------------------------
    # actions
    # ------------------------------------------------------------------

    async def run_fit(self):
        if self.data is None or not len(self.data):
            ui.notify("Load an OTTER transient with photometry first.", type="warning")
            return
        snap = self._snapshot()
        data = self._fit_data(snap)
        locked = {n for n, cb in self.locks.items() if cb.value}

        self.fit_button.props("loading")
        self.fit_box.clear()
        try:
            result = await asyncio.wait_for(
                run.io_bound(ru.fit, snap["info"], snap["specs"], snap["fixed"], snap["values"], locked, data,
                             snap["view"], snap["epoch"], FIT_TIMEOUT),
                FIT_TIMEOUT + 15,
            )
        except (ValueError, ru.ModelError) as exc:
            ui.notify(str(exc), type="warning")
            return
        except asyncio.TimeoutError:
            ui.notify("The fit timed out.", type="warning")
            return
        except Exception as exc:
            logger.exception("redback page fit")
            ui.notify(f"The fit failed: {exc}", type="negative")
            return
        finally:
            self.fit_button.props(remove="loading")

        for name, value in result.values.items():
            if name in self.sliders:
                self.sliders[name].value = value
        self._show_fit(result, len(data[~data.upperlimit]))

    def _show_fit(self, result, npoints):
        labels = {s.name: s.label for s in self.specs}
        rows = []
        for name, value in result.values.items():
            err = result.errors.get(name)
            status = "locked" if name not in result.errors and self.locks[name].value else ""
            if err is None:
                unc = status
            elif not np.isfinite(err):
                unc = "unconstrained"
            else:
                unc = f"± {err:.2g}"
            rows.append(dict(parameter=labels.get(name, name), value=f"{value:.4g}", uncertainty=unc))
        excl = f" (excluding {', '.join(sorted(self.fit_excluded))})" if self.fit_excluded else ""
        self.fit_box.clear()
        with self.fit_box:
            color = "text-positive" if result.converged else "text-warning"
            ui.label(
                f"Best fit to {npoints} detections{excl}: χ²/dof = {result.chi2:.1f}/{result.dof} "
                f"= {result.redchi2:.2f} ({result.message}, {result.nfev} model evaluations)."
            ).classes(f"text-body2 {color}")
            ui.label(
                "Least-squares estimate in log flux with a 0.05 dex error floor; uncertainties are 1σ from the "
                "covariance and are usually underestimated. Use Redback for a full fit."
            ).classes("text-caption text-grey-7")
            ui.table(
                columns=[dict(name=k, label=k.capitalize(), field=k, align="left")
                         for k in ("parameter", "value", "uncertainty")],
                rows=rows,
            ).props("dense flat").classes("w-full")

    def reset_parameters(self):
        for spec in self.specs:
            self.sliders[spec.name].value = spec.default
        self.fit_box.clear()

    def show_code(self):
        snap = self._snapshot()
        params = ru.to_model_params(snap["specs"], snap["values"], snap["fixed"])
        t0 = snap["values"].get("t0", 0.0) if snap["has_data"] else 0.0
        code = ru.python_snippet(snap["info"], params, snap["view"], freqs=[f for _, f in snap["bands"]],
                                 epoch=snap["epoch"] - t0)
        with ui.dialog() as dialog, ui.card().classes("w-[48rem] max-w-full"):
            ui.label("Reproduce this model with Redback").classes("text-h6")
            ui.code(code, language="python").classes("w-full")
            ui.button("Close", on_click=dialog.close).props("flat")
        dialog.open()

    def download_csv(self):
        if not self.last_curves or not self.last_curves[1]:
            ui.notify("Nothing to download yet.", type="warning")
            return
        snap, curves = self.last_curves
        xname = "phase_days" if snap["view"] == "lightcurve" else "frequency_hz"
        frames = [pd.DataFrame({"curve": label, "frequency_hz": freq, xname: x, "flux_density_mjy": y})
                  for label, freq, x, y in curves]
        df = pd.concat(frames)
        if snap["view"] == "lightcurve":
            df = df.drop(columns="frequency_hz").rename(columns={"curve": "band"})
        buf = io.StringIO()
        buf.write(f"# redback model: {snap['info'].name}\n")
        if self.transient_name:
            buf.write(f"# OTTER transient: {self.transient_name} (phase relative to MJD {self.ref_mjd:.3f})\n")
        if snap["view"] == "sed":
            buf.write(f"# epoch: {snap['epoch']:g} days\n")
        for s in snap["specs"]:
            v = snap["values"].get(s.name)
            buf.write(f"# {s.name} = {s.to_model(v):.6g}\n")
        df.to_csv(buf, index=False)
        ui.download.content(buf.getvalue(), f"{snap['info'].name}.csv", "text/csv")


def _compute_curves(snap):
    """Model curves for a snapshot: list of (label, freq Hz, x, flux mJy).
    Runs in a worker thread."""
    info, specs = snap["info"], snap["specs"]
    params = ru.to_model_params(specs, snap["values"], snap["fixed"])
    t0 = snap["values"].get("t0", 0.0) if snap["has_data"] else 0.0
    if snap["view"] == "lightcurve":
        xmin, xmax = snap["xrange"]
        times = ru.model_time_grid(info, xmin, xmax, t0=t0, log=snap["log_time"],
                                   redshift=params.get("redshift", 0.0))
        if not len(times):
            return []
        return [(label, freq, times + t0, ru.evaluate_lightcurve(info, params, freq, times))
                for label, freq in snap["bands"]]
    data_freqs = None
    if snap["has_data"]:
        data_freqs = ru.sed_window(snap["data"], snap["epoch"], snap["window"]).freq.to_numpy()
    freqs = ru.sed_grid(info, data_freqs)
    needs_time = info.xkind == "time" or info.takes_time
    flux = ru.evaluate_sed(info, params, freqs, time=(snap["epoch"] - t0) if needs_time else None)
    return [("SED", None, freqs, flux)]


def _log_yrange(traces, curves):
    """A log y range: the plotted data padded by a dex, or without data the
    top 5 dex below the model's peak."""
    ys = [v for t in traces if t["mode"] == "markers" and "error_y" in t for v in t["y"] if v and v > 0]
    if ys:
        lo, hi = np.log10(min(ys)), np.log10(max(ys))
        return {"range": [lo - 1.0, hi + 1.0]}
    model = np.concatenate([np.asarray(y, dtype=float) for *_, y in curves]) if curves else np.array([])
    model = model[np.isfinite(model) & (model > 0)]
    if not len(model):
        return {}
    hi = np.log10(model.max()) + 0.5
    return {"range": [max(np.log10(model.min()) - 0.2, hi - 5.5), hi]}


def _ads_label(url):
    """'2019ApJ...884...83V' from an ADS URL, or the URL."""
    part = url.rstrip("/").split("/abs/")[-1].split("/")[0]
    return part.replace("%26", "&") if part else url
