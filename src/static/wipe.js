// The two danger actions on the Settings tab. Preview runs them as a dry run; the real ones need
// a typed phrase (checked again by the server).
// - Delete everything on Amazon: everything to the Amazon trash (optionally a fresh start and
//   emptying the trash afterwards).
// - Empty the Amazon trash: everything in the trash deleted for good.

const $ = (id) => document.getElementById(id);

function dangerAction({ prefix, phrase, url, fields, messages, beforeOpen, postJSON, notify, refresh }) {
  const confirmButton = () => $(`${prefix}-confirm`).querySelector("button");

  async function start(dry) {
    const { res, body } = await postJSON(url, {
      dry_run: dry ? "true" : "false", confirm: dry ? "" : $(`${prefix}-phrase`).value.trim(), ...fields(),
    }).catch(() => ({ res: { status: 0 }, body: {} }));
    if (res.status === 202) {
      // follow it in the status and progress area at the top of the page
      window.scrollTo({ top: 0, behavior: "smooth" });
      const [title, text, tone] = dry ? messages.preview : messages.run;
      notify(title, text, tone);
    } else if (res.status === 409) notify("Already running", "Wait for the current run to finish.", "warning");
    else notify("Could not start", body.error || `HTTP ${res.status}`, "error");
    refresh();
  }

  $(`${prefix}-preview`).querySelector("button").addEventListener("click", () => start(true));
  $(`${prefix}-open`).querySelector("button").addEventListener("click", () => {
    $(`${prefix}-phrase`).value = "";
    confirmButton().disabled = true;
    if (beforeOpen) beforeOpen();
    $(`${prefix}-dialog`).open = true;
  });
  $(`${prefix}-phrase`).addEventListener("input", () => {
    confirmButton().disabled = $(`${prefix}-phrase`).value.trim() !== phrase;
  });
  customElements.whenDefined("ui-alert-dialog-close").then(() => {
    $(`${prefix}-confirm`).addEventListener("action", (event) => {
      if ($(`${prefix}-phrase`).value.trim() !== phrase) {
        event.preventDefault();
        return;
      }
      event.detail.waitUntil(start(false));
    });
  });
}

export function initWipe({ postJSON, notify, refresh }) {
  const fresh = () => Boolean($("wipe-fresh").checked);
  const purge = () => Boolean($("wipe-purge").checked);
  dangerAction({
    prefix: "wipe", phrase: "DELETE EVERYTHING", url: "/api/wipe-amazon", postJSON, notify, refresh,
    fields: () => ({ fresh: fresh() ? "true" : "false", purge: purge() ? "true" : "false" }),
    messages: {
      preview: ["Previewing", "Nothing is changed. When it ends, the Run summary at the top lists everything that would go to the Amazon trash.", "success"],
      run: ["Deleting everything on Amazon", "Follow it at the top of the page.", "warning"],
    },
    beforeOpen: () => {
      $("wipe-description").textContent = purge()
        ? "Every photo, video, album and folder on the account goes to the Amazon trash, and then the trash is "
          + "emptied: everything is deleted for good. Amazon can't restore it afterwards."
        : "Every photo, video, album and folder on the account goes to the Amazon trash. This can't be undone "
          + "here; only by restoring from the Amazon trash on the website.";
      $("wipe-fresh-note").textContent = fresh()
        ? "Afterwards the sync starts fresh: the next sync uploads every photo in your folder again."
          + (purge() ? "" : " Empty the Amazon trash first if Amazon refuses those uploads as duplicates.")
        : "Afterwards nothing is uploaded again until you choose to (the sync still remembers your photos).";
    },
  });
  dangerAction({
    prefix: "trash", phrase: "EMPTY TRASH", url: "/api/empty-trash", postJSON, notify, refresh,
    fields: () => ({}),
    messages: {
      preview: ["Counting the trash", "Nothing is changed. The Run summary at the top shows what is in the Amazon trash.", "success"],
      run: ["Emptying the Amazon trash", "Everything in it is deleted for good. Follow it at the top of the page.", "warning"],
    },
  });
}
