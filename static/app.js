// MiniSocial frontend: plain JS, no frameworks, no build step.
"use strict";

const POLL_MS = 30_000;          // how often to check for new posts / notifications
const DM_POLL_MS = 4_000;        // how often an open conversation checks for new messages
const MAX_POST = 2000, MAX_REPLY = 1000, MAX_BIO = 160, MAX_ATTACH = 10, MAX_MESSAGE = 2000;

let me = null;                   // { id, username, bio, avatar, is_admin } or null
let siteConfig = { signup_mode: "invite", first_user: false };
let view = { name: "all" };
let nextBefore = null;           // cursor for "load older posts"
let newestId = 0;                // newest post shown, for the "new posts" banner
let loadToken = 0;               // ignores stale responses when switching views fast

// ======================================================================
// Small helpers
// ======================================================================
const $ = (sel, root = document) => root.querySelector(sel);

function el(tag, cls, ...children) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  node.append(...children.filter((c) => c !== null && c !== undefined));
  return node;
}

// Lucide icons from static/icons.svg, drawn in the current text colour.
const SVG_NS = "http://www.w3.org/2000/svg";
function icon(name) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG_NS, "use");
  use.setAttribute("href", `/static/icons.svg#${name}`);
  svg.append(use);
  return svg;
}

// Sent with every request; the server refuses changes without it, which stops
// other websites from acting as you (they can't add this header).
const SAME_SITE = { "X-Requested-With": "MiniSocial" };

async function api(path, options = {}) {
  const opts = { credentials: "same-origin", ...options, headers: { ...SAME_SITE, ...options.headers } };
  if (opts.json !== undefined) {
    opts.body = JSON.stringify(opts.json);
    opts.headers["Content-Type"] = "application/json";
    delete opts.json;
  }
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

function timeAgo(seconds) {
  const diff = Math.floor(Date.now() / 1000) - seconds;
  if (diff < 60) return "just now";
  if (diff < 3600) return `${Math.floor(diff / 60)}m`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h`;
  if (diff < 604800) return `${Math.floor(diff / 86400)}d`;
  return new Date(seconds * 1000).toLocaleDateString();
}

function fmtSize(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(n < 10240 ? 1 : 0)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
}

const profileLink = (name) => `#/u/${encodeURIComponent(name)}`;

function avatar(name, url, size = 40) {
  const node = el(url ? "img" : "span", "avatar");
  node.style.width = node.style.height = `${size}px`;
  if (url) {
    node.src = url;
    node.alt = "";
  } else {
    let h = 0;
    for (const c of name) h = (h * 31 + c.charCodeAt(0)) >>> 0;
    node.textContent = name[0].toUpperCase();
    node.style.background = `hsl(${h % 360} 55% 45%)`;
    node.style.fontSize = `${Math.round(size * 0.45)}px`;
  }
  return node;
}

function avatarLink(name, url, size) {
  const a = el("a", null, avatar(name, url, size));
  a.href = profileLink(name);
  a.title = "@" + name;
  return a;
}

function fileIcon(item) {
  const name = item.name.toLowerCase();
  if (item.kind === "image") return icon("image");
  if (item.kind === "video") return icon("film");
  if (item.kind === "audio") return icon("music");
  if (/\.(zip|rar|7z|tar|gz|bz2|xz)$/.test(name)) return icon("file-archive");
  if (name.endsWith(".pdf") || (item.mime && item.mime.startsWith("text/plain"))) return icon("file-text");
  return icon("file");
}

// ======================================================================
// Rich text: a small, safe Markdown subset.
// Everything is built with DOM nodes, never innerHTML, so posts can't inject HTML.
// ======================================================================
const INLINE_RE = new RegExp([
  /`([^`\n]+)`/.source,                                        // `code`
  /\*\*(.+?)\*\*/.source,                                      // **bold**
  /~~(.+?)~~/.source,                                          // ~~strike~~
  /(?<![\w*])\*(?![\s*])(.+?)(?<![\s*])\*(?!\w)/.source,       // *italic*
  /(?<!\w)_(?![\s_])(.+?)(?<![\s_])_(?!\w)/.source,            // _italic_
  /\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/.source,             // [text](url)
  /(https?:\/\/[^\s<>]+[^\s<>.,:;!?'")\]])/.source,           // bare URL
  /(?<![\w@])@(\w{1,20})/.source,                              // @mention
  /(?<![\w&#/])#(\w{1,50})/.source,                            // #hashtag
].join("|"), "g");

function linkEl(url, label) {
  const a = el("a", null, label);
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener noreferrer nofollow ugc";
  return a;
}

function inline(text) {
  const frag = document.createDocumentFragment();
  let last = 0;
  for (const m of text.matchAll(INLINE_RE)) {
    if (m.index > last) frag.append(text.slice(last, m.index));
    const [all, code, bold, strike, ital1, ital2, ltext, lurl, url, mention, tag] = m;
    if (code !== undefined) frag.append(el("code", null, code));
    else if (bold !== undefined) frag.append(el("strong", null, inline(bold)));
    else if (strike !== undefined) frag.append(el("s", null, inline(strike)));
    else if (ital1 !== undefined || ital2 !== undefined) frag.append(el("em", null, inline(ital1 ?? ital2)));
    else if (ltext !== undefined) frag.append(linkEl(lurl, ltext));
    else if (url !== undefined) frag.append(linkEl(url, url));
    else if (mention !== undefined) {
      const a = el("a", "mention", "@" + mention);
      a.href = profileLink(mention);
      frag.append(a);
    } else if (tag !== undefined) {
      const a = el("a", "hashtag", "#" + tag);
      a.href = `#/tag/${tag.toLowerCase()}`;
      frag.append(a);
    }
    last = m.index + all.length;
  }
  if (last < text.length) frag.append(text.slice(last));
  return frag;
}

function renderRich(text) {
  const frag = document.createDocumentFragment();
  const lines = text.split("\n");
  let para = [];
  const flush = () => {
    if (!para.length) return;
    const p = el("p");
    para.forEach((line, j) => { if (j) p.append(el("br")); p.append(inline(line)); });
    frag.append(p);
    para = [];
  };
  for (let i = 0; i < lines.length;) {
    const line = lines[i];
    if (line.startsWith("```")) {                       // code block
      flush();
      const code = [];
      for (i++; i < lines.length && !lines[i].startsWith("```"); i++) code.push(lines[i]);
      i++;
      frag.append(el("pre", null, el("code", null, code.join("\n"))));
    } else if (/^>\s?/.test(line)) {                    // quote
      flush();
      const quoted = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) quoted.push(lines[i++].replace(/^>\s?/, ""));
      frag.append(el("blockquote", null, renderRich(quoted.join("\n"))));
    } else if (/^[-*]\s+/.test(line)) {                 // bulleted list
      flush();
      const ul = el("ul");
      while (i < lines.length && /^[-*]\s+/.test(lines[i])) {
        ul.append(el("li", null, inline(lines[i++].replace(/^[-*]\s+/, ""))));
      }
      frag.append(ul);
    } else if (line.trim() === "") {
      flush();
      i++;
    } else {
      para.push(line);
      i++;
    }
  }
  flush();
  return frag;
}

