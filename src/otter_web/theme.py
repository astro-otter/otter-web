import os
from .config import WEB_BASE_URL
from contextlib import contextmanager
from pathlib import Path
from nicegui import ui, app

@contextmanager
def frame(drawer=None):
    dark = ui.dark_mode()
    ui.query("body").style(
        "font-family: 'Inter var', -apple-system, BlinkMacSystemFont, Segoe UI, "
        "Roboto, Helvetica, Arial, sans-serif, Apple Color Emoji, "
        "Segoe UI Emoji, Segoe UI Symbol"
    )
    ui.query(".body--light").style(f"background-color: #eff3f8")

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

    def _toggle_dark(*args):
        dark.toggle()

        if dark.value:
            ui.query(".body--dark").style(f"background-color: #121212")
            footer.classes(remove="text-dark", add="text-white")
        else:
            ui.query(".body--light").style(f"background-color: #eff3f8")
            footer.classes(remove="text-white", add="text-dark")

    with ui.header(elevated=False).classes("q-pa-none"):
        with ui.element("q-toolbar").classes("bg-primary text-white"):
            # with ui.element("q-img"):
            with ui.element("q-toolbar-title").style(
                f"width: {'246px' if drawer is not None else '150px'}; flex: none"
            ):
                ui.image(source="/static/logo.png").classes("text-white").style(
                    "width: 50px; margin:5px"
                )
                ui.link("OTTER", WEB_BASE_URL).classes(replace="").style(
                    "font-weight: bold; padding-left: 5px"
                )

            if drawer is not None:
                ui.button(on_click=drawer.toggle).props(
                    "flat round dense icon=menu"
                ).classes("text-white q-mr-sm")

                ui.separator().props("dark vertical inset").classes("q-mr-sm")

            with ui.button().props("flat").classes("text-white"):
                ui.link("Catalog", WEB_BASE_URL).classes(replace="")

            with ui.button().props("flat").classes("text-white"):
                ui.link("Search", os.path.join(WEB_BASE_URL, "search")).classes(replace="")

            with ui.button().props("flat").classes("text-white"):
                ui.link("Upload Data", os.path.join(WEB_BASE_URL,"upload")).classes(replace="")

            with ui.button().props("flat").classes("text-white"):
                ui.link("Citing Us", os.path.join(WEB_BASE_URL, "citing")).classes(replace="")
                
            with ui.button().props("flat").classes("text-white"):
                ui.link(
                    "API Documentation", "https://astro-otter.readthedocs.io"
                ).classes(replace="")
    
            with ui.button().props("flat").classes("text-white"):
                ui.link("OTTER x Redback", os.path.join(WEB_BASE_URL, "redback_interactive")).classes(replace="")
            
                
            ui.element("q-space")

            #with ui.button().props("flat").classes("text-white"):
            #    ui.link("Log in", "/").classes(replace="")

            #with ui.button().props("flat").classes("text-white"):
            #    ui.link("Register", "/").classes(replace="")

            ui.separator().props("dark vertical inset").classes("q-mx-sm")

            ui.button(on_click=_toggle_dark).props(
                "flat round dense icon=dark_mode"
            ).classes("text-white")

    with ui.footer(fixed=False).classes(
        "transparent text-dark border-t flex-center"
    ) as footer:  # "transparent border-t text-dark q-px-md q-mx-md"):
        ui.label("Copyright OTTER 2024")

    with ui.column().classes("w-full p-6 lg:p-12 max-w-[1520px] mx-auto"):
        yield
