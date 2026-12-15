// Dashboard client: polls /api/status and fills the page. All data goes in with
// textContent (never innerHTML), so nothing from the log can become markup.

import { initSettings } from "/static/settings.js";
import { initConflicts } from "/static/conflicts.js";
import { initBackup } from "/static/backup.js";
import { initSummary } from "/static/summary.js";
import { initWipe } from "/static/wipe.js";
import { initChangelog } from "/static/changelog.js";

const $ = (id) => document.getElementById(id);
const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
const uiBase = document.querySelector('script[src$="/web.js"]').src.replace(/web\.js$/, "");

let toastFn = null;
import(uiBase + "web/toast.js").then((m) => { toastFn = m.toast; }).catch(() => {});

function notify(title, description, type) {
  if (toastFn) {
    const fn = type && toastFn[type] ? toastFn[type] : toastFn;
    fn(title, { description });
  }
}

const TRIGGERS = {
  schedule: "Schedule",
  webhook: "Webhook",
  "sync button": "Sync now button",
  "dry run button": "Dry run button",
  "download button": "Download from Amazon button",
  "re-upload missing button": "Re-upload missing button",
  "verify button": "Verify button",
  "conflict decisions": "Conflict decisions",
  "sign-in": "Amazon sign-in",
  earlier: "Before the last container start",
};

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
const num = (v) => (typeof v === "number" ? v.toLocaleString() : "–");

function setFacts(dl, rows) {
  const nodes = [];
  for (const [term, value] of rows) {
    const dt = document.createElement("dt");
    dt.textContent = term;
    const dd = document.createElement("dd");
    dd.textContent = value;
    nodes.push(dt, dd);
  }
  dl.replaceChildren(...nodes);
}

function setDisabled(uiButton, disabled) {
  uiButton.toggleAttribute("disabled", disabled);
}

// The sign-in buttons stay disabled until the dialog components have loaded,
// so an early click never does nothing.
let dialogsReady = false;
Promise.all(["ui-dialog", "ui-dialog-close", "ui-alert-dialog", "ui-alert-dialog-close"]
  .map((tag) => customElements.whenDefined(tag))).then(() => {
  dialogsReady = true;
  if (lastStatus) renderAmazonLogin(lastStatus);
});

function renderAmazonLogin(s) {
  const info = s.amazon_login || {};
  const rows = [];
  if (info.active && info.valid !== false) {
    rows.push(["Signed in with", "Device login"]);
    if (info.device_name) rows.push(["Device", info.device_name]);
    if (info.registered_at) rows.push(["Since", fmtTime(info.registered_at)]);
  } else if (info.active) {
    rows.push(["Signed in with", "Device login (file unreadable)"]);
  } else {
    rows.push(["Signed in with", "Not signed in"]);
  }
  if (info.marketplace) rows.push(["Marketplace", `amazon.${info.marketplace}`]);
  if (/^[a-z.]{2,6}$/.test(info.marketplace || "")) {
    $("devices-link").href = `https://www.amazon.${info.marketplace}/hz/mycd/digital-console/alldevices?pageType=devices&ref_=nav_accountFlyOut_manage_devices`;
  }
  setFacts($("amazon-facts"), rows);
  const hint = info.active
      ? "A fresh Amazon session is fetched before every run. Sign in again to replace this device."
      : s.first_run
        ? "Nothing is synced until you sign in to Amazon once. Moving from another container? Restore its backup (Settings tab, Backup and restore) before signing in, so the first run doesn't start from scratch."
        : "Nothing is synced until you sign in to Amazon once.";
  $("amazon-hint").textContent = hint;
  $("login-trigger-button").textContent = info.active ? "Sign in again" : "Sign in to Amazon";
  // the solid button is for when signing in is what's needed; once signed in it is a quiet option
  if (info.active) $("login-trigger-button").removeAttribute("data-variant");
  else $("login-trigger-button").dataset.variant = "solid";
  setDisabled($("login-trigger"), !s.actions_enabled || !dialogsReady);
  $("remove-trigger").hidden = !(info.active && s.actions_enabled && dialogsReady);
}

function signedInAfter(s, run) {
  const info = s.amazon_login || {};
  const since = Date.parse(info.registered_at || "");
  const ended = Date.parse(run.finished_at || run.started_at || "");
  return Boolean(info.active && info.valid !== false && since && ended && since > ended);
}

function renderVersion(s) {
  const v = s.version || {};
  $("app-version").textContent = v.current ? `v${v.current}` : "";
  const update = Boolean(v.update_available && v.latest);
  $("update-line").hidden = !update;
  if (update) {
    const link = $("update-link");
    link.textContent = `Update available: v${v.latest} (what's new)`;
    link.href = /^https:\/\/github\.com\//.test(v.url || "") ? v.url : "https://github.com/rcodehub/folder-amazon-sync/releases";
  }
}