const stripMarkdown = (s) => s.replace(/[*~`>]/g, "").replace(/\s+/g, " ").trim();

// Toolbar actions: wrap or prefix the selected text with Markdown markers.
function applyFormat(ta, fmt) {
  const { selectionStart: s, selectionEnd: e, value: v } = ta;
  const sel = v.slice(s, e);
  let before = v.slice(0, s), after = v.slice(e), insert, selStart, selEnd;
  const wrap = (left, right = left, placeholder = "text") => {
    const t = sel || placeholder;
    insert = left + t + right;
    selStart = s + left.length;
    selEnd = selStart + t.length;
  };
  switch (fmt) {
    case "bold": wrap("**"); break;
    case "italic": wrap("*"); break;
    case "strike": wrap("~~"); break;
    case "code": sel.includes("\n") ? wrap("```\n", "\n```", "code") : wrap("`", "`", "code"); break;
    case "link": {
      const url = prompt("Link address", "https://");
      if (!url) return;
      if (!/^https?:\/\/\S+$/i.test(url)) return alert("Links must start with http:// or https://");
      wrap("[", `](${url})`, "link text");
      break;
    }
    case "quote":
    case "list": {
      const prefix = fmt === "quote" ? "> " : "- ";
      const lineStart = s === 0 ? 0 : v.lastIndexOf("\n", s - 1) + 1;
      let lineEnd = v.indexOf("\n", e);
      if (lineEnd === -1) lineEnd = v.length;
      insert = v.slice(lineStart, lineEnd).split("\n").map((l) => prefix + l).join("\n");
      before = v.slice(0, lineStart);
      after = v.slice(lineEnd);
      selStart = lineStart;
      selEnd = lineStart + insert.length;
      break;
    }
  }
  ta.value = before + insert + after;
  ta.focus();
  ta.setSelectionRange(selStart, selEnd);
  ta.dispatchEvent(new Event("input"));
}

// ======================================================================
// Media viewer (images, video, audio, text previews) with download button
// ======================================================================
const viewerState = { items: [], index: 0 };

function openViewer(items, index) {
  viewerState.items = items;
  viewerState.index = index;
  $("#viewer").hidden = false;
  document.body.style.overflow = "hidden";
  renderViewer();
}

function closeViewer() {
  $("#viewer").hidden = true;
  $("#viewer-stage").replaceChildren();     // stops any playing media
  document.body.style.overflow = "";
}

function renderViewer() {
  const { items, index } = viewerState;
  const it = items[index];
  const stage = $("#viewer-stage");
  stage.replaceChildren();
  $("#viewer-name").textContent = it.name;
  $("#viewer-meta").textContent = fmtSize(it.size) + (items.length > 1 ? ` · ${index + 1} of ${items.length}` : "");
  const dl = $("#viewer-download");
  dl.href = it.download;
  dl.download = it.name;
  $("#viewer-prev").hidden = $("#viewer-next").hidden = items.length < 2;

  if (it.kind === "image") {
    const img = el("img");
    img.src = it.url;
    img.alt = it.name;
    stage.append(img);
  } else if (it.kind === "video") {
    const v = el("video");
    Object.assign(v, { src: it.url, controls: true, autoplay: true, playsInline: true });
    stage.append(v);
  } else if (it.kind === "audio") {
    const a = el("audio");
    Object.assign(a, { src: it.url, controls: true, autoplay: true });
    stage.append(el("div", "audio-box", el("div", "big-icon", icon("music")), a));
  } else if (it.mime && it.mime.startsWith("text/plain")) {
    const pre = el("pre", null, "Loading…");
    stage.append(pre);
    fetch(it.url, { headers: { Range: "bytes=0-204799" } })
      .then((r) => r.text())
      .then((t) => {
        pre.textContent = t + (it.size > 204800 ? "\n\n… preview cut off. Download to see the whole file." : "");
      })
      .catch(() => { pre.textContent = "Couldn't load preview."; });
  } else {
    stage.append(el("div", "nopreview", el("div", "big-icon", fileIcon(it)),
      el("p", null, "No preview for this kind of file."),
      el("p", "muted", "Use the Download button above.")));
  }
}

function stepViewer(delta) {
  const n = viewerState.items.length;
  if (n < 2) return;
  viewerState.index = (viewerState.index + delta + n) % n;
  renderViewer();
}

$("#viewer-close").onclick = closeViewer;
$("#viewer-prev").onclick = () => stepViewer(-1);
$("#viewer-next").onclick = () => stepViewer(1);
$("#viewer").addEventListener("click", (e) => {
  if (e.target.id === "viewer" || e.target.id === "viewer-stage") closeViewer();
});

// ======================================================================
// Attachments section: media thumbnails in a row, other files as download rows
// ======================================================================
function renderAttachments(list, onRemove) {
  const box = el("div", "attachments");
  const media = list.filter((a) => ["image", "video", "audio"].includes(a.kind));
  const files = list.filter((a) => !media.includes(a));
  const removeBtn = (a) => {
    const x = el("button", "remove", icon("x"));
    x.type = "button";
    x.title = "Remove";
    x.onclick = (e) => { e.stopPropagation(); onRemove(a); };
    return x;
  };

  if (media.length) {
    const row = el("div", "media-row");
    media.forEach((a, i) => {
      const t = el("div", `thumb thumb-${a.kind}`);
      t.title = a.name;
      if (a.kind === "image") {
        const img = el("img");
        img.src = a.url;
        img.alt = a.name;
        img.loading = "lazy";
        t.append(img);
      } else if (a.kind === "video") {
        const v = el("video");
        Object.assign(v, { src: a.url + "#t=0.1", preload: "metadata", muted: true, playsInline: true });
        t.append(v, el("span", "play", icon("play")));
      } else {
        t.append(icon("music"), el("span", "fname", a.name));
      }
      t.onclick = () => openViewer(media, i);
      if (onRemove) t.append(removeBtn(a));
      row.append(t);
    });
    box.append(row);
  }

  if (files.length) {
    const fl = el("div", "file-list");
    for (const a of files) {
      const dl = el("a", "button secondary small", icon("download"), "Download");
      dl.href = a.download;
      dl.download = a.name;
      const chip = el("div", "file-chip", el("span", null, fileIcon(a)), el("span", "fname", a.name),
        el("span", "muted", fmtSize(a.size)), dl);
      chip.title = a.name;
      if (onRemove) chip.append(removeBtn(a));
      fl.append(chip);
    }
    box.append(fl);
  }
  return box;
}

// The formatting bar's buttons, plus Ctrl+B / Ctrl+I, and Ctrl+Enter to submit.
function wireFormatting(form, ta) {
  form.querySelectorAll("[data-fmt]").forEach((b) => {
    b.onclick = () => { applyFormat(ta, b.dataset.fmt); ta.dispatchEvent(new Event("input")); };
  });
  ta.addEventListener("keydown", (e) => {
    if (!(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey) return;
    const k = e.key.toLowerCase();
    if (k === "b" || k === "i") {
      e.preventDefault();
      applyFormat(ta, k === "b" ? "bold" : "italic");
      ta.dispatchEvent(new Event("input"));
    }
    if (k === "enter") { e.preventDefault(); form.requestSubmit(); }
  });
}

// ======================================================================
// Composer (posts, replies, editing): toolbar + textarea + attachments
// ======================================================================
function makeComposer({ placeholder = "", maxLen, submitLabel = "Post", value = "",
                        attach = true, rows = 3, cancel = null, onSubmit }) {
  const form = $("#composer-tpl").content.firstElementChild.cloneNode(true);
  const ta = form.elements.body;
  ta.placeholder = placeholder;
  ta.value = value;
  ta.rows = rows;
  $("button[type=submit]", form).textContent = submitLabel;

  const counter = $(".counter", form);
  const updateCount = () => {
    counter.textContent = `${ta.value.length}/${maxLen}`;
    counter.classList.toggle("over", ta.value.length > maxLen);
  };
  ta.addEventListener("input", updateCount);
  updateCount();

  wireFormatting(form, ta);

  let files = [];
  const pending = $(".pending", form);
  const renderPending = () => {
    pending.replaceChildren();
    if (files.length) {
      pending.append(renderAttachments(files, (a) => { files = files.filter((f) => f !== a); renderPending(); }));
    }
  };
  const attachBtn = $(".attach", form);
  if (!attach) attachBtn.remove();
  else attachBtn.onclick = async () => {
    const picked = await pickFromDrive();
    for (const p of picked) if (!files.some((f) => f.id === p.id)) files.push(p);
    if (files.length > MAX_ATTACH) {
      files = files.slice(0, MAX_ATTACH);
      alert(`You can attach up to ${MAX_ATTACH} files.`);
    }
    renderPending();
  };

  if (cancel) {
    const c = $(".cancel", form);
    c.hidden = false;
    c.onclick = cancel;
  }

  const err = $(".error", form);
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    err.textContent = "";
    const btn = $("button[type=submit]", form);
    btn.disabled = true;
    try {
      await onSubmit(ta.value, files.map((f) => f.id));
      ta.value = "";
      files = [];
      renderPending();
      updateCount();
    } catch (ex) {
      err.textContent = ex.message;
    } finally {
      btn.disabled = false;
    }
  });
  form.focusText = () => ta.focus();
  return form;
}

// ======================================================================
// Drive (used by the Drive page and the attachment picker)
// ======================================================================
function uploadFile(file, parent, path, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/drive/upload?${new URLSearchParams({ parent: parent ?? "", path })}`);
    xhr.setRequestHeader("X-Requested-With", SAME_SITE["X-Requested-With"]);
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText); } catch { /* not JSON */ }
      if (xhr.status < 300) resolve(data.item);
      else reject(new Error(data.error || `Upload failed (${xhr.status})`));
    };
    xhr.onerror = () => reject(new Error("Upload failed (connection lost)"));
    xhr.send(file);
  });
}

function createDrive(root, { mode, onNavigate = null, onSelectionChange = null }) {
  root.replaceChildren($("#drive-tpl").content.cloneNode(true));
  const st = { folder: null, path: [], items: [], used: 0, quota: 1, maxFile: 0, selected: new Map() };
  const list = $(".drive-list", root), crumbs = $(".crumbs", root), uploads = $(".uploads", root);

  let loading = Promise.resolve();   // uploads wait for the listing (and limits) to arrive
  function open(folder = null) {
    loading = load(folder);
    return loading;
  }

  async function load(folder) {
    try {
      const d = await api(`/api/drive?folder=${folder ?? ""}`);
      Object.assign(st, { folder: d.folder, path: d.path, items: d.items, used: d.used,
                          quota: d.quota, maxFile: d.max_file });
    } catch (err) {
      if (folder !== null) return load(null);   // folder was deleted: go to the top
      list.replaceChildren(el("p", "error drive-empty", err.message));
      return;
    }
    render();
  }
  const refresh = () => open(st.folder);
  const go = (id) => (onNavigate ? onNavigate(id) : open(id));

  function render() {
    $(".usage-bar span", root).style.width = `${Math.min(100, (st.used / st.quota) * 100)}%`;
    $(".usage-text", root).textContent = `${fmtSize(st.used)} of ${fmtSize(st.quota)} used`;

    const crumb = (label, id) => {
      const b = el("button", "link", label);
      b.type = "button";
      b.onclick = () => go(id);
      return b;
    };
    crumbs.replaceChildren(crumb("My Drive", null));
    for (const p of st.path) crumbs.append(el("span", "sep", "›"), crumb(p.name, p.id));

    list.replaceChildren();
    if (!st.items.length) {
      list.append(el("p", "muted drive-empty", "This folder is empty. Upload files or create something."));
      return;
    }
    const files = st.items.filter((i) => !i.is_folder);
    for (const item of st.items) list.append(renderRow(item, files));
  }

  function renderRow(item, files) {
    const row = el("div", "drive-row");
    if (mode === "pick") {
      const cb = el("input");
      cb.type = "checkbox";
      cb.tabIndex = -1;
      cb.style.pointerEvents = "none";
      cb.style.visibility = item.is_folder ? "hidden" : "";
      cb.checked = st.selected.has(item.id);
      row.classList.toggle("selected", cb.checked);
      row.append(cb);
    }
    const ico = el("span", "ico");
    if (item.is_folder) ico.append(icon("folder"));
    else if (item.kind === "image") {
      const img = el("img");
      img.src = item.url;
      img.alt = "";
      img.loading = "lazy";
      ico.append(img);
    } else ico.append(fileIcon(item));
    row.append(ico, el("span", "name", item.name),
      el("span", "muted size", item.is_folder ? "" : fmtSize(item.size)),
      el("span", "muted date", new Date(item.updated_at * 1000).toLocaleDateString()));
    if (mode === "manage") row.append(rowActions(item));
    row.title = item.name;

    row.onclick = () => {
      if (item.is_folder) return go(item.id);
      if (mode === "pick") {
        if (st.selected.has(item.id)) st.selected.delete(item.id);
        else st.selected.set(item.id, item);
        row.classList.toggle("selected", st.selected.has(item.id));
        $("input", row).checked = st.selected.has(item.id);
        onSelectionChange?.(st.selected);
        return;
      }
      openViewer(files, files.indexOf(item));
    };
    return row;
  }

  function rowActions(item) {
    const box = el("span", "row-actions");
    const action = (label, title, fn) => {
      const b = el("button", null, label);
      b.type = "button";
      b.title = title;
      b.onclick = (e) => { e.stopPropagation(); fn(); };
      box.append(b);
    };
    const dl = el("a", null, icon("download"));
    dl.href = item.download;
    dl.download = item.is_folder ? item.name + ".zip" : item.name;
    dl.title = item.is_folder ? "Download as .zip" : "Download";
    dl.onclick = (e) => e.stopPropagation();
    box.append(dl);
    if (item.editable) action(icon("file-text"), "Edit text", () => openTextEditor({ item, onSaved: refresh }));
    action(icon("pencil"), "Rename", async () => {
      const name = prompt("New name", item.name);
      if (!name || name === item.name) return;
      try {
        await api(`/api/drive/items/${item.id}`, { method: "PATCH", json: { name } });
        refresh();
      } catch (err) { alert(err.message); }
    });
    action(icon("trash-2"), "Delete", async () => {
      const what = item.is_folder ? `the folder "${item.name}" and everything in it` : `"${item.name}"`;
      if (!confirm(`Delete ${what}?\n\nPosts that already use these files keep their copies.`)) return;
      try {
        await api(`/api/drive/items/${item.id}`, { method: "DELETE" });
        refresh();
      } catch (err) { alert(err.message); }
    });
    return box;
  }

  // ---- toolbar ----
  $("[data-act=folder]", root).onclick = async () => {
    const name = prompt("Folder name");
    if (!name) return;
    try {
      await api("/api/drive/folders", { method: "POST", json: { parent: st.folder, name } });
      refresh();
    } catch (err) { alert(err.message); }
  };
  $("[data-act=file]", root).onclick = () => openTextEditor({
    parent: st.folder,
    onSaved: async (item) => {
      await refresh();
      if (mode === "pick") select(item);
    },
  });
  root.querySelectorAll("[data-upload]").forEach((input) => {
    input.addEventListener("change", () => {
      const files = [...input.files];
      input.value = "";
      handleUpload(files, input.dataset.upload === "folder");
    });
  });

  function select(item) {
    st.selected.set(item.id, item);
    onSelectionChange?.(st.selected);
    render();
  }

  async function handleUpload(files, isFolder) {
    if (!files.length) return;
    await loading;
    const target = st.folder;
    const jobs = [];
    if (isFolder) {
      // Make each top-level folder first (renamed if the name is taken), then
      // upload every file with its path inside it; subfolders are created as needed.
      const tops = new Map();
      for (const f of files) {
        const [top, ...rest] = f.webkitRelativePath.split("/");
        if (!tops.has(top)) tops.set(top, []);
        tops.get(top).push({ file: f, path: rest.join("/") });
      }
      for (const [top, entries] of tops) {
        try {
          const { item } = await api("/api/drive/folders", { method: "POST", json: { parent: target, name: top } });
          for (const e of entries) jobs.push({ file: e.file, parent: item.id, label: `${item.name}/${e.path}`, path: e.path });
        } catch (err) { return alert(err.message); }
      }
    } else {
      for (const f of files) jobs.push({ file: f, parent: target, label: f.name, path: f.name });
    }

    let space = st.quota - st.used;
    const uploaded = [];
    for (const job of jobs) {
      const prog = el("progress");
      prog.max = 1;
      prog.value = 0;
      const status = el("span", "muted", fmtSize(job.file.size));
      const line = el("div", "upload-row", el("span", "name", job.label), prog, status);
      uploads.append(line);
      const fail = (msg) => { prog.remove(); status.textContent = msg; status.className = "error"; };
      if (job.file.size > st.maxFile) { fail(`Too large (max ${fmtSize(st.maxFile)})`); continue; }
      if (job.file.size > space) { fail("Not enough Drive space"); continue; }
      try {
        uploaded.push(await uploadFile(job.file, job.parent, job.path, (p) => { prog.value = p; }));
        space -= job.file.size;
        line.remove();
      } catch (err) { fail(err.message); }
    }
    await refresh();
    if (mode === "pick" && !isFolder) uploaded.forEach(select);
    if (uploads.children.length) setTimeout(() => uploads.replaceChildren(), 10000);
  }

  return {
    open,
    refresh,
    get folder() { return st.folder; },
    selected: () => [...st.selected.values()],
    clearSelection: () => { st.selected.clear(); onSelectionChange?.(st.selected); },
  };
}

