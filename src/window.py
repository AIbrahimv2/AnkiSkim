# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 AIbrahimv2
"""The Skim window: a dialog hosting the page (built from web/ into
src/web/) in one AnkiWebView, wired to `Bridge` for data.

The page draws cards in a ring of frames, each a copy of Anki's reviewer
page (`frame_html`), so the next cards are on screen before you ask for
them. The window is made once, ahead of time (see api.prewarm), and only
hidden when closed, so opening it again is instant.
"""

from __future__ import annotations

import json
import os
import time
import traceback

import aqt
from anki.consts import QUEUE_TYPE_SUSPENDED
from anki.utils import ids2str
from aqt import gui_hooks, mw
from aqt.operations.scheduling import suspend_cards, unsuspend_cards
from aqt.qt import QApplication, QDialog, QEventLoop, Qt, QTimer, QVBoxLayout, qconnect, sip
from aqt.sound import av_player, play_clicked_audio
from aqt.theme import theme_manager
from aqt.utils import disable_help_button, restoreGeom, saveGeom, setWindowIcon
from aqt.webview import AnkiWebView

from . import cards, frame, keys, kit, notes
from .bridge import Bridge
from .config import ADDON, get_config, update_config
from .tags import Analyzer
from .viewstate import ViewState

GEOM_KEY = "skim"
SEARCH_KEY = "skim.search"
LAYOUT_KEY = "skim.layout"
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
# Stepwise moving its cursor sends a new topic per key; show the latest at
# most this often.
FOLLOW_EVERY = 0.04
# Count the bar's views this long after the window opens or you switch
# views, once the first cards are in (moving between them never waits on
# Python).
RECOUNT_DELAY_MS = 300
# The off-screen first show (see SkimWindow._warm_show): after the page has
# loaded, and held long enough for it to draw once.
WARM_SHOW_MS = 1500
WARM_HOLD_MS = 400
# Then the first real show stays transparent this long after the page
# answers (a frame or two), and never longer than the most.
REVEAL_MS = 30
REVEAL_MAX_MS = 250
# How long closing waits for the page to hand over an edit it hasn't saved.
FLUSH_MS = 500

def asset_url(name: str) -> str:
    """URL for a built asset, versioned by mtime so a rebuild is never
    served from cache."""
    try:
        v = int(os.path.getmtime(os.path.join(WEB_DIR, name)))
    except OSError:
        v = 0
    return f"/_addons/{ADDON}/web/{name}?v={v}"


def _profile() -> dict:
    profile = getattr(getattr(mw, "pm", None), "profile", None)
    return profile if isinstance(profile, dict) else {}


def _alive(widget) -> bool:
    return widget is not None and not sip.isdeleted(widget) and widget.isVisible()


