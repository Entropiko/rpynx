# -*- coding: utf-8 -*-
"""Bridge from the loader's controller mapping engine to Ren'Py.

The C engine (_rslnx, platform/input) reads the Switch controllers and turns
physical buttons into logical actions using the user's mapping. This module
turns those actions into Ren'Py events, on Ren'Py's own thread:

- Most actions become Ren'Py *pad controls* posted through Ren'Py's
  controller.post_event(), so the game's config.pad_bindings decide what they
  do, exactly as with a real gamepad. (Confirm = "a", Back = "b", ...)
- Actions Ren'Py has no pad binding for become named events: hold-to-skip
  and auto-forward use Ren'Py's own "skip" and "toggle_afm" events; history,
  quick menu and the loader overlay use rsl_* events handled by a Keymap
  added to the underlay.
- The virtual cursor moves Ren'Py's mouse (draw.set_mouse_pos), so hover,
  focus and mouse/keyboard mode switching are Ren'Py's normal behaviour.
  Switch SDL draws no hardware cursor, so a software cursor is installed.

Ren'Py's own SDL game-controller support is disabled; otherwise every press
would arrive twice (and with SDL's position-based A/B naming).

The other boot modules hold the rest: rsl_focus (which button is selected),
rsl_keyboard (text fields), rsl_compat (fixes some games need) and rsl_diag
(save/load lines for hardware tests).
"""
from __future__ import print_function
import sys
import time

import renpy
import renpy.display.controller
try:
    import renpy.pygame as pygame
    import renpy.pygame.event
    import renpy.pygame.key
except ImportError:
    import pygame_sdl2 as pygame
    import pygame_sdl2.event
    import pygame_sdl2.key

import _rslnx
import rsl_compat
import rsl_diag
import rsl_focus
import rsl_keyboard
from rsl_locale import tr

_monotonic = getattr(time, "monotonic", getattr(_rslnx, "monotonic", time.time))

# Logical action -> Ren'Py pad control name (see config.pad_bindings).
PAD = {
    "confirm": "a",
    "back": "b",
    "hide_ui": "y",
    "rollback": "leftshoulder",
    "rollforward": "rightshoulder",
    "game_menu": "start",
    "up": "dpup",
    "down": "dpdown",
    "left": "dpleft",
    "right": "dpright",
}

# Logical action -> named event handled by the underlay Keymap below.
NAMED = {
    "history": "rsl_history",
    "auto": "toggle_afm",
    "quick_menu": "rsl_quick_menu",
    "overlay": "rsl_overlay",
}

DOWN, UP, REPEAT, EMERGENCY = 0, 1, 2, 3

_orig_poll = pygame.event.poll
_orig_wait = pygame.event.wait
_mouse_button = False


def _show_history():
    if renpy.exports.has_screen("history"):
        return renpy.exports.run(renpy.store.ShowMenu("history"))
    renpy.exports.notify(tr("This game has no history screen."))


def _toggle_quick_menu():
    store = renpy.store
    if hasattr(store, "quick_menu"):
        store.quick_menu = not store.quick_menu
        renpy.exports.restart_interaction()


def _overlay():
    # ponytail: the in-game loader overlay (remap/test/settings) is Milestone 6.
    renpy.exports.notify(tr("Loader overlay is unavailable."))


def _setup_display():
    """Runs from Interface.start(), once the game's config exists."""
    config = renpy.config
    rsl_diag.install()
    _install_touch_cursor()
    rsl_focus.install()
    rsl_compat.install_display()
    # Ren'Py also matches these names against ordinary key/mouse events, and
    # a name missing from config.keymap is parsed as a key specifier (error).
    for name in NAMED.values():
        config.keymap.setdefault(name, [])
    underlay = [i for i in config.underlay if not getattr(i, "_rsl", False)]
    keymap = renpy.display.behavior.Keymap(
        rsl_history=_show_history,
        rsl_quick_menu=_toggle_quick_menu,
        rsl_overlay=_overlay,
    )
    keymap._rsl = True
    underlay.append(keymap)
    config.underlay[:] = underlay

    if _rslnx.cursor_visible() and config.mouse_displayable is None:
        image = "_rsl_cursor.png"
        if config.mouse and config.mouse.get("default"):
            image, hx, hy = config.mouse["default"][0][:3]
        else:
            hx, hy = 4, 3   # the arrow's tip: HOTSPOT in runtime/renpy/make_cursor.py
        # The error screen for a game with parse errors starts before the store was
        # built; MouseDisplayable is not in it yet (katawa-shoujo, rpycdec's broken
        # output). The cursor can be skipped there.
        mouse = getattr(renpy.store, "MouseDisplayable", None)
        if mouse is not None:
            config.mouse_displayable = mouse(image, hx, hy)

    # No cursor until the stick moves it (it sat in a corner, hardware run 15).
    if renpy.display.interface is not None:
        renpy.display.interface.hide_mouse()


