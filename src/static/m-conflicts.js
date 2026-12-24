// Phone view: the Conflicts screen. Same data and decisions as the Conflicts tab of the full
// dashboard (GET and POST /api/conflicts), laid out for a small screen: one section per kind of
// conflict, folders inside it, photos inside a folder. Values go in with textContent only.

const $ = (id) => document.getElementById(id);

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v == null) continue;
    if (k === "text") node.textContent = v;
    else if (k === "class") node.className = v;
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const child of children) if (child) node.append(child);
  return node;
}

const GROUPS = [
  { kind: "deleted_locally", title: "Deleted in your folder, still on Amazon",
    actions: [["delete_on_amazon", "Delete on Amazon"], ["restore_locally", "Restore into the folder"], ["keep_on_amazon_only", "Keep on Amazon only"]] },
  { kind: "deleted_on_amazon", title: "Deleted on Amazon, still in your folder",
    actions: [["upload_again", "Upload again"], ["delete_locally", "Delete from the folder"], ["keep_locally_only", "Keep in the folder only"]] },
  { kind: "different", title: "Different in your folder and on Amazon",
    actions: [["use_local", "Keep the folder's version"], ["use_amazon", "Keep Amazon's version"], ["accept", "Keep both as they are"]] },
  { kind: "album_choice", title: "Put into several albums on Amazon",
    actions: [["keep_here", "Keep it where it is"]],
    actionsFor: (c) => [...(c.options || []).map(([id, , folder]) => [`move:${id}`, `Move to ${folder}/`]), ["keep_here", "Keep it where it is"]] },
  { kind: "same_name", title: "Same name, different photo on Amazon",
    actions: [["keep_folder", "Keep only my folder's photo"], ["download_copy", "Download Amazon's as a copy"]] },
];
const PAGE = 25;
const LATER = "later";
const MIXED = "mixed";

const num = (n) => Number(n || 0).toLocaleString();
const plural = (n, one, many) => `${num(n)} ${n === 1 ? one : many}`;
const parentOf = (rel) => { const i = String(rel).lastIndexOf("/"); return i < 0 ? "" : rel.slice(0, i); };
const nameOf = (rel) => { const i = String(rel).lastIndexOf("/"); return i < 0 ? rel : rel.slice(i + 1); };

function fmtSize(n) {
  if (!Number.isFinite(n) || n < 0) return "";
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let v = n;
  let i = -1;
  do { v /= 1024; i += 1; } while (v >= 1024 && i < units.length - 1);
  return `${v >= 100 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`;
}

function fmtDate(value) {
  const d = new Date(value);
  return value && !Number.isNaN(d.getTime()) ? d.toLocaleDateString(undefined, { dateStyle: "medium" }) : "–";
}

