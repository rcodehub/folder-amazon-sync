// Backup and restore panel on the Settings tab.
// Download: GET /api/backup (the browser saves the zip). Restore: the chosen zip is sent as the
// request body to POST /api/restore after a confirmation; the page reloads when it worked.

const $ = (id) => document.getElementById(id);

function fmtDate(iso) {
  const d = new Date(iso || "");
  return Number.isNaN(d.getTime()) ? "an unknown date" : d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

export function initBackup({ csrf, notify }) {
  let chosen = null;
  const signin = () => Boolean($("backup-signin").checked);

  $("backup-download").querySelector("button").addEventListener("click", () => {
    // a plain navigation: the answer is an attachment, so the page stays
    window.location.href = `/api/backup?signin=${signin() ? 1 : 0}`;
    notify("Backup", signin()
      ? "Downloading. The file includes the Amazon sign-in: keep it private."
      : "Downloading. Keep the file somewhere other than this server.", "info");
  });

  $("restore-file").addEventListener("valuechange", (event) => {
    const files = event.detail.value || [];
    chosen = files[0] || null;
    if (!chosen) return;
    $("restore-text").textContent = `Restore “${chosen.name}”? This replaces the sync state, the Amazon library, `
      + "settings, conflict decisions and the look with the ones in the backup.";
    $("restore-dialog").open = true;
  });

  $("restore-file").addEventListener("reject", () => {
    notify("Not a backup file", "Choose a backup file (.zip) made with Download backup.", "warning");
  });

  $("restore-dialog").addEventListener("openchange", (event) => {
    if (event.detail.value === false) $("restore-file").value = [];
  });

  // Failures are reported and the dialog closes (the same file would fail again).
  let busy = false;
  async function restore() {
    if (!chosen || busy) return;
    busy = true;
    try {
      await send(chosen);
    } finally {
      busy = false;
    }
  }

  async function send(file) {
    $("restore-state").textContent = "Restoring…";
    let res;
    let body = {};
    try {
      res = await fetch(`/api/restore?signin=${signin() ? 1 : 0}`, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/zip", "X-CSRF-Token": csrf },
        body: file,
      });
      body = await res.json().catch(() => ({}));
    } catch {
      $("restore-state").textContent = "";
      notify("Restore failed", "The dashboard server did not answer.", "error");
      return;
    }
    if (!res.ok) {
      $("restore-state").textContent = "";
      notify("Restore failed", body.error || `HTTP ${res.status}`, "error");
      return;
    }
    const photos = body.photos == null ? "" : ` ${body.photos.toLocaleString()} photos are known again.`;
    const login = body.signin ? " The Amazon sign-in was restored too."
      : body.signin_in_backup ? " The backup's Amazon sign-in was not used (the switch was off)." : "";
    $("restore-state").textContent = `Restored the backup from ${fmtDate(body.created)}. `
      + `The files before it are in ${body.kept}.`;
    notify("Backup restored", `From ${fmtDate(body.created)}.${photos}${login} This page reloads.`, "success");
    setTimeout(() => window.location.reload(), 2500);
  }

  customElements.whenDefined("ui-alert-dialog-close").then(() => {
    $("restore-confirm").addEventListener("action", (event) => event.detail.waitUntil(restore()));
  });
}
