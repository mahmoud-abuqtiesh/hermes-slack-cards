import hashlib
import json
import logging
import re
import shutil
import subprocess
import threading
from functools import lru_cache
from pathlib import Path

from agent.secret_scope import get_secret
from gateway.session_context import get_session_env
from tools.registry import tool_error, tool_result

logger = logging.getLogger(__name__)

HERE = Path(__file__).parent

CARD_RULES = """\
CARD RULES (these override the catalog where they differ):
- Every number, name and link comes from a tool result in this conversation. Never invent or sample data.
- Card title: a status emoji when the subject has a status (🟢 🟡 🔴), then the subject, and the time window when it matters. No subtitle.
- Fields: 0-3 headline numbers about the subject that the chart or table does not already show, such as `Queued now: 226`. Never the window, scope, coverage, sources or data quality, such as `Cells reporting: 3 (gl runs none)`. Skip Fields when the chart or table says it all.
- Chart for a trend over time (line or area, at most 20 points) or a comparison across categories (bar); pie only for shares of a whole. At most 2 charts. Chart titles max 50 chars; category, series and segment labels max 20 chars, so abbreviate them in the chart and keep full names in the table.
- Never put a Chart and a Table of the same numbers in one card. Pick the chart for a shape or comparison, the table for exact values; use both only when the table has other columns.
- Table for row data, about 10 rows at most. Right-align numeric columns. Always set a `caption` of one to three words naming the rows, such as "Commits" or "Cells", never the card title or a sentence; without one Slack shows "Table". Cells are plain text: no backticks, bold or markdown links; put links in LinkButtons. Leave out columns that are mostly empty.
- Numbers are human-scaled: 594M, 1.5 s, 12.7k, not 593,755,017.
- If data retrieval failed or was partial, say so in the title (🟡 Inconclusive) and never show a healthy status on missing data.
- LinkButtons point at the exact item (dashboard panel, error, ticket, commit), not a homepage. At most 4.
- No subtitle and no Text except one bold `Next action: <owner> - <action>` line: no captions, summaries, sources, scope, method, link explanations or caveats. A card needs a chart, table or KPI fields; an answer that is only text is a plain reply, not a card.
- Call the tool as your first action, with no text before it; if you call more tools after the card, write no text with them, since that text posts as its own message. The card is the whole answer. In a channel, after it posts, your final reply is only its MEDIA: lines when you attach a file, otherwise exactly [SILENT]; any other text is dropped. In a DM or group DM, close with one short sentence that does not repeat the card. Only a new message from the user after the card gets a text answer."""

SCHEMA = {
    "name": "slack_card",
    "description": (
        "Post a native Slack card (KPI tiles, charts, table, link buttons) into the current Slack thread. "
        "`spec` is a json-render chat spec: {\"root\": \"<key>\", \"elements\": {\"<key>\": {\"type\", \"props\", "
        "\"children\": [keys]}}}. If the spec is invalid the tool returns the issues; fix them and call again.\n\n"
        + (HERE / "catalog-prompt.txt").read_text() + "\n\n" + CARD_RULES
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "spec": {
                "type": "object",
                "description": "json-render chat spec with a Card root.",
                "properties": {"root": {"type": "string"}, "elements": {"type": "object"}},
                "required": ["root", "elements"],
            },
        },
        "required": ["spec"],
    },
}

PROMPT_SECTION = (
    "## Slack cards\n"
    "On Slack you can post a native card with the `slack_card` tool (via `tool_call`; read its description "
    "with `tool_describe` first): KPI tiles, charts, a table and link buttons. Use it for structured, scannable "
    "answers and whenever the user asks for a card. The card is the whole answer: in a channel, your final reply after it is only "
    "its MEDIA: lines when you attach a file, otherwise exactly [SILENT]; in a DM or group DM, one short sentence that does not "
    "repeat the card."
)

LINK_ACTION_RE = re.compile(r"^link-")
SLACK_LINK_RE = re.compile(r"<([^|>]+)(?:\|([^>]+))?>")

# `hermes plugins update` pulls new code but leaves node_modules alone, so record which lockfile the
# installed deps came from and reinstall when it changes.
STAMP = HERE / "node_modules" / ".slack-cards-lock-sha256"


def _lock_hash():
    return hashlib.sha256((HERE / "package-lock.json").read_bytes()).hexdigest()


def _deps_current():
    return STAMP.is_file() and STAMP.read_text().strip() == _lock_hash()


_deps = {"state": "ready" if _deps_current() else "missing", "reason": None}


