"""The Automation page's settings: the arrow back to the default is there whenever a value of its
own is stored, also one that equals the default, and one press takes that value out. Run in node
against the real page script."""
import shutil

import pytest

from tests.test_automation_ui import _script
from tests.test_control_ui_behavior import between, run_js

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")

STUBS = """
const S = {schema: {fields: [{key: "old.search", alias_of: "automation.search"}]}, draft: null, deployed: {settings: {}}};
const doc = () => S.draft || S.deployed, edit = f => f(S.draft), announce = () => {}, ownerMode = () => S.owner;
const ROLE_BINDING = {}, storeErr = () => "";
const f = {key: "automation.search", type: "bool", default: false, label: "Search", admin_only: true};
S._fieldIndex = {[f.key]: f};
const html = settings => { S.draft = {settings}; return fieldHtml(f); };
const arrow = settings => html(settings).includes('data-act="set-reset"');
"""


def page(tmp_path, body):
    s = _script()
    return run_js(tmp_path, between(s, "function getPath(", "const STATE_ICON") + between(s, "function settingVal(", "function bynameVal(")
                  + between(s, "function fieldHtml(", "// the config store's own validation")
                  + between(s, "function resetField(", "async function ensureSchema") + STUBS + body)


def test_the_arrow_is_there_whenever_a_value_of_its_own_is_stored(tmp_path):
    out = page(tmp_path, """
console.log(JSON.stringify({
  nothing: arrow({}), other: arrow({automation: {max_agents: 2}}), changed: arrow({automation: {search: true}}),
  same: arrow({automation: {search: false, max_agents: 2}}), alias: arrow({old: {search: false}})}));
""")
    assert out == {"nothing": False, "other": False, "changed": True, "same": True, "alias": True}


def test_a_table_of_names_has_it_only_when_it_holds_one(tmp_path):
    out = page(tmp_path, """
Object.assign(f, {key: "lanes.*", prefix: "lanes", type: "submap", default: {}, skip: ["enabled"], admin_only: false});
console.log(JSON.stringify([arrow({}), arrow({lanes: {enabled: true}}), arrow({lanes: {one: {kind: "x"}}})]));
""")
    assert out == [False, False, True]


def test_one_press_takes_the_value_out_and_leaves_the_others(tmp_path):
    out = page(tmp_path, """
html({automation: {search: false, max_agents: 2}, old: {search: true}});
resetField(f.key);
console.log(JSON.stringify([S.draft.settings, arrow(S.draft.settings)]));
""")
    assert out == [{"automation": {"max_agents": 2}, "old": {}}, False]


def test_who_may_not_change_the_setting_has_no_arrow(tmp_path):
    assert page(tmp_path, """S.owner = true;
console.log(JSON.stringify([arrow({automation: {search: false}}), arrow({automation: {search: true}})]));""") == [False, False]
