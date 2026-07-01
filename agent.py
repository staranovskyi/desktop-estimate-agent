# agent.py — single entry point for driving a legacy desktop estimating
# application from free-form commands.
#
# Architecture (built to grow into multi-step chains):
#   CORE        choose the window ONCE, then a REPL loop reads commands.
#   ROUTER      turns a command into a PLAN = list of steps. Local keyword
#               routing first (free, instant); one text API call only if unsure.
#   HANDLERS    one function per action, registered via @register("name").
#               Each handler owns ITS OWN safeguards. The core never decides
#               how dangerous an action is, only the handler knows.
#   EXECUTOR    runs the plan's steps in order, sharing one Context. A failed
#               step aborts the rest of the chain.
#
# Adding a new action = write one @register("...") function. Do not touch core.
#
# Safety: menu-open is reversible and needs no confirmation. Anything that
# WRITES a value or presses Apply/Save must confirm in the console inside its
# own handler before acting, and only ever on a test copy of the estimate.

import os
import io
import re
import csv
import json
import time
import base64
import hashlib
import urllib.request
from dataclasses import dataclass, field
from pywinauto import Desktop
from pywinauto.keyboard import send_keys

# ============================ CONFIG =========================================
MODEL = "claude-sonnet-4-6"
API_URL = "https://api.anthropic.com/v1/messages"
PAUSE = 0.3              # seconds between key presses / after focus
MAX_QUERIES = 12         # vision-search: hard cap on API calls per row search
REVERSAL_LIMIT = 2       # vision-search: model direction flips => oscillation
SEARCH_FROM_TOP = False  # vision-search: jump to top then scan down (needs ^HOME)
AUTO_OPEN = False        # find_row: open the row without console confirmation
MENU_WAIT = 0.5          # menu: wait for a submenu to render before next level
AUTO_SELECT = False      # path steps that toggle a setting or press a commit
                         # button: False = confirm in console first; True = no ask.
CODES_FILE = "codes.json"   # reference codes for the check_codes audit
CHECK_MAX_PAGES = 40        # check_codes: hard cap on scroll pages (= vision calls)
CHECK_FROM_TOP = True       # check_codes: jump to the top before scrolling down
ADD_CONFIRM = False         # add_element: ask yes/no before each insert
ADD_NDI_HOTKEY = "%+{F2}"   # add_element: Alt+Shift+F2 opens the reference dialog
ADD_WAIT = 0.6              # add_element: wait for the reference window / search

# ---- Target application UI labels -------------------------------------------
# On-screen control names the agent searches for, centralized as named
# selector constants.
UI_WINDOW_HINT = "Estimator"                # main window title contains this
UI_REF_HINTS   = ("Reference", "Catalog")   # reference-dialog window titles
UI_TAB_SEARCH  = "Search"                   # "Search" tab in the reference dialog
UI_TAB_FOUND   = "Found"                     # "Found" tab in the reference dialog
UI_BTN_FIND    = "Find (step)"              # "Find (step)" button
UI_FIELD_QUERY = "Code / Part"              # code input field (found by geometry)
# Button captions that COMMIT or DESTROY state:
COMMIT_WORDS = ("save", "apply", "delete", "remove", "accept")

try:
    import audit
except Exception:
    audit = None             # check_codes will report the module is missing

# ============================ TYPES ==========================================
@dataclass
class Step:
    action: str
    params: dict = field(default_factory=dict)

@dataclass
class Context:
    win: object                      # the chosen application window
    state: dict = field(default_factory=dict)   # shared scratch for chains

@dataclass
class StepResult:
    ok: bool
    reason: str
    data: object = None

# ============================ REGISTRY =======================================
REGISTRY = {}

def register(name):
    def deco(fn):
        REGISTRY[name] = fn
        return fn
    return deco

# ============================ SHARED UTILITIES ===============================
def choose_window():
    windows = Desktop(backend="uia").windows()
    matches = [w for w in windows if UI_WINDOW_HINT in (w.window_text() or "")]
    if not matches:
        print("No application window found.")
        return None
    if len(matches) == 1:
        print("Using window:", repr(matches[0].window_text()))
        return matches[0]
    print("Choose a window:\n")
    for i, w in enumerate(matches, 1):
        print(f"  [{i}] {w.window_text()!r}")
    while True:
        a = input("\nWindow number (q to quit): ").strip()
        if a.lower() == "q":
            return None
        if a.isdigit() and 1 <= int(a) <= len(matches):
            chosen = matches[int(a) - 1]
            print("Selected:", repr(chosen.window_text()))
            return chosen
        print("  Invalid number.")

def focus(win):
    """Bring the window to the foreground (also re-claims focus after a console
    input(), which otherwise steals it and sends our keystrokes to the shell)."""
    win.set_focus()
    time.sleep(PAUSE)