function render(s) {
  $("conn-error").hidden = true;
  renderVersion(s);
  renderAmazonLogin(s);
  const actions = s.actions_enabled;
  $("open-note").hidden = s.auth !== "none";
  $("logout-form").hidden = s.auth !== "password";
  const busy = s.running || !!s.pending || s.stopping;
  setDisabled($("btn-sync"), !actions || busy);
  setDisabled($("btn-dry"), !actions || busy);
  setDisabled($("btn-download"), !actions || busy);
  setDisabled($("btn-repair"), !actions || busy);
  setDisabled($("btn-verify"), !actions || busy);
  setDisabled($("btn-albums-preview"), !actions || busy);
  setDisabled($("btn-albums"), !actions || busy);

  // header line
  let line;
  if (s.stopping) line = "Stopping…";
  else if (s.running) {
    const kind = runKind(s.current_run);
    line = s.current_run.dry_run
      ? `Dry run${kind === "Sync" ? "" : ` of ${kind}`} in progress since ${fmtTime(s.current_run.started_at)}: nothing is changed`
      : `${kind} running since ${fmtTime(s.current_run.started_at)}`;
  } else if (s.pending) line = `Sync queued, starts ${fmtRelative(s.pending.run_at)}`;
  else line = `Idle. Next ${s.dry_run_setting ? "dry run" : "sync"} ${fmtRelative(s.next_run_at)}`;
  $("state-line").textContent = line;
  const dryNow = s.running ? Boolean(s.current_run.dry_run) : Boolean(s.dry_run_setting);
  $("dry-badge").hidden = !dryNow;
  $("dry-badge").textContent = s.running ? "Dry run" : "Dry run mode";
  $("status-dot").dataset.state = s.stopping ? "running"
    : s.running ? (s.current_run.dry_run ? "dry" : "running") : s.pending ? "queued" : "idle";

  // mode, and what the actions do in it
  const twoWay = s.mode === "two_way";
  const badge = $("mode-badge");
  badge.hidden = !s.mode;
  badge.textContent = twoWay ? "Two-way sync" : "One-way backup";
  badge.dataset.mode = s.mode || "";
  $("sync-desc").textContent = twoWay
    ? "Upload new and changed photos, and download photos added on Amazon."
    : "Upload new and changed photos to Amazon Photos.";
  $("actions-note").textContent = !actions ? "" : s.stopping ? "Stopping the current run…"
    : s.running ? "A run is in progress; these become available when it ends."
    : s.pending ? "A run is queued." : "";

  // live progress
  const run = s.current_run;
  lastRun = run;
  renderIndex(s.amazon_index);
  lastStatusActions = Boolean(s.actions_enabled);
  $("progress-card").hidden = !run;
  if (run) {
    const title = $("progress-title");
    const kind = runKind(run);
    title.textContent = run.dry_run ? `Dry run${kind === "Sync" ? "" : `: ${kind}`} ` : `${kind} running`;
    if (run.dry_run) {
      const note = document.createElement("span");
      note.className = "dry-note";
      note.textContent = "(nothing is uploaded, downloaded, moved or deleted)";
      title.append(note);
    }
    renderProgress(run, s.server_time);
  }

  // last run
  const last = s.last_run;
  const summary = (last && last.summary) || {};
  for (const el of document.querySelectorAll("[data-count]")) {
    const key = el.dataset.count;
    el.textContent = num(summary[key]);
    el.parentElement.toggleAttribute("data-alert", key === "errors" && summary.errors > 0);
  }
  const hints = Array.isArray(summary.delete_hints) ? summary.delete_hints : [];
  $("held-back").hidden = !hints.length;
  $("held-back-list").replaceChildren(...hints.map((h) => {
    const li = document.createElement("li");
    li.textContent = h;
    return li;
  }));
  const resultLine = $("result-line");
  if (s.running) {
    resultLine.dataset.result = "running";
    $("result-text").textContent = last ? `Running now · previous: ${last.result_text}` : "Running now";
  } else if (last && last.result === "auth" && signedInAfter(s, last)) {
    resultLine.dataset.result = "none";
    $("result-text").textContent = "That run was before you signed in to Amazon. The next run uses the sign-in.";
  } else if (last) {
    resultLine.dataset.result = last.result;
    $("result-text").textContent = (last.dry_run ? "Dry run · " : "") + (last.download_only ? "Download · " : "") + (last.resolve_only ? "Conflicts · " : "") + (last.repair ? "Re-upload missing · " : "") + (last.verify ? "Verify · " : "") + last.result_text + repairText(summary);
  } else {
    resultLine.dataset.result = "none";
    $("result-text").textContent = "No run yet";
  }
  $("last-started").textContent = last ? `${fmtTime(last.started_at)} (${fmtRelative(last.started_at)})` : "–";
  $("last-duration").textContent = last ? fmtDuration(last.duration_seconds) : "–";
  $("last-code").textContent = last && last.exit_code != null ? String(last.exit_code) : "–";
  $("last-trigger").textContent = last ? TRIGGERS[last.trigger] || last.trigger || "–" : "–";
  // only what tells something: the exit code when it isn't 0, who started it when known
  showFact($("last-code"), Boolean(last && last.exit_code));
  showFact($("last-trigger"), Boolean(last && last.trigger && last.trigger !== "earlier"));

  // schedule
  const overdue = new Date(s.next_run_at).getTime() <= Date.now();
  $("next-run").textContent = overdue && (s.running || s.pending)
    ? "After the current run"
    : `${fmtTime(s.next_run_at)} (${fmtRelative(s.next_run_at)})`;
  $("interval").textContent = `Every ${s.interval_hours} h`;
  $("pending").textContent = s.pending
    ? `${TRIGGERS[s.pending.trigger] || s.pending.trigger}, starts ${fmtRelative(s.pending.run_at)}`
    : "Nothing";
  const w = s.upload_window;
  $("window").textContent = !w.configured ? "Always open"
    : w.invalid ? `Invalid setting: ${w.window}`
    : `${w.open ? "Open" : "Closed"} (${w.window}, ${w.timezone})`;

  // storage
  const names = { photo: "Photos", video: "Videos", other: "Other files" };
  const rows = Object.entries(s.storage).map(([k, v]) => [names[k] || k, `${num(v.count)} · ${v.size}`]);
  setFacts($("storage"), rows);
  $("storage").closest("section").hidden = !rows.length;  // shown once Amazon reports it

  // errors
  const list = $("errors");
  const items = s.recent_errors.map((e) => {
    const li = document.createElement("li");
    const level = document.createElement("span");
    level.className = "level";
    level.dataset.level = e.level;
    level.textContent = e.level;
    const time = document.createElement("time");
    time.textContent = e.time || "last run";
    const msg = document.createElement("span");
    msg.className = "msg";
    msg.textContent = e.message;
    li.append(level, time, msg);
    return li;
  });
  list.replaceChildren(...items);
  $("btn-clear-errors").hidden = items.length === 0;
  $("errors-empty").hidden = items.length > 0;
  $("error-count").textContent = items.length ? String(items.length) : "";
  if (conflicts) conflicts.update(s);


  if (s.log) {
    const text = s.log.join("\n");
    if (text !== lastLogText) {
      // follow new lines unless the reader scrolled up to read something
      const area = $("log-area");
      const follow = logFollow || typeof area.isAtEnd !== "function" || area.isAtEnd() || area.isSticking();
      lastLogText = text;
      renderLog(s.log);
      if (follow) scrollLogToEnd();
      logFollow = false;
    }
  }
}

