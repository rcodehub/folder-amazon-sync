// Conflicts tab: photos deleted on only one side, that differ, or with a different namesake on Amazon. The sync writes conflicts.json (with the
// number of tracked photos per folder); decisions go back through POST /api/conflicts.
//
// Built for hundreds or thousands of conflicts: photos are grouped by folder (album), a
// whole folder or a whole group gets one decision, and photo rows are only drawn for the
// folders you open (100 at a time). Values go in with textContent and properties only.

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
  {
    kind: "deleted_locally",
    title: "Deleted in your folder, still on Amazon",
    whole: "The whole folder was deleted here",
    actions: [
      ["delete_on_amazon", "Delete on Amazon", "Move them to the Amazon trash"],
      ["restore_locally", "Restore into the folder", "Download them into the folder again"],
      ["keep_on_amazon_only", "Keep on Amazon only", "Leave them on Amazon and stop asking"],
    ],
  },
  {
    kind: "deleted_on_amazon",
    title: "Deleted on Amazon, still in your folder",
    whole: "Every photo of this folder was deleted on Amazon",
    actions: [
      ["upload_again", "Upload again", "Upload them to Amazon again"],
      ["delete_locally", "Delete from the folder", "Move them to the hidden .folder-amazon-sync-trash folder"],
      ["keep_locally_only", "Keep in the folder only", "Leave them in the folder and stop asking"],
    ],
  },
  {
    kind: "different",
    title: "Different in your folder and on Amazon",
    whole: "Every photo of this folder differs",
    actions: [
      ["use_local", "Keep the folder's version", "Upload the folder's version; Amazon's is kept as the previous version"],
      ["use_amazon", "Keep Amazon's version", "Download Amazon's version; the folder's goes to the hidden .folder-amazon-sync-trash folder"],
      ["accept", "Keep both as they are", "Change nothing and stop asking about this pair"],
    ],
  },
  {
    kind: "album_choice",
    title: "Put into several albums on Amazon",
    whole: "Every photo of this folder is in several albums",
    actions: [["keep_here", "Keep it where it is", "Leave the file in its folder and stop asking"]],
    // per photo: one choice per album it is in now
    actionsFor: (c) => [
      ...(c.options || []).map(([id, name, folder]) => [`move:${id}`, `Move to ${folder}/`, `The folder of album ${name}`]),
      ["keep_here", "Keep it where it is", "Leave the file in its folder and stop asking"],
    ],
  },
  {
    kind: "same_name",
    title: "Same name, different photo on Amazon",
    whole: "Every photo of this folder has a different namesake on Amazon",
    actions: [
      ["keep_folder", "Keep only my folder's photo", "Don't download Amazon's photo (it stays on Amazon) and stop asking"],
      ["download_copy", "Download Amazon's as a copy", "Download it next to yours, with \" (amazon <id>)\" added to its name"],
    ],
  },
];
const PAGE = 100; // photo rows drawn per open folder until "Show more"
const LATER = "later";
const MIXED = "mixed";

const num = (n) => Number(n || 0).toLocaleString();
const plural = (n, one, many) => `${num(n)} ${n === 1 ? one : many}`;

function fmtSize(n) {
  if (!Number.isFinite(n) || n < 0) return "";
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let v = n;
  let i = -1;
  do { v /= 1024; i += 1; } while (v >= 1024 && i < units.length - 1);
  return `${v >= 100 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`;
}

function fmtDate(value, withTime) {
  if (value == null || value === "") return "–";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  return d.toLocaleString(undefined, withTime ? { dateStyle: "medium", timeStyle: "short" } : { dateStyle: "medium" });
}

const parentOf = (rel) => { const i = String(rel).lastIndexOf("/"); return i < 0 ? "" : rel.slice(0, i); };
const nameOf = (rel) => { const i = String(rel).lastIndexOf("/"); return i < 0 ? rel : rel.slice(i + 1); };
const topOf = (rel) => { const i = String(rel).indexOf("/"); return i < 0 ? "" : rel.slice(0, i); };
const folderLabel = (f) => (f === "" ? "Top of the photos folder" : f);

