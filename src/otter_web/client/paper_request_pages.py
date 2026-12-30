"""
Pages for paper requests (see otter_web.paper_requests):

  paper_request_form()      the "From a Paper" form on /upload
  /paper-request/{id}       status page for the person who asked
  paper_requests_admin()    the "Paper requests" section of /vetting
"""

import datetime
import logging
import os

from nicegui import app, run, ui

from .. import paper_requests as pr
from ..config import WEB_BASE_URL
from ..theme import frame

log = logging.getLogger("otter-log")

# how many requests one browser session may submit per day
MAX_REQUESTS_PER_DAY = 10
STATUS_COLORS = {
    pr.PENDING_REVIEW: "orange",
    pr.PROCESSING: "blue",
    pr.IN_VETTING: "green",
    pr.DECLINED: "grey",
    pr.FAILED: "red",
}


# shown at the top of the status page when a submission found an existing answer
SEEN_MESSAGES = {
    "earlier": "Someone has already asked for this paper, so here is that request.",
    "ledger": "otterbot has already looked at this paper, so here is what it found.",
}


def request_url(request_id: str) -> str:
    return os.path.join(WEB_BASE_URL, "paper-request", request_id)


def _when(iso: str | None) -> str:
    if not iso:
        return ""
    t = datetime.datetime.fromisoformat(iso)
    return t.strftime("%Y-%m-%d %H:%M UTC")


def _citation(paper: dict) -> str:
    parts = [paper.get("first_author"), paper.get("year"), paper.get("pub")]
    return ", ".join(p for p in parts if p)


def _status_badge(req: dict):
    label = pr.STATUS_LABELS[req["status"]]
    if req.get("reason") and req["reason"] != "admin":
        label += f" ({req['reason']})"
    ui.badge(label, color=STATUS_COLORS[req["status"]]).classes("text-body2")


def _paper_links(paper: dict):
    with ui.row().classes("gap-4"):
        ui.link("ADS", pr.ads_url(paper["bibcode"]), new_tab=True)
        if paper.get("arxiv_id"):
            ui.link(f"arXiv:{paper['arxiv_id']}", pr.arxiv_url(paper["arxiv_id"]), new_tab=True)
        if paper.get("doi"):
            ui.link(f"doi:{paper['doi']}", f"https://doi.org/{paper['doi']}", new_tab=True)


# ---------------------------------------------------------------------------
# the form on /upload
# ---------------------------------------------------------------------------


def _requests_today() -> int:
    today = datetime.date.today().isoformat()
    sent = app.storage.user.get("paper_requests_sent", {})
    return sent.get(today, 0)


def _count_request():
    today = datetime.date.today().isoformat()
    app.storage.user["paper_requests_sent"] = {today: _requests_today() + 1}


def paper_request_form():
    ui.label("Add Data From a Published Paper").classes("text-h5")
    ui.markdown(
        "Tell us about a refereed paper with transient photometry, and "
        "**otterbot** will read the photometry tables in its arXiv source. "
        "An OTTER admin reviews each request first, and every dataset otterbot "
        "builds is checked by a vetter before it appears on the site.\n\n"
        "Paste the paper's DOI, arXiv ID, ADS bibcode, or a link to it on "
        "doi.org, arxiv.org or ADS."
    )
    if pr.ads_token() is None:
        ui.label(
            "Offline mode: NASA ADS is not configured (no ADS_DEV_KEY), so only "
            "the sample DOIs 10.0000/otter.sample.1 to .4 can be looked up."
        ).classes("text-orange text-body2")

    text = (
        ui.input(
            "DOI, arXiv ID, or ADS link*",
            placeholder="e.g. 10.3847/1538-4357/abc123 or https://arxiv.org/abs/2401.01234",
        )
        .props("clearable")
        .classes("w-full max-w-[36rem]")
    )
    with ui.row().classes("items-start w-full max-w-[36rem]"):
        name = ui.input("Your name*").classes("grow basis-[17rem] min-w-0")
        email = ui.input("Your email address*").classes("grow basis-[18rem] min-w-0")
    with ui.row().classes("items-center"):
        ui.label("Are you an author of this paper?*").classes("text-body1")
        author = ui.radio({True: "Yes", False: "No"}).props("inline")
    ui.label(
        "Only the OTTER team sees your name and email address; they are not shown "
        "on the request's status page."
    ).classes("text-body2 text-grey-7")
    with ui.row():
        submit = ui.button("Submit")
    feedback = ui.label("").classes("text-body1")

    def say(msg: str, error: bool = True):
        feedback.text = msg
        feedback.classes(replace="text-body1 " + ("text-negative" if error else ""))

    async def on_submit():
        say("", error=False)
        if _requests_today() >= MAX_REQUESTS_PER_DAY:
            say("You have reached today's limit of paper requests. Please try again tomorrow.")
            return

        submit.props("loading")
        try:
            who = {"name": name.value, "email": email.value, "is_author": author.value}
            result = await run.io_bound(pr.submit, text.value, submitter=who)
        finally:
            submit.props(remove="loading")

        if result.error:
            say(result.error)
            return
        req = result.request
        if result.created:
            _count_request()
        # say why on the status page (a notification here is lost on navigation)
        seen = "earlier" if result.earlier else "ledger" if result.from_ledger else None
        ui.navigate.to(request_url(req["id"]) + (f"?seen={seen}" if seen else ""))

    submit.on_click(on_submit)
    text.on("keydown.enter", on_submit)


