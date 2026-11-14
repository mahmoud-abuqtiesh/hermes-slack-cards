// `node render.mjs prompt` prints the catalog section of the tool description.
// `node render.mjs` reads a json-render chat spec ({root, elements}) on stdin and prints
// {blocks, text} (Slack Block Kit via Chat SDK's Slack adapter) or {issues} for the model to fix.
import { readFileSync } from "node:fs";
import { defineCatalog } from "@json-render/core";
import { CardSpecError, schema, standardComponentDefinitions, toCard } from "@json-render/chat";
import { cardToBlockKit, cardToFallbackText } from "@chat-adapter/slack/blocks";

const SLACK_LIMITS = {
  tables: 1, charts: 2, fields: 10, tableRows: 100, tableColumns: 20,
  chartLabel: 20, chartTitle: 50, chartSeries: 12, chartPoints: 20,
};

// ponytail: no interactive Button; clicks would need a handler and Hermes' clarify tool already covers choices
const { Button, ...components } = standardComponentDefinitions;

function catalogSection() {
  const full = defineCatalog(schema, { components }).prompt();
  const list = full.slice(full.indexOf("AVAILABLE COMPONENTS ("),full.indexOf("EVENTS (the `on` field)")).trim();
  // ponytail: rules 8+ are @json-render/chat's own defaultRules; 1-7 are JSONL streaming rules we don't use
  const rules = full.slice(full.indexOf("RULES:")).split("\n").filter((l) => /^\d+\. /.test(l))
    .filter((l) => Number(l.split(".")[0]) >= 8 && !/\$state|\$bindState|repeat/.test(l))
    .map((l) => "- " + l.replace(/^\d+\.\s*/, ""));
  return `${list}\n\nCATALOG RULES:\n${rules.join("\n")}`;
}


// Slack sizes each block type on its own (chart box vs full-width table, stacked fields).
// Blocks inside one `layout` share its width, so group the visual blocks into one.
// ponytail: fields become one-row tiles; a layout holds 5 rows, so longer runs split
const VISUAL = new Set(["data_visualization", "data_table"]);
const tile = (text) => ({ type: "section", text: { type: "mrkdwn", text } });
const isKpis = (b) => b.type === "section" && b.fields;
function toRow(b) {
  if (!isKpis(b)) return { items: [{ block: b }] };
  return { items: b.fields.map((f) => ({ block: tile(f.text.replace(/^\*(.*)\*\n/, "$1\n*") + "*") })) };
}
const fallback = (b) => tile(isKpis(b) ? b.fields.map((f) => f.text.replace("\n", "  ")).join("   ") : `(${b.title ?? b.caption ?? b.type})`);
function withLayout(blocks) {
  const out = [];
  let run = [];
  const flush = () => {
    for (let i = 0; i < run.length; i += 5) {
      const rows = run.slice(i, i + 5);
      out.push({ type: "layout", label: "card body", rows: rows.map(toRow), fallback: rows.map(fallback) });
    }
    run = [];
  };
  for (const b of blocks) {
    if (VISUAL.has(b.type) || (isKpis(b) && b.fields.length <= 3)) run.push(b);
    else { flush(); out.push(b); }
  }
  flush();
  return out;
}

if (process.argv[2] === "prompt") {
  process.stdout.write(catalogSection());
} else {
  try {
    const card = toCard(JSON.parse(readFileSync(0, "utf8")), { components, limits: SLACK_LIMITS });
    process.stdout.write(JSON.stringify({ blocks: withLayout(cardToBlockKit(card)), text: cardToFallbackText(card) }));
  } catch (e) {
    process.stdout.write(JSON.stringify({ issues: e instanceof CardSpecError ? e.issues : [String(e?.message || e)] }));
  }
}
