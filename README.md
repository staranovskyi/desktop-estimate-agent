# Desktop Estimate Agent

An automation agent that drives a legacy Windows/Delphi desktop application (a
construction cost-estimating system) from short natural-language commands. The
application exposes no scripting API, so the agent works through the Windows UI
Automation (UIA) accessibility tree via [pywinauto](https://github.com/pywinauto/pywinauto),
and uses an LLM for two narrow jobs: reading dense table cells with vision, and
routing an unrecognized command into a plan.

The goal is to automate the deterministic, rule-based parts of estimate
preparation (verifying reference codes, inserting positions) while a human stays
in the loop for anything that writes to the document.

## Design

Responsibilities are split so new actions are cheap to add:

- **Core** picks the target window once, then runs a REPL that reads commands.
- **Router** turns a command into an ordered plan. Local keyword routing runs
  first (free and instant); a single LLM call is made only when nothing matches.
- **Handlers** are one function per action, each registered with a decorator and
  owning its own safeguards. The core never decides how risky an action is.
- **Executor** runs the plan through a shared context; a failed step aborts the
  chain.

Two strategies, chosen for reliability: **reading** uses vision, because the app
renders codes in cramped cells with no accessible text; **acting** (insertion) is
fully deterministic through UIA, after a pure screenshot-navigation approach
proved too unreliable for writes.

## Capabilities

| Command       | What it does                                                         | Writes? |
| ------------- | -------------------------------------------------------------------- | ------- |
| `click_menu`  | Walk a UI path by visible name: menu, submenu, tab, radio, button    | Only settings/commit steps, with confirmation |
| `find_row`    | Find a row by name using vision and two-way scrolling; optionally open it | Only on open, with confirmation |
| `check_codes` | Scroll the open document, read codes with vision, reconcile against a reference | No |
| `add_element` | Insert one position by its code through the reference dialog          | Yes, deterministic UIA |

When a command matches no keyword, a dispatcher model maps it onto a known
action, so the keyword triggers are a fast path, not a hard boundary.

## Engineering highlights

- **Vision/UIA split by task**, not by preference: writes never depend on
  screenshot navigation.
- **Normalized code matching.** Codes are compared after case and whitespace
  normalization, so formatting noise from OCR never produces a false mismatch.
- **Coefficient semantics.** The modifier is read only from the code cell and its
  label is significant, so two numerically-equal coefficients with different
  labels are not treated as the same.
- **Empty-title window handling.** A freshly opened dialog can report an empty
  title, so it is also identified by the tabs it contains.
- **Centralized UI selectors.** The on-screen control names the agent targets are
  grouped as named constants, so the logic reads cleanly and selectors are easy to
  adjust.

The reconciliation logic (`audit.py`) has no UI dependency and is unit-testable
offline. Deeper notes on how codes are resolved from work descriptions are in
[`docs/ENGINEERING_NOTES.md`](docs/ENGINEERING_NOTES.md).

## Safety

Menu and tab navigation is reversible and runs without confirmation. Anything
that writes a value or presses Apply/Save confirms in the console first, and is
meant for a throwaway test copy of the document. The API key is read from the
environment and never committed.

## Tech stack

Python, pywinauto (UIA), Pillow (screenshots), and an LLM API for vision and
command dispatch. No third-party HTTP client (calls go through `urllib`).

## Layout

```
agent.py               Core, router, handlers, executor
audit.py               Reconciliation logic (no UI, unit-testable)
COMMANDS.md            Command reference
codes.sample.json      Synthetic reference sample
docs/ENGINEERING_NOTES.md
```

## Setup

Controls a licensed local install of the target application on Windows.

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy codes.sample.json codes.json
$env:ANTHROPIC_API_KEY = "..."
python agent.py
```

## License

MIT. See [`LICENSE`](LICENSE).