// ---- the Drive page ----
let driveMain = null;
function driveRouteFor(id) { return id ? `#/drive/${id}` : "#/drive"; }

// ---- the attachment picker ----
let pickerDrive = null;
let pickerResolve = null;

function updatePickerCount(selected) {
  const n = selected.size;
  $("#picker-count").textContent = n ? `${n} file${n === 1 ? "" : "s"} selected` : "Nothing selected";
  $("#picker-done").disabled = n === 0;
  $("#picker-done").textContent = n ? `Attach ${n}` : "Attach";
}

function pickFromDrive() {
  return new Promise((resolve) => {
    if (!pickerDrive) {
      pickerDrive = createDrive($("#picker-drive"), { mode: "pick", onSelectionChange: updatePickerCount });
    }
    pickerDrive.clearSelection();
    pickerResolve = resolve;
    $("#picker").hidden = false;
    pickerDrive.open(pickerDrive.folder);
  });
}

function closePicker(result) {
  $("#picker").hidden = true;
  pickerResolve?.(result);
  pickerResolve = null;
}

$("#picker-done").onclick = () => closePicker(pickerDrive.selected());
$("#picker-close").onclick = () => closePicker([]);
$("#picker").addEventListener("click", (e) => { if (e.target.id === "picker") closePicker([]); });

// ---- text file editor ----
let textCtx = null;

function openTextEditor({ item = null, parent = null, onSaved }) {
  const form = $("#text-form");
  textCtx = { item, parent, onSaved };
  $("#text-title").textContent = item ? `Edit ${item.name}` : "New text file";
  form.elements.name.value = item ? item.name : "";
  form.elements.name.hidden = !!item;
  form.elements.name.required = !item;
  form.elements.content.value = "";
  $("#text-error").textContent = "";
  $("#text-editor").hidden = false;
  if (item) {
    form.elements.content.value = "Loading…";
    fetch(item.url).then((r) => r.text()).then((t) => {
      form.elements.content.value = t;
      form.elements.content.focus();
    });
  } else {
    form.elements.name.focus();
  }
}

const closeTextEditor = () => { $("#text-editor").hidden = true; textCtx = null; };
$("#text-close").onclick = closeTextEditor;
$("#text-editor").addEventListener("click", (e) => { if (e.target.id === "text-editor") closeTextEditor(); });
$("#text-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.target;
  const { item, parent, onSaved } = textCtx;
  const content = form.elements.content.value;
  try {
    const r = item
      ? await api(`/api/drive/items/${item.id}/content`, { method: "PUT", json: { content } })
      : await api("/api/drive/files", { method: "POST", json: { parent, name: form.elements.name.value, content } });
    closeTextEditor();
    onSaved?.(r.item);
  } catch (err) {
    $("#text-error").textContent = err.message;
  }
});

// Escape closes whatever is on top; arrows move through the viewer.
document.addEventListener("keydown", (e) => {
  if (!$("#viewer").hidden) {
    if (e.key === "Escape") closeViewer();
    else if (e.key === "ArrowLeft") stepViewer(-1);
    else if (e.key === "ArrowRight") stepViewer(1);
  } else if (e.key === "Escape") {
    if (!$("#welcome").hidden) { if (!$("#welcome").dataset.first) closeWelcome(); }
    else if (!$("#text-editor").hidden) closeTextEditor();
    else if (!$("#picker").hidden) closePicker([]);
  }
});

// ======================================================================
// Posts and replies
// ======================================================================
async function report(kind, target, what) {
  const reason = prompt(`Report this ${what} to the site admin?\n\nThe admin will see a copy of it. ` +
    "Optionally say what's wrong:", "");
  if (reason === null) return;
  try {
    await api("/api/reports", { method: "POST", json: { kind, target, reason } });
    alert("Thanks. An admin will look at it.");
  } catch (err) { alert(err.message); }
}

function removeAttachmentFrom(owner, redraw) {
  return async (a) => {
    if (!confirm(`Remove "${a.name}"?`)) return;
    try {
      await api(`/api/attachments/${a.id}`, { method: "DELETE" });
      owner.attachments = owner.attachments.filter((x) => x !== a);
      redraw();
    } catch (err) { alert(err.message); }
  };
}

function renderReply(r, onDeleted) {
  const main = el("div", "reply-main");
  const who = el("a", "author", "@" + r.author);
  who.href = profileLink(r.author);
  main.append(el("div", "meta", who, " ", el("span", "muted", timeAgo(r.created_at))));
  if (r.body) main.append(el("div", "rich", renderRich(r.body)));
  const slot = el("div");
  const drawAtt = () => {
    slot.replaceChildren();
    if (r.attachments.length) slot.append(renderAttachments(r.attachments, r.mine ? removeAttachmentFrom(r, drawAtt) : null));
  };
  drawAtt();
  main.append(slot);
  const li = el("li", null, avatarLink(r.author, r.avatar, 30), main);
  const acts = el("div", "actions");
  if (me && !r.mine) {
    const rep = el("button", "link danger", icon("flag"), "Report");
    rep.onclick = () => report("reply", r.id, "reply");
    acts.append(rep);
  }
  if (r.mine || me?.is_admin) {
    const del = el("button", "link danger", "Delete");
    del.onclick = async () => {
      if (!confirm(r.mine ? "Delete this reply?" : `Delete @${r.author}'s reply as admin?`)) return;
      try {
        await api(`/api/replies/${r.id}`, { method: "DELETE" });
        li.remove();
        onDeleted();
      } catch (err) { alert(err.message); }
    };
    acts.append(del);
  }
  if (acts.children.length) main.append(acts);
  return li;
}

function renderPost(post, { openReplies = false } = {}) {
  const node = $("#post-tpl").content.firstElementChild.cloneNode(true);
  $(".avatar-col", node).append(avatarLink(post.author, post.avatar, 42));
  const author = $(".author", node);
  author.textContent = "@" + post.author;
  author.href = profileLink(post.author);
  const time = $(".time", node);
  time.textContent = timeAgo(post.created_at);
  time.title = new Date(post.created_at * 1000).toLocaleString();
  time.href = `#/p/${post.id}`;

  const bodyEl = $(".body", node);
  const editedEl = $(".edited", node);
  const showBody = () => {
    bodyEl.replaceChildren(renderRich(post.body));
    editedEl.hidden = !post.edited_at;
    if (post.edited_at) editedEl.title = "Edited " + new Date(post.edited_at * 1000).toLocaleString();
  };
  showBody();

  // Attachments
  const attSlot = $(".attach-slot", node);
  const drawAtt = () => {
    attSlot.replaceChildren();
    if (post.attachments.length) {
      attSlot.append(renderAttachments(post.attachments, post.mine ? removeAttachmentFrom(post, drawAtt) : null));
    }
  };
  drawAtt();

  // Likes
  const likeBtn = $(".like", node);
  const setLike = (liked, count) => {
    likeBtn.classList.toggle("liked", liked);
    $(".like-count", node).textContent = count;
  };
  setLike(post.liked, post.like_count);
  likeBtn.onclick = async () => {
    if (!me) return alert("Log in to like posts");
    try {
      const r = await api(`/api/posts/${post.id}/like`, { method: "POST" });
      setLike(r.liked, r.like_count);
    } catch (err) { alert(err.message); }
  };

  // Bookmark
  const saveBtn = $(".bookmark", node);
  const setSaved = (saved) => {
    saveBtn.classList.toggle("saved", saved);
    $("span", saveBtn).textContent = saved ? "Saved" : "Save";
    saveBtn.title = saved ? "Remove from bookmarks" : "Bookmark";
  };
  setSaved(post.bookmarked);
  saveBtn.hidden = !me;
  saveBtn.onclick = async () => {
    try {
      const r = await api(`/api/posts/${post.id}/bookmark`, { method: "POST" });
      post.bookmarked = r.bookmarked;
      setSaved(r.bookmarked);
    } catch (err) { alert(err.message); }
  };

  // Edit
  const editSlot = $(".edit-slot", node);
  const editBtn = $(".edit", node);
  editBtn.hidden = !post.mine;
  editBtn.onclick = () => {
    if (editSlot.firstChild) return;
    const close = () => { editSlot.replaceChildren(); bodyEl.hidden = false; };
    const form = makeComposer({
      value: post.body, maxLen: MAX_POST, submitLabel: "Save", attach: false, cancel: close,
      onSubmit: async (body) => {
        const r = await api(`/api/posts/${post.id}`, { method: "PATCH", json: { body } });
        Object.assign(post, { body: r.post.body, edited_at: r.post.edited_at });
        showBody();
        close();
      },
    });
    bodyEl.hidden = true;
    editSlot.append(form);
    form.focusText();
  };

  // Delete
  const reportBtn = $(".report", node);
  reportBtn.hidden = !me || post.mine;
  reportBtn.onclick = () => report("post", post.id, "post");

  const delBtn = $(".delete", node);
  delBtn.hidden = !post.mine && !me?.is_admin;
  delBtn.onclick = async () => {
    if (!confirm(post.mine ? "Delete this post?" : `Delete @${post.author}'s post as admin?`)) return;
    try {
      await api(`/api/posts/${post.id}`, { method: "DELETE" });
      if (view.name === "post") { location.hash = "#/"; return; }
      node.remove();
      if (!$("#feed").children.length) showEmpty();
      bumpStat("#stat-posts", -1);
    } catch (err) { alert(err.message); }
  };

  // Replies
  const repliesBox = $(".replies", node);
  const list = $(".reply-list", node);
  const replyCount = $(".reply-count", node);
  let count = post.reply_count;
  replyCount.textContent = count;
  const bump = (n) => { count += n; replyCount.textContent = count; };

  const toggle = async () => {
    repliesBox.hidden = !repliesBox.hidden;
    if (repliesBox.hidden) return;
    const slot = $(".reply-slot", node);
    if (me && !slot.firstChild) {
      slot.append(makeComposer({
        placeholder: "Write a reply…", maxLen: MAX_REPLY, submitLabel: "Reply", rows: 2,
        onSubmit: async (body, attachments) => {
          const { reply } = await api(`/api/posts/${post.id}/replies`, { method: "POST", json: { body, attachments } });
          list.append(renderReply(reply, () => bump(-1)));
          bump(1);
        },
      }));
    }
    try {
      const { replies } = await api(`/api/posts/${post.id}/replies`);
      list.replaceChildren(...replies.map((r) => renderReply(r, () => bump(-1))));
      count = replies.length;
      replyCount.textContent = count;
    } catch (err) { alert(err.message); }
  };
  $(".toggle-replies", node).onclick = toggle;
  if (openReplies) toggle();

  return node;
}

