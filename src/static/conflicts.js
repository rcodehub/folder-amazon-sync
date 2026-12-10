// Conflicts tab: photos deleted on only one side (two-way sync). The sync writes
// conflicts.json; decisions go back through POST /api/conflicts. Values go in with
// textContent and properties only, never innerHTML.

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
    actions: [
      ["delete_on_amazon", "Delete on Amazon", "Move it to the Amazon trash"],
      ["restore_locally", "Restore into the folder", "Download it into the folder again"],
      ["keep_on_amazon_only", "Keep on Amazon only", "Leave it on Amazon and stop asking"],
    ],
  },
  {
    kind: "deleted_on_amazon",
    title: "Deleted on Amazon, still in your folder",
    actions: [
      ["upload_again", "Upload again", "Upload it to Amazon again"],
      ["delete_locally", "Delete from the folder", "Delete the file in your folder"],
      ["keep_locally_only", "Keep in the folder only", "Leave it in the folder and stop asking"],
    ],
  },
];
const PAGE = 100; // rows drawn per group until "Show more"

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
  const d = typeof value === "number" ? new Date(value < 1e11 ? value * 1000 : value) : new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  const opts = withTime ? { dateStyle: "medium", timeStyle: "short" } : { dateStyle: "medium" };
  return d.toLocaleString(undefined, opts);
}

function splitRel(rel) {
  const s = String(rel || "");
  const i = s.lastIndexOf("/");
  return i < 0 ? ["", s] : [s.slice(0, i), s.slice(i + 1)];
}

