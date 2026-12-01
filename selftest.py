# Offline check of the spec -> Slack blocks path (no Slack calls).
# Run from the Hermes checkout so its modules import:
#   cd ~/.hermes/hermes-agent && venv/bin/python ~/.hermes/plugins/slack-cards/selftest.py
import importlib.util
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.getcwd())
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("slack_cards", os.path.join(here, "__init__.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
if m._deps["state"] != "ready":
    m._install_deps()
assert m._deps["state"] == "ready", m._deps
assert m._deps_current()

generated = subprocess.run([m.node_bin(), "render.mjs", "prompt"], cwd=here, capture_output=True, text=True,
                           check=True).stdout
assert generated == open(os.path.join(here, "catalog-prompt.txt")).read(), \
    "catalog-prompt.txt is stale: node render.mjs prompt > catalog-prompt.txt"

el = lambda t, props, children=(): {"type": t, "props": props, "children": list(children)}
good = {"root": "c", "elements": {
    "c": el("Card", {"title": "🟡 <http://a.com|a.com> backlog", "subtitle": "last 6h UTC"}, ["f", "ch", "t", "a", "n"]),
    "f": el("Fields", {}, ["f1"]),
    "f1": el("Field", {"label": "Queued", "value": 2812}),
    "ch": el("Chart", {"title": "jobs per cell", "chart": {"type": "bar", "categories": ["av", "mq"],
                                                          "series": [{"name": "jobs", "values": [1, 2]}]}}),
    "t": el("Table", {"headers": ["Job", "Runs"], "rows": [["X", 1]], "align": ["left", "right"]}),
    "a": el("Actions", {}, ["l"]),
    "l": el("LinkButton", {"label": "Grafana", "url": "https://grafana.example.com"}),
    "n": el("Text", {"content": "Prometheus", "style": "muted"}),
}}
out = m.render(good)
types = [b["type"] for b in out["blocks"]]
assert types == ["header", "layout", "actions"], types  # subtitle and muted footer stripped
assert out["blocks"][0]["text"]["text"] == "🟡 a.com backlog"
rows = [[i["block"]["type"] for i in r["items"]] for r in out["blocks"][1]["rows"]]
assert rows == [["section"], ["data_visualization"], ["data_table"]], rows
assert m.LINK_ACTION_RE.match(out["blocks"][2]["elements"][0]["action_id"])

bad = {"root": "c", "elements": {"c": el("Card", {}, ["x"]), "x": el("Chart", {"title": "t", "chart": {
    "type": "bar", "categories": ["a"], "series": [{"name": "s", "values": [1, 2]}]}})}}
assert m.render(bad)["issues"], "invalid spec must return issues"
assert "Button:" not in m.SCHEMA["description"].replace("LinkButton:", "")
assert "slack_card" in m.slack_prompt_section({"platform": "slack"})
assert m.slack_prompt_section({"platform": "discord"}) == ""
# A turn that posted a card ends silent, keeping MEDIA lines; the next turn's answer is delivered.
m._turn_start(session_id="s1")
m._carded["s1"] = "111.222"  # what slack_card does after Slack accepts the card
assert m._drop_text_after_card(response_text="Takeaway.", session_id="s1") == "[SILENT]"
assert m._drop_text_after_card(response_text="Next answer.", session_id="s1") is None
m._carded["s1"] = "111.222"
assert m._drop_text_after_card(response_text="Summary.\nMEDIA:/output/inv.md", session_id="s1") == 'MEDIA:"/output/inv.md"'
m._carded["s1"] = "111.222"
assert m._drop_text_after_card(response_text="See MEDIA:/output/a.md and MEDIA: /output/deploy review.md.",
                               session_id="s1") == 'MEDIA:"/output/a.md"\nMEDIA:"/output/deploy review.md"'
# Unknown-extension and extension-less files Hermes would deliver are kept too.
d = tempfile.mkdtemp()
for name in ("run.log", "Caddyfile"):
    open(os.path.join(d, name), "w").write("x")
m._carded["s1"] = "111.222"
kept = m._drop_text_after_card(response_text=f"See MEDIA:{d}/run.log and MEDIA:{d}/Caddyfile", session_id="s1")
assert kept == f'MEDIA:"{d}/run.log"\nMEDIA:"{d}/Caddyfile"', kept
from gateway.platforms.base import BasePlatformAdapter
assert [p for p, _ in BasePlatformAdapter.extract_media(kept)[0]] == [f"{d}/run.log", f"{d}/Caddyfile"]
m._carded["s2"] = "333.444"  # a card turn that ended without a final text must not silence the next turn
m._turn_start(session_id="s2")
assert m._drop_text_after_card(response_text="Answer.", session_id="s2") is None
# A user message steered in after the card's tool result keeps the closing text.
card_result = {"role": "tool", "content": '{"posted": true, "ts": "555.666"}'}
m._carded["s3"] = "555.666"
m._steered_after_card(session_id="s3", conversation_history=[{"role": "user"}, card_result])
assert m._carded.get("s3") == "555.666", "the turn's own request must not count as steering"
m._steered_after_card(session_id="s3", conversation_history=[card_result, {"role": "user", "content": "continue"}])
assert m._carded.get("s3") == "555.666", "a synthetic user row is not a steer"
m._steered_after_card(session_id="s3", conversation_history=[card_result, {"role": "user", "content": "and av?",
                                                                            "display_kind": "steer"}])
assert m._drop_text_after_card(response_text="av is fine.", session_id="s3") is None
# No subtitle, no Text but the Next action line, plain table cells.
fluff = {"root": "c", "elements": {
    "c": el("Card", {"title": "RLS1 - 2 commits", "subtitle": "scope"}, ["t", "x", "n", "a"]),
    "x": el("Text", {"content": "All other queues are empty."}),
    "a": el("Text", {"content": "*Next action: Mahmoud* - check the billing job."}),
    "t": el("Table", {"caption": "Commits", "headers": ["Commit", "Summary"],
                      "rows": [["`03d5e55b`", "**Fix** [D1](https://x.com/D1)"]]}),
    "n": el("Text", {"content": "Source: Phabricator", "style": "muted"}),
}}
out = m.render(fluff)
assert [b["type"] for b in out["blocks"]] == ["header", "layout", "section"], out["blocks"]
assert out["blocks"][2]["text"]["text"].startswith("*Next action: Mahmoud*"), out["blocks"][2]
cells = [c["text"] for c in out["blocks"][1]["rows"][0]["items"][0]["block"]["rows"][1]]
assert cells == ["03d5e55b", "Fix D1"], cells
# Every Next action spelling survives; plain text does not.
for line in ("Next action: x", "*Next action: x*", "**Next action**: x", "*Next action*: x", "_Next action:_ x",
             "👉 Next action: x", ":point_right: *Next action:* x"):
    assert m._is_next_action(line), line
assert not m._is_next_action("Watching until 10:18 UTC")
# A card whose content is only text (an inconclusive result, a status note) is refused, so the model answers in text.
for body in ({"t": el("Text", {"content": "Rollbar timed out, so the window is unchecked."})},
             {"t": el("Text", {"content": "*Next action: Mahmoud* - rerun the check."})}):
    only_text = {"root": "c", "elements": {"c": el("Card", {"title": "🟡 Inconclusive"}, list(body)), **body}}
    issues = m.render(only_text).get("issues")
    assert issues and "plain text" in issues[0], issues
# A title placed on the Card element instead of in props still becomes the header.
misplaced = {"root": "c", "elements": {"c": {"type": "Card", "title": "🟢 Cells", "props": {}, "children": ["t"]},
                                       "t": el("Table", {"caption": "Cells", "headers": ["Cell"], "rows": [["mq"]]})}}
out = m.render(misplaced)
assert out["blocks"][0]["type"] == "header" and out["blocks"][0]["text"]["text"] == "🟢 Cells", out["blocks"][0]
hooks = {}
class Ctx:
    def __getattr__(self, name):
        return lambda *a, **k: None
    def register_hook(self, name, cb, **k):
        hooks[name] = cb
m.register(Ctx())
assert hooks == {"pre_llm_call": m._turn_start, "pre_api_request": m._steered_after_card,
                 "transform_llm_output": m._drop_text_after_card}, hooks
print("OK")
