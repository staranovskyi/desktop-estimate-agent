# Commands

Reference for `agent.py`. Run: set `ANTHROPIC_API_KEY`, then `python agent.py`,
choose a window, and type commands at the prompt.

Each action is a registered handler. To add one, write a single
`@register("<id>")` function; the core is not touched.

## click_menu — walk a menu / tab / button path

- **Does:** follows a UI path by visible name: menu item, submenu, tab,
  radio/button. Levels are separated by commas or arrows.
- **Triggers:** starts with "click / press / tap", or contains "menu / go to".
- **Examples:**
  - `click Parameters`
  - `click Parameters, go to Building details`
- **Safeguards:** navigation (menus, tabs) runs without asking; changing a
  setting (radio, checkbox) or pressing a commit button (Save, Apply, Delete)
  asks yes/no first.
- **Notes:** unnamed radios are matched by position using one vision call; the
  search stays inside the target application's process.

## find_row — find a row in a list

- **Does:** finds a row by name using vision and two-way scrolling; can open it.
- **Triggers:** contains "find / row", or starts with "go to / show".
- **Modifier:** "open" presses Enter on the row after confirmation.
- **Examples:**
  - `find row Capital repair`
  - `find row Current repair and open`
- **Safeguards:** asks yes/no before opening.
- **Notes:** read-only until opened; the scan reverses at the list edges.

## check_codes — reconcile reference codes

- **Does:** scrolls the open document, reads codes with vision, reconciles them
  against `codes.json`. Changes nothing.
- **Triggers:** "codifier", or "code" together with "match / verify / check".
- **Examples:**
  - `check codes`
- **Output:** console report plus `codes_report.txt` / `codes_report.json`; page
  screenshots `cap_check_p*.png`.
- **Notes:** a mismatch on a `user_confirmed` / `corpus` status is an alarm; each
  mismatch is a candidate for manual review against the screenshot.

## add_element — insert one position by code

- **Does:** inserts one position by its code through the reference dialog
  (deterministic UIA, no vision).
- **Triggers:** starts with "add / insert" together with "element / position / code".
- **Examples:**
  - `add element #1 from codes`
  - `add element DM46-40-2`
- **Safeguards:** `ADD_CONFIRM` gates a yes/no prompt before each insert; writes
  only on a test copy.

## Service commands

- `window` — choose another application window
- `exit` (also: quit / q) — stop

## Fallback

If a command matches no trigger, the agent makes one text call to a dispatcher
model that knows the same actions and returns a plan. The keyword triggers are a
fast free path, not a hard boundary.

## Configuration (top of `agent.py`)

`AUTO_OPEN`, `AUTO_SELECT`, `CHECK_FROM_TOP`, `CODES_FILE`, `SEARCH_FROM_TOP`,
`MAX_QUERIES`, `CHECK_MAX_PAGES`, `PAUSE`, `MENU_WAIT`, and the target UI labels
block.
