// Run summary on the Status tab: what the last run did (or, for a dry run, would do), by
// category, from GET /api/report. Shown when a run has finished; a toast says so when the
// page saw the run end.

const $ = (id) => document.getElementById(id);
const fmt = (n) => Number(n || 0).toLocaleString();

// headline order and wording: [key, after a run, after a dry run]
const HEADLINE = [
  ["wiped", "moved {n} item{s} on Amazon to the trash (folders with all they hold, files at the top, albums)",
    "move {n} item{s} on Amazon to the trash (folders with all they hold, files at the top, albums)"],
  // counts are in its lines (one per kind of item), so no number here
  ["purged", "emptied the Amazon trash for good", "delete everything in the Amazon trash for good (see the counts below)"],
  ["upload", "uploaded {n} new photo{s}", "upload {n} new photo{s}"],
  ["update", "uploaded {n} changed photo{s} again", "upload {n} changed photo{s} again"],
  ["reupload", "uploaded {n} photo{s} again that were gone from Amazon", "upload {n} photo{s} again that are gone from Amazon"],
  ["download", "downloaded {n} photo{s} from Amazon", "download {n} photo{s} from Amazon"],
  ["delete_amazon", "deleted {n} photo{s} on Amazon", "delete {n} photo{s} on Amazon"],
  ["placed", "moved {n} photo{s} into their Amazon folder", "move {n} photo{s} into their Amazon folder"],
  ["folders", "made {n} Amazon folder{s}", "make {n} Amazon folder{s}"],
  ["folders_removed", "removed {n} empty Amazon folder{s}", "remove {n} empty Amazon folder{s}"],
  ["album_move", "moved {n} photo{s} to follow albums", "move {n} photo{s} to follow albums"],
  ["moved", "kept the Amazon copy of {n} moved photo{s}", "keep the Amazon copy of {n} moved photo{s}"],
  ["conflicts", "found {n} new question{s} for the Conflicts tab", "ask {n} new question{s} on the Conflicts tab"],
  ["decisions", "applied {n} conflict decision{s}", "apply {n} conflict decision{s}"],
  ["albums", "made or updated {n} album{s}", "make or update {n} album{s}"],
];
const TONE = { errors: "error", held_back: "warning", warnings: "warning", conflicts: "info", wiped: "error", purged: "error" };
const KIND = { sync: "Sync", download: "Download from Amazon", resolve: "Conflict decisions",
  repair: "Re-upload missing", verify: "Verify contents", amazon_albums: "Albums from Amazon folders",
  wipe: "Delete everything on Amazon", empty_trash: "Empty the Amazon trash" };

