'''
Some constant configurations for the website frontend
'''
import os

# THIS HAS TO BE THIS TO WORK WITH THE DOCKER NETWORK
# THAT IS WHY THIS BRANCH IS DIFFERENT AND SHOULD
# REMAIN DIFFERENT (BUT CAUGHT UP WITH) MAIN
API_URL = os.environ.get("ARANGO_URL", "http://localhost:8529")
print(f"Connecting to {API_URL}")
WEB_BASE_URL = "/"

# public address of the website, used to build absolute links (e.g. CSV
# downloads) returned by the MCP server
OTTER_WEB_PUBLIC_URL = os.environ.get("OTTER_WEB_PUBLIC_URL", "https://otter.idies.jhu.edu")
print(f"The WEB_BASE_URL for the app is set to {WEB_BASE_URL}")

# An optional directory of local OTTER json files to merge into query results,
# for development only. When this is set, pages construct their Otter with
# datadir=PRIVATE_DATADIR and query with query_private=True, so data written by
# Otter.from_csvs(local_outpath=...) shows up on the site without going through
# the database. Leave it unset in deployment: when it is None the queries are
# unchanged and nothing touches the filesystem.
PRIVATE_DATADIR = os.environ.get("OTTER_PRIVATE_DATADIR") or None
if PRIVATE_DATADIR is not None:
    print(f"Also reading local private data from {PRIVATE_DATADIR}")

# a hashmap of page routes that are unrestricted. The only one that shouldn't
# be in here for now is the vetting page
unrestricted_page_routes = {
    os.path.join(WEB_BASE_URL, '/login'),
    os.path.join(WEB_BASE_URL, '/'),
    os.path.join(WEB_BASE_URL, '/search'),
    os.path.join(WEB_BASE_URL, '/upload'),
    os.path.join(WEB_BASE_URL, '/upload/*/success'),
    os.path.join(WEB_BASE_URL, '/paper-request/*'),
    os.path.join(WEB_BASE_URL, '/api')
}
otterpath = os.path.join(os.path.dirname(os.path.realpath(__file__)), "otterdb")

# Vetter Emails to send messages to when there is a new otter upload
vetting_password = os.environ.get("VETTING_PASSWORD", "")
storage_secret = os.environ.get("STORAGE_SECRET", "")

# headers to ignore when proxying
HOP_BY_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host"
}