export function initConflicts({ postJSON, notify }) {
  let data = { conflicts: [], folders: {}, folder_albums: "off", two_way: false, local_rule: "keep", amazon_rule: "ask" };
  let edits = {}; // id -> action | null (null = clear the saved decision)
  let groupBy = null; // "folder" | "top"; null = follow FOLDER_ALBUMS
  let filter = "";
  const open = new Set(); // `${kind}|${folder}` of opened folders
  const shown = {}; // same key -> photo rows drawn
  let signature = "";
  let lastOpen = null;
  let loading = false;
  let saving = false;
  let applying = false;

  const labelFor = (kind, action) => {
    if (typeof action === "string" && action.startsWith("move:")) {
      const c = data.conflicts.find((x) => x.kind === kind && (x.options || []).some((o) => `move:${o[0]}` === action));
      const o = c && c.options.find((x) => `move:${x[0]}` === action);
      return o ? `Move to ${o[2]}/` : "Move";
    }
    const g = GROUPS.find((x) => x.kind === kind);
    const a = g && g.actions.find((x) => x[0] === action);
    return a ? a[1] : "";
  };
  const effective = (c) => (c.id in edits ? edits[c.id] : c.decision) || null;

  function setEdit(c, action) {
    const value = action || null;
    if ((c.decision || null) === value) delete edits[c.id];
    else edits[c.id] = value;
  }

  function decide(items, action) {
    for (const c of items) setEdit(c, action === LATER ? null : action);
    render();
  }

  // one value for a set of photos: their common decision, "later", or "mixed"
  function common(items) {
    let value;
    for (const c of items) {
      const v = effective(c) || LATER;
      if (value === undefined) value = v;
      else if (value !== v) return MIXED;
    }
    return value || LATER;
  }

  const mode = () => groupBy || (data.folder_albums === "top" ? "top" : "folder");
  const keyOf = (c) => (mode() === "top" ? topOf(c.rel) : parentOf(c.rel));

  // tracked photos in a group key (whole folder = every tracked photo there is in conflict)
  function tracked(key) {
    const folders = data.folders || {};
    if (mode() === "folder") return folders[key];
    let total = 0;
    let known = false;
    for (const [f, n] of Object.entries(folders)) {
      if (key === "" ? f === "" : f === key || f.startsWith(`${key}/`)) { total += n; known = true; }
    }
    return known ? total : undefined;
  }

  function visible() {
    const q = filter.trim().toLowerCase();
    return q ? data.conflicts.filter((c) => String(c.rel).toLowerCase().includes(q)) : data.conflicts;
  }

  function choiceSelect(label, value, actions, onPick, { allowMixed = true } = {}) {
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

  function stateText(c) {
    const current = effective(c);
    if (c.last_error) return el("span", { class: "conflict-error", text: `Last attempt failed: ${c.last_error}` });
    if (c.id in edits) return el("span", { text: current ? `Unsaved: ${labelFor(c.kind, current)}` : "Unsaved: decide later" });
    if (current) return el("span", { class: "conflict-pending", text: `Decided: ${labelFor(c.kind, current)}` });
    return null;
  }

  // a picture of one side; Amazon pictures are fetched by the server (once, then cached)
  function preview(c, side, label) {
    const src = `/api/preview?id=${encodeURIComponent(c.id)}&side=${side}`;
    const figure = el("figure", { class: "conflict-thumb" });
    const caption = el("figcaption", { class: "muted small", text: label });
    const show = () => {
      const img = el("img", { src, alt: `${label}: ${c.name || nameOf(c.rel)}`, loading: "lazy", decoding: "async" });
      img.addEventListener("error", () => link.replaceWith(el("span", { class: "conflict-noprev small", text: "No preview" })));
      const link = el("a", { href: src, target: "_blank", rel: "noopener", title: "Open full size" }, img);
      figure.replaceChildren(link, caption);
    };
    if (side === "amazon" && c.kind !== "different") {
      // only on request: each Amazon picture is a download
      const b = el("button", { type: "button", class: "conflict-noprev small", text: "Show Amazon's copy" });
      b.addEventListener("click", show);
      figure.append(b, caption);
    } else show();
    return figure;
  }

  function previews(c) {
    if (c.kind === "different") {
      return el("div", { class: "conflict-thumbs" }, preview(c, "local", "Your folder"), preview(c, "amazon", "Amazon"));
    }
    return el("div", { class: "conflict-thumbs" },
      c.kind === "deleted_locally" ? preview(c, "amazon", "Amazon") : preview(c, "local", "Your folder"));
  }

  function photoRow(c, group) {
    const status = c.kind === "deleted_on_amazon"
      ? (c.amazon_status === "TRASH" ? "in the Amazon trash" : c.amazon_status === "GONE" ? "gone from Amazon" : "") : "";
    const facts = el("div", { class: "conflict-facts muted small" },
      el("span", { text: fmtSize(c.size) }),
      el("span", { text: `Photo date ${fmtDate(c.taken, false)}` }),
      el("span", { text: `Found ${fmtDate(c.detected_at, true)}` }));
    const state = stateText(c);
    return el("li", { class: "conflict-row" },
      previews(c),
      el("div", { class: "conflict-main" },
        el("div", { class: "conflict-name" },
          el("span", { class: "conflict-file", text: c.name || nameOf(c.rel) || "(unnamed)" }),
          status ? el("span", { class: "conflict-badge", text: status }) : null,
          mode() === "top" && parentOf(c.rel) !== keyOf(c) ? el("span", { class: "muted small", text: `${parentOf(c.rel)}/` }) : null),
        facts, c.note ? el("div", { class: "conflict-note small", text: c.note }) : null,
        state ? el("div", { class: "conflict-state small" }, state) : null),
      el("div", { class: "conflict-choice" },
        choiceSelect(`What to do with ${c.name || nameOf(c.rel)}`, effective(c) || LATER,
          group.actionsFor ? group.actionsFor(c) : group.actions,
          (v) => decide([c], v), { allowMixed: false })));
  }

  function folderBlock(group, key, items) {
    const id = `${group.kind}|${key}`;
    const total = tracked(key);
    const whole = !filter && Number.isInteger(total) && total > 0 && items.length >= total;
    const trash = items.filter((c) => c.amazon_status === "TRASH").length;
    const decided = items.filter((c) => effective(c)).length;
    const size = items.reduce((sum, c) => sum + (Number.isFinite(c.size) ? c.size : 0), 0);

    // not a <details>: a choice made inside a <summary> can toggle it, so only the title
    // button opens and closes the folder and the decision sits beside it
    const box = el("div", { class: "conflict-folder", "data-whole": whole || null });
    const isOpen = open.has(id);
    box.toggleAttribute("data-open", isOpen);
    const sub = [plural(items.length, "photo", "photos")];
    if (Number.isInteger(total) && !whole) sub.push(`of ${num(total)} in this ${mode() === "top" ? "folder tree" : "folder"}`);
    if (size) sub.push(fmtSize(size));
    if (group.kind === "deleted_on_amazon" && trash && trash < items.length) sub.push(`${num(trash)} in the Amazon trash`);
    if (decided) sub.push(`${num(decided)} decided`);
    const bodyId = `cf-${group.kind}-${Math.abs([...id].reduce((h, ch) => (h * 31 + ch.charCodeAt(0)) | 0, 7))}`;
    const toggle = el("button", { type: "button", class: "conflict-folder-toggle", "aria-expanded": String(isOpen),
                                  "aria-controls": bodyId },
      el("span", { class: "conflict-chevron", "aria-hidden": "true" }),
      el("span", { class: "conflict-folder-title" },
        el("span", { class: "conflict-folder-name", text: folderLabel(key) }),
        whole ? el("span", { class: "conflict-badge conflict-whole", text: group.whole }) : null,
        el("span", { class: "muted small", text: sub.join(" · ") })));
    const choice = el("div", { class: "conflict-folder-choice" },
      choiceSelect(`Decision for all ${items.length} photos in ${folderLabel(key)}`, common(items), group.actions,
        (v) => decide(items, v)));
    const head = el("div", { class: "conflict-folder-head" }, toggle, choice);
    const body = el("div", { class: "conflict-folder-body", id: bodyId, hidden: !isOpen });
    box.append(head, body);

    const fill = () => {
      const limit = shown[id] || PAGE;
      const list = el("ul", { class: "conflict-list" }, ...items.slice(0, limit).map((c) => photoRow(c, group)));
      const more = items.length > limit
        ? el("button", { type: "button", class: "small-button", text: `Show ${Math.min(PAGE, items.length - limit)} more (${num(items.length - limit)} not shown)` })
        : null;
      if (more) more.addEventListener("click", () => { shown[id] = limit + PAGE; fill(); });
      body.replaceChildren(list, more || "");
    };
    if (isOpen) fill();
    toggle.addEventListener("click", () => {
      const nowOpen = !open.has(id);
      if (nowOpen) open.add(id); else open.delete(id);
      toggle.setAttribute("aria-expanded", String(nowOpen));
      box.toggleAttribute("data-open", nowOpen);
      body.hidden = !nowOpen;
      if (nowOpen && !body.childElementCount) fill();
    });
    return box;
  }

  function groupPanel(group, rows) {
    const byKey = new Map();
    for (const c of rows) {
      const k = keyOf(c);
      if (!byKey.has(k)) byKey.set(k, []);
      byKey.get(k).push(c);
    }
    // biggest folders first, then by name
    const keys = [...byKey.keys()].sort((a, b) => byKey.get(b).length - byKey.get(a).length || a.localeCompare(b));
    const wholeCount = keys.filter((k) => {
      const t = tracked(k);
      return !filter && Number.isInteger(t) && t > 0 && byKey.get(k).length >= t;
    }).length;

    const scope = filter ? `the ${plural(rows.length, "photo", "photos")} shown` : `all ${plural(rows.length, "photo", "photos")}`;
    const bulk = el("div", { class: "conflict-bulk" },
      el("span", { class: "small", text: `Decide for ${scope}:` }),
      ...group.actions.map(([v, label, hint]) => {
        const b = el("button", { type: "button", class: "small-button", title: hint, text: label });
        b.addEventListener("click", () => decide(rows, v));
        return b;
      }),
      (() => {
        const b = el("button", { type: "button", class: "small-button", text: "Decide later" });
        b.addEventListener("click", () => decide(rows, LATER));
        return b;
      })());

    const head = el("div", { class: "conflict-group-head" },
      el("h3", { text: group.title }),
      el("span", { class: "muted small", text: [plural(rows.length, "photo", "photos"), plural(keys.length, "folder", "folders"),
        wholeCount ? `${num(wholeCount)} whole` : ""].filter(Boolean).join(" · ") }));

    const toggles = keys.length > 1 ? el("div", { class: "conflict-expand" },
      ...[["Open all", true], ["Close all", false]].map(([text, value]) => {
        const b = el("button", { type: "button", class: "text-button", text });
        b.addEventListener("click", () => {
          for (const k of keys) { if (value) open.add(`${group.kind}|${k}`); else open.delete(`${group.kind}|${k}`); }
          render();
        });
        return b;
      })) : null;

    return el("section", { class: "panel conflict-group", "aria-label": group.title },
      head, bulk, toggles,
      el("div", { class: "conflict-folders" }, ...keys.map((k) => folderBlock(group, k, byKey.get(k)))));
  }

  function updateBar() {
    const n = Object.keys(edits).length;
    $("conflicts-bar").hidden = data.conflicts.length === 0;
    $("conflicts-save").querySelector("button").disabled = !n || saving;
    $("conflicts-discard").querySelector("button").disabled = !n || saving;
    $("conflicts-bar").toggleAttribute("data-dirty", n > 0);
    const pending = data.conflicts.filter((c) => c.decision).length;
    $("conflicts-apply").hidden = pending === 0 || n > 0;  // unsaved edits: save them first
    $("conflicts-apply").querySelector("button").disabled = applying;
    $("conflicts-status").textContent = n
      ? `${plural(n, "unsaved decision", "unsaved decisions")}. Save to carry them out.`
      : pending ? `${plural(pending, "decision", "decisions")} saved, carried out by the sync.` : "Nothing decided yet.";
  }

  function render() {
    const items = data.conflicts;
    const empty = $("conflicts-empty");
    empty.hidden = items.length > 0;
    if (!items.length) {
      empty.textContent = "No conflicts. Photos deleted on only one side, photos that differ, and photos with a different namesake on Amazon show up here." +
        (data.local_rule === "ask" || data.amazon_rule === "ask" ? ""
          : " The Settings tab decides which deletions are asked about here; currently none are, except what Re-upload missing finds in the Amazon trash.");
    }
    $("conflicts-tools").hidden = items.length === 0;
    $("conflicts-group-by").value = mode();
    const rows = visible();
    const parts = [];
    for (const group of GROUPS) {
      const mine = rows.filter((c) => c.kind === group.kind);
      if (mine.length) parts.push(groupPanel(group, mine));
    }
    if (items.length && !rows.length) parts.push(el("p", { class: "muted", text: "No conflicts match the search." }));
    $("conflicts-groups").replaceChildren(...parts);
    updateBar();
  }

  async function load() {
    if (loading) return;
    loading = true;
    try {
      const res = await fetch("/api/conflicts", { credentials: "same-origin" });
      if (!res.ok) return;
      const next = await res.json();
      const sig = JSON.stringify([next.two_way, next.folder_albums, next.folders,
        next.conflicts.map((c) => [c.id, c.decision, c.last_error, c.kind, c.amazon_status])]);
      data = { ...data, ...next, folders: next.folders || {} };
      const ids = new Set(data.conflicts.map((c) => c.id));
      for (const id of Object.keys(edits)) if (!ids.has(id)) delete edits[id];
      if (sig !== signature) {
        signature = sig;
        render();
      }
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
      else if (res.status === 409) notify("A run is in progress", "Press this again after it ends. The decisions stay saved.", "warning");
      else notify("Could not start", body.error || `HTTP ${res.status}`, "error");
    } catch (e) {
      notify("Could not start", "The dashboard server did not answer.", "error");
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
        notify(body.applied === "now" ? "Saved — applying now" : "Saved — applied at the next run",
          "Decisions are carried out by the sync.", "success");
        edits = {};
        signature = "";
      } else if (res.status === 400 && body.errors) {
        notify("Some decisions were not accepted", Object.values(body.errors)[0], "error");
        signature = "";
      } else {
        notify("Could not save", body.error || `HTTP ${res.status}`, "error");
      }
    } catch (e) {
      notify("Could not save", "The dashboard server did not answer.", "error");
    }
    saving = false;
    await load();
    updateBar();
  }

  let filterTimer = null;
  $("conflicts-filter").addEventListener("input", (e) => {
    clearTimeout(filterTimer);
    filterTimer = setTimeout(() => { filter = e.target.value; render(); }, 200);
  });
  customElements.whenDefined("ui-segmented-control").then(() => {
    $("conflicts-group-by").addEventListener("valuechange", (e) => {
      const v = e.detail.value === "top" ? "top" : "folder";
      if (v !== mode()) { groupBy = v; open.clear(); render(); }
    });
  });
  $("conflicts-save").querySelector("button").addEventListener("click", save);
  $("conflicts-apply").querySelector("button").addEventListener("click", applyNow);
  $("conflicts-discard").querySelector("button").addEventListener("click", () => { edits = {}; render(); });
  $("conflict-note-open").addEventListener("click", () => {
    $("tabs").value = "conflicts";
    $("tabs").scrollIntoView({ behavior: "smooth", block: "start" });
  });
  customElements.whenDefined("ui-tabs").then(() => {
    $("tabs").addEventListener("valuechange", (e) => { if (e.detail && e.detail.value === "conflicts") load(); });
  });
  load();

  return {
    // called with every /api/status answer
    update(s) {
      const openCount = Number.isInteger(s.conflicts_open) ? s.conflicts_open : 0;
      $("conflict-count").textContent = openCount ? num(openCount) : "";
      const note = $("conflict-note");
      note.hidden = openCount === 0;
      $("conflict-note-text").textContent = openCount
        ? `${plural(openCount, "photo needs", "photos need")} your decision (deleted on one side only, different, or with a namesake on Amazon). Decide on the Conflicts tab — syncing carries on meanwhile.`
        : "";
      if (openCount !== lastOpen || s.running) {
        lastOpen = openCount;
        load();
      }
    },
  };
}