// Log lines as time · level · message, with a divider where each run starts
const LOG_LINE = /^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d)(?:,\d+)? \[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\] (.*)$/;
const RUN_START = /^Folder-Amazon-Sync [\w.+-]+: (.*)$/;
let lastLogText = null;

function renderLog(lines) {
  const box = $("log");
  if (!lines.length) {
    box.replaceChildren(Object.assign(document.createElement("p"), { className: "log-empty", textContent: "The log is empty." }));
    return;
  }
  const out = [];
  let lastDate = null;
  for (const line of lines) {
    const m = LOG_LINE.exec(line);
    if (!m) { // a continuation (e.g. a traceback): message only
      const row = document.createElement("div");
      row.className = "log-line log-cont";
      const msg = document.createElement("span");
      msg.className = "log-msg";
      msg.textContent = line;
      row.append(document.createElement("span"), document.createElement("span"), msg);
      out.push(row);
      continue;
    }
    const [, date, time, level, message] = m;
    const run = RUN_START.exec(message);
    if (run) {
      const div = document.createElement("div");
      div.className = "log-run";
      div.setAttribute("role", "separator");
      const label = document.createElement("span");
      const what = run[1].replace(" [DRY RUN]", " (dry run)");
      label.textContent = `${date} ${time} · ${what.charAt(0).toUpperCase()}${what.slice(1)}`;
      div.append(label);
      out.push(div);
      lastDate = date;
    } else if (date !== lastDate) {
      lastDate = date;
    }
    const row = document.createElement("div");
    row.className = "log-line";
    row.dataset.level = level.toLowerCase();
    const t = document.createElement("time");
    t.className = "log-time";
    t.dateTime = `${date}T${time}`;
    t.title = date;
    t.textContent = time;
    const lv = document.createElement("span");
    lv.className = "log-level";
    lv.textContent = level === "WARNING" ? "WARN" : level;
    const msg = document.createElement("span");
    msg.className = "log-msg";
    msg.textContent = message;
    row.append(t, lv, msg);
    out.push(row);
  }
  box.replaceChildren(...out);
}

let timer = null;
let lastStatus = null;
let logFollow = true; // the next log update jumps to the newest line (first fill, tab opened, cleared)

function scrollLogToEnd() {
  const area = $("log-area");
  if (typeof area.scrollToEnd !== "function") return;
  requestAnimationFrame(() => area.scrollToEnd({ behavior: "instant" }));
}
let conflicts = null;