function bumpStat(sel, n) {
  if (view.name !== "user") return;
  const s = $(sel);
  s.textContent = Math.max(0, Number(s.textContent) + n);
}

// ======================================================================
// Feeds
// ======================================================================
function feedQuery() {
  if (view.name === "user") return `user=${encodeURIComponent(view.user)}`;
  if (view.name === "tag") return `tag=${encodeURIComponent(view.tag)}`;
  if (view.name === "search") return `q=${encodeURIComponent(view.q)}`;
  if (view.name === "following") return "feed=following";
  if (view.name === "bookmarks") return "feed=bookmarks";
  return "";
}

function showEmpty() {
  const empty = $("#empty");
  empty.textContent = {
    following: "Nothing here yet. Follow people to see their posts.",
    user: "No posts yet.",
    tag: "No posts with this hashtag yet.",
    search: view.q ? "No posts match your search." : "Type something to search.",
    bookmarks: "No bookmarks yet. Press Save on a post to keep it here.",
  }[view.name] || "No posts yet. Be the first!";
  empty.hidden = false;
}

async function loadFeed(append = false) {
  const token = ++loadToken;
  const feed = $("#feed");
  if (view.name === "post") {
    try {
      const { post } = await api(`/api/posts/${view.id}`);
      if (token !== loadToken) return;
      feed.replaceChildren(renderPost(post, { openReplies: true }));
      $("#empty").hidden = true;
    } catch (err) {
      if (token !== loadToken) return;
      feed.replaceChildren();
      $("#empty").textContent = err.message;
      $("#empty").hidden = false;
    }
    $("#more").hidden = true;
    $("#new-banner").hidden = true;
    return;
  }
  if (view.name === "search" && !view.q) {
    feed.replaceChildren();
    $("#more").hidden = $("#new-banner").hidden = true;
    showEmpty();
    return;
  }
  const params = new URLSearchParams(feedQuery());
  if (append && nextBefore) params.set("before", nextBefore);
  try {
    const { posts, next_before } = await api(`/api/posts?${params}`);
    if (token !== loadToken) return;   // user switched view meanwhile
    if (!append) {
      feed.replaceChildren();
      newestId = posts.length ? posts[0].id : 0;
      $("#new-banner").hidden = true;
    }
    feed.append(...posts.map((p) => renderPost(p)));   // server sends newest -> oldest
    nextBefore = next_before;
    $("#more").hidden = !next_before;
    if (feed.children.length) $("#empty").hidden = true; else showEmpty();
  } catch (err) {
    if (token !== loadToken) return;
    feed.replaceChildren();
    $("#more").hidden = true;
    $("#empty").textContent = err.message;
    $("#empty").hidden = false;
  }
}

$("#more").onclick = () => loadFeed(true);
$("#refresh").onclick = () => loadFeed();

const mainComposer = makeComposer({
  placeholder: "What's happening? Use @name to mention and #tags", maxLen: MAX_POST,
  onSubmit: async (body, attachments) => {
    const { post } = await api("/api/posts", { method: "POST", json: { body, attachments } });
    $("#feed").prepend(renderPost(post));      // newest goes on top
    newestId = Math.max(newestId, post.id);
    $("#empty").hidden = true;
    bumpStat("#stat-posts", 1);
  },
});
$("#composer").append(mainComposer);

// ---- "new posts" banner & notification badge (polling) ----
async function checkForNew() {
  if (document.hidden || $("#feed-view").hidden || ["post", "bookmarks"].includes(view.name)) return;
  if (view.name === "search" && !view.q) return;
  const params = new URLSearchParams(feedQuery());
  params.set("after", newestId);
  const token = loadToken;
  try {
    const { count } = await api(`/api/posts/new-count?${params}`);
    if (token !== loadToken) return;
    const banner = $("#new-banner");
    banner.hidden = count === 0;
    banner.replaceChildren(icon("arrow-up"), `Show ${count} new post${count === 1 ? "" : "s"}`);
  } catch { /* offline or server restarting: try again next time */ }
}

function setBadge(n, id = "#notif-badge") {
  const b = $(id);
  if (!b) return;
  b.hidden = n === 0;
  b.textContent = n > 99 ? "99+" : n;
}

async function checkNotifications() {
  if (!me || document.hidden) return;
  try {
    const { count, messages, reports } = await api("/api/notifications/unread");
    setBadge(count);
    setBadge(messages, "#dm-badge");
    setBadge(reports || 0, "#admin-badge");
    const rc = $("#admin-report-count");
    if (rc) rc.textContent = reports ? String(reports) : "";
    if (view.name === "inbox" && messages !== lastInboxUnread) loadInbox(false);
    lastInboxUnread = messages;
  } catch { /* try again later */ }
}

$("#new-banner").onclick = () => { window.scrollTo(0, 0); loadFeed(); };
setInterval(() => { checkForNew(); checkNotifications(); }, POLL_MS);
document.addEventListener("visibilitychange", () => { checkForNew(); checkNotifications(); });

// ======================================================================
// Profile, notifications, settings
// ======================================================================
async function loadProfile(username) {
  try {
    const { user } = await api(`/api/users/${encodeURIComponent(username)}`);
    $("#profile-avatar").replaceChildren(avatar(user.username, user.avatar, 64));
    $("#profile-name").textContent = "@" + user.username;
    $("#profile-joined").textContent = "Joined " + new Date(user.joined * 1000)
      .toLocaleDateString(undefined, { year: "numeric", month: "long", day: "numeric" });
    $("#profile-bio").replaceChildren(inline(user.bio));
    $("#stat-posts").textContent = user.post_count;
    $("#stat-followers").textContent = user.follower_count;
    $("#stat-following").textContent = user.following_count;

    const blocked = user.blocked_by_me || user.blocks_me || user.suspended;
    const notice = $("#profile-notice");
    notice.textContent = user.suspended ? `@${user.username}'s account has been suspended by an admin.`
      : user.blocked_by_me
      ? `You blocked @${user.username}. Neither of you can see the other's posts or send messages.`
      : user.blocks_me ? `@${user.username} has blocked you.`
      : user.muted_by_me ? `You muted @${user.username}. Their posts stay out of your feeds, and their notifications and messages are silent. They aren't told.`
      : "";
    notice.hidden = !notice.textContent || (!me && !user.suspended);
    $("#profile-name").append(...(user.is_admin ? [el("span", "pill admin", "admin")] : []));
    $("#report-user-btn").onclick = () => report("user", user.username, "account");
    $("#profile-actions").hidden = !me || user.is_me;
    const muteBtn = $("#mute-btn"), blockBtn = $("#block-btn");
    muteBtn.replaceChildren(icon(user.muted_by_me ? "volume-2" : "volume-x"), user.muted_by_me ? "Unmute" : "Mute");
    blockBtn.replaceChildren(icon("ban"), user.blocked_by_me ? "Unblock" : "Block");
    muteBtn.onclick = () => toggleRelation(user.username, "mute");
    blockBtn.onclick = () => {
      if (!user.blocked_by_me && !confirm(`Block @${user.username}? You'll unfollow each other, and neither of you will see the other's posts or be able to message.`)) return;
      toggleRelation(user.username, "block");
    };

    const msgBtn = $("#message-btn");
    msgBtn.hidden = !me || user.is_me || blocked;
    msgBtn.href = `#/messages/${encodeURIComponent(user.username)}`;

    const btn = $("#follow-btn");
    btn.hidden = !me || user.is_me || blocked;
    const setFollow = (on) => {
      btn.textContent = on ? "Following" : "Follow";
      btn.classList.toggle("following", on);
    };
    setFollow(user.followed_by_me);
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        const r = await api(`/api/users/${encodeURIComponent(user.username)}/follow`, { method: "POST" });
        setFollow(r.followed_by_me);
        $("#stat-followers").textContent = r.follower_count;
      } catch (err) { alert(err.message); }
      btn.disabled = false;
    };
  } catch {
    $("#profile-avatar").replaceChildren();
    $("#profile-name").textContent = "User not found";
    $("#profile-joined").textContent = "";
    $("#profile-bio").replaceChildren();
    $("#follow-btn").hidden = true;
    $("#message-btn").hidden = true;
    $("#profile-actions").hidden = $("#profile-notice").hidden = true;
  }
}

async function toggleRelation(username, kind) {
  try {
    await api(`/api/users/${encodeURIComponent(username)}/${kind}`, { method: "POST" });
  } catch (err) { return alert(err.message); }
  if (view.name === "user") { loadProfile(view.user); loadFeed(); }
  if (view.name === "settings") loadRelations();
  checkNotifications();
}

async function loadRelations() {
  const box = $("#relations");
  box.replaceChildren(el("p", "muted", "Loading…"));
  try {
    const { blocked, muted } = await api("/api/me/relations");
    box.replaceChildren();
    const row = (u, label, kind) => {
      const name = el("a", null, "@" + u.username);
      name.href = profileLink(u.username);
      const undo = el("button", "secondary small", kind === "block" ? "Unblock" : "Unmute");
      undo.onclick = () => toggleRelation(u.username, kind);
      return el("div", "relation", avatar(u.username, u.avatar, 32),
        el("div", "grow", name, " ", el("span", "muted", label)), undo);
    };
    blocked.forEach((u) => box.append(row(u, "blocked", "block")));
    muted.forEach((u) => box.append(row(u, "muted", "mute")));
    if (!blocked.length && !muted.length) box.append(el("p", "muted", "You haven't blocked or muted anyone."));
  } catch (err) { box.replaceChildren(el("p", "error", err.message)); }
}

const VERBS = {
  like: "liked your post",
  reply: "replied to your post",
  mention: "mentioned you",
  follow: "started following you",
};

async function loadNotifications() {
  const box = $("#notif-list");
  box.replaceChildren(el("p", "muted center", "Loading…"));
  try {
    const { notifications } = await api("/api/notifications");
    box.replaceChildren();
    if (!notifications.length) box.append(el("p", "muted center", "No notifications yet."));
    for (const n of notifications) {
      const line = el("div", null, el("strong", null, "@" + n.actor), ` ${VERBS[n.type] || n.type} `,
        el("span", "muted", timeAgo(n.created_at)));
      const main = el("div", "grow", line);
      if (n.snippet) main.append(el("div", "snippet", stripMarkdown(n.snippet)));
      const card = el("div", "card notif" + (n.read ? "" : " unread"), avatar(n.actor, n.avatar, 36), main);
      card.onclick = () => {
        location.hash = n.type === "follow" || !n.post_id ? profileLink(n.actor) : `#/p/${n.post_id}`;
      };
      box.append(card);
    }
    if (notifications.some((n) => !n.read)) {
      await api("/api/notifications/read", { method: "POST" });
      setBadge(0);
    }
  } catch (err) {
    box.replaceChildren(el("p", "error", err.message));
  }
}

