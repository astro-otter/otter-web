from typing import Optional
import os
import json
import logging
from copy import deepcopy

import numpy as np

from ..config import vetting_password, WEB_BASE_URL
from ..theme import frame
from .upload import db as vetting_db  # Otter connection as the vetting user
from .transient_pages import plot_lightcurve, _load_phot, ADS_BASE_URL, suppress_logger
from .paper_request_pages import paper_requests_admin
from .vetting_util import (
    summarize, parse_submitter, is_approved, references, find_match,
    approve_dataset, photometry_rows, APPROVED_TAG,
)

from otter import Transient

from fastapi import Request
from fastapi.responses import RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from plotly import graph_objects as go
from nicegui import app, ui, run, context

log = logging.getLogger("otter-log")

passwords = {"vetting-user": vetting_password}

OBS_TYPES = {'radio': 'mJy', 'uvoir': 'mag(AB)', 'xray': 'uJy'}
LABEL_MAP = {'radio': 'Radio', 'xray': 'X-Ray', 'uvoir': 'UV/Optical/IR'}

class AuthMiddleware(BaseHTTPMiddleware):
    """This middleware restricts access to all NiceGUI pages.

    It redirects the user to the login page if they are not authenticated.
    """

    async def dispatch(self, request: Request, call_next):
        if not app.storage.user.get('authenticated', False):
            if 'vetting' in request.url.path:
                app.storage.user['referrer_path'] = request.url.path  # remember where the user wanted to go
                return RedirectResponse(os.path.join(WEB_BASE_URL, 'login'))
        return await call_next(request)


app.add_middleware(AuthMiddleware)

# ---------------------------------------------------------------------------
# database access (all blocking, call through run.io_bound)
# ---------------------------------------------------------------------------

_PENDING = 'NOT REGEX_TEST(t.schema_version.comment, "\\\\|\\\\s*approved\\\\s*$", true)'

def _aql(query, **bind):
    return list(vetting_db.AQLQuery(query, bindVars=bind, rawResults=True, batchSize=1000))

def _load_rows():
    docs = _aql("""
        FOR t IN vetting
        SORT t.name.default_name, t._key
        RETURN {
            _key: t._key, name: t.name, schema_version: t.schema_version,
            reference_alias: t.reference_alias,
            photometry: (FOR p IN t.photometry || []
                         RETURN {raw: p.raw, obs_type: p.obs_type, reference: p.reference})
        }
    """)
    return [summarize(d) for d in docs]

def _pending_keys():
    return _aql(f"""
        FOR t IN vetting FILTER {_PENDING}
        SORT t.name.default_name, t._key RETURN t._key
    """)

def _fetch(key):
    res = _aql("FOR t IN vetting FILTER t._key == @key RETURN t", key=key)
    return res[0] if res else None

def _save(key, data):
    data = {k: v for k, v in data.items() if k not in ("_id", "_key", "_rev")}
    _aql("REPLACE @key WITH @doc IN vetting", key=key, doc=data)

def _mark_approved(key):
    _aql("""
        FOR t IN vetting FILTER t._key == @key
        UPDATE t WITH {schema_version: {comment: CONCAT(t.schema_version.comment, @tag)}}
        IN vetting
    """, key=key, tag=APPROVED_TAG)

def _approve(key):
    doc = _fetch(key)
    if doc is None:
        raise ValueError("dataset no longer exists")
    if is_approved(doc["schema_version"]["comment"]):
        raise ValueError("already approved")
    outcome = approve_dataset(doc, vetting_db)
    # only tag it once the data actually made it into the transients collection
    _mark_approved(key)
    return outcome

def _reject(key):
    _aql("REMOVE @key IN vetting", key=key)
    log.info(f"Rejected dataset {key}!")

def _ledger_entry(key):
    """otterbot's notes on the paper this document came from, if we can read them"""
    try:
        res = _aql(
            "FOR l IN otterbot_ledger FILTER @key IN (l.vetting_keys || []) RETURN l",
            key=key
        )
        return res[0] if res else None
    except Exception as e:
        log.debug(f"Could not read the otterbot ledger: {e}")
        return None