function logTabActive() {
  return $("tabs").value === "log" || $("tabs").getAttribute("value") === "log";
}

const updateSummary = initSummary({ notify, fmtTime });

function showFact(dd, show) {  // a <dt>/<dd> pair of a facts list
  dd.hidden = !show;
  if (dd.previousElementSibling) dd.previousElementSibling.hidden = !show;
}
initWipe({ postJSON, notify, refresh: () => refresh() });
initChangelog();

function runKind(run) {
  return run.wipe ? "Delete everything on Amazon" : run.empty_trash ? "Empty the Amazon trash"
    : run.amazon_albums ? "Albums from Amazon folders"
    : run.download_only ? "Download from Amazon"
    : run.resolve_only ? "Conflict decisions"
    : run.repair ? "Re-upload missing" : run.verify ? "Verify contents" : "Sync";
}

async function refresh() {
  clearTimeout(timer);
  try {
    const url = logTabActive() ? "/api/status?log=1&lines=300" : "/api/status";
    const res = await fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } });
    if (res.status === 401) { window.location.href = "/login"; return; }
    if (!res.ok) throw new Error(String(res.status));
    lastStatus = await res.json();
    render(lastStatus);
    updateSummary(lastStatus);
  } catch (e) {
    $("conn-error").hidden = false;
  }
  const fast = lastStatus && (lastStatus.running || lastStatus.pending);
  timer = setTimeout(refresh, document.hidden ? 30000 : fast ? 2000 : 10000);
}

async function startSync(dryRun) {
  setDisabled($("btn-sync"), true);
  setDisabled($("btn-dry"), true);
  try {
    const res = await fetch("/api/sync", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify({ dry_run: dryRun }),
    });
    const body = await res.json().catch(() => ({}));
    if (res.status === 202) notify(dryRun ? "Dry run started" : "Sync started", "Progress shows below.", "success");
    else if (res.status === 409) notify("Already running", "Wait for the current sync to finish.", "warning");
    else notify("Could not start", body.error || `HTTP ${res.status}`, "error");
  } catch (e) {
    notify("Could not start", "The dashboard server did not answer.", "error");
  }
  refresh();
}

// the live status box: steps, bar, the item being worked on, elapsed time, speed, time left,
// when the run last reported, and its latest log lines
const rate = { key: "", samples: [] };

