"""Let Claude or ChatGPT go on, on the router's own machine (v0.181.403, docs/USAGE_GUARD.md):

    docker compose exec foundry-router python -m foundry_router.usage_go_on

The last resort, for when the sign-in or the admin key is lost. It shows what is stopped and why,
asks for the cause and for the same typed sentence as the page, and lets that provider go on
without a check. With --new-key it lets the page make an admin key for ten minutes, for a router
whose only admin key is a coordinator's. It is written down like every other step, and the page shows it. It needs a
terminal with somebody at it. The router may be running: it reads the stop anew for every call.
"""

from __future__ import annotations

import argparse
import sys
import time
from types import SimpleNamespace
from typing import Callable, Optional

ACTOR = "the command on the router's machine"


def _guard(db_path, config_path):
    from .config import ConfigStore
    from .control_center import ControlCenter
    from .db import Database
    from .usage_guard import UsageGuard
    store = ConfigStore(config_path)
    store.load()
    db = Database(db_path)
    return UsageGuard(SimpleNamespace(config_store=store, db=db, control=ControlCenter(db),
                                      pool=None))


def run(guard, which: str = "", ask: Callable[[str], str] = input,
        say: Callable[[str], None] = print) -> int:
    from .usage_stop import PROVIDERS, StopError, confirm_text
    stops = [s for s in guard.stops() if not which or s["provider"] == which]
    if not stops:
        say("Nothing is stopped." if not which else f"{PROVIDERS[which]} is not stopped.")
        return 0
    for s in stops:
        who, acct = s["name"], s["account"]              # (v0.181.425: each Claude account by itself)
        say(f"\n{who} is stopped since {time.strftime('%Y-%m-%d %H:%M', time.localtime(s['since']))}: "
            f"{s['title']}\n{s['detail']}\n")
        try:
            cause = ask("What was the cause (empty = leave it stopped)? ").strip()
            if not cause:
                say(f"{who} stays stopped.")
                continue
            change = ask("What did you change (fewer agents, a fix, a new limit)? ").strip() \
                if s["kind"] != "cache" else ""
            guard.set_cause(ACTOR, cause, change, s["provider"], acct)
            guard.override(ACTOR, ask(f"To let {who} go on without a check, type: "
                                      f"{confirm_text(s['provider'])}\n"), s["provider"], acct)
        except StopError as e:
            say(f"{who} stays stopped: {e}")
            return 1
        say(f"{who} goes on. It stops again at a further {guard.cfg.again_after_pct:g}% of the week.")
    return 0


def main(argv: Optional[list] = None) -> int:
    from .config import config_path, data_dir
    from .usage_stop import PROVIDERS
    ap = argparse.ArgumentParser(prog="python -m foundry_router.usage_go_on",
                                 description="Let Claude or ChatGPT go on after a usage stop.")
    ap.add_argument("provider", nargs="?", choices=list(PROVIDERS))
    ap.add_argument("--new-key", action="store_true",
                    help="let the page make an admin key within the next ten minutes")
    a = ap.parse_args(argv)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("This needs a terminal with a person at it.", file=sys.stderr)
        return 2
    db, conf = data_dir() / "foundry.sqlite", config_path()
    if not (db.is_file() and conf.is_file()):
        print(f"No router here: {db} or {conf} is missing.", file=sys.stderr)
        return 2
    if a.new_key:
        _guard(db, conf).open_keys(ACTOR)
        print("The page can make an admin key for ten minutes: Access -> Clients & Keys.")
        return 0
    return run(_guard(db, conf), a.provider or "")


if __name__ == "__main__":
    sys.exit(main())