def _match_and_phot(doc):
    """The existing OTTER object at these coordinates and its photometry"""
    res = find_match(doc, vetting_db)
    if len(res) != 1:
        return res, None
    try:
        _, phot = _load_phot(res[0], OBS_TYPES, LABEL_MAP)
    except Exception as e:
        log.warning(f"Could not load the matched OTTER photometry: {e}")
        phot = None
    return res, phot

def _vetting_url(key=""):
    return os.path.join(WEB_BASE_URL, "vetting", key)

def _ads_link(ref):
    # bibcodes are 19 characters starting with the year
    if len(ref) == 19 and ref[:4].isdigit():
        ui.link(ref, ADS_BASE_URL + ref, new_tab=True)
    else:
        ui.label(ref)

async def _confirm(title, names):
    with ui.dialog() as dialog, ui.card():
        ui.label(title).classes("text-h6")
        shown = ", ".join(names[:30]) + (f" ... (+{len(names) - 30} more)" if len(names) > 30 else "")
        ui.label(shown).classes("text-body2")
        with ui.row():
            ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("flat")
            ui.button("Yes", on_click=lambda: dialog.submit(True))
    ok = await dialog
    dialog.delete()
    return bool(ok)

# ---------------------------------------------------------------------------
# list page
# ---------------------------------------------------------------------------

