"""The real Skim window offscreen: its AnkiWebView, the built page, and card
frames running Anki's own reviewer.js, served by a stand-in for Anki's media
server. Driven the way you'd use it: keys, a search, Stepwise opening and
following, an edit, closing."""

import json
import os
import threading
import time
import types
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from harness import ALL, APP, SRC, api, app, check, col, mw, notes, pump
from aqt.qt import QDialog

ANKI_WEB = os.path.join(APP, "_aqt", "data", "web")
PAGES: dict[str, str] = {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body: bytes, ctype: str):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.unquote(self.path.split("?")[0])
        if path == "/_anki/legacyPageData":
            return self._send(PAGES.get(self.path.split("id=")[-1], "").encode(), "text/html; charset=utf-8")
        for prefix, root in (("/_anki/", ANKI_WEB), ("/_addons/skim/web/", os.path.join(SRC, "web"))):
            if path.startswith(prefix):
                f = os.path.join(root, path[len(prefix):])
                if os.path.isfile(f):
                    ctype = "text/css" if f.endswith(".css") else "application/javascript"
                    return self._send(open(f, "rb").read(), ctype)
        self.send_response(404)
        self.end_headers()


srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
mw.mediaServer = types.SimpleNamespace(getPort=lambda: PORT, set_page_html=lambda pid, html, ctx: PAGES.__setitem__(str(pid), html),
                                       clear_page_html=lambda pid: PAGES.pop(str(pid), None))
mw.app = app
mw.serverURL = lambda: f"http://127.0.0.1:{PORT}/"
mw.baseHTML = lambda: f'<base href="http://127.0.0.1:{PORT}/">'


def js(expr: str, timeout: float = 8.0):
    out: list = []
    api._window.web.evalWithCallback(expr, lambda r: out.append(r))
    end = time.time() + timeout
    while not out and time.time() < end:
        app.processEvents()
        time.sleep(0.01)
    return out[0] if out else "<timeout>"


def wait_for(expr: str, timeout: float = 20.0):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = js(expr)
        if last and last != "<timeout>":
            return last
        pump(0.05)
    raise AssertionError(f"timed out waiting for {expr} (last: {last!r})")


def press(*keys: str) -> None:
    for k in keys:
        js(f"for (const t of ['keydown', 'keyup']) document.body.dispatchEvent(new KeyboardEvent(t, {{key: {json.dumps(k)}, bubbles: true}}))")


SHOWN = "(() => { const f = document.querySelector('.card-frame.on'); return f && f.contentWindow.skimCid; })()"
SHOWN_TEXT = "(() => { const f = document.querySelector('.card-frame.on'); return f && f.contentDocument.getElementById('qa').textContent; })()"
POS = "document.querySelector('.pos') && document.querySelector('.pos').textContent"


def shown_is(cid: int) -> None:
    wait_for(f"{SHOWN} === {cid} && !document.querySelector('.stage').classList.contains('waiting')")


