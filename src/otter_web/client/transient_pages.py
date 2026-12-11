import os
import io
import html
import json
import asyncio
from concurrent.futures import ThreadPoolExecutor
from nicegui import ui, context, background_tasks, run
import numpy as np
import pandas as pd
import time
from urllib.parse import urlencode
from requests.exceptions import RequestException

from astropy.time import Time
import astropy.units as u

from dustmaps.sfd import SFDWebQuery

from ..theme import frame
from ..config import WEB_BASE_URL, PRIVATE_DATADIR
from .search_util import db

from otter.exceptions import FailedQueryError, OtterLimitationError

from plotly import graph_objects as go
import matplotlib as mpl
from itertools import cycle

YAXES_IS_REVERSED = False
SNR_THRESHOLD = 1
# skip the darkest ends of the jet colormap so every band shows in dark mode too
JET_RANGE = (0.1, 0.9)
ADS_BASE_URL = "https://ui.adsabs.harvard.edu/abs/"
NED_CONE_URL = (
    "https://ned.ipac.caltech.edu/conesearch?search_type=Near%20Position%20Search"
    "&in_csys=Equatorial&in_equinox=J2000&ra={ra:.7f}d&dec={dec:.7f}d"
    "&radius=0.02&Z_CONSTRAINT=Unconstrained"
)
# Legacy Survey sky viewer centred on, and marking, a position
LEGACY_VIEWER_URL = (
    "https://www.legacysurvey.org/viewer?ra={ra:.7f}&dec={dec:.7f}"
    "&zoom=16&mark={ra:.7f},{dec:.7f}"
)
ALLOWED_NON_BIBS = {
    "TNS",
    "ASAS-SN",
    "ATLAS",
    "Pan-STARRS",
    "GaiaAlerts",
    "ZTF",
    "WISeREP",
    "SOUSA"
}

DELTA_T = 10
MIN_T = 0
MAX_T = None
XAXIS = "Observed Frequency [GHz]"

import logging
logger = logging.getLogger("otter-log")

from contextlib import contextmanager
@contextmanager
def suppress_logger(logger, level=logging.ERROR):
    original_level = logger.level
    logger.setLevel(level)
    try:
        yield
    finally:
        logger.setLevel(original_level)

def _derive_marker(row):

    if row.upperlimit:
        base_marker = "triangle-down"
    else:
        if "corr_host" in row and not (pd.isna(row.corr_host) or row.corr_host):
            # if the data is not host subtracted
            base_marker = "square"
        else:
            # if the data is host subtracted OR it is nan
            base_marker = "circle"

    if "corr_host" not in row or (pd.isna(row.corr_host) and row.obs_type in {"uvoir", "radio"}):
        base_marker += "-open"

    return base_marker
        
ALL_LABEL = "All"
REGIME_NAMES = {'radio': 'Radio', 'uvoir': 'UV/Optical/IR', 'xray': 'X-Ray'}
LC_LABELS = {
    # label: (y axis title, y axis type)
    'Radio': ('Flux Density [mJy]', "log"),
    'UV/Optical/IR': ('AB Magnitude', "linear"),
    'X-Ray': ('Flux Density [uJy]', "log"),
    ALL_LABEL: ('Flux Density [mJy]', "log"),
}

def _lc_reference_mjd(phot, meta):
    """
    The time zero for the light curve: the discovery date, else 10 days
    before the first detection (or first point, if there are only limits).
    """
    disc_date = meta.get_discovery_date()
    if disc_date is not None:
        return disc_date.mjd

    if np.all(phot.upperlimit):
        first = phot.converted_date.min()
    else:
        first = phot[~phot.upperlimit].converted_date.min()
    return Time(first, format="iso").mjd - 10

def plot_lightcurve(phot, obs_label, plot, meta, show_limits=True,
                    offset_step=0.0, log_x=False):
    """
    Plot the light curve for one wavelength regime (or "All").

    offset_step shifts band i by i*offset_step: in magnitudes on a magnitude
    axis, or by a factor of 10**(i*offset_step) on a log flux axis.

    log_x plots against days since the reference date on a log axis, which
    drops points at or before that date. Returns how many points were dropped.
    """

    logger.info(f"plot_lightcurve called: phot type={type(phot)}, phot len={len(phot) if phot is not None else 'None'}")

    if len(phot) == 0:
        for trace in plot.figure.data:
            trace.visible = 'legendonly'
        plot.update()
        return 0

    n_dropped = 0
    try:
        plot.figure.data = []
        plot.update()
        fig = plot.figure

        if obs_label not in LC_LABELS:
            raise ValueError('Invalid plot label!')
        ylabel, yaxis_type = LC_LABELS[obs_label]

        t0 = _lc_reference_mjd(phot, meta)

        # "All" mixes regimes, so group by regime as well as filter
        if obs_label == ALL_LABEL:
            groups = list(phot.groupby(['obs_type', 'filter_name']))
        else:
            groups = [
                ((None, band), grp) for band, grp in phot.groupby('filter_name')
            ]

        cmap = mpl.colormaps['jet']
        colors = cmap(np.linspace(*JET_RANGE, len(groups)))

        for i, (((obs_type, band), grp_all), c) in enumerate(zip(groups, colors)):

            # make an approximate cut on "SNR" (really just flux/flux_err)
            if obs_label == 'UV/Optical/IR' or obs_type == 'uvoir':
                grp = grp_all[grp_all.converted_flux/grp_all.converted_flux_err > SNR_THRESHOLD]
            else:
                grp = grp_all

            # filter out upperlimits if show_limits is false
            if not show_limits:
                grp = grp[~grp.upperlimit]

            if log_x:
                x = Time(grp.converted_date.astype(str).tolist(), format="iso").mjd - t0
                keep = x > 0
                n_dropped += int(np.sum(~keep))
                grp = grp[keep]
                x = x[keep]
            else:
                x = grp.converted_date

            if len(grp) == 0:
                continue

            flux = grp.converted_flux.astype(float)
            name = band
            shift = i * offset_step
            if shift:
                if yaxis_type == "log":
                    flux = flux * 10**shift
                    name = f"{band} ×10^{shift:g}"
                else:
                    flux = flux + shift
                    name = f"{band} {shift:+g}"

            legend = {}
            if obs_type is not None:
                legend = dict(
                    legendgroup=obs_type,
                    legendgrouptitle_text=REGIME_NAMES.get(obs_type, obs_type),
                )

            markers = grp.apply(_derive_marker, axis=1)

            fig.add_scatter(
                x = x,
                y = flux,
                name = name,
                marker = dict(
                    color=mpl.colors.to_hex(c),
                    symbol=markers.tolist(),
                    size=10
                ),
                mode = 'markers',
                # the unshifted flux goes in customdata so the hover is honest
                customdata = grp[["telescope", "filter_name", "human_readable_refs", "converted_flux"]].values,
                hovertemplate = f"""
                <b>{'Days' if log_x else 'Date'}: %{{x}}<br>
                Flux: %{{customdata[3]}}</b><br>
                Telescope: %{{customdata[0]}}<br>
                Filter: %{{customdata[1]}}<br>
                Source: %{{customdata[2]}}<br>
                """,
                **legend
            )

        if offset_step:
            ylabel += " (offset)"

        # update the axis with labels
        fig.update_layout(
            dict(
                xaxis = dict(
                    title='Days Since Discovery' if log_x else 'Date',
                    type='log' if log_x else '-',
                ),
                yaxis = dict(
                    title=ylabel,
                    type=yaxis_type
                ),
                legend = dict(groupclick="toggleitem"),
            ),
            autosize=True
        )

        if obs_label == 'UV/Optical/IR':
            fig.update_yaxes(autorange='reversed')
        elif fig.layout.yaxis.autorange == 'reversed':
            fig.update_yaxes(autorange=True)

        #plot.update_figure(fig)
        plot.figure = fig
        plot.update()
        logger.info("Successfully updated the light curve plot!")
    except Exception as e:
        logger.error(f"Error in plot_lightcurve: {e}", exc_info=True)

    return n_dropped
    