export function initConflicts({ postJSON, notify }) {
  let data = { conflicts: [], two_way: false, local_rule: "keep", amazon_rule: "ask" };
  let edits = {}; // id -> action | null (null = clear the saved decision)
  let selected = new Set();
  let shown = {}; // kind -> rows drawn
  let signature = "";
  let lastOpen = null;
  let loading = false;
  let saving = false;

  const labelFor = (kind, action) => {
    const g = GROUPS.find((x) => x.kind === kind);
    const a = g && g.actions.find((x) => x[0] === action);
    return a ? a[1] : "";
  };

  // the action shown for a row: an unsaved edit wins over the saved decision
  const effective = (c) => (c.id in edits ? edits[c.id] : c.decision);

  function setEdit(c, action) {
    const value = action || null;
    if ((c.decision || null) === value) delete edits[c.id];
    else edits[c.id] = value;
  }

  function updateBar() {
    const n = Object.keys(edits).length;
    const any = data.conflicts.length > 0;
    $("conflicts-bar").hidden = !any;
    $("conflicts-save").querySelector("button").disabled = !n || saving;
    $("conflicts-discard").querySelector("button").disabled = !n || saving;
    $("conflicts-bar").toggleAttribute("data-dirty", n > 0);
    const pending = data.conflicts.filter((c) => effective(c)).length;
    $("conflicts-status").textContent = n
      ? `${n} unsaved change(s).`
      : pending ? `${pending} decision(s) saved, waiting for the next run.` : "Nothing decided yet.";
  }

  function updateToolbar(group, box) {
    const rows = data.conflicts.filter((c) => c.kind === group.kind);
    const count = rows.filter((c) => selected.has(c.id)).length;
    box.all.checked = rows.length > 0 && count === rows.length;
    box.all.indeterminate = count > 0 && count < rows.length;
    box.label.textContent = count ? `${count} selected` : "Select all";
    for (const b of box.buttons) b.disabled = count === 0;
  }

  function statusText(c) {
    if (c.kind === "deleted_on_amazon") {
      return c.amazon_status === "TRASH" ? "in the Amazon trash" : c.amazon_status === "GONE" ? "gone from Amazon" : "";
    }
    return "";
  }

  function row(c, group, box) {
    const [dir, name] = splitRel(c.rel);
    const check = el("input", { type: "checkbox", "aria-label": `Select ${c.name || name}` });
    check.checked = selected.has(c.id);
    check.addEventListener("change", () => {
      if (check.checked) selected.add(c.id); else selected.delete(c.id);
      updateToolbar(group, box);
    });

    const status = statusText(c);
    const title = el("div", { class: "conflict-name" },
      el("span", { class: "conflict-file", text: c.name || name || "(unnamed)" }),
      status ? el("span", { class: "conflict-badge", text: status }) : null);
    const path = el("div", { class: "conflict-path muted small", text: dir ? `${dir}/` : "(top folder)" });

    const facts = el("div", { class: "conflict-facts muted small" },
      el("span", { text: fmtSize(c.size) }),
      el("span", { text: `Photo date ${fmtDate(c.taken, false)}` }),
      el("span", { text: `Found ${fmtDate(c.detected_at, true)}` }));

    const current = effective(c);
    const state = el("div", { class: "conflict-state small" });
    if (c.last_error) state.append(el("span", { class: "conflict-error", text: `Last attempt failed: ${c.last_error}` }));
    else if (current && c.id in edits) state.append(el("span", { text: `Unsaved: ${labelFor(c.kind, current)}` }));
    else if (current) state.append(el("span", { class: "conflict-pending", text: `Decided: ${labelFor(c.kind, current)}` }));

    const select = el("ui-select", { name: `d-${c.id}`, "default-value": current || "later" },
      el("ui-select-trigger", {}, el("button", { type: "button", "aria-label": `What to do with ${c.name || name}` },
        el("ui-select-value"))),
      el("ui-select-content", {},
        ...group.actions.map(([v, label]) => el("ui-select-item", { value: v, text: label })),
        el("ui-select-item", { value: "later", text: "Decide later" })));
    select.addEventListener("valuechange", (e) => {
      const v = e.detail.value == null ? "later" : String(e.detail.value);
      const action = v === "later" ? null : v;
      if ((effective(c) || null) === action) return;
      setEdit(c, action);
      updateBar();
      // refresh this row's state line only
      state.replaceChildren(...(action ? [el("span", { text: `Unsaved: ${labelFor(c.kind, action)}` })]
        : c.decision ? [el("span", { text: "Unsaved: decide later" })] : []));
    });

    return el("li", { class: "conflict-row" },
      el("label", { class: "conflict-check" }, check),
      el("div", { class: "conflict-main" }, title, path, facts, state),
      el("div", { class: "conflict-choice" }, select));
  }

  function render() {
    const root = $("conflicts-groups");
    const empty = $("conflicts-empty");
    const items = data.conflicts;
    empty.hidden = items.length > 0;
    if (!items.length) {
      empty.textContent = "No conflicts. Photos deleted on only one side show up here." +
        (data.local_rule === "ask" || data.amazon_rule === "ask" ? ""
          : " The Settings tab decides which deletions are asked about here; currently none are, except what Re-upload missing finds in the Amazon trash.");
    }
    const parts = [];
    for (const group of GROUPS) {
      const rows = items.filter((c) => c.kind === group.kind);
      if (!rows.length) continue;
      const box = { buttons: [] };
      box.all = el("input", { type: "checkbox", "aria-label": `Select all: ${group.title}` });
      box.label = el("span", { class: "small", text: "Select all" });
      const toolbar = el("div", { class: "conflict-toolbar" },
        el("label", { class: "conflict-all" }, box.all, box.label));
      const actions = el("div", { class: "conflict-actions" });
      for (const [value, label, hint] of group.actions) {
        const b = el("button", { type: "button", class: "small-button", title: hint, text: `Apply: ${label}` });
        b.disabled = true;
        b.addEventListener("click", () => {
          for (const c of rows) if (selected.has(c.id)) setEdit(c, value);
          render();
        });
        box.buttons.push(b);
        actions.append(b);
      }
      toolbar.append(actions);
      box.all.addEventListener("change", () => {
        for (const c of rows) { if (box.all.checked) selected.add(c.id); else selected.delete(c.id); }
        for (const cb of list.querySelectorAll('input[type="checkbox"]')) cb.checked = box.all.checked;
        updateToolbar(group, box);
      });

      const limit = shown[group.kind] || PAGE;
      const list = el("ul", { class: "conflict-list" }, ...rows.slice(0, limit).map((c) => row(c, group, box)));
      const more = rows.length > limit
        ? el("button", { type: "button", class: "small-button", text: `Show more (${rows.length - limit} not shown)` })
        : null;
      if (more) more.addEventListener("click", () => { shown[group.kind] = limit + PAGE; render(); });

      parts.push(el("section", { class: "panel conflict-group", "aria-label": group.title },
        el("h3", { text: `${group.title} (${rows.length})` }), toolbar, list, more));
      updateToolbar(group, box);
    }
    root.replaceChildren(...parts);
    updateBar();
  }

  async function load() {
    if (loading) return;
    loading = true;
    try {
      const res = await fetch("/api/conflicts", { credentials: "same-origin" });
      if (!res.ok) return;
      const next = await res.json();
      const sig = JSON.stringify([next.two_way, next.conflicts.map((c) => [c.id, c.decision, c.last_error, c.kind, c.amazon_status])]);
      data = next;
      const ids = new Set(data.conflicts.map((c) => c.id));
      for (const id of Object.keys(edits)) if (!ids.has(id)) delete edits[id];
      for (const id of [...selected]) if (!ids.has(id)) selected.delete(id);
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

  async function save() {
    saving = true;
    updateBar();
    try {
      const { res, body } = await postJSON("/api/conflicts", { decisions: edits });
      if (res.status === 200) {
        notify(body.applied === "now" ? "Saved — applying now" : "Saved — applied at the next run",
          "Decisions are carried out by the sync.", "success");
        edits = {};
        selected = new Set();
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

  $("conflicts-save").querySelector("button").addEventListener("click", save);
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
      const open = Number.isInteger(s.conflicts_open) ? s.conflicts_open : 0;
      $("conflict-count").textContent = open ? String(open) : "";
      const note = $("conflict-note");
      note.hidden = open === 0;
      $("conflict-note-text").textContent = open
        ? `${open} photo${open === 1 ? " was" : "s were"} deleted on only one side. Decide what to do on the Conflicts tab — syncing carries on meanwhile.`
        : "";
      if (open !== lastOpen || s.running) {
        lastOpen = open;
        load();
      }
    },
  };
}