def capture(win, tag):
    """Capture the window, save cap_<tag>.png, return (b64, sha1-of-bytes)."""
    img = win.capture_as_image()
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()
    with open(f"cap_{tag}.png", "wb") as f:
        f.write(raw)
    return base64.b64encode(raw).decode("ascii"), hashlib.sha1(raw).hexdigest()

def _api_call(body):
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return "ERROR: ANTHROPIC_API_KEY is not set."
    req = urllib.request.Request(
        API_URL, data=json.dumps(body).encode("utf-8"),
        headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        parts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
        return " ".join(parts).strip()
    except urllib.error.HTTPError as e:
        try:
            return f"ERROR HTTP {e.code}: {e.read().decode('utf-8')}"
        except Exception:
            return f"ERROR HTTP {e.code}"
    except Exception as e:
        return f"ERROR: {e}"

def ask_text(prompt):
    """Text-only model call (routing, query interpretation)."""
    return _api_call({"model": MODEL, "max_tokens": 400,
                      "messages": [{"role": "user", "content": prompt}]})

def ask_vision(img_b64, target):
    """Image + text call: locate the blue row vs the target."""
    prompt = (
        "This is a screenshot of a construction-estimate list. "
        "Exactly one row is highlighted (selected) in blue. "
        f"The user wants to select the row whose name contains: \"{target}\".\n"
        "Count how many rows the selection must move, and in which direction, "
        "from the CURRENT blue row to the TARGET row.\n"
        "Answer strictly on ONE line in this exact format:\n"
        "VISIBLE=yes|no ; DIRECTION=up|down|none ; STEPS=<integer> ; SELECTED=<current row text>\n"
        "Rules:\n"
        "- If the target row is visible: VISIBLE=yes, DIRECTION=up|down, "
        "STEPS=exact rows to move (0 if already selected).\n"
        "- If NOT visible: VISIBLE=no, DIRECTION=down, STEPS=10.\n"
        "- Count carefully; do not guess if visible."
    )
    body = {"model": MODEL, "max_tokens": 300,
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64",
                 "media_type": "image/png", "data": img_b64}},
                {"type": "text", "text": prompt}]}]}
    return _api_call(body)

def parse_vision(answer):
    """(visible, direction, steps, selected) from the one-line vision answer."""
    visible, direction, steps, selected = "no", "down", 0, ""
    raw = answer
    m = raw.upper().find("SELECTED=")
    if m != -1:
        selected = raw[m + len("SELECTED="):].strip()
        raw = raw[:m]
    for part in raw.split(";"):
        p = part.strip().lower()
        if p.startswith("visible="):
            visible = p.split("=", 1)[1].strip()
        elif p.startswith("direction="):
            direction = p.split("=", 1)[1].strip()
        elif p.startswith("steps="):
            d = "".join(ch for ch in p.split("=", 1)[1] if ch.isdigit())
            steps = int(d) if d else 0
    return visible, direction, steps, selected

def looks_wrong_window(answer, selected):
    low = answer.lower()
    return ("not showing" in low or "cannot see any" in low
            or "not an estimate" in low or selected.strip().lower() == "unknown")

# ---- local param extraction (no API) ----------------------------------------
def _strip_prefixes(text, prefixes):
    t = text.strip()
    changed = True
    while changed:
        changed = False
        low = t.lower()
        for p in prefixes:
            if low.startswith(p):
                t = t[len(p):].lstrip(" ,:;-«»\"'").strip()
                changed = True
                break
    return t

def extract_menu_name(text):
    pre = ["click on", "press on", "tap on",
           "click", "press", "tap",
           "open menu", "open item", "select menu", "choose menu",
           "go into", "go to", "enter", "navigate into", "navigate to",
           "open", "select", "choose"]
    t = _strip_prefixes(text.strip().strip('"\'«»'), pre)
    return t.strip('"\'«»').strip()

def parse_menu_path(text):
    """Split a command into an ordered menu path. Splits on commas / arrows /
    'then' / 'next' and before navigate-into verbs, so a single command can name
    a whole path from the top menu down to the final item."""
    parts = re.split(r"[;,]|→|->|\bthen\b|\bnext\b", text.strip(), flags=re.IGNORECASE)
    path = []
    for p in parts:
        for sp in re.split(r"(?<=\S)\s+(?=(?:go to|go into|enter|navigate)\b)", p, flags=re.IGNORECASE):
            name = extract_menu_name(sp)
            if name:
                path.append(name)
    return path

def parse_row_command(text):
    """(target, want_open) locally. 'open' if the word 'open' is present."""
    low = text.lower()
    want_open = "open" in low
    t = text.strip()
    idx = t.lower().find("open")
    if idx != -1:
        head = t[:idx].rstrip()
        for conn in (" and", ","):
            if head.lower().endswith(conn):
                head = head[: len(head) - len(conn)].rstrip()
                break
        t = head
    pre = ["find the row", "find row", "go to the row", "go to row",
           "show the row", "show row", "find me", "find", "show", "please"]
    t = _strip_prefixes(t, pre)
    return (t.strip() or text.strip(), want_open)