def plot_sed(phot, plot, meta, dt=DELTA_T, start_time=MIN_T, end_time=MAX_T, xaxis=XAXIS):

    logger.info(f"plot_sed called: phot type={type(phot)}, phot len={len(phot) if phot is not None else 'None'}")

    try:
        plot.figure.data = []
        plot.update()
        fig = plot.figure
        
        disc_date = meta.get_discovery_date()
        if disc_date is None:
            disc_date = phot.converted_date.min()
        else:
           disc_date = disc_date.mjd     
        phot["dt"] = phot.converted_date.astype(float) - disc_date

        if end_time is None:
            end_time = phot.dt.max()

        max_t = min(phot.dt.max(), end_time)
        min_t = max(phot.dt.min(), start_time)

        cmap = mpl.colormaps['jet']
        n_lines = int(abs(max_t - min_t) // dt)
        colors = cmap(np.linspace(*JET_RANGE, n_lines))

        color_idx = 0 
        curr_time = start_time

        if xaxis == "Observed Frequency [GHz]":
            xaxis_key = "converted_freq"
        elif xaxis == "Observed Wavelength [nm]":
            xaxis_key = "converted_wave"

        while curr_time+dt < max_t:
            c = colors[color_idx]

            grp = phot[(phot.dt >= curr_time) * (phot.dt < curr_time+dt)]
            if len(grp) == 0:
                curr_time += dt
                continue

            markers = grp.apply(_derive_marker, axis=1)

            flux_err = grp.apply(
                lambda row : None if row.upperlimit else row.converted_flux_err,
                axis = 1
            )

            fig.add_scatter(
                x = grp[xaxis_key].astype(float),
                y = grp.converted_flux.astype(float),
                error_y = dict(array=flux_err.astype(float)),
                name = f"{curr_time}-{curr_time+dt}",
                marker = dict(
                    color=mpl.colors.to_hex(c),
                    symbol=markers,
                    size=10
                ),
                mode = 'markers'
            )

            curr_time += dt
            color_idx += 1

        exp_form = "power"
        fig.update_layout(
            dict(
                xaxis = dict(
                    title=xaxis,
                    type = "log",
                    exponentformat  = exp_form
                ),
                yaxis = dict(
                    title="Flux Density [Jy]",
                    type="log",
                    exponentformat = exp_form
                ),
                legend_title_text = "Time Since Discovery",
            ),
            autosize=True
        )

        #plot.update_figure(fig)
        plot.figure = fig
        plot.update()
        
        logger.info("Successfully updated the SED plot!")
    except Exception as e:
        logger.error(f"Error in plot_sed: {e}", exc_info=True)
        
def _parse_references(n0):
    n = []
    if not isinstance(n0, list):
        n0 = [n0]
    for v in n0:
        n += v.split(",")
    return [v.strip() for v in n]
    
def generate_property_table(meta):

    # get all of the references for the metadata table
    name_refs = []
    for r in meta["name"]["alias"]:
        n = _parse_references(r["reference"])
        for val in n:
            if val in ALLOWED_NON_BIBS:
                name_refs.append(val)
            else:
                name_refs.append(f"<u><a href={ADS_BASE_URL+val}>{val}</a></u>")
    name_ref_strs_uq = np.unique(name_refs)

    coord_refs = []
    for r in meta["coordinate"]:
        n = _parse_references(r["reference"])
        for val in n:
            if val in ALLOWED_NON_BIBS:
                coord_refs.append(val)
            else:
                coord_refs.append(f"<u><a href={ADS_BASE_URL+val}>{val}</a></u>")
    coord_ref_strs_uq = np.unique(coord_refs)

    class_ref_strs_uq = ""
    if "classification" in meta:
        class_refs = []
        for r in meta["classification"]["value"]:
            n = _parse_references(r["reference"])
            for val in n:
                if val in ALLOWED_NON_BIBS:
                    class_refs.append(val)
                else:
                    class_refs.append(f"<u><a href={ADS_BASE_URL+val}>{val}</a></u>")
        class_ref_strs_uq = np.unique(class_refs)
                    
    redshift_ref_strs_uq = ""
    if "distance" in meta:
        redshift_refs = []
        for r in meta["distance"]:
            if r["distance_type"] != "redshift": continue
            n = _parse_references(r["reference"])
            for val in n:
                if val in ALLOWED_NON_BIBS:
                    redshift_refs.append(val)
                else:
                    redshift_refs.append(f"<u><a href={ADS_BASE_URL+val}>{val}</a></u>")
        redshift_ref_strs_uq = np.unique(redshift_refs)

    disc_date_ref_strs_uq = ""
    if "date_reference" in meta:
        disc_date_refs = []
        for r in meta["date_reference"]:
            if r["date_type"] != "discovery": continue
            n = _parse_references(r["reference"])
            for val in n:
                if val in ALLOWED_NON_BIBS:
                    disc_date_refs.append(val)
                else:
                    disc_date_refs.append(f"<u><a href={ADS_BASE_URL+val}>{val}</a></u>")
        disc_date_ref_strs_uq = np.unique(disc_date_refs)

    ebv = "Loading..." # filled in later by _fill_ebv

    columns = [
        {
            "name": "prop",
            "label": "Property",
            "field": "prop",
            "required": True,
            "sortable": False,
            "align": "left"
        },
        {
            "name": "val",
            "label": "Value",
            "field": "val",
            "required": True,
            "sortable": False,
            "align": "left"
        },
        {
            "name": "ref",
            "label": "References",
            "field": "ref",
            "required": True,
            "sortable": False,
            "align": "left"
        }
    ]
    
    rows = [
        # list possible aliases
        {
            'prop': 'Aliases',
            'val': "; ".join(
                [f'{i["value"]}' for i in meta['name']['alias']]
            ),
            'ref': "; ".join(
                [r for r in name_ref_strs_uq]
            )
        },

        # give coordinates
        {
            'prop': 'Coordinate',
            'val': f"{meta.get_skycoord().to_string('hmsdms', precision=2)} ({meta.get_skycoord().to_string('decimal', precision=4)})",
            'ref': "; ".join(
                [r for r in coord_ref_strs_uq]
            )
        },

        # give E(B-V)
        {
            'prop': 'MW E(B-V)',
            'val': ebv,
            'ref': f'<u><a href="https://ui.adsabs.harvard.edu/abs/1998ApJ...500..525S/abstract">SFD</a></u>'
        }
    ]

    # get default classification
    try:
        classes = ", ".join(
            f'{c["object_class"]} (C={c["confidence"]})' for c in meta["classification"]["value"]
        )
        rows.append(
            {
                'prop': "Classifications (Flag)",
                "val": f"{classes}",
                "ref": "; ".join(
                    [r for r in class_ref_strs_uq]
                )
            }   
        )

    except Exception:
        pass

    # get the redshift
    try:
        z = meta.get_redshift()
        rows.append(
            {
                'prop': "Redshift",
                "val": z,
                "ref": "; ".join(
                    [r for r in redshift_ref_strs_uq]
                )
            }
        )
    except KeyError:
        pass
    
    # get the discovery date
    try:
        default_disc_date = meta.get_discovery_date()
        if default_disc_date is not None:
            rows.append(
                {
                    "prop": "Discovery Date",
                    "val": default_disc_date.iso,
                    "ref": "; ".join(
                        [r for r in disc_date_ref_strs_uq]
                    )

                }
            )
            
    except KeyError:
        pass
    
    table = (
        ui.table(columns=columns, rows=rows, row_key="prop", pagination=len(rows))
        .props("flat")
        .classes("w-full")
    )
    table.add_slot("body-cell-ref", '<q-td v-html="props.row.ref"></q-td>')

    return table

def _ref_links(refs):
    """References as html, ADS links for bibcodes and plain text otherwise."""
    out = []
    for val in np.unique(_parse_references(refs)):
        if val in ALLOWED_NON_BIBS:
            out.append(val)
        else:
            out.append(f"<u><a href={ADS_BASE_URL+val}>{val}</a></u>")
    return "; ".join(out)

def generate_host_card(meta, max_hosts=3):
    """
    A card with the host galaxy information stored in OTTER, if any. Reads the
    raw host entries rather than Transient.get_host(), which needs optional
    dependencies and skips hosts without coordinates.
    """
    from astropy.coordinates import SkyCoord

    hosts = meta["host"] if "host" in meta else []

    with ui.card().classes("w-full"):
        ui.label("Host Galaxy").classes("text-h6")

        if not hosts:
            ui.label("No host galaxy information in OTTER.")
            return

        for i, h in enumerate(hosts[:max_hosts]):
            if i > 0:
                ui.separator()

            rows = []
            if h.get("host_name"):
                rows.append(("Name", html.escape(str(h["host_name"]))))

            if h.get("host_ra") is not None and h.get("host_dec") is not None:
                try:
                    host_coord = SkyCoord(
                        h["host_ra"], h["host_dec"],
                        unit=(h["host_ra_units"], h["host_dec_units"])
                    )
                    # link the name to a NED search around the host position
                    if rows:
                        rows[0] = (
                            "Name",
                            f'<u><a href="{NED_CONE_URL.format(ra=host_coord.ra.deg, dec=host_coord.dec.deg)}"'
                            + f' target="_blank">{rows[0][1]}</a></u>'
                        )
                    coord_str = (
                        host_coord.to_string("hmsdms", precision=2)
                        + f" ({host_coord.to_string('decimal', precision=4)})"
                    )
                    legacy_url = LEGACY_VIEWER_URL.format(
                        ra=host_coord.ra.deg, dec=host_coord.dec.deg
                    )
                    rows.append((
                        "Coordinate",
                        f'<u><a href="{legacy_url}" target="_blank">{coord_str}</a></u>'
                    ))
                    offset = meta.get_skycoord().separation(host_coord).arcsec
                    rows.append(("Offset", f"{offset:.2f}″"))
                except Exception as e:
                    logger.warning(f"Could not parse the host coordinates: {e}")

            if h.get("host_z") is not None:
                rows.append(("Redshift", str(h["host_z"])))
            if h.get("host_type"):
                rows.append(("Type", h["host_type"]))
            if h.get("reference"):
                rows.append(("References", _ref_links(h["reference"])))

            with ui.grid(columns="auto 1fr").classes("gap-x-4 gap-y-1 text-sm w-full"):
                for prop, val in rows:
                    ui.label(prop).classes("font-medium")
                    ui.html(val, sanitize=False).classes("break-words min-w-0")

# dustmaps' web query has no request timeout, so a hung call can tie up its thread
# for minutes. Give it its own small pool so it can't starve the shared one.
_SFD_POOL = ThreadPoolExecutor(max_workers=2)

async def _fill_ebv(table, coord):
    loop = asyncio.get_running_loop()
    try:
        ebv = await asyncio.wait_for(
            loop.run_in_executor(_SFD_POOL, SFDWebQuery(), coord),
            timeout=5
        )
    except asyncio.TimeoutError:
        ebv = "SFD query timeout, this is likely an issue with the dustmaps package, not OTTER!"
    except RequestException:
        ebv = "SFD web query failed due to an argonaut/skymaps server issue!"

    for row in table.rows:
        if row["prop"] == "MW E(B-V)":
            row["val"] = ebv
    table.update()

def _load_spec(transient):
    """
    Pull the spectra for this transient, or None when it has none.

    Returns one row per spectrum with the wavelength/flux arrays in cells, which
    is what plot_spectra expects. Kept separate from _load_phot so a failure in
    one does not take out the other.
    """
    try:
        return transient.clean_spectra(
            wave_unit="Angstrom",
            date_unit="mjd",
        )
    except FailedQueryError:
        return None
    except Exception as e:
        # a bad spectrum should not stop the rest of the page rendering
        logger.error(f"Could not load spectra: {e}", exc_info=True)
        return None


def _spectrum_trace_label(row):
    """
    Build a legend label like "+12.0 d | SOAR | Goodman", degrading gracefully
    so we never render the word "None" to a user.
    """
    bits = []

    phase = row.get("phase")
    if phase is not None and np.isfinite(phase):
        frame_tag = "rest" if row.get("rest_frame") else "obs"
        bits.append(f"{phase:+.1f} d ({frame_tag})")
    else:
        date = row.get("converted_date")
        if date is not None and not pd.isna(date):
            bits.append(f"MJD {float(date):.2f}")

    for key in ["telescope", "instrument"]:
        val = row.get(key)
        if val is not None and not pd.isna(val) and str(val) != "":
            bits.append(str(val))

    if len(bits) == 0:
        return "spectrum"

    return " | ".join(bits)


def plot_spectra_panel(spec, plot, normalize=True, offset_step=0.0, show_err=False):
    """
    Draw every spectrum for this transient on one plotly figure.

    `normalize` defaults to True on purpose: absolutely calibrated and
    continuum normalized spectra differ by many orders of magnitude, so an
    un-normalized overlay of both is unreadable. Each spectrum is divided by its
    own median instead, which preserves the line features that matter.

    Spectra are drawn as LINES, not errorbar points. A spectrum is a dense
    continuum of order a thousand points and error bars would bury the features;
    `show_err` opts into a shaded band instead.
    """
    try:
        fig = go.Figure()

        if spec is None or len(spec) == 0:
            plot.figure = fig
            plot.update()
            return

        # oldest first, so the legend reads in time order
        if "phase" in spec and np.isfinite(spec.phase).any():
            spec = spec.sort_values("phase", na_position="last")
        elif "converted_date" in spec:
            spec = spec.sort_values("converted_date", na_position="last")

        wave_units = "Angstrom"
        flux_unit_labels = set()

        # start past viridis's near-black purple so it shows in dark mode too
        colors = cycle(mpl.colormaps["viridis"](np.linspace(0.2, 0.9, 8)))

        for i, (_, row) in enumerate(spec.iterrows()):
            wave = np.asarray(row["wavelength"], dtype=float)
            flux = np.asarray(row["flux"], dtype=float)

            if len(wave) == 0 or len(wave) != len(flux):
                logger.warning(
                    f"Skipping a spectrum with {len(wave)} wavelengths and"
                    + f" {len(flux)} fluxes."
                )
                continue

            fluxerr = row.get("fluxerr")
            err = None
            if fluxerr is not None and not np.isscalar(fluxerr):
                err = np.asarray(fluxerr, dtype=float)
                if len(err) != len(flux):
                    err = None

            scale = 1.0
            if normalize:
                median = np.nanmedian(flux)
                # a median of zero or NaN would turn the whole trace into
                # NaN/inf, so fall back to leaving it unscaled
                if np.isfinite(median) and median != 0:
                    scale = 1.0 / median

            flux = flux * scale + i * offset_step
            if err is not None:
                err = err * abs(scale)

            if row.get("converted_wave_unit"):
                wave_units = row["converted_wave_unit"]
            if row.get("flux_units"):
                flux_unit_labels.add(str(row["flux_units"]))

            rgba = next(colors)
            color = (
                f"rgb({int(rgba[0]*255)},{int(rgba[1]*255)},{int(rgba[2]*255)})"
            )

            if show_err and err is not None:
                fig.add_scatter(
                    x=np.concatenate([wave, wave[::-1]]),
                    y=np.concatenate([flux + err, (flux - err)[::-1]]),
                    fill="toself",
                    fillcolor=color.replace("rgb", "rgba").replace(")", ",0.2)"),
                    line=dict(color="rgba(255,255,255,0)"),
                    hoverinfo="skip",
                    showlegend=False,
                )

            fig.add_scatter(
                x=wave,
                y=flux,
                mode="lines",
                line=dict(width=1, color=color),
                name=_spectrum_trace_label(row),
            )

        if normalize:
            ylabel = "Normalized Flux"
        elif len(flux_unit_labels) == 1:
            ylabel = f"Flux [{flux_unit_labels.pop()}]"
        else:
            # mixed units can't share an axis honestly, so say so
            ylabel = "Flux [mixed units!]"

        if offset_step:
            ylabel += " (offset)"

        fig.update_layout(
            dict(
                xaxis=dict(title=f"Wavelength [{wave_units}]"),
                yaxis=dict(title=ylabel),
            ),
            autosize=True,
            margin=dict(l=70, r=20, t=30, b=55),
        )

        plot.figure = fig
        plot.update()
        logger.info("Successfully updated the spectra plot!")

    except Exception as e:
        logger.error(f"Error in plot_spectra_panel: {e}", exc_info=True)


def _load_phot(transient, obs_types, label_map):
    phot_types = {}
    for obs_type, u in obs_types.items():
        try:
            phot = transient.clean_photometry(
                flux_unit = u,
                date_unit = 'iso',
                obs_type = obs_type
            )
            phot_types[label_map[obs_type]] = phot
            
        except FailedQueryError:
            pass

    try:
        allphot = transient.clean_photometry(
            flux_unit = "Jy",
            date_unit = "mjd",
        )
    except FailedQueryError:
        allphot = None
        
    return allphot, phot_types

BB_DEFAULT_EPOCH_TOL = 1.0  # days
BB_DEFAULT_T_MAX = 2e5  # K


def _load_bb_phot(transient):
    """
    Load the UV/optical photometry in F_lambda for blackbody fitting, plus the
    redshift and luminosity distance. This is the slow step (clean_photometry),
    so the page runs it once and reuses the result for every refit.

    Runs in a background thread (via run.io_bound). Returns a dict with the
    photometry, z and d_L (cm), or None if no fit is possible (no redshift or no
    UV/optical detections).
    """
    try:
        d_l = transient.get_luminosity_distance()
        if d_l is None:
            return None
        z = transient.get_redshift()

        phot = transient.clean_photometry(
            flux_unit="erg/(s cm2 AA)",
            wave_unit="AA",
            date_unit="mjd",
            obs_type="uvoir",
        )
        phot = phot[~phot.upperlimit.astype(bool)]
    except (FailedQueryError, OtterLimitationError, KeyError) as exc:
        logger.info(f"No blackbody photometry for {transient.default_name}: {exc}")
        return None
    except Exception as exc:
        # never let this break the rest of the page
        logger.error(f"Loading blackbody photometry failed: {exc}", exc_info=True)
        return None

    if len(phot) == 0:
        return None

    return {"phot": phot, "z": z, "d_l": d_l.to(u.cm).value}


def _fit_bb(bb_data, epoch_tol, t_max, include_no_uv, host_ebv=0.0, host_rv=3.1):
    """
    Fit a blackbody to each epoch of the photometry loaded by _load_bb_phot.

    Args:
        bb_data (dict): output of _load_bb_phot
        epoch_tol (float): max gap in days between points in the same epoch
        t_max (float): upper bound on the fitted temperature, in K
        include_no_uv (bool): if True, also fit epochs without both UV and
            optical data
        host_ebv (float): host-galaxy E(B-V) to correct for; 0 means none
        host_rv (float): host-galaxy R_V

    Returns:
        (phot, res): the photometry that was fit (host-corrected if requested)
        and a DataFrame of fit results (may be empty), or (None, None) if
        fitting failed.
    """
    try:
        from otter.io.blackbody import fit_blackbody_epochs, correct_host_extinction
    except ImportError:
        logger.warning("This otter version has no blackbody module; skipping fits.")
        return None, None

    t4_max = t_max / 1e4  # the fit works in units of 1e4 K
    try:
        phot = bb_data["phot"]
        if host_ebv:
            phot = correct_host_extinction(phot, z=bb_data["z"], ebv=host_ebv, rv=host_rv)

        res = fit_blackbody_epochs(
            phot,
            z=bb_data["z"],
            d_l=bb_data["d_l"],
            epoch_tol=epoch_tol,
            require_uv_optical=not include_no_uv,
            bounds=([0, 0], [np.inf, t4_max]),
            # the starting guess must lie inside the bounds
            p0=(1.0, min(1.0, 0.5 * t4_max)),
        )
        return phot, res
    except Exception as exc:
        logger.error(f"Blackbody fit failed: {exc}", exc_info=True)
        return None, None


def _bb_results_csv(res, phot, meta, settings):
    """
    The blackbody fit results as CSV bytes, one row per epoch, with the fit
    settings repeated in every row so the file stands on its own.
    """
    out = res[["date", "date_min", "date_max", "T", "R", "L", "n_points", "filters"]].copy()
    out.insert(1, "days_since_discovery", res["date"] - _bb_reference_mjd(phot, meta))
    out = out.rename(columns={
        "date": "mjd",
        "date_min": "mjd_min",
        "date_max": "mjd_max",
        "T": "T_K",
        "R": "R_cm",
        "L": "L_erg_per_s",
    })
    for key, val in settings.items():
        out[key] = val
    return out.to_csv(index=False).encode("utf-8")


def _bb_reference_mjd(phot, meta):
    """Same phase zero-point as plot_sed: discovery date, else the first point."""
    disc_date = meta.get_discovery_date()
    if disc_date is None:
        return phot.converted_date.astype(float).min()
    return disc_date.mjd


def plot_blackbody(bb, plot, meta):
    """
    Plot each epoch's rest-frame L_lambda with its best-fit blackbody.
    Points and curve for an epoch share a colour and a legend entry.
    """
    from otter.io.blackbody import blackbody_lambda

    try:
        plot.figure.data = []
        plot.update()
        fig = plot.figure

        phot, res, z, d_l = bb["phot"], bb["res"], bb["z"], bb["d_l"]
        t0 = _bb_reference_mjd(phot, meta)
        lum_factor = 4 * np.pi * d_l**2 * (1 + z)

        cmap = mpl.colormaps["jet"]
        colors = cmap(np.linspace(*JET_RANGE, max(len(res), 2)))

        for i, (_, row) in enumerate(res.iterrows()):
            color = mpl.colors.to_hex(colors[i])
            phase = row["date"] - t0
            group = f"epoch{i}"
            name = f"{phase:.0f} d, T = {row['T']:.0f} K"

            ep = phot[
                (phot.converted_date >= row["date_min"])
                & (phot.converted_date <= row["date_max"])
            ]
            wave_rest = ep.converted_wave.astype(float).values / (1 + z)  # A
            L_lam = ep.converted_flux.astype(float).values * lum_factor

            fig.add_scatter(
                x=wave_rest / 10,  # nm, like the rest of the site
                y=L_lam,
                mode="markers",
                marker=dict(
                    color=color,
                    symbol=ep.apply(_derive_marker, axis=1),
                    size=9,
                ),
                name=name,
                legendgroup=group,
                customdata=ep.filter_name,
                hovertemplate="%{customdata}<br>%{x:.0f} nm<br>%{y:.3g}<extra></extra>",
            )

            grid = np.geomspace(wave_rest.min() * 0.7, wave_rest.max() * 1.3, 200)
            fig.add_scatter(
                x=grid / 10,
                y=blackbody_lambda(grid, *row["popt"]),
                mode="lines",
                line=dict(color=color),
                name=name,
                legendgroup=group,
                showlegend=False,
                hoverinfo="skip",
            )

        exp_form = "power"
        fig.update_layout(
            dict(
                xaxis=dict(
                    title="Rest Wavelength [nm]", type="log", exponentformat=exp_form
                ),
                yaxis=dict(
                    title="L<sub>λ</sub> [erg s<sup>-1</sup> Å<sup>-1</sup>]",
                    type="log",
                    exponentformat=exp_form,
                ),
                legend_title_text="Time Since Discovery",
            ),
            # fill the plot's container
            autosize=True,
        )

        plot.figure = fig
        plot.update()
        logger.info("Successfully updated the blackbody plot!")
    except Exception as e:
        logger.error(f"Error in plot_blackbody: {e}", exc_info=True)


def plot_blackbody_evolution(bb, plot, meta):
    """Plot L, T and R from the blackbody fits against time since discovery."""
    from plotly.subplots import make_subplots

    try:
        phot, res = bb["phot"], bb["res"]
        phase = res["date"] - _bb_reference_mjd(phot, meta)

        fig = make_subplots(rows=3, cols=1, shared_xaxes=True, vertical_spacing=0.04)
        panels = [
            ("L", "L<sub>bol</sub> [erg s<sup>-1</sup>]", "log"),
            ("T", "T [K]", "linear"),
            ("R", "R [cm]", "log"),
        ]
        for i, (col, label, scale) in enumerate(panels, start=1):
            fig.add_scatter(
                x=phase,
                y=res[col],
                mode="markers",
                marker=dict(size=8),
                customdata=res["filters"],
                hovertemplate="%{x:.0f} d<br>%{y:.3g}<br>%{customdata}<extra></extra>",
                showlegend=False,
                row=i,
                col=1,
            )
            fig.update_yaxes(
                title_text=label, type=scale, exponentformat="power", row=i, col=1
            )
        fig.update_xaxes(title_text="Time Since Discovery [days]", row=3, col=1)
        # fill the plot's container
        fig.update_layout(autosize=True)

        plot.figure = fig
        plot.update()
    except Exception as e:
        logger.error(f"Error in plot_blackbody_evolution: {e}", exc_info=True)


async def _add_aladin_viewer(dataset, aladin_container, fov_deg):
    try:
        await asyncio.sleep(10.0)  # Give Plotly time to render first

        with aladin_container:
            aladin_html = f"""
            <div id="aladin-lite-div" style="width:320px;height:320px;"></div>
            """

            # First set the HTML content (without script)
            aladin_container.content = aladin_html

            # Then load aladin.js asynchronously and initialize the viewer.
            # If the CDS servers are down, the viewer just never shows up.
            ui.run_javascript(f"""
            (function () {{
                const init = () => A.init.then( () => {{
                    aladin = A.aladin('#aladin-lite-div', {{
                        survey: 'https://alasky.cds.unistra.fr/DSS/DSSColor/',
                        fov:{fov_deg},
                        target: "{dataset.get_skycoord().to_string('hmsdms', sep=':')}"
                    }});
                }});
                if (window.A) {{ init(); return; }}
                const fail = () => {{
                    const d = document.getElementById('aladin-lite-div');
                    if (d) d.remove();
                    console.warn('Aladin Lite failed to load');
                }};
                const s = document.createElement('script');
                s.src = 'https://aladin.cds.unistra.fr/AladinLite/api/v3/latest/aladin.js';
                s.async = true;
                const t = setTimeout(fail, 15000);
                s.onload = () => {{ clearTimeout(t); init(); }};
                s.onerror = () => {{ clearTimeout(t); fail(); }};
                document.head.appendChild(s);
            }})();
            """)

            logger.info("Aladin viewer added")
    except Exception as e:
        logger.warning(f"Failed to add the Aladin viewer: {e}")

@ui.page(os.path.join(WEB_BASE_URL, 'transient', '{transient_default_name}'))
async def transient_subpage(transient_default_name:str):

    logger.info("Loading metadata...")
    # query_private merges in json files from the configured local datadir. It
    # is off unless OTTER_PRIVATE_DATADIR is set, because it reads the
    # filesystem and merges Transients, which is dev-only behavior.
    dataset = (
        await run.io_bound(
            db.query,
            names=transient_default_name,
            query_private=PRIVATE_DATADIR is not None,
        )
    )[0]
    json_data = json.dumps(dict(dataset), indent=4)

    obs_types = {
        'radio':'mJy',
        'uvoir':'mag(AB)',
        'xray':'uJy'
    }
    label_map = {
        'radio' : 'Radio',
        'xray' : 'X-Ray',
        'uvoir' : 'UV/Optical/IR'
    }

    fov_arcmin = 1.5
    fov_deg = fov_arcmin / 60

    # plots fill the width of their tab; the height is fixed so the page
    # doesn't jump around when switching tabs
    plot_classes = "w-full h-[550px]"
    # narrow column of controls to the right of each plot
    controls_classes = "w-full lg:w-[22rem] shrink-0 gap-3"

    logger.info("Adding metadata and aladin viewer...")
    # Aladin's fullscreen mode is position:fixed with no z-index, so the page
    # header (z-index 2000) and later cards and tabs were drawn over it
    ui.add_css(".aladin-fullscreen { z-index: 3000 !important; }")
    with frame():

        with ui.grid().classes("w-full grid-cols-1 lg:grid-cols-12 gap-6"):
            with ui.column().classes("w-full lg:col-span-8"):
                ui.label(f'{transient_default_name}').classes("text-h3")
                # the photometry download button is added once photometry loads
                with ui.row() as phot_download_row:
                    ui.button(
                        "Download Full Dataset (JSON)",
                        on_click=lambda: ui.download(
                            bytes(json_data, encoding="utf-8"),
                            f"{transient_default_name}.json"
                        )
                    )
                    ui.button(
                        "Model with Redback",
                        icon="auto_graph",
                        on_click=lambda: ui.navigate.to(
                            os.path.join(WEB_BASE_URL, "redback_interactive")
                            + "?" + urlencode({"transient": transient_default_name})
                        ),
                    ).props("outline").tooltip("Plot and fit Redback models to this transient's photometry")

                ui.label('Properties').classes("text-h5")
                table = generate_property_table(dataset)

            with ui.column().classes("w-full lg:col-span-4 items-center"):
                aladin_parent = ui.html(sanitize=False)

                asyncio.create_task(_add_aladin_viewer(
                    dataset,
                    aladin_parent,
                    fov_deg
                ))

                generate_host_card(dataset)

        with ui.tabs().classes("w-full").props("align=left") as tabs:
            lc_tab = ui.tab("Light Curve")
            sed_tab = ui.tab("SED")
            bb_tab = ui.tab("Blackbody Fits")
            spec_tab = ui.tab("Spectra")

        # keep_alive=False remounts a panel each time it is shown, so plotly
        # sizes its plot to the visible panel instead of a hidden one
        with ui.tab_panels(tabs, value=lc_tab, keep_alive=False).classes("w-full"):
            panels = {}
            for tab, what in [
                (lc_tab, "photometry"),
                (sed_tab, "photometry"),
                (bb_tab, "photometry"),
                (spec_tab, "spectra"),
            ]:
                with ui.tab_panel(tab) as panels[tab]:
                    with ui.row().classes("items-center"):
                        ui.spinner(size="lg")
                        ui.label(f"Loading {what}...")

    # send the page to the browser, then do the slow work in background threads
    try:
        await context.client.connected(timeout=30)
    except TimeoutError:
        return

    background_tasks.create(_fill_ebv(table, dataset.get_skycoord()))

    start = time.time()
    logger.info("Loading photometry...")
    with suppress_logger(logger):
        allphot, phot_types = await run.io_bound(
            _load_phot, dataset, obs_types, label_map
        )
    logger.info(f"Loading the photometry took {time.time()-start}s")

    start = time.time()
    logger.info("Loading spectra...")
    with suppress_logger(logger):
        spec = await run.io_bound(_load_spec, dataset)
    logger.info(f"Loading the spectra took {time.time()-start}s")

    hasphot = len(phot_types) > 0

    if allphot is not None:
        allphot_str = io.BytesIO()
        allphot.to_csv(allphot_str, index=False, encoding="utf-8")

    if hasphot:
        with phot_download_row:
            ui.button(
                "Download Cleaned Photometry (CSV)",
                on_click=lambda: ui.download(
                    allphot_str.getvalue(),
                    f"{transient_default_name}-cleaned-photometry.csv"
                )
            )

    for tab in (lc_tab, sed_tab, bb_tab):
        panels[tab].clear()

    if not hasphot:
        for tab in (lc_tab, sed_tab, bb_tab):
            with panels[tab]:
                ui.label("No photometry available for this transient.")
        bb_tab.set_visibility(False)

    if hasphot:
        ambiguous_host_subtraction = "corr_host" not in allphot or np.any(
            pd.isna(allphot.corr_host) * (allphot.obs_type != "xray")
        )

        if ambiguous_host_subtraction:
            ui.notification(
                "WARNING! It is unclear whether some of this photometry is host subtracted! (Open circles)",
                type = "warning",
                close_button = True,
                timeout = None
            )

        # Light curves
        with panels[lc_tab]:
            with ui.row().classes("w-full no-wrap gap-6 max-lg:flex-wrap"):
                plot_lc = ui.plotly(go.Figure()).classes(plot_classes)

                plot_options = list(phot_types.keys())

                # "All" puts every regime on one flux density axis
                if len(plot_options) > 1:
                    all_lc = allphot.copy()
                    all_lc["converted_flux"] = all_lc.converted_flux.astype(float) * 1e3 # Jy -> mJy
                    all_lc["converted_flux_err"] = all_lc.converted_flux_err.astype(float) * 1e3
                    all_lc["converted_date"] = Time(
                        all_lc.converted_date.astype(float).tolist(), format="mjd"
                    ).iso
                    phot_types[ALL_LABEL] = all_lc
                    plot_options.append(ALL_LABEL)

                def redraw_lc():
                    n_dropped = plot_lightcurve(
                        phot_types[plot_toggle.value],
                        plot_toggle.value,
                        plot_lc,
                        dataset,
                        show_limits=bool(show_limits.value),
                        offset_step=float(lc_offset.value or 0.0),
                        log_x=bool(lc_log_x.value),
                    )
                    lc_status.set_text(
                        f"{n_dropped} point(s) at or before the discovery date are not shown on the log axis."
                        if n_dropped else ""
                    )

                with ui.column().classes(controls_classes):
                    plot_toggle = ui.toggle(
                        plot_options,
                        value=plot_options[0],
                        on_change=lambda e : redraw_lc()
                    ).classes("flex-wrap")

                    if len(plot_options) == 1:
                        plot_toggle.disable() # we don't want to show it

                    show_limits = ui.checkbox(
                        "Show Upperlimits?",
                        value = True,
                        on_change = lambda e : redraw_lc()
                    )

                    lc_offset = ui.number(
                        label="Offset between bands",
                        value=0.0,
                        step=0.5,
                        on_change=lambda e : redraw_lc()
                    ).classes("w-full")
                    with lc_offset.add_slot("prepend"):
                        with ui.icon("help"):
                            ui.tooltip("Shifts each band by this much more than the one before it: in magnitudes, or in dex (factors of 10) on a flux axis.")

                    lc_log_x = ui.checkbox(
                        "Log time axis (days since discovery)",
                        value=False,
                        on_change=lambda e : redraw_lc()
                    )

                    lc_status = ui.label("").classes("text-sm")

                    with ui.row():
                        ui.button(
                            "Clear All",
                            on_click = lambda : plot_lightcurve(
                                [], # pass an empty phot dataframe
                                plot_toggle.value,
                                plot_lc,
                                dataset,
                                show_limits=bool(show_limits.value),
                                offset_step=float(lc_offset.value or 0.0),
                                log_x=bool(lc_log_x.value),
                            )
                        )

                        ui.button(
                            "Plot All",
                            on_click = lambda : redraw_lc()
                        )

                    ui.restructured_text('''
                        **Markers:**

                        - *Solid circle*: host subtracted.
                        - *Solid square*: not host subtracted (preferred, so you can host subtract as you like).
                        - *Open circle*: unclear whether host subtracted; use caution.
                        - *Downward triangle*: upper limit.
                    ''').classes("text-sm")

                redraw_lc()

            all_phot_refs = []
            for ref in allphot.reference:
                if isinstance(ref, list):
                    all_phot_refs += ref
                else:
                    all_phot_refs.append(ref)

            uq_bibs = np.unique(all_phot_refs)
            with ui.expansion(f"Photometry Sources ({len(uq_bibs)})").classes("w-full"):
                with ui.list().props('dense'):
                    for bibcode in uq_bibs:
                        with ui.item():
                            ui.link(bibcode, f"{ADS_BASE_URL}{bibcode}")

        # SED
        with panels[sed_tab]:
            with ui.row().classes("w-full no-wrap gap-6 max-lg:flex-wrap"):
                sed_plot = ui.plotly(go.Figure()).classes(plot_classes)

                # settings live on this page, so one visitor's choices
                # don't change anyone else's plot
                def redraw_sed():
                    plot_sed(
                        allphot,
                        sed_plot,
                        dataset,
                        dt=dt_input.value,
                        start_time=mintime_input.value,
                        end_time=maxtime_input.value,
                        xaxis=xaxis_select.value,
                    )

                with ui.column().classes(controls_classes):
                    dt_input = ui.number(
                        label="dt = ",
                        value=DELTA_T,
                        on_change=lambda e : redraw_sed()
                    ).classes("w-full")
                    with dt_input.add_slot("prepend"):
                        with ui.icon("help"):
                            ui.tooltip("The delta time to split the data by. This is the time range used when grouping the SED data.")

                    mintime_input =  ui.number(
                        label="Min. Time = ",
                        value=MIN_T,
                        on_change=lambda e : redraw_sed()
                    ).classes("w-full")
                    with mintime_input.add_slot("prepend"):
                        with ui.icon("help"):
                            ui.tooltip("The minimum time to consider when grouping the dataset.")

                    maxtime_input = ui.number(
                        label="Max. Time = ",
                        value=MAX_T,
                        on_change=lambda e : redraw_sed()
                    ).classes("w-full")
                    with maxtime_input.add_slot("prepend"):
                        with ui.icon("help"):
                            ui.tooltip("The maximum time to consider when grouping the dataset.")

                    xaxis_select = ui.select(
                        ["Observed Frequency [GHz]", "Observed Wavelength [nm]"],
                        value = XAXIS,
                        label='x-axis',
                        on_change=lambda e : redraw_sed()
                    ).classes("w-full")

                redraw_sed()

        # Blackbody fits, only for transients with UV/optical photometry
        if label_map["uvoir"] not in phot_types:
            bb_tab.set_visibility(False)
        else:
            with panels[bb_tab]:
                bb_state = {"data": None, "loaded": False, "csv": b"", "opened": False}

                ui.label(
                    "Fit a single-temperature blackbody to each epoch of UV/optical "
                    + "photometry to estimate how the temperature, radius and "
                    + "luminosity change over time."
                )

                with ui.row().classes("items-end"):
                    bb_epoch_tol = ui.number(
                        label="Epoch window [days]",
                        value=BB_DEFAULT_EPOCH_TOL,
                        min=0.1,
                        step=0.5,
                    )
                    with bb_epoch_tol.add_slot("prepend"):
                        with ui.icon("help"):
                            ui.tooltip("Points closer together in time than this are grouped into one epoch and fit together.")

                    bb_t_max = ui.number(
                        label="Max. temperature [K]",
                        value=BB_DEFAULT_T_MAX,
                        min=2000,
                        step=10000,
                    )
                    with bb_t_max.add_slot("prepend"):
                        with ui.icon("help"):
                            ui.tooltip("Upper bound on the fitted temperature. Fits that hit this bound are not well constrained.")

                    bb_include_no_uv = ui.checkbox(
                        "Include epochs without UV data", value=False
                    )

                    bb_host_ext = ui.checkbox(
                        "Correct for host extinction", value=False
                    )
                    bb_host_ebv = ui.number(
                        label="Host E(B-V) [mag]", value=0.0, min=0, step=0.01
                    )
                    with bb_host_ebv.add_slot("prepend"):
                        with ui.icon("help"):
                            ui.tooltip("Colour excess from dust in the host galaxy, applied at the host's redshift with the G23 dust law.")
                    bb_host_rv = ui.number(
                        label="Host R_V", value=3.1, min=0.5, step=0.1
                    )
                    bb_host_ebv.bind_visibility_from(bb_host_ext, "value")
                    bb_host_rv.bind_visibility_from(bb_host_ext, "value")

                bb_status = ui.label("")

                with ui.column().classes("w-full") as bb_plots:
                    with ui.row().classes("w-full no-wrap gap-6 max-lg:flex-wrap"):
                        with ui.column().classes("w-full lg:w-1/2"):
                            ui.label("Blackbody SED Fits").classes("text-h6")
                            bb_plot = ui.plotly(go.Figure()).classes(plot_classes)
                        with ui.column().classes("w-full lg:w-1/2"):
                            ui.label("Luminosity, Temperature and Radius").classes("text-h6")
                            bb_evo_plot = ui.plotly(go.Figure()).classes("w-full h-[800px]")
                    ui.button(
                        "Download Blackbody Fits (CSV)",
                        on_click=lambda: ui.download(
                            bb_state["csv"],
                            f"{transient_default_name}-blackbody-fits.csv",
                        ),
                    )
                    ui.restructured_text('''
                        Single-temperature blackbody fits to each epoch
                        (corrected for Milky Way dust, and for host dust
                        if selected), shown in the rest frame using the default
                        redshift and Planck18.
                        Points with open markers may not be host
                        subtracted. Click a legend entry to show or hide
                        an epoch.
                    ''')
                bb_plots.set_visibility(False)

                async def _refresh_bb(*_):
                    epoch_tol = bb_epoch_tol.value
                    t_max = bb_t_max.value
                    if not epoch_tol or epoch_tol <= 0:
                        bb_status.set_text("The epoch window must be a positive number of days.")
                        bb_plots.set_visibility(False)
                        return
                    if not t_max or t_max < 2000:
                        bb_status.set_text("The maximum temperature must be at least 2000 K.")
                        bb_plots.set_visibility(False)
                        return

                    # load the photometry the first time only
                    if not bb_state["loaded"]:
                        bb_status.set_text("Loading photometry for the blackbody fits...")
                        with suppress_logger(logger):
                            bb_state["data"] = await run.io_bound(_load_bb_phot, dataset)
                        bb_state["loaded"] = True

                    if bb_state["data"] is None:
                        bb_status.set_text("No blackbody fit available: fits need a redshift and UV/optical detections.")
                        bb_plots.set_visibility(False)
                        return

                    host_ebv, host_rv = 0.0, 3.1
                    if bb_host_ext.value:
                        host_ebv = bb_host_ebv.value
                        host_rv = bb_host_rv.value
                        if host_ebv is None or host_ebv < 0:
                            bb_status.set_text("The host E(B-V) must be zero or positive.")
                            bb_plots.set_visibility(False)
                            return
                        if not host_rv or host_rv <= 0:
                            bb_status.set_text("The host R_V must be a positive number.")
                            bb_plots.set_visibility(False)
                            return

                    bb_status.set_text("Fitting...")
                    fit_phot, res = await run.io_bound(
                        _fit_bb,
                        bb_state["data"],
                        float(epoch_tol),
                        float(t_max),
                        bool(bb_include_no_uv.value),
                        float(host_ebv),
                        float(host_rv),
                    )

                    if res is None or len(res) == 0:
                        msg = "No epochs could be fit with these settings."
                        if not bb_include_no_uv.value:
                            msg += " Try a larger epoch window, or include epochs without UV data."
                        bb_status.set_text(msg)
                        bb_plots.set_visibility(False)
                        return

                    n_at_max = int(np.sum(np.isclose(res["T"], float(t_max), rtol=1e-3)))
                    msg = f"Fit {len(res)} epoch(s)."
                    if n_at_max:
                        msg += f" {n_at_max} reached the maximum temperature and are not well constrained."
                    n_skipped = fit_phot.attrs.get("n_host_ext_skipped", 0)
                    if n_skipped:
                        msg += f" {n_skipped} point(s) were outside the dust law's range and not host-corrected."
                    bb_status.set_text(msg)

                    bb_state["csv"] = _bb_results_csv(
                        res, fit_phot, dataset,
                        {
                            "epoch_window_days": float(epoch_tol),
                            "max_T_K": float(t_max),
                            "include_epochs_without_uv": bool(bb_include_no_uv.value),
                            "host_ebv": float(host_ebv),
                            "host_rv": float(host_rv) if host_ebv else None,
                            "redshift": bb_state["data"]["z"],
                            "cosmology": "Planck18",
                        },
                    )

                    bb = {**bb_state["data"], "phot": fit_phot, "res": res}
                    plot_blackbody(bb, bb_plot, dataset)
                    plot_blackbody_evolution(bb, bb_evo_plot, dataset)
                    bb_plots.set_visibility(True)

                bb_include_no_uv.on_value_change(_refresh_bb)
                bb_host_ext.on_value_change(_refresh_bb)
                # refit when the user finishes typing, not on every keystroke
                for box in (bb_epoch_tol, bb_t_max, bb_host_ebv, bb_host_rv):
                    box.on("blur", _refresh_bb)
                    box.on("keydown.enter", _refresh_bb)

                # the fit is slow, so only run it once someone opens the tab
                async def _open_bb(*_):
                    if bb_state["opened"] or tabs.value not in (bb_tab, bb_tab._props["name"]):
                        return
                    bb_state["opened"] = True
                    await _refresh_bb()

                tabs.on_value_change(_open_bb)
                await _open_bb()

    hasspec = spec is not None and len(spec) > 0

    panels[spec_tab].clear()
    with panels[spec_tab]:
        if not hasspec:
            ui.label("No spectra available for this transient.")
            spec_tab.props("disable")

        else:
            n_spec = len(spec)
            spec_tab._props["label"] = f"Spectra ({n_spec})"
            spec_tab.update()

            with ui.row().classes("w-full no-wrap gap-6 max-lg:flex-wrap"):
                spec_plot = ui.plotly(go.Figure()).classes(plot_classes)

                def redraw():
                    plot_spectra_panel(
                        spec,
                        spec_plot,
                        normalize=bool(normalize_toggle.value),
                        offset_step=float(offset_input.value or 0.0),
                        show_err=bool(err_toggle.value),
                    )

                with ui.column().classes(controls_classes):
                    normalize_toggle = ui.checkbox(
                        "Normalize each spectrum",
                        value=True,
                        on_change=lambda e: redraw(),
                    )

                    offset_input = ui.number(
                        label="Offset between spectra",
                        value=0.0,
                        step=0.5,
                        on_change=lambda e: redraw(),
                    ).classes("w-full")

                    err_toggle = ui.checkbox(
                        "Show uncertainties",
                        value=False,
                        on_change=lambda e: redraw(),
                    )

                    ui.restructured_text(
                        """
*Normalization* divides each spectrum by its own median, which is on by default
because absolutely calibrated and continuum normalized spectra differ by orders
of magnitude and cannot otherwise be shown together. Turn it off to see the
stored flux values. Use *offset* to stack the spectra vertically.
"""
                    ).classes("text-sm")

                    # download the cleaned spectra, matching the photometry button. The
                    # arrays are expanded to one row per datapoint so the csv is usable.
                    def download_spectra():
                        frames = []
                        for i, (_, row) in enumerate(spec.iterrows()):
                            frame_i = pd.DataFrame(
                                {
                                    "spectrum_index": i,
                                    "wavelength": np.asarray(row["wavelength"]),
                                    "flux": np.asarray(row["flux"]),
                                }
                            )
                            fluxerr = row.get("fluxerr")
                            if fluxerr is not None and not np.isscalar(fluxerr):
                                err = np.asarray(fluxerr)
                                if len(err) == len(frame_i):
                                    frame_i["fluxerr"] = err

                            for key in [
                                "converted_wave_unit",
                                "flux_units",
                                "converted_date",
                                "phase",
                                "rest_frame",
                                "telescope",
                                "instrument",
                            ]:
                                if key in row:
                                    frame_i[key] = row[key]

                            frames.append(frame_i)

                        buf = io.BytesIO()
                        pd.concat(frames, ignore_index=True).to_csv(
                            buf, index=False, encoding="utf-8"
                        )
                        ui.download(
                            buf.getvalue(),
                            f"{transient_default_name}-cleaned-spectra.csv",
                        )

                    ui.button(
                        "Download Cleaned Spectra (CSV)",
                        on_click=download_spectra,
                    )

                redraw()

            # spectra sources, mirroring the photometry sources list
            all_spec_refs = []
            for ref in spec.reference:
                if isinstance(ref, list):
                    all_spec_refs += ref
                else:
                    all_spec_refs.append(ref)

            real_bibs = [
                r for r in np.unique(all_spec_refs)
                if r not in ALLOWED_NON_BIBS and r != "private"
            ]

            if len(real_bibs) > 0:
                with ui.expansion(f"Spectra Sources ({len(real_bibs)})").classes("w-full"):
                    with ui.list().props("dense"):
                        for bibcode in real_bibs:
                            with ui.item():
                                ui.link(bibcode, f"{ADS_BASE_URL}{bibcode}")

    logger.info("Successfully load the page!")
