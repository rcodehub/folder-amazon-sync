// Settings tab (saved to /data/settings.json, applied without a restart) and the
// Appearance tab (themes and styles from theme.js). Values go in with textContent and
// properties only, never innerHTML.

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

// the mode picked on the form, and what that mode does with photos deleted in the folder
const twoWay = (v) => String(v.TWO_WAY_SYNC) === "true";
const localRule = (v) => (twoWay(v) ? v.TWO_WAY_LOCAL_DELETE : v.BACKUP_LOCAL_DELETE);
const modeName = (v) => (twoWay(v) ? "two-way sync" : "one-way backup");

// which settings only matter in some cases (shown dimmed otherwise)
const ACTIVE_WHEN = {
  AP_DELETE_MODE: (v) => localRule(v) === "delete",
  PRUNE_MODE: (v) => localRule(v) === "keep",
  PRUNE_MAX_COUNT: (v) => localRule(v) === "keep" && ["max_count", "both"].includes(v.PRUNE_MODE),
  PRUNE_KEEP_RECENT_DAYS: (v) => localRule(v) === "keep" && ["keep_recent", "both"].includes(v.PRUNE_MODE),
  FOLDER_ALBUM_PREFIX: (v) => v.FOLDER_ALBUMS !== "off",
  TRANSFER_TIMEZONE: (v) => Boolean(v.TRANSFER_WINDOW),
  TWO_WAY_IGNORE_ALBUMS: (v) => String(v.TWO_WAY_FOLLOW_ALBUMS) !== "false",
};
const INACTIVE_NOTE = {
  AP_DELETE_MODE: (v) => `Not used now: in ${modeName(v)}, photos deleted in your folder are not deleted on Amazon.`,
  PRUNE_MODE: (v) => `Not used now: in ${modeName(v)}, photos deleted in your folder are not kept on Amazon.`,
  PRUNE_MAX_COUNT: () => "Used with clean-up above a number of files.",
  PRUNE_KEEP_RECENT_DAYS: () => "Used with clean-up after some days.",
  FOLDER_ALBUM_PREFIX: () => "Used when Make Amazon albums from my folders is on.",
  TRANSFER_TIMEZONE: () => "Used with upload hours.",
  TWO_WAY_IGNORE_ALBUMS: () => "Used when album moves made on Amazon are followed.",
};
// sections that belong to one mode: only the chosen mode's are shown (the other keeps its values)
const SECTION_MODE = { backup: false, two_way: true };

