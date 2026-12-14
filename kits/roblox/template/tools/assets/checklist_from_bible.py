#!/usr/bin/env python
"""checklist_from_bible.py — write assets/source/<cat>/<ID>/checklist.md from the bible + ledger.

Usage
  python tools/assets/checklist_from_bible.py <ID> [<ID> ...] [--sprint T-02] [--force] [--stdout]
  python tools/assets/checklist_from_bible.py --selftest
  (--repo <root> to point at another checkout; default = this repo)

What it fills in (templates/asset_checklist.md layout)
  * Source: every bible section whose table rows name the ID (exact token match), verbatim rows.
  * Approved reference: the bible §2.6 row (image, review notes, approval evidence, scope) and the
    scale companion `<ID>_ref_vN.json` if it exists next to the image, else "UNSCALED CONCEPT".
    No §2.6 row on a 3D ID ⇒ the checklist says NOT APPROVED and the script exits 2 (AGENT_RULES).
  * Sprint / category / status from the ledger row.
  * Must-pass rows: concept match, one row per bible line, plus the kind's standard rows
    (style lock, budget, content rules, 8 views / in-engine angles for 3D, loudness for audio, the owner).
It never invents requirements and never overwrites an existing checklist without --force.
YOU still write the one-sentence Intended goal and the Parts list (3D) from the concept image (vision).
"""
import argparse
import json
import os
import re
import sys

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
FOLDER = {"BDG": "badges", "BS": "bosses", "EL": "enemies", "CH": "characters", "COS": "cosmetics", "EN": "enemies",
          "ENV": "environment", "GEAR": "gear", "ICO": "icons", "NPC": "npcs", "PAGE": "game-page", "PRP": "props",
          "SFX": "sfx", "TWR": "towers", "UI": "ui", "VFX": "vfx", "VO": "vo", "MUS": "music"}
KIND = {"CH": "3d", "EN": "3d", "BS": "3d", "EL": "3d", "NPC": "3d", "ENV": "3d", "PRP": "3d", "TWR": "3d", "GEAR": "3d",
        "COS": "3d", "ICO": "2d", "UI": "2d", "BDG": "2d", "PAGE": "2d", "VFX": "vfx", "SFX": "audio", "MUS": "audio", "VO": "audio"}
LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
# Derived IDs the ledger names from config (ledger header): the bible briefs the whole family in one
# section. Used only when no row or list item names the ID.
# [(id prefix, bible section number)], e.g. [("ICO-SKILL-", "7.3")]. Empty until the game's bible has such families.
FAMILY_SECTION = []


def tok(iid):
    return re.compile(rf"(?<![A-Za-z0-9-]){re.escape(iid)}(?![A-Za-z0-9-])")


def read_lines(path):
    with open(path, encoding="utf-8") as fh:
        return [l.rstrip("\r\n") for l in fh]


def family_match(cell, iid):
    """True if a first-cell family pattern names iid: `SFX-UI-*`, `SFX-POP-S/M/L/XL`, `SFX-DOWNED / REVIVE`."""
    for entry in [e.strip() for e in re.sub(r"[`*]{2}", "", cell).split(",")]:
        if not entry:
            continue
        if entry.endswith("*") and iid.startswith(entry[:-1]) and "-" in entry:
            return True
        if "/" in entry:
            comps = [c.strip() for c in entry.split("/")]
            first = comps[0]
            if "-" not in first:
                continue
            prefix = first[: first.rfind("-") + 1]
            alts = [first[len(prefix):]] + [c.lstrip("-") for c in comps[1:]]
            if not iid.startswith(prefix):
                continue
            rest = iid[len(prefix):]
            segs = rest.split("-")
            for alt in alts:
                if alt and (rest == alt or rest.startswith(alt + "-") or alt in segs):
                    return True
    return False


ITEM_ID = re.compile(r"^[*`]*([A-Z][A-Z0-9]*(?:-[A-Z0-9*/]+)+)")


def _norm(text):
    return re.sub(r"[^a-z0-9]", "", re.sub(r"^\s*the\s+", "", text.lower()))