# ---------------------------------------------------------------------------
# status page
# ---------------------------------------------------------------------------


@ui.page(os.path.join(WEB_BASE_URL, "paper-request", "{request_id}"))
async def paper_request_status(request_id: str, seen: str | None = None):
    try:
        req = await run.io_bound(pr.get, request_id)
    except pr.LedgerUnavailable as e:
        log.warning(f"Could not load paper request {request_id}: {e}")
        with frame():
            ui.label("Paper request").classes("text-h4")
            ui.label(
                "We could not load this request right now. Please try again in a few minutes."
            ).classes("text-body1")
        return

    with frame():
        if req is None:
            ui.label("Paper request not found").classes("text-h4")
            ui.markdown(
                f"There is no paper request with this ID. "
                f"[Go back to the upload page]({os.path.join(WEB_BASE_URL, 'upload')})."
            )
            return

        ui.label("Paper Request").classes("text-h4")
        if seen in SEEN_MESSAGES:
            ui.label(SEEN_MESSAGES[seen]).classes("text-body1 text-primary")
        ui.label(
            "Bookmark this page to follow your request. It updates by itself."
        ).classes("text-body2 text-grey-7")

        @ui.refreshable
        def show(req):
            paper = req["paper"]
            with ui.card().classes("w-full"):
                ui.label(paper["title"]).classes("text-h6")
                ui.label(_citation(paper)).classes("text-body2")
                _paper_links(paper)

            with ui.row().classes("items-center"):
                ui.label("Status:").classes("text-h6")
                _status_badge(req)
            ui.label(pr.message(req["status"], req.get("reason"))).classes("text-body1")
            if req.get("note"):
                ui.label(f"Note from the OTTER team: {req['note']}").classes("text-body1")

            with ui.expansion("History").classes("w-full"):
                for h in req["history"]:
                    label = pr.STATUS_LABELS[h["status"]]
                    if h.get("reason"):
                        label += f" ({h['reason']})"
                    if h.get("by") == "otterbot":
                        label += ", from otterbot"
                    ui.label(f"{_when(h['at'])}: {label}").classes("text-body2")

        show(req)
        shown = {"updated": req["updated"]}

        async def poll():
            try:
                new = await run.io_bound(pr.get, request_id)
            except pr.LedgerUnavailable:
                return  # try again at the next tick
            if new is not None and new["updated"] != shown["updated"]:
                shown["updated"] = new["updated"]
                show.refresh(new)
            if new is None or new["status"] in pr.FINAL:
                timer.deactivate()

        timer = ui.timer(10, poll, active=req["status"] not in pr.FINAL)


# ---------------------------------------------------------------------------
# admin section on /vetting
# ---------------------------------------------------------------------------