try:
    print("prewarm")
    api.prewarm()
    check(api._window is not None and not api._window.isVisible(), "the window is made ahead, hidden")
    wait_for("!!document.querySelector('.card-frame')")
    check(js("document.querySelectorAll('.card-frame').length") == 6, "with six card frames loading Anki's reviewer")
    win = api._window
    check(win._primed and win._view.seq == 1 and win._view.search == mw.addonManager.cfg["default_search"],
          "and its page is on what it opens on (All, the default search), read ahead while hidden")
    check(js("document.hidden") is True, "the page knows it's hidden, so it reads ahead in small slices")
    win.show_all(push=False)
    check(not win._primed and win._view.seq == 1, "opening on All runs the search again: the same cards, the same view")
    win._primed = True
    win._view.ids = [*win._view.ids, -1]  # as if a card were deleted since
    win.show_all(push=False)
    check(win._view.seq == 2 and -1 not in win._view.ids, "and if the cards changed meanwhile, the view is read again")

    print("open")
    api.open(search="tag:Cardio")
    check(api.is_open(), "Tools → Skim shows it")
    check(wait_for(f"{POS} === '1 of 4'"), "on the search's four cards")
    LENS_ON = "document.querySelector('.lens.on').textContent"
    LENS_BAR = "[...document.querySelectorAll('.lens')].map(b => b.textContent).join(',')"
    bar = js(LENS_BAR)
    check(bar.startswith("All4,This review,Due") and bar.endswith("Overdue"),
          f"the bar over the table is there outside a review: All, then the review's views ({bar})")
    check(js(LENS_ON) == "All4", "on All, with the search's count")
    bar = wait_for(f"/^All4,This review\\d+,Due\\d+/.test({LENS_BAR}) && {LENS_BAR}")
    check(True, f"and the other views are counted once the window is up ({bar})")
    shown_is(ALL[0])
    check("Four" in js(SHOWN_TEXT), "the first card shows, back side (the default)")

    print("size")
    from aqt.qt import QKeySequence, QShortcut
    win = api._window
    keys = {s.key().toString(QKeySequence.SequenceFormat.PortableText): s for s in win.findChildren(QShortcut)}
    check({"Ctrl+=", "Ctrl++", "Ctrl+-", "Ctrl+0"} <= set(keys), f"Cmd+= / Cmd+- / Cmd+0 are on the window ({sorted(keys)})")
    keys["Ctrl+="].activated.emit()
    check(abs(win.web.zoomFactor() - 1.1) < 0.01 and mw.addonManager.cfg["zoom_percent"] == 110,
          "Cmd+= draws it a step bigger (110%), and it's kept")
    keys["Ctrl+-"].activated.emit()
    keys["Ctrl+-"].activated.emit()
    check(abs(win.web.zoomFactor() - 0.9) < 0.01, "Cmd+- twice: 90%")
    keys["Ctrl+0"].activated.emit()
    check(abs(win.web.zoomFactor() - 1.0) < 0.01 and mw.addonManager.cfg["zoom_percent"] == 100, "Cmd+0: back to 100%")
    wait_for("[...document.querySelectorAll('.card-frame')].filter(f => f.contentWindow.skimCid).length >= 4")
    check(True, "the cards around it are drawn ahead")

    print("table, filters and tags")
    api._window.resize(1500, 900)  # room for every column (a narrow table drops some)
    pump(0.3)
    HEADS = "[...document.querySelectorAll('.list-head span')].map(s => s.textContent).join(',')"
    heads = wait_for(f"{HEADS}.endsWith('Verdict') && {HEADS}")
    check(heads == "#,Card,Deck,State,Yield,Q-bank,Again in,Verdict",
          f"the table has its columns: without FSRS, no Retrievability; on a topic, a Verdict once the counts come ({heads})")
    MENU = "[...document.querySelectorAll('.menu .menu-item')].map(b => b.textContent.trim() + (b.querySelector('.mi-check svg') ? '+' : ''))"
    js("document.querySelector('.list-head span').dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, clientX: 40, clientY: 40}))")
    menu = wait_for(f"{MENU}.length && {MENU}.join(',')")
    check(menu == "Deck+,State+,Due,Interval,Ease,Reviews,Lapses,Yield+,Q-bank+,Again in+,Verdict+,Default columns",
          f"right-clicking the titles lists the columns to turn on and off, Ease without FSRS ({menu})")
    js("[...document.querySelectorAll('.menu .menu-item')].find(b => b.textContent.trim() === 'Lapses').click()")
    check(wait_for(f"{HEADS}.includes('Lapses') && {MENU}.join(',').includes('Lapses+')"),
          "ticking one adds its column, and the menu stays open to tick more")
    check(mw.pm.profile.get("skim.layout", {}).get("cols") == {"lapses": True}, "the columns are saved with the layout")
    js("document.body.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}))")  # a click outside closes it
    wait_for("!document.querySelector('.menu')")
    # Drag Again in's title to just before Deck's.
    js("""(() => {
      const head = document.querySelector('.list-head');
      const at = (k) => head.querySelector(`[data-col="${k}"]`).getBoundingClientRect();
      const a = at('again'), d = at('deck');
      const ev = (type, x) => new PointerEvent(type, {bubbles: true, button: 0, pointerId: 9, clientX: x, clientY: a.top + 4});
      head.querySelector('[data-col="again"]').dispatchEvent(ev('pointerdown', a.left + 8));
      head.dispatchEvent(ev('pointermove', d.left + 2));
      head.dispatchEvent(ev('pointerup', d.left + 2));
    })()""")
    heads = wait_for(f"{HEADS}.startsWith('#,Card,Again in') && {HEADS}")
    check(heads == "#,Card,Again in,Deck,State,Lapses,Yield,Q-bank,Verdict",
          f"dragging a title moves its column ({heads})")
    order = mw.pm.profile.get("skim.layout", {}).get("order", [])
    check(order[:4] == ["num", "text", "again", "deck"], f"and the order is saved ({order[:4]})")
    check(js("document.querySelector('.list-head .sorted')") is None, "a drag doesn't sort")
    js("document.querySelector('.list-head span').dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, clientX: 40, clientY: 40}))")
    wait_for(f"{MENU}.length")
    js("[...document.querySelectorAll('.menu .menu-item')].find(b => b.textContent.trim() === 'Default columns').click()")
    check(wait_for(f"!{HEADS}.includes('Lapses') && !document.querySelector('.menu') && {HEADS}")
          == "#,Card,Deck,State,Yield,Q-bank,Again in,Verdict"
          and not {"cols", "order"} & mw.pm.profile.get("skim.layout", {}).keys(),
          "Default columns brings back the ones Skim starts with, in their order")
    check(wait_for("document.querySelector('.row:not(.loading) .r-deck')?.textContent") == "Topics",
          "a row shows its deck")
    chips = wait_for("[...document.querySelectorAll('.chip')].map(c => c.textContent).join(',').includes('Suspended2') && "
                     "[...document.querySelectorAll('.chip')].map(c => c.textContent).join(',')")
    check("All4" in chips and "Now2" in chips and "Wait0" in chips, f"filter chips count the topic's cards ({chips})")
    check(js("document.querySelector('.tp-title').textContent") == "Tags", "the tags pane is under the card")
    check(wait_for("document.querySelector('.tp-sys-name')?.textContent") == "Cardio",
          "and shows the card's places by system, the topic's first")
    js("[...document.querySelectorAll('.chip')].find(c => c.textContent.startsWith('Suspended')).dispatchEvent(new MouseEvent('mousedown', {bubbles: true}))")
    check(wait_for(f"{POS} === '1 of 2'"), "a chip filters the table")
    check(wait_for("document.querySelector('.tp-title').textContent === 'Now'")
          and js("document.querySelector('.tp-title').title") == "Only here",
          "a suspended card's verdict is the pane's title, its reason on hover")
    press("f")
    check(js("document.querySelector('.chip.on').textContent.startsWith('Now')"), "f goes to the next filter")
    press("F", "F")
    check(js("document.querySelector('.chip.on').textContent.startsWith('All')") and js(POS).endswith("of 4"), "F back to All")
    check(js(POS) != "1 of 4", "still on the card you were on")
    press("g", "g")
    shown_is(ALL[0])

    print("keys")
    press("j")
    check(js(POS) == "2 of 4", "j moves on")
    check(js(SHOWN) == ALL[1], "and the next card is already on screen when the key returns")
    press("G")
    check(js(POS) == "4 of 4", "G goes to the last card")
    press("g", "g")
    check(js(POS) == "1 of 4", "gg to the first")
    press("3", "j")
    check(js(POS) == "4 of 4", "3j moves three")
    CAST = "(() => { const c = document.querySelector('.keycast'); return c.hidden ? '' : [...c.children].map(k => k.textContent + (k.dataset.n || '')).join(' '); })()"
    check(js(CAST).endswith("3 j"), f"the keys you press show over the table ({js(CAST)!r})")
    check(wait_for(f"{CAST} === ''", 4), "and fade once you stop")
    press("k", "k", "k")
    check(js(CAST) == "k×3", f"a key pressed again shows once, with a count ({js(CAST)!r})")
    press("j", "j", "j", "1", "2")
    pump(1.8)
    check(js(CAST).endswith("1 2"), f"a number waiting for its key stays up ({js(CAST)!r})")
    press("Escape")
    check(js(CAST).endswith("Esc") and wait_for(f"{CAST} === ''", 4), "until it's used or cancelled")
    check(api.is_open(), "and the Esc that cancels it leaves Skim open (Anki's own Esc would close it)")
    press("k")  # card 3: the mitral note's forward card ("Valve between LA and LV?")
    press("h")
    wait_for(f"{SHOWN_TEXT} && !{SHOWN_TEXT}.includes('Mitral') && document.querySelector('.sides .active').textContent === 'Front'")
    check(True, "h shows the front, without the answer")
    press(" ")
    wait_for(f"{SHOWN_TEXT}.includes('Mitral')")
    check(True, "Space flips to the back")
    check(js("document.querySelector('.row.cur .r-state').textContent") == "Suspended", "the list marks suspended cards")

    print("selecting and suspending")
    from skim import window as skim_window

    ran: list[tuple[str, list[int]]] = []

    class Op:  # Anki's operation runner needs the whole app: do what it does
        def __init__(self, name, fn, ids):
            self.name, self.fn, self.ids = name, fn, list(ids)
            self.done = None

        def success(self, done):
            self.done = done
            return self

        def run_in_background(self, initiator=None):
            ran.append((self.name, self.ids))
            self.fn(self.ids)
            if self.done:
                self.done(None)
            api.on_operation(types.SimpleNamespace(card=True, note_text=False, notetype=False), initiator)

    real_ops = skim_window.suspend_cards, skim_window.unsuspend_cards
    skim_window.suspend_cards = lambda parent, card_ids: Op("suspend", col.sched.suspend_cards, card_ids)
    skim_window.unsuspend_cards = lambda parent, card_ids: Op("unsuspend", col.sched.unsuspend_cards, card_ids)
    CMD_J = "document.body.dispatchEvent(new KeyboardEvent('keydown', {key: 'j', metaKey: true, bubbles: true}))"
    SETTLED_ROWS = "!document.querySelector('.row.loading') && ![...document.querySelectorAll('.chip')].some(c => c.textContent.includes('…'))"
    STATES = "[...document.querySelectorAll('.row')].sort((a, b) => a.dataset.i - b.dataset.i).map(r => r.querySelector('.r-state').textContent).join(',')"
    press("g", "g", "v", "j")
    check(js(POS) == "2 of 4 · 2 selected", f"v, then j, selects two cards ({js(POS)})")
    check(js("document.querySelectorAll('.row.sel').length") == 2, "the selected rows are marked")
    check("suspend" in js("document.querySelector('.hints').textContent"), "and the hints say what's next")
    # What the page asks Python for, and what changes in the table: rows
    # that blank or cells that are written. Once the cards ahead are drawn.
    pump(1.0)
    asked: list[tuple[str, list]] = []

    def asking(raw):
        msg = json.loads(raw) if raw.startswith("{") else {}
        asked.append((msg.get("cmd", raw), msg.get("ids", [])))
        return api._window.bridge.handle(raw)

    api._window.web.set_bridge_command(asking, api._window)
    WATCH = ("window._muts = new Set(); window._mo?.disconnect(); window._mo = new MutationObserver((ms) => { for (const m of ms) {"
             " const t = m.target.nodeType === 1 ? m.target : m.target.parentElement; const row = t.closest('.row');"
             " if (!row) { window._muts.add('rows added or removed'); continue; }"
             " if (row.classList.contains('loading') || (m.oldValue || '').includes('loading')) window._muts.add('loading');"
             " window._muts.add(row.dataset.i + ' ' + (t === row ? 'row' : t.closest('.row > span').className.split(' ')[0])); } });"
             " window._mo.observe(document.querySelector('.list-sizer'), {subtree: true, childList: true, characterData: true,"
             " attributes: true, attributeOldValue: true}); true")
    CHANGED = "[...window._muts].sort().join(', ')"
    js(WATCH)
    js(CMD_J)
    check(wait_for(f"{STATES} === 'Suspended,Suspended,Suspended,Suspended'"), "Cmd+J suspends them")
    check(ran[-1] == ("suspend", ALL[:2]), f"through Anki's operation, for just those cards ({ran[-1]})")
    check(wait_for("[...document.querySelectorAll('.toast')].some(t => t.textContent.includes('Suspended 2 cards'))"), "and says so")
    check(js(POS) == "2 of 4 · 2 selected", "the selection stays")
    pump(0.3)
    reads = [(c, sorted(i)) for c, i in asked if c in ("rows", "facets", "cards")]
    check(reads and all(c != "cards" and i == sorted(ALL[:2]) for c, i in reads),
          f"only those cards' rows and facets are read again, and no card is drawn again ({reads})")
    changed = js(CHANGED)
    check(changed and all(c.split(" ")[0] in ("0", "1") and c.split(" ")[1] in ("r-state", "r-verdict") for c in changed.split(", ")),
          f"and only their State and Verdict change: no row blanks ({changed})")
    js(WATCH)
    asked.clear()
    api.on_operation(types.SimpleNamespace(card=True, note_text=False, notetype=False), None)
    end = time.time() + 8
    while not any(c == "rows" for c, _ in asked) and time.time() < end:
        pump(0.05)
    pump(0.3)
    check(any(c == "rows" for c, _ in asked) and wait_for(SETTLED_ROWS),
          f"a change from elsewhere reads every row on screen again ({[c for c, _ in asked]})")
    check(js(CHANGED) == "", f"and as nothing in them changed, nothing in the table does ({js(CHANGED)})")
    js("window._mo.disconnect(); true")
    api._window.web.set_bridge_command(api._window.bridge.handle, api._window)
    js(CMD_J)
    check(wait_for(f"{STATES} === 'New,New,Suspended,Suspended'") and ran[-1] == ("unsuspend", ALL[:2]),
          "Cmd+J again: all suspended, so it unsuspends them")
    press("Escape")
    check(js(POS) == "2 of 4" and not js("document.querySelector('.row.sel')") and api.is_open(),
          "Esc ends the selection, and leaves Skim open")
    js("document.body.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowDown', shiftKey: true, bubbles: true}))")
    check(js(POS) == "3 of 4 · 2 selected", "Shift+↓ selects too")
    press("j")
    check(js(POS) == "4 of 4", "and a move without Shift ends it")
    js(CMD_J)
    check(wait_for(f"{STATES} === 'New,New,Suspended,New'") and ran[-1] == ("unsuspend", [ALL[3]]),
          "with nothing selected, Cmd+J is for the card you're on")
    js(CMD_J)
    check(wait_for(f"{STATES} === 'New,New,Suspended,Suspended'"), "and back")
    CHIP = "[...document.querySelectorAll('.chip')].find(c => c.textContent.startsWith({})).dispatchEvent(new MouseEvent('mousedown', {{bubbles: true}}))"
    col.sched.suspend_cards([ALL[0]])
    api.on_operation(types.SimpleNamespace(card=True, note_text=False, notetype=False), None)
    wait_for(f"{STATES} === 'Suspended,New,Suspended,Suspended' && {SETTLED_ROWS}")
    js(CHIP.format("'Suspended'"))
    check(wait_for(f"{POS} === '3 of 3'"), "under Suspended, three cards")
    press("k")
    js(CMD_J)
    check(wait_for(f"{POS} === '2 of 2'") and wait_for("document.querySelector('.chip.on').textContent === 'Suspended2'"),
          "a card unsuspended there leaves it, and the one after it takes its place under the cursor")
    js(CHIP.format("'All'"))
    col.sched.unsuspend_cards([ALL[0]])
    col.sched.suspend_cards([ALL[2]])
    api.on_operation(types.SimpleNamespace(card=True, note_text=False, notetype=False), None)
    wait_for(f"{STATES} === 'New,New,Suspended,Suspended' && {SETTLED_ROWS}")
    skim_window.suspend_cards, skim_window.unsuspend_cards = real_ops

    print("search")
    js("(() => { const i = document.querySelector('.search input'); i.value = 'tag:Neuro'; "
       "i.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true})); })()")
    check(wait_for(f"{POS} === '1 of 4'"), "a search in the box shows what it finds")
    check(js("document.activeElement === document.body"), "and the keys go back to the cards")
    check(mw.pm.profile.get("skim.search") == "tag:Neuro", "it's remembered for next time")
    every = len(col.find_cards("deck:*"))
    js("(() => { const i = document.querySelector('.search input'); i.value = ''; "
       "i.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true})); })()")
    check(wait_for(f"{POS} === '1 of {every}'"), f"Enter in an empty box shows every card ({every})")
    check(mw.pm.profile.get("skim.search") == "", "and that's remembered too")
    js("(() => { const i = document.querySelector('.search input'); i.value = 'tag:Neuro'; "
       "i.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true})); })()")
    check(wait_for(f"{POS} === '1 of 4'"), "back to tag:Neuro")

    print("B opens Anki's browser on the card")
    import aqt

    class Browser:
        """Anki's browser as far as e goes (aqt/browser, 25.09): a search
        waits for the editor to save its note (a 10 ms timer with none, a
        script in its web view with one), then keeps the selection if it's
        in the list and otherwise selects the first row."""

        def __init__(self):
            self.rows, self.selected, self.note = [], None, None
            self.editor = types.SimpleNamespace(call_after_note_saved=self.after_saved)
            self.table = types.SimpleNamespace(select_single_card=self.select)

        def after_saved(self, fn):
            if self.note is None:
                mw.progress.single_shot(10, fn)
            else:
                api._window.web.evalWithCallback("0", lambda _: fn())

        def search(self, text):
            self.rows = list(col.find_cards(text, order="c.id"))
            if self.selected not in self.rows:
                self.selected = self.rows[0] if self.rows else None
            self.note = self.selected

        def select(self, cid):
            self.selected = cid if cid in self.rows else None
            self.note = self.selected

    browsers: list = []

    def open_browser(name, _mw, *, search):
        if not browsers:
            browsers.append(Browser())
        browsers[0].editor.call_after_note_saved(lambda: browsers[0].search(search[0]))
        return browsers[0]

    real_open, aqt.dialogs.open = aqt.dialogs.open, open_browser
    try:
        press("G")
        check(js(POS) == "4 of 4", "on the last card")
        cid = int(js(SHOWN))
        press("B")
        pump(0.3)
        b = browsers[0]
        check(b.rows == list(col.find_cards("tag:Neuro", order="c.id")) and cid != b.rows[0],
              "B opens the browser on Skim's search")
        check(b.selected == cid, f"with the card on screen selected, not the first ({b.selected} for {cid})")
        b.search("tag:Cardio")  # the browser left open on another search
        press("k")
        cid = int(js(SHOWN))
        press("B")
        pump(0.3)
        check(b.selected == cid and cid != b.rows[0],
              f"and again with the browser already open, on another search ({b.selected} for {cid})")
    finally:
        aqt.dialogs.open = real_open

    print("e edits the card here")
    FIELDS = "JSON.stringify([...document.querySelectorAll('.field-body')].map(f => f.innerHTML))"
    MODE = "document.querySelector('.edit-mode') && document.querySelector('.edit-mode').textContent"
    STATE = "document.querySelector('.edit-state').textContent"
    TYPE = "document.execCommand('insertText', false, {})"
    press("g", "g")
    cid = int(js(SHOWN))
    nid = col.get_card(cid).nid
    check(nid == notes["brainstem"], "on the brainstem note's first card")
    press("e")
    check(wait_for("document.querySelector('.app').classList.contains('editing')"), "e puts the note's fields where the table was")
    check(json.loads(js(FIELDS)) == ["The {{c1::brainstem}} has {{c2::three::number}} parts", "Extra"],
          "each field as it's stored")
    check(js(MODE) == "Normal" and js("!document.querySelector('.vim-cursor').hidden"), "in normal mode, with a block cursor")
    press("Escape")
    check(api.is_open() and wait_for("!document.querySelector('.app').classList.contains('editing')"),
          "Esc in normal mode leaves the editor, not Skim")
    press("e")
    check(wait_for("document.querySelector('.app').classList.contains('editing')"), "and e edits again")
    press("d", "w")
    check(json.loads(js(FIELDS))[0] == "{{c1::brainstem}} has {{c2::three::number}} parts", "dw deletes a word")
    press("u")
    check(json.loads(js(FIELDS))[0].startswith("The {{c1::"), "u puts it back")
    press("$", "g", "c", "i", "w")
    check(json.loads(js(FIELDS))[0].endswith("{{c3::parts}}"), "gciw makes a cloze of the word, with the next number")
    press("A")
    check(js(MODE) == "Insert", "A types at the end of the line")
    js(TYPE.format(json.dumps(" & more")))
    press("j")  # a key that isn't Skim's while typing
    check(js(POS) == "1 of 4", "and keys typed don't move through the cards")
    press("Escape")
    check(js(MODE) == "Normal", "Esc stops typing")
    wait_for(f"{STATE} === 'Saved'")
    saved = col.get_note(nid).fields[0]
    check(saved == "The {{c1::brainstem}} has {{c2::three::number}} {{c3::parts}} &amp; more", f"and what changed is saved ({saved!r})")
    check(col.get_note(nid).fields[1] == "Extra", "the field that wasn't touched as it was")
    check(len(col.find_cards(f"nid:{nid}")) == 3, "with a card for the new cloze")
    wait_for(f"{SHOWN_TEXT} && {SHOWN_TEXT}.includes('& more')")
    check(True, "the card beside the fields shows the change")
    # A held key: a Mac sends no repeats to text you can type in, so the
    # page repeats it.
    HOLD = "document.body.dispatchEvent(new KeyboardEvent('{}', {{key: 'x', bubbles: true}}))"
    press("0")
    js(HOLD.format("keydown"))
    pump(0.7)
    js(HOLD.format("keyup"))
    held = json.loads(js(FIELDS))[0]
    pump(0.3)
    check(len(held) < len(saved) - 4 and json.loads(js(FIELDS))[0] == held,
          f"a key held down repeats until it's let go ({held!r})")
    js("for (let i = 0; i < 3; i++) document.body.dispatchEvent(new KeyboardEvent('keydown', {key: 'x', bubbles: true, repeat: i > 0}))")
    pump(0.6)
    js(HOLD.format("keyup"))
    check(len(json.loads(js(FIELDS))[0]) == len(held) - 3, "where the system repeats keys itself, the page doesn't as well")
    for _ in range(len(saved) - len(held) + 3):
        press("u")
    check(json.loads(js(FIELDS))[0] == saved, "and u takes each of them back, one press a letter, as in vim")
    # The Mac's clipboard: a picture copied in a browser comes with its
    # <img> as HTML, and Anki reads the picture itself.
    from aqt.qt import QApplication, QColor, QImage, QMimeData, QWebEnginePage
    clip = QApplication.clipboard()
    picture = QImage(6, 4, QImage.Format.Format_RGB32)
    picture.fill(QColor("#c0392b"))
    mime = QMimeData()
    mime.setImageData(picture)
    mime.setHtml('<meta charset="utf-8"><img src="https://example.com/heart.png" alt="A heart">')
    clip.setMimeData(mime)
    press("Tab", "p")
    wait_for(f"{FIELDS}.includes('<img')")
    extra = json.loads(js(FIELDS))[1]
    name = extra.split('src="')[1].split('"')[0]
    check(name.startswith("paste-") and name.endswith(".png") and col.media.have(name),
          f"p pastes a picture copied elsewhere, into the media folder ({extra!r})")
    check("example.com" not in extra, "the picture itself, not a link to where it came from")
    press("u")
    check(json.loads(js(FIELDS))[1] == "Extra", "u takes it out")
    api._window.web.triggerPageAction(QWebEnginePage.WebAction.Paste)
    wait_for(f"{FIELDS}.includes('<img')")
    check(name in json.loads(js(FIELDS))[1], "Cmd+V pastes it too")
    check('style="height: 500px; width: auto; object-fit: contain;"' in json.loads(js(FIELDS))[1],
          "at the standard height, 500 pixels, keeping its shape")
    press("u")
    mime = QMimeData()
    mime.setHtml('<meta charset="utf-8">\n<p style="margin:0">At <b>puberty</b>, LH is higher.</p>\n<br>')
    mime.setText("At puberty, LH is higher.")
    clip.setMimeData(mime)
    api._window.web.triggerPageAction(QWebEnginePage.WebAction.Paste)
    wait_for(f"{FIELDS}.includes('puberty')")
    pasted = json.loads(js(FIELDS))[1]
    check("<p" not in pasted and "<div" not in pasted and "<br" not in pasted and "\n" not in pasted,
          f"a pasted paragraph comes without its margins or empty lines ({pasted!r})")
    press("u")
    mime = QMimeData()
    mime.setImageData(picture)
    clip.setMimeData(mime)
    from skim import settings_page
    r = settings_page.handle({"cmd": "save_settings", "settings": {"pasteHeight": 240}})
    check(r["saved"] and r["config"]["pasteHeight"] == 240, "a height for pasted pictures, saved in Settings")
    press("p")
    wait_for(f"{FIELDS}.includes('<img')")
    extra = json.loads(js(FIELDS))[1]
    check("height: 240px" in extra and "500px" not in extra, f"is on the next picture pasted ({extra!r})")
    wait_for(f"{STATE} === 'Saved'")
    check("height: 240px" in col.get_note(nid).fields[1], "and saved with the note, so the card shows it that tall")
    press("u")
    settings_page.handle({"cmd": "save_settings", "settings": {"pasteHeight": 0}})
    press("p")
    wait_for(f"{FIELDS}.includes('<img')")
    check("style" not in json.loads(js(FIELDS))[1], "and 0 leaves a picture its own size")
    press("u")
    settings_page.handle({"cmd": "save_settings", "settings": {"pasteHeight": 500}})
    clip.setText("copied in Safari")
    press("p")
    wait_for(f"{FIELDS}.includes('copied in Safari')")
    check(True, "and text copied elsewhere")
    press("u", "y", "i", "w")
    pump(0.3)
    press("$", "p")
    wait_for(f"JSON.parse({FIELDS})[1] === 'ExtraExtra'")
    check(True, "but after a yank here, p pastes the yank")
    press("u")
    clip.setText("newer")
    press("p")
    wait_for(f"{FIELDS}.includes('newer')")
    check(True, "until something else is copied")
    press("u", "g", "g")
    wait_for(f"{STATE} === 'Saved'")
    press("J")
    wait_for(f"{FIELDS}.includes('Dopamine')")
    check(js(POS) == "3 of 4", "J goes to the next note, past this note's other cards")
    press("i")
    js(TYPE.format(json.dumps("Which ")))
    check(js("JSON.stringify(window.skim.take())") and col.get_note(notes["parkinson"]).fields[0].startswith("Dopamine"),
          "what's typed and not yet saved is there for Python to take")
    js(TYPE.format(json.dumps("the ")))
    api._window.flush()
    check(col.get_note(notes["parkinson"]).fields[0] == "the Which Dopamine pathway in Parkinson's?"
          or col.get_note(notes["parkinson"]).fields[0].startswith("Which the "),
          f"and closing the profile saves it ({col.get_note(notes['parkinson']).fields[0]!r})")
    press("Escape", "q")
    check(wait_for("!document.querySelector('.app').classList.contains('editing')"), "q goes back to the table")
    check(api.is_open(), "with Skim still open")
    wait_for("[...document.querySelectorAll('.row')].some(r => r.textContent.includes('Which'))")
    check(True, "whose rows have the new text")
    # As it was, for the tests after this.
    for name, fields in (("brainstem", ["The {{c1::brainstem}} has {{c2::three::number}} parts", "Extra"]),
                         ("parkinson", ["Dopamine pathway in Parkinson's?", "Nigrostriatal"])):
        n = col.get_note(notes[name])
        n.fields = fields
        col.update_note(n)
    col.remove_cards_and_orphaned_notes([c for c in col.find_cards(f"nid:{notes['brainstem']}") if col.get_card(c).ord == 2])
    api.on_operation(types.SimpleNamespace(note_text=True, card=True, notetype=False), None)
    press("g", "g")
    check(wait_for(f"{POS} === '1 of 4'"), "back on tag:Neuro's four cards")

    print("u undoes an edit, from the table")
    TOAST = "[...document.querySelectorAll('.toast')].map(t => t.textContent).join('|')"
    CTRL_R = "for (const t of ['keydown', 'keyup']) document.body.dispatchEvent(new KeyboardEvent(t, {key: 'r', ctrlKey: true, bubbles: true}))"
    original = col.get_note(nid).fields[0]
    press("e")
    wait_for("document.querySelector('.app').classList.contains('editing')")
    press("A")
    js(TYPE.format(json.dumps(" one")))
    press("Escape")
    wait_for(f"{STATE} === 'Saved'")
    press("A")
    js(TYPE.format(json.dumps(" two")))
    press("Escape")
    wait_for(f"{STATE} === 'Saved'")
    check(col.get_note(nid).fields[0] == original + " one two", "two edits, each saved")
    press("q")
    wait_for("!document.querySelector('.app').classList.contains('editing')")
    press("u")
    wait_for(f"{TOAST} !== ''")
    check(js(TOAST) == "Update Note undone", f"u says what it undid, in Anki's words ({js(TOAST)!r})")
    after = col.get_note(nid).fields[0]
    check(after in (original, original + " one"), f"u in the table takes an edit back ({after!r})")
    one_step = after == original
    print(f"  ..  edits to one note in a row are {'one undo step' if one_step else 'a step each'}")
    wait_for(f"[...document.querySelectorAll('.row')].some(r => r.textContent.includes('parts')) && "
             f"![...document.querySelectorAll('.row')].some(r => r.textContent.includes(' two'))")
    check(True, "and the table shows the card as it was")
    js(CTRL_R)
    wait_for(f"{TOAST}.includes('redone')")
    check(js(TOAST).endswith("Update Note redone") and "Error" not in js(TOAST), f"and Ctrl-r what it redid ({js(TOAST)!r})")
    check(col.get_note(nid).fields[0] == original + " one two", "Ctrl-r puts it back")
    press("u")
    if not one_step:
        press("u")
    wait_for(f"!{TOAST}.includes('redone') || true")
    pump(0.3)
    check(col.get_note(nid).fields[0] == original, "and u again leaves the note as it started")
    check(js(POS) == "1 of 4", "still on the card it was on")

    print("symbols as you type")
    TEXTS = "JSON.stringify([...document.querySelectorAll('.field-body')].map(f => f.textContent.replace(/\\u00a0/g, ' ')))"
    press("e")
    wait_for("document.querySelector('.app').classList.contains('editing')")
    press("}", "A")
    for text in (" ->", " :alpha:", " --", " ", "x<=", "y"):
        js(TYPE.format(json.dumps(text)))
    extra = json.loads(js(TEXTS))[1]
    check(extra == "Extra → α ‒ x⇐y", f"-> and :alpha: turn over as they're typed, -- once a space follows ({extra!r})")
    for ch in " {{c1::beta::hint}}":
        js(TYPE.format(json.dumps(ch)))
    extra = json.loads(js(TEXTS))[1]
    check(extra.endswith(" {{c1::beta::hint}}"), f"a cloze's colons stay colons ({extra!r})")
    js(TYPE.format(json.dumps(" ->")))
    check(json.loads(js(TEXTS))[1].endswith(" →"), "→ again")
    js("document.execCommand('undo')")
    extra = json.loads(js(TEXTS))[1]
    check(extra.endswith(" ->"), f"and Cmd+Z straight after puts back what was typed ({extra!r})")
    js(TYPE.format(json.dumps("!")))
    extra = json.loads(js(TEXTS))[1]
    check(extra.endswith(" ->!"), f"with the cursor after it, so typing carries on there ({extra!r})")
    # Real keys, as Anki's web view gets them: one at a time, and Cmd+Z
    # (Ctrl+Z to Qt, which calls Cmd Ctrl on a Mac).
    from PyQt6.QtTest import QTest
    from aqt.qt import Qt
    proxy = api._window.web.focusProxy() or api._window.web
    QTest.keyClicks(proxy, " :mu:")
    pump(0.3)
    extra = json.loads(js(TEXTS))[1]
    check(extra.endswith(" ->! μ"), f"typed key by key, :mu: turns into μ ({extra!r})")
    QTest.keyClick(proxy, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    pump(0.3)
    QTest.keyClicks(proxy, "!")
    pump(0.3)
    extra = json.loads(js(TEXTS))[1]
    check(extra.endswith(" ->! :mu:!"), f"and Cmd+Z puts back :mu:, typing on after it ({extra!r})")
    settings_page.handle({"cmd": "save_settings", "settings": {"symbols": False}})
    js(TYPE.format(json.dumps(" :beta:")))
    check(json.loads(js(TEXTS))[1].endswith(" ->! :mu:! :beta:"), "turned off in Settings, what's typed stays as it is")
    settings_page.handle({"cmd": "save_settings", "settings": {"symbols": True}})
    press("Escape")
    wait_for(f"{STATE} === 'Saved'")
    check(col.get_note(nid).fields[1].startswith("Extra → α ‒"), f"the symbols are saved ({col.get_note(nid).fields[1]!r})")
    press("q")
    wait_for("!document.querySelector('.app').classList.contains('editing')")
    n = col.get_note(nid)
    n.fields[1] = "Extra"
    col.update_note(n)
    api.on_operation(types.SimpleNamespace(note_text=True, card=False, notetype=False), None)

    print("opened from Stepwise")
    stepwise = QDialog()
    stepwise.setWindowTitle("Stepwise")
    stepwise.show()
    stepwise.activateWindow()
    pump(0.2)
    movement = list(col.find_cards(f"nid:{notes['parkinson']}"))
    api._window._opener = None
    api.open(search='"tag:Neuro::Movement"', card_ids=movement, title="Movement", source="Stepwise")
    check(wait_for(f"{POS} === '1 of 2'"), "card ids handed over are shown as they are")
    check(js("document.querySelector('.source-title').textContent") == "Movement", "with the topic's name")
    check("back to Stepwise" in js("document.querySelector('.hints').textContent"), "and p to go back to Stepwise")
    brainstem = list(col.find_cards(f"nid:{notes['brainstem']}"))
    check(api.follow(search='"tag:Neuro::Brainstem"', card_ids=brainstem, title="Brainstem", source="Stepwise"),
          "follow() takes the next topic while Skim shows Stepwise's cards")
    check(wait_for("document.querySelector('.source-title').textContent === 'Brainstem'"), "and shows it")
    shown_is(brainstem[0])
    check(not api.follow(search="x", card_ids=[], title="x", source="Other"), "another source can't take over")
    press("p")
    pump(0.2)
    check(True, "p asks to go back (the window manager decides who gets focus offscreen)")

    print("an edit elsewhere")
    note = col.get_note(notes["brainstem"])
    note.fields[1] = "Edited extra"
    col.update_note(note)
    api.on_operation(types.SimpleNamespace(note_text=True, card=False, notetype=False), None)
    wait_for(f"{SHOWN_TEXT} && {SHOWN_TEXT}.includes('Edited extra')")
    check(True, "redraws the card with the new text")

    print("searching here stops following")
    api._window.run_search("tag:Cardio")
    check(not api.following("Stepwise"), "follow() no longer applies")

    print("from a review")
    col.decks.select(col.decks.id("Topics"))
    for _ in range(2):  # two cards answered Easy today: off today's queue
        done = col.sched.getCard()
        done.start_timer()
        col.sched.answerCard(done, 4)
    studied = col.db.list("select cid from revlog order by id")
    card = col.sched.getCard()
    mw.state = "review"
    mw.reviewer.card = card
    mw.reviewer.state = "question"
    api.open_from_menu()
    check(wait_for(f"{POS} === '3 of 6'"), "Cmd+Shift+B mid-review shows today's review: 2 studied, this card, 3 to come")
    shown_is(card.id)
    check(js("document.querySelector('.source-title').textContent") == "Topics: 2 studied, 4 to go", "named for the deck")
    check(js("document.querySelector('.sides .active').textContent") == "Front", "on the question, Skim shows the front")
    check(api._window._view.ids[:2] == studied, "the studied cards first, in the order you answered them")
    hidden_rows = wait_for("[...document.querySelectorAll('.row')].filter(r => +r.dataset.i >= 2).map(r => r.querySelector('.r-text').textContent).join(' | ')")
    check("[number]" in hidden_rows and "three" not in hidden_rows,
          f"cards still to come don't give their answers away ({hidden_rows})")
    api.on_review_answer(card)
    check(wait_for("document.querySelector('.sides .active').textContent === 'Back'"), "showing the answer flips Skim to the back")
    check(card.id not in api._window._view.hidden, "and the card's row may say what it is")
    card.start_timer()
    col.sched.answerCard(card, 4)
    nxt = col.sched.getCard()
    mw.reviewer.card = nxt
    mw.reviewer.state = "question"
    api.on_review_question(nxt)
    check(wait_for(f"{POS} === '4 of 6' && document.querySelector('.sides .active').textContent === 'Front'"),
          "the next card shows, front first, while Skim follows the review")
    lenses = js("JSON.stringify([...document.querySelectorAll('.lens')].map(b => [b.textContent, b.classList.contains('on')]))")
    check(lenses.startswith('[["All4",false],["This review6",true],["Due') and '"Studied3"' in lenses
          and '"Again0"' in lenses,
          f"the bar has the review's views, with counts, Anki's Today searches among them, on This review ({lenses})")
    press("t")
    check(wait_for("document.querySelector('.lens.on').textContent.startsWith('Due')"), "t goes to the next view")
    api.set_review_lens("studied")
    check(wait_for(f"{POS} === '1 of 3' || {POS} === '3 of 3'"), "Studied today: the three answered cards")
    check(api._window._view.ids == studied + [card.id], "in the order you studied them")
    check(js("document.querySelector('.source-title').textContent") == "Topics: 3 studied today", "and says so")
    third = col.sched.getCard()
    third.start_timer()
    col.sched.answerCard(third, 1)  # Again
    mw.reviewer.card = col.sched.getCard()
    api.on_review_question(mw.reviewer.card)
    check(wait_for("document.querySelector('.source-title').textContent === 'Topics: 4 studied today'"),
          "following keeps the view you chose, and its count goes up")
    check(wait_for("[...document.querySelectorAll('.lens')].some(b => b.textContent === 'Again1')"), "Again counts the card you failed")
    api.set_review_lens("session")
    check(wait_for("document.querySelector('.lens.on').textContent.startsWith('This review')"), "and back to the review")

    print("e in a review edits the card in Skim")
    from aqt.qt import QWidget

    api.set_review_lens("again")
    check(wait_for(f"{LENS_ON}.startsWith('Again')"), "on a view without the card the reviewer is on")
    here = col.get_card(next(c for c in ALL if c != third.id))  # Again has only the third
    mw.reviewer.card = here
    mw.reviewer.state = "question"
    reviewer = QWidget()
    reviewer.setWindowTitle("Anki")
    reviewer.show()
    api._window._opener = reviewer
    backs = []
    window_back = api._window.back
    api._window.back = lambda close=False: backs.append(close)
    api.edit_from_review()
    check(api._window._view.extra.get("note", {}).get("cid") == here.id,
          "the note goes with the view, so the editor needn't ask for it")
    check(wait_for("document.querySelector('.app').classList.contains('editing')"),
          "e mid-review opens Skim with the note's fields")
    check(wait_for(f"{SHOWN} === {here.id}"), "on the card the reviewer is on")
    check(json.loads(js(FIELDS)) == list(col.get_note(here.nid).fields), "its note's fields")
    check(js(f"{LENS_ON}.startsWith('This review')"), "on This review, which has it")
    from skim import notes as skim_notes
    secret = skim_notes.answer_parts(here.note().note_type(), here.ord, False)["fields"]
    covered = js("[...document.querySelectorAll('.field')].map((f, i) => f.classList.contains('secret') ? i : -1).filter(i => i >= 0)")
    check(secret and covered == secret, f"on the front, the answer's fields are blurred ({covered} of {secret})")
    check(js("document.querySelector('.card-frame.on').contentWindow.skimSide || 'question'") != "answer",
          "and the card beside them shows its front")
    for _ in range(secret[0]):
        press("Tab")
    check(not js(f"document.querySelectorAll('.field')[{secret[0]}].classList.contains('secret')"),
          "a blurred field shows once the cursor goes into it")
    api.on_review_answer(here)
    check(wait_for("document.querySelectorAll('.field.secret').length === 0"), "and all of them once the reviewer shows the answer")
    press("i")
    press("Escape")
    check(js("document.querySelector('.app').classList.contains('editing')"), "Esc from typing stays in the editor")
    press("Escape")
    check(wait_for("!document.querySelector('.app').classList.contains('editing')"), "and Esc again leaves it")
    pump(0.2)
    check(backs == [True], "and closes Skim, back to the review, not to the table")
    press("e")
    wait_for("document.querySelector('.app').classList.contains('editing')")
    press("q")
    wait_for("!document.querySelector('.app').classList.contains('editing')")
    pump(0.2)
    check(backs == [True], "e in Skim, as before: q goes back to the table")
    api._window.back = window_back
    api._window.back(close=True)
    pump(0.2)
    check(not api._window.isVisible(),
          "closing it hides Skim's window")
    api.open()
    wait_for("!!document.querySelector('.search input')")
    api._window._opener = None
    reviewer.close()

    js("(() => { const i = document.querySelector('.search input'); i.value = 'tag:Neuro'; "
       "i.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true})); })()")
    wait_for(f"{POS} === '1 of 4'")
    api.on_review_question(nxt)
    pump(0.3)
    check(api._window._view.search == "tag:Neuro", "until you search for something else")
    check(wait_for(f"{LENS_ON} === 'All4'"), "which is All in the bar")
    press("L")
    check(wait_for(f"{LENS_ON}.startsWith('This review')"), "L goes to the view on the right, the review")
    check(api.following(api.REVIEW), "which Skim follows again")
    press("H")
    check(wait_for(f"{LENS_ON} === 'All4'"), "H back to All")
    check(api._window._view.search == "tag:Neuro" and not api.following(api.REVIEW), "on the search you had")

    from skim.tags import Context

    class Queued(Context):
        def status(self, tag):
            return {"Neuro::Brainstem": "queued", "Neuro::Movement": "completed"}.get(tag)

    brain_cards = list(col.find_cards(f"nid:{notes['brainstem']}"))
    api.set_context(Queued)
    check(api._review_topics(col.get_card(brain_cards[0])) == ["Neuro::Brainstem"],
          "with Stepwise, the review's card is read against the topic you've queued")
    check(api._review_topics(col.get_card(movement[0])) == ["Neuro::Movement"], "or else one you've done")
    api.set_context(None)
    mw.state = "deckBrowser"
    mw.reviewer.card = None
    api.open_from_menu()
    check(api._window._view.search == "tag:Neuro", "outside a review, the shortcut opens what Skim showed last")

    print("the bar outside a review")
    api.set_review_lens("due")
    check(wait_for(f"{LENS_ON}.startsWith('Due')"), "the review's views work outside a review too")
    v = api._window._view
    check(v.ids == api._lens_ids("due") and v.title.startswith("Topics: ") and v.source is None,
          f"on the deck selected in Anki, following nothing ({v.title})")
    api.set_review_lens("session")
    check(wait_for(f"{LENS_ON}.startsWith('This review')"), "This review too")
    studied_now, upcoming, _ = api._session(None)
    v = api._window._view
    check(v.ids == studied_now + upcoming and v.select == (upcoming[0] if upcoming else None),
          f"today's studied cards and the deck's queue, on the next one to study ({v.title})")
    check(set(upcoming) <= v.hidden, "the cards to come keep their answers hidden")
    press("q")
    pump(0.3)
    api.open_from_menu()
    check(wait_for(f"{LENS_ON} === 'All4'") and api._window._view.search == "tag:Neuro",
          "closed on another view, the shortcut opens Skim on All")

    print("switching views doesn't wait for the cards")
    asked: list[str] = []
    real_switch = api._window.review_lens
    api._window.review_lens = lambda lens: (asked.append(lens), real_switch(lens))[1]
    # The key and a look at the page in one go, before Python can answer.
    seen = json.loads(js("(() => { document.body.dispatchEvent(new KeyboardEvent('keydown', {key: 'L', bubbles: true})); "
                         "return JSON.stringify([document.querySelector('.lens.on').textContent, "
                         "document.querySelectorAll('.row.loading').length, "
                         "document.querySelectorAll('.row:not(.loading)').length, "
                         "document.querySelector('.pos').textContent]); })()"))
    check(seen[0].startswith("This review") and seen[1] > 0 and seen[2] == 0 and seen[3] == "",
          f"L moves the bar at once, with placeholder rows until the cards come ({seen})")
    check(wait_for(f"{LENS_ON}.startsWith('This review') && !document.querySelector('.row.loading') && "
                   f"/ of \\d/.test({POS})"), "then the view's rows and card")
    check(asked == ["session"], f"one request ({asked})")
    asked.clear()
    seen = js("(() => { for (let i = 0; i < 3; i++) document.body.dispatchEvent(new KeyboardEvent('keydown', {key: 'L', bubbles: true})); "
              "return document.querySelector('.lens.on').textContent; })()")
    check(seen.startswith("Edited"), f"three Ls in a row: the bar is on the third view straight away ({seen})")
    check(wait_for("!document.querySelector('.app.switching')") and api._window._view.extra.get("lens") == "edited"
          and js(LENS_ON).startswith("Edited"), "and that's the view that shows")
    check(len(asked) <= 2 and asked[-1] == "edited", f"without asking for each one on the way ({asked})")
    del api._window.review_lens

    print("views keep what they've read")
    calls: list[str] = []
    def counting(raw):
        calls.append(json.loads(raw).get("cmd") if raw.startswith("{") else raw)
        return api._window.bridge.handle(raw)
    api._window.web.set_bridge_command(counting, api._window)
    CHIPS_IN = "![...document.querySelectorAll('.chip')].some(c => c.textContent.includes('…'))"
    SETTLED = f"!document.querySelector('.app.switching') && !document.querySelector('.row.loading') && {CHIPS_IN}"
    api.set_review_lens("all")
    check(wait_for(f"{LENS_ON} === 'All4' && {SETTLED}"), "All, with its rows and filter counts")
    press("L")
    check(wait_for(f"{LENS_ON}.startsWith('This review') && {SETTLED}"), "another view, with its own")
    calls.clear()
    press("H")
    check(wait_for(f"{LENS_ON} === 'All4' && {SETTLED}"), "back to All")
    pump(0.6)  # past the wait for facets
    check("facets" not in calls and "rows" not in calls,
          f"its rows and filter counts are the ones kept from before: nothing asked but the view ({calls})")
    api.on_operation(types.SimpleNamespace(card=True, note_text=False, notetype=False), None)
    check(wait_for(f"{SETTLED}") and "facets" in calls, f"a change to the cards forgets them ({calls})")
    api._window.web.set_bridge_command(api._window.bridge.handle, api._window)
    mw.state = "review"
    mw.reviewer.card = col.sched.getCard() or nxt
    press("q")
    pump(0.3)
    api.open_from_menu()
    check(wait_for(f"{LENS_ON}.startsWith('This review')"), "and in a review, on This review")
    press("t", "t")
    pump(0.3)
    api.open_from_menu()
    check(wait_for(f"{LENS_ON}.startsWith('Added')"), "pressed again while Skim follows the review, it keeps your view")
    press("q")
    pump(0.3)
    api.open_from_menu()
    check(wait_for(f"{LENS_ON}.startsWith('This review')"), "but reopened, it starts on This review again")
    mw.state = "deckBrowser"
    mw.reviewer.card = None
    api.set_review_lens("all")
    check(wait_for(f"{LENS_ON} === 'All4'") and api._window._view.search == "tag:Neuro", "All, from the bar")

    print("close")
    press("q")
    pump(0.3)
    check(not api.is_open(), "q closes Skim")
    api.open()
    check(wait_for(f"{POS} === '1 of 4'"), "and it reopens on what it showed")
    press("Escape")
    pump(0.3)
    check(not api.is_open(), "Esc, with nothing to cancel, closes it too")
    # Cards changed while it was closed (a review, a sync): it opens on new
    # cards and hears of the change at once, while their rows are on their
    # way. Those answers are dropped, and the rows asked for again.
    api.on_operation(types.SimpleNamespace(card=True, note_text=False, notetype=False), None)
    api.open(search="tag:Cardio::Anatomy")
    check(wait_for(f"{POS} === '1 of 4' && !document.querySelector('.row.loading')", 4),
          "opened on new cards after a change, their rows fill in")
    api.close()
    check(api._window is None, "closing the profile disposes of it")
    print("all passed")
finally:
    api.close()
    srv.shutdown()