def bullet_kind(line, iid):
    """'own' if a list item of this bullet IS the ID, 'family' if an item names it by pattern or by its
    display name (derived IDs: GEAR-W-ZINSU-BLADE-OF-MIGHT <- 'Zinsu Blade of Might'), else None."""
    if not line.lstrip().startswith("- "):
        return None
    content = line.lstrip()[2:]
    content = re.sub(r"^\*\*[^*]+\*\*\s*", "", content)  # drop a leading **Label:** / **Label (GEAR-W-*):**
    segs = iid.split("-")
    tails = {re.sub(r"^the", "", _norm("".join(segs[d:]))) for d in (1, 2, 3) if len(segs) - d >= 2}
    for item in re.split(r",\s+|;\s+", content):
        item = item.strip().rstrip(".")
        m = ITEM_ID.match(item)
        if m:
            if m.group(1) == iid:
                return "own"
            if family_match(m.group(1), iid):
                return "family"
            continue
        name = _norm(re.sub(r"\(.*?\)", "", item))
        if len(name) >= 8 and name in tails:
            return "family"
    return None


def bible_info(bible_lines, iid):
    """Return (own_rows, family_rows, mention_rows, must_pass, concept). Rows = (section, line)."""
    t = tok(iid)
    h2 = h3 = ""
    own, family, mentions, concept = [], [], [], None
    sections_hit, must, own_sections = set(), {}, []
    collecting = None
    for line in bible_lines:
        if line.startswith("## "):
            h2, h3, collecting = line[3:].strip(), "", None
            continue
        if line.startswith("### "):
            h3, collecting = line[4:].strip(), None
            if t.search(h3):  # the whole section is this ID's brief, e.g. "### 4.4 Stone Golem ... (BS-GOLEM)"
                sections_hit.add(h3)
                own_sections.append(h3)
            continue
        sec = h3 or h2
        if re.match(r"^\**Must[ -]pass", line, re.I):
            collecting = sec
            must.setdefault(sec, [])
            continue
        if collecting:
            if line.startswith("- "):
                must[collecting].append(line[2:].strip())
                continue
            if line.strip():
                collecting = None
        if not line.startswith("|"):
            if sec.startswith("2.6"):
                continue
            kind = bullet_kind(line, iid)
            if kind == "own":
                own.append((sec, line.strip()))
                sections_hit.add(sec)
            elif kind == "family":
                family.append((sec, line.strip()))
                sections_hit.add(sec)
            elif t.search(line):
                mentions.append((sec, line.strip()))
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not cells:
            continue
        if sec.startswith("2.6"):
            if cells[0] == iid:
                links = [LINK_RE.search(c) for c in cells[1:4]]
                concept = {"image": links[0].group(2) if links[0] else cells[1], "notes": links[1].group(2) if links[1] else cells[2],
                           "approval": links[2].group(2) if links[2] else cells[3], "scope": cells[4] if len(cells) > 4 else ""}
            continue
        first = re.sub(r"[`*]", "", cells[0]).strip()
        if first == iid:
            own.append((sec, line.strip()))
            sections_hit.add(sec)
        elif family_match(cells[0], iid):
            family.append((sec, line.strip()))
            sections_hit.add(sec)
        elif t.search(line):
            mentions.append((sec, line.strip()))
    if not own and not family and not own_sections:
        # Derived IDs (ledger header): the bible names the asset by its display name, e.g.
        # ICO-ITEM-POTION <- "Grandma's Chili". Match the ID tail against table rows, letters only.
        segs = iid.split("-")
        h2 = h3 = ""
        for drop in (2, 1, 3):
            tail = "".join(segs[drop:]).lower()
            if len(segs) - drop < 2 or len(tail) < 8:
                continue
            for line in bible_lines:
                if line.startswith("## "):
                    h2, h3 = line[3:].strip(), ""
                    continue
                if line.startswith("### "):
                    h3 = line[4:].strip()
                    continue
                sec = h3 or h2
                first_cell = line.strip().strip("|").split("|")[0] if line.startswith("|") else ""
                if first_cell and not sec.startswith("2.6") and re.sub(r"[^a-z0-9]", "", first_cell.lower()) == tail:
                    family.append((sec, line.strip()))
                    sections_hit.add(sec)
            if family:
                break
    if not own and not family and not own_sections:
        for pre, num in FAMILY_SECTION:
            if iid.startswith(pre):
                for line in bible_lines:
                    if line.startswith(f"### {num} "):
                        sec = line[4:].strip()
                        sections_hit.add(sec)
                        own_sections.append(sec)
                        break
                break
    must_pass = [(sec, m) for sec in must if sec in sections_hit for m in must[sec]]
    for sec in own_sections:
        own.append((sec, f"(the whole section '{sec}' is this ID's brief — read it in the bible)"))
    return own, family, mentions, must_pass, concept


