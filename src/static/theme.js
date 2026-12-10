"use strict";
/*
 * Look & feel for Folder-Amazon-Sync: the same themes and styles as AutoExtract, AutoCompress,
 * AutoDate and unraid-home, mapped onto the UI SDK tokens (--ui-*) plus a few of our own (--app-*).
 * Loaded in <head> (a classic script, no inline code: CSP) so the saved look applies before paint.
 *
 * look  = { theme, style, radius, density, font, shadow, width, mode }  saved on the server (/data/ui.json)
 * mode  = auto | light | dark; each browser can override it (localStorage), the server value is the default.
 * style = classic | console | cockpit | editorial. Classic is the original design; the others (app.css)
 *         bring their own neutrals and layout and only take the ACCENT colour from the theme.
 */
(function () {
  const P = (bg, surface, text, muted, border, accent, extra) => ({ bg, surface, text, muted, border, accent, ...extra });
  const THEMES = [
    { id: "default", name: "Folder-Amazon-Sync",
      light: P("#ffffff", "#ffffff", "#0a0a0a", "#737373", "#e5e5e5", "#171717"),
      dark: P("#0a0a0a", "#0a0a0a", "#fafafa", "#a3a3a3", "#2e2e2e", "#fafafa") },
    { id: "unraid", name: "Unraid orange",
      light: P("#f4f5f7", "#ffffff", "#1b1f24", "#667085", "#dde1e6", "#e8590c"),
      dark: P("#111317", "#1a1d23", "#e6e8eb", "#8b94a3", "#2c313a", "#f76707") },
    { id: "midnight", name: "Midnight",
      light: P("#eef2fb", "#ffffff", "#14213d", "#5c6b8a", "#d5ddf0", "#3b82f6"),
      dark: P("#0b1020", "#141b34", "#e6ebff", "#8a96bd", "#25305a", "#5aa2ff", { bg2: "#131a33" }) },
    { id: "nord", name: "Nord",
      light: P("#eceff4", "#ffffff", "#2e3440", "#5e6b81", "#d8dee9", "#5e81ac"),
      dark: P("#2e3440", "#3b4252", "#eceff4", "#a3adc2", "#4c566a", "#88c0d0") },
    { id: "dracula", name: "Dracula",
      light: P("#f8f8f2", "#ffffff", "#282a36", "#6272a4", "#e1e1d8", "#7c4dff"),
      dark: P("#282a36", "#343746", "#f8f8f2", "#a6aecc", "#44475a", "#bd93f9") },
    { id: "solarized", name: "Solarized",
      light: P("#fdf6e3", "#fffbf0", "#586e75", "#93a1a1", "#eee8d5", "#b58900"),
      dark: P("#002b36", "#073642", "#93a1a1", "#657b83", "#0f4452", "#2aa198") },
    { id: "forest", name: "Forest",
      light: P("#eef3ec", "#ffffff", "#1d2b1f", "#607264", "#d3dfd0", "#2f9e44"),
      dark: P("#0f1a12", "#17241a", "#e3efe4", "#8aa38d", "#264030", "#51cf66", { bg2: "#16261a" }) },
    { id: "rose", name: "Rosé",
      light: P("#fdf1f4", "#ffffff", "#3a1f2b", "#8a6572", "#f3d5de", "#e64980"),
      dark: P("#1b1116", "#26181f", "#f6e7ec", "#b58b99", "#3d2530", "#f06595") },
    { id: "glass", name: "Glass", glass: true,
      light: P("#dfe9f5", "#ffffff", "#1b2230", "#55627a", "#ffffff", "#3b82f6", { bg2: "#f5dfe9" }),
      dark: P("#0d1224", "#1b2038", "#eef1ff", "#a2acd0", "#3a4170", "#7aa2ff", { bg2: "#2a1038" }) },
    { id: "contrast", name: "High contrast", border: 2,
      light: P("#ffffff", "#ffffff", "#000000", "#333333", "#000000", "#0044cc"),
      dark: P("#000000", "#000000", "#ffffff", "#dddddd", "#ffffff", "#ffd400") },
    { id: "terminal", name: "Terminal", font: "mono",
      light: P("#f2f5ee", "#f8faf4", "#1a2a14", "#4b6a3c", "#9fb88f", "#2f7d12"),
      dark: P("#050805", "#0a120a", "#7dff6a", "#3fa032", "#1f4d1a", "#39ff14") },
    { id: "ocean", name: "Ocean",
      light: P("#eaf6f8", "#ffffff", "#0f2a33", "#56737d", "#cfe6ec", "#0c8599"),
      dark: P("#06171d", "#0c232b", "#dff3f7", "#7fa3ad", "#173c47", "#22b8cf", { bg2: "#081f2a" }) },
    { id: "sunset", name: "Sunset",
      light: P("#fff3ea", "#ffffff", "#3b1d12", "#8a6455", "#f5d9c8", "#f76707", { bg2: "#fde8f0" }),
      dark: P("#1a0f14", "#25161c", "#fbe9e1", "#b88e86", "#41262e", "#ff8a4c", { bg2: "#2a1020" }) },
    { id: "lavender", name: "Lavender",
      light: P("#f5f2fd", "#ffffff", "#2a2140", "#6f6589", "#e3dcf6", "#7950f2"),
      dark: P("#14111e", "#1d1829", "#ece7fb", "#a399c0", "#332b47", "#9775fa") },
    { id: "mocha", name: "Mocha",
      light: P("#f6f1ec", "#fffdfb", "#2f241d", "#7d6b5f", "#e6dbd1", "#8b5a3c"),
      dark: P("#1c1714", "#26201c", "#efe5dc", "#a8968a", "#3d332c", "#d0996b") },
    { id: "retro", name: "Retro",
      light: P("#fbf1c7", "#fdf7dc", "#3c3836", "#7c6f64", "#e5d7a6", "#d65d0e"),
      dark: P("#282828", "#32302f", "#ebdbb2", "#a89984", "#504945", "#fabd2f") },
    { id: "slate", name: "Slate",
      light: P("#f1f4f8", "#ffffff", "#1e293b", "#64748b", "#dbe2ea", "#4f46e5"),
      dark: P("#0f172a", "#1e293b", "#e2e8f0", "#94a3b8", "#334155", "#818cf8") },
    { id: "sand", name: "Sand", font: "serif",
      light: P("#f7f3ea", "#fcfaf4", "#2b2620", "#7b7264", "#e7dfcf", "#c2410c"),
      dark: P("#1a1814", "#23201b", "#eee7da", "#a59c8c", "#3a352c", "#fb923c") },
    { id: "aurora", name: "Aurora", glass: true,
      light: P("#e3f6ef", "#ffffff", "#132a24", "#4f6e66", "#ffffff", "#12b886", { bg2: "#ece3fb" }),
      dark: P("#07161a", "#11232a", "#e3fbf3", "#8fb9ad", "#2a4a4f", "#38d9a9", { bg2: "#1d0f33" }) },
    { id: "cherry", name: "Cherry",
      light: P("#fdf2f2", "#ffffff", "#2d1416", "#86595d", "#f3d6d8", "#e03131"),
      dark: P("#170c0d", "#221214", "#f8e4e5", "#b88a8e", "#402226", "#ff6b6b") },
    { id: "amber", name: "Amber night",
      light: P("#fbf7ee", "#ffffff", "#24201a", "#756b5c", "#ebe2cf", "#d97706"),
      dark: P("#0e0d0b", "#181613", "#f3ead9", "#a59a86", "#2f2b24", "#fbbf24") },
  ];
  const FONTS = {
    system: "system-ui, -apple-system, \"Segoe UI\", Roboto, sans-serif",
    rounded: "ui-rounded, \"SF Pro Rounded\", Nunito, \"Segoe UI\", system-ui, sans-serif",
    serif: "Georgia, \"Times New Roman\", serif",
    mono: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
    arial: "Arial, \"Helvetica Neue\", Helvetica, \"Liberation Sans\", sans-serif",
    helvetica: "\"Helvetica Neue\", Helvetica, Arial, \"Liberation Sans\", sans-serif",
    verdana: "Verdana, \"DejaVu Sans\", Geneva, sans-serif",
    tahoma: "Tahoma, Verdana, \"DejaVu Sans\", sans-serif",
    trebuchet: "\"Trebuchet MS\", \"Lucida Grande\", \"Lucida Sans Unicode\", sans-serif",
    segoe: "\"Segoe UI\", \"Segoe UI Variable\", system-ui, sans-serif",
    calibri: "Calibri, Carlito, \"Segoe UI\", sans-serif",
    roboto: "Roboto, \"Noto Sans\", Arial, sans-serif",
    opensans: "\"Open Sans\", \"Noto Sans\", Arial, sans-serif",
    inter: "Inter, \"Inter Variable\", system-ui, sans-serif",
    ubuntu: "Ubuntu, \"Noto Sans\", sans-serif",
    gillsans: "\"Gill Sans\", \"Gill Sans MT\", Calibri, sans-serif",
    georgia: "Georgia, \"Times New Roman\", serif",
    times: "\"Times New Roman\", Times, \"Liberation Serif\", serif",
    palatino: "Palatino, \"Palatino Linotype\", \"Book Antiqua\", serif",
    garamond: "Garamond, \"EB Garamond\", Georgia, serif",
    bookman: "\"Bookman Old Style\", Bookman, Georgia, serif",
    courier: "\"Courier New\", Courier, monospace",
    comic: "\"Comic Sans MS\", \"Comic Neue\", cursive",
  };
  const FONT_NAMES = {system: "System", rounded: "Rounded", serif: "Serif", mono: "Monospace", arial: "Arial", helvetica: "Helvetica", verdana: "Verdana", tahoma: "Tahoma", trebuchet: "Trebuchet MS", segoe: "Segoe UI", calibri: "Calibri", roboto: "Roboto", opensans: "Open Sans", inter: "Inter", ubuntu: "Ubuntu", gillsans: "Gill Sans", georgia: "Georgia", times: "Times New Roman", palatino: "Palatino", garamond: "Garamond", bookman: "Bookman", courier: "Courier New", comic: "Comic Sans MS"};
  const DENSITY = { compact: { pad: "14px", gap: "12px" }, comfortable: { pad: "20px", gap: "16px" },
                    spacious: { pad: "28px", gap: "24px" } };
  const WIDTH = { standard: "72rem", wide: "100rem", full: "100%" };
  const DEFAULTS = { theme: "default", radius: 10, density: "comfortable", font: "", shadow: "soft",
                     width: "standard", mode: "auto", style: "classic" };
  const STYLES = [
    { id: "classic", name: "Classic", desc: "Cards and clean lines" },
    { id: "console", name: "Console", desc: "Hard borders, block type, mono",
      light: { bg: "#f1efe7", surface: "#f1efe7", text: "#111111", muted: "#55524a", border: "#111111" },
      dark: { bg: "#0d0d0c", surface: "#0d0d0c", text: "#e9e6dc", muted: "#9a968a", border: "#e9e6dc" } },
    { id: "cockpit", name: "Cockpit", desc: "Dark panels, gauges and readouts",
      light: { bg: "#e7eaee", surface: "#f7f8fa", text: "#141a22", muted: "#4f5a68", border: "#cfd5dd", panel: "#f7f8fa" },
      dark: { bg: "#0a0e14", surface: "#121821", text: "#e3e9f0", muted: "#8d9aab", border: "#2a3340", panel: "#121821" } },
    { id: "editorial", name: "Editorial", desc: "Newspaper columns, serif headlines",
      light: { bg: "#f8f5ee", surface: "#f8f5ee", text: "#1c1a16", muted: "#6b6559", border: "#d9d2c3" },
      dark: { bg: "#15130f", surface: "#15130f", text: "#ece6d8", muted: "#a39b8b", border: "#3a352c" } },
  ];
  // status colours stay recognisable in every theme
  const STATUS = {
    light: { warn: "#b45309", bad: "#b42318", ok: "#15803d" },
    dark: { warn: "#fbbf24", bad: "#f87171", ok: "#4ade80" },
  };

  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
  };
  // the light/dark choice of the old footer control carries over
  const legacy = store.get("ias-theme");
  if (legacy === "light" || legacy === "dark") store.set("fas-mode", legacy);
  if (legacy) store.set("ias-theme", null);

  const root = document.documentElement;
  const mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  let look = { ...DEFAULTS };
  let applied = [];

  const isMode = (v) => v === "auto" || v === "light" || v === "dark";
  const modePref = () => { const v = store.get("fas-mode"); return isMode(v) ? v : (isMode(look.mode) ? look.mode : "auto"); };
  const effective = () => { const p = modePref(); return p === "auto" ? (mq && mq.matches ? "dark" : "light") : p; };

  function luminance(hex) {
    const m = /^#([0-9a-f]{6})$/i.exec(hex || "");
    if (!m) return 0;
    const [r, g, b] = [0, 2, 4].map((i) => parseInt(m[1].slice(i, i + 2), 16) / 255)
      .map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  }
  function contrast(a, b) { const x = luminance(a), y = luminance(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); }
  // darken (or lighten) the accent until it reads as text (4.5:1) on the given background
  function readable(accent, bg, ink) {
    const rgb = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
    if (!/^#[0-9a-f]{6}$/i.test(accent) || !/^#[0-9a-f]{6}$/i.test(ink)) return ink;
    const A = rgb(accent), I = rgb(ink);
    for (let k = 0; k <= 10; k++) {
      const f = 1 - k / 10;
      const hex = "#" + A.map((v, i) => Math.round(v * f + I[i] * (1 - f)).toString(16).padStart(2, "0")).join("");
      if (contrast(hex, bg) >= 4.5) return hex;
    }
    return ink;
  }

  function apply(next, opts) {
    look = { ...DEFAULTS, ...(next || {}) };
    const t = THEMES.find((x) => x.id === look.theme) || THEMES[0];
    const mode = effective();
    const sty = STYLES.find((x) => x.id === look.style && x.light) || STYLES[0];
    if (!sty.light) look.style = "classic";
    const p = sty.light ? { ...t[mode], ...sty[mode] } : t[mode];
    root.dataset.style = sty.id;
    root.dataset.mode = mode;
    root.dataset.theme = t.id;
    root.style.colorScheme = mode;
    for (const n of applied) root.style.removeProperty(n);
    applied = [];
    const set = (n, v) => { root.style.setProperty(n, v); applied.push(n); };
    const glass = t.glass && !sty.light;
    const st = STATUS[mode];
    const accentText = readable(t[mode].accent, p.surface, p.text);
    // UI SDK tokens (inputs, buttons, dialogs, menus follow these)
    set("--ui-background", p.surface);
    set("--ui-foreground", p.text);
    set("--ui-muted", `color-mix(in srgb, ${p.text} ${mode === "dark" ? 9 : 5}%, ${p.surface})`);
    set("--ui-muted-foreground", p.muted);
    set("--ui-border", p.border);
    set("--ui-input", `color-mix(in srgb, ${p.muted} 70%, ${p.surface})`);
    set("--ui-primary", sty.light ? accentText : p.accent);
    set("--ui-primary-foreground", luminance(sty.light ? accentText : p.accent) > 0.4 ? "#111111" : "#ffffff");
    set("--ui-destructive", st.bad);
    set("--ui-ring", `color-mix(in srgb, ${p.accent} 30%, ${p.surface})`);
    set("--ui-ring-border", p.accent);
    set("--ui-overlay", `color-mix(in srgb, ${p.bg} 70%, transparent)`);
    const r = Math.max(0, Math.min(24, Number(look.radius) || 0));
    set("--ui-radius", r + "px");
    set("--ui-font-sans", FONTS[look.font || t.font || "system"] || FONTS.system);
    // our own
    set("--app-bg", p.bg);
    set("--app-bg-fill", p.bg2 && !sty.light ? `linear-gradient(135deg, ${p.bg}, ${p.bg2})` : p.bg);
    set("--app-panel", p.panel ? p.panel : glass ? `color-mix(in srgb, ${p.surface} ${mode === "dark" ? 55 : 60}%, transparent)` : p.surface);
    set("--app-blur", glass ? "14px" : "0px");
    set("--app-accent", p.accent);
    set("--app-accent-text", accentText);
    set("--app-accent-soft", `color-mix(in srgb, ${p.accent} ${mode === "dark" ? 22 : 14}%, ${p.surface})`);
    set("--app-ok", st.ok);
    set("--app-warn", st.warn);
    set("--app-bad", st.bad);
    set("--app-bw", (sty.light ? 1 : (t.border || 1)) + "px");
    const d = DENSITY[look.density] || DENSITY.comfortable;
    set("--app-pad", d.pad);
    set("--app-gap", d.gap);
    set("--app-shadow", look.shadow === "soft" ? (mode === "dark" ? "0 1px 2px rgb(0 0 0 / .45), 0 2px 8px rgb(0 0 0 / .25)"
      : "0 1px 2px rgb(0 0 0 / .06), 0 2px 8px rgb(0 0 0 / .05)")
      : look.shadow === "strong" ? "0 4px 14px rgb(0 0 0 / .2), 0 1px 3px rgb(0 0 0 / .14)" : "none");
    set("--app-maxw", WIDTH[look.width] || WIDTH.standard);
    if (!opts || opts.cache !== false) store.set("fas-look", JSON.stringify(look));
    window.dispatchEvent(new Event("fas-theme"));
  }

  const mode = {
    pref: modePref,
    effective,
    set(v) { if (isMode(v)) { store.set("fas-mode", v === look.mode ? null : v); apply(look); } },
    toggle() { mode.set(effective() === "dark" ? "light" : "dark"); },
  };
  if (mq && mq.addEventListener) mq.addEventListener("change", () => { if (modePref() === "auto") apply(look); });

  window.Theme = { THEMES, STYLES, FONTS, FONT_NAMES, DENSITY, WIDTH, DEFAULTS, apply, mode, get look() { return { ...look }; } };

  let cached = null;
  try { cached = JSON.parse(store.get("fas-look") || "null"); } catch (e) { /* ignore */ }
  apply(cached && typeof cached === "object" ? cached : DEFAULTS, { cache: false });
  // then the look saved on the server (shared by every browser and the login page)
  if (window.fetch) {
    fetch("/api/ui/look", { credentials: "same-origin" })
      .then((r) => (r.ok ? r.json() : null))
      .then((saved) => { if (saved && typeof saved === "object") apply(saved); })
      .catch(() => { /* offline: keep the cached look */ });
  }
})();