@lru_cache(maxsize=1)
def node_bin():
    """Hermes' own bundled Node (the one its npx MCP servers use), else node on PATH."""
    try:
        import pm
        runner = pm.ensure("node")
        found = shutil.which("node", path=runner.env.get("PATH", ""))
        if found:
            return found
    except Exception as exc:
        logger.debug("slack-cards: pm node lookup failed: %s", exc)
    return shutil.which("node") or "node"


def _install_deps():
    # Same executor `hermes plugins install` uses after its y/N prompt. Non-interactive installs
    # (Ansible) skip that prompt, so the plugin installs its own locked deps, honoring
    # security.allow_lazy_installs (explicit=False).
    try:
        from pm.workspace import install_node_sidecar
        reason = install_node_sidecar(HERE, explicit=False)
        if not reason:
            STAMP.write_text(_lock_hash())
    except Exception as exc:
        reason = str(exc)
    _deps.update(state="failed" if reason else "ready", reason=reason)
    log = logger.warning if reason else logger.info
    log("slack-cards: node deps %s%s", _deps["state"], f": {reason}" if reason else "")


def ensure_deps():
    if _deps["state"] == "missing":
        _deps["state"] = "installing"
        threading.Thread(target=_install_deps, name="slack-cards-npm-ci", daemon=True).start()


def plain_title(title):
    return SLACK_LINK_RE.sub(lambda m: m.group(2) or m.group(1), title)


DM_CHAT_TYPES = ("dm", "private", "direct", "")  # gateway/run_config_loaders.py _DM_CHAT_TYPES
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


# Elements that carry a card's content; without one, the card is just text and belongs in a plain reply.
CONTENT_TYPES = {"Chart", "Table", "Field", "Image"}


def _is_next_action(text):
    # "**Next action**:", "*Next action:*", "👉 Next action:" and ":point_right: Next action:" all count.
    return isinstance(text, str) and re.sub(r"^(?:[^A-Za-z:]|:[A-Za-z0-9+-]*:?)+", "",
                                            text.replace("*", "").replace("_", "")).lower().startswith("next action")


def _plain_cells(v):
    if isinstance(v, list):
        return [_plain_cells(x) for x in v]
    if isinstance(v, str):
        return MD_LINK_RE.sub(r"\1", plain_title(v)).replace("`", "").replace("**", "")
    return v


def render(spec):
    if _deps["state"] != "ready":
        return {"issues": [f"card renderer unavailable (node deps {_deps['state']}"
                           f"{': ' + _deps['reason'] if _deps['reason'] else ''}); reply in markdown this time"]}
    elements = spec.get("elements") or {}
    root = elements.get(spec.get("root")) or {}
    props = root.setdefault("props", {}) if isinstance(root.get("props", {}), dict) else {}
    # A weak model sometimes puts the title on the element instead of in props; Slack then shows no header.
    if not props.get("title") and isinstance(root.get("title"), str):
        props["title"] = root.pop("title")
    if isinstance(props.get("title"), str):
        props["title"] = plain_title(props["title"])
    # ponytail: the card rules forbid these, but a weak model writes them anyway; strip, don't reject
    props.pop("subtitle", None)
    dropped = {k for k, e in elements.items() if isinstance(e, dict) and e.get("type") == "Text"
             and not _is_next_action((e.get("props") or {}).get("content"))}
    for k in dropped:
        del elements[k]
    if not any(isinstance(e, dict) and e.get("type") in CONTENT_TYPES for e in elements.values()):
        return {"issues": ["a card needs a chart, table or KPI fields, and text alone is dropped from cards; "
                           "answer in plain text instead of a card"]}
    for e in elements.values():
        if not isinstance(e, dict):
            continue
        if dropped and isinstance(e.get("children"), list):
            e["children"] = [c for c in e["children"] if c not in dropped]
        if e.get("type") == "Table":
            t = e.get("props") or {}
            # data_table cells are raw_text: markdown shows literally
            for key in ("headers", "rows"):
                if isinstance(t.get(key), list):
                    t[key] = _plain_cells(t[key])
    out = subprocess.run([node_bin(), "render.mjs"], cwd=HERE, input=json.dumps(spec), capture_output=True,
                         text=True, timeout=30)
    if out.returncode != 0:
        return {"issues": [f"renderer failed: {out.stderr.strip()[-500:]}"]}
    return json.loads(out.stdout)