function setMsg(id, text, ok) {
  const m = typeof id === "string" ? $(id) : id;
  m.textContent = text;
  m.className = "msg " + (ok ? "ok" : "bad");
}

function loadSettings() {
  $("#settings-avatar").replaceChildren(avatar(me.username, me.avatar, 64));
  $("#avatar-remove").hidden = !me.avatar;
  $("#avatar-error").textContent = "";
  $("#bio-input").value = me.bio;
  $("#bio-counter").textContent = `${me.bio.length}/${MAX_BIO}`;
  for (const id of ["#bio-msg", "#password-msg", "#delete-msg"]) $(id).textContent = "";
  loadRelations();
}

$("#avatar-input").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  e.target.value = "";
  if (!file) return;
  $("#avatar-error").textContent = "";
  if (file.size > 5 * 1024 * 1024) return ($("#avatar-error").textContent = "Pictures can be at most 5 MB");
  try {
    const r = await api("/api/me/avatar", { method: "POST", body: file });
    me.avatar = r.avatar;
    loadSettings();
    renderUserbar();
  } catch (err) { $("#avatar-error").textContent = err.message; }
});

$("#avatar-remove").onclick = async () => {
  try {
    await api("/api/me/avatar", { method: "DELETE" });
    me.avatar = null;
    loadSettings();
    renderUserbar();
  } catch (err) { $("#avatar-error").textContent = err.message; }
};

$("#bio-input").addEventListener("input", (e) => {
  $("#bio-counter").textContent = `${e.target.value.length}/${MAX_BIO}`;
});

$("#bio-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const r = await api("/api/me", { method: "PATCH", json: { bio: $("#bio-input").value } });
    me.bio = r.user.bio;
    setMsg("#bio-msg", "Saved", true);
  } catch (err) { setMsg("#bio-msg", err.message, false); }
});

$("#password-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target.elements;
  if (f.new.value !== f.confirm.value) return setMsg("#password-msg", "The new passwords don't match", false);
  try {
    await api("/api/me/password", { method: "POST", json: { current: f.current.value, new: f.new.value } });
    e.target.reset();
    setMsg("#password-msg", "Password changed. Other devices were logged out.", true);
  } catch (err) { setMsg("#password-msg", err.message, false); }
});

$("#delete-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!confirm("Really delete your account and everything in it? This can't be undone.")) return;
  try {
    await api("/api/me/delete", { method: "POST", json: { password: e.target.elements.password.value } });
    e.target.reset();
    me = null;
    renderUserbar();
    location.hash = "#/";
    showView();
    alert("Your account has been deleted.");
  } catch (err) { setMsg("#delete-msg", err.message, false); }
});

// ======================================================================
// Direct messages
// ======================================================================
let lastInboxUnread = -1;
const dm = { user: null, messages: [], hasMore: false, seenUpto: 0, since: 0, busy: false,
             canSend: false, editing: null, editor: null };

async function loadInbox(showLoading = true) {
  const box = $("#inbox-list");
  if (showLoading) box.replaceChildren(el("p", "muted center", "Loading…"));
  try {
    const { conversations } = await api("/api/messages");
    if (view.name !== "inbox") return;
    box.replaceChildren();
    if (!conversations.length) {
      box.append(el("p", "muted center", "No conversations yet. Start one above, or press Message on someone's profile."));
    }
    for (const c of conversations) {
      const text = stripMarkdown(c.last.body);
      const snippet = el("div", "snippet", c.last.mine ? "You: " : "", c.last.deleted ? el("i", null, "Message deleted") : text ||
        (c.last.files ? el("span", null, icon("paperclip"), c.last.files === 1 ? " Attachment" : ` ${c.last.files} attachments`) : ""));
      const top = el("div", "top", el("strong", null, "@" + c.username),
        el("span", "muted", timeAgo(c.last.created_at)),
        c.blocked ? el("span", "flag", icon("ban"), " Blocked") : c.muted ? el("span", "flag", icon("volume-x"), " Muted") : null);
      const a = el("a", "card convo" + (c.unread ? " unread" : ""), avatar(c.username, c.avatar, 44),
        el("div", "grow", top, snippet),
        c.unread ? el("span", "count", c.unread > 99 ? "99+" : String(c.unread)) : null);
      a.href = `#/messages/${encodeURIComponent(c.username)}`;
      box.append(a);
    }
  } catch (err) {
    box.replaceChildren(el("p", "error", err.message));
  }
}

$("#new-dm-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = $("#new-dm-input").value.trim().replace(/^@/, "");
  const err = $("#new-dm-error");
  err.textContent = "";
  if (!/^\w{1,20}$/.test(name)) return (err.textContent = "Usernames are letters, numbers and _");
  if (name.toLowerCase() === me.username.toLowerCase()) return (err.textContent = "You can't message yourself");
  try {
    const { user } = await api(`/api/users/${encodeURIComponent(name)}`);
    $("#new-dm-input").value = "";
    location.hash = `#/messages/${encodeURIComponent(user.username)}`;
  } catch { err.textContent = `There's no one called @${name}`; }
});

const dayLabel = (t) => new Date(t * 1000).toLocaleDateString(undefined,
  { weekday: "short", month: "short", day: "numeric", year: "numeric" });
const clock = (t) => new Date(t * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });

// Redraws the whole conversation; mode "bottom" scrolls to the newest message,
// "keep" keeps the view still (used when older messages are added on top).
function drawThread(mode) {
  const scroller = $("#thread-scroll");
  const fromBottom = scroller.scrollHeight - scroller.scrollTop;
  const nearBottom = fromBottom - scroller.clientHeight < 80;
  const list = $("#thread-list");
  // Redrawing detaches the edit box; remember the cursor so typing isn't interrupted.
  const editing = dm.editor && dm.editor.contains(document.activeElement) ? document.activeElement : null;
  const caret = editing && [editing.selectionStart, editing.selectionEnd];
  list.replaceChildren();
  let day = "";
  const lastMine = dm.messages.findLast((m) => m.mine && !m.deleted);
  for (const m of dm.messages) {
    const d = dayLabel(m.created_at);
    if (d !== day) { list.append(el("div", "dm-day", d)); day = d; }
    const row = el("div", "dm" + (m.mine ? " mine" : ""));
    list.append(row);
    if (m.deleted) {
      row.append(el("div", "bubble deleted", icon("ban"), "Message deleted"), el("div", "when", clock(m.created_at)));
      continue;
    }
    let when = clock(m.created_at);
    if (m === lastMine && m.id <= dm.seenUpto) when += " · Seen";
    const whenEl = el("div", "when", when);
    if (m.edited_at) {
      const ed = el("span", "edited", " · Edited");
      ed.title = "Edited " + new Date(m.edited_at * 1000).toLocaleString();
      whenEl.append(ed);
    }
    const action = (label, title, onclick) => {
      const b = el("button", "link act", label);
      b.title = title;
      b.onclick = onclick;
      whenEl.append(el("span", "act", " · "), b);
    };
    if (m.mine && dm.editing !== m.id) {
      if (dm.canSend) action("Edit", "Edit this message", () => editMessage(m));
      action("Delete", "Delete this message for both of you", () => deleteMessage(m));
    } else if (!m.mine) {
      action("Report", "Report this message to the site admin", () => report("message", m.id, "message"));
    }
    if (dm.editing === m.id) row.append(dm.editor);
    else if (m.body) {
      const bubble = el("div", "bubble rich", renderRich(m.body));
      bubble.title = new Date(m.created_at * 1000).toLocaleString();
      row.append(bubble);
    }
    if (m.attachments?.length) row.append(el("div", "dm-files", renderAttachments(m.attachments, null)));
    row.append(whenEl);
  }
  if (editing && editing.isConnected) {
    editing.focus({ preventScroll: true });
    editing.setSelectionRange(...caret);
  }
  $("#thread-empty").hidden = dm.messages.length > 0;
  $("#thread-more").hidden = !dm.hasMore;
  if (mode === "bottom" || (mode !== "keep" && nearBottom)) scroller.scrollTop = scroller.scrollHeight;
  else if (mode === "keep") scroller.scrollTop = scroller.scrollHeight - fromBottom;
}

// Edits happen in place: the bubble becomes a small composer until saved or cancelled.
function editMessage(m) {
  dm.editing = m.id;
  dm.editor = makeComposer({
    value: m.body, maxLen: MAX_MESSAGE, submitLabel: "Save", attach: false, rows: 2,
    cancel: stopEditing,
    onSubmit: async (body) => {
      const r = await api(`/api/message/${m.id}`, { method: "PATCH", json: { body: body.trim() } });
      Object.assign(m, r.message);
      stopEditing();
    },
  });
  dm.editor.classList.add("dm-edit");
  dm.editor.addEventListener("keydown", (e) => {
    if (e.key === "Escape") stopEditing();
    // Enter saves, like Enter sends in the message box; Shift+Enter is a new line
    if (e.key === "Enter" && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.isComposing) {
      e.preventDefault();
      dm.editor.requestSubmit();
    }
  });
  drawThread();
  dm.editor.focusText();
}

function stopEditing() {
  if (dm.editing === null) return;
  dm.editing = dm.editor = null;
  drawThread();
  dmText.focus();
}

async function deleteMessage(m) {
  if (!confirm("Delete this message for both of you?\n\nAny files in it are removed too.")) return;
  try {
    const r = await api(`/api/message/${m.id}`, { method: "DELETE" });
    Object.assign(m, r.message);
    if (dm.editing === m.id) stopEditing();
    drawThread();
  } catch (err) { alert(err.message); }
}

async function openThread(username) {
  Object.assign(dm, { user: null, messages: [], hasMore: false, seenUpto: 0, since: 0,
                      canSend: false, editing: null, editor: null });
  const who = $("#thread-who");
  who.replaceChildren(el("span", "muted", "Loading…"));
  $("#thread-list").replaceChildren();
  $("#thread-empty").hidden = $("#thread-more").hidden = true;
  $("#dm-error").textContent = "";
  $("#dm-notice").hidden = $("#thread-muted").hidden = true;
  dmFiles = [];
  drawDmPending();
  const form = $("#dm-form");
  form.hidden = true;
  try {
    const r = await api(`/api/messages/${encodeURIComponent(username)}`);
    if (view.name !== "thread" || view.user !== username) return;
    Object.assign(dm, { user: r.user, messages: r.messages, hasMore: r.has_more, seenUpto: r.seen_upto, since: r.now });
    who.replaceChildren(avatar(r.user.username, r.user.avatar, 32), "@" + r.user.username);
    who.href = profileLink(r.user.username);
    const u = r.user, canSend = !u.is_me && !u.blocked_by_me && !u.blocks_me;
    dm.canSend = canSend;
    form.hidden = !canSend;
    $("#thread-muted").hidden = !u.muted_by_me;
    const notice = u.is_me ? "You can't message yourself."
      : u.blocked_by_me ? `You blocked @${u.username}, so neither of you can send messages. Unblock them from their profile to chat again.`
      : u.blocks_me ? "You can't reply to this conversation." : "";
    $("#dm-notice").textContent = notice;
    $("#dm-notice").hidden = !notice;
    drawThread("bottom");
    if (canSend) form.elements.body.focus();
    checkNotifications();   // the badge drops now that these are read
  } catch (err) {
    who.replaceChildren(el("span", "error", err.message));
  }
}

