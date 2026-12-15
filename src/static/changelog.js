// "What's new": the version number in the header opens the version history (the changelog
// that ships with this release). Loaded the first time the window opens.

const $ = (id) => document.getElementById(id);
const SHOWN = 6;  // versions shown before "Show older versions"

// the markdown the changelog uses: **bold**, `code` and [text](https://…), as DOM nodes
function inline(text) {
  const out = [];
  const pattern = /\*\*(.+?)\*\*|`([^`]+)`|\[([^\]]+)\]\((https:\/\/[^)\s]+)\)/g;
  let last = 0;
  for (const m of text.matchAll(pattern)) {
    if (m.index > last) out.push(document.createTextNode(text.slice(last, m.index)));
    let node;
    if (m[1] !== undefined) {
      node = document.createElement("strong");
      node.append(...inline(m[1]));
    } else if (m[2] !== undefined) {
      node = document.createElement("code");
      node.textContent = m[2];
    } else {
      node = document.createElement("a");
      node.href = m[4];
      node.target = "_blank";
      node.rel = "noopener noreferrer";
      node.className = "text-link";
      node.textContent = m[3];
    }
    out.push(node);
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(document.createTextNode(text.slice(last)));
  return out;
}

function fmtDate(iso) {
  const d = new Date(`${iso}T12:00:00`);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

function versionBlock(v, current) {
  const section = document.createElement("section");
  section.className = "changelog-version";
  const h3 = document.createElement("h3");
  h3.append(`v${v.version}`);
  if (v.date) {
    const time = document.createElement("time");
    time.dateTime = v.date;
    time.textContent = fmtDate(v.date);
    h3.append(time);
  }
  if (v.version === current) {
    const badge = document.createElement("span");
    badge.className = "changelog-installed";
    badge.textContent = "Installed";
    h3.append(badge);
  }
  section.append(h3);
  for (const group of v.groups) {
    if (group.title) {
      const h4 = document.createElement("h4");
      h4.textContent = group.title;
      section.append(h4);
    }
    const ul = document.createElement("ul");
    for (const item of group.items) {
      const li = document.createElement("li");
      li.append(...inline(item));
      ul.append(li);
    }
    section.append(ul);
  }
  return section;
}

export function initChangelog() {
  const list = $("changelog-list");
  let loaded = false;

  function render(data, all) {
    const versions = Array.isArray(data.versions) ? data.versions : [];
    if (!versions.length) {
      list.replaceChildren(Object.assign(document.createElement("p"), {
        className: "muted", textContent: "No version history in this release." }));
      return;
    }
    $("changelog-intro").textContent = `You have v${data.current} installed. ${versions.length} versions so far, newest first.`;
    const shown = all ? versions : versions.slice(0, SHOWN);
    list.replaceChildren(...shown.map((v) => versionBlock(v, data.current)));
    if (!all && versions.length > SHOWN) {
      const more = document.createElement("ui-button");
      more.className = "changelog-more";
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = `Show ${versions.length - SHOWN} older versions`;
      button.addEventListener("click", () => {
        render(data, true);
        list.children[SHOWN]?.scrollIntoView({ block: "start", behavior: "smooth" });
      });
      more.append(button);
      list.append(more);
    }
  }

  async function load() {
    if (loaded) return;
    try {
      const res = await fetch("/api/changelog", { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      render(await res.json(), false);
      loaded = true;
    } catch (e) {
      list.replaceChildren(Object.assign(document.createElement("p"), {
        className: "muted", textContent: `Could not load the version history (${e.message}).` }));
    }
  }

  $("app-version").addEventListener("click", load);
}
