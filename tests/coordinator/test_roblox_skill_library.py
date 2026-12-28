"""The general Roblox skill library (contrib/skills/roblox-*): every skill installs cleanly and stays
a short entry page with its references and licences (v0.181.16, 2026-11-02)."""
import os
import re

import pytest

from foundry_coordinator import skills_install as SI

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "contrib", "skills")
SKILLS = sorted(d for d in os.listdir(ROOT) if d.startswith("roblox-")
                and os.path.isdir(os.path.join(ROOT, d)))


def test_the_library_has_the_planned_skills():
    assert len(SKILLS) == 31          # v0.181.305: + the kit core skills (fast-lane, runtime-gate, sprint-resume, blender-asset)
    index = open(os.path.join(ROOT, "ROBLOX_SKILLS.md"), encoding="utf-8").read()
    for name in SKILLS:
        assert f"`{name}`" in index, f"{name} missing from ROBLOX_SKILLS.md"


@pytest.mark.parametrize("name", SKILLS)
def test_each_skill_is_a_short_entry_page_with_references_and_notices(name):
    d = os.path.join(ROOT, name)
    text = open(os.path.join(d, "SKILL.md"), encoding="utf-8").read()
    front = re.match(r"^---\nname: (.+)\ndescription: (.+)\n---\n", text)
    assert front, f"{name}: frontmatter must be name + description"
    assert front.group(1).strip() == name
    assert 60 <= len(front.group(2)) <= 400
    assert len(text.encode("utf-8")) <= 4600, f"{name}: SKILL.md over the entry-page budget"
    refs = os.path.join(d, "references")
    assert os.path.isfile(os.path.join(refs, "THIRD_PARTY_NOTICES.md"))
    named = set(re.findall(r"`(?:references/)?([a-z0-9-]+\.md)`", text.split("## References")[-1]))
    assert named, f"{name}: no references listed"
    for f in named:
        assert os.path.isfile(os.path.join(refs, f)), f"{name}: listed reference {f} missing"
    # every copied file names its source and licence on its first line
    for f in os.listdir(refs):
        if f in ("THIRD_PARTY_NOTICES.md",):
            continue
        first = open(os.path.join(refs, f), encoding="utf-8").readline()
        if first.startswith("<!-- From "):
            assert "MIT" in first and "commit" in first


# words that begin like a skill's name and are none: the sources, packages, a header, a route
NO_SKILL = {"roblox-brain", "roblox-skills", "roblox-ts", "roblox-docs", "roblox-agent", "roblox-std",
            "roblox-signature", "roblox-webhook"}


@pytest.mark.parametrize("name", SKILLS)
def test_every_skill_and_file_a_page_points_to_exists(name):
    d = os.path.join(ROOT, name)
    refs = os.path.join(d, "references")
    pages = [os.path.join(d, "SKILL.md")] + [os.path.join(refs, f) for f in sorted(os.listdir(refs))
                                             if f != "THIRD_PARTY_NOTICES.md"]
    dead = []
    for page in pages:
        text = open(page, encoding="utf-8").read()
        text = re.sub(r"\A<!--.*?-->|https?://\S+", "", text, flags=re.S)      # where it came from, the web
        text = re.sub(r"^Portions adapted .*$", "", text, flags=re.M)
        for skill in re.findall(r"(?<![\w./-])roblox-[a-z0-9-]*[a-z0-9]", text):
            if skill not in SKILLS and skill not in NO_SKILL:
                dead.append((os.path.basename(page), skill))
        for link in re.findall(r"\]\(([^)#:]+\.md)\)", text):
            if not os.path.isfile(os.path.join(os.path.dirname(page), link)):
                dead.append((os.path.basename(page), link))
        for other, f in re.findall(r"`(roblox-[a-z0-9-]+)` \(`([a-z0-9-]+\.md)`\)", text):
            if not os.path.isfile(os.path.join(ROOT, other, "references", f)):
                dead.append((os.path.basename(page), f"{other}/{f}"))
        text = re.sub(r"`roblox-[a-z0-9-]+` \(`[a-z0-9-]+\.md`\)", "", text)
        for f in re.findall(r"`(?:references/)?([a-z0-9-]+\.md)`|(?<![\w./-])references/([\w-]+\.md)", text):
            if not os.path.isfile(os.path.join(refs, f[0] or f[1])):
                dead.append((os.path.basename(page), f[0] or f[1]))
    assert not dead, dead


@pytest.mark.parametrize("name", SKILLS)
def test_the_installer_finds_each_skill(name):
    assert SI._ok_name(name)
    assert SI.find_source("anyproject", name) is not None


def test_contested_api_claims_follow_the_roblox_reference():
    """The API reference lists Lighting.LightingStyle as read-write, but a live server refused the
    write ("lacking capability PluginOrOpenCloud", 2026-11-02, GF-LOOK1 on the TEST place):
    roblox-brain's note (set it in Studio) was right. The entry page states what the game does."""
    wb = open(os.path.join(ROOT, "roblox-world-building", "SKILL.md"), encoding="utf-8").read()
    assert "`Lighting.LightingStyle`" in wb and "can NOT be set by game scripts" in wb
    assert "PluginOrOpenCloud" in wb and "`$properties`" in wb