def parse_add_command(text):
    """Build an add_element Step. Either an explicit code in the command, or a
    position from codes.json addressed by its number ('#1', 'number 1')."""
    low = text.lower()
    # explicit code, e.g. 'add element DM46-40-2'
    m = re.search(r"[A-Z]{1,4}\d+(?:-\d+)*(?:-[A-Z]+)?", text, re.IGNORECASE)
    if m and "codes" not in low and "reference" not in low:
        return Step("add_element", {"code": m.group(0).strip()})
    # from codes.json by position number n: '#1', 'number 1', or a bare digit
    num = re.search(r"(?:№|#|number)\s*(\d+)", low) or re.search(r"\b(\d+)\b", low)
    if num and ("codes" in low or "reference" in low or "file" in low or "№" in text
                or "#" in text or "number" in low):
        n = int(num.group(1))
        row = _codes_row_by_n(n)
        if row is None:
            print(f"   {CODES_FILE} has no position #{n}.")
            return None
        return Step("add_element", {"code": row.get("code", ""),
                                    "name": row.get("name", ""),
                                    "quantity": row.get("quantity", "")})
    return None

def _codes_row_by_n(n):
    """The row whose 'n' == n from codes.json, or None."""
    try:
        with open(CODES_FILE, "r", encoding="utf-8") as f:
            rows = json.load(f).get("rows", [])
        for r in rows:
            if r.get("n") == n:
                return r
    except Exception as e:
        print(f"   could not read {CODES_FILE}: {e}")
    return None

# ============================ HANDLERS =======================================
# Contract: handle(ctx, params) -> StepResult. Each handler owns its safeguards.

CLICK_TYPES = ("MenuItem", "TabItem", "Button", "ListItem", "RadioButton", "CheckBox")

def _norm(s):
    return " ".join((s or "").split()).lower()

def _needs_confirm(ct, name):
    """Setting toggles (radio/checkbox) and commit/destroy buttons change state
    -> confirm. Pure navigation (menu items, tabs) does not."""
    if ct in ("RadioButton", "CheckBox"):
        return True
    return any(w in _norm(name) for w in COMMIT_WORDS)

@register("click_menu")
def handle_click_menu(ctx, params):
    """Walk a UI PATH by name: menu items, then tabs/buttons. Each element is
    activated to reveal the next. Searches across ALL top-level windows, because
    submenus and dialogs open as separate windows. Activation uses whatever
    pattern the element supports. Navigation is reversible, so no confirmation.
    params: {"path": [<menu>, <submenu>, <tab/button>]} by visible name."""
    win = ctx.win
    path = params.get("path") or ([params["name"]] if params.get("name") else [])
    if not path:
        return StepResult(False, "no_path")
    focus(win)
    scope = win                       # window the current level lives in
    for depth, name in enumerate(path):
        item = _find_clickable(win, name)
        if item is None:
            item = _resolve_radio(scope, name)   # unnamed radios: map label->radio
        if item is None:
            _diagnose_clickable(win, name)
            return StepResult(False, f"not_found:{name}")
        actual = (item.window_text() or "").strip()
        try:
            ct = item.element_info.control_type
        except Exception:
            ct = "?"
        print(f"   step[{depth}]: {(actual or '(no name)')!r} ({ct})")
        if _needs_confirm(ct, actual) and not AUTO_SELECT:
            ans = input(f"   this step changes a setting / performs an action \"{name}\". "
                        "Confirm? (y/n): ").strip().lower()
            if ans not in ("y", "yes"):
                return StepResult(False, "declined")
        if not _activate(item):
            return StepResult(False, f"activate_failed:{name}")
        try:
            scope = item.top_level_parent()     # next level / radios live here
        except Exception:
            pass
        if depth < len(path) - 1:
            time.sleep(MENU_WAIT)   # let the next level render
    capture(win, "path")
    return StepResult(True, "opened", path[-1])

def _radios_in(w):
    """All RadioButtons in window w, ordered top-to-bottom then left-to-right."""
    try:
        rs = w.descendants(control_type="RadioButton")
    except Exception:
        return []
    ranked = []
    for r in rs:
        try:
            rect = r.rectangle()
            ranked.append((rect.top, rect.left, r))
        except Exception:
            ranked.append((0, 0, r))
    ranked.sort(key=lambda t: (t[0], t[1]))
    return [r for _, _, r in ranked]

def _vision_radio_index(w, label, n):
    """Screenshot the dialog and ask which radio (1..n, top-to-bottom) matches
    the visible label. Returns an int or None."""
    try:
        w.set_focus()          # bring the dialog above the console for a clean shot
        time.sleep(0.3)
    except Exception:
        pass
    try:
        img = w.capture_as_image()
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None
    prompt = (
        f"This dialog has {n} radio-button options arranged top to bottom. "
        "Counting from 1 at the very top, reply with ONLY the number of the "
        f"option whose visible label is or contains: \"{label}\". "
        "If you are not sure, reply 0."
    )
    body = {"model": MODEL, "max_tokens": 20,
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64",
                 "media_type": "image/png", "data": b64}},
                {"type": "text", "text": prompt}]}]}
    ans = _api_call(body)
    d = "".join(c for c in ans if c.isdigit())
    return int(d) if d else None

