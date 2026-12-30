import os
from .config import WEB_BASE_URL
from contextlib import contextmanager
from pathlib import Path
from nicegui import ui, app

@contextmanager
def frame(drawer=None):
    # None is "auto", which follows the browser/OS setting until the user picks
    # one with the toggle. The choice is kept in the per-browser user storage so
    # it carries across pages and sessions.
    dark = ui.dark_mode(app.storage.user.get("dark_mode"))
    ui.query("body").style(
        "font-family: 'Inter var', -apple-system, BlinkMacSystemFont, Segoe UI, "
        "Roboto, Helvetica, Arial, sans-serif, Apple Color Emoji, "
        "Segoe UI Emoji, Segoe UI Symbol"
    )
    # colors that depend on the theme are CSS, so they are right however the
    # page starts and whenever the theme changes
    ui.add_css("""
        body.body--light { background-color: #eff3f8; }
        body.body--dark { background-color: #121212; }
        .body--light .otter-footer { color: #1d1d1d; }
        .body--dark .otter-footer { color: #ffffff; }
    """)

    # Plotly draws with a light template no matter the page theme, and dark mode
    # is only known in the browser, so restyle the plots for dark mode here
    ui.add_css("""
        .body--dark .js-plotly-plot .main-svg { background: transparent !important; }
        .body--dark .js-plotly-plot .bglayer .bg,
        .body--dark .js-plotly-plot .legend .bg { fill: #1e1e1e !important; }
        .body--dark .js-plotly-plot .xtick text,
        .body--dark .js-plotly-plot .ytick text,
        .body--dark .js-plotly-plot .g-xtitle text,
        .body--dark .js-plotly-plot .g-ytitle text,
        .body--dark .js-plotly-plot [class^="g-x"][class$="title"] text,
        .body--dark .js-plotly-plot [class^="g-y"][class$="title"] text,
        .body--dark .js-plotly-plot .legendtext,
        .body--dark .js-plotly-plot .legendtitletext,
        .body--dark .js-plotly-plot .gtitle { fill: #e0e0e0 !important; }
        .body--dark .js-plotly-plot .gridlayer path,
        .body--dark .js-plotly-plot .zerolinelayer path { stroke: #3a3a3a !important; }
        .body--dark .js-plotly-plot .modebar-btn path { fill: #9e9e9e !important; }
    """)

    async def _toggle_dark(*args):
        is_dark = dark.value
        if is_dark is None:
            # in auto mode, ask the browser which theme it is showing
            is_dark = await ui.run_javascript("Quasar.Dark.isActive")
        dark.value = not is_dark
        app.storage.user["dark_mode"] = dark.value

    navigation = (
        ("Catalog", WEB_BASE_URL),
        ("Search", os.path.join(WEB_BASE_URL, "search")),
        ("Upload Data", os.path.join(WEB_BASE_URL, "upload")),
        ("Citing Us", os.path.join(WEB_BASE_URL, "citing")),
        ("API Documentation", "https://astro-otter.readthedocs.io"),
        ("OTTER x Redback", os.path.join(WEB_BASE_URL, "redback_interactive")),
    )

    with ui.header(elevated=False).classes("q-pa-none"):
        with ui.element("q-toolbar").classes("bg-primary text-white"):
            with ui.element("q-toolbar-title").style(
                f"width: {'246px' if drawer is not None else '150px'}; flex: 0 1 auto"
            ):
                ui.image(source="/static/logo.png").classes("text-white").style(
                    "width: 50px; margin:5px"
                )
                ui.link("OTTER", WEB_BASE_URL).classes(replace="").style(
                    "font-weight: bold; padding-left: 5px"
                )

            if drawer is not None:
                ui.button(on_click=drawer.toggle).props(
                    'flat round dense icon=view_sidebar aria-label="Toggle sidebar"'
                ).classes("text-white")

                ui.separator().props("dark vertical inset").classes("q-mx-sm gt-sm")

            for label, target in navigation:
                ui.button(label).props(f'flat href="{target}"').classes(
                    "text-white gt-sm"
                )

            ui.element("q-space")

            with ui.button(icon="menu").props(
                'flat round dense aria-label="Navigation"'
            ).classes("text-white lt-md"):
                with ui.menu().props("auto-close") as menu:
                    for label, target in navigation:
                        ui.link(label, target).classes(replace="block q-pa-md")

                # The popup lives outside the toolbar. Close it when its
                # trigger disappears on rotation to desktop width.
                ui.element("q-resize-observer").props("debounce=0").on(
                    "resize",
                    js_handler=f"({{width}}) => {{ if (!width) getElement({menu.id}).hide() }}",
                )

            ui.separator().props("dark vertical inset").classes("q-mx-sm gt-sm")

            ui.button(on_click=_toggle_dark).props(
                'flat round dense icon=dark_mode aria-label="Toggle dark mode"'
            ).classes("text-white")

    with ui.footer(fixed=False).classes(
        "transparent otter-footer border-t flex-center"
    ):
        ui.label("Copyright OTTER 2024")

    with ui.column().classes("w-full p-6 lg:p-12 max-w-[1520px] mx-auto"):
        yield
