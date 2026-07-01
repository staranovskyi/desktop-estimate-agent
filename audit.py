# audit.py — pure logic for the "check codes" audit. No pywinauto here, so it is
# fully testable offline. agent.py imports compare_codes / load_reference and
# feeds it rows read from the estimate via vision.

import re
import json
import difflib

NAME_MATCH_THRESHOLD = 0.82   # fuzzy name-similarity needed to call it the same row

def norm_code(s):
    # normalize case and strip whitespace so a code never mismatches itself
    return re.sub(r"\s+", "", (s or "")).upper()

# A code is letters + digit groups joined by hyphens (DM46-40-2, SC1545-104,
# ER20-41-1, TR311-10-M). Anything after it (k=0.7 / kdem=0.7 / H1=0.7 / k=10) is a
# modifier, which vision often glues onto the same cell.
_CODE_RE = re.compile(r"[A-Z]+\d+(?:-\d+)*(?:-[A-Z]+)?", re.IGNORECASE)

def split_code(raw):
    """Return (clean_code, modifier_text). 'DM10-34-1 k=0.7' -> ('DM10-34-1', 'k=0.7')."""
    s = (raw or "").strip()
    m = _CODE_RE.search(s)
    if not m:
        return norm_code(s), ""
    code = s[m.start():m.end()]
    modifier = (s[:m.start()] + " " + s[m.end():]).strip(" \t-,;")
    return norm_code(code), modifier.strip()

def _canon_label(lbl):
    """Canonical coefficient label: lowercase, strip spaces/dots.
    'H1' -> 'h1' ; 'K dem.' -> 'kdem' ; 'K' -> 'k'."""
    s = (lbl or "").lower()
    return re.sub(r"[\s.]+", "", s)

# Coefficient form here is always <label>=<number> (k=0.7 / H1=0.7 / kpg=1.2 /
# kdem=0.7 / k=10), and it lives in the code cell (under the code).
_MOD_RE = re.compile(r"([A-Z][A-Z0-9.\s]*?)=\s*(\d+(?:[.,]\d+)?)",
                     re.IGNORECASE)

def norm_modifier(token):
    """Normalize ONE coefficient token to 'label=number' (label significant).
    'H1=10' -> 'h1=10' ; 'k=0,7' -> 'k=0.7' ; '' -> ''."""
    m = _MOD_RE.search(token or "")
    if not m:
        return ""
    return f"{_canon_label(m.group(1))}={m.group(2).replace(',', '.')}"

def norm_modifiers_list(mods):
    """Reference modifiers list -> normalized 'label=number' signature(s)."""
    parts = [norm_modifier(m) for m in (mods or [])]
    return ";".join(p for p in parts if p)

def extract_code_modifier(code_cell):
    """Pull the coefficient ONLY from the code-cell text (code + line under it).
    Returns the raw token, or ''. Other parts of the row are intentionally ignored
    so a coefficient-looking string elsewhere (e.g. in the name) is not picked up."""
    # remove the code itself, then look for a label=number under it
    m = _CODE_RE.search(code_cell or "")
    tail = (code_cell or "")
    if m:
        tail = (code_cell[:m.start()] + " " + code_cell[m.end():])
    # take the FIRST label=number right after the code: that is the code cell's
    # coefficient. A later one is leakage from the name column and is ignored.
    found = _MOD_RE.findall(tail)
    return f"{found[0][0].strip()}={found[0][1]}" if found else ""

def norm_name(s):
    s = (s or "").lower().replace("’", "'").replace("ʼ", "'")
    s = re.sub(r"(\d)[.,](\d)", r"\1.\2", s)      # 0,7 -> 0.7
    s = re.sub(r"[\s\u00a0]+", " ", s)
    return s.strip(" .;:«»\"'")

def norm_unit(s):
    s = (s or "").lower()
    s = re.sub(r"(\d)[.,](\d)", r"\1.\2", s)
    return re.sub(r"[\s\u00a0]+", "", s)          # "100 m2 covering" -> "100m2covering"

def is_aux(code, name, aux_rules):
    """True if the row is an auxiliary line to be SKIPPED (return material,
    section header, comment, totals) per codes.json auxiliary_rows."""
    c = norm_code(code)
    n = (name or "").strip()
    nl = n.lower()
    for r in aux_rules or []:
        m = r.get("matches", "") or ""
        nc = r.get("name_contains")
        if m.startswith("^"):                      # name regex, e.g. a section header
            try:
                if re.search(m, n):
                    return True
            except re.error:
                if n.startswith(m[1:]):
                    return True
        elif m:                                    # code fragment, e.g. SC1545-104
            if norm_code(m) and norm_code(m) in c:
                if nc is None or nc.lower() in nl:
                    return True
    # totals-row captions in the target application
    if "total" in nl or nl.startswith("subtotal"):
        return True
    return False