def _resolve_radio(scope, label):
    """Map a visible label to an UNNAMED radio: enumerate radios in the dialog,
    use one vision call to find the matching one by position. Returns the radio
    element (activate via SelectionItemPattern) or None."""
    radios = _radios_in(scope)
    if not radios:
        return None
    if len(radios) == 1:
        print("   dialog has a single radio button, selecting it.")
        return radios[0]
    idx = _vision_radio_index(scope, label, len(radios))
    if idx is None or not (1 <= idx <= len(radios)):
        print(f"   could not match \"{label}\" to a radio button (vision -> {idx}).")
        return None
    print(f"   \"{label}\" -> radio #{idx} of {len(radios)} (top to bottom).")
    return radios[idx - 1]

def _activate(item):
    """Activate by the best available pattern: invoke (menus/buttons), select
    (tabs/list items), then a real mouse click as a universal fallback."""
    for method in ("invoke", "select"):
        fn = getattr(item, method, None)
        if fn is None:
            continue
        try:
            fn()
            return True
        except Exception:
            pass
    try:
        try:
            item.top_level_parent().set_focus()  # bring the item's own window up
            time.sleep(0.2)
        except Exception:
            pass
        item.click_input()
        return True
    except Exception as e:
        print(f"   could not activate: {e}")
        return False

def _scan_window(w, name_norm):
    """Best clickable element in window w matching name_norm (exact preferred).
    Whitespace is normalized, so a multi-line label still matches."""
    best = None
    for ct in CLICK_TYPES:
        try:
            items = w.descendants(control_type=ct)
        except Exception:
            continue
        for it in items:
            txt = _norm(it.window_text())
            if not txt:
                continue
            if txt == name_norm:
                return it
            if best is None and name_norm in txt:
                best = it
    return best

def _scan_any(w, name_norm):
    """Match by name across ALL control types (catches elements exposed oddly,
    e.g. a Delphi radio whose caption is a separate label)."""
    best = None
    try:
        items = w.descendants()
    except Exception:
        return None
    for it in items:
        txt = _norm(it.window_text())
        if not txt:
            continue
        if txt == name_norm:
            return it
        if best is None and name_norm in txt:
            best = it
    return best

def _all_windows(win):
    """The application window plus other top-level windows of the SAME PROCESS
    (submenus and dialogs belong to the app's process). Windows of other apps,
    including the console window whose text may contain the very labels we search
    for, are excluded, so the agent can never reach outside the target app."""
    try:
        pid = win.element_info.process_id
    except Exception:
        pid = None
    out = [win]
    try:
        for w in Desktop(backend="uia").windows():
            try:
                if pid is None or w.element_info.process_id == pid:
                    out.append(w)
            except Exception:
                continue
    except Exception:
        pass
    return out

def _find_clickable(win, name, retries=8, delay=0.3):
    """Two-phase find. Phase 1: clickable types (MenuItem/TabItem/Button/...),
    polled to allow a dialog to render. Phase 2: ANY control type, in case the
    element is exposed unusually (e.g. a radio with an empty name + separate
    caption label). Application window first, then every top-level window."""
    name_norm = _norm(name)
    for attempt in range(retries):
        for w in _all_windows(win):
            it = _scan_window(w, name_norm)
            if it is not None:
                return it
        if attempt == 0:
            print(f"   looking for \"{name}\"...")
        time.sleep(delay)
    for w in _all_windows(win):                      # phase 2: any type
        it = _scan_any(w, name_norm)
        if it is not None:
            try:
                ct = it.element_info.control_type
            except Exception:
                ct = "?"
            print(f"   found as {ct} (outside the standard clickable types).")
            return it
    return None

def _diagnose_clickable(win, name):
    name_norm = _norm(name)
    wins = _all_windows(win)
    print(f"\n\"{name}\" not activated. Elements of ANY type with this name:")
    found = False
    seen = set()
    for w in wins:
        if id(w) in seen:
            continue
        seen.add(id(w))
        wt = (w.window_text() or "")[:30]
        try:
            items = w.descendants()
        except Exception:
            continue
        for it in items:
            t = _norm(it.window_text())
            if t and name_norm in t:
                try:
                    ct = it.element_info.control_type
                except Exception:
                    ct = "?"
                print(f"   [{wt!r}] {ct}: {(it.window_text() or '').strip()!r}")
                found = True
    if not found:
        print("   nothing similar by name; the caption is probably a separate element.")
    print("Clickable elements per window (for context):")
    seen = set()
    for w in wins:
        if id(w) in seen:
            continue
        seen.add(id(w))
        wt = (w.window_text() or "")[:30]
        for ct in CLICK_TYPES:
            try:
                items = w.descendants(control_type=ct)
            except Exception:
                continue
            for it in items:
                t = (it.window_text() or "").strip()
                if t:
                    print(f"   [{wt!r}] {ct}: {t!r}")