function speedOf(p) {  // items per second over the last two minutes of this step, or null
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

const UNITS = { upload: "photos", download: "photos", verify: "photos", listing: "items", albums: "folders" };

function unitOf(p) {
  if (p.kind === "wipe") return { albums: "albums", files: "files" }[p.what] || "items";
  if (p.kind === "trash") return "items";
  if (p.kind === "placing") return "photos";
  if (p.kind === "albums" && p.what !== "make") return "albums";
  return UNITS[p.kind || "upload"] || "items";
}

function fmtSpeed(perSecond, unit) {
  return perSecond >= 2 ? `${num(Math.round(perSecond))} ${unit}/s` : `${num(Math.round(perSecond * 60))} ${unit}/min`;
}

function renderLive(run, serverTime) {
  const serverNow = Date.parse(serverTime) || Date.now();
  const stats = [];
  const started = Date.parse(run.started_at);
  if (started) stats.push(["Running for", fmtDuration(Math.max(0, (serverNow - started) / 1000))]);
  const p = run.progress || {};
  const at = Date.parse(run.progress_at);
  const age = at ? Math.max(0, (serverNow - at) / 1000) : null;
  const speed = run.paused ? null : speedOf(p);
  if (speed) {
    stats.push(["Speed", fmtSpeed(speed, unitOf(p))]);
    // no estimate while the run waits on Amazon: it would only be a guess
    if (p.total && p.total > p.done && !(age >= 20)) stats.push(["Time left", `about ${fmtDuration((p.total - p.done) / speed)}`]);
  }
  if (p.kind === "wipe" && typeof p.photos === "number") stats.push(["On Amazon", `${num(p.photos)} photos and videos`]);
  $("progress-stats").replaceChildren(...stats.map(([term, value]) => {
    const div = document.createElement("div");
    const dt = document.createElement("dt");
    dt.textContent = term;
    const dd = document.createElement("dd");
    dd.textContent = value;
    div.append(dt, dd);
    return div;
  }));

  // heartbeat: the run writes its status every few seconds while it works
  const live = $("progress-live");
  const liveText = $("progress-live-text");
  const busy = run.amazon_busy;
  const busyLeft = busy ? (Date.parse(busy.since) + busy.wait * 1000 - serverNow) / 1000 : null;
  if (run.paused) {
    live.dataset.state = "paused";
    liveText.textContent = "Paused";
  } else if (busy) {
    live.dataset.state = "waiting";
    liveText.textContent = busyLeft > 1
      ? `Amazon is busy (HTTP ${busy.code}) · trying again in ${fmtDuration(busyLeft)}`
      : `Amazon is busy (HTTP ${busy.code}) · trying again…`;
  } else if (age == null) {
    live.dataset.state = "live";
    liveText.textContent = "Starting…";
  } else if (age < 20) {
    live.dataset.state = "live";
    liveText.textContent = age < 3 ? "Live · updated just now" : `Live · updated ${Math.round(age)} s ago`;
  } else {
    live.dataset.state = "waiting";
    liveText.textContent = `Waiting for Amazon · no news for ${fmtDuration(age)}`;
  }

  // steps
  const stepper = $("progress-steps");
  const steps = Array.isArray(p.steps) ? p.steps : [];
  stepper.hidden = steps.length < 2;
  stepper.replaceChildren(...steps.map((name, i) => {
    const li = document.createElement("li");
    li.textContent = name;
    li.dataset.state = i + 1 < p.step ? "done" : i + 1 === p.step ? "active" : "todo";
    if (i + 1 === p.step) li.setAttribute("aria-current", "step");
    return li;
  }));

  // the item being worked on
  const current = typeof p.current === "string" ? p.current.trim() : "";
  $("progress-now").hidden = !current || p.kind === "scan";
  $("progress-now-text").textContent = current;

  // latest log lines of this run
  const lines = Array.isArray(run.activity) ? run.activity : [];
  $("progress-activity-box").hidden = !lines.length;
  $("progress-activity").replaceChildren(...lines.map((line) => {
    const li = document.createElement("li");
    li.dataset.level = line.level;
    const time = document.createElement("time");
    time.textContent = line.time;
    const text = document.createElement("span");
    text.textContent = line.text;
    li.append(time, text);
    return li;
  }));
}

// what a running sync is doing right now, with a bar where the total is known
function renderProgress(run, serverTime) {
  renderLive(run, serverTime);
  const p = run.progress || {};
  const progress = $("progress");
  const label = $("progress-label");
  const detail = $("progress-detail");
  const bar = (done, total) => {
    progress.setAttribute("max", String(Math.max(total, 1)));
    progress.setAttribute("value", String(Math.min(done, total)));
  };
  const indeterminate = () => progress.removeAttribute("value");
  let text = "", more = "";
  if (p.kind === "scan" && !p.finished) {
    indeterminate();
    text = `Scanning your folder: ${num(p.folders)} folder(s), ${num(p.files)} file(s) so far`;
    more = p.current ? `Now in: ${p.current}` : "";
  } else if (p.kind === "listing" && p.total) {
    bar(p.done, p.total);
    if (String(p.what || "").startsWith("changes")) {
      text = `Reading what changed on Amazon Photos since the last run: ${num(p.done)} of ${num(p.total)}`;
    } else {
      text = `Reading your whole Amazon Photos library: ${num(p.done)} of ${num(p.total)}`;
      more = "Large libraries take a while. It is remembered, so later runs only read what changed.";
    }
  } else if (p.kind === "wipe") {
    if (p.total) bar(p.done, p.total); else indeterminate();
    if (p.what === "reading") {
      text = "Reading your Amazon library to see what is there…";
    } else if (p.what === "listing") {
      text = `Listing the top of Amazon Drive: ${num(p.done)} of ${num(p.total)}`;
    } else if (p.what === "albums") {
      text = `Moving albums to the Amazon trash: ${num(p.done)} of ${num(p.total)}`;
      more = "Only the albums go here; their photos go with their folders next.";
    } else if (p.what === "items") {
      text = p.total ? `Moving folders and files at the top of Amazon Drive to the trash: ${num(p.done)} of ${num(p.total)}`
        : "Moving folders and files at the top of Amazon Drive to the trash…";
      more = "Each folder takes everything inside it along, so one folder can be thousands of photos.";
    } else if (p.what === "searching") {
      text = `Looking for photos that are in no folder${p.round > 1 ? ` (check ${p.round} of 5)` : ""}…`;
      more = p.round > 1 ? "Amazon's search lags behind a little, so it checks again." : "";
    } else {
      text = p.total ? `Moving photos in no folder to the trash: ${num(p.done)} of ${num(p.total)}`
        : "Moving photos in no folder to the trash…";
    }
  } else if (p.kind === "placing") {
    bar(p.done, p.total);
    text = `Putting photos into their Amazon folders: ${num(p.done)} of ${num(p.total)}`;
    more = "Photos uploaded before are moved into the folder that matches theirs; nothing is uploaded again.";
  } else if (p.kind === "trash") {
    if (p.total && p.what === "purge") bar(p.done, p.total); else indeterminate();
    text = p.what === "purge" ? `Deleting the Amazon trash for good: ${num(p.done)} of ${num(p.total)}`
      : `Looking at what is in the Amazon trash${p.total ? `: ${num(p.total)} item(s)` : ""}…`;
    more = "Items deleted from the trash can't be restored.";
  } else if (p.kind === "albums" && p.what === "reading") {
    indeterminate();
    text = "Reading your Amazon library…";
  } else if (p.kind === "albums" && p.total && p.what === "make") {
    bar(p.done, p.total);
    text = `Albums from Amazon folders: ${num(p.done)} of ${num(p.total)} folders`;
  } else if (p.kind === "albums" && p.total) {
    bar(p.done, p.total);
    text = `Reading your Amazon albums: ${num(p.done)} of ${num(p.total)}`;
  } else if (p.kind === "verify" && p.total) {
    bar(p.done, p.total);
    text = `Verifying contents: ${num(p.done)} of ${num(p.total)} photos`;
    more = p.total_bytes ? `${fmtBytes(p.bytes)} of ${fmtBytes(p.total_bytes)} read` : "";
  } else if (p.kind === "checking") {
    indeterminate();
    text = `Checking photos that are missing on one side: ${num(p.done)} looked up`;
  } else if (p.kind === "download" && p.total) {
    bar(p.done, p.total);
    text = `Downloading ${num(p.done)} of ${num(p.total)} from Amazon`;
    more = `${num(p.downloaded)} downloaded · ${num(p.skipped)} skipped · ${num(p.errors)} errors so far`;
  } else if (p.total) {
    bar(p.done, p.total);
    text = `Uploading ${num(p.done)} of ${num(p.total)} new photos`;
    more = `${num(p.uploaded)} uploaded · ${num(p.skipped)} skipped · ${num(p.errors)} errors so far`;
  } else if (run.phase === "downloading") {
    indeterminate();
    text = "Looking for photos on Amazon that are not in the folder…";
  } else {
    indeterminate();
    text = run.phase === "finishing" ? "Finishing…" : run.phase === "scanning" ? "Scanning your folder…" : "Working…";
  }
  if (run.dry_run && !more) more = "Dry run: nothing is uploaded, downloaded or deleted.";
  label.textContent = text;
  detail.textContent = more;

  // pause / resume / stop
  const pauseBtn = $("btn-pause").querySelector("button");
  const stopBtn = $("btn-stop").querySelector("button");
  pauseBtn.textContent = run.pause_requested ? "Resume" : "Pause";
  setDisabled($("btn-pause"), run.stopping || !lastStatusActions);
  setDisabled($("btn-stop"), run.stopping || !lastStatusActions);
  $("control-note").textContent = run.stopping ? "Stopping at the next safe point…"
    : run.paused ? "Paused." : run.pause_requested ? "Pausing after the current step…" : "";
  if (run.paused || run.stopping) label.textContent = `${run.stopping ? "Stopping" : "Paused"} · ${text}`;
}

let lastStatusActions = false;
let lastRun = null;

async function control(action) {
  setDisabled($("btn-pause"), true);
  setDisabled($("btn-stop"), true);
  try {
    const res = await fetch(`/api/run/${action}`, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf }, body: "{}",
    });
    const body = await res.json().catch(() => ({}));
    if (res.ok) {
      const text = { pause: ["Pausing", "The run pauses after the current step."],
                     resume: ["Resumed", "The run carries on."],
                     stop: ["Stopping", "The run stops at the next safe point. Everything done so far is kept."] }[action];
      notify(text[0], body.status === "cancelled" ? "The queued run was cancelled." : text[1], "success");
    } else {
      notify("Could not " + action, body.error || `HTTP ${res.status}`, "error");
    }
  } catch (e) {
    notify("Could not " + action, "The dashboard server did not answer.", "error");
  }
  refresh();
}