def load_reference(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("rows", []), data.get("auxiliary_rows", []), data.get("meta", {})

def _match_by_name(er, ref):
    """Best reference row by fuzzy name + unit compatibility (fallback anchor)."""
    en, eu = norm_name(er.get("name")), norm_unit(er.get("unit"))
    best, best_sc = None, 0.0
    for r in ref:
        rn, ru = norm_name(r.get("name")), norm_unit(r.get("unit"))
        sc = difflib.SequenceMatcher(None, en, rn).ratio()
        unit_ok = (not eu or not ru or ru in eu or eu in ru)
        if sc > best_sc and unit_ok:
            best, best_sc = r, sc
    return best, best_sc

def _name_sim(er, ref):
    return difflib.SequenceMatcher(
        None, norm_name(er.get("name")), norm_name(ref.get("name"))).ratio()

ALARM_STATUS = ("user_confirmed", "corpus")
NAME_OK = 0.62          # below this, the name looks misread -> soft "check name" flag

def compare_codes(estimate_rows, ref_rows, aux_rules):
    """Per-row, code-first comparison. A code may legitimately repeat across
    positions, so the reference is NOT 'consumed' — every estimate row is checked
    against the reference code set independently. The coefficient is read from the
    code cell AND from the tail of the name. 'missing' = reference codes that never
    appeared in the estimate."""
    matches, mismatches, mod_mismatches = [], [], []
    name_flags, not_in_ref = [], []
    skipped = []

    # reference indexed by clean code (a code may map to several reference rows)
    by_code = {}
    for r in ref_rows:
        by_code.setdefault(norm_code(r.get("code")), []).append(r)
    seen_codes = set()

    for er in estimate_rows:
        if is_aux(er.get("code"), er.get("name"), aux_rules):
            skipped.append(er)
            continue
        got_code, _ = split_code(er.get("code"))
        got_mod = extract_code_modifier(er.get("code"))   # ONLY from the code cell

        cands = by_code.get(got_code)
        ref = None
        if cands:
            ref = max(cands, key=lambda r: _name_sim(er, r)) if len(cands) > 1 else cands[0]
        else:                                            # code unknown -> try name
            cand, sc = _match_by_name(er, ref_rows)
            if cand is not None and sc >= NAME_MATCH_THRESHOLD:
                ref = cand

        if ref is None:
            # Row not present in codes.json -> ignore completely (not reported).
            continue

        seen_codes.add(norm_code(ref.get("code")))
        sim = _name_sim(er, ref)
        rec = {"got": er.get("code"), "got_code": got_code, "got_mod": got_mod,
               "expected": ref.get("code"), "exp_mods": ref.get("modifiers", []),
               "name": ref.get("name"), "got_name": er.get("name"),
               "unit": ref.get("unit"), "status": ref.get("status"),
               "n": er.get("n"), "section": ref.get("section"), "sim": round(sim, 2)}

        if got_code != norm_code(ref.get("code")):       # matched by name, code differs
            rec["alarm"] = ref.get("status") in ALARM_STATUS
            mismatches.append(rec)
            continue
        if norm_modifier(got_mod) != norm_modifiers_list(ref.get("modifiers")):
            rec["alarm"] = ref.get("status") in ALARM_STATUS
            mod_mismatches.append(rec)
        else:
            matches.append(rec)
        if sim < NAME_OK:
            name_flags.append(rec)

    # missing = reference codes that never appeared anywhere in the estimate
    missing = [{"expected": r.get("code"), "name": r.get("name"),
                "unit": r.get("unit"), "status": r.get("status"),
                "section": r.get("section")}
               for r in ref_rows if norm_code(r.get("code")) not in seen_codes]

    return {"matches": matches, "mismatches": mismatches,
            "mod_mismatches": mod_mismatches, "name_flags": name_flags,
            "not_in_ref": not_in_ref, "missing": missing, "skipped": skipped}

def format_report(rep):
    out = []
    out.append(f"Code audit: {len(rep['matches'])} matches, "
               f"{len(rep['mismatches'])} code mismatches, "
               f"{len(rep.get('mod_mismatches', []))} coefficient mismatches, "
               f"{len(rep.get('name_flags', []))} names in question, "
               f"{len(rep['missing'])} not found in the estimate, "
               f"{len(rep['skipped'])} auxiliary rows skipped.")

    if rep["mismatches"]:
        out.append("\nCODE MISMATCHES (matched by name, code != reference):")
        for m in rep["mismatches"]:
            sev = "! ALARM" if m.get("alarm") else "check"
            out.append(f"  [{sev}] pos.{m.get('n')}: got={m.get('got_code')!r} "
                       f"reference={m['expected']!r} ({m.get('status')}): {m['name'][:60]}")

    if rep.get("mod_mismatches"):
        out.append("\nCOEFFICIENT MISMATCHES (code matched, coefficient did not):")
        for m in rep["mod_mismatches"]:
            sev = "! ALARM" if m.get("alarm") else "check"
            out.append(f"  [{sev}] pos.{m.get('n')}: code {m.get('got_code')}: "
                       f"got-coef={m.get('got_mod') or '-'!r} "
                       f"reference-coef={m.get('exp_mods') or '-'}: {m['name'][:50]}")

    if rep.get("name_flags"):
        out.append("\nNAMES IN QUESTION (code matched, but vision read the name poorly):")
        for m in rep["name_flags"]:
            out.append(f"  pos.{m.get('n')}: code {m.get('got_code')} (name similarity "
                       f"{m.get('sim')}): vision read: {((m.get('got_name') or '')[:50])!r}")

    if rep["missing"]:
        out.append("\nNOT FOUND IN THE ESTIMATE (in reference, never encountered):")
        for x in rep["missing"]:
            out.append(f"  sec.{x.get('section')}: {x['expected']!r} "
                       f"({x.get('status')}): {x['name'][:60]}")

    return "\n".join(out)