@register("find_row")
def handle_find_row(ctx, params):
    """Find a row by (partial) name via vision two-way scan; optionally OPEN it
    (Enter). Opening is gated by console confirmation unless AUTO_OPEN."""
    win = ctx.win
    target = params.get("target", "")
    want_open = bool(params.get("open", False))
    if not target:
        return StepResult(False, "no_target")

    print(f"   searching for a row containing: {target!r}"
          + (" and will open it after confirmation." if want_open else "."))
    input("   click the list in the app (so arrow keys work), then Enter: ")
    focus(win)

    scan_dir = "down"
    reversed_once = False
    from_top_done = False
    last_move_dir = None
    nav_reversals = 0
    last_nav_dir = None
    prev_hash = None

    for q in range(1, MAX_QUERIES + 1):
        img_b64, img_hash = capture(win, f"row_q{q}")

        if prev_hash is not None and img_hash == prev_hash and last_move_dir is not None:
            if SEARCH_FROM_TOP:
                print("   reached the bottom, row not present.")
                return StepResult(False, "not_found")
            if not reversed_once:
                scan_dir = "up" if last_move_dir == "down" else "down"
                reversed_once = True
                prev_hash = None
                print(f"   hit the edge ({last_move_dir}); reversing -> {scan_dir}.")
                continue
            print("   both ends scanned, row not present.")
            return StepResult(False, "not_found")
        prev_hash = img_hash

        answer = ask_vision(img_b64, target)
        print(f"   [query {q}] {answer}")
        if answer.startswith("ERROR"):
            return StepResult(False, "api_error")

        visible, direction, steps, selected = parse_vision(answer)

        if looks_wrong_window(answer, selected):
            print("   captured NOT the app window (occluded by another window).")
            return StepResult(False, "wrong_window_or_occluded")

        if steps == 0 or direction == "none":
            print(f"   on target. Row: {selected!r}")
            if want_open and AUTO_OPEN:
                ok = True
                print("   [AUTO_OPEN] no confirmation.")
            elif want_open:
                ok = (input("   is this the correct row? (y/n): ").strip().lower() in ("y", "yes"))
            else:
                ok = True
            if ok and want_open:
                print("   opening (Enter)...")
                focus(win)               # console input() above stole focus
                send_keys("{ENTER}")
                time.sleep(PAUSE)
                capture(win, "row_open")
                return StepResult(True, "opened", selected)
            return StepResult(ok, "found" if ok else "rejected", selected)

        if visible == "no":
            if SEARCH_FROM_TOP and not from_top_done:
                print("   [TOP] not visible -> ^{HOME}.")
                send_keys("^{HOME}")
                time.sleep(PAUSE)
                from_top_done = True
                scan_dir = "down"
                prev_hash = None
                last_move_dir = None
                continue
            key = "{UP}" if scan_dir == "up" else "{DOWN}"
            n = max(1, steps)
            print(f"   [scan] {scan_dir} x{n}...")
            for _ in range(n):
                send_keys(key)
                time.sleep(PAUSE)
            last_move_dir = scan_dir
        else:
            if last_nav_dir is not None and direction != last_nav_dir:
                nav_reversals += 1
            last_nav_dir = direction
            if nav_reversals > REVERSAL_LIMIT:
                print("   oscillation on a visible target.")
                return StepResult(False, "oscillation")
            key = "{UP}" if direction == "up" else "{DOWN}"
            n = max(1, steps)
            print(f"   [nav] {direction} x{n}...")
            for _ in range(n):
                send_keys(key)
                time.sleep(PAUSE)
            last_move_dir = direction

    print("   query limit reached.")
    return StepResult(False, "max_queries")