$("btn-pause").querySelector("button").addEventListener("click", () => {
  control(lastRun && lastRun.pause_requested ? "resume" : "pause");
});
$("btn-stop").querySelector("button").addEventListener("click", () => control("stop"));

function renderIndex(info) {
  const el = $("index-state");
  if (!info || info.items === undefined) {
    if (info && info.rescan_requested) el.textContent = "The whole library is read on the next run.";
    return;
  }
  const when = (iso) => (iso ? fmtTime(iso) : "never");
  const parts = [`${num(info.items)} photos and videos and ${num(info.albums || 0)} albums remembered.`,
    `Last full read: ${when(info.full_at)}.`,
    `Last update: ${when(info.updated_at)} (${info.last_mode === "changes" ? "only what changed" : "everything"}).`];
  if (info.incremental === false) parts.push("Amazon did not answer \"what changed\" questions, so every run reads everything.");
  if (info.rescan_requested) parts.push("The whole library is read again on the next run.");
  el.textContent = parts.join(" ");
}

$("btn-rescan").querySelector("button").addEventListener("click", async () => {
  setDisabled($("btn-rescan"), true);
  try {
    const res = await fetch("/api/amazon-rescan", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf }, body: "{}",
    });
    if (res.ok) notify("Full read requested", "The next run reads your whole Amazon library again.", "success");
    else notify("Could not request it", `HTTP ${res.status}`, "error");
  } catch (e) {
    notify("Could not request it", "The dashboard server did not answer.", "error");
  }
  setDisabled($("btn-rescan"), false);
  refresh();
});

