"""Which place the Studio gate may write to and play (v0.181.367).

Before a push, a gate, scripted calls or bot matches touch Studio, the runner reads the open
place's id and universe id and checks them here:

- a LIVE universe, a LIVE place or a never-publish place is always refused. No flag, setting or
  environment value turns that off;
- a kit game's Studio must have the game's TEST place open: any other place, a local file (place
  id 0), or a game with no TEST ids is refused, with what to do;
- on a Studio slot the slot's own place (Access -> Machines) takes the TEST place's role: Roblox
  allows one edit session per place and account, so every slot opens its own copy.

Where the ids come from: the project's settings ([roblox], handed over by the coordinator as
`--place-ids`, on a slot as FOUNDRY_GATE_PLACE_IDS, and kept in the checkout's git folder for a
command line without the flag, `keep`), the slot's own STUDIO_OPEN and ROJO_NEVER_PLACE_IDS, and
the game's game.toml [ids]. TEST: the first of those that has one. LIVE and never-publish: all
of them together.

AnimalUprising (`strict` false) runs from restored place files with names of their own: only the
LIVE refusal applies there, and only once its settings hold LIVE ids. Without them nothing is
read and nothing changes.
"""

from __future__ import annotations

import os
import re
from typing import Optional

from foundry_automation.roblox_settings import parse_place_ids

ENV = "FOUNDRY_GATE_PLACE_IDS"
# the start of every refusal: the coordinator's auto-heal knows the stop by it (autoheal.py)
START = "wrong place in Studio"
NOTHING = "Nothing was written or played"
SETTINGS = "Automation -> Settings (roblox.test_place_id and roblox.test_universe_id)"

PLACE_READ = ('return string.format("FOUNDRY PLACE %.0f %.0f", game.PlaceId, game.GameId)')
PLACE_RE = re.compile(r"FOUNDRY PLACE (\d{1,20}) (\d{1,20})(?!\d)")
MOVED = f"{START}: another place was opened during the run"
KEPT = "place-ids"               # <the repo's git folder>/foundry/place-ids (keep)


# v0.181.371 (plan 8.2 step 7): a slot whose Roblox account is recorded (Access -> Machines) is
# used only while its Studio is signed in to that account
ACCOUNT_ENV = "FOUNDRY_GATE_ROBLOX_USER"
ACCOUNT_START = "wrong Roblox account in Studio"
ACCOUNT_READ = ('local ok, id = pcall(function() return game:GetService("StudioService")'
                ':GetUserId() end) return ok and string.format("FOUNDRY ACCOUNT %s %%.0f", id) or '
                '"FOUNDRY ACCOUNT %s ?"')


def account_read(nonce: str) -> str:
    """The question; `nonce` is in the answer, so a line the game printed is never taken for it."""
    return ACCOUNT_READ % (nonce, nonce)


def account_said(text: str, nonce: str) -> str:
    """The id in the answer to account_read ('?' = Studio cannot say, '' = no answer)."""
    m = re.search(rf"FOUNDRY ACCOUNT {re.escape(nonce)} (\d{{1,20}}|\?)(?!\d)", str(text or ""))
    return m.group(1) if m else ""


class PlaceRuleError(Exception):
    """The ids the rule needs cannot be read (a broken game.toml, a malformed flag)."""


def _whole(v, what: str) -> int:
    """A place or universe id (0 = not known)."""
    if v in (None, ""):
        return 0
    if isinstance(v, bool) or not re.fullmatch(r"\d{1,20}", str(v).strip()):
        raise PlaceRuleError(f"{what} = {str(v)[:40]!r} is not a place or universe id")
    return int(str(v).strip())


def kept_path(repo: str) -> str:
    """The file `keep` writes: in the git folder every worktree of the checkout shares, so no
    commit can change it. '' when the folder is no git checkout."""
    p = os.path.join(str(repo or ""), ".git")
    try:
        if os.path.isfile(p):                       # a worktree: "gitdir: <its folder>"
            with open(p, encoding="utf-8") as f:
                p = os.path.join(repo, f.read().split("gitdir:", 1)[1].strip())
            with open(os.path.join(p, "commondir"), encoding="utf-8") as f:
                p = os.path.join(p, f.read().strip())
    except (OSError, UnicodeDecodeError, IndexError):
        return ""
    return os.path.join(p, "foundry", KEPT) if repo and os.path.isdir(p) else ""