@register("check_codes")
def handle_check_codes(ctx, params):
    """Read-only audit: scroll the open local estimate top-to-bottom, read each
    row's code+name+unit by vision, and compare codes against codes.json. Changes
    nothing in the app (only scrolls + screenshots)."""
    win = ctx.win
    if audit is None:
        print("   the audit module was not found next to the script.")
        return StepResult(False, "no_audit_module")
    try:
        ref_rows, aux_rules, meta = audit.load_reference(CODES_FILE)
    except Exception as e:
        print(f"   could not read {CODES_FILE}: {e}")
        return StepResult(False, "no_codes_file")
    print(f"   reference: {len(ref_rows)} positions from {CODES_FILE}.")

    input("   click the estimate in the app (so scrolling works), then Enter: ")
    focus(win)
    if CHECK_FROM_TOP:
        send_keys("^{HOME}")
        time.sleep(PAUSE)

    rows = []
    seen = set()
    prev_hash = None
    for page in range(CHECK_MAX_PAGES):
        focus(win)                       # raise the app before each shot: a popup
                                         # (e.g. a save dialog) must not occlude it
        img_b64, h = capture(win, f"check_p{page+1}")
        page_rows = _read_estimate_page(img_b64)
        new_n = 0
        for pr in page_rows:
            n = pr.get("n")
            has_n = n not in (None, "", "None")
            clean, _m = audit.split_code(pr.get("code"))
            if has_n:
                key = ("n", str(n))                  # dedup by position number
            elif clean:
                key = ("c", clean)                   # no number but has a code:
                pr["n"] = None                       # keep it, dedup by clean code
            else:
                continue                             # neither number nor code -> skip
            if key in seen:
                continue
            seen.add(key)
            rows.append(pr)
            new_n += 1
        print(f"   page {page+1}: +{new_n} new rows (total {len(rows)})")

        if prev_hash is not None and h == prev_hash:
            print("   screen did not change, end of estimate.")
            break
        prev_hash = h
        send_keys("{PGDN}")
        time.sleep(PAUSE * 2)
    else:
        print("   page limit reached.")

    rep = audit.compare_codes(rows, ref_rows, aux_rules)
    text = audit.format_report(rep)
    print("\n" + text)
    try:
        with open("codes_report.txt", "w", encoding="utf-8") as f:
            f.write(text)
        with open("codes_report.json", "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=2)
        print("\n   report: codes_report.txt / codes_report.json")
    except Exception as e:
        print("   could not write the report:", e)

    alarms = sum(1 for m in rep["mismatches"] if m.get("alarm"))
    return StepResult(True, f"checked: {len(rep['mismatches'])} mismatch ({alarms} alarm)")

def _read_estimate_page(img_b64):
    """Vision: extract visible DATA rows from one estimate screenshot. Column
    names in quotes below are the target application's own headers."""
    prompt = (
        "This is a screenshot of a construction-estimate table. "
        "Extract every visible WORK-POSITION data row. For each row return an "
        "object {\"n\": <position number from the leftmost 'No.' column or null>, "
        "\"code\": <the ENTIRE content of the 'Code' column cell ONLY: the code on "
        "top PLUS the coefficient line under it, e.g. 'DM10-34-1 k=0.7'. NEVER copy "
        "a coefficient from the name column (e.g. H1=...) into this field>, "
        "\"name\": <work description, join multi-line into one; do NOT include any "
        "coefficient here>, \"unit\": <the small measure line under the name, e.g. "
        "'100m2' or 't'>}. Read the code and the coefficient characters "
        "EXACTLY (digits and the label k/H1/kpg matter). "
        "SKIP section headers (e.g. 'Section 1...'), lines starting with '*', the "
        "totals row (e.g. 'Total'), and empty rows. "
        "Reply with ONLY a JSON array."
    )
    body = {"model": MODEL, "max_tokens": 1500,
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64",
                 "media_type": "image/png", "data": img_b64}},
                {"type": "text", "text": prompt}]}]}
    ans = _api_call(body)
    if ans.startswith("ERROR"):
        print("   (vision unavailable:", ans, ")")
        return []
    clean = ans.replace("```json", "").replace("```", "").strip()
    try:
        arr = json.loads(clean)
        return [r for r in arr if isinstance(r, dict)]
    except Exception:
        return []