def ledger_row(ledger_lines, iid):
    for line in ledger_lines:
        if line.startswith(f"| {iid} |"):
            c = [x.strip() for x in line.strip().strip("|").split("|")]
            return {"category": c[1], "batch": c[2], "status": c[3], "sprint": c[4], "notes": c[6] if len(c) > 6 else ""}
    return None


def repo_path_from_bible_link(link):
    # bible links are relative to docs/design/
    return os.path.normpath(os.path.join("docs", "design", link)).replace(os.sep, "/")


def sides_section(json_path):
    """The `## Sides` lines for the pack json's `asymmetry` list ([] when the json has none or is unreadable)."""
    try:
        with open(json_path, encoding="utf-8-sig") as fh:
            asym = json.load(fh).get("asymmetry") or []
    except (OSError, ValueError, AttributeError):
        return []
    if not asym:
        return []
    out = ["", "## Sides (+X / −X; the asset faces +Y) — proved by `tools/blender/side_check.py`"]
    for a in asym:
        seen = ", ".join(a.get("seen_in") or []) or "?"
        note = f" — {a['note']}" if a.get("note") else ""
        out.append(f"- {a.get('part', '?')}: **{a.get('side', '?')}** (seen in {seen}){note}")
    return out


def build(iid, repo=REPO, sprint=None):
    bible = read_lines(os.path.join(repo, "docs", "design", "ASSET_BIBLE.md"))
    ledger = read_lines(os.path.join(repo, "docs", "design", "ASSET_LEDGER.md"))
    own, family, mentions, must_pass, concept = bible_info(bible, iid)
    rows = own + family
    led = ledger_row(ledger, iid)
    if not rows and not concept and not led:
        raise SystemExit(f"{iid}: not in the bible or the ledger — never invent an ID (AGENT_RULES)")
    prefix = iid.split("-")[0]
    kind = KIND.get(prefix, "2d")
    folder = f"assets/source/{FOLDER.get(prefix, prefix.lower())}/{iid}"
    scale = "n/a (2D/audio)"
    ref_line = "none in bible §2.6"
    approved = concept is not None
    if concept:
        img = repo_path_from_bible_link(concept["image"])
        parts = img.split("/")
        if iid in parts:
            folder = "/".join(parts[: parts.index(iid) + 1])
        ref_line = (f"`{img}` · review notes `{repo_path_from_bible_link(concept['notes'])}` · "
                    f"approval `{repo_path_from_bible_link(concept['approval'])}` · scope: {concept['scope']}")
        if kind == "3d":
            ref_dir = os.path.join(repo, os.path.dirname(img))
            jsons = sorted(f for f in (os.listdir(ref_dir) if os.path.isdir(ref_dir) else []) if re.match(rf"{re.escape(iid)}_ref_v\d+\.json$", f))
            scale = f"`{os.path.dirname(img)}/{jsons[-1]}`" if jsons else "UNSCALED CONCEPT (no `_ref_vN.json`; take the target size from the brief)"
    spr = sprint or (led["sprint"] if led else "<sprint>")
    sections = sorted({s for s, _ in rows}) or ["(no own or family table row outside §2.6)"]
    label = led and re.sub(r"\[[^\]]*\]\([^)]*\)", "", led.get("notes", "")).strip(" ;")
    goal_src = rows[0][1] if rows else (concept["scope"] if concept else f"ledger note: {label}")

    out = [f"# {iid} — acceptance checklist (written BEFORE the first generation / model)", ""]
    out.append(f"Source: `docs/design/ASSET_BIBLE.md` — {'; '.join(sections)}. Sprint: {spr}. "
               f"Ledger: {led['category'] + ' · batch ' + led['batch'] + ' · status ' + led['status'] if led else 'NO LEDGER ROW (add one first)'}. "
               f"Budget class: see `docs/ENVIRONMENT.md` for “{led['category'] if led else kind}”.")
    out.append(f"Approved reference (bible §2.6): {ref_line}" + (f" · scale: {scale}" if kind == "3d" else ""))
    if kind == "3d" and not approved:
        out.append("")
        out.append("> **NOT APPROVED — no §2.6 row (AGENT_RULES).** Do the 2D/audio-independent prep only, then stop with ACTION NEEDED FROM THE OWNER.")
    out += ["", "## Intended goal (one sentence from the bible brief)",
            f"<write ONE sentence from this bible line and the concept image: {goal_src}>", "",
            "## Bible lines (verbatim, generated)"]
    out += [f"- §{s} (own row): `{r}`" for s, r in own]
    out += [f"- §{s} (family / name-matched row — this ID is one member): `{r}`" for s, r in family]
    out += [f"- §{s} (mention, context only): {r[:300]}" for s, r in mentions]
    if not (own or family or mentions):
        out.append(f"- (no bible line names this ID; ledger note: {label or '—'})")
    out += ["", "## Must pass (copied from the bible + the global §0/§1 rules)",
            "| # | Item | View/proof | Result (yes/no) |", "|---|---|---|---|"]
    items = []
    if approved:
        items.append(("Matches the approved §2.6 concept (silhouette, colours, signature details) — open the image with vision",
                      "concept vs delivered, side by side (contact_sheet.py --refs)"))
    proof = "listening sheet" if kind == "audio" else "contact sheet"
    for s, r in rows:
        if not r.startswith("|"):
            continue  # a whole-section brief: its must-pass bullets are added below
        cells = [c.strip() for c in r.strip("|").split("|")][1:]
        items.append((f"Brief §{s.split(' ')[0].rstrip('.')}: " + " · ".join(c for c in cells if c), proof))
    for s, m in must_pass:
        items.append((f"Bible §{s.split(' ')[0].rstrip('.')} must-pass: {m}", proof))
    if kind in ("3d", "2d", "vfx"):
        items.append(("Style lock (asset bible §1)", "contact sheet"))
    if kind == "2d":
        items.append(("Delivery size per ENVIRONMENT.md; alpha present; no halo on dark AND light", "alpha_check.py" + (" --circle" if prefix == "BDG" else "")))
        items.append(("Readable at its smallest display size (64/128 px preview)", "preview PNGs on the contact sheet"))
    if kind == "3d":
        items.append(("Budget: tris / texture / 1 material per mesh within the ENVIRONMENT.md class", "mesh_report.py"))
        items.append(("Every part in the Parts list visible in ≥ 1 of the 8 views", "render_views.py"))
        items.append(("(imported) scale vs R15, pivot at base centre, orientation, materials from ≥ 4 in-engine angles", "capture set"))
    if kind == "audio":
        items.append(("Matches its label on first listen; no music/voice bleed; silence trimmed", "listening_sheet.py"))
        items.append(("Peak −1 dBFS (SFX/voice) or −16 LUFS loudnorm (music); duration as briefed", "audio_post.py JSON"))
    items.append(("Content rules (docs/rules/GAME_RULES.md); no real IP/brands/logos; no text baked in", "contact sheet"))
    items.append(("the owner visual/listening approval", "review page / listening sheet"))
    out += [f"| {n} | {t} | {p} | |" for n, (t, p) in enumerate(items, 1)]
    if kind == "3d":
        out += ["", "## Parts list (3D only — fill from the concept image with vision)", "- <part> — <must be visible in view …>"]
        if concept and jsons:
            out += sides_section(os.path.join(ref_dir, jsons[-1]))
    out += ["", "## Result", "Intended goal / Delivered: **matches** | **deviates** (list every deviation). \"Close enough\" is not a result.", ""]
    return folder, "\n".join(out), (kind != "3d" or approved), led


