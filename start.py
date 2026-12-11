import os
import argparse
import contextlib

tmpdir = "src/otter_web/tmp"
if not os.path.exists(tmpdir):
    os.mkdir(tmpdir)

from nicegui import ui, app
from otter_web.client import *
from otter_web.config import *
from otter_web.mcp_server import mcp

import logging
logging.basicConfig(
    format='%(asctime)s %(levelname)s %(message)s'
)
logging.root.setLevel(logging.NOTSET)
log = logging.getLogger("otter-log")

def main():
    
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--on-air",
        help="use the on_air feature of NiceGUI",
        action=argparse.BooleanOptionalAction
    )
    args = parser.parse_args()
    
    if args.on_air:
        args.on_air = os.environ.get("NICEGUI_ON_AIR_TOKEN", True)

    app.include_router(API_ROUTER)

    # MCP server for AI agents at /mcp (streamable HTTP)
    app.routes.extend(mcp.streamable_http_app().routes)
    mcp_lifespan = contextlib.AsyncExitStack()

    async def start_mcp():
        await mcp_lifespan.enter_async_context(mcp.session_manager.run())

    app.on_startup(start_mcp)
    app.on_shutdown(mcp_lifespan.aclose)

    ui.add_body_html(
        """<!-- Cloudflare Web Analytics --><script type='module' src='https://static.cloudflareinsights.com/beacon.min.js' data-cf-beacon='{"token": "cf3a94ec908f4431884ffe8779be7078"}'></script><!-- End Cloudflare Web Analytics -->""",
        shared=True,
    )
    ui.run(
        title = 'OTTER', # sets the title of the tab
        favicon = 'src/otter_web/static/logo.png',
        dark = False, # inherits dark mode from the computer settings
        storage_secret = storage_secret,
        on_air = args.on_air,
        reconnect_timeout = 120,     # this makes nicegui keep trying
        proxy_headers=True,          # this tells uvicorn to trust headers like X-Forwarded-Proto
        forwarded_allow_ips='*',     # trust all proxy IPs
    )

if __name__ in {"__main__", "__mp_main__"}:
    main()