def _post_mouse_button(down):
    global _mouse_button
    if down == _mouse_button:
        return
    _mouse_button = down
    kind = pygame.MOUSEBUTTONDOWN if down else pygame.MOUSEBUTTONUP
    pygame.event.post(pygame.event.Event(kind, pos=pygame.mouse.get_pos(), button=1))


def step():
    """Read the controllers once and post the resulting Ren'Py events.
    Returns True if there was any controller activity."""
    global _touch_pointer
    interface = renpy.display.interface
    if interface is None or not interface.started:
        return False
    rsl_diag.report_load()

    events, cx, cy, moved = _rslnx.input_poll()
    for kind, action in events:
        if kind == EMERGENCY:
            renpy.exports.notify(tr("Controls reset to default and saved."))
        elif action in PAD:
            if kind == DOWN:
                interface.hide_mouse()   # buttons and D-pad: no cursor until the stick moves
                if rsl_keyboard.text_field_press(action):
                    continue
            # B goes back in-game, like the games' own "Back" (Rollback) buttons;
            # in menus it still closes the menu (Ren'Py binds pad B to game_menu).
            pad = PAD["rollback"] if action == "back" and not renpy.store._menu else PAD[action]
            if kind == UP:
                renpy.display.controller.post_event(pad, "release", False)
            else:
                renpy.display.controller.post_event(pad, "press", kind == REPEAT)
        elif action == "skip":
            if kind != REPEAT:
                renpy.exports.queue_event("skip", up=(kind == UP))
        elif action == "click":
            if kind != REPEAT:
                _post_mouse_button(kind == DOWN)
        elif action in NAMED and kind == DOWN:
            if action == "history" and rsl_keyboard.text_field_press("history"):
                continue
            renpy.exports.queue_event(NAMED[action])

    if moved:
        _touch_pointer = False   # Ren'Py may take the warp's MOUSEMOTION with event.get()
    if moved and renpy.display.draw is not None:
        renpy.display.draw.set_mouse_pos(cx * renpy.config.screen_width, cy * renpy.config.screen_height)
    rsl_focus.focus_first_button(moved)
    if rsl_keyboard.pending:
        rsl_keyboard.open_keyboard()
    return bool(events) or bool(moved)


# The last mouse event came from the touchscreen (SDL marks those touch=True): no
# cursor then, a finger needs none (user request). The right stick brings it back.
_touch_pointer = False


def _note_pointer(ev):
    global _touch_pointer
    if ev.type in (pygame.MOUSEMOTION, pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP):
        _touch_pointer = getattr(ev, "touch", False)
    return ev


def _is_mouse_visible(self):
    return not _touch_pointer and _orig_is_mouse_visible(self)


_orig_is_mouse_visible = None


def _install_touch_cursor():
    """Runs from _setup_display: renpy.display.core is not imported yet when this loads.
    Both the software cursor (MouseDisplayable) and the hardware one ask this method."""
    global _orig_is_mouse_visible
    Interface = renpy.display.core.Interface
    if Interface.is_mouse_visible is not _is_mouse_visible:
        _orig_is_mouse_visible = Interface.is_mouse_visible
        Interface.is_mouse_visible = _is_mouse_visible


def poll():
    step()
    return _note_pointer(_orig_poll())


# Ren'Py blocks in wait() when idle. Read the controllers every 16 ms while
# they are in use, every 33 ms after 2 s without input (less wake-ups, less
# heat; at most ~33 ms extra latency on the first press).
ACTIVE_MS, IDLE_MS, IDLE_AFTER = 16, 33, 2.0
_last_activity = 0.0


def wait():
    global _last_activity
    while True:
        now = _monotonic()
        if step():
            _last_activity = now
        ev = _orig_poll()
        if ev.type != pygame.NOEVENT:
            return _note_pointer(ev)
        # _rslnx.wait_event releases the GIL while SDL waits.
        _rslnx.wait_event(ACTIVE_MS if now - _last_activity < IDLE_AFTER else IDLE_MS)