$("#thread-more").onclick = async () => {
  if (!dm.user || !dm.messages.length) return;
  try {
    const r = await api(`/api/messages/${encodeURIComponent(dm.user.username)}?before=${dm.messages[0].id}`);
    dm.messages = [...r.messages, ...dm.messages];
    dm.hasMore = r.has_more;
    drawThread("keep");
  } catch (err) { alert(err.message); }
};

// Files picked for the next message. They're copied into the message, so they stay
// private to the two of you even if you later delete them from your Drive.
let dmFiles = [];
function drawDmPending() {
  const box = $("#dm-pending");
  box.replaceChildren();
  if (dmFiles.length) {
    box.append(renderAttachments(dmFiles, (a) => { dmFiles = dmFiles.filter((f) => f !== a); drawDmPending(); }));
  }
}
$("#dm-attach").onclick = async () => {
  const picked = await pickFromDrive();
  for (const p of picked) if (!dmFiles.some((f) => f.id === p.id)) dmFiles.push(p);
  if (dmFiles.length > MAX_ATTACH) {
    dmFiles = dmFiles.slice(0, MAX_ATTACH);
    alert(`You can attach up to ${MAX_ATTACH} files.`);
  }
  drawDmPending();
  dmText.focus();
};

async function pollThread() {
  if (view.name !== "thread" || !dm.user || dm.user.is_me || document.hidden || dm.busy) return;
  const name = dm.user.username;
  const after = dm.messages.length ? dm.messages[dm.messages.length - 1].id : 0;
  dm.busy = true;
  try {
    const r = await api(`/api/messages/${encodeURIComponent(name)}` +
                        (after ? `?after=${after}&since=${dm.since}` : ""));
    if (view.name !== "thread" || dm.user?.username !== name) return;
    dm.since = r.now;
    const byId = new Map(dm.messages.map((m) => [m.id, m]));
    const fresh = r.messages.filter((m) => !byId.has(m.id));
    let changed = false;
    for (const c of r.changed || []) {
      const m = byId.get(c.id);
      if (!m || (m.edited_at === c.edited_at && m.deleted === c.deleted)) continue;
      Object.assign(m, c);
      changed = true;
      if (c.deleted && dm.editing === c.id) dm.editing = dm.editor = null;
    }
    if (fresh.length || changed || r.seen_upto !== dm.seenUpto) {
      dm.messages.push(...fresh);
      dm.seenUpto = r.seen_upto;
      drawThread();
    }
    if (fresh.some((m) => !m.mine)) checkNotifications();
  } catch { /* try again next time */ }
  finally { dm.busy = false; }
}
setInterval(pollThread, DM_POLL_MS);

const dmText = $("#dm-form").elements.body;
wireFormatting($("#dm-form"), dmText);
const fitDmText = () => { dmText.style.height = "auto"; dmText.style.height = dmText.scrollHeight + 2 + "px"; };
dmText.addEventListener("input", fitDmText);
dmText.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    $("#dm-form").requestSubmit();
  }
});

$("#dm-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = dmText.value.trim();
  const err = $("#dm-error");
  err.textContent = "";
  if ((!body && !dmFiles.length) || !dm.user) return;
  if (body.length > MAX_MESSAGE) return (err.textContent = `Messages are limited to ${MAX_MESSAGE} characters`);
  const button = $("#dm-form button[type=submit]");
  button.disabled = true;
  try {
    const { message } = await api(`/api/messages/${encodeURIComponent(dm.user.username)}`,
      { method: "POST", json: { body, attachments: dmFiles.map((f) => f.id) } });
    if (!dm.messages.some((m) => m.id === message.id)) dm.messages.push(message);
    dmFiles = [];
    drawDmPending();
    dmText.value = "";
    fitDmText();
    drawThread("bottom");
  } catch (ex) { err.textContent = ex.message; }
  button.disabled = false;
  dmText.focus();
});