class SkimWindow(QDialog):
    def __init__(self) -> None:
        super().__init__(None, Qt.WindowType.Window)
        self.setWindowTitle("Skim")
        disable_help_button(self)
        setWindowIcon(self)
        self.setMinimumSize(560, 420)
        self.resize(1180, 780)
        restoreGeom(self, GEOM_KEY)

        self.bridge = Bridge(self)
        self.web = AnkiWebView(self, title="skim")
        self.web.set_bridge_command(self.bridge.handle, self)
        self.web.setPlaybackRequiresGesture(not get_config()["autoplay_audio"])
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.web)
        kit.glass(self)  # AnkiGlass's glass behind the window, if it's there
        # Cmd+= / Cmd+- / Cmd+0: the window's size, kept in the config.
        self._zoom = kit.zoom(self, self.web, read=lambda: get_config()["zoom_percent"],
                              write=lambda p: update_config(zoom_percent=p))

        self._loaded = False
        self._warmed = False
        self._warming = False
        self._shown_for_real = False
        self._dirty = False
        # All, read ahead before the window was ever shown (prime): its
        # search runs again when it opens, in case the cards changed.
        self._primed = False
        self._view = ViewState()
        # All, the first view in the bar: the last search or Stepwise's
        # cards (show_cards' arguments), and how many cards it found.
        self._all: dict | None = None
        self._all_count: int | None = None
        self._analyzer: tuple[tuple, Analyzer] | None = None
        self._shares: tuple[tuple, dict[str, float]] | None = None
        self._context_version = 0
        self._opener = None
        self._back_label: str | None = None
        self._pending: dict | None = None
        self._last_follow = 0.0
        self._follow_timer = QTimer(self)
        self._follow_timer.setSingleShot(True)
        qconnect(self._follow_timer.timeout, self._flush_follow)
        self._recount_timer = QTimer(self)
        self._recount_timer.setSingleShot(True)
        qconnect(self._recount_timer.timeout, self._recount)

    # --- host interface for Bridge -------------------------------------------

    @property
    def col(self):
        return mw.col

    def prepare(self, text: str) -> str:
        return mw.prepare_card_text_for_display(text)

    def hook(self, text: str, card, kind: str) -> str:
        return gui_hooks.card_will_show(text, card, kind)

    def body_class(self, ord_: int) -> str:
        return theme_manager.body_classes_for_card_ord(ord_)

    def view(self) -> dict:
        """The view for the page, with the bar's views: All, then the
        review's and the Today searches, with their last counts."""
        from . import api

        back = (self._back_label or self._opener.windowTitle()) if _alive(self._opener) else None
        out = self._view.as_dict(back)
        if "lens" in out:
            n = self._all_count
        else:
            out["lens"], n = api.ALL, len(self._view.ids)
        out["lenses"] = [[api.ALL, "All", n], *api.lens_counts()]
        out["fsrs"] = bool(mw.col.get_config("fsrs", False))
        return out

    def analyzer(self) -> Analyzer:
        """Reads the view's cards against its topic. Made once per topic
        (and again when settings or Stepwise's plan change), not per view:
        it caches every tag it reads, so the bar's views, which share a
        topic, share what it has read."""
        from . import api

        cfg = get_config()
        wait = cfg["wait_below_percent"] / 100
        done_at = cfg["system_done_percent"] / 100
        key = (tuple(self._view.topics), wait, done_at, self._context_version)
        if self._analyzer is None or self._analyzer[0] != key:
            an = Analyzer(self._view.topics, api.context(), wait, done_at)
            an.shares = self._system_shares(an)
            self._analyzer = (key, an)
        return self._analyzer[1]

    def _system_shares(self, an: Analyzer) -> dict[str, float]:
        """How much of each system is done, from every tag in the
        collection (about 0.1 s for an AnKing deck): kept until Stepwise's
        plan or pins change, not read again for every topic you move to."""
        key = (self._context_version, id(mw.col), tuple(an.pins), tuple(sorted(an.roots)))
        if self._shares is None or self._shares[0] != key:
            self._shares = (key, an.system_shares(mw.col.tags.all()))
        return self._shares[1]

    def ids(self) -> list[int]:
        return self._view.ids

    def hidden(self) -> set[int]:
        return self._view.hidden

    def review_lens(self, lens: str) -> dict:
        """The page switched views: the new view, for the bridge's reply."""
        from . import api

        api.set_review_lens(lens, push=False)
        return self.view()

    def reveal(self, cid: int) -> None:
        """The reviewer showed a card's answer: so does Skim."""
        self._view.hidden.discard(cid)
        self._view.side = "answer"
        self.push({"type": "reveal", "cid": cid})

    def context_changed(self) -> None:
        """Stepwise's plan changed (a topic queued or done): statuses and
        verdicts are read again."""
        self._context_version += 1
        if self.isVisible():
            self.push({"type": "retag"})
        else:
            self._dirty = True

    def frame_html(self) -> str:
        return frame.document(
            base_url=mw.serverURL(),
            night=theme_manager.night_mode,
            standard_css=self.web.standard_css(),
            body_class=theme_manager.body_class(reviewer=True),
            reviewer_html=mw.reviewer.revHtml(),
        )

    def layout(self) -> dict:
        saved = _profile().get(LAYOUT_KEY)
        return saved if isinstance(saved, dict) else {}

    def save_layout(self, layout: dict) -> None:
        _profile()[LAYOUT_KEY] = layout

    def run_search(self, query: str) -> dict:
        """A search typed in the window: it stops following whoever opened
        it, and is what Skim reopens on next time."""
        query = query.strip()
        _profile()[SEARCH_KEY] = query
        self._view.set(mw.col, search=query)
        self._remember_all(search=query)
        return self.view()

    def toggle_suspend(self, cids: list[int]) -> dict:
        """Suspend these cards, or unsuspend them if every one is (Toggle
        Suspend in Anki's browser, for a selection). Through Anki's own
        operation, so Edit → Undo takes it back and Anki's other windows hear
        of it. Skim is its initiator, so on_operation leaves it out: the page
        reads just these cards' rows again (`rows`), not every one's, and
        their card frames stay as they are (suspending doesn't change what a
        card shows)."""
        if not cids:
            return {}
        queues = mw.col.db.list(f"select queue from cards where id in {ids2str(cids)}")
        if not queues:
            return {}
        unsuspend = all(q == QUEUE_TYPE_SUSPENDED for q in queues)
        op = unsuspend_cards if unsuspend else suspend_cards
        op(parent=self, card_ids=cids).success(lambda _: self._rows_changed(cids)).run_in_background(initiator=self)
        return {"suspended": not unsuspend, "count": len(queues)}

    def _rows_changed(self, cids: list[int]) -> None:
        """Only these cards' rows changed (a suspend from the page)."""
        if self.isVisible():
            self.push({"type": "rows", "ids": cids})
        else:
            self._dirty = True

    def changed(self, changes) -> None:
        """A note was saved from the page (e): tell Anki, the way its own
        operations do, so Edit → Undo, the browser and the reviewer all hear
        of it. Skim is the one who did it (see api.on_operation), and its
        page reads the cards again by itself."""
        try:
            from aqt.operations import on_op_finished

            on_op_finished(mw, changes, self)
        except Exception:
            traceback.print_exc()

    def undo(self, redo: bool = False) -> dict:
        """u and Ctrl-r in the table: Anki's own Edit → Undo and Redo, so
        they take back whatever was done last, here or anywhere in Anki (an
        edit, a suspend, an answer). Says what it was, in Anki's words, or
        that there was nothing. Skim's page hears of the change as it does
        of any other (api.on_operation)."""
        from anki.errors import UndoEmpty
        from aqt.operations import on_op_finished

        try:
            out = mw.col.redo() if redo else mw.col.undo()
        except UndoEmpty:
            return {"empty": True}
        try:
            on_op_finished(mw, out, None)
        except Exception:
            traceback.print_exc()
        # What it was, in Anki's words ("Update Note undone"). The undo is
        # done by now: never let wording it fail the reply.
        name = getattr(out, "operation", "") or ""
        try:
            say = mw.col.tr.undo_action_redone if redo else mw.col.tr.undo_action_undone
            # Without the marks Anki puts round the name for mixed scripts.
            message = say(name).replace("\u2068", "").replace("\u2069", "")
        except Exception:
            traceback.print_exc()
            message = "Redone" if redo else "Undone"
        return {"message": message}

    def clipboard(self, mark_only: bool = False) -> dict:
        """The system's clipboard for the page to paste while editing: a
        copied picture included, which a web page can't always read
        itself. Read here, the way Anki's own editor does."""
        mime = QApplication.clipboard().mimeData()
        mark = notes.clipboard_mark(mime)
        if mark_only:
            return {"mark": mark}
        return {**notes.from_clipboard(mw.col, mime), "mark": mark}

    def flush(self) -> None:
        """Save an edit the page hasn't yet, before the page goes away (the
        profile closing, a reload). The page saves by itself moments after
        you stop typing and when the window hides, so this is for the last
        half second: ask it what's left, wait briefly, write it here."""
        if not self._loaded or mw.col is None:
            return
        got: list = []
        loop = QEventLoop()

        def done(result) -> None:
            got.append(result)
            loop.quit()

        try:
            self.web.evalWithCallback("window.skim && window.skim.take ? JSON.stringify(window.skim.take()) : ''", done)
            QTimer.singleShot(FLUSH_MS, loop.quit)
            loop.exec()
            if got and isinstance(got[0], str) and got[0].startswith("{"):
                self.bridge.handle(json.dumps({**json.loads(got[0]), "cmd": "save"}))
        except Exception:
            traceback.print_exc()

    def browse(self, cid: int) -> None:
        """Anki's browser, on Skim's search, with this card selected.

        The browser doesn't search straight away: it waits for its editor to
        save the note it shows (a beat later, even with none), then selects
        its first row unless what was selected is still in the list. So the
        card is selected once the editor has saved too, which is after that
        search: both wait in one queue."""
        if not cid:
            return
        search = self._view.search or f"cid:{cid}"
        browser = aqt.dialogs.open("Browser", mw, search=(search,))

        def select() -> None:
            try:
                browser.table.select_single_card(cid)
            except Exception:
                pass

        try:
            browser.editor.call_after_note_saved(select)
        except Exception:  # an Anki whose browser has no such editor
            select()

    def back(self, close: bool = False) -> None:
        """To the window that opened Skim; with `close` (q after e in a
        review), Skim closes first rather than staying open behind it."""
        if close:
            self.close()
        if _alive(self._opener):
            self._opener.raise_()
            self._opener.activateWindow()

    def close_window(self) -> None:
        self.close()

    def replay(self, cid: int, side: str) -> None:
        try:
            card = mw.col.get_card(cid)
        except Exception:
            return
        av_player.play_tags(card.question_av_tags() if side == "question" else card.answer_av_tags())

    def play(self, cid: int, tag: str) -> None:
        try:
            play_clicked_audio(tag, mw.col.get_card(cid))
        except Exception:
            pass

    def settings_saved(self, cfg: dict, changed: set) -> None:
        if changed & {"shortcut", "b_and_e"}:
            keys.apply(cfg)
        if "autoplay_audio" in changed:
            self.web.setPlaybackRequiresGesture(not cfg["autoplay_audio"])
        if "zoom_percent" in changed:
            self._zoom(cfg["zoom_percent"])
        # The reply carries the page's config, and the page reads the rows
        # again if either threshold changed.

    # --- what the window shows -------------------------------------------------

    def show_cards(self, *, search: str | None = None, card_ids=None, title: str | None = None,
                   source: str | None = None, topics=None, select: int | None = None,
                   ordered: bool = False, side: str | None = None, hidden=None, extra: dict | None = None,
                   opener=None, back_label: str | None = None, push: bool = True) -> None:
        """Show these cards; with neither a search nor ids, what showed last
        (or, the first time, the last search typed here or the default).
        Without `push`, the caller hands the view to the page."""
        if search is None and card_ids is None and not self._view.seq:
            search = self._saved_search()
        if search is not None or card_ids is not None:
            self._primed = False
            self._view.set(mw.col, search=search or "", ids=card_ids, title=title, source=source,
                           topics=topics, select=select, ordered=ordered, side=side, hidden=hidden, extra=extra)
            if "lens" not in self._view.extra:
                self._remember_all(search=search or "", card_ids=card_ids, title=title, source=source,
                                   topics=topics)
        if opener is not None and opener is not self:
            self._opener = opener
            self._back_label = back_label
        if push:
            self.push({"type": "view", "view": self.view()})

    @staticmethod
    def _saved_search() -> str:
        """The last search typed here, or the default one."""
        saved = _profile().get(SEARCH_KEY)
        # An empty search typed here is kept: it shows every card.
        return saved if isinstance(saved, str) else get_config()["default_search"]

    def _search_moved(self) -> bool:
        """Whether the view's search finds other cards now (some added, or
        another deck selected since it was read ahead)."""
        try:
            return cards.search(mw.col, self._view.search.strip() or "deck:*") != self._view.ids
        except Exception:
            return True

    def _remember_all(self, **view) -> None:
        self._all = view
        self._all_count = len(self._view.ids)

    def show_all(self, push: bool = True) -> None:
        """All: the last search, or what Stepwise handed over, as it was
        before you picked another view in the bar."""
        if self._primed:
            self._primed = False
            if self._search_moved():
                self.show_cards(search=self._view.search, push=push)
                return
        if "lens" not in self._view.extra:
            self.show_cards(push=push)
        else:
            self.show_cards(**(self._all or {"search": self._saved_search()}), push=push)

    def recount_soon(self) -> None:
        """Count the bar's views once things settle: RECOUNT_DELAY_MS after
        the window opens or the last switch."""
        self._recount_timer.start(RECOUNT_DELAY_MS)

    def _recount(self) -> None:
        """Count the bar's views (see api.recount), and All if it hasn't
        shown yet; the page gets the counts on their own."""
        from . import api

        if not self.isVisible():
            return
        api.recount()
        if self._all_count is None:
            scratch = ViewState()
            scratch.set(mw.col, search=self._saved_search())
            self._all_count = len(scratch.ids)
        self.push({"type": "lenses", "seq": self._view.seq, "lenses": self.view()["lenses"]})

    def following(self, source: str) -> bool:
        return self.isVisible() and self._view.source == source

    def follow(self, **view) -> None:
        """Show another set of cards without taking focus, at most every
        FOLLOW_EVERY seconds (the latest wins)."""
        self._pending = view
        if self._follow_timer.isActive():
            return
        wait = FOLLOW_EVERY - (time.monotonic() - self._last_follow)
        if wait <= 0:
            self._flush_follow()
        else:
            self._follow_timer.start(int(wait * 1000) + 1)

    def _flush_follow(self) -> None:
        view, self._pending = self._pending, None
        if view is not None:
            self._last_follow = time.monotonic()
            self.show_cards(**view)

    def present(self, focus: bool = True) -> None:
        self._warm_hide()  # opened mid-warm: shown for real
        if not self._loaded:
            self.load()
        # The first real show after the off-screen one (_warm_show) starts
        # transparent: macOS would show that show's last frame for a moment.
        # Visible once the page has drawn what it's on now.
        fade = self._warmed and not self._shown_for_real and not self.isVisible()
        self._shown_for_real = True
        if fade:
            self.setWindowOpacity(0.0)
        self.show()
        if fade:
            self.web.evalWithCallback(
                "0", lambda _: QTimer.singleShot(REVEAL_MS, lambda: self.setWindowOpacity(1.0)))
            QTimer.singleShot(REVEAL_MAX_MS, lambda: self.setWindowOpacity(1.0))
        self.recount_soon()
        if focus:
            self.raise_()
            self.activateWindow()
            self.web.setFocus()

    # --- page ------------------------------------------------------------------

    def prime(self) -> None:
        """Load the page, hidden, on what it would open on (All), so its
        first cards are drawn and its rows read before you ask (see
        api.prewarm). Never for a window that's been shown."""
        if self._loaded or self.isVisible():
            return
        if not self._view.seq:
            self.show_cards(push=False)
            self._primed = True
        self.load()
        QTimer.singleShot(WARM_SHOW_MS, self._warm_show)

    def _warm_show(self) -> None:
        """Show the window once where nothing is drawn on screen, then hide
        it: macOS makes a window's native surface on its first show, which
        made the first open (an e in a review, mostly) about 0.25 s slower
        than the rest. Never while it's really shown."""
        if self._warmed or self.isVisible() or not self._loaded:
            return
        self._warmed = True
        dont = Qt.WidgetAttribute.WA_DontShowOnScreen
        self._warming = True
        self.setAttribute(dont, True)
        # Blank while it's up: macOS keeps the window's last frame and shows
        # it on the next real show, and that mustn't be the card list (e in
        # a review would flash it before the editor).
        self.web.eval("document.documentElement.classList.add('skim-warm')")
        try:
            self.show()
            QTimer.singleShot(WARM_HOLD_MS, self._warm_hide)
        except Exception:
            self._warm_hide()

    def _warm_hide(self) -> None:
        if self._warming:
            self.hide()
            self.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)
            self._warming = False
            self.web.eval("document.documentElement.classList.remove('skim-warm')")

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        self.web.stdHtml(
            '<div id="root"></div>',
            css=[asset_url("skim.css")],
            js=[asset_url("skim.js")],
            context=self,
        )

    def reload(self) -> None:
        """Theme changed: the card frames are rebuilt with the new colours."""
        if self._loaded:
            self.flush()
            # e from a review asked for the editor once, not on every load.
            self._view.extra.pop("edit", None)
            self._view.extra.pop("note", None)
            self._loaded = False
            self.load()

    def push_then(self, event: dict, after) -> None:
        """Push, then call `after` once the page has taken it (at once if
        the page isn't loaded: it reads the view as it boots)."""
        if not self._loaded:
            after()
            return
        self.web.evalWithCallback(f"window.skim && window.skim.push({json.dumps(event)});", lambda _: after())

    def push(self, event: dict) -> None:
        if self._loaded:
            self.web.eval(f"window.skim && window.skim.push({json.dumps(event)});")

    def on_operation(self, changes) -> None:
        if any(getattr(changes, k, False) for k in ("card", "note_text", "notetype")):
            if self.isVisible():
                self.push({"type": "changed"})
            else:
                self._dirty = True

    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        if self._warming:
            return
        if self._dirty:
            self._dirty = False
            self.push({"type": "changed"})
        self.push({"type": "shown", "back": self.view()["back"]})

    def closeEvent(self, ev) -> None:
        saveGeom(self, GEOM_KEY)
        self.push({"type": "hidden"})
        super().closeEvent(ev)

    def keyPressEvent(self, ev) -> None:
        # The page handles keys (Esc closes from there); don't let the
        # dialog close on an Esc the page didn't take.
        if ev.key() == Qt.Key.Key_Escape:
            ev.accept()
            return
        super().keyPressEvent(ev)

    def cleanup(self) -> None:
        self._follow_timer.stop()
        self._recount_timer.stop()
        self.web.cleanup()