@ui.page(os.path.join(WEB_BASE_URL, 'vetting'))
async def vetting() -> None:
    def logout() -> None:
        app.storage.user.clear()
        ui.navigate.to(WEB_BASE_URL)

    columns = [
        {"name": "name", "label": "Transient", "field": "name", "sortable": True, "align": "left"},
        {"name": "source", "label": "Source", "field": "source", "sortable": True, "align": "left"},
        {"name": "submitter", "label": "Uploader / Paper", "field": "submitter", "sortable": True, "align": "left"},
        {"name": "n_points", "label": "# Points", "field": "n_points", "sortable": True},
        {"name": "obs_types", "label": "Obs. Types", "field": "obs_types", "align": "left"},
        {"name": "in_otter", "label": "Already in OTTER?", "field": "in_otter", "sortable": True},
        {"name": "status", "label": "Status", "field": "status", "sortable": True, "align": "left"},
    ]
    all_rows = []

    with frame():
        paper_requests_admin(app.storage.user.get("username"))
        ui.separator()
        ui.label("Datasets to be Vetted").classes("text-h5")
        ui.markdown(
            "Click a name to review it (light curve, photometry table, JSON). "
            "Tick rows to approve or reject several at once — e.g. pick a paper to "
            "select everything otterbot extracted from it."
        )

        with ui.row().classes("items-center w-full"):
            search = ui.input("Search name / bibcode / uploader").props("clearable").classes("w-72")
            source = ui.select(["all", "web", "otterbot", "unknown"], value="all", label="Source").classes("w-32")
            paper = ui.select([], label="Paper", with_input=True, clearable=True).classes("w-64")
            show_approved = ui.switch("Show approved", value=False)
            ui.button(icon="refresh", on_click=lambda: reload()).props("flat round")

        with ui.row().classes("items-center"):
            select_all = ui.button("Select all matching", on_click=lambda: select_matching()).props("outline")
            ui.button("Clear selection", on_click=lambda: set_selection([])).props("flat")
            approve_btn = ui.button("Approve selected", color="green", on_click=lambda: bulk("approve"))
            reject_btn = ui.button("Reject selected", color="red", on_click=lambda: bulk("reject"))
            selected_label = ui.label("")

        progress = ui.label("").classes("text-body2")

        table = (
            ui.table(columns=columns, rows=[], row_key="_key", selection="multiple",
                     pagination={"rowsPerPage": 25, "sortBy": "name"})
            .props("flat")
            .classes("w-full")
        )
        table.add_slot('body-cell-name', r'''
            <q-td :props="props"><a :href="props.row.url" class="text-primary">{{ props.value }}</a></q-td>
        ''')
        table.add_slot('body-cell-submitter', r'''
            <q-td :props="props">
              <a v-if="props.row.ads_url" :href="props.row.ads_url" target="_blank" class="text-primary">{{ props.value }}</a>
              <span v-else>{{ props.value }}</span>
            </q-td>
        ''')
        table.add_slot('body-cell-status', r'''
            <q-td :props="props">
              <q-badge :color="props.value == 'approved' ? 'green' : 'orange'">{{ props.value }}</q-badge>
            </q-td>
        ''')

        with ui.column().classes('bottom items-center'):
            ui.button(on_click=logout, icon='logout').props('outline round')

    def matching_rows():
        q = (search.value or "").lower().strip()
        out = []
        for r in all_rows:
            if r["approved"] and not show_approved.value:
                continue
            if source.value != "all" and r["source"] != source.value:
                continue
            if paper.value and paper.value != r["bibcode"] and paper.value not in r["refs"]:
                continue
            if q and q not in f"{r['name']} {r['submitter']} {r['refs']}".lower():
                continue
            out.append(r)
        return out

    def set_selection(rows):
        table.selected = rows
        table.update()
        update_selection_label()

    def update_selection_label(*_):
        n = len(table.selected)
        selected_label.text = f"{n} selected" if n else ""
        approve_btn.set_enabled(n > 0)
        reject_btn.set_enabled(n > 0)

    def apply_filters(*_):
        table.rows = matching_rows()
        visible = {r["_key"] for r in table.rows}
        table.selected = [r for r in table.selected if r["_key"] in visible]
        table.update()
        select_all.text = f"Select all {len(table.rows)} matching"
        update_selection_label()

    def select_matching():
        set_selection(list(table.rows))

    async def reload():
        progress.text = "Loading..."
        rows = await run.io_bound(_load_rows)
        for r in rows:
            r["url"] = _vetting_url(r["_key"])
            r["ads_url"] = ADS_BASE_URL + r["bibcode"] if r["bibcode"] else ""
            r["status"] = "approved" if r["approved"] else "pending"
        all_rows[:] = rows
        paper.options = sorted({
            ref for r in rows for ref in r["refs"].split(", ") + [r["bibcode"]]
            if len(ref) == 19 and ref[:4].isdigit()
        })
        paper.update()
        n_pending = sum(not r["approved"] for r in rows)
        progress.text = f"{n_pending} pending, {len(rows) - n_pending} approved"
        apply_filters()

    async def bulk(action):
        rows = list(table.selected)
        if action == "approve":
            skipped = [r for r in rows if r["approved"]]
            rows = [r for r in rows if not r["approved"]]
            if skipped:
                ui.notify(f"Skipping {len(skipped)} already approved", type="info")
        if not rows:
            return
        names = [r["name"] for r in rows]
        verb = "Approve" if action == "approve" else "Permanently delete (reject)"
        if not await _confirm(f"{verb} {len(rows)} dataset(s)?", names):
            return

        approve_btn.disable()
        reject_btn.disable()
        fn = _approve if action == "approve" else _reject
        failures = []
        for i, r in enumerate(rows, 1):
            progress.text = f"{action.capitalize()}: {i}/{len(rows)} ({r['name']})"
            try:
                await run.io_bound(fn, r["_key"])
            except Exception as e:
                log.exception(e)
                failures.append(f"{r['name']} ({r['_key']}): {e}")

        n_ok = len(rows) - len(failures)
        done = {"approve": "Approved", "reject": "Rejected"}[action]
        ui.notify(f"{done} {n_ok}/{len(rows)}",
                  type="positive" if not failures else "warning")
        if failures:
            with ui.dialog() as d, ui.card():
                ui.label(f"{len(failures)} failed").classes("text-h6")
                for f in failures:
                    ui.label(f).classes("text-body2")
                ui.button("Close", on_click=d.close)
            d.open()

        table.selected = []
        await reload()

    table.on_select(update_selection_label)
    for el in (search, source, paper, show_approved):
        el.on_value_change(apply_filters)

    try:
        await context.client.connected(timeout=30)
    except TimeoutError:
        return
    await reload()