@register("add_element")
def handle_add_element(ctx, params):
    """WRITE action: add ONE position to the open estimate by its code, via the
    reference dialog. Deterministic UIA only (no vision):
      Alt+Shift+F2 -> "Search" tab -> type code in the code field ->
      "Find (step)" -> "Found" tab -> invoke the ListItem whose name starts with
      the exact code -> position is added at the top of the estimate.
    Works on the TEST copy. ADD_CONFIRM gates a per-insert yes/no prompt."""
    win = ctx.win
    code = (params.get("code") or "").strip()
    name = (params.get("name") or "").strip()
    if not code:
        print("   no code given to add.")
        return StepResult(False, "no_code")

    label = f"{code}" + (f" - {name}" if name else "")
    print(f"   adding position: {label}")
    if ADD_CONFIRM and input("   add? (y/n): ").strip().lower() not in ("y", "yes"):
        return StepResult(False, "declined")

    # 1) open the reference dialog from the estimate window
    focus(win)
    send_keys(ADD_NDI_HOTKEY)
    time.sleep(ADD_WAIT)
    ndi = _find_ndi_window(win)
    if ndi is None:
        print("   could not find the reference window. Did it open?")
        return StepResult(False, "no_ndi_window")

    # 2) "Search" tab
    if not _select_tab(ndi, UI_TAB_SEARCH):
        return StepResult(False, "no_search_tab")
    time.sleep(PAUSE)

    # 3) type the code into the code field (the LOWER of two edits)
    edit = _po_edit(ndi)
    if edit is None:
        print(f"   could not find the '{UI_FIELD_QUERY}' field.")
        return StepResult(False, "no_po_field")
    try:
        edit.set_focus()
    except Exception:
        pass
    try:
        edit.set_text(code)                       # ValuePattern
    except Exception as e:
        print("   could not type the code:", e)
        return StepResult(False, "set_text_failed")
    time.sleep(PAUSE)

    # 4) press "Find (step)"
    btn = _find_clickable(ndi, UI_BTN_FIND, retries=4)
    if btn is None or not _activate(btn):
        print(f"   could not find/press the '{UI_BTN_FIND}' button.")
        return StepResult(False, "no_search_button")
    time.sleep(ADD_WAIT)

    # 5) "Found" tab
    if not _select_tab(ndi, UI_TAB_FOUND):
        return StepResult(False, "no_found_tab")
    time.sleep(PAUSE)

    # 6) pick the ListItem whose name starts with the EXACT code (code + space,
    #    so 'DM1-10-1 ' never matches 'DM1-10-10 ')
    item = _found_item_for_code(ndi, code)
    if item is None:
        print(f"   no exact match for {code!r} in the results.")
        return StepResult(False, "code_not_found")
    found_name = _norm(item.window_text())
    print(f"   found norm: {found_name[:70]}")
    # Adding a norm is a DOUBLE-CLICK on the row (invoke() here merely selects and
    # closes the window). Scroll the row into view, then double-click it.
    for m in ("scroll_into_view", "ensure_visible"):
        fn = getattr(item, m, None)
        if fn:
            try:
                fn()
                break
            except Exception:
                pass
    try:
        item.set_focus()
    except Exception:
        pass
    time.sleep(PAUSE)
    try:
        item.double_click_input()                 # double-click -> add to estimate
    except Exception as e:
        print("   could not add (double-click):", e)
        return StepResult(False, "double_click_failed")
    time.sleep(ADD_WAIT)

    # 7) fill the quantity cell, which the app leaves ACTIVE right after insert.
    #    Do NOT refocus/click, just type, exactly as by hand.
    time.sleep(PAUSE)
    qty = (params.get("quantity") or "").strip()
    if qty:
        if _fill_quantity(win, qty):
            print(f"   quantity entered: {qty}")
        else:
            print(f"   could NOT enter quantity ({qty}), enter it by hand.")
    else:
        print("   no quantity in codes, enter it by hand.")

    # 8) post-insert: save a shot of the estimate top so the result can be eyeballed
    try:
        send_keys("^{HOME}")                      # bring the new top row into view
        time.sleep(PAUSE)
    except Exception:
        pass
    capture(win, f"add_{re.sub(r'[^A-Za-z0-9-]', '_', code)}")
    print("   added. Check the top row of the estimate (cap_add_*.png).")
    return StepResult(True, f"added {code}")

def _fill_quantity(win, qty):
    """After the double-click, the app leaves the quantity cell ACTIVE with the
    caret in it, exactly as when adding by hand. So just TYPE the number (no
    element lookup, no set_focus: those break the open-cell state and spawn an
    empty row) and commit with Enter. Use the decimal comma the app expects."""
    typed = qty.replace(".", ",")
    try:
        send_keys("^a", pause=0.05)               # clear any prefilled value
        send_keys("{DELETE}", pause=0.05)
    except Exception:
        pass
    try:
        send_keys(typed.replace(",", "{,}"), pause=0.05)   # type digits + comma
    except Exception as e:
        print("   quantity entry failed:", e)
        return False
    time.sleep(PAUSE)
    send_keys("{ENTER}")                           # commit the cell
    time.sleep(PAUSE)
    return True

def _find_ndi_window(win, retries=8, delay=0.4):
    """The reference window of the app's process. Right after opening, a Delphi
    window's title can be empty, so retry with waits and also recognise it by the
    "Search"/"Found" tabs it contains."""
    for _ in range(retries):
        for w in _all_windows(win):
            try:
                title = w.window_text() or ""
            except Exception:
                title = ""
            if any(t in title for t in UI_REF_HINTS):
                return w
            # title may be empty just after open -> identify by its tabs
            try:
                tabs = w.descendants(control_type="TabItem")
                names = {_norm(t.window_text()) for t in tabs}
                if _norm(UI_TAB_SEARCH) in names and _norm(UI_TAB_FOUND) in names:
                    return w
            except Exception:
                pass
        time.sleep(delay)
    return None

def _select_tab(scope, name):
    """Select a TabItem by name within the reference window."""
    tab = _find_clickable(scope, name, retries=6)
    if tab is None:
        print(f"   could not find the \"{name}\" tab.")
        return False
    return _activate(tab)

def _po_edit(scope):
    """The code field: of the (two) unnamed Edits in the search panel, it is the
    LOWER one (greater 'top'). Both are unnamed, so use geometry."""
    try:
        edits = scope.descendants(control_type="Edit")
    except Exception:
        edits = []
    def top_of(e):
        try:
            return e.rectangle().top
        except Exception:
            return -1
    edits = [e for e in edits if top_of(e) >= 0]
    if not edits:
        return None
    edits.sort(key=top_of)
    return edits[-1]            # lower edit = code field

