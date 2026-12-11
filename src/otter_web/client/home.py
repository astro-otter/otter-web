import os
import pandas as pd
from nicegui import ui, run
from typing import List
import datetime

from plotly import graph_objects as go
from plotly.subplots import make_subplots
from functools import partial

from ..theme import frame
from ..config import API_URL, WEB_BASE_URL

from .transient_pages import *
from .search_util import SearchResults, simple_form, _post_table, db

from otter import Otter, Transient

from astropy.coordinates import SkyCoord
from astropy import coordinates as coord
from astropy.time import Time
from astropy import units as u

import logging
logger = logging.getLogger("otter-log")

logger.info(API_URL)
logger.info(f"Opening API server on {API_URL}...")

RANDOM_TRANSIENT_QUERY = """
FOR t IN transients
    FILTER 'photometry' IN ATTRIBUTES(t) AND LENGTH(t.photometry) > 0
    SORT RAND()
    LIMIT 1
    RETURN t.name.default_name
"""

async def go_to_random_transient():
    names = await run.io_bound(
        lambda: list(db.AQLQuery(RANDOM_TRANSIENT_QUERY, rawResults=True))
    )
    if not names:
        ui.notify("Could not find a transient with photometry", type="negative")
        return
    ui.navigate.to(os.path.join(WEB_BASE_URL, "transient", names[0]))

# give the search form inputs their own background so they stand out from the page
SEARCH_FORM_CSS = """
.home-search .q-field__control {
    background: #ffffff;
    border-radius: 8px;
    padding: 0 12px;
}
.home-search .q-field__control:before {
    border: 1px solid #c3cddb;
    border-radius: 8px;
}
.body--dark .home-search .q-field__control {
    background: #1e1e1e;
}
.body--dark .home-search .q-field__control:before {
    border-color: #3a3a3a;
}
"""

@ui.page(f"{WEB_BASE_URL}")
async def page():

    @ui.refreshable
    def post_table(*args, **kwargs):
        _post_table(*args, **kwargs)
    
    search_results = SearchResults(None)

    partial_show_form = partial(
        simple_form,
        search_results=search_results,
        post_table=post_table
    )

    with frame():
        ui.add_css(SEARCH_FORM_CSS)
        with ui.row().classes("w-full items-center no-wrap gap-8"):
            with ui.column().classes("grow gap-2 q-py-md"):
                ui.label(
                    "The Open mulTiwavelength Transient Event Repository"
                ).classes("text-h3 text-weight-medium")
                ui.label(
                    "Search the catalog below, or jump straight to a "
                    "random transient in OTTER."
                ).classes("text-subtitle1 text-grey-7")
                ui.button(
                    "View Random Transient",
                    icon="shuffle",
                    on_click=go_to_random_transient,
                ).props("unelevated").classes("q-mt-sm").tooltip(
                    "Go to a random transient that has photometry"
                )

                ui.label("Simple Search Form").classes("text-h4 q-mt-lg")
                with ui.element("div").classes("home-search"):
                    partial_show_form()

            ui.image(
                "src/otter_web/static/logo.png"
            ).classes("w-72 shrink-0 max-md:hidden")

        ui.label("Search Results").classes("text-h4 q-mt-md")
        post_table([]) # start with an empty results table

        ui.button(
            "Download Results",
            on_click=lambda: search_results.write_results_to_zip()
        )

    