function repairText(summary) {
  const parts = [];
  if (summary.reuploaded_missing) parts.push(`${num(summary.reuploaded_missing)} uploaded again (gone from Amazon)`);
  if (summary.relinked) parts.push(`${num(summary.relinked)} linked to identical copies already on Amazon`);
  const v = summary.verify;
  if (v) parts.push(`verified ${num(v.checked)}: ${num(v.same)} the same, ${num(v.different)} different${v.different ? " (see Conflicts)" : ""}`);
  if (summary.trashed_on_amazon) parts.push(`${num(summary.trashed_on_amazon)} found in the Amazon trash: decide on the Conflicts tab`);
  return parts.length ? ` · ${parts.join(" · ")}` : "";
}

async function startRepair() {
  for (const id of ["btn-sync", "btn-dry", "btn-download", "btn-repair"]) setDisabled($(id), true);
  try {
    const res = await fetch("/api/repair", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf }, body: "{}",
    });
    const body = await res.json().catch(() => ({}));
    if (res.status === 202) {
      notify("Checking Amazon for missing photos",
        "This sync reads your whole Amazon library. Photos gone from Amazon are uploaded again; photos in the Amazon trash are listed on the Conflicts tab.",
        "success");
    } else if (res.status === 409) notify("Already running", "Wait for the current sync to finish.", "warning");
    else notify("Could not start", body.error || `HTTP ${res.status}`, "error");
  } catch (e) {
    notify("Could not start", "The dashboard server did not answer.", "error");
  }
  refresh();
}

async function startDownload() {
  for (const id of ["btn-sync", "btn-dry", "btn-download"]) setDisabled($(id), true);
  try {
    const res = await fetch("/api/download", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: "{}",
    });
    const body = await res.json().catch(() => ({}));
    if (res.status === 202) notify("Download started", "Progress shows below.", "success");
    else if (res.status === 409) notify("Already running", "Wait for the current sync to finish.", "warning");
    else notify("Could not start", body.error || `HTTP ${res.status}`, "error");
  } catch (e) {
    notify("Could not start", "The dashboard server did not answer.", "error");
  }
  refresh();
}

async function postJSON(url, data) {
  const res = await fetch(url, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: JSON.stringify(data || {}),
  });
  const body = await res.json().catch(() => ({}));
  return { res, body };
}

// Amazon sign-in dialog
const loginField = $("login-field");
const loginAddress = $("login-address");
const loginLink = $("login-link");
let loginError = null;

function showLoginError(message) {
  if (!loginError) {
    loginError = document.createElement("ui-field-error");
    loginError.setAttribute("match", "true");
  }
  loginError.textContent = message;
  loginField.append(loginError);
  loginField.invalid = true;
}

function clearLoginError() {
  if (loginError) loginError.remove();
  loginField.invalid = undefined;
}

function setLoginLink(url, label) {
  if (url) {
    loginLink.href = url;
    loginLink.removeAttribute("aria-disabled");
  } else {
    loginLink.href = "#";
    loginLink.setAttribute("aria-disabled", "true");
  }
  loginLink.textContent = label;
}

async function startAmazonLogin() {
  clearLoginError();
  loginAddress.value = "";
  $("login-market").textContent = "";
  setLoginLink(null, "Preparing sign-in…");
  try {
    const { res, body } = await postJSON("/api/amazon-login/start");
    if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
    setLoginLink(body.url, "Open Amazon sign-in ↗");
    $("login-market").textContent = `amazon.${body.marketplace}`;
  } catch (e) {
    setLoginLink(null, "Could not prepare the sign-in");
    showLoginError(e.message);
  }
}

Promise.all(["ui-dialog", "ui-dialog-close"].map((tag) => customElements.whenDefined(tag))).then(() => {
  $("login-dialog").addEventListener("openchange", (event) => {
    if (event.detail.value === true) startAmazonLogin();
  });
  loginAddress.addEventListener("input", clearLoginError);
  // `action` on the Close part: waitUntil keeps the dialog open while the request runs,
  // and a rejected promise keeps it open (with the error shown in the field).
  $("login-finish").addEventListener("action", (event) => event.detail.waitUntil(finishAmazonLogin()));
});

async function finishAmazonLogin() {
  const address = loginAddress.value.trim();
  if (!address) {
    showLoginError("Paste the address of the Amazon page first.");
    throw new Error("empty");
  }
  clearLoginError();
  let result;
  try {
    result = await postJSON("/api/amazon-login/finish", { address });
  } catch (e) {
    showLoginError("The dashboard server did not answer.");
    throw e;
  }
  const { res, body } = result;
  if (!res.ok) {
    showLoginError(body.error || `HTTP ${res.status}`);
    if (res.status === 502 || /expired|not started/i.test(body.error || "")) startAmazonLogin();
    throw new Error(body.error || "failed");
  }
  notify("Signed in to Amazon", body.sync === "queued"
    ? `Device “${body.device_name}” saved. A sync starts now.`
    : `Device “${body.device_name}” saved. The next run uses it.`, "success");
  for (const note of body.notes || []) notify("Previous device", note, "info");
  refresh();
}

