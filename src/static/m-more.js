// Phone view: Amazon sign-in and sign-out, clearing the errors list and the log, the dry run
// switch, run details and What's new. Same endpoints as the full dashboard. Values go in with
// textContent and properties only.

const $ = (id) => document.getElementById(id);

const num = (n) => Number(n || 0).toLocaleString();
const fmt = num;
const TONE = { errors: "error", held_back: "warning", warnings: "warning", conflicts: "info", wiped: "error", purged: "error" };
const ITEMS_SHOWN = 50;
const VERSIONS_SHOWN = 6;

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

// the markdown the changelog uses: **bold**, `code` and [text](https://…), as DOM nodes
function inline(text) {
  const out = [];
  const pattern = /\*\*(.+?)\*\*|`([^`]+)`|\[([^\]]+)\]\((https:\/\/[^)\s]+)\)/g;
  let last = 0;
  for (const m of text.matchAll(pattern)) {
    if (m.index > last) out.push(document.createTextNode(text.slice(last, m.index)));
    let node;
    if (m[1] !== undefined) { node = make("strong"); node.append(...inline(m[1])); }
    else if (m[2] !== undefined) node = make("code", "", m[2]);
    else {
      node = make("a", "", m[3]);
      node.href = m[4];
      node.target = "_blank";
      node.rel = "noopener noreferrer";
    }
    out.push(node);
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(document.createTextNode(text.slice(last)));
  return out;
}

function versionBlock(v, current) {
  const section = make("section", "m-changelog-version");
  const h3 = make("h3", "", `v${v.version}`);
  if (v.date) {
    const d = new Date(`${v.date}T12:00:00`);
    h3.append(make("time", "m-muted small", Number.isNaN(d.getTime()) ? v.date : d.toLocaleDateString(undefined, { dateStyle: "medium" })));
  }
  if (v.version === current) h3.append(make("span", "m-installed", "Installed"));
  section.append(h3);
  for (const group of v.groups || []) {
    if (group.title) section.append(make("h4", "", group.title));
    const ul = make("ul");
    for (const item of group.items || []) {
      const li = make("li");
      li.append(...inline(item));
      ul.append(li);
    }
    section.append(ul);
  }
  return section;
}

export function initMore({ postJSON, notify, ask, refresh }) {
  let status = null;
  let dialogsReady = false;

  // ---- Amazon sign-in ---------------------------------------------------------------------
  const loginField = $("m-login-field");
  const loginAddress = $("m-login-address");
  const loginLink = $("m-login-link");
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
    if (url) { loginLink.href = url; loginLink.removeAttribute("aria-disabled"); }
    else { loginLink.href = "#"; loginLink.setAttribute("aria-disabled", "true"); }
    loginLink.textContent = label;
  }

  async function startLogin() {
    clearLoginError();
    loginAddress.value = "";
    $("m-login-market").textContent = "";
    setLoginLink(null, "Preparing sign-in…");
    try {
      const { res, body } = await postJSON("/api/amazon-login/start");
      if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
      setLoginLink(body.url, "Open Amazon sign-in ↗");
      $("m-login-market").textContent = `amazon.${body.marketplace}`;
    } catch (e) {
      setLoginLink(null, "Could not prepare the sign-in");
      showLoginError(e.message);
    }
  }

  async function finishLogin() {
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
      showLoginError("The server did not answer.");
      throw e;
    }
    const { res, body } = result;
    if (!res.ok) {
      showLoginError(body.error || `HTTP ${res.status}`);
      if (res.status === 502 || /expired|not started/i.test(body.error || "")) startLogin();
      throw new Error(body.error || "failed");
    }
    notify("Signed in to Amazon", body.sync === "queued"
      ? `Device “${body.device_name}” saved. A sync starts now.` : `Device “${body.device_name}” saved. The next run uses it.`, "success");
    refresh();
  }

  async function signOut() {
    const { res, body } = await postJSON("/api/amazon-login/remove");
    if (!res.ok) {
      notify("Could not sign out of Amazon", body.error || `HTTP ${res.status}`, "error");
      throw new Error(body.error || "failed");
    }
    notify(body.status === "ok" ? "Signed out of Amazon" : "Signed out here", body.message, body.status === "ok" ? "success" : "warning");
    refresh();
  }

  Promise.all(["ui-dialog", "ui-dialog-close", "ui-alert-dialog", "ui-alert-dialog-close"].map((t) => customElements.whenDefined(t))).then(() => {
    dialogsReady = true;
    $("m-login-dialog").addEventListener("openchange", (event) => { if (event.detail.value === true) startLogin(); });
    loginAddress.addEventListener("input", clearLoginError);
    // waitUntil keeps the dialog open while the request runs; a rejected promise keeps it open
    $("m-login-finish").addEventListener("action", (event) => event.detail.waitUntil(finishLogin()));
    $("m-signout-confirm").addEventListener("action", (event) => event.detail.waitUntil(signOut()));
    if (status) update(status);
  });

  // ---- clear the errors list and the log ----------------------------------------------------
  $("m-clear-errors").querySelector("button").addEventListener("click", async () => {
    const { res, body } = await postJSON("/api/errors/clear").catch(() => ({ res: { ok: false, status: 0 }, body: {} }));
    if (res.ok) notify("List cleared", "New errors and warnings show up here as they happen.", "success");
    else notify("Could not clear the list", body.error || `HTTP ${res.status}`, "error");
    refresh();
  });
  $("m-clear-log").querySelector("button").addEventListener("click", () => {
    ask("Clear the log?", "The log shown here is emptied. Settings, sync state and conflicts are not touched. A running sync keeps writing to the new log.", async () => {
      const { res, body } = await postJSON("/api/log/clear").catch(() => ({ res: { ok: false, status: 0 }, body: {} }));
      if (res.ok) notify("Log cleared", "New lines appear here as they are written.", "success");
      else notify("Could not clear the log", body.error || `HTTP ${res.status}`, "error");
      refresh();
    }, "Clear log");
  });

  // ---- dry run mode ---------------------------------------------------------------------
  async function setDryRun(on) {
    const { res, body } = await postJSON("/api/settings", { values: { DRY_RUN: on ? "true" : "false" } })
      .catch(() => ({ res: { ok: false, status: 0 }, body: {} }));
    if (res.ok) notify(on ? "Dry run mode on" : "Dry run mode off",
      on ? "Syncs only list what they would do." : "Syncs make real changes again.", "success");
    else notify("Could not save", (body.errors && Object.values(body.errors)[0]) || body.error || `HTTP ${res.status}`, "error");
    refresh();
  }
  $("m-dry-toggle").querySelector("button").addEventListener("click", () => {
    const on = Boolean(status && status.dry_run_setting);
    if (on) {
      ask("Turn dry run mode off?", "From the next sync on, photos are really uploaded, downloaded, moved or deleted according to your settings.",
        () => setDryRun(false), "Turn off");
    } else setDryRun(true);
  });

  // ---- run details (the categories of the last run's report) ---------------------------------
  function category(cat) {
    const item = document.createElement("ui-accordion-item");
    item.setAttribute("value", cat.key);
    if (TONE[cat.key]) item.dataset.tone = TONE[cat.key];
    const header = document.createElement("ui-accordion-header");
    const h3 = make("h3");
    const trigger = document.createElement("ui-accordion-trigger");
    const button = make("button");
    button.type = "button";
    button.append(make("span", "m-detail-label", cat.label), make("span", "m-detail-count", fmt(cat.count)));
    trigger.append(button);
    h3.append(trigger);
    header.append(h3);
    const panel = document.createElement("ui-accordion-panel");
    const list = make("ul", "m-detail-items");
    for (const it of cat.items.slice(0, ITEMS_SHOWN)) {
      const li = make("li");
      li.append(make("span", "m-detail-path", it[0]));
      if (it[1]) li.append(make("span", "m-muted small", it[1]));
      list.append(li);
    }
    panel.append(list);
    const hidden = cat.more + Math.max(0, cat.items.length - ITEMS_SHOWN);
    if (hidden > 0) panel.append(make("p", "m-muted small", `…and ${fmt(hidden)} more. The full list (CSV) is on the full dashboard.`));
    item.append(header, panel);
    return item;
  }
  function scanLine(scan) {
    if (!scan || typeof scan.files !== "number") return "";
    const bits = [`${fmt(scan.files)} files in your folder`, `${fmt(scan.eligible)} to back up`];
    if (scan.settling) bits.push(`${fmt(scan.settling)} still being copied in (next run)`);
    return bits.join(" · ");
  }
  function setReport(report) {
    const cats = report && !report.none && Array.isArray(report.categories) ? report.categories.filter((c) => c.count > 0) : [];
    $("m-details").hidden = cats.length === 0;
    $("m-scan").textContent = report && report.scan ? scanLine(report.scan) : "";
    $("m-scan").hidden = !$("m-scan").textContent;
    $("m-details-list").replaceChildren(...cats.map(category));
  }

  // ---- What's new ---------------------------------------------------------------------------
  let changelog = null;
  function renderChangelog(all) {
    const list = $("m-changelog-list");
    const versions = Array.isArray(changelog.versions) ? changelog.versions : [];
    if (!versions.length) { list.replaceChildren(make("p", "m-muted", "No version history in this release.")); return; }
    $("m-changelog-intro").textContent = `You have v${changelog.current} installed. ${versions.length} versions so far, newest first.`;
    const shown = all ? versions : versions.slice(0, VERSIONS_SHOWN);
    list.replaceChildren(...shown.map((v) => versionBlock(v, changelog.current)));
    if (!all && versions.length > VERSIONS_SHOWN) {
      const more = make("button", "m-link", `Show ${versions.length - VERSIONS_SHOWN} older versions`);
      more.type = "button";
      more.addEventListener("click", () => renderChangelog(true));
      list.append(more);
    }
  }
  customElements.whenDefined("ui-dialog").then(() => {
    $("m-changelog-dialog").addEventListener("openchange", async (event) => {
      if (event.detail.value !== true || changelog) return;
      try {
        const res = await fetch("/api/changelog", { credentials: "same-origin", headers: { Accept: "application/json" } });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        changelog = await res.json();
        renderChangelog(false);
      } catch (e) {
        $("m-changelog-list").replaceChildren(make("p", "m-muted", "The version history could not be loaded."));
      }
    });
  });

  // ---- called with every status answer ------------------------------------------------------
  function update(s) {
    status = s;
    const info = s.amazon_login || {};
    const button = $("m-login-button");
    button.textContent = info.active ? "Sign in again" : "Sign in to Amazon";
    if (info.active) button.removeAttribute("data-variant"); else button.dataset.variant = "solid";
    $("m-login-trigger").toggleAttribute("disabled", !s.actions_enabled || !dialogsReady);
    $("m-signout-trigger").hidden = !info.active;
    $("m-signout-trigger").toggleAttribute("disabled", !s.actions_enabled || !dialogsReady);

    const on = Boolean(s.dry_run_setting);
    $("m-dry-text").textContent = on
      ? "Dry run mode is on: every sync only lists what it would do. Nothing is uploaded, downloaded, moved or deleted."
      : "Dry run mode is off: syncs make real changes.";
    $("m-dry-toggle").querySelector("button").textContent = on ? "Turn dry run mode off" : "Turn dry run mode on";
    $("m-dry-toggle").toggleAttribute("disabled", !s.actions_enabled);

    const hasErrors = (s.recent_errors || []).length > 0;
    $("m-clear-errors").hidden = !hasErrors;
    $("m-clear-errors").toggleAttribute("disabled", !s.actions_enabled);
    $("m-clear-log").toggleAttribute("disabled", !s.actions_enabled);
  }

  return { update, setReport };
}