def keep(profile) -> None:
    """The coordinator leaves the project's ids beside its checkout: a session that runs the
    runner without `--place-ids` is held to the same LIVE ids. No ids set (AnimalUprising
    today) = no file. Never raises."""
    from foundry_automation.roblox_settings import format_place_ids, place_ids
    try:
        path = kept_path(str(getattr(profile, "workspace", "") or ""))
        if not path:
            return
        text = format_place_ids(place_ids(profile))
        try:
            with open(path, encoding="utf-8") as f:
                old = f.read().strip()
        except FileNotFoundError:
            old = ""
        if text == old:
            return
        if not text:
            os.remove(path)
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".new", "w", encoding="utf-8", newline="\n") as f:
            f.write(text + "\n")
        os.replace(path + ".new", path)
    except (OSError, UnicodeDecodeError):
        return


def _kept(repo: str) -> str:
    path = kept_path(repo)
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as e:
        raise PlaceRuleError(f"the project's place ids cannot be read ({_why(e)})") from None


def _why(e: Exception) -> str:
    """An error without the path: these texts reach the project's owner."""
    return str(getattr(e, "strerror", None) or type(e).__name__)


def toml_ids(repo: str, show=None) -> Optional[dict]:
    """game.toml's [ids], or None when the game has no game.toml. A file that is there and
    cannot be read raises: the TEST and LIVE ids come from it. `show(path)` reads the file at
    HEAD: one deleted in the working tree still counts."""
    import tomllib
    path = os.path.join(repo, "game.toml")
    try:
        with open(path, "rb") as f:
            text = f.read().decode("utf-8-sig")
    except FileNotFoundError:
        text = show("game.toml") if show is not None else None
        if text is None:
            return None
    except (OSError, UnicodeDecodeError) as e:
        raise PlaceRuleError(f"game.toml cannot be read ({_why(e)})") from None
    try:
        doc = tomllib.loads(text)
    except ValueError as e:
        raise PlaceRuleError(f"game.toml cannot be read ({e})") from None
    ids = doc.get("ids")
    if ids is None:
        ids = {}
    if not isinstance(ids, dict):
        raise PlaceRuleError("game.toml [ids] is not a table")
    return {k: _whole(ids.get(k), f"game.toml [ids] {k}")
            for k in ("test_universe", "test_place", "live_universe", "live_place")}


def slot_ids(environ=None) -> dict:
    """On a Linux Studio slot: the place its Studio is set to open, and its never-sync places
    (its own place on that list is refused like any other: one of the two is wrong)."""
    e = os.environ if environ is None else environ
    link = str(e.get("STUDIO_OPEN") or "")
    out: dict = {}
    for key, name in (("test_place", "placeId"), ("test_universe", "universeId")):
        m = re.search(name + r":(\d{1,20})(?!\d)", link)
        if m and int(m.group(1)):
            out[key] = int(m.group(1))
    if out.get("test_place"):
        out["slot"] = "this slot"
    else:
        out = {}
    never = [int(x) for x in str(e.get("ROJO_NEVER_PLACE_IDS") or "").split()
             if re.fullmatch(r"\d{1,20}", x) and int(x)]
    if never:
        out["never"] = never
    return out