Promise.all(["ui-alert-dialog", "ui-alert-dialog-close"].map((tag) => customElements.whenDefined(tag))).then(() => {
  $("remove-confirm").addEventListener("action", (event) => event.detail.waitUntil(removeAmazonLogin()));
  $("clear-log-confirm").addEventListener("action", (event) => event.detail.waitUntil(clearLog()));
});

async function clearLog() {
  let result;
  try {
    result = await postJSON("/api/log/clear");
  } catch (e) {
    notify("Could not clear the log", "The dashboard server did not answer.", "error");
    throw e;
  }
  if (!result.res.ok) {
    notify("Could not clear the log", result.body.error || `HTTP ${result.res.status}`, "error");
    throw new Error("failed");
  }
  notify("Log cleared", "New lines appear here as they are written.", "success");
  logFollow = true;
  refresh();
}

async function removeAmazonLogin() {
  const { res, body } = await postJSON("/api/amazon-login/remove");
  if (!res.ok) {
    notify("Could not sign out of Amazon", body.error || `HTTP ${res.status}`, "error");
    throw new Error(body.error || "failed");
  }
  notify(body.status === "ok" ? "Signed out of Amazon" : "Signed out here", body.message,
    body.status === "ok" ? "success" : "warning");
  refresh();
}

$("btn-sync").querySelector("button").addEventListener("click", () => startSync(false));
$("btn-dry").querySelector("button").addEventListener("click", () => startSync(true));
$("btn-download").querySelector("button").addEventListener("click", startDownload);
$("btn-repair").querySelector("button").addEventListener("click", startRepair);
$("btn-verify").querySelector("button").addEventListener("click", async () => {
  for (const id of ["btn-sync", "btn-dry", "btn-download", "btn-repair", "btn-verify"]) setDisabled($(id), true);
  const { res, body } = await postJSON("/api/verify").catch(() => ({ res: { status: 0 }, body: {} }));
  if (res.status === 202) notify("Verifying contents", "Every photo is read and compared with Amazon. Differences show up under Conflicts.", "success");
  else if (res.status === 409) notify("Already running", "Wait for the current sync to finish.", "warning");
  else notify("Could not start", body.error || `HTTP ${res.status}`, "error");
  refresh();
});
async function startAmazonAlbums(dry) {
  for (const id of ["btn-sync", "btn-dry", "btn-download", "btn-repair", "btn-verify", "btn-albums-preview", "btn-albums"]) {
    setDisabled($(id), true);
  }
  const { res, body } = await postJSON("/api/amazon-albums", { dry_run: dry ? "true" : "false" })
    .catch(() => ({ res: { status: 0 }, body: {} }));
  if (res.status === 202) {
    notify(dry ? "Previewing albums" : "Making albums",
      dry ? "Nothing is changed. When it ends, the Run summary lists every album that would be made or filled."
        : "An album is made for every folder on Amazon with photos. The Run summary lists them when it ends.", "success");
  } else if (res.status === 409) notify("Already running", "Wait for the current sync to finish.", "warning");
  else notify("Could not start", body.error || `HTTP ${res.status}`, "error");
  refresh();
}
$("btn-albums-preview").querySelector("button").addEventListener("click", () => startAmazonAlbums(true));
$("btn-albums").querySelector("button").addEventListener("click", () => startAmazonAlbums(false));
$("btn-clear-errors").querySelector("button").addEventListener("click", async () => {
  const { res, body } = await postJSON("/api/errors/clear").catch(() => ({ res: { ok: false, status: 0 }, body: {} }));
  if (res.ok) notify("List cleared", "New errors and warnings show up here as they happen.", "success");
  else notify("Could not clear the list", body.error || `HTTP ${res.status}`, "error");
  refresh();
});
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

customElements.whenDefined("ui-tabs").then(() => {
  $("tabs").addEventListener("valuechange", () => {
    if (logTabActive()) {
      logFollow = true;
      scrollLogToEnd();
    }
    setTimeout(refresh, 0);
  });
});

// light/dark toggle in the header (this browser only)
const modeButton = $("btn-mode").querySelector("button");
function showMode() {
  const dark = window.Theme && window.Theme.mode.effective() === "dark";
  modeButton.textContent = dark ? "☀" : "☾";
  modeButton.setAttribute("aria-label", dark ? "Switch to light mode" : "Switch to dark mode");
}
modeButton.addEventListener("click", () => { window.Theme.mode.toggle(); });
window.addEventListener("fas-theme", showMode);
showMode();

initSettings({ postJSON, notify, refresh });
initBackup({ csrf, notify });
conflicts = initConflicts({ postJSON, notify, refresh });
refresh();