def _found_item_for_code(scope, code):
    """In the results list, the ListItem whose name starts with the exact code
    followed by a space (so a code is never a prefix of a longer code)."""
    want = _norm(code)
    try:
        items = scope.descendants(control_type="ListItem")
    except Exception:
        items = []
    for it in items:
        txt = _norm(it.window_text())
        if txt == want or txt.startswith(want + " "):
            return it
    return None

# --- TEMPLATE for a future write/apply action (NOT registered) ---------------
# Copy this when you add e.g. set_value. Note the safeguard lives HERE.
#
# @register("set_value")
# def handle_set_value(ctx, params):
#     field = ctx.win.child_window(...)           # the Edit with ValuePattern
#     old = field.get_value()                     # 1) read before write
#     new = str(params["value"])
#     print(f"   current: {old!r} -> new: {new!r}")
#     if input("   write? (y/n): ").strip().lower() not in ("y", "yes"):   # 2) confirm
#         return StepResult(False, "declined")
#     field.set_text(new)                         # 3) write
#     if field.get_value() != new:                # 4) verify
#         return StepResult(False, "verify_failed")
#     return StepResult(True, "written")

# ============================ ROUTER =========================================
# Local keyword routing first; one text API call only if local is unsure.

def make_local_plan(query):
    low = query.lower().strip()
    if ("codifier" in low
            or ("code" in low and ("match" in low or "verify" in low
                                   or "check" in low or "reconcile" in low))):
        return [Step("check_codes", {})]
    if low.startswith(("add", "insert")) and (
            "element" in low or "position" in low or "code" in low):
        step = parse_add_command(query)
        if step:
            return [step]
    if (low.startswith(("click", "press", "tap"))
            or "menu" in low or "go to" in low or "go into" in low):
        path = parse_menu_path(query)
        if path:
            return [Step("click_menu", {"path": path})]
    if ("find" in low or "row" in low
            or low.startswith(("go to", "show"))):
        target, want_open = parse_row_command(query)
        if target:
            return [Step("find_row", {"target": target, "open": want_open})]
    return None

ACTIONS_DOC = (
    "Available actions and their params:\n"
    "  find_row    {\"target\": <row name/substring>, \"open\": true|false}\n"
    "  click_menu  {\"path\": [<item>, <item>, ...]}  — a UI path of menu items, "
    "then dialog tabs/buttons, by their exact on-screen names. "
    "e.g. {\"path\": [\"Parameters\", \"Building details and cost indicators\", \"Overhead parameters\"]}\n"
    "  check_codes {}  — audit: scroll the open estimate and verify its codes "
    "against the reference file.\n"
    "  add_element {\"code\": <code>, \"name\": <optional>}  — add ONE position to "
    "the open estimate by its code via the reference dialog.\n"
)

def make_api_plan(query):
    prompt = (
        "You route a command for a desktop construction-estimate application "
        "into a plan: an ordered JSON list of steps.\n"
        f"{ACTIONS_DOC}"
        "Output ONLY a JSON array, e.g. "
        "[{\"action\": \"click_menu\", \"params\": {\"path\": [\"Parameters\", \"Building details and cost indicators\"]}}]. "
        "For a menu path, list items from the top menu down to the final item, "
        "using their exact on-screen names. "
        "If the command matches no action, output [].\n\n"
        f"Command: {query}"
    )
    ans = ask_text(prompt)
    if ans.startswith("ERROR"):
        print("   (dispatcher unavailable:", ans, ")")
        return []
    clean = ans.replace("```json", "").replace("```", "").strip()
    try:
        arr = json.loads(clean)
        return [Step(s.get("action", ""), s.get("params", {})) for s in arr if s.get("action")]
    except Exception:
        return []

def make_plan(query):
    plan = make_local_plan(query)
    if plan:
        return plan
    return make_api_plan(query)

# ============================ CORE / EXECUTOR ================================
def execute(ctx, plan):
    for i, step in enumerate(plan, 1):
        handler = REGISTRY.get(step.action)
        print(f"\n[step {i}/{len(plan)}] {step.action} {step.params}")
        if handler is None:
            print("   unknown action, stopping.")
            return
        res = handler(ctx, step.params)
        print(f"   -> {'OK' if res.ok else 'FAIL'} ({res.reason})")
        if not res.ok:
            print("   step failed, aborting the chain.")
            return
    print("\nDone.")

def main():
    win = choose_window()
    if win is None:
        print("Cancelled.")
        return
    ctx = Context(win=win)
    print("\nCommands: 'exit' to quit, 'window' to pick another window.")
    while True:
        try:
            query = input("\nEnter your request: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nGoodbye.")
            return
        if not query:
            continue
        low = query.lower()
        if low in ("exit", "quit", "q"):
            print("Goodbye.")
            return
        if low == "window":
            w = choose_window()
            if w is not None:
                ctx = Context(win=w)
            continue
        plan = make_plan(query)
        if not plan:
            print("Did not understand which action to run.")
            continue
        execute(ctx, plan)

if __name__ == "__main__":
    main()