def slack_card(args, session_id=None, **kw):
    if get_session_env("HERMES_SESSION_PLATFORM") != "slack":
        return tool_error("slack_card only works in a Slack conversation; reply in markdown instead.")
    channel = get_session_env("HERMES_SESSION_CHAT_ID")
    thread_ts = get_session_env("HERMES_SESSION_THREAD_ID") or None
    token = get_secret("SLACK_BOT_TOKEN")
    if not channel or not token:
        return tool_error("No Slack channel or bot token in this session.")
    rendered = render(args.get("spec") or {})
    if rendered.get("issues"):
        return tool_error("Invalid card spec, fix and retry:\n- " + "\n- ".join(rendered["issues"]))
    from slack_sdk import WebClient
    from slack_sdk.errors import SlackApiError
    try:
        resp = WebClient(token=token).chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=rendered["text"][:3000] or "card",
            blocks=rendered["blocks"], unfurl_links=False, unfurl_media=False,
        )
    except SlackApiError as e:
        return tool_error(f"Slack rejected the card: {e.response.get('error')} {e.response.get('errors') or ''}")
    # Hermes keeps [SILENT] quiet only in shared chats; in a DM (or an unclassified chat) it would post its
    # "only a silence marker" notice instead, so there the closing text is left alone.
    if session_id and get_session_env("HERMES_SESSION_CHAT_TYPE") not in DM_CHAT_TYPES:
        _carded[session_id] = resp["ts"]
    return tool_result({"posted": True, "ts": resp["ts"], "channel": channel})


# Session id -> ts of the card its current turn posted. The turn's closing text would land in the
# thread as a second message restating the card, so it becomes Hermes' [SILENT] marker, keeping only
# MEDIA: lines (an attached file still posts). Hermes keeps [SILENT] quiet only where silence is
# allowed: platforms.slack.extra.allow_silence, or a shared channel with
# display.suppress_warning_notifications (Hermes 4ec713d189, 2026-11-03, first tag
# v0.23.1+canary.20261114T064334Z); elsewhere it posts its "needed a reply" notice instead.
_carded = {}


def _turn_start(session_id=None, **_):
    _carded.pop(session_id, None)


def _steered_after_card(session_id=None, conversation_history=None, **_):
    # A message the person sends during the turn is steered in as a user row after the card's tool
    # result; the closing text then answers it, so it must be delivered.
    ts = _carded.get(session_id)
    if not ts:
        return
    for m in reversed(conversation_history or []):
        if not isinstance(m, dict):
            continue
        # Only a real steer; Hermes' own user rows (length continuation, max-iterations summary) don't count.
        if m.get("role") == "user" and m.get("display_kind") == "steer":
            _carded.pop(session_id, None)
            return
        if m.get("role") == "tool" and ts in str(m.get("content")):
            return


def _drop_text_after_card(response_text=None, session_id=None, **_):
    # ponytail: not hold_stream, so with streaming on the text still previews before this rewrite
    if _carded.pop(session_id, None) is None:
        return None
    # Keep exactly the files Hermes would deliver from this text (spaced, quoted, unknown-extension paths).
    from gateway.platforms.base import BasePlatformAdapter
    media = [f'MEDIA:"{path}"' for path, _ in BasePlatformAdapter.extract_media(response_text or "")[0]]
    return "\n".join(media) or "[SILENT]"


async def ack_link_click(ack, body, action):
    # ponytail: link buttons open the URL client-side; Slack still sends block_actions and wants an ack
    await ack()


def slack_prompt_section(info):
    return PROMPT_SECTION if info.get("platform") == "slack" else ""


def _on_slack_connect(native, adapter):
    # Only the gateway connects to Slack. register() also runs in short-lived CLI probes
    # (`hermes plugins update/validate`), where a background npm ci would be killed half way.
    ensure_deps()


def register(ctx):
    ctx.register_platform_handler("slack", _on_slack_connect)
    ctx.register_system_prompt_section("slack-cards", slack_prompt_section)
    # Own toolset: from Hermes v0.23.6 a tool added to a core toolset such as hermes-slack follows that
    # toolset, and the hermes-<platform> bundles are never enabled by name, so it reached no session.
    ctx.register_tool(
        name="slack_card", toolset="slack_cards", schema=SCHEMA, handler=slack_card,
        description=SCHEMA["description"], emoji="🗂️", default_platforms=("slack",),
    )
    ctx.register_slack_action_handler(LINK_ACTION_RE, ack_link_click)
    ctx.register_hook("pre_llm_call", _turn_start)
    ctx.register_hook("pre_api_request", _steered_after_card)
    ctx.register_hook("transform_llm_output", _drop_text_after_card)