# ---------------------------------------------------------------------------
# single dataset page
# ---------------------------------------------------------------------------

def _overlay(plot, phot, show_limits):
    """Draw the photometry already in OTTER underneath the uploaded data, in grey"""
    if phot is None or len(phot) == 0:
        return
    if not show_limits:
        phot = phot[~phot.upperlimit]
    trace = go.Scatter(
        x=phot.converted_date,
        y=phot.converted_flux.astype(float),
        mode="markers",
        name="Already in OTTER",
        marker=dict(
            color="grey", opacity=0.35, size=8,
            symbol=["triangle-down" if u else "circle" for u in phot.upperlimit],
        ),
        customdata=phot[["telescope", "filter_name", "human_readable_refs"]].values,
        hovertemplate="<b>Already in OTTER</b><br>Date: %{x}<br>Flux: %{y}<br>"
                      "Telescope: %{customdata[0]}<br>Filter: %{customdata[1]}<br>"
                      "Source: %{customdata[2]}<extra></extra>",
    )
    fig = plot.figure
    fig.add_trace(trace)
    fig.data = (fig.data[-1],) + fig.data[:-1]  # draw underneath the upload
    plot.update()

def _spectrum_summary(spec, idx):
    """
    Build a one line human readable description of a single spectrum for the
    picker dropdown. Falls back gracefully so we never show "None" to a vetter.
    """
    bits = []

    date = spec.get("date")
    if date is not None:
        date_format = spec.get("date_format", "")
        bits.append(f"{date} ({date_format})" if date_format else f"{date}")

    for key in ["telescope", "instrument"]:
        val = spec.get(key)
        if val:
            bits.append(str(val))

    if len(bits) == 0:
        bits.append(f"spectrum {idx + 1}")

    npoints = len(spec.get("wavelength") or [])
    bits.append(f"{npoints} pts")

    return f"[{idx + 1}] " + " | ".join(bits)


def _unit_warning(spec):
    """
    Return a warning string if the wavelength units of this spectrum were
    guessed rather than read from the file, otherwise None.

    This is the whole point of plotting during vetting: a mislabeled unit is
    almost impossible to catch in raw JSON but obvious on a plot, since the
    features of a UVOIR spectrum sit at well known wavelengths.
    """
    origin = spec.get("wavelength_units_origin")
    units = spec.get("wavelength_units", "?")

    if origin == "inferred":
        regime = spec.get("wavelength_regime")
        regime_str = f" from the stated '{regime}' regime" if regime else ""
        return (
            f"The wavelength units ({units}) were INFERRED{regime_str},"
            + " not read from the file. Please confirm they look right on the"
            + " plot before approving, and correct them in the editor below if"
            + " they do not."
        )

    if origin is None:
        return (
            "This spectrum does not record where its wavelength units"
            + f" ({units}) came from. Please sanity check the plot."
        )

    return None


def plot_spectrum_preview(spectra, plot, idx=0):
    """
    Draw one spectrum from a vetting document into an existing ui.plotly element.

    Deliberately draws a LINE rather than error bars: a spectrum is a dense
    continuum of ~1000 points and error bars would hide exactly the features a
    vetter needs to see.
    """
    try:
        fig = go.Figure()

        if not spectra or idx >= len(spectra):
            plot.figure = fig
            plot.update()
            return

        spec = spectra[idx]

        wave = np.asarray(spec.get("wavelength") or [], dtype=float)
        flux = np.asarray(spec.get("flux") or [], dtype=float)

        if len(wave) == 0 or len(wave) != len(flux):
            logger_msg = (
                f"Spectrum {idx} has {len(wave)} wavelengths and {len(flux)}"
                + " fluxes, refusing to plot it."
            )
            log.warning(logger_msg)
            fig.update_layout(
                title="This spectrum's wavelength and flux arrays do not match!"
            )
            plot.figure = fig
            plot.update()
            return

        fig.add_scatter(
            x=wave,
            y=flux,
            mode="lines",
            name=_spectrum_summary(spec, idx),
            line=dict(width=1),
        )

        wave_units = spec.get("wavelength_units", "unknown")
        flux_units = spec.get("flux_units", "unknown")

        fig.update_layout(
            dict(
                xaxis=dict(title=f"Wavelength [{wave_units}]"),
                yaxis=dict(title=f"Flux [{flux_units}]"),
            ),
            showlegend=False,
            margin=dict(l=60, r=20, t=30, b=50),
        )

        plot.figure = fig
        plot.update()

    except Exception as e:
        log.error(f"Error plotting spectrum {idx}: {e}", exc_info=True)