def install():
    renpy.display.controller.init = _setup_display
    pygame.event.poll = poll
    pygame.event.wait = wait

    # renpy.ast/exports cannot be imported before renpy.import_all() (no
    # renpy.object yet). post_import() runs after import_all() and again after
    # every reload_all(), which restores the modules from a backup.
    post_import = renpy.post_import

    def post_import_with_compat():
        post_import()
        if sys.version_info[0] >= 3:
            rsl_compat.install_language()
            rsl_compat.install_analysis_cache_check()
            rsl_compat.install_py2_compat()
        rsl_compat.install_noop_rpy_write_guard()
        rsl_compat.install_archive_listdir()   # before the game's init blocks list folders
        rsl_keyboard.install()

    renpy.post_import = post_import_with_compat
```[cite: 14]

### `runtime/renpy/boot/rsl_keyboard.py`

```python
# -*- coding: utf-8 -*-
"""Text fields and the Switch keyboard, for rsl_bridge.

A text field opens the full Switch keyboard (its own text box shows what is
typed); OK puts the text into the field, Cancel leaves it, and neither moves
on: the player does (runs 14-16).
"""
import time
import weakref

import renpy
try:
    import renpy.pygame as pygame
    import renpy.pygame.key
except ImportError:
    import pygame_sdl2 as pygame
    import pygame_sdl2.key

import _rslnx

_monotonic = getattr(time, "monotonic", getattr(_rslnx, "monotonic", time.time))

# The text field last drawn as editable (Ren'Py keeps no reference to it; an
# Input without a value, such as renpy.input()'s, is not in behavior.inputs).
_last_input = None
pending = False           # a text field appeared: open the keyboard for it (rsl_bridge.step)
_closed_at = -1.0         # when the keyboard last closed (monotonic)


def active_input():
    i = _last_input and _last_input()
    if i is None or not i.editable or renpy.display.interface.text_rect is None:
        return None
    return i


def _finishes_on_enter(i):
    return i.action is not None or (i.value is None and not i.changed) or getattr(i.value, "returnable", False)


def open_keyboard():
    """The full Switch keyboard for the active text field: its own text box shows
    what is typed, starting from the field's text. OK puts the text into the
    field, Cancel leaves it; neither moves on, the player does (run 16)."""
    global pending, _closed_at
    pending = False
    i = active_input()
    if i is None:
        return
    text = _rslnx.keyboard(i.content, "", i.length or 0)
    _closed_at = _monotonic()
    if text is not None:
        i.caret_pos = len(text)
        i.update_text(text, True)


def text_field_press(action):
    """Called on a button press; True if a text field took it.
    - Right after the keyboard closes, the press that closed it is dropped.
    - Y, or A with no button selected, opens the keyboard again.
    - X (hide_ui), and the physical Y button (the history action) on a screen
      with buttons, submit a field that would finish on Enter, so a game's
      input screen with focusable buttons but no reachable OK cannot reopen
      the keyboard forever (2026-11-30: SYL's name screens; the Y wiring added
      2026-12-02 - the first build keyed on hide_ui only, which the physical
      Y button never delivers: it maps to the history action). A's reopen
      role stays. Anywhere else, Y still opens history.
    - A on a screen with no buttons at all presses Enter, because A cannot
      submit a Ren'Py input (input_enter is K_RETURN only)."""
    if action not in ("confirm", "back", "hide_ui", "history") or active_input() is None:
        return False
    if _monotonic() - _closed_at < 0.5:
        return True
    focus = renpy.display.focus
    buttons = [f for f in focus.focus_list if f.x is not None and f.widget.style.keyboard_focus]
    if action == "back" or (action == "confirm" and focus.get_focused() is not None):
        return False
    if _finishes_on_enter(active_input()) and (
            action == "hide_ui" or (action == "history" and buttons)):
        for kind in (pygame.KEYDOWN, pygame.KEYUP):
            pygame.event.post(pygame.event.Event(kind, key=pygame.K_RETURN, mod=0, scancode=40,
                                                 unicode="\r", repeat=False))
        return True
    if action == "history":
        return False   # not the dead-end class: Y still opens history
    if action == "confirm" and not buttons and _finishes_on_enter(active_input()):
        for kind in (pygame.KEYDOWN, pygame.KEYUP):
            pygame.event.post(pygame.event.Event(kind, key=pygame.K_RETURN, mod=0, scancode=40,
                                                 unicode="\r", repeat=False))
    else:
        open_keyboard()
    return True