def rule(repo: str, *, strict: bool = True, flag: str = "", show=None, environ=None
         ) -> Optional[dict]:
    """The rule for this run, or None when there is nothing to check (AnimalUprising without
    LIVE ids). Raises PlaceRuleError."""
    e = os.environ if environ is None else environ
    given, beside = [], _kept(repo)
    for raw, what in ((e.get(ENV) or "", ENV), (flag or "", "--place-ids"),
                      (beside, "the project's place ids")):
        if raw:
            try:
                given.append(parse_place_ids(raw))
            except ValueError as err:
                raise PlaceRuleError(f"{what}: {err}") from None
    live_u = {g["live_universe"] for g in given if g.get("live_universe")}
    never = {x for g in given for x in g.get("never") or []}
    if not strict:
        if not live_u and not never:
            return None
        return {"strict": False, "test_place": 0, "test_universe": 0, "slot": "",
                "live_universes": live_u, "never": never}
    toml = toml_ids(repo, show) or {}
    here = slot_ids(e)
    if toml.get("live_universe"):
        live_u.add(toml["live_universe"])
    if toml.get("live_place"):
        never.add(toml["live_place"])
    never |= set(here.get("never") or [])
    out = {"strict": True, "test_place": 0, "test_universe": 0, "slot": "",
           "live_universes": live_u, "never": never}
    # a slot's own place before the kept file and game.toml, which name the workstation's
    kept = given.pop() if beside else {}
    for src in given + [here, kept, toml]:
        # one source's place and universe go together: never the place of one and the
        # universe of another
        if src.get("test_place") or src.get("test_universe"):
            out.update(test_place=int(src.get("test_place") or 0),
                       test_universe=int(src.get("test_universe") or 0),
                       slot=str(src.get("slot") or ""))
            break
    return out


def guard(r: dict, place: int) -> str:
    """One line of Luau in front of every write: Studio may open another place between the
    check and the write, so the write itself looks again."""
    if r["strict"]:
        bad = f"game.PlaceId~={int(place)}"
    else:
        bad = " or ".join([f"game.GameId=={int(x)}" for x in sorted(r["live_universes"])]
                          + [f"game.PlaceId=={int(x)}" for x in sorted(r["never"])])
    return (f'if {bad} then error(string.format("{MOVED} (%.0f). {NOTHING} there",'
            'game.PlaceId),0) end ')


def _named(place: int, universe: int) -> str:
    return f"{place}" + (f" (universe {universe})" if universe else "")


def wanted(r: dict) -> str:
    """The place this rule wants open, in words."""
    if r["slot"]:
        whose = "this slot's own place" if r["slot"] == "this slot" else f"{r['slot']}'s own place"
    else:
        whose = "the game's TEST place"
    if r["test_place"]:
        return f"{whose} {_named(r['test_place'], r['test_universe'])}"
    if r["test_universe"]:
        return f"a place of the game's TEST universe {r['test_universe']}"
    return whose


def refusal(r: Optional[dict], place: int, universe: int) -> str:
    """'' when the open place may be written to and played, else the refusal."""
    if r is None:
        return ""
    if universe and universe in r["live_universes"] or place and place in r["never"]:
        both = r["test_place"] in r["never"] or r["test_universe"] in r["live_universes"]
        return (f"{START}: the open place {_named(place, universe)} is LIVE (or on the "
                f"never-publish list). {NOTHING}. Foundry never pushes to, gates or plays LIVE: "
                + (f"the ids name {wanted(r)} as LIVE too, so correct them (Automation -> "
                   "Settings, game.toml [ids], a slot's place on Access -> Machines)" if both
                   else f"close it and open {wanted(r)} in Studio"))
    if not r["strict"]:
        return ""
    have_test = r["test_place"] or r["test_universe"]
    if not have_test:
        what = (f"The open place is {_named(place, universe)}. If that is the TEST place, enter "
                "its ids" if place else
                "The open place is a local file (place id 0): publish it to a TEST experience "
                "first (File > Publish to Roblox As), then enter that place's ids")
        return (f"{START}: this game has no TEST place id, so Foundry cannot tell the TEST "
                f"place from another. {NOTHING}. {what} in {SETTINGS} and in game.toml [ids] "
                "(test_place, test_universe), then run it again")
    if not place:
        return (f"{START}: the open place is a local file (place id 0), so Foundry cannot tell "
                f"that it is {wanted(r)}. {NOTHING}. Open that place from Roblox (File > Open "
                "from Roblox); to keep this file's content, publish it over that place first "
                "(File > Publish to Roblox As)")
    ok = place == r["test_place"] if r["test_place"] else True
    if r["test_universe"]:
        # a universe Studio does not know yet (0) counts against a rule that has only that
        ok = ok and (universe == r["test_universe"] or (not universe and bool(r["test_place"])))
    if ok:
        return ""
    return (f"{START}: the open place is {_named(place, universe)}, not {wanted(r)}. {NOTHING}. "
            f"Open {wanted(r)} in Studio. If the open place is the right one, correct the ids "
            + (f"of {r['slot']} on Access -> Machines" if r["slot"] else
               f"in {SETTINGS} and in game.toml [ids]"))