function headline(report) {
  const counts = Object.fromEntries(report.categories.map((c) => [c.key, c.count]));
  const parts = [];
  for (const [key, done, would] of HEADLINE) {
    const n = counts[key];
    if (n) parts.push((report.dry_run ? would : done).replace("{n}", fmt(n)).replace("{s}", n === 1 ? "" : "s"));
  }
  let text;
  if (!parts.length) {
    text = report.dry_run ? "Nothing would change: your folder and Amazon Photos match." : "Nothing needed to change.";
  } else {
    const list = parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}` : parts[0];
    text = `This run ${report.dry_run ? "would " : ""}${list}.`;
  }
  if (counts.errors) text += ` ${fmt(counts.errors)} error${counts.errors === 1 ? "" : "s"}.`;
  if (counts.held_back) text += " Deletions were held back (see below).";
  if (report.dry_run) text += " Nothing was changed (dry run).";
  return text;
}

let tracked = null;  // photos tracked on Amazon (from the status)

function scanLine(scan) {
  if (!scan || typeof scan.files !== "number") return "";
  const bits = [`${fmt(scan.files)} files in your folder`, `${fmt(scan.eligible)} to back up`];
  if (typeof tracked === "number") bits.push(`${fmt(tracked)} tracked on Amazon`);
  if (scan.settling) bits.push(`${fmt(scan.settling)} still being copied in (next run)`);
  const excluded = Object.entries(scan.excluded || {}).filter(([, n]) => n);
  if (excluded.length) bits.push("filtered out: " + excluded.map(([k, n]) => `${fmt(n)} ${k}`).join(", "));
  return bits.join(" · ");
}

function itemRow(item) {
  const li = document.createElement("li");
  const path = document.createElement("span");
  path.className = "summary-path";
  path.textContent = item[0];
  li.append(path);
  if (item[1]) {
    const detail = document.createElement("span");
    detail.className = "summary-detail";
    detail.textContent = item[1];
    li.append(detail);
  }
  return li;
}

function category(cat) {
  const item = document.createElement("ui-accordion-item");
  item.setAttribute("value", cat.key);
  if (TONE[cat.key]) item.dataset.tone = TONE[cat.key];
  const header = document.createElement("ui-accordion-header");
  const h3 = document.createElement("h3");
  const trigger = document.createElement("ui-accordion-trigger");
  const button = document.createElement("button");
  button.type = "button";
  const label = document.createElement("span");
  label.className = "summary-label";
  label.textContent = cat.label;
  const count = document.createElement("span");
  count.className = "summary-count";
  count.textContent = fmt(cat.count);
  button.append(label, count);
  trigger.append(button);
  h3.append(trigger);
  header.append(h3);
  const panel = document.createElement("ui-accordion-panel");
  const list = document.createElement("ul");
  list.className = "summary-items";
  list.append(...cat.items.map(itemRow));
  panel.append(list);
  if (cat.more > 0) {
    const more = document.createElement("p");
    more.className = "muted small";
    more.textContent = `…and ${fmt(cat.more)} more. Download the full list (CSV) for all of them.`;
    panel.append(more);
  }
  item.append(header, panel);
  return item;
}

export function initSummary({ notify, fmtTime }) {
  let shownFor = null;   // finished_at of the report on screen
  let seenRunning = false;

  // while a new run is busy, the previous summary shrinks to its title line with a Show button
  function setCollapsed(collapsed) {
    const panel = $("summary-section");
    const toggle = $("summary-toggle");
    panel.toggleAttribute("data-collapsed", collapsed);
    toggle.hidden = !collapsed;
    $("summary-title").textContent = collapsed ? "Previous run summary" : "Run summary";
    showBody(!collapsed);
  }
  function showBody(show) {
    $("summary-body").hidden = !show;
    const button = $("summary-toggle").querySelector("button");
    button.textContent = show ? "Hide" : "Show";
    button.setAttribute("aria-expanded", String(show));
  }
  $("summary-toggle").querySelector("button").addEventListener("click", () => {
    showBody($("summary-body").hidden);
  });

  async function load(finishedAt, announce) {
    let report;
    try {
      const res = await fetch("/api/report", { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!res.ok) return;
      report = await res.json();
    } catch {
      return;
    }
    if (report.none) {
      $("summary-section").hidden = true;
      $("counts-section").hidden = false;
      return;
    }
    shownFor = finishedAt;
    const kind = KIND[report.kind] || "Run";
    $("summary-when").textContent = `${report.dry_run ? "Dry run" : kind}${report.dry_run && report.kind !== "sync" ? ` (${kind})` : ""}`
      + (report.finished_at ? ` · finished ${fmtTime(report.finished_at)}` : "");
    const text = headline(report);
    $("summary-headline").textContent = text;
    $("summary-scan").textContent = scanLine(report.scan);
    $("summary-list").replaceChildren(...report.categories.map(category));
    $("summary-empty").hidden = report.categories.length > 0;
    $("summary-csv").hidden = report.categories.length === 0;
    $("summary-section").hidden = false;
    $("counts-section").hidden = true;  // the summary says it all, in more detail
    setCollapsed(false);
    if (announce) notify(report.dry_run ? "Dry run finished" : `${kind} finished`, text,
      report.categories.some((c) => c.key === "errors") ? "warning" : "success");
  }

  // called with every status refresh
  return function update(s) {
    const t = s.last_run && s.last_run.summary && s.last_run.summary.tracked;
    if (typeof t === "number") tracked = t;
    if (s.running) {
      if (!seenRunning && !$("summary-section").hidden) setCollapsed(true);
      seenRunning = true;
      return;
    }
    const finished = s.last_run && s.last_run.finished_at;
    if (finished && finished !== shownFor) {
      load(finished, seenRunning);
    } else if (seenRunning && !$("summary-section").hidden) {
      setCollapsed(false);  // the run ended without a new summary: show the previous one again
    }
    seenRunning = false;
  };
}