@ui.page(os.path.join(WEB_BASE_URL, "vetting/{dataset_id}"))
async def vetting_subpage(dataset_id: str):

    doc = await run.io_bound(_fetch, dataset_id)
    pending = await run.io_bound(_pending_keys)

    with frame():
        if doc is None:
            ui.label(f"Dataset {dataset_id} no longer exists (approved and removed, or rejected).")
            ui.link("Back to the vetting list", _vetting_url())
            return

        comment = doc["schema_version"]["comment"]
        sub = parse_submitter(comment)
        approved = is_approved(comment)
        name = doc.get("name", {}).get("default_name", "?")

        # where to go next: the following pending dataset, wrapping around
        others = [k for k in pending if k != dataset_id]
        if dataset_id in pending:
            i = pending.index(dataset_id)
            prev_key = pending[i - 1] if i > 0 else None
            next_key = pending[i + 1] if i + 1 < len(pending) else (others[0] if others else None)
        else:
            prev_key, next_key = None, (others[0] if others else None)

        def go_next():
            ui.navigate.to(_vetting_url(next_key) if next_key else _vetting_url())

        async def approve():
            approve_btn.disable()
            n = ui.notification("Merging into OTTER, this may take a little...", spinner=True, timeout=None)
            try:
                outcome = await run.io_bound(_approve, dataset_id)
            except Exception as e:
                log.exception(e)
                n.dismiss()
                ui.notify(f"Approval failed: {e}", type="negative", multi_line=True, timeout=0, close_button=True)
                approve_btn.enable()
                return
            n.dismiss()
            ui.notify(f"Approved {name}: {outcome}", type="positive")
            go_next()

        async def reject():
            if not await _confirm(f"Permanently delete (reject) {name}?", [dataset_id]):
                return
            await run.io_bound(_reject, dataset_id)
            ui.notify(f"Rejected {name}", type="positive")
            go_next()

        with ui.row().classes("items-center w-full"):
            ui.button(icon="arrow_back", on_click=lambda: ui.navigate.to(_vetting_url())).props("flat round").tooltip("Back to list")
            ui.label(name).classes("text-h4")
            ui.badge("approved" if approved else "pending", color="green" if approved else "orange")
            ui.space()
            ui.label(f"{len(pending)} pending").classes("text-body2")
            ui.button(icon="chevron_left", on_click=lambda: ui.navigate.to(_vetting_url(prev_key))) \
                .props("flat round").tooltip("Previous pending").set_enabled(prev_key is not None)
            ui.button(icon="chevron_right", on_click=go_next).props("flat round") \
                .tooltip("Next pending").set_enabled(next_key is not None)

        with ui.row():
            approve_btn = ui.button("Approve", color="green", on_click=approve)
            if approved:
                approve_btn.disable()
                approve_btn.tooltip("Already approved")
            ui.button("Reject", color="red", on_click=reject)
            ui.button(
                "Download JSON", color="grey",
                on_click=lambda: ui.download(
                    json.dumps(doc, indent=2).encode("utf-8"), f"{name}-{dataset_id}.json"
                ),
            )

        try:
            coord = Transient(deepcopy(doc)).get_skycoord().to_string("hmsdms", sep=":", precision=2)
        except Exception as e:
            coord = f"could not parse coordinates: {e}"

        with ui.grid(columns="auto 1fr").classes("gap-x-6 gap-y-1"):
            ui.label("Dataset ID").classes("font-bold")
            ui.label(dataset_id)
            ui.label("Coordinates").classes("font-bold")
            ui.label(coord)
            ui.label("Submitted by").classes("font-bold")
            if sub["source"] == "web":
                with ui.row().classes("gap-1"):
                    ui.label(f"{sub['name']} (web upload) —")
                    ui.link(sub["email"], f"mailto:{sub['email']}")
            elif sub["source"] == "otterbot":
                with ui.row().classes("gap-1"):
                    ui.label("otterbot, from")
                    _ads_link(sub["bibcode"])
            else:
                ui.label(sub.get("comment", ""))
            ui.label("References").classes("font-bold")
            with ui.row().classes("gap-3"):
                for ref in references(doc):
                    _ads_link(ref)
            ui.label("Already in OTTER?").classes("font-bold")
            match_box = ui.row().classes("gap-1")
            with match_box:
                ui.spinner(size="sm")

        ledger_box = ui.column().classes("w-full")

        ui.label("Light Curve").classes("text-h5")
        ui.markdown(
            "Coloured points are the uploaded data; grey points are what OTTER already has "
            "for this object. Compare against the figures in the paper."
        )
        plot_box = ui.column().classes("w-full")
        with plot_box:
            with ui.row().classes("items-center"):
                ui.spinner(size="lg")
                ui.label("Loading photometry...")

        ui.label("Photometry As Uploaded").classes("text-h5")
        phot_rows = photometry_rows(doc)
        phot_cols = [
            {"name": k, "label": k.replace("_", " ").title(), "field": k, "sortable": True, "align": "left"}
            for k in ("date", "date_format", "filter", "value", "error", "units",
                      "upperlimit", "obs_type", "telescope", "reference", "source")
        ]
        phot_table = ui.table(columns=phot_cols, rows=phot_rows, row_key="id",
                              pagination=20).props("flat dense").classes("w-full")
        ui.input("Filter rows").bind_value_to(phot_table, "filter").classes("w-64")

        # if this dataset carries spectra, show them as plots. A vetter cannot
        # meaningfully check a 1000 element wavelength array in the JSON editor,
        # and wrong wavelength units are the most likely error in an upload.
        spectra = doc.get("spectra") or []

        if len(spectra) > 0:
            ui.label(
                f"Spectra ({len(spectra)})"
            ).classes("text-h5")

            warnings = {
                i: _unit_warning(s) for i, s in enumerate(spectra)
            }
            if any(w is not None for w in warnings.values()):
                n_flagged = len([w for w in warnings.values() if w is not None])
                ui.label(
                    f"{n_flagged} of these {len(spectra)} spectra need their"
                    + " wavelength units confirmed."
                ).classes("text-negative")

            spec_plot = ui.plotly(go.Figure()).classes("w-full")
            warning_label = ui.label("").classes("text-negative")

            def show_spectrum(idx):
                idx = int(idx)
                plot_spectrum_preview(spectra, spec_plot, idx)
                warning_label.set_text(warnings.get(idx) or "")

            options = {
                i: _spectrum_summary(s, i) for i, s in enumerate(spectra)
            }

            if len(spectra) > 1:
                ui.select(
                    options,
                    value=0,
                    label="Which spectrum to show",
                    on_change=lambda e: show_spectrum(e.value),
                ).classes("w-full")

            # draw the first one immediately so the vetter sees something
            show_spectrum(0)

        with ui.expansion("Edit JSON", icon="edit").classes("w-full"):
            ui.markdown(
                "Switch to the *text* tab in the editor for minor fixes, then **Save Changes**. "
                "Save before approving — approval uses what is stored in the database. "
                "Major problems: contact the uploader."
            )
            editor = ui.json_editor({'content': {'json': doc}}).classes('w-full')

            async def save_data():
                data = (await editor.run_editor_method("get"))["json"]
                try:
                    await run.io_bound(_save, dataset_id, data)
                except Exception as e:
                    ui.notify(f"Saving failed: {e}", type="negative")
                    return
                ui.notify("Changes saved! Reloading...", type="positive")
                ui.navigate.reload()

            ui.button("Save Changes", on_click=save_data)

    try:
        await context.client.connected(timeout=30)
    except TimeoutError:
        return

    # slow work after the page is on screen
    if sub["source"] == "otterbot":
        entry = await run.io_bound(_ledger_entry, dataset_id)
        if entry and (entry.get("warnings") or entry.get("quotes")):
            with ledger_box:
                with ui.expansion(
                    f"otterbot notes on {entry.get('bibcode', 'this paper')} "
                    f"({len(entry.get('warnings') or [])} warnings)",
                    icon="smart_toy", value=bool(entry.get("warnings")),
                ).classes("w-full"):
                    if entry.get("title"):
                        ui.label(entry["title"]).classes("italic")
                    for w in entry.get("warnings") or []:
                        ui.label(f"⚠ {w}").classes("text-body2")
                    if entry.get("quotes"):
                        ui.code(json.dumps(entry["quotes"], indent=1), language="json").classes("w-full")

    transient = Transient(deepcopy(doc))
    try:
        with suppress_logger(log):
            (matches, match_phot), (_, phot_types) = await run.io_bound(
                lambda: (_match_and_phot(doc), _load_phot(transient, OBS_TYPES, LABEL_MAP))
            )
        load_error = None
    except Exception as e:
        log.exception(e)
        matches, match_phot, phot_types, load_error = [], None, {}, e

    match_box.clear()
    with match_box:
        if len(matches) == 0:
            ui.label("No — this will be added as a new transient")
        elif len(matches) == 1:
            mname = matches[0]["name"]["default_name"]
            ui.label("Yes, will merge into")
            ui.link(mname, os.path.join(WEB_BASE_URL, "transient", mname), new_tab=True)
        else:
            ui.label(
                "Multiple objects match, approval will fail: "
                + ", ".join(m["name"]["default_name"] for m in matches)
            ).classes("text-negative")

    plot_box.clear()
    with plot_box:
        if load_error is not None:
            ui.label(f"Could not process the photometry: {load_error}").classes("text-negative")
            return
        if not phot_types:
            ui.label("No usable photometry in this dataset.")
            return

        options = list(phot_types.keys())
        plot_lc = ui.plotly(go.Figure()).classes("w-full")

        def redraw(*_):
            label = toggle.value
            plot_lightcurve(phot_types[label], label, plot_lc, transient,
                            show_limits=bool(show_limits.value))
            if show_existing.value and match_phot:
                _overlay(plot_lc, match_phot.get(label), bool(show_limits.value))

        with ui.row().classes("items-center"):
            toggle = ui.toggle(options, value=options[0], on_change=redraw)
            if len(options) == 1:
                toggle.disable()
            show_limits = ui.checkbox("Show upper limits", value=True, on_change=redraw)
            show_existing = ui.checkbox("Show data already in OTTER", value=True, on_change=redraw)
            if not match_phot:
                show_existing.disable()

        redraw()


@ui.page(os.path.join(WEB_BASE_URL, 'login'))
def login() -> Optional[RedirectResponse]:
    def try_login() -> None:  # local function to avoid passing username and password as arguments
        if passwords.get(username.value) == password.value:
            app.storage.user.update({'username': username.value, 'authenticated': True})
            ui.navigate.to(app.storage.user.get('referrer_path', '/'))  # go back to where the user wanted to go
        else:
            ui.notify('Wrong username or password', color='negative')

    with frame():
        if app.storage.user.get('authenticated', False):
            return RedirectResponse(WEB_BASE_URL)
        with ui.card().classes('absolute-center'):
            username = ui.input('Username').on('keydown.enter', try_login)
            password = ui.input('Password', password=True, password_toggle_button=True).on('keydown.enter', try_login)
            ui.button('Log in', on_click=try_login)
        return None