def account_wanted(environ=None) -> int:
    """The Roblox user id this slot must be signed in to (0 = none recorded: nothing to check).
    A value that is no id stops the run: PlaceRuleError."""
    e = os.environ if environ is None else environ
    return _whole(e.get(ACCOUNT_ENV) or "", ACCOUNT_ENV)


def account_refusal(want: int, got: str) -> str:
    """'' when Studio is signed in to `want`. `got`: ACCOUNT_RE's answer, '?' = it cannot say."""
    if got == str(want):
        return ""
    is_ = ("nobody is signed in to Roblox" if got == "0" else
           "Studio cannot say which Roblox account is signed in" if got == "?" else
           f"Studio is signed in to Roblox user {got}")
    return (f"{ACCOUNT_START}: {is_}, and this slot is recorded for Roblox user {want}. {NOTHING}. "
            f"Sign in to Roblox user {want} on the slot's desktop, or correct the record "
            "(Access -> Machines)")


def gaps(toml: Optional[dict], settings: dict) -> list:
    """What differs or cannot be right in the two places the ids are kept: game.toml [ids]
    (None = the game has none) and the project's [roblox] settings. Texts, for the doctor and
    the settings page; [] when all is well."""
    out = []
    s = {k: settings.get(k) or 0 for k in ("test_universe", "test_place", "live_universe")}
    never = set(settings.get("never") or [])
    if toml is not None:
        for key in ("test_universe", "test_place", "live_universe"):
            if int(toml.get(key) or 0) != int(s[key]):
                out.append(f"game.toml [ids] {key} = {toml.get(key) or 0}, the project's "
                           f"roblox.{key}_id = {s[key]}")
        lp = int(toml.get("live_place") or 0)
        if lp and lp not in never:
            out.append(f"game.toml [ids] live_place = {lp} is not in the project's "
                       "roblox.never_publish_place_ids")
    t = toml or {}
    lives = {x for x in (s["live_universe"], t.get("live_universe") or 0) if x}
    nevers = never | ({t["live_place"]} if t.get("live_place") else set())
    for x in dict.fromkeys(x for x in (s["test_universe"], t.get("test_universe") or 0) if x):
        if x in lives:
            out.append(f"the TEST universe {x} is also the LIVE universe: every gate is refused")
    for x in dict.fromkeys(x for x in (s["test_place"], t.get("test_place") or 0) if x):
        if x in nevers:
            out.append(f"the TEST place {x} is also a LIVE or never-publish place: every gate "
                       "is refused")
    return out


def notes(profile) -> Optional[list]:
    """What the owner should know about a project's place ids: the gaps() between its settings
    and its checkout's game.toml, a game.toml that cannot be read, a game with no TEST id.
    None = nothing to compare (AnimalUprising as it is). For the doctor and, through the
    coordinator's heartbeat, the settings page."""
    from foundry_automation.roblox_settings import is_kit, place_ids
    mine = place_ids(profile)
    try:
        toml = toml_ids(str(getattr(profile, "workspace", "") or ""))
    except PlaceRuleError as e:
        return [f"{e}: every push, gate and playtest stops until it can be read"]
    if toml is None and not mine and not is_kit(profile):
        return None
    out = gaps(toml, mine)
    if out:
        out.append("where they differ the project's settings decide the TEST place, and a LIVE "
                   "id in either is refused: make the two agree (Automation -> Settings, and "
                   "game.toml [ids])")
    if (toml is not None or is_kit(profile)) and not any(
            mine.get(k) or (toml or {}).get(k) for k in ("test_place", "test_universe")):
        out.append("the game has no TEST place id: every push, gate and playtest is refused "
                   "until roblox.test_place_id is set")
    return out