def write(iid, repo, sprint, force, stdout):
    folder, text, ok, led = build(iid, repo, sprint)
    if stdout:
        print(text)
    else:
        path = os.path.join(repo, folder, "checklist.md")
        if os.path.exists(path) and not force:
            print(f"SKIP {iid}: {folder}/checklist.md exists (use --force to replace; diff it first)")
            return ok
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        print(f"CHECKLIST {iid} -> {folder}/checklist.md {'OK' if ok else 'NOT-APPROVED (3D without §2.6 row)'}")
        if led and led["status"] == "not-started":
            print(f"  next: python tools/assets/ledger.py set {iid} checklist-written")
    return ok


def selftest():
    import tempfile
    tmp = tempfile.mkdtemp(prefix="checklist_")
    os.makedirs(os.path.join(tmp, "docs", "design"))
    os.makedirs(os.path.join(tmp, "assets", "source", "enemies", "EN-SLIME", "ref"))
    open(os.path.join(tmp, "assets", "source", "enemies", "EN-SLIME", "ref", "EN-SLIME_ref_v2.json"), "w").write(
        '{"asymmetry": [{"part": "Sack", "side": "+X", "seen_in": ["front"], "note": "sack on his right"}]}')
    bible = ("# Bible\r\n### 2.6 Current approved concept references\r\n| Asset | img | notes | approval | scope |\r\n|---|---|---|---|---|\r\n"
             "| EN-SLIME | [EN-SLIME_ref_v2.png](../../assets/source/enemies/EN-SLIME/ref/EN-SLIME_ref_v2.png) | [Notes](../../assets/source/enemies/EN-SLIME/review.md) | [BATCH D1](../../assets/source/concept-review/BATCH_D1.md) | fodder |\r\n"
             "## 4. Characters\r\n### 4.2 Enemies\r\n| EN-SLIME | Field Rat | 0.3x | burglar mask | sack |\r\n| EN-SLIMEKING | not me | | | |\r\n"
             "## 3. Batch order\r\n| **B** | EN-SLIME, EN-MOLE | first |\r\n"
             "## 9. Sound effects\r\n| ID | Sound |\r\n| SFX-UI-* | Click, badge unlocked | 0.1-1.5 s |\r\n| SFX-POP-S/M/L/XL | pop | 0.3 s |\r\n\r\n"
             "Must pass (each SFX):\r\n- Peak -1 dBFS, no clipping.\r\n- Silence trimmed.\r\n\r\n")
    open(os.path.join(tmp, "docs", "design", "ASSET_BIBLE.md"), "w", newline="").write(bible)
    ledger = ("| EN-SLIME | Enemy / unit | D | concept-approved | T-02 |  |  |\r\n| EN-MOLE | Enemy / unit | D | not-started | T-04 |  |  |\r\n"
              "| SFX-UI-BADGE | SFX | A | not-started | T-01 |  | badge unlocked |\r\n| SFX-POP-M | SFX | A | not-started | T-05 |  |  |\r\n")
    open(os.path.join(tmp, "docs", "design", "ASSET_LEDGER.md"), "w", newline="").write(ledger)
    f1, t1, ok1, _ = build("EN-SLIME", tmp)
    f2, t2, ok2, _ = build("SFX-UI-BADGE", tmp)
    f3, t3, ok3, _ = build("EN-MOLE", tmp)
    write("EN-SLIME", tmp, None, False, False)
    again = write("EN-SLIME", tmp, None, False, False)
    try:
        build("EN-NOPE", tmp)
        unknown = False
    except SystemExit:
        unknown = True
    checks = [
        ("3D folder taken from the §2.6 link", f1 == "assets/source/enemies/EN-SLIME"),
        ("scale json found", "EN-SLIME_ref_v2.json" in t1),
        ("bible row copied, EN-SLIMEKING not matched", "Field Rat" in t1 and "not me" not in t1),
        ("sprint from ledger", "Sprint: T-02" in t1),
        ("3D gets 8-view + mesh_report rows", "render_views.py" in t1 and "mesh_report.py" in t1),
        ("audio gets listening/loudness rows, no mesh rows", "audio_post.py" in t2 and "mesh_report" not in t2),
        ("family row SFX-UI-* matched + section must-pass copied", "family / name-matched row" in t2 and "must-pass: Peak -1 dBFS" in t2),
        ("SFX-POP-M matched by the S/M/L/XL family", "SFX-POP-S/M/L/XL" in build("SFX-POP-M", tmp)[1]),
        ("batch-order mention is context, not a Must-pass row", "mention, context only" in t1 and "Brief §3." not in t1),
        ("3D without §2.6 row = NOT APPROVED", (not ok3) and "NOT APPROVED" in t3),
        ("existing checklist not overwritten", again and os.path.exists(os.path.join(tmp, f1, "checklist.md"))),
        ("unknown ID refused", unknown),
        ("sides section lists the asymmetry part with its axis", "## Sides (+X" in t1 and "- Sack: **+X** (seen in front)" in t1),
        ("NEGATIVE: no asymmetry => no sides section", "## Sides" not in build("EN-MOLE", tmp)[1] and sides_section(os.path.join(tmp, "nope.json")) == []),
    ]
    ok = True
    for n, g in checks:
        ok &= g
        print(f"{'PASS' if g else 'FAIL'}: selftest {n}")
    print(f"CHECKLIST SELFTEST {'PASS' if ok else 'FAIL'} ({tmp})")
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--sprint")
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--stdout", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return 0 if selftest() else 1
    if not a.ids:
        ap.error("give at least one bible ID (or --selftest)")
    ok = True
    for iid in a.ids:
        ok &= write(iid, a.repo, a.sprint, a.force, a.stdout)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