export function initSettings({ postJSON, notify, refresh }) {
  let view = null; // last /api/settings answer
  let saved = {}; // values as loaded (secrets: {set})
  let edits = {}; // key -> new value (secrets: string, "" = remove)
  const fields = {}; // key -> {wrap, error, field}

  const current = () => {
    const out = {};
    for (const [k, v] of Object.entries(saved)) out[k] = k in edits ? edits[k] : v;
    return out;
  };

  // Changes are saved as they are made: switches, choices and the mode at once, typed values
  // after a short pause (or when the field loses focus).
  let settingsTimer = null;
  let saving = false;
  let saveAgain = false;

  function setEdit(key, value) {
    const field = fields[key].field;
    const original = field.type === "secret" ? undefined : saved[key];
    if (field.type !== "secret" && String(value) === String(original)) delete edits[key];
    else edits[key] = value;
    clearError(key);
    updateState();
    const typed = !["bool", "choice"].includes(field.type);
    scheduleSave(typed ? 900 : 0);
  }

  function scheduleSave(delay) {
    clearTimeout(settingsTimer);
    if (!Object.keys(edits).length) return;
    setStatus("pending", "Unsaved change…");
    settingsTimer = setTimeout(saveNow, delay);
  }

  function setStatus(state, text) {
    const status = $("settings-status");
    status.dataset.state = state;
    status.textContent = text;
  }

  async function saveNow() {
    clearTimeout(settingsTimer);
    if (!view || !view.editable) return;
    if (saving) { saveAgain = true; return; }
    const sent = { ...edits };
    if (!Object.keys(sent).length) return;
    saving = true;
    setStatus("saving", "Saving…");
    const { res, body } = await postJSON("/api/settings", { values: sent })
      .catch(() => ({ res: { ok: false, status: 0 }, body: {} }));
    saving = false;
    if (!res.ok) {
      for (const [key, message] of Object.entries(body.errors || {})) showError(key, message);
      setStatus("error", `Not saved: ${body.error || `HTTP ${res.status}`}`);
    } else {
      for (const [key, value] of Object.entries(sent)) {
        saved[key] = fields[key] && fields[key].field.type === "secret" ? { set: value !== "" } : value;
        if (edits[key] === value) delete edits[key];
      }
      const now = (body.now || []).length > 0;
      const later = (body.next_run || []).some((k) => !(body.now || []).includes(k));
      setStatus("saved", body.status === "unchanged" ? "All changes saved."
        : `Saved${now && !later ? "; in effect now." : now ? "; some changes are in effect now, the rest from the next run." : "; in effect from the next run."}`);
      if (!view.saved) view.saved = true;
      if ("TWO_WAY_SYNC" in sent) refresh();
    }
    updateState();
    if (saveAgain || (res.ok && Object.keys(edits).length)) {
      saveAgain = false;
      scheduleSave(0);
    }
  }

  function clearError(key) {
    const f = fields[key];
    if (!f) return;
    f.wrap.removeAttribute("invalid");
    f.error.hidden = true;
    f.error.textContent = "";
  }

  function showError(key, message) {
    const f = fields[key];
    if (!f) return false;
    f.wrap.setAttribute("invalid", "");
    f.error.textContent = message;
    f.error.hidden = false;
    return true;
  }

  function updateState() {
    const dirty = Object.keys(edits).length > 0;
    $("settings-bar").toggleAttribute("data-dirty", dirty);
    const values = current();
    for (const [key, test] of Object.entries(ACTIVE_WHEN)) {
      const f = fields[key];
      if (!f) continue;
      const active = test(values);
      f.wrap.toggleAttribute("data-inactive", !active);
      f.note.textContent = active ? "" : INACTIVE_NOTE[key](values);
      f.note.hidden = active;
    }
    for (const section of document.querySelectorAll("#settings-sections [data-section]")) {
      const mode = SECTION_MODE[section.dataset.section];
      if (mode !== undefined) section.hidden = mode !== twoWay(values);
    }
    const other = $("mode-other-note");
    if (other) {
      other.textContent = twoWay(values)
        ? "Your one-way backup settings are kept and come back if you switch to one-way backup."
        : "Your two-way sync settings are kept and come back if you switch to two-way sync.";
    }

  }

  function control(field, value, editable) {
    const key = field.key;
    const id = `set-${key}`;
    if (field.display === "cards") {
      // a radio group with one explained card per option (the Mode)
      const group = el("ui-radio-group", { id, name: key, "default-value": value, disabled: !editable,
                                           "aria-label": field.label, class: "mode-cards" },
        ...field.options.map(([v, label], i) => el("ui-field", { class: "mode-card" },
          el("label", { class: "mode-card-head" },
            el("ui-radio", { value: v }, el("ui-radio-indicator")),
            el("ui-field-label", { text: label })),
          el("ui-field-description", { text: (field.option_help || [])[i] || "" }))));
      group.addEventListener("valuechange", (e) => setEdit(key, e.detail.value == null ? "" : String(e.detail.value)));
      return group;
    }
    if (field.type === "bool") {
      const sw = el("ui-switch", { id, name: key, "default-checked": value === "true", disabled: !editable },
        el("ui-switch-thumb"));
      sw.addEventListener("checkedchange", (e) => setEdit(key, e.detail.value ? "true" : "false"));
      return sw;
    }
    if (field.type === "choice") {
      const select = el("ui-select", { id, name: key, "default-value": value, disabled: !editable },
        el("ui-select-trigger", {}, el("button", { type: "button", "aria-label": field.label }, el("ui-select-value"))),
        el("ui-select-content", {}, ...field.options.map(([v, label]) => el("ui-select-item", { value: v, text: label }))));
      select.addEventListener("valuechange", (e) => setEdit(key, e.detail.value == null ? "" : String(e.detail.value)));
      if (!field.option_help) return select;
      // explain the option that is picked right now
      const explain = el("p", { class: "option-help", "aria-live": "polite" });
      const show = (v) => {
        const i = field.options.findIndex(([o]) => o === v);
        explain.textContent = i >= 0 ? field.option_help[i] || "" : "";
      };
      show(value);
      select.addEventListener("valuechange", (e) => show(e.detail.value == null ? "" : String(e.detail.value)));
      select.explain = explain; // shown under the question's description, see render()
      return select;
    }
    if (field.type === "int" || field.type === "number") {
      const attrs = { id, name: key, min: field.min, max: field.max, step: field.step || 1, disabled: !editable,
                      locale: "en-US" };
      if (value !== "") attrs["default-value"] = value;
      const input = el("input", { "aria-label": field.label, placeholder: field.optional ? "Not set" : null });
      const num = el("ui-number-input", attrs,
        el("ui-number-input-group", {},
          el("ui-number-input-decrement", {}, el("button", { type: "button", "aria-label": "Less" })),
          el("ui-number-input-control", {}, input),
          el("ui-number-input-increment", {}, el("button", { type: "button", "aria-label": "More" }))));
      num.addEventListener("valuechange", (e) => setEdit(key, e.detail.value == null ? "" : String(e.detail.value)));
      // plain numbers (2048, not 2,048): they are compared with and saved as plain text
      customElements.whenDefined("ui-number-input").then(() => {
        num.format = { useGrouping: false, maximumFractionDigits: 4 };
      });
      return num;
    }
    if (field.type === "secret") {
      const isSet = Boolean(value && value.set);
      const status = el("span", { class: "secret-state", text: isSet ? "Set" : "Not set" });
      const input = el("input", { type: "password", autocomplete: "off", "aria-label": field.label,
                                  placeholder: isSet ? "Type a new value to replace it" : "Not set",
                                  disabled: !editable });
      const pw = el("ui-password-input", {}, input,
        el("ui-password-input-toggle", {}, el("button", { type: "button", "aria-label": "Show" })));
      input.addEventListener("input", () => {
        if (input.value) setEdit(key, input.value);
        else { delete edits[key]; clearError(key); updateState(); }
      });
      const row = el("div", { class: "secret-row" }, status, pw);
      if (editable && isSet) {
        const remove = el("button", { type: "button", class: "small-button", text: "Remove" });
        remove.addEventListener("click", () => {
          input.value = "";
          status.textContent = "Will be removed when you save";
          setEdit(key, "");
        });
        row.append(remove);
      }
      return row;
    }
    const input = el("input", { type: "text", "aria-label": field.label, placeholder: field.placeholder || "",
                                maxlength: field.max, disabled: !editable, spellcheck: "false" });
    input.value = value;
    input.addEventListener("input", () => setEdit(key, input.value));
    return el("ui-input", {}, input);
  }

  function render() {
    const editable = view.editable;
    const container = $("settings-sections");
    const sections = view.sections.map((section) => {
      const body = section.fields.map((field) => {
        const value = view.values[field.key];
        const wrap = el("ui-field", { class: `setting setting-${field.type}`, "data-key": field.key });
        const label = el("ui-field-label", {}, el("span", { text: field.label }),
          el("code", { class: "setting-key", text: field.key }));
        const error = el("ui-field-error", { match: "true", hidden: true });
        const note = el("p", { class: "setting-note", hidden: true });
        const input = control(field, value, editable);
        wrap.append(label, input, el("ui-field-description", { text: field.help }), input.explain || "", note, error);
        fields[field.key] = { wrap, error, note, field };
        return wrap;
      });
      if (section.id === "mode") body.push(el("p", { class: "muted small", id: "mode-other-note" }));
      return el("fieldset", { class: "settings-section panel", "data-section": section.id },
        el("legend", { text: section.title }), ...body);
    });
    container.replaceChildren(...sections);

    const note = $("settings-note");
    const lines = [];
    if (view.ignored_variables.length) {
      lines.push(`These container variables are ignored because the setting is saved here: ${view.ignored_variables.join(", ")}. ` +
        "You can remove them from the container template.");
    }
    if (view.running) lines.push("A sync is running now; changes apply from the next run.");
    showPassword(view.password || {});
    note.textContent = lines.join(" ");
    note.hidden = lines.length === 0;
    setStatus("idle", view.saved
      ? "Changes are saved as you make them and apply from the next run; no restart needed."
      : "Showing the container variables. Your first change saves all settings here on the dashboard.");
    updateState();
  }

  async function load() {
    try {
      const res = await fetch("/api/settings", { credentials: "same-origin" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      view = await res.json();
    } catch (e) {
      $("settings-sections").replaceChildren(el("p", { class: "muted", text: `Could not load the settings (${e.message}).` }));
      return;
    }
    saved = { ...view.values };
    edits = {};
    // draw now: the UI SDK loads each component when its tag first appears, then upgrades it
    render();
  }

  // Dashboard password -------------------------------------------------------------------
  let passwordSet = false;
  function showPassword(info) {
    passwordSet = Boolean(info.set);
    $("password-state").textContent = passwordSet
      ? "Set. Every browser signs in with it." + (info.variable_ignored
        ? " The DASHBOARD_PASSWORD container variable is ignored now; you can remove it from the template." : "")
      : "Not set: anyone who can open this page can use it. Set a password to require a sign-in.";
    $("password-trigger-button").textContent = passwordSet ? "Change password" : "Set a password";
    $("pw-remove-trigger").hidden = !passwordSet;
  }

  function fieldError(fieldId, errorId, message) {
    const field = $(fieldId);
    if (field) field.invalid = message ? true : undefined;
    $(errorId).textContent = message || "";
  }

  function resetPasswordForm() {
    for (const id of ["pw-current", "pw-new", "pw-confirm"]) $(id).value = "";
    for (const id of ["pw-current-field", "pw-new-field", "pw-confirm-field"]) $(id).invalid = undefined;
    $("pw-error").textContent = "";
    $("pw-current-field").hidden = !passwordSet;
    $("password-dialog-title").textContent = passwordSet ? "Change the dashboard password" : "Set a dashboard password";
    $("password-dialog-text").textContent = passwordSet
      ? "Every browser is signed out and signs in again with the new password."
      : "From then on every browser has to sign in with it.";
  }

  async function sendPassword(body, errorTarget) {
    const { res, body: answer } = await postJSON("/api/password", body)
      .catch(() => ({ res: { ok: false, status: 0 }, body: {} }));
    if (!res.ok) {
      const errors = answer.errors || {};
      if (errorTarget === "remove") fieldError("pw-remove-field", "pw-remove-error", errors.current || answer.error || `HTTP ${res.status}`);
      else {
        if (errors.current) $("pw-current-field").invalid = true;
        if (errors.new) $("pw-new-field").invalid = true;
        $("pw-error").textContent = answer.error || `HTTP ${res.status}`;
      }
      throw new Error(answer.error || "failed");
    }
    return answer;
  }

  async function savePassword() {
    const current = $("pw-current").value;
    const next = $("pw-new").value;
    $("pw-error").textContent = "";
    if (passwordSet && !current) { $("pw-current-field").invalid = true; $("pw-error").textContent = "Enter the current password."; throw new Error("x"); }
    if (next.length < 8) { $("pw-new-field").invalid = true; $("pw-error").textContent = "Use at least 8 characters."; throw new Error("x"); }
    if (next !== $("pw-confirm").value) { $("pw-confirm-field").invalid = true; $("pw-error").textContent = "The two passwords are not the same."; throw new Error("x"); }
    await sendPassword({ current, new: next });
    notify("Password saved", "Other browsers are signed out. This page reloads.", "success");
    setTimeout(() => window.location.reload(), 900); // new session cookie and CSRF token
  }

  async function removePassword() {
    await sendPassword({ current: $("pw-remove-current").value, new: "" }, "remove");
    notify("Password removed", "The dashboard is open to anyone who can reach it. This page reloads.", "warning");
    setTimeout(() => window.location.reload(), 900);
  }

  Promise.all(["ui-dialog", "ui-dialog-close"].map((t) => customElements.whenDefined(t))).then(() => {
    $("password-trigger").removeAttribute("disabled");
    $("password-dialog").addEventListener("openchange", (e) => { if (e.detail.value === true) resetPasswordForm(); });
    $("pw-save").addEventListener("action", (e) => e.detail.waitUntil(savePassword()));
    $("pw-remove-dialog").addEventListener("openchange", (e) => {
      if (e.detail.value === true) { $("pw-remove-current").value = ""; fieldError("pw-remove-field", "pw-remove-error", ""); }
    });
    $("pw-remove-confirm").addEventListener("action", (e) => e.detail.waitUntil(removePassword()));
    $("open-note-set").addEventListener("click", () => {
      $("tabs").value = "settings";
      resetPasswordForm();
      $("password-dialog").open = true;
    });
  });
  for (const id of ["pw-current", "pw-new", "pw-confirm"]) {
    $(id).addEventListener("input", () => { $(`${id}-field`).invalid = undefined; $("pw-error").textContent = ""; });
  }

  $("settings-form").addEventListener("submit", (event) => { event.preventDefault(); saveNow(); });
  // a typed value is saved as soon as the field loses focus
  $("settings-sections").addEventListener("focusout", () => { if (Object.keys(edits).length) scheduleSave(0); });

  // Appearance -----------------------------------------------------------------------
  const Theme = window.Theme;
  let look = Theme ? Theme.look : {};
  let lookTimer = null;

  function saveLook() {
    clearTimeout(lookTimer);
    lookTimer = setTimeout(async () => {
      if (!view || !view.editable) {
        $("look-status").textContent = "Shown in this browser only.";
        return;
      }
      const { res } = await postJSON("/api/ui/look", look).catch(() => ({ res: { ok: false } }));
      $("look-status").textContent = res.ok ? "Saved for every browser." : "Could not save the look.";
    }, 400);
  }

  function setLook(change) {
    look = { ...look, ...change };
    Theme.apply(look);
    markLook();
    saveLook();
  }

  function markLook() {
    for (const b of document.querySelectorAll("#look-themes [data-id]")) b.setAttribute("aria-checked", String(b.dataset.id === look.theme));
    for (const b of document.querySelectorAll("#look-styles [data-id]")) b.setAttribute("aria-checked", String(b.dataset.id === look.style));
  }

  function buildLook() {
    if (!Theme) return;
    const mode = Theme.mode.effective();
    $("look-themes").replaceChildren(...Theme.THEMES.map((t) => {
      const p = t[mode];
      const chip = el("span", { class: "swatch-colors", "aria-hidden": "true" },
        el("span", { class: "sw-bg" }), el("span", { class: "sw-surface" }), el("span", { class: "sw-accent" }));
      chip.children[0].style.background = p.bg;
      chip.children[1].style.background = p.surface;
      chip.children[2].style.background = p.accent;
      const b = el("button", { type: "button", class: "swatch", role: "radio", "data-id": t.id }, chip, el("span", { text: t.name }));
      b.addEventListener("click", () => setLook({ theme: t.id }));
      return b;
    }));
    $("look-styles").replaceChildren(...Theme.STYLES.map((st) => {
      const b = el("button", { type: "button", class: "style-card", role: "radio", "data-id": st.id, "data-preview": st.id },
        el("span", { class: "style-name", text: st.name }), el("span", { class: "muted small", text: st.desc }));
      b.addEventListener("click", () => setLook({ style: st.id }));
      return b;
    }));
    markLook();
  }

  const lookControls = { radius: "look-radius", density: "look-density", shadow: "look-shadow", width: "look-width" };

  // Font: a list (the choices no longer fit a row), each name shown in its own font
  if (Theme && $("look-font-slot")) {
    const THEME_FONT = "theme";
    const items = [[THEME_FONT, "The theme's font", null],
      ...Object.entries(Theme.FONT_NAMES).map(([k, name]) => [k, name, Theme.FONTS[k]])];
    const fontSelect = el("ui-select", { id: "look-font", "default-value": look.font || THEME_FONT, "aria-label": "Font" },
      el("ui-select-trigger", {}, el("button", { type: "button", "aria-label": "Font" }, el("ui-select-value"))),
      el("ui-select-content", {}, ...items.map(([value, name, stack]) => {
        const item = el("ui-select-item", { value, text: name });
        if (stack) item.style.fontFamily = stack; // CSSOM, allowed by the page's CSP
        return item;
      })));
    fontSelect.addEventListener("valuechange", (e) => {
      const v = e.detail.value == null ? THEME_FONT : String(e.detail.value);
      setLook({ font: v === THEME_FONT ? "" : v });
    });
    $("look-font-slot").replaceChildren(fontSelect);
  }
  customElements.whenDefined("ui-segmented-control").then(() => {
    for (const [key, id] of Object.entries(lookControls)) {
      const c = $(id);
      c.value = String(look[key] ?? "");
      c.addEventListener("valuechange", (e) => {
        const v = e.detail.value;
        setLook({ [key]: key === "radius" ? Number(v) : v });
      });
    }
    const m = $("look-mode");
    m.value = Theme ? Theme.mode.pref() : "auto";
    m.addEventListener("valuechange", (e) => Theme.mode.set(e.detail.value));
  });
  window.addEventListener("fas-theme", () => {
    // the server's saved look may arrive after the page; keep the controls in step
    look = Theme.look;
    buildLook();
    for (const [key, id] of Object.entries(lookControls)) {
      const c = $(id);
      if (c && String(c.value ?? "") !== String(look[key] ?? "")) c.value = String(look[key] ?? "");
    }
    const m = $("look-mode");
    if (m && m.value !== Theme.mode.pref()) m.value = Theme.mode.pref();
    const f = $("look-font");
    if (f && f.value !== (look.font || "theme")) f.value = look.font || "theme";
  });
  buildLook();

  load();
  return { reload: load };
}