// ======================================================================
// Admin: reports, users, invites, site settings and backups
// ======================================================================
const adminState = { reportStatus: "open", userQuery: "" };
const when = (t) => new Date(t * 1000).toLocaleString(undefined,
  { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
const userLink = (name) => {
  if (!name) return el("span", "muted", "(deleted account)");
  const a = el("a", null, "@" + name);
  a.href = profileLink(name);
  return a;
};
const btn = (label, cls, onclick) => {
  const b = el("button", cls, ...[].concat(label));   // label: text, an icon, or a list of both
  b.type = "button";
  b.onclick = async () => {
    b.disabled = true;
    try { await onclick(); } catch (err) { alert(err.message); }
    b.disabled = false;
  };
  return b;
};

function loadAdmin(tab) {
  document.querySelectorAll("#admin-tabs a").forEach((a) => a.classList.toggle("active", a.dataset.tab === tab));
  const body = $("#admin-body");
  if (!me.is_admin) return body.replaceChildren(el("p", "error", "Only admins can see this page."));
  body.replaceChildren(el("p", "muted center", "Loading…"));
  ({ reports: adminReports, users: adminUsers, invites: adminInvites, site: adminSite })[tab](body)
    .catch((err) => body.replaceChildren(el("p", "error", err.message)));
}

async function adminReports(body) {
  const status = adminState.reportStatus;
  const { reports } = await api(`/api/admin/reports?status=${status}`);
  const tabs = el("div", "subtabs");
  for (const [key, label] of [["open", "Open"], ["resolved", "Resolved"]]) {
    tabs.append(btn(label, "secondary small" + (key === status ? " active" : ""), () => {
      adminState.reportStatus = key;
      return adminReports(body);
    }));
  }
  body.replaceChildren(tabs);
  if (!reports.length) body.append(el("p", "muted center", status === "open" ? "No open reports." : "Nothing resolved yet."));
  const what = { post: "Post", reply: "Reply", message: "Direct message", user: "Account" };
  for (const r of reports) {
    const head = el("div", "head", el("strong", null, what[r.kind]), " by ", userLink(r.target_user),
      r.target_suspended ? el("span", "pill bad", "suspended") : null,
      el("span", "muted", ` · reported by `), userLink(r.reporter), el("span", "muted", ` · ${when(r.created_at)}`));
    const card = el("div", "card report-card", head);
    if (r.reason) card.append(el("p", "reason", "“" + r.reason + "”"));
    card.append(el("div", "snapshot", r.snapshot));
    if (!r.exists) card.append(el("p", "muted", r.kind === "user" ? "This account no longer exists." : "This has already been deleted."));
    if (r.kind === "post" && r.exists) {
      const open = el("a", "muted", "Open post");
      open.href = `#/p/${r.target_id}`;
      card.append(open);
    }
    if (status === "open") {
      const act = (action) => async () => {
        if (action !== "dismiss" && !confirm(`${action === "delete" ? "Delete this" : action === "suspend" ? "Suspend @" + r.target_user : "Delete this and suspend @" + r.target_user}?`)) return;
        await api(`/api/admin/reports/${r.id}`, { method: "POST", json: { action } });
        checkNotifications();
        await adminReports(body);
      };
      const acts = el("div", "admin-actions");
      if (r.exists && r.kind !== "user") acts.append(btn([icon("trash-2"), "Delete it"], "danger-btn small", act("delete")));
      if (r.target_user && !r.target_suspended) acts.append(btn(`Suspend @${r.target_user}`, "danger-btn small", act("suspend")));
      if (r.exists && r.kind !== "user" && r.target_user && !r.target_suspended) {
        acts.append(btn("Delete + suspend", "danger-btn small", act("delete+suspend")));
      }
      acts.append(btn("Dismiss (no action)", "secondary small", act("dismiss")));
      card.append(acts);
    } else {
      card.append(el("p", "muted", `${r.resolution} by @${r.resolver || "?"} · ${when(r.resolved_at)}`));
    }
    body.append(card);
  }
}

async function adminUsers(body) {
  const { users } = await api(`/api/admin/users?${new URLSearchParams({ q: adminState.userQuery })}`);
  const search = el("input");
  Object.assign(search, { type: "search", placeholder: "Find a user", value: adminState.userQuery });
  let t;
  search.oninput = () => {
    clearTimeout(t);
    t = setTimeout(() => { adminState.userQuery = search.value.trim(); adminUsers(body).then(() => $("#admin-body input").focus()); }, 300);
  };
  const card = el("div", "card", search);
  for (const u of users) {
    const isMe = u.username.toLowerCase() === me.username.toLowerCase();
    const info = el("div", "grow", userLink(u.username),
      u.is_admin ? el("span", "pill admin", "admin") : null,
      u.suspended ? el("span", "pill bad", "suspended") : null,
      el("div", "muted", `Joined ${new Date(u.joined * 1000).toLocaleDateString()} · ${u.posts} posts` +
        (u.invited_by ? ` · invited by @${u.invited_by}` : "") + (u.reports ? ` · reported ${u.reports}×` : "")));
    const btns = el("div", "btns");
    const patch = (json, question) => async () => {
      if (question && !confirm(question)) return;
      await api(`/api/admin/users/${encodeURIComponent(u.username)}`, { method: "PATCH", json });
      await adminUsers(body);
    };
    const row = el("div", "admin-user", avatar(u.username, u.avatar, 36), info, btns);
    if (isMe) btns.append(el("span", "muted", "you"));
    else {
      if (!u.is_admin && !u.suspended) {
        btns.append(btn("Reset password", "secondary small", async () => {
          if (!confirm(`Make a password reset link for @${u.username}?\n\nAnyone with the link can set a new ` +
                       "password for this account, so only send it to them privately. Any earlier link stops working.")) return;
          try {
            const r = await api(`/api/admin/users/${encodeURIComponent(u.username)}/reset-link`, { method: "POST" });
            const link = `${location.origin}/#/reset/${r.token}`;
            const field = el("input", "mono");
            Object.assign(field, { value: link, readOnly: true });
            field.onfocus = () => field.select();
            row.after(el("div", "reset-box",
              el("p", null, `Send this to @${u.username} privately. It works once, for ${r.hours} hours, ` +
                 "and logs them out everywhere else."),
              el("div", "row", field, copyButton(link, "reset link"))));
          } catch (err) { alert(err.message); }
        }));
      }
      if (!u.is_admin) {
        btns.append(u.suspended
          ? btn("Unsuspend", "secondary small", patch({ suspended: false }))
          : btn("Suspend", "danger-btn small", patch({ suspended: true },
              `Suspend @${u.username}? They're logged out, can't log back in, and their posts, replies and profile are hidden.`)));
      }
      if (!u.suspended) {
        btns.append(u.is_admin
          ? btn("Remove admin", "secondary small", patch({ admin: false }, `Remove @${u.username}'s admin role?`))
          : btn("Make admin", "secondary small", patch({ admin: true },
              `Make @${u.username} an admin? Admins can see reports, delete anything, suspend people and change site settings.`)));
      }
    }
    card.append(row);
  }
  if (!users.length) card.append(el("p", "muted", "No users match."));
  body.replaceChildren(card);
}

const inviteLink = (code) => `${location.origin}/#/join/${code}`;

function copyButton(text, what = "invite link") {
  return btn("Copy link", "secondary small", async () => {
    try { await navigator.clipboard.writeText(text); alert(`The ${what} is copied.`); }
    catch { prompt(`Copy this ${what}:`, text); }
  });
}

async function adminInvites(body) {
  const { invites } = await api("/api/admin/invites");
  const form = el("form", "invite-form");
  const field = (name, placeholder, type = "text") => {
    const i = el("input");
    Object.assign(i, { name, placeholder, type });
    if (type === "number") i.min = 1;
    return i;
  };
  form.append(field("max_uses", "Uses (1)", "number"), field("days", "Expires in days", "number"),
    field("note", "Note, e.g. who it's for"), el("button", null, "Create invite"));
  const fresh = el("div", "new-invite");
  form.onsubmit = async (e) => {
    e.preventDefault();
    const f = form.elements;
    try {
      const { invite } = await api("/api/admin/invites", { method: "POST",
        json: { max_uses: f.max_uses.value, days: f.days.value, note: f.note.value } });
      await adminInvites(body);
      const link = inviteLink(invite.code);
      $(".new-invite", body).replaceChildren(el("p", "notice", "New invite: ", el("code", null, link), " ", copyButton(link)));
    } catch (err) { alert(err.message); }
  };
  const card = el("div", "card", el("h3", null, "Create an invite"),
    el("p", "muted", "Send the link to someone you want to join. Each use creates one account."), form, fresh);
  const list = el("div", "card", el("h3", null, "Invites"));
  for (const i of invites) {
    const pill = el("span", "pill " + (i.status === "active" ? "ok" : "bad"), i.status);
    const row = el("div", "invite-row", el("code", null, i.code), pill,
      el("span", "muted", ` · used ${i.uses}/${i.max_uses}` + (i.expires_at ? ` · expires ${when(i.expires_at)}` : "") +
        (i.note ? ` · ${i.note}` : "") + (i.created_by ? ` · by @${i.created_by}` : "")));
    if (i.status === "active") {
      row.append(" ", copyButton(inviteLink(i.code)), " ", btn("Revoke", "link danger", async () => {
        if (!confirm("Revoke this invite? Nobody else can use it.")) return;
        await api(`/api/admin/invites/${encodeURIComponent(i.code)}`, { method: "DELETE" });
        await adminInvites(body);
      }));
    }
    list.append(row);
  }
  if (!invites.length) list.append(el("p", "muted", "No invites yet."));
  body.replaceChildren(card, list);
}

async function adminSite(body) {
  const o = await api("/api/admin");
  const stats = el("div", "stat-grid",
    ...[["Accounts", o.users], ["Suspended", o.suspended], ["Posts", o.posts], ["Open reports", o.open_reports]]
      .map(([label, n]) => el("div", null, el("strong", null, String(n)), el("span", "muted", label))));

  const modes = el("div", "segmented");
  const labels = { invite: "Invite only", open: "Anyone", closed: "Closed" };
  for (const m of ["invite", "open", "closed"]) {
    modes.append(btn(labels[m], m === o.signup_mode ? "active" : "", async () => {
      await api("/api/admin/settings", { method: "PATCH", json: { signup_mode: m } });
      siteConfig.signup_mode = m;
      await adminSite(body);
    }));
  }
  const signup = el("div", "card", el("h3", null, "Who can sign up"), modes,
    el("p", "muted", { invite: "People need an invite link from the Invites tab.",
      open: "Anyone who finds the site can make an account. Not recommended once it's on the internet.",
      closed: "Nobody new can sign up. Existing members can still log in." }[o.signup_mode]));

  const b = o.backup;
  const backups = el("div", "card", el("h3", null, "Backups"),
    el("p", null, b.last ? `Last backup: ${when(b.last)} (${b.count} kept)` : "No backups yet."),
    el("p", "muted", b.every_hours > 0
      ? `Automatic: every ${b.every_hours} hours, keeping the newest ${b.keep}.` : "Automatic backups are off (BACKUP_EVERY_HOURS=0)."),
    el("p", "muted", "Saved to: ", el("code", null, b.dir)),
    el("p", "muted", "Tip: set BACKUP_DIR to a USB drive or a synced folder so a backup survives losing the laptop. See HOSTING.md."),
    btn("Back up now", "secondary", async () => {
      await api("/api/admin/backup", { method: "POST" });
      await adminSite(body);
      alert("Backup saved.");
    }));
  const proxy = el("div", "card", el("h3", null, "Internet access"),
    o.proxy_seen && !o.trust_proxy
      ? el("p", "notice", icon("triangle-alert"), " Visitors are arriving through a tunnel, but TRUST_PROXY is off. Add TRUST_PROXY=1 " +
          "(see HOSTING.md) so login limits work per visitor and cookies are marked secure.")
      : el("p", "muted", o.trust_proxy
        ? "TRUST_PROXY is on: visitor addresses and https come from your tunnel or proxy."
        : "TRUST_PROXY is off, which is right when the site is only used on this machine or your home network. Turn it on when you run MiniSocial behind a tunnel (see HOSTING.md)."));
  const about = await api("/api/about");
  const rulesBox = el("textarea", "rules-input");
  Object.assign(rulesBox, { rows: 9, value: about.rules, maxLength: 4000 });
  const rulesMsg = el("p", "msg");
  const rules = el("div", "card", el("h3", null, "Site rules"),
    el("p", "muted", "New members see these when they first log in, along with what admins can see and how data is " +
      "stored (those parts are written for you and stay accurate). Formatting works: **bold**, lists starting with -. " +
      "Changes don't show the popup again to people who already agreed."),
    rulesBox,
    el("div", "row",
      btn("Save rules", "", async () => {
        try {
          const r = await api("/api/admin/settings", { method: "PATCH", json: { rules: rulesBox.value } });
          rulesBox.value = r.rules;
          setMsg(rulesMsg, "Saved.", true);
        } catch (err) { setMsg(rulesMsg, err.message, false); }
      }),
      btn("Preview", "secondary", () => openWelcome(false)),
      btn("Use the default", "link", async () => {
        if (!confirm("Replace your rules with the default ones?")) return;
        const r = await api("/api/admin/settings", { method: "PATCH", json: { rules: "" } });
        rulesBox.value = r.rules;
        setMsg(rulesMsg, "Back to the default rules.", true);
      })),
    rulesMsg);
  body.replaceChildren(el("div", "card", stats), signup, rules, backups, proxy);
}

// ======================================================================
// Theme: auto (follow the device) | light | dark, saved in this browser
// ======================================================================
const THEME_ICON = { auto: "sun-moon", light: "sun", dark: "moon" };
const NEXT_THEME = { auto: "light", light: "dark", dark: "auto" };

function getTheme() {
  try { return localStorage.getItem("theme") || "auto"; } catch { return "auto"; }
}

function setTheme(theme) {
  try {
    if (theme === "auto") localStorage.removeItem("theme"); else localStorage.setItem("theme", theme);
  } catch { /* storage blocked: still applies for this visit */ }
  if (theme === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
  showTheme(theme);
}

function showTheme(theme = getTheme()) {
  const btn = $("#theme-btn");
  if (btn) {
    btn.replaceChildren(icon(THEME_ICON[theme]));
    btn.title = `Theme: ${theme[0].toUpperCase() + theme.slice(1)} (click to change)`;
  }
  document.querySelectorAll("#theme-choice button").forEach((b) => {
    b.classList.toggle("active", b.dataset.theme === theme);
    b.setAttribute("aria-checked", b.dataset.theme === theme);
  });
}

document.querySelectorAll("#theme-choice button").forEach((b) => {
  b.onclick = () => setTheme(b.dataset.theme);
});
window.addEventListener("storage", (e) => {   // another tab changed it
  if (e.key === "theme") setTheme(getTheme());
});

// ======================================================================
// Search: people and hashtags on top, matching posts in the feed below
// ======================================================================
$("#search-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = $("#search-input").value.trim();
  location.hash = q ? `#/search/${encodeURIComponent(q)}` : "#/search";
});

async function loadSearchPeople(q) {
  const box = $("#search-people");
  box.replaceChildren();
  if (!q) return;
  try {
    const { users, tags } = await api(`/api/search?${new URLSearchParams({ q })}`);
    if (view.name !== "search" || view.q !== q) return;   // a newer search started
    if (users.length) {
      box.append(el("h3", null, "People"));
      for (const u of users) {
        const a = el("a", "person", avatar(u.username, u.avatar, 36),
          el("div", "grow", el("strong", null, "@" + u.username),
            el("div", "muted bio", u.bio || `${u.followers} follower${u.followers === 1 ? "" : "s"}`)));
        a.href = profileLink(u.username);
        box.append(a);
      }
    }
    if (tags.length) {
      box.append(el("h3", null, "Hashtags"));
      const chips = el("div", "tag-chips");
      for (const t of tags) {
        const a = el("a", "tag-chip", "#" + t.tag, " ", el("span", "muted", String(t.count)));
        a.href = `#/tag/${t.tag}`;
        chips.append(a);
      }
      box.append(chips);
    }
    box.append(el("h3", null, "Posts"));
  } catch { /* the posts below still show */ }
}

// ======================================================================
// Header & auth
// ======================================================================
function renderUserbar() {
  const bar = $("#userbar");
  bar.replaceChildren();
  const link = (href, label, title) => {
    const a = el("a", "nav-link", label);
    a.href = href;
    a.title = title;
    return a;
  };
  const themeBtn = el("button", "theme-btn");
  themeBtn.id = "theme-btn";
  themeBtn.onclick = () => setTheme(NEXT_THEME[getTheme()]);
  bar.append(link("#/search", icon("search"), "Search"), themeBtn);
  showTheme();
  if (!me) return;
  const withBadge = (a, id) => {
    const badge = el("span", "badge");
    badge.id = id;
    badge.hidden = true;
    a.append(badge);
    return a;
  };
  const bell = withBadge(link("#/notifications", icon("bell"), "Notifications"), "notif-badge");
  const chats = withBadge(link("#/messages", icon("message-circle"), "Messages"), "dm-badge");
  const prof = link(profileLink(me.username), avatar(me.username, me.avatar, 26), "Your profile");
  const out = el("button", "secondary small", "Log out");
  out.onclick = logOut;
  const admin = me.is_admin ? [withBadge(link("#/admin", icon("shield"), "Admin"), "admin-badge")] : [];
  bar.append(link("#/bookmarks", icon("bookmark"), "Bookmarks"), chats, link("#/drive", icon("folder"), "Drive"), bell, ...admin,
    link("#/settings", icon("settings"), "Settings"), prof, out);
  checkNotifications();
}

async function logOut() {
  await api("/api/logout", { method: "POST" }).catch(() => {});
  me = null;
  closeWelcome();
  renderUserbar();
  location.hash = "#/";
  showView();
}

// After logging in or signing up: a brand-new account sees the site rules first.
function loggedIn(user) {
  me = user;
  renderUserbar();
  if (me?.show_welcome) openWelcome(true);
}

// ======================================================================
// Site rules and privacy: shown once on an account's first login, and from Settings
// ======================================================================
function aboutSections(a) {
  const li = (...parts) => el("li", null, ...parts);
  const at = (names) => names.map((n, i) => [i ? ", " : "", userLink(n)]).flat();
  const span = a.backup_every_hours * a.backup_keep;
  const howLong = span >= 48 ? `about ${Math.round(span / 24)} days` : `about ${Math.round(span)} hours`;
  return [
    el("h3", null, "Site rules"),
    el("div", "rich", renderRich(a.rules)),

    el("h3", null, "What admins can see"),
    el("ul", null,
      a.admins.length ? li("This site's admins: ", ...at(a.admins), ".") : null,
      li("Everything members can see: posts, replies and profiles."),
      li("The list of members: usernames, when each joined, who invited them and how many posts they have."),
      li("Reports. When something is reported, admins see a saved copy of it. If someone reports a direct " +
         "message you sent them, admins see that one message and the names of any files in it, not the rest of the conversation."),
      li("Admins can remove posts and replies, and suspend accounts that break the rules."),
      li(el("strong", null, "Direct messages and Drive files are private from other members, but they aren't end-to-end encrypted. "),
         "They're stored on the computer that runs this site, so whoever runs it could technically read them. " +
         "Don't share anything here you wouldn't want them to see.")),

    el("h3", null, "How your data is stored"),
    el("ul", null,
      li("Everything (your account, posts, messages and files) is stored on one computer run by this site's admin, " +
         "not by a big company." + (a.via_tunnel ? " Visitors reach it through a tunnel service that passes the traffic along." : "")),
      li("Your password is stored scrambled (salted and hashed), so nobody can read it, admins included. " +
         "If you forget it, an admin can give you a one-time link to choose a new one."),
      li("The site uses one cookie, to keep you logged in. No ads, tracking or analytics, and nothing is loaded from other websites."),
      li("Your IP address is only used for a short time, in memory, to slow down password guessing. It isn't saved."),
      a.backup_every_hours > 0
        ? li(`Backups are made every ${a.backup_every_hours} hours and the newest ${a.backup_keep} are kept, ` +
             `so something you delete can stay in a backup for ${howLong} before it's gone for good.`)
        : li("This site doesn't make automatic backups."),
      li("Deleting a post, reply or message removes it from the site straight away. Deleting your account (in Settings) " +
         "removes your profile, posts, replies, likes, Drive files and every direct message you sent or received.")),
  ];
}

// first = true: a new account must agree (or log out) before using the site.
async function openWelcome(first) {
  const box = $("#welcome");
  $("#welcome-title").textContent = first ? `Welcome${me ? ", @" + me.username : ""}!` : "Site rules and privacy";
  $("#welcome-intro").textContent = first
    ? "Before you start, please read how this site works. It only takes a minute." : "";
  $("#welcome-intro").hidden = !first;
  $("#welcome-ok").textContent = first ? "I agree" : "Close";
  $("#welcome-logout").hidden = !first || !me;
  box.dataset.first = first ? "1" : "";
  $("#welcome-body").replaceChildren(el("p", "muted", "Loading…"));
  box.hidden = false;
  $("#welcome-ok").focus();
  try {
    const about = await api("/api/about");
    $("#welcome-body").replaceChildren(...aboutSections(about));
    $(".modal", box).scrollTop = 0;
  } catch (err) {
    $("#welcome-body").replaceChildren(el("p", "error", err.message));
  }
}

function closeWelcome() { $("#welcome").hidden = true; }

$("#welcome-ok").onclick = async () => {
  if ($("#welcome").dataset.first && me) {
    try {
      await api("/api/me/welcomed", { method: "POST" });
      me.show_welcome = false;
    } catch (err) { return alert(err.message); }
  }
  closeWelcome();
};
$("#welcome-logout").onclick = logOut;
$("#welcome").addEventListener("click", (e) => {   // a click outside closes it, except the first time
  if (e.target.id === "welcome" && !$("#welcome").dataset.first) closeWelcome();
});
$("#auth-rules").onclick = () => openWelcome(false);
$("#settings-rules").onclick = () => openWelcome(false);

// ======================================================================
// Password reset links (#/reset/TOKEN), made by an admin
// ======================================================================
async function openReset(token) {
  const who = $("#reset-who"), form = $("#reset-form"), err = $("#reset-error");
  who.textContent = "Checking your link…";
  form.hidden = true;
  err.textContent = "";
  try {
    const { username } = await api(`/api/reset/${encodeURIComponent(token)}`);
    who.replaceChildren("Set a new password for ", el("strong", null, "@" + username),
      ". You'll be logged out everywhere else.");
    form.hidden = false;
    form.elements.password.focus();
  } catch (e) {
    who.textContent = "";
    err.textContent = e.message;
  }
}

$("#reset-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target.elements, err = $("#reset-error");
  err.textContent = "";
  if (f.password.value !== f.confirm.value) return (err.textContent = "The two passwords don't match.");
  try {
    const data = await api("/api/reset", { method: "POST", json: { token: view.token, password: f.password.value } });
    e.target.reset();
    location.hash = "#/";      // the link is used up; don't leave it in the address bar
    loggedIn(data.user);
  } catch (ex) { err.textContent = ex.message; }
});

// The login box: explains how signing up works on this site.
async function loadConfig() {
  siteConfig = await api("/api/config").catch(() => siteConfig);
  renderAuthNote();
}

function renderAuthNote() {
  const { signup_mode: mode, first_user: first } = siteConfig;
  const invite = $("#auth-form").elements.invite;
  invite.hidden = first || mode !== "invite";
  const note = $("#auth-note");
  note.textContent = first ? "No accounts yet: the first person to sign up becomes the admin."
    : mode === "invite" ? "New here? You need an invite code from the admin to sign up."
    : mode === "closed" ? "Signups are closed right now. Existing members can log in." : "";
  note.hidden = !note.textContent;
  $("#auth-form [data-mode=signup]").hidden = !first && mode === "closed";
}

$("#auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const mode = e.submitter?.dataset.mode || "login";
  const f = e.target.elements;
  $("#auth-error").textContent = "";
  if (mode === "signup" && !f.invite.hidden && !f.invite.value.trim()) {
    f.invite.focus();
    return ($("#auth-error").textContent = "Enter your invite code to sign up.");
  }
  try {
    const data = await api(`/api/${mode}`, {
      method: "POST",
      json: { username: f.username.value, password: f.password.value, invite: f.invite.value.trim() },
    });
    e.target.reset();
    loggedIn(data.user);
    if (location.hash.startsWith("#/join/")) location.hash = "#/";
    showView();
  } catch (err) {
    $("#auth-error").textContent = err.message;
  }
});

