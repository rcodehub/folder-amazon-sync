// Phone view: polls /api/status (the same data as the full dashboard) and shows what matters on a
// small screen. All data goes in with textContent (never innerHTML), so nothing from the log can
// become markup. Nothing here changes the full dashboard (app.js); it only uses the same API.

import { initConflicts } from "/static/m-conflicts.js";
import { initMore } from "/static/m-more.js";

const $ = (id) => document.getElementById(id);
const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
const uiBase = document.querySelector('script[src$="/web.js"]').src.replace(/web\.js$/, "");

let toastFn = null;
import(uiBase + "web/toast.js").then((m) => { toastFn = m.toast; }).catch(() => {});

function notify(title, description, type) {
  if (!toastFn) return;
  const fn = type && toastFn[type] ? toastFn[type] : toastFn;
  fn(title, { description });
}

const el = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
};

// ---- formatting ----------------------------------------------------------------------------

const num = (v) => (typeof v === "number" ? v.toLocaleString() : "–");

function fmtTime(iso) {
  if (!iso) return "–";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "–";
  return d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function fmtRelative(iso) {
  if (!iso) return "";
  const diff = (new Date(iso).getTime() - Date.now()) / 1000;
  const abs = Math.abs(diff);
  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  if (abs < 60) return rtf.format(Math.round(diff), "second");
  if (abs < 3600) return rtf.format(Math.round(diff / 60), "minute");
  if (abs < 86400) return rtf.format(Math.round(diff / 3600), "hour");
  return rtf.format(Math.round(diff / 86400), "day");
}

function fmtDuration(seconds) {
  if (seconds == null) return "–";
  if (seconds < 60) return `${Math.round(seconds)} s`;
  const m = Math.floor(seconds / 60);
  if (m < 60) return `${m} min ${Math.round(seconds % 60)} s`;
  return `${Math.floor(m / 60)} h ${m % 60} min`;
}

function fmtBytes(n) {
  if (!Number.isFinite(n)) return "–";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
  return `${i ? n.toFixed(1) : n} ${units[i]}`;
}

function setFacts(dl, rows) {
  const nodes = [];
  for (const [term, value] of rows) nodes.push(el("dt", "", term), el("dd", "", value));
  dl.replaceChildren(...nodes);
}

const setDisabled = (uiButton, disabled) => uiButton.toggleAttribute("disabled", disabled);

// ---- sections (bottom bar) -----------------------------------------------------------------

const VIEWS = ["status", "run", "activity", "more", "conflicts"];
let view = "status";
let conflicts = null;
let moreTools = null;

function showView(name, push) {
  if (!VIEWS.includes(name)) name = "status";
  view = name;
  for (const v of VIEWS) $(`view-${v}`).hidden = v !== name;
  for (const b of document.querySelectorAll(".m-nav button")) {
    if (b.dataset.view === (name === "conflicts" ? "status" : name)) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  }
  if (push) history.replaceState(null, "", `#${name}`);
  window.scrollTo({ top: 0 });
  if (conflicts) conflicts.shown(name === "conflicts");
  if (name === "activity") refresh();  // the log is only fetched while it is on screen
}

for (const b of document.querySelectorAll(".m-nav button")) {
  b.addEventListener("click", () => showView(b.dataset.view, true));
}
window.addEventListener("hashchange", () => showView(location.hash.slice(1), false));

let activityShown = "errors";
$("m-activity-switch").addEventListener("valuechange", (event) => {
  activityShown = event.detail?.value || $("m-activity-switch").value || "errors";
  $("m-errors-box").hidden = activityShown !== "errors";
  $("m-log-box").hidden = activityShown !== "log";
  logFollow = true;
  refresh();
});

// ---- status → screen ------------------------------------------------------------------------

let lastStatus = null;
let timer = null;
let reportKey = "";
let reportHeadline = "";

function runKind(run) {
  return run.wipe ? "Delete everything on Amazon" : run.empty_trash ? "Empty the Amazon trash"
    : run.amazon_albums ? "Albums from Amazon folders"
    : run.download_only ? "Download from Amazon"
    : run.resolve_only ? "Conflict decisions"
    : run.repair ? "Re-upload missing" : run.verify ? "Verify contents" : "Sync";
}

const TONE_OF_RESULT = { ok: "ok", error: "bad", auth: "bad", blocked: "bad" };

function signedInAfter(s, run) {
  const info = s.amazon_login || {};
  const since = Date.parse(info.registered_at || "");
  const ended = Date.parse(run.finished_at || run.started_at || "");
  return Boolean(info.active && info.valid !== false && since && ended && since > ended);
}

// the big card at the top: one glance tells whether all is well
function hero(s) {
  const info = s.amazon_login || {};
  const last = s.last_run;
  const next = s.pending
    ? `Queued, starts ${fmtRelative(s.pending.run_at)}`
    : s.running ? "" : `Next ${s.dry_run_setting ? "dry run" : "sync"} ${fmtRelative(s.next_run_at)}`;
  if (s.stopping) return { tone: "run", state: "running", title: "Stopping…", sub: "The run stops at the next safe point.", next };
  if (s.running) {
    const run = s.current_run || {};
    const kind = runKind(run);
    const title = run.paused ? "Paused" : run.dry_run ? `Dry run${kind === "Sync" ? "" : `: ${kind}`}` : `${kind} running`;
    return {
      tone: run.paused ? "warn" : "run", state: run.dry_run ? "dry" : "running", title,
      sub: run.dry_run ? "Nothing is uploaded, downloaded, moved or deleted." : `Since ${fmtTime(run.started_at)}`, next: "",
    };
  }
  if (s.pending) return { tone: "warn", state: "queued", title: "Sync queued", sub: next, next: "" };
  if (!info.active) {
    return { tone: "bad", state: "bad", title: "Not signed in to Amazon",
      sub: "Nothing is synced until you sign in. Open More to sign in.", next: "" };
  }
  if (last && last.result !== "ok" && !(last.result === "auth" && signedInAfter(s, last))) {
    return { tone: TONE_OF_RESULT[last.result] || "warn", state: "bad", title: "Last run had a problem",
      sub: `${last.result_text || "See the activity tab."} ${fmtRelative(last.finished_at || last.started_at)}`.trim(), next };
  }
  if (last) {
    return { tone: "ok", state: "idle", title: s.dry_run_setting ? "Idle · dry run mode" : "All good",
      sub: `Last run ${fmtRelative(last.finished_at || last.started_at)}${last.dry_run ? " (dry run)" : ""}`, next };
  }
  return { tone: "idle", state: "idle", title: "Ready", sub: "No run yet.", next };
}

function renderHero(s) {
  const h = hero(s);
  $("m-hero").dataset.tone = h.tone;
  $("m-dot").dataset.state = h.state;
  $("m-hero-title").textContent = h.title;
  $("m-hero-sub").textContent = h.sub;
  $("m-hero-next").textContent = h.next;
  $("m-hero-next").hidden = !h.next;
  const badge = $("m-badge");
  badge.hidden = !s.mode;
  badge.textContent = s.mode === "two_way" ? "Two-way" : "Backup";
}

// things that need you, each one a tap away
function attention(s) {
  const items = [];
  const info = s.amazon_login || {};
  if (!info.active && !s.running) {
    items.push({ tone: "bad", text: "Sign in to Amazon to start syncing.", action: ["more", "Sign in"] });
  }
  if (s.conflicts_open > 0) {
    items.push({ tone: "warn",
      text: `${num(s.conflicts_open)} photo${s.conflicts_open === 1 ? "" : "s"} need${s.conflicts_open === 1 ? "s" : ""} a decision.`,
      action: ["conflicts", "Decide"] });
  }
  const errors = (s.recent_errors || []).length;
  if (errors) {
    items.push({ tone: "warn", text: `${num(errors)} error${errors === 1 ? "" : "s"} or warning${errors === 1 ? "" : "s"} in the recent log.`,
      action: ["activity", "Show"] });
  }
  if (s.version && s.version.update_available && s.version.latest) {
    items.push({ tone: "info", text: `Update available: v${s.version.latest}. Update the container in Unraid (Docker tab).`,
      link: [/^https:\/\/github\.com\//.test(s.version.url || "") ? s.version.url : "https://github.com/rcodehub/folder-amazon-sync/releases", "What's new"] });
  }
  if (s.auth === "none") {
    items.push({ tone: "warn", text: "No dashboard password: anyone who can open this page can start syncs and change settings.",
      link: ["/?view=desktop", "Set one"] });
  }
  const box = $("m-attention");
  box.replaceChildren(...items.map((item) => {
    const row = el("div", "m-note");
    row.dataset.tone = item.tone;
    row.append(el("span", "m-note-text", item.text));
    if (item.link) {
      const a = el("a", "m-note-button", item.link[1]);
      a.href = item.link[0];
      if (/^https:/.test(item.link[0])) { a.target = "_blank"; a.rel = "noopener noreferrer"; }
      row.append(a);
    } else if (item.action) {
      const b = el("button", "m-note-button", item.action[1]);
      b.type = "button";
      b.addEventListener("click", () => showView(item.action[0], true));
      row.append(b);
    }
    return row;
  }));
}

// what a running run is doing, with a bar where the total is known
function progressText(run) {
  const p = run.progress || {};
  let text = "", more = "", bar = null;
  if (p.kind === "scan" && !p.finished) {
    text = `Scanning your folder: ${num(p.folders)} folder(s), ${num(p.files)} file(s) so far`;
  } else if (p.kind === "listing" && p.total) {
    bar = [p.done, p.total];
    text = String(p.what || "").startsWith("changes")
      ? `Reading what changed on Amazon: ${num(p.done)} of ${num(p.total)}`
      : `Reading your Amazon library: ${num(p.done)} of ${num(p.total)}`;
  } else if (p.kind === "wipe") {
    if (p.total) bar = [p.done, p.total];
    text = {
      reading: "Reading your Amazon library…",
      listing: `Listing the top of Amazon Drive: ${num(p.done)} of ${num(p.total)}`,
      albums: `Moving albums to the Amazon trash: ${num(p.done)} of ${num(p.total)}`,
      items: p.total ? `Moving folders and files to the trash: ${num(p.done)} of ${num(p.total)}` : "Moving folders and files to the trash…",
      searching: `Looking for photos that are in no folder${p.round > 1 ? ` (check ${p.round} of 5)` : ""}…`,
    }[p.what] || (p.total ? `Moving photos in no folder to the trash: ${num(p.done)} of ${num(p.total)}` : "Moving photos in no folder to the trash…");
  } else if (p.kind === "placing") {
    bar = [p.done, p.total];
    text = `Putting photos into their Amazon folders: ${num(p.done)} of ${num(p.total)}`;
  } else if (p.kind === "trash") {
    if (p.total && p.what === "purge") bar = [p.done, p.total];
    text = p.what === "purge" ? `Deleting the Amazon trash for good: ${num(p.done)} of ${num(p.total)}`
      : `Looking at what is in the Amazon trash${p.total ? `: ${num(p.total)} item(s)` : ""}…`;
  } else if (p.kind === "albums" && p.what === "reading") {
    text = "Reading your Amazon library…";
  } else if (p.kind === "albums" && p.total && p.what === "make") {
    bar = [p.done, p.total];
    text = `Albums from Amazon folders: ${num(p.done)} of ${num(p.total)} folders`;
  } else if (p.kind === "albums" && p.total) {
    bar = [p.done, p.total];
    text = `Reading your Amazon albums: ${num(p.done)} of ${num(p.total)}`;
  } else if (p.kind === "verify" && p.total) {
    bar = [p.done, p.total];
    text = `Verifying contents: ${num(p.done)} of ${num(p.total)} photos`;
    more = p.total_bytes ? `${fmtBytes(p.bytes)} of ${fmtBytes(p.total_bytes)} read` : "";
  } else if (p.kind === "checking") {
    text = `Checking photos missing on one side: ${num(p.done)} looked up`;
  } else if (p.kind === "download" && p.total) {
    bar = [p.done, p.total];
    text = `Downloading ${num(p.done)} of ${num(p.total)} from Amazon`;
    more = `${num(p.downloaded)} downloaded · ${num(p.skipped)} skipped · ${num(p.errors)} errors`;
  } else if (p.total) {
    bar = [p.done, p.total];
    text = `Uploading ${num(p.done)} of ${num(p.total)} new photos`;
    more = `${num(p.uploaded)} uploaded · ${num(p.skipped)} skipped · ${num(p.errors)} errors`;
  } else if (run.phase === "downloading") {
    text = "Looking for photos on Amazon that are not in the folder…";
  } else {
    text = run.phase === "finishing" ? "Finishing…" : run.phase === "scanning" ? "Scanning your folder…" : "Working…";
  }
  if (run.dry_run && !more) more = "Dry run: nothing is changed.";
  return { text, more, bar };
}

// items per second over the last two minutes of the current step, or null
const rate = { key: "", samples: [] };
function speedOf(p) {
  const key = `${p.kind}|${p.what}|${p.step}`;
  const now = Date.now();
  if (rate.key !== key) { rate.key = key; rate.samples = []; }
  const last = rate.samples[rate.samples.length - 1];
  if (typeof p.done !== "number") return null;
  if (last && p.done < last.done) rate.samples = [];
  if (!last || p.done !== last.done || now - last.t > 5000) rate.samples.push({ t: now, done: p.done });
  rate.samples = rate.samples.filter((x) => now - x.t <= 120000);
  const first = rate.samples[0];
  const newest = rate.samples[rate.samples.length - 1];
  const span = (newest.t - first.t) / 1000;
  return span >= 8 && newest.done > first.done ? (newest.done - first.done) / span : null;
}

function fmtSpeed(perSecond) {
  return perSecond >= 2 ? `${num(Math.round(perSecond))}/s` : `${num(Math.round(perSecond * 60))}/min`;
}

let lastRun = null;

function renderProgress(s) {
  const run = s.current_run;
  lastRun = run;
  $("m-progress-card").hidden = !run;
  if (!run) return;
  const p = run.progress || {};
  const kind = runKind(run);
  $("m-progress-title").textContent = run.dry_run ? `Dry run${kind === "Sync" ? "" : `: ${kind}`}` : `${kind} running`;

  const { text, more, bar } = progressText(run);
  const progress = $("m-progress");
  if (bar) {
    progress.setAttribute("max", String(Math.max(bar[1], 1)));
    progress.setAttribute("value", String(Math.min(bar[0], bar[1])));
  } else {
    progress.removeAttribute("value");
  }
  $("m-progress-label").textContent = run.paused || run.stopping ? `${run.stopping ? "Stopping" : "Paused"} · ${text}` : text;
  $("m-progress-detail").textContent = more;
  $("m-progress-detail").hidden = !more;

  // steps as one short line: "Step 2 of 4 · Albums"
  const steps = Array.isArray(p.steps) ? p.steps : [];
  const stepsLine = $("m-steps");
  stepsLine.hidden = steps.length < 2 || !(p.step >= 1);
  if (!stepsLine.hidden) stepsLine.textContent = `Step ${p.step} of ${steps.length} · ${steps[p.step - 1] || ""}`;

  const current = typeof p.current === "string" ? p.current.trim() : "";
  $("m-now").hidden = !current || p.kind === "scan";
  $("m-now").textContent = current;

  // elapsed, speed, time left
  const serverNow = Date.parse(s.server_time) || Date.now();
  const started = Date.parse(run.started_at);
  const at = Date.parse(run.progress_at);
  const age = at ? Math.max(0, (serverNow - at) / 1000) : null;
  const stats = [];
  if (started) stats.push(["Running", fmtDuration(Math.max(0, (serverNow - started) / 1000))]);
  const speed = run.paused ? null : speedOf(p);
  if (speed) {
    stats.push(["Speed", fmtSpeed(speed)]);
    if (p.total && p.total > p.done && !(age >= 20)) stats.push(["Left", `~${fmtDuration((p.total - p.done) / speed)}`]);
  }
  const dl = $("m-progress-stats");
  dl.replaceChildren(...stats.map(([term, value]) => {
    const div = el("div");
    div.append(el("dt", "", term), el("dd", "", value));
    return div;
  }));
  dl.hidden = !stats.length;

  // heartbeat
  const busy = run.amazon_busy;
  const busyLeft = busy ? (Date.parse(busy.since) + busy.wait * 1000 - serverNow) / 1000 : null;
  const live = $("m-live");
  const liveText = $("m-live-text");
  if (run.paused) { live.dataset.state = "paused"; liveText.textContent = "Paused"; }
  else if (busy) {
    live.dataset.state = "waiting";
    liveText.textContent = busyLeft > 1 ? `Amazon busy · retry in ${fmtDuration(busyLeft)}` : "Amazon busy · retrying…";
  } else if (age == null) { live.dataset.state = "live"; liveText.textContent = "Starting…"; }
  else if (age < 20) { live.dataset.state = "live"; liveText.textContent = age < 3 ? "Live" : `Live · ${Math.round(age)} s ago`; }
  else { live.dataset.state = "waiting"; liveText.textContent = `Waiting for Amazon · ${fmtDuration(age)}`; }

  // latest three log lines of this run
  const lines = (Array.isArray(run.activity) ? run.activity : []).slice(-3);
  const list = $("m-progress-activity");
  list.hidden = !lines.length;
  list.replaceChildren(...lines.map((line) => {
    const li = el("li");
    li.dataset.level = line.level;
    li.append(el("time", "", line.time), el("span", "", line.text));
    return li;
  }));

  // pause / stop
  const actions = Boolean(s.actions_enabled);
  $("m-pause").querySelector("button").textContent = run.pause_requested ? "Resume" : "Pause";
  setDisabled($("m-pause"), run.stopping || !actions);
  $("m-stop-trigger").toggleAttribute("disabled", run.stopping || !actions);
  $("m-control-note").textContent = run.stopping ? "Stopping at the next safe point…"
    : run.paused ? "Paused." : run.pause_requested ? "Pausing after the current step…" : "";
}

function repairText(summary) {
  const parts = [];
  if (summary.reuploaded_missing) parts.push(`${num(summary.reuploaded_missing)} uploaded again`);
  if (summary.relinked) parts.push(`${num(summary.relinked)} linked to copies already on Amazon`);
  const v = summary.verify;
  if (v) parts.push(`verified ${num(v.checked)}: ${num(v.same)} same, ${num(v.different)} different`);
  return parts.join(" · ");
}

// the summary sentence, like the full dashboard's run summary (one line, no lists)
const HEADLINE = [
  ["wiped", "moved {n} item{s} on Amazon to the trash", "move {n} item{s} on Amazon to the trash"],
  ["purged", "emptied the Amazon trash for good", "delete everything in the Amazon trash for good"],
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

function headlineOf(report) {
  const counts = Object.fromEntries((report.categories || []).map((c) => [c.key, c.count]));
  const parts = [];
  for (const [key, done, would] of HEADLINE) {
    const n = counts[key];
    if (n) parts.push((report.dry_run ? would : done).replace("{n}", n.toLocaleString()).replace("{s}", n === 1 ? "" : "s"));
  }
  let text;
  if (!parts.length) text = report.dry_run ? "Nothing would change: your folder and Amazon Photos match." : "Nothing needed to change.";
  else {
    const list = parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}` : parts[0];
    text = `This run ${report.dry_run ? "would " : ""}${list}.`;
  }
  if (counts.errors) text += ` ${counts.errors.toLocaleString()} error${counts.errors === 1 ? "" : "s"}.`;
  if (counts.held_back) text += " Deletions were held back.";
  return text;
}

async function loadHeadline(last) {
  const key = last ? `${last.started_at}|${last.finished_at || ""}|${last.exit_code}` : "";
  if (key === reportKey) return;
  reportKey = key;
  reportHeadline = "";
  if (!last && moreTools) moreTools.setReport(null);
  if (last) {
    try {
      const res = await fetch("/api/report", { credentials: "same-origin", headers: { Accept: "application/json" } });
      const report = res.ok ? await res.json() : null;
      if (report && !report.none && Array.isArray(report.categories)) reportHeadline = headlineOf(report);
      if (moreTools) moreTools.setReport(report);
    } catch (e) { /* keep none */ }
  }
  renderLast(lastStatus);
}

function renderLast(s) {
  if (!s) return;
  const last = s.last_run;
  const summary = (last && last.summary) || {};
  const result = $("m-result");
  if (s.running) {
    result.dataset.result = "running";
    $("m-result-text").textContent = last ? `Running now · previous: ${last.result_text}` : "Running now";
  } else if (last && last.result === "auth" && signedInAfter(s, last)) {
    result.dataset.result = "none";
    $("m-result-text").textContent = "That run was before you signed in. The next run uses the sign-in.";
  } else if (last) {
    result.dataset.result = last.result;
    const prefix = (last.dry_run ? "Dry run · " : "") + (last.download_only ? "Download · " : "") + (last.resolve_only ? "Conflicts · " : "")
      + (last.repair ? "Re-upload missing · " : "") + (last.verify ? "Verify · " : "");
    const extra = repairText(summary);
    $("m-result-text").textContent = prefix + last.result_text + (extra ? ` · ${extra}` : "");
  } else {
    result.dataset.result = "none";
    $("m-result-text").textContent = "No run yet";
  }
  $("m-last-when").textContent = last ? `${fmtRelative(last.started_at)} · ${fmtDuration(last.duration_seconds)}` : "";
  const headline = $("m-headline");
  headline.hidden = !(last && reportHeadline);
  headline.textContent = reportHeadline;

  const tiles = [["uploaded", "Uploaded"], ["downloaded", "Downloaded"], ["deleted", "Deleted"], ["skipped", "Skipped"],
    ["deferred", "Deferred"], ["errors", "Errors"], ["tracked", "On Amazon"]];
  const shown = tiles.filter(([key]) => ["uploaded", "downloaded", "errors", "tracked"].includes(key) || summary[key] > 0);
  $("m-tiles").replaceChildren(...shown.map(([key, label]) => {
    const tile = el("div", "m-tile");
    tile.toggleAttribute("data-alert", key === "errors" && summary.errors > 0);
    tile.append(el("span", "m-tile-value", num(summary[key])), el("span", "m-tile-label", label));
    return tile;
  }));
  const hints = Array.isArray(summary.delete_hints) ? summary.delete_hints : [];
  $("m-held").hidden = !hints.length;
  $("m-held").replaceChildren(...hints.map((h) => el("li", "", h)));
}

function renderActivity(s) {
  const errors = s.recent_errors || [];
  $("m-errors-empty").hidden = errors.length > 0;
  $("m-error-count").textContent = errors.length ? String(errors.length) : "";
  $("m-errors").replaceChildren(...errors.map((e) => {
    const li = el("li");
    const head = el("div", "m-error-head");
    const level = el("span", "m-level", e.level);
    level.dataset.level = e.level;
    head.append(level, el("time", "", e.time || "last run"));
    li.append(head, el("p", "m-error-msg", e.message));
    return li;
  }));
  const count = $("m-nav-count");
  count.hidden = !errors.length;
  count.textContent = errors.length > 99 ? "99+" : String(errors.length);
}

const LOG_LINE = /^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d)(?:,\d+)? \[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\] (.*)$/;
let lastLogText = null;
let logFollow = true;

function renderLog(lines) {
  const text = lines.join("\n");
  if (text === lastLogText) return;
  lastLogText = text;
  const box = $("m-log");
  if (!lines.length) { box.replaceChildren(el("p", "m-muted", "The log is empty.")); return; }
  const rows = lines.slice(-80).map((line) => {
    const m = LOG_LINE.exec(line);
    const row = el("div", "m-log-line");
    if (!m) { row.classList.add("m-log-cont"); row.append(el("span", "m-log-msg", line)); return row; }
    row.dataset.level = m[3].toLowerCase();
    const head = el("span", "m-log-head");
    head.append(el("time", "", m[2]), el("span", "m-log-level", m[3] === "WARNING" ? "WARN" : m[3]));
    row.append(head, el("span", "m-log-msg", m[4]));
    return row;
  });
  const atEnd = logFollow || window.innerHeight + window.scrollY >= document.body.scrollHeight - 80;
  box.replaceChildren(...rows);
  if (atEnd && view === "activity" && activityShown === "log") window.scrollTo({ top: document.body.scrollHeight });
  logFollow = false;
}

function renderMore(s) {
  const w = s.upload_window || {};
  setFacts($("m-schedule"), [
    ["Next run", `${fmtTime(s.next_run_at)} (${fmtRelative(s.next_run_at)})`],
    ["Every", `${s.interval_hours} h`],
    ["Queued", s.pending ? `starts ${fmtRelative(s.pending.run_at)}` : "Nothing"],
    ["Upload window", !w.configured ? "Always open" : w.invalid ? `Invalid: ${w.window}` : `${w.open ? "Open" : "Closed"} (${w.window})`],
  ]);
  const info = s.amazon_login || {};
  const rows = [["Signed in", info.active ? (info.valid === false ? "Yes (file unreadable)" : "Yes") : "No"]];
  if (info.device_name) rows.push(["Device", info.device_name]);
  if (info.marketplace) rows.push(["Marketplace", `amazon.${info.marketplace}`]);
  setFacts($("m-amazon"), rows);
  $("m-amazon-hint").textContent = info.active ? "" : "Nothing is synced until you sign in once.";
  if (/^[a-z.]{2,6}$/.test(info.marketplace || "")) $("m-photos-link").href = `https://www.amazon.${info.marketplace}/photos`;
  const names = { photo: "Photos", video: "Videos", other: "Other files" };
  const storage = Object.entries(s.storage || {}).map(([k, v]) => [names[k] || k, `${num(v.count)} · ${v.size}`]);
  $("m-storage-card").hidden = !storage.length;
  setFacts($("m-storage"), storage);
  $("m-logout").hidden = s.auth !== "password";
  $("m-version").textContent = s.version && s.version.current ? `v${s.version.current}` : "";
  const twoWay = s.mode === "two_way";
  $("m-sync-desc").textContent = twoWay
    ? "Upload new and changed photos, and download photos added on Amazon."
    : "Upload new and changed photos to Amazon Photos.";
}

const ACTION_BUTTONS = ["a-sync", "a-dry", "a-download", "a-repair", "a-verify", "a-albums-preview", "a-albums"];

function render(s) {
  $("m-conn").hidden = true;
  renderHero(s);
  attention(s);
  renderProgress(s);
  renderLast(s);
  renderActivity(s);
  renderMore(s);
  conflicts.update(s);
  moreTools.update(s);
  const busy = s.running || !!s.pending || s.stopping;
  for (const id of ACTION_BUTTONS) setDisabled($(id), !s.actions_enabled || busy);
  $("m-actions-note").textContent = !s.actions_enabled ? "" : s.stopping ? "Stopping the current run…"
    : s.running ? "A run is in progress. These come back when it ends." : s.pending ? "A run is queued." : "";
  if (s.log) renderLog(s.log);
  loadHeadline(s.last_run);
}

async function refresh() {
  clearTimeout(timer);
  try {
    const wantLog = view === "activity" && activityShown === "log";
    const res = await fetch(wantLog ? "/api/status?log=1&lines=120" : "/api/status",
      { credentials: "same-origin", headers: { Accept: "application/json" } });
    if (res.status === 401) { window.location.href = "/login"; return; }
    if (!res.ok) throw new Error(String(res.status));
    lastStatus = await res.json();
    render(lastStatus);
  } catch (e) {
    $("m-conn").hidden = false;
  }
  const fast = lastStatus && (lastStatus.running || lastStatus.pending);
  timer = setTimeout(refresh, document.hidden ? 30000 : fast ? 2000 : 10000);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

// ---- actions ---------------------------------------------------------------------------------

async function postJSON(url, data) {
  const res = await fetch(url, {
    method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: JSON.stringify(data || {}),
  });
  const body = await res.json().catch(() => ({}));
  return { res, body };
}

async function start(url, data, okTitle, okText) {
  for (const id of ACTION_BUTTONS) setDisabled($(id), true);
  try {
    const { res, body } = await postJSON(url, data);
    if (res.status === 202) { notify(okTitle, okText, "success"); showView("status", true); }
    else if (res.status === 409) notify("Already running", "Wait for the current run to finish.", "warning");
    else notify("Could not start", body.error || `HTTP ${res.status}`, "error");
  } catch (e) {
    notify("Could not start", "The server did not answer.", "error");
  }
  refresh();
}

const ACTIONS = {
  "a-sync": () => start("/api/sync", { dry_run: false }, "Sync started", "Progress shows on the Status page."),
  "a-dry": () => start("/api/sync", { dry_run: true }, "Dry run started", "Nothing is changed."),
  "a-download": {
    title: "Download from Amazon?",
    text: "Photos that are only on Amazon are downloaded into your folder, once.",
    go: () => start("/api/download", {}, "Download started", "Progress shows on the Status page."),
  },
  "a-repair": {
    title: "Check for missing photos?",
    text: "Reads your whole Amazon library. Photos gone from Amazon are uploaded again; photos in the Amazon trash are listed under Conflicts in the full dashboard.",
    go: () => start("/api/repair", {}, "Checking Amazon for missing photos", "Progress shows on the Status page."),
  },
  "a-verify": {
    title: "Verify contents?",
    text: "Every photo is read and compared with Amazon. This can take a long time. Differences show up under Conflicts.",
    go: () => start("/api/verify", {}, "Verifying contents", "Differences show up under Conflicts in the full dashboard."),
  },
  "a-albums-preview": () => start("/api/amazon-albums", { dry_run: "true" }, "Preview started", "Nothing is changed."),
  "a-albums": {
    title: "Make albums?",
    text: "Makes an album for every folder in Amazon's Folders tab. Existing albums only get missing photos; nothing is removed.",
    go: () => start("/api/amazon-albums", { dry_run: "false" }, "Making albums", "Progress shows on the Status page."),
  },
};

const confirmDialog = $("m-confirm");
let confirmGo = null;
function ask(title, text, go, yes = "Start") {
  $("m-confirm-title").textContent = title;
  $("m-confirm-yes").querySelector("button").textContent = yes;
  $("m-confirm-text").textContent = text;
  confirmGo = go;
  confirmDialog.setAttribute("open", "");
}
$("m-confirm-yes").addEventListener("action", () => { const go = confirmGo; confirmGo = null; if (go) go(); });

for (const [id, action] of Object.entries(ACTIONS)) {
  $(id).querySelector("button").addEventListener("click", () => {
    if (typeof action === "function") action(); else ask(action.title, action.text, action.go);
  });
}

async function control(name) {
  setDisabled($("m-pause"), true);
  $("m-stop-trigger").setAttribute("disabled", "");
  try {
    const { res, body } = await postJSON(`/api/run/${name}`);
    if (res.ok) {
      const text = { pause: ["Pausing", "The run pauses after the current step."], resume: ["Resumed", "The run carries on."],
        stop: ["Stopping", "The run stops at the next safe point. Everything done so far is kept."] }[name];
      notify(text[0], body.status === "cancelled" ? "The queued run was cancelled." : text[1], "success");
    } else notify(`Could not ${name}`, body.error || `HTTP ${res.status}`, "error");
  } catch (e) {
    notify(`Could not ${name}`, "The server did not answer.", "error");
  }
  refresh();
}
$("m-pause").querySelector("button").addEventListener("click", () => control(lastRun && lastRun.pause_requested ? "resume" : "pause"));
$("m-stop-confirm").addEventListener("action", () => control("stop"));

// light/dark, same switch as the full dashboard (the look itself comes from the server)
const themeButton = $("m-theme");
function showMode() {
  const dark = window.Theme && window.Theme.mode.effective() === "dark";
  themeButton.textContent = dark ? "Switch to light mode" : "Switch to dark mode";
}
themeButton.addEventListener("click", () => { if (window.Theme) window.Theme.mode.toggle(); });
window.addEventListener("fas-theme", showMode);
showMode();

conflicts = initConflicts({ postJSON, notify, showView });
moreTools = initMore({ postJSON, notify, ask, refresh });
showView(location.hash.slice(1), false);
refresh();
