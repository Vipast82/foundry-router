"""A runner module for the player walk's command line: `walk`, one answer per line on stdin."""
import json
import sys


def main() -> int:
    rid = sys.argv[sys.argv.index("--run-id") + 1]
    assert "walk" in sys.argv and "--reset" in sys.argv

    def say(**k):
        print("FOUNDRY-WALK", rid, json.dumps(k), flush=True)
    say(ok=True, ready=True)
    for ln in sys.stdin:
        if json.loads(ln)["do"] == "end":
            break
        say(ok=True, image="aW1n", size=[1920, 1080])
    say(ok=True, end=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