// ======================================================================
// Routing:  #/  #/following  #/u/name  #/tag/x  #/p/123
//           #/search  #/search/words  #/bookmarks  #/messages  #/messages/name
//           #/notifications  #/settings  #/drive  #/drive/123
// ======================================================================
function parseRoute() {
  const h = location.hash.replace(/^#\/?/, "");
  let m;
  if ((m = h.match(/^u\/(\w{1,20})$/))) return { name: "user", user: m[1] };
  if ((m = h.match(/^tag\/(\w{1,50})$/))) return { name: "tag", tag: m[1].toLowerCase() };
  if ((m = h.match(/^p\/(\d+)$/))) return { name: "post", id: Number(m[1]) };
  if ((m = h.match(/^messages\/(\w{1,20})$/))) return { name: "thread", user: m[1] };
  if (h === "messages") return { name: "inbox" };
  if ((m = h.match(/^admin(?:\/(users|invites|site))?$/))) return { name: "admin", tab: m[1] || "reports" };
  if ((m = h.match(/^join\/([\w-]{1,40})$/))) return { name: "join", code: m[1] };
  if ((m = h.match(/^reset\/([\w-]{20,60})$/))) return { name: "reset", token: m[1] };
  if ((m = h.match(/^search(?:\/(.*))?$/))) {
    let q = "";
    try { q = decodeURIComponent(m[1] || ""); } catch { /* bad link: empty search */ }
    return { name: "search", q: q.trim() };
  }
  if ((m = h.match(/^drive(?:\/(\d+))?$/))) return { name: "drive", folder: m[1] ? Number(m[1]) : null };
  if (["following", "bookmarks", "notifications", "settings"].includes(h)) return { name: h };
  return { name: "all" };
}

function showView() {
  view = parseRoute();
  const here = location.hash || "#/";
  document.querySelectorAll("#userbar .nav-link").forEach((a) => {
    const href = a.getAttribute("href");
    a.classList.toggle("active", href !== "#/" && (here === href || here.startsWith(href + "/")));
  });
  const needsLogin = ["following", "bookmarks", "notifications", "settings", "drive", "inbox", "thread", "admin"]
    .includes(view.name);
  if (view.name === "join") {         // an invite link
    if (me) { location.hash = "#/"; return; }
    const f = $("#auth-form").elements;
    f.invite.value = view.code;
    f.invite.hidden = false;
    $("#auth-note").textContent = "You've been invited! Pick a username and password, then press Sign up.";
    $("#auth-note").hidden = false;
    setTimeout(() => f.username.focus());
  }
  $("#auth").hidden = !!me || view.name === "reset";
  for (const id of ["#feed-view", "#notifications-view", "#settings-view", "#drive-view", "#inbox-view",
    "#thread-view", "#admin-view", "#reset-view"]) $(id).hidden = true;
  window.scrollTo(0, 0);
  if (view.name === "reset") {
    $("#reset-view").hidden = false;
    openReset(view.token);
    return;
  }
  if ((needsLogin || view.name === "join") && !me) return;   // only the login form

  if (view.name === "admin") {
    $("#admin-view").hidden = false;
    loadAdmin(view.tab);
  } else if (view.name === "inbox") {
    $("#inbox-view").hidden = false;
    $("#new-dm-error").textContent = "";
    loadInbox();
  } else if (view.name === "thread") {
    $("#thread-view").hidden = false;
    openThread(view.user);
  } else if (view.name === "notifications") {
    $("#notifications-view").hidden = false;
    loadNotifications();
  } else if (view.name === "settings") {
    $("#settings-view").hidden = false;
    loadSettings();
  } else if (view.name === "drive") {
    $("#drive-view").hidden = false;
    if (!driveMain) {
      driveMain = createDrive($("#drive-main"), {
        mode: "manage",
        onNavigate: (id) => {
          const target = driveRouteFor(id);
          if (location.hash === target) driveMain.open(id); else location.hash = target;
        },
      });
    }
    driveMain.open(view.folder);
  } else {
    const onProfile = view.name === "user";
    const ownProfile = onProfile && me && view.user.toLowerCase() === me.username.toLowerCase();
    $("#feed-view").hidden = false;
    $("#tabs").hidden = !me || !["all", "following"].includes(view.name);
    document.querySelectorAll("#tabs a").forEach((a) => a.classList.toggle("active", a.dataset.view === view.name));
    $("#composer").hidden = !me || ["tag", "post", "search", "bookmarks"].includes(view.name) || (onProfile && !ownProfile);
    $("#profile").hidden = !onProfile;
    if (onProfile) loadProfile(view.user);
    $("#tag-head").hidden = view.name !== "tag";
    if (view.name === "tag") $("#tag-name").textContent = "#" + view.tag;
    $("#search-head").hidden = view.name !== "search";
    if (view.name === "search") {
      $("#search-input").value = view.q;
      if (!view.q) setTimeout(() => $("#search-input").focus());
      loadSearchPeople(view.q);
    }
    $("#bookmarks-head").hidden = view.name !== "bookmarks";
    $("#post-back").hidden = view.name !== "post";
    $("#feed-head").hidden = view.name === "post";
    loadFeed();
  }
}

window.addEventListener("hashchange", showView);

// ---------- Start ----------
(async () => {
  const [data] = await Promise.all([api("/api/me").catch(() => ({ user: null })), loadConfig()]);
  loggedIn(data.user);
  showView();
})();