def install():
    """Ren'Py 8.5.3 starts a screen keyboard again on every redraw while SDL
    reports one as supported but not shown. That suits Android; on the Switch
    SDL's inline keyboard reappeared as soon as it closed (run 14), and it has
    no text box (run 16). Ren'Py's start_text_input now only asks for the full
    keyboard once per field; SDL's inline one is never shown."""
    key = pygame.key
    key.has_screen_keyboard_support = lambda: False

    def start_text_input():
        global pending
        pending = True

    key.start_text_input = start_text_input
    key.stop_text_input = lambda: None

    Input = renpy.display.behavior.Input
    render = Input.render

    def input_render(self, *args, **kwargs):
        global _last_input
        if self.editable:
            _last_input = weakref.ref(self)
        return render(self, *args, **kwargs)

    Input.render = input_render
```[cite: 15]

### `tests/integration/renpy_desktop/compat.sh`

```bash
#!/bin/bash
# Ren'Py compat fixes in the boot modules (rsl_*.py), on synthetic games (no game content):
#  langcompat  a 7.5.3 game's gui value set in `init python` survives Ren'Py
#              8.5.3's language change (plain 8.5.3 resets it; hardware run 13)
#  input       renpy.input() with the full Switch keyboard (emulated by the
#  inputname   _rslnx mock): it opens once, its text replaces the field's, and
#              nothing moves on until the player presses a button (runs 14-16)
#  inputbuttons a SYL-like name screen: focusable buttons but no reachable OK;
#              A reopens the keyboard, X/Y submit the field (2026-11-30)
#  cards       on a screen of cards the first is selected at once; D-pad + A picks
#              another (Forbidden Fantasy's outfit screen, run 16)
#  pause       a pause with only the quick menu up: A continues it
#  overlays    Forbidden Fantasy's debug_screen + overlay quick menu: Back is never
#              selected for the player (run 18)
#  menufocus   the main menu's first button is selected and the cursor hidden (runs 14-15)
#  links       a website link and a "open folder" button show a notice with OK (run 24)
#  stacked     buttons whose boxes overlap: D-pad down goes to the next one, not past
#              it (Forbidden Fantasy's main menu, run 24)
# Needs build/test/sdk from tests/integration/renpy_desktop/run.sh.
# usage (host): tests/integration/renpy_desktop/compat.sh
set -euo pipefail
cd "$(dirname "$0")/../../.."
exec docker run --rm --network none -v "$PWD":/src -w /src rsl-test:2 bash -c '
set -euo pipefail
S=build/test/sdk P=build/test/sdk/lib/py3-linux-aarch64/python O=build/test/compat-out
rm -rf $O && mkdir -p $O && cp -R tests/integration/renpy_desktop/compat-games/. $O/
cp runtime/renpy/boot/*.py tests/integration/renpy_desktop/{_rslnx,scenario,horizon_sim}.py $S/
export SDL_AUDIODRIVER=dummy RENPY_RENDERER=gles2 RSL_SCENARIO=0
run() {  # run <result name> <game> plain|bridge [timeout]
    rm -f $O/$1.txt $O/$1.kbd
    local t=${4:-60}
    if [ $3 = plain ]; then set -- $1 $2 $S/renpy.py /src/$O/$2 run
    else set -- $1 $2 $S/horizon_sim.py $S/switch_main.py /src/$O/$2 run --savedir /src/$O/$2-saves; fi
    RSL_KEYBOARD_LOG=/src/$O/$1.kbd RSL_LOGDIR=/src/$O/$2-logs RSL_RESULT=/src/$O/$1.txt \
        timeout $t xvfb-run -a $P "${@:3}" >/dev/null 2>&1 || true
    printf "%s keyboard opened %s time(s)" "$(cat $O/$1.txt 2>/dev/null || echo "(no result)")" \
        "$(grep -c open $O/$1.kbd 2>/dev/null || echo 0)"
}
fails=0
check() {  # check <label> <text> <must contain>
    case "$2" in *"$3"*) echo "PASS $1: $2";; *) echo "FAIL $1: $2"; fails=$((fails+1));; esac
}
check "plain 8.5.3 resets the 7.x gui value (repro)" "$(run lang-plain langcompat plain)" "after=0"
check "bridge keeps the 7.x gui value" "$(run lang-bridge langcompat bridge)" "before=40 after=40"
check "renpy.input: typed text stays, nothing moves on by itself" \
    "$(RSL_FAKE_KEYBOARD=type:Nina run input-wait input bridge 12)" "(no result) keyboard opened 1 time"
check "renpy.input: A on a screen without buttons finishes it" \
    "$(RSL_FAKE_KEYBOARD=type:Nina RSL_TAPS=3:confirm run input-a input bridge)" "name='"'"'Nina'"'"' keyboard opened 1 time"
check "name screen: typed text stays, nothing moves on by itself" \
    "$(RSL_FAKE_KEYBOARD=type:Nina run name-wait inputname bridge 12)" "(no result) keyboard opened 1 time"
check "name screen: A with nothing selected reopens the keyboard; D-pad + A on OK" \
    "$(RSL_FAKE_KEYBOARD=type:Nina RSL_TAPS=2:confirm,4:down,5:confirm run name-ok inputname bridge)" "name='"'"'Nina'"'"' keyboard opened 2 time"
check "name screen: Cancel keeps the default" \
    "$(RSL_FAKE_KEYBOARD=cancel RSL_TAPS=3:down,4:confirm run name-cancel inputname bridge)" "name='"'"'Syd'"'"' keyboard opened 1 time"
check "name screen with inert buttons: A reopens (dead-end repro)" \
    "$(RSL_FAKE_KEYBOARD=type:Nina RSL_TAPS=2:confirm run inputbtn-a inputbuttons bridge 12)" "(no result) keyboard opened 2 time"
check "name screen with inert buttons: X (hide_ui) submits the field" \
    "$(RSL_FAKE_KEYBOARD=type:Nina RSL_TAPS=2:confirm,4:hide_ui run inputbtn-y inputbuttons bridge 12)" "name='"'"'Nina'"'"' keyboard opened 2 time"
check "name screen with inert buttons: Y (history role) submits the field" \
    "$(RSL_FAKE_KEYBOARD=type:Nina RSL_TAPS=2:confirm,4:history run inputbtn-y inputbuttons bridge 12)" "name='"'"'Nina'"'"' keyboard opened 2 time"
check "outfit cards: the first card is selected at once, A picks it" \
    "$(RSL_TAPS=3:confirm run cards-a cards bridge)" "picked='"'"'Elven Archer'"'"'"
check "outfit cards: D-pad right then A picks the second card" \
    "$(RSL_TAPS=2:right,4:confirm run cards cards bridge)" "picked='"'"'Hermes Blessing'"'"'"
check "a pause with only the quick menu: A continues, no Back" \
    "$(RSL_TAPS=3:confirm run pause pause bridge)" "continued"
check "FF-like overlays: A advances dialogue, never the quick menu Back" \
    "$(RSL_PART=dialogue RSL_TAPS=4:confirm run ov-dialogue overlays bridge)" "advanced"
check "FF-like overlays: A picks the first card, not the quick menu Back" \
    "$(RSL_PART=cards RSL_TAPS=3:confirm run ov-cards overlays bridge)" "picked Elven Archer"
check "overlapping buttons: D-pad down reaches the next one" \
    "$(RSL_TAPS=2:down,4:confirm run stacked stacked bridge)" "picked='"'"'Continue'"'"'"
check "overlapping buttons: down twice reaches the third" \
    "$(RSL_TAPS=2:down,3:down,5:confirm run stacked2 stacked bridge)" "picked='"'"'Supporter Content'"'"'"
check "website link and folder button: notice with OK selected, OK closes it" \
    "$(RSL_TAPS=2:confirm,4:confirm,5:down,6:confirm,8:confirm run links links bridge)" \
    "seen=['"'"'hidden'"'"', '"'"'shown, OK selected'"'"', '"'"'hidden'"'"', '"'"'shown, OK selected'"'"', '"'"'hidden'"'"']"
menu_plain=$(run menu-plain menufocus plain)
menu_bridge=$(run menu-bridge menufocus bridge)
check "plain 8.5.3 main menu starts unfocused, mouse shown (repro)" "$menu_plain" "focused=None mouse=True"
check "bridge selects the first main menu button, cursor hidden" "$menu_bridge" "focused='"'"'First'"'"' mouse=False"
echo "$fails failed"
exit $fails
'
```[cite: 16]
