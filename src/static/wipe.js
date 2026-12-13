// "Delete everything on Amazon" (Settings tab): Preview runs it as a dry run; the real one needs
// the typed phrase (checked again by the server) and moves everything to the Amazon trash.

const $ = (id) => document.getElementById(id);
const PHRASE = "DELETE EVERYTHING";

export function initWipe({ postJSON, notify, refresh }) {
  const fresh = () => Boolean($("wipe-fresh").checked);
  const confirmButton = () => $("wipe-confirm").querySelector("button");

  async function start(dry) {
    const { res, body } = await postJSON("/api/wipe-amazon", {
      dry_run: dry ? "true" : "false", fresh: fresh() ? "true" : "false", confirm: dry ? "" : $("wipe-phrase").value.trim(),
    }).catch(() => ({ res: { status: 0 }, body: {} }));
    if (res.status === 202) {
      // follow it in the status and progress area at the top of the page
      window.scrollTo({ top: 0, behavior: "smooth" });
      notify(dry ? "Previewing" : "Deleting everything on Amazon",
        dry ? "Nothing is changed. When it ends, the Run summary at the top lists everything that would go to the Amazon trash."
          : "Everything goes to the Amazon trash. Follow it at the top of the page.", dry ? "success" : "warning");
    } else if (res.status === 409) notify("Already running", "Wait for the current run to finish.", "warning");
    else notify("Could not start", body.error || `HTTP ${res.status}`, "error");
    refresh();
  }

  $("wipe-preview").querySelector("button").addEventListener("click", () => start(true));
  $("wipe-open").querySelector("button").addEventListener("click", () => {
    $("wipe-phrase").value = "";
    confirmButton().disabled = true;
    $("wipe-fresh-note").textContent = fresh()
      ? "Afterwards the sync starts fresh: the next sync uploads every photo in your folder again. Empty the Amazon "
        + "trash on the website first if Amazon refuses those uploads as duplicates."
      : "Afterwards nothing is uploaded again until you choose to (the sync still remembers your photos).";
    $("wipe-dialog").open = true;
  });
  $("wipe-phrase").addEventListener("input", () => {
    confirmButton().disabled = $("wipe-phrase").value.trim() !== PHRASE;
  });
  customElements.whenDefined("ui-alert-dialog-close").then(() => {
    $("wipe-confirm").addEventListener("action", (event) => {
      if ($("wipe-phrase").value.trim() !== PHRASE) {
        event.preventDefault();
        return;
      }
      event.detail.waitUntil(start(false));
    });
  });
}