def paper_requests_admin(username: str | None = None):
    """The 'Paper requests' section; the caller makes sure an admin is logged in"""

    columns = [
        {"name": "created", "label": "Submitted", "field": "created", "sortable": True, "align": "left"},
        {"name": "title", "label": "Paper", "field": "title", "align": "left"},
        {"name": "citation", "label": "Author, year, journal", "field": "citation", "align": "left"},
        {"name": "links", "label": "Links", "field": "bibcode", "align": "left"},
        {"name": "submitted_text", "label": "Submitted as", "field": "submitted_text", "align": "left"},
        {"name": "submitter", "label": "Requested by", "field": "submitter_name", "align": "left"},
        {"name": "actions", "label": "", "field": "id"},
    ]
    recent_columns = [
        {"name": "updated", "label": "Updated", "field": "updated", "sortable": True, "align": "left"},
        {"name": "title", "label": "Paper", "field": "title", "align": "left"},
        {"name": "status", "label": "Status", "field": "status_label", "align": "left"},
        {"name": "submitter", "label": "Requested by", "field": "submitter_name", "align": "left"},
        {"name": "note", "label": "Note", "field": "note", "align": "left"},
    ]

    def row(r):
        p = r["paper"]
        who = r.get("submitter") or {}
        return {
            "id": r["id"],
            "created": _when(r["created"]),
            "updated": _when(r["updated"]),
            "title": p["title"],
            "url": request_url(r["id"]),
            "citation": _citation(p),
            "bibcode": p["bibcode"],
            "ads_url": pr.ads_url(p["bibcode"]),
            "arxiv_id": p.get("arxiv_id"),
            "arxiv_url": pr.arxiv_url(p["arxiv_id"]) if p.get("arxiv_id") else None,
            "submitted_text": r["submitted_text"],
            "status": r["status"],
            "status_label": pr.STATUS_LABELS[r["status"]]
            + (f" ({r['reason']})" if r.get("reason") else ""),
            "color": STATUS_COLORS[r["status"]],
            "note": r.get("note") or "",
            # requests from before the form asked have no submitter
            "submitter_name": who.get("name") or "",
            "submitter_email": who.get("email") or "",
            "submitter_author": {True: "author", False: "not an author"}.get(who.get("is_author"), ""),
        }

    with ui.expansion("Paper Requests", icon="article", value=True).classes("w-full").props(
        "header-class=text-h5"
    ) as section:
        ui.markdown(
            "Papers visitors asked otterbot to read. Approving one lets otterbot "
            "read the paper's tables (this spends Claude tokens); its datasets "
            "then appear in the table below for vetting."
        )
        pending_label = ui.label("").classes("text-h6")
        pending = (
            ui.table(columns=columns, rows=[], row_key="id", pagination=10)
            .props("flat wrap-cells")
            .classes("w-full")
        )
        pending.add_slot("body-cell-title", r"""
            <q-td :props="props"><a :href="props.row.url" target="_blank" class="text-primary">{{ props.value }}</a></q-td>
        """)
        pending.add_slot("body-cell-links", r"""
            <q-td :props="props">
              <a :href="props.row.ads_url" target="_blank" class="text-primary q-mr-sm">ADS</a>
              <a v-if="props.row.arxiv_url" :href="props.row.arxiv_url" target="_blank" class="text-primary">arXiv:{{ props.row.arxiv_id }}</a>
            </q-td>
        """)
        pending.add_slot("body-cell-submitter", r"""
            <q-td :props="props">
              <div>{{ props.value }}</div>
              <a v-if="props.row.submitter_email" :href="'mailto:' + props.row.submitter_email" class="text-primary">{{ props.row.submitter_email }}</a>
              <div v-if="props.row.submitter_author" class="text-grey-7">{{ props.row.submitter_author }}</div>
            </q-td>
        """)
        pending.add_slot("body-cell-actions", r"""
            <q-td :props="props">
              <q-btn dense color="green" label="Approve" class="q-mr-xs" @click="() => $parent.$emit('approve', props.row)" />
              <q-btn dense outline color="red" label="Decline" @click="() => $parent.$emit('decline', props.row)" />
            </q-td>
        """)

        ui.label("Recent decisions").classes("text-h6")
        recent = (
            ui.table(columns=recent_columns, rows=[], row_key="id", pagination=10)
            .props("flat dense wrap-cells")
            .classes("w-full")
        )
        recent.add_slot("body-cell-title", r"""
            <q-td :props="props"><a :href="props.row.url" target="_blank" class="text-primary">{{ props.value }}</a></q-td>
        """)
        recent.add_slot("body-cell-submitter", r"""
            <q-td :props="props">
              <div>{{ props.value }}</div>
              <a v-if="props.row.submitter_email" :href="'mailto:' + props.row.submitter_email" class="text-primary">{{ props.row.submitter_email }}</a>
              <div v-if="props.row.submitter_author" class="text-grey-7">{{ props.row.submitter_author }}</div>
            </q-td>
        """)
        recent.add_slot("body-cell-status", r"""
            <q-td :props="props"><q-badge :color="props.row.color">{{ props.value }}</q-badge></q-td>
        """)

    async def reload():
        try:
            reqs = await run.io_bound(pr.list_requests)
        except pr.LedgerUnavailable as e:
            log.warning(f"Could not load paper requests: {e}")
            pending_label.text = "Could not load paper requests from otterbot's ledger"
            return
        todo = [row(r) for r in reqs if r["status"] == pr.PENDING_REVIEW]
        done = [row(r) for r in reqs if r["status"] != pr.PENDING_REVIEW][:50]
        pending.rows = todo
        recent.rows = done
        pending.update()
        recent.update()
        pending_label.text = (
            f"{len(todo)} waiting for review" if todo else "No requests waiting for review"
        )

    async def on_approve(e):
        r = e.args
        try:
            await run.io_bound(pr.approve, r["id"], username)
        except (KeyError, ValueError, pr.LedgerUnavailable) as err:
            ui.notify(f"Could not approve: {err}", type="warning")
        else:
            ui.notify(f"Approved: {r['title']}", type="positive")
        await reload()

    async def on_decline(e):
        r = e.args
        with ui.dialog() as dialog, ui.card().classes("w-[32rem]"):
            ui.label("Decline this request?").classes("text-h6")
            ui.label(r["title"]).classes("text-body1")
            note = ui.textarea(
                "Note for the requester (optional, shown on their status page)"
            ).classes("w-full")
            with ui.row():
                ui.button("Decline", color="red", on_click=lambda: dialog.submit(note.value))
                ui.button("Cancel", on_click=lambda: dialog.submit(None)).props("flat")
        result = await dialog
        dialog.delete()
        if result is None:
            return
        try:
            await run.io_bound(pr.decline, r["id"], result, username)
        except (KeyError, ValueError, pr.LedgerUnavailable) as err:
            ui.notify(f"Could not decline: {err}", type="warning")
        else:
            ui.notify(f"Declined: {r['title']}")
        await reload()

    pending.on("approve", on_approve)
    pending.on("decline", on_decline)
    ui.timer(0, reload, once=True)
    return section, reload