export function initConflicts({ postJSON, notify, showView }) {
  let data = { conflicts: [], folders: {} };
  let edits = {}; // id -> action | null (null = clear the saved decision)
  let filter = "";
  let signature = "";
  let loading = false;
  let saving = false;
  let applying = false;
  let current = false; // the Conflicts screen is on show
  let lastOpen = null;
  const open = new Set();
  const shown = {};

  const effective = (c) => (c.id in edits ? edits[c.id] : c.decision) || null;
  function setEdit(c, action) {
    const value = action || null;
    if ((c.decision || null) === value) delete edits[c.id]; else edits[c.id] = value;
  }
  function decide(items, action) {
    for (const c of items) setEdit(c, action === LATER ? null : action);
    render();
  }
  function common(items) {
    let value;
    for (const c of items) {
      const v = effective(c) || LATER;
      if (value === undefined) value = v; else if (value !== v) return MIXED;
    }
    return value || LATER;
  }
  const labelFor = (c, action) => {
    const g = GROUPS.find((x) => x.kind === c.kind);
    const found = (g && (g.actionsFor ? g.actionsFor(c) : g.actions) || []).find((a) => a[0] === action);
    return found ? found[1] : "";
  };

  function choiceSelect(label, value, actions, onPick, allowMixed) {
    const select = el("ui-select", { "default-value": value },
      el("ui-select-trigger", {}, el("button", { type: "button", "aria-label": label }, el("ui-select-value"))),
      el("ui-select-content", {},
        ...actions.map(([v, text]) => el("ui-select-item", { value: v, text })),
        el("ui-select-item", { value: LATER, text: "Decide later" }),
        allowMixed && value === MIXED ? el("ui-select-item", { value: MIXED, text: "Mixed: decided per photo" }) : null));
    select.addEventListener("valuechange", (e) => {
      const v = e.detail.value == null ? LATER : String(e.detail.value);
      if (v !== MIXED && v !== value) onPick(v);
    });
    return select;
  }

  // a picture of one side; Amazon pictures are only fetched on a tap (each one is a download)
  function preview(c, side, label) {
    const src = `/api/preview?id=${encodeURIComponent(c.id)}&side=${side}`;
    const figure = el("figure", { class: "m-thumb" });
    const caption = el("figcaption", { class: "m-muted small", text: label });
    const show = () => {
      const img = el("img", { src, alt: `${label}: ${c.name || nameOf(c.rel)}`, loading: "lazy", decoding: "async" });
      img.addEventListener("error", () => link.replaceWith(el("span", { class: "m-noprev", text: "No preview" })));
      const link = el("a", { href: src, target: "_blank", rel: "noopener", title: "Open full size" }, img);
      figure.replaceChildren(link, caption);
    };
    if (side === "amazon" && c.kind !== "different") {
      const b = el("button", { type: "button", class: "m-noprev", text: "Show Amazon's copy" });
      b.addEventListener("click", show);
      figure.append(b, caption);
    } else show();
    return figure;
  }
  function previews(c) {
    if (c.kind === "different") return el("div", { class: "m-thumbs" }, preview(c, "local", "Your folder"), preview(c, "amazon", "Amazon"));
    return el("div", { class: "m-thumbs" }, c.kind === "deleted_locally" ? preview(c, "amazon", "Amazon") : preview(c, "local", "Your folder"));
  }

  function photoRow(c, group) {
    const status = c.kind === "deleted_on_amazon"
      ? (c.amazon_status === "TRASH" ? "in the Amazon trash" : c.amazon_status === "GONE" ? "gone from Amazon" : "") : "";
    const now = effective(c);
    let state = null;
    if (c.last_error) state = el("p", { class: "m-conflict-error small", text: `Last attempt failed: ${c.last_error}` });
    else if (c.id in edits) state = el("p", { class: "m-muted small", text: now ? `Unsaved: ${labelFor(c, now)}` : "Unsaved: decide later" });
    else if (now) state = el("p", { class: "m-muted small", text: `Decided: ${labelFor(c, now)}` });
    return el("li", { class: "m-conflict-row" },
      previews(c),
      el("p", { class: "m-conflict-file", text: c.name || nameOf(c.rel) || "(unnamed)" }),
      el("p", { class: "m-muted small", text: [fmtSize(c.size), `Photo date ${fmtDate(c.taken)}`, status].filter(Boolean).join(" · ") }),
      c.note ? el("p", { class: "m-muted small", text: c.note }) : null,
      state,
      choiceSelect(`What to do with ${c.name || nameOf(c.rel)}`, now || LATER, group.actionsFor ? group.actionsFor(c) : group.actions,
        (v) => decide([c], v), false));
  }

  function folderBlock(group, key, items) {
    const id = `${group.kind}|${key}`;
    const isOpen = open.has(id);
    const decided = items.filter((c) => effective(c)).length;
    const sub = [plural(items.length, "photo", "photos")];
    const total = (data.folders || {})[key];
    if (!filter && Number.isInteger(total) && total > 0 && items.length >= total) sub.push("whole folder");
    if (decided) sub.push(`${num(decided)} decided`);
    const body = el("div", { class: "m-folder-body", hidden: !isOpen });
    const toggle = el("button", { type: "button", class: "m-folder-toggle", "aria-expanded": String(isOpen) },
      el("span", { class: "m-chevron", "aria-hidden": "true" }),
      el("span", { class: "m-folder-title" },
        el("span", { class: "m-folder-name", text: key === "" ? "Top of the photos folder" : key }),
        el("span", { class: "m-muted small", text: sub.join(" · ") })));
    const fill = () => {
      const limit = shown[id] || PAGE;
      const list = el("ul", { class: "m-conflict-list" }, ...items.slice(0, limit).map((c) => photoRow(c, group)));
      const more = items.length > limit
        ? el("button", { type: "button", class: "m-link", text: `Show ${Math.min(PAGE, items.length - limit)} more (${num(items.length - limit)} not shown)` })
        : null;
      if (more) more.addEventListener("click", () => { shown[id] = limit + PAGE; fill(); });
      body.replaceChildren(list, more || "");
    };
    if (isOpen) fill();
    toggle.addEventListener("click", () => {
      const now = !open.has(id);
      if (now) open.add(id); else open.delete(id);
      toggle.setAttribute("aria-expanded", String(now));
      body.hidden = !now;
      if (now && !body.childElementCount) fill();
    });
    return el("div", { class: "m-folder" },
      toggle,
      choiceSelect(`Decision for all ${items.length} photos in ${key || "the top folder"}`, common(items), group.actions, (v) => decide(items, v), true),
      body);
  }

  function groupPanel(group, rows) {
    const byKey = new Map();
    for (const c of rows) {
      const k = parentOf(c.rel);
      if (!byKey.has(k)) byKey.set(k, []);
      byKey.get(k).push(c);
    }
    const keys = [...byKey.keys()].sort((a, b) => byKey.get(b).length - byKey.get(a).length || a.localeCompare(b));
    const scope = filter ? `the ${plural(rows.length, "photo", "photos")} shown` : `all ${plural(rows.length, "photo", "photos")}`;
    return el("section", { class: "m-card m-conflict-group", "aria-label": group.title },
      el("div", {}, el("h3", { text: group.title }),
        el("p", { class: "m-muted small", text: `${plural(rows.length, "photo", "photos")} · ${plural(keys.length, "folder", "folders")}` })),
      el("label", { class: "m-muted small", text: `Decide for ${scope}` }),
      choiceSelect(`Decision for ${scope}`, common(rows), group.actions, (v) => decide(rows, v), true),
      ...keys.map((k) => folderBlock(group, k, byKey.get(k))));
  }

  function updateBar() {
    const n = Object.keys(edits).length;
    $("m-conflicts-bar").hidden = !current || data.conflicts.length === 0;
    $("m-conflicts-save").querySelector("button").disabled = !n || saving;
    $("m-conflicts-discard").querySelector("button").disabled = !n || saving;
    const pending = data.conflicts.filter((c) => c.decision).length;
    $("m-conflicts-apply").hidden = pending === 0 || n > 0;  // unsaved edits: save them first
    $("m-conflicts-apply").querySelector("button").disabled = applying;
    $("m-conflicts-discard").hidden = !$("m-conflicts-apply").hidden;
    $("m-conflicts-status").textContent = n ? `${plural(n, "unsaved decision", "unsaved decisions")}`
      : pending ? `${plural(pending, "decision", "decisions")} saved` : "Nothing decided yet";
  }

  function render() {
    const items = data.conflicts;
    const empty = $("m-conflicts-empty");
    empty.hidden = items.length > 0;
    empty.textContent = items.length ? "" : "No conflicts. Photos deleted on only one side, photos that differ, and photos with a different namesake on Amazon show up here.";
    $("m-conflicts-help").hidden = items.length === 0;
    $("m-conflicts-search-box").hidden = items.length === 0;
    const q = filter.trim().toLowerCase();
    const rows = q ? items.filter((c) => String(c.rel).toLowerCase().includes(q)) : items;
    const parts = [];
    for (const group of GROUPS) {
      const mine = rows.filter((c) => c.kind === group.kind);
      if (mine.length) parts.push(groupPanel(group, mine));
    }
    if (items.length && !rows.length) parts.push(el("p", { class: "m-muted", text: "No conflicts match the search." }));
    $("m-conflicts-groups").replaceChildren(...parts);
    updateBar();
  }

  async function load() {
    if (loading) return;
    loading = true;
    try {
      const res = await fetch("/api/conflicts", { credentials: "same-origin" });
      if (!res.ok) return;
      const next = await res.json();
      const sig = JSON.stringify([next.folders, next.conflicts.map((c) => [c.id, c.decision, c.last_error, c.kind, c.amazon_status])]);
      data = { ...data, ...next, folders: next.folders || {} };
      const ids = new Set(data.conflicts.map((c) => c.id));
      for (const id of Object.keys(edits)) if (!ids.has(id)) delete edits[id];
      if (sig !== signature) { signature = sig; render(); }
    } catch (e) {
      // the status poll shows connection problems
    } finally {
      loading = false;
    }
  }

  async function applyNow() {
    applying = true;
    updateBar();
    try {
      const { res, body } = await postJSON("/api/conflicts/apply", {});
      if (res.status === 202) notify("Carrying out the decisions", `${plural(body.decisions, "decision", "decisions")}. Nothing else is synced.`, "success");
      else if (res.status === 409) notify("A run is in progress", "Press this again after it ends.", "warning");
      else notify("Could not start", body.error || `HTTP ${res.status}`, "error");
    } catch (e) {
      notify("Could not start", "The server did not answer.", "error");
    }
    applying = false;
    updateBar();
  }

  async function save() {
    saving = true;
    updateBar();
    try {
      const { res, body } = await postJSON("/api/conflicts", { decisions: edits });
      if (res.status === 200) {
        notify(body.applied === "now" ? "Saved, applying now" : "Saved, applied at the next run", "Decisions are carried out by the sync.", "success");
        edits = {};
        signature = "";
      } else if (res.status === 400 && body.errors) {
        notify("Some decisions were not accepted", Object.values(body.errors)[0], "error");
        signature = "";
      } else notify("Could not save", body.error || `HTTP ${res.status}`, "error");
    } catch (e) {
      notify("Could not save", "The server did not answer.", "error");
    }
    saving = false;
    await load();
    updateBar();
  }

  let filterTimer = null;
  $("m-conflicts-filter").addEventListener("input", (e) => {
    clearTimeout(filterTimer);
    filterTimer = setTimeout(() => { filter = e.target.value; render(); }, 200);
  });
  $("m-conflicts-save").querySelector("button").addEventListener("click", save);
  $("m-conflicts-apply").querySelector("button").addEventListener("click", applyNow);
  $("m-conflicts-discard").querySelector("button").addEventListener("click", () => { edits = {}; render(); });
  $("m-conflicts-back").addEventListener("click", () => showView("status", true));
  $("m-conflicts-link").addEventListener("click", () => showView("conflicts", true));
  load();

  return {
    // called when the screen is shown or hidden
    shown(on) {
      current = on;
      updateBar();
      if (on) load();
    },
    // called with every /api/status answer
    update(s) {
      const n = Number.isInteger(s.conflicts_open) ? s.conflicts_open : 0;
      $("m-conflicts-link-count").textContent = n ? `(${num(n)})` : "";
      if (n !== lastOpen) { lastOpen = n; load(); } else if (current && s.running) load();
    },
  };
}
