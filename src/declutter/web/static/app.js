// Small helpers; no inline scripts are allowed by the Content-Security-Policy.
const MB = 1024 * 1024;
const TWO_YEARS_AGO = Date.now() / 1000 - 2 * 365 * 86400;

function humanSize(n) {
  const units = ["B", "KB", "MB", "GB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return i === 0 ? `${n} B` : `${n.toFixed(1)} ${units[i]}`;
}

// ---------------------------------------------------------------- multi-select tables
// Forms with data-selectable="<checkbox name>" get: click-and-drag to select many rows,
// Shift-click for a range, quick-select buttons (data-quick) and a live count/size.
const rowsOf = (form) => [...form.querySelectorAll("tr[data-size]")];
const boxOf = (row) => row.querySelector(`input[name="${row.closest("form").dataset.selectable}"]`);

function setRow(row, on) {
  const box = boxOf(row);
  if (box && !box.disabled) box.checked = on;
}

const storeKey = () => "declutter-sel:" + location.pathname + location.search;

function saveSelection(form) {
  const picked = rowsOf(form).map(boxOf).filter((b) => b && b.checked).map((b) => b.value);
  try { sessionStorage.setItem(storeKey(), JSON.stringify(picked)); } catch (_) { /* private mode */ }
}

function restoreSelection(form) {
  let picked = [];
  try { picked = JSON.parse(sessionStorage.getItem(storeKey()) || "[]"); } catch (_) { return; }
  const want = new Set(picked);
  for (const row of rowsOf(form)) {
    const box = boxOf(row);
    if (box && !box.disabled && want.has(box.value)) box.checked = true;
  }
  refreshSelection(form);
}

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll("form[data-selectable]").forEach(restoreSelection);
});

function setRowTag(row, text, cls) {
  const cell = row.querySelector("td:nth-child(2)");
  if (!cell) return;
  let tag = cell.querySelector(".statustag");
  if (!tag) {
    tag = document.createElement("span");
    cell.append(" ", tag);
  }
  tag.className = `tag statustag ${cls || "queuedtag"}`;
  tag.textContent = text;
}

function markPicked(form, cls, tagText) {
  for (const row of rowsOf(form)) {
    const box = boxOf(row);
    if (box && box.checked) {
      box.checked = false;
      row.classList.add(cls);
      if (tagText) setRowTag(row, tagText);
    }
  }
  refreshSelection(form);
}

function refreshSelection(form) {
  let count = 0, size = 0;
  const rows = rowsOf(form);
  for (const row of rows) {
    const on = !!(boxOf(row) || {}).checked;
    row.classList.toggle("selected", on);
    if (on) { count++; size += Number(row.dataset.size || 0); }
  }
  const countEl = form.querySelector("#sel-count");
  const sizeEl = form.querySelector("#sel-size");
  if (countEl) countEl.textContent = count;
  if (sizeEl) sizeEl.textContent = humanSize(size);
  const bar = form.querySelector(".actionbar");
  if (bar && !bar.dataset.sticky) bar.hidden = count === 0;
  const all = form.querySelector("[data-check-all]");
  if (all) all.checked = count > 0 && count === rows.filter((r) => boxOf(r) && !boxOf(r).disabled).length;
  saveSelection(form);
}

let drag = null;  // {form, on, anchor}
let lastAnchor = null;

document.addEventListener("mousedown", (e) => {
  if (e.button !== 0) return;
  const row = e.target.closest("form[data-selectable] tr[data-size]");
  if (!row || e.target.closest("a, button, select, input[type=text], label")) return;
  const form = row.closest("form");
  const rows = rowsOf(form);
  const box = boxOf(row);
  if (!box || box.disabled) return;
  e.preventDefault();
  if (e.shiftKey && lastAnchor && lastAnchor.closest("form") === form) {
    const [a, b] = [rows.indexOf(lastAnchor), rows.indexOf(row)].sort((x, y) => x - y);
    const on = !!boxOf(lastAnchor).checked;
    rows.slice(a, b + 1).forEach((r) => setRow(r, on));
  } else {
    const on = !box.checked;
    setRow(row, on);
    drag = { form, on };
    lastAnchor = row;
  }
  const bar = form.querySelector(".actionbar");
  if (bar) delete bar.dataset.sticky;
  refreshSelection(form);
});

document.addEventListener("mouseover", (e) => {
  if (!drag) return;
  const row = e.target.closest("tr[data-size]");
  if (row && row.closest("form") === drag.form) {
    setRow(row, drag.on);
    refreshSelection(drag.form);
  }
});

document.addEventListener("mouseup", () => { drag = null; });

// The checkbox state is driven by mousedown above, so stop the browser toggling it a second time.
document.addEventListener("click", (e) => {
  const box = e.target.closest("form[data-selectable] tr[data-size] input[type=checkbox]");
  if (box) { e.preventDefault(); return; }

  const all = e.target.closest("[data-check-all]");
  if (all) {
    rowsOf(all.form).forEach((r) => setRow(r, all.checked));
    refreshSelection(all.form);
    return;
  }
  const quick = e.target.closest("[data-quick]");
  if (quick) {
    const form = quick.closest("form");
    const test = {
      all: () => true,
      none: () => false,
      big: (r) => Number(r.dataset.size) >= 5 * MB,
      many: (r) => Number(r.dataset.count || 0) >= 50,
      stale: (r) => Number(r.dataset.last || 0) > 0 && Number(r.dataset.last) < TWO_YEARS_AGO,
      unsub: (r) => r.dataset.unsub === "1",
    }[quick.dataset.quick];
    rowsOf(form).forEach((r) => setRow(r, test(r)));
    refreshSelection(form);
    return;
  }
  const remote = e.target.closest("[data-remote-images]");
  if (remote) {
    e.preventDefault();
    const frame = document.getElementById("msgbody");
    if (frame && !frame.src.includes("remote=1")) frame.src = frame.src + "?remote=1";
    remote.textContent = "shown";
    return;
  }
  if (e.target.closest("[data-close-modal]")) {
    document.getElementById("modal").close();
    return;
  }
  const clear = e.target.closest("[data-clear]");
  if (clear) {
    rowsOf(clear.form).forEach((r) => setRow(r, false));
    const result = clear.form.querySelector("#bar-result");
    if (result) result.textContent = "";
    refreshSelection(clear.form);
  }
});

document.addEventListener("keydown", (e) => {
  // Keyboard users: space on a focused checkbox still works.
  const box = e.target.closest && e.target.closest("form[data-selectable] tr[data-size] input[type=checkbox]");
  if (box && e.key === " ") {
    e.preventDefault();
    box.checked = !box.checked;
    refreshSelection(box.form);
  }
});

document.addEventListener("change", (e) => {
  if (e.target.matches("select[data-nav]")) window.location = e.target.value;
  if (e.target.matches("select[data-submit]")) e.target.form.submit();
});

// ---------------------------------------------------------------- htmx hooks
let planForm = null;  // the selectable form a confirmation dialog was opened from
let planAction = "trash";

document.body.addEventListener("htmx:afterSwap", (e) => {
  if (e.detail.target.id === "modal-body") {
    const modal = document.getElementById("modal");
    if (!modal.open) modal.showModal();
    const go = modal.querySelector(".plan button[type=submit]");
    if (go) go.focus();
  }
});

document.body.addEventListener("htmx:afterRequest", (e) => {
  const elt = e.detail.elt;
  if (!e.detail.successful || !elt.closest) return;
  const text = e.detail.xhr.responseText || "";
  const path = e.detail.pathInfo.requestPath || "";
  const form = elt.closest("form[data-selectable]");

  if (form && path.startsWith("/selection/plan")) {
    planForm = text.includes("added warn") ? null : form;
    planAction = (elt.getAttribute("hx-vals") || "").includes('"label"') ? "label" : "trash";
  }
  if (form && path.startsWith("/selection/queue") && !text.includes("added warn")) {
    markPicked(form, "queued", "in queue");
    try { sessionStorage.removeItem(storeKey()); } catch (_) { /* ignore */ }
  }
  if (path.startsWith("/plans/") || path.startsWith("/trash/empty/") || path.startsWith("/onedrive/send/")) {
    const modal = document.getElementById("modal");
    if (text.includes('class="notice error"')) {
      // Wrong confirmation etc.: show it inside the dialog instead of behind it.
      const msg = modal.querySelector(".plan") || modal.querySelector("#modal-body");
      msg.insertAdjacentHTML("afterbegin", text);
      document.getElementById("job-slot").innerHTML = "";
      return;
    }
    if (modal.open) modal.close();
    if (planForm) {
      const jobId = e.detail.xhr.getResponseHeader("X-Job-Id") || "";
      planAction = e.detail.xhr.getResponseHeader("X-Job-Action") || planAction;
      const freshlyPicked = rowsOf(planForm).filter((r) => (boxOf(r) || {}).checked);
      markPicked(planForm, "pending", PENDING_TEXT[planAction] || "moving to Trash…");
      freshlyPicked.forEach((r) => { r.dataset.pendingAction = planAction; r.dataset.jobId = jobId; });
      try { sessionStorage.removeItem(storeKey()); } catch (_) { /* ignore */ }
      planForm = null;
    }
    window.scrollTo({ top: 0, behavior: "smooth" });
  }
  if (elt.matches("form[data-secret]")) {
    for (const f of elt.querySelectorAll('input[type="password"]')) f.value = "";
  }
});

const PENDING_TEXT = { label: "labelling…", trash: "moving to Trash…", move: "moving…", copy: "copying…" };

// Selectable forms marked data-collect send the ticked message ids as one comma-separated "ids" field.
document.body.addEventListener("htmx:configRequest", (e) => {
  const form = e.detail.elt.closest && e.detail.elt.closest("form[data-collect]");
  if (form && !e.detail.elt.closest("[data-own-ids]")) {
    const ids = [...form.querySelectorAll('input[name="pick"]:checked')].map((c) => c.value);
    e.detail.parameters["ids"] = ids.join(",");
    if (typeof e.detail.parameters.delete === "function") e.detail.parameters.delete("pick");
  }
});

// ---------------------------------------------------------------- quick preview (mail lists)
let previewRow = null;

function previewRows() {
  return previewRow ? [...previewRow.closest("table").querySelectorAll("tr[data-size]")]
    .filter((r) => r.querySelector("[data-preview]") && !r.classList.contains("done")) : [];
}

function openPreview(row) {
  if (!row) return;
  const id = row.querySelector("[data-preview]").dataset.preview;
  document.querySelectorAll("tr.previewing").forEach((r) => r.classList.remove("previewing"));
  previewRow = row;
  row.classList.add("previewing");
  row.scrollIntoView({ block: "nearest" });
  const modal = document.getElementById("modal");
  modal.classList.add("wide");
  htmx.ajax("GET", `/message/${id}/preview`, { target: "#modal-body", source: document.body }).then(() => {
    const rows = previewRows();
    const pos = document.getElementById("pv-pos");
    if (pos) pos.textContent = `${rows.indexOf(row) + 1} of ${rows.length}`;
  });
}

function stepPreview(delta) {
  const rows = previewRows();
  const i = rows.indexOf(previewRow);
  const next = rows[i + delta];
  if (next) openPreview(next);
  else document.getElementById("modal").close();
}

document.addEventListener("click", (e) => {
  const opener = e.target.closest("[data-preview]");
  if (opener && !(e.metaKey || e.ctrlKey || e.shiftKey)) {
    e.preventDefault();
    openPreview(opener.closest("tr"));
    return;
  }
  const nav = e.target.closest("#modal [data-pv]");
  if (nav && nav.dataset.pv !== "trash") stepPreview(nav.dataset.pv === "prev" ? -1 : 1);
});

// Opening a preview must not start a drag-select on that row.
document.addEventListener("mousedown", (e) => {
  if (e.target.closest("[data-preview]")) e.stopPropagation();
}, true);

document.addEventListener("keydown", (e) => {
  const modal = document.getElementById("modal");
  if (!modal.open || !modal.querySelector(".preview") || e.target.matches("input, textarea")) return;
  if (e.key === "ArrowRight") { e.preventDefault(); stepPreview(1); }
  if (e.key === "ArrowLeft") { e.preventDefault(); stepPreview(-1); }
  if (e.key === "Delete" || e.key === "Backspace") {
    const btn = modal.querySelector('[data-pv="trash"]');
    if (btn) { e.preventDefault(); btn.click(); }
  }
});

document.body.addEventListener("htmx:afterRequest", (e) => {
  const path = e.detail.pathInfo.requestPath || "";
  if (/^\/message\/[^/]+\/trash$/.test(path) && e.detail.successful
      && (e.detail.xhr.responseText || "").includes("data-trashed")) {
    if (previewRow) {
      previewRow.classList.add("done", "trashed");
      setRowTag(previewRow, "in Trash ✓", "oktag");
      const box = previewRow.querySelector("input[type=checkbox]");
      if (box) { box.checked = false; box.disabled = true; }
      const rows = [...previewRow.closest("table").querySelectorAll("tr[data-size]")];
      const next = rows.slice(rows.indexOf(previewRow) + 1).find((r) => !r.classList.contains("done"));
      setTimeout(() => (next ? openPreview(next) : document.getElementById("modal").close()), 350);
    }
  }
});

document.getElementById("modal")?.addEventListener("close", (e) => {
  e.target.classList.remove("wide");
  document.querySelectorAll("tr.previewing").forEach((r) => r.classList.remove("previewing"));
});

// ---------------------------------------------------------------- message body fallback
// Some embedded browsers (e.g. editor previews) never load iframes. If the formatted body hasn't
// loaded within 3 s, or the user asks for it, show the plain-text version inline instead.
function showText(frame, note) {
  if (!frame || frame.dataset.textShown) return;
  frame.dataset.textShown = "1";
  const slot = frame.nextElementSibling;
  frame.hidden = true;
  slot.hidden = false;
  htmx.ajax("GET", frame.dataset.fallback, { target: slot, source: document.body }).then(() => {
    if (note) slot.insertAdjacentHTML("afterbegin", `<p class="muted small textnote">${note}</p>`);
  });
}

function watchFrames(root) {
  root.querySelectorAll("iframe[data-fallback]").forEach((frame) => {
    if (frame.dataset.watched) return;
    frame.dataset.watched = "1";
    let loaded = false;
    frame.addEventListener("load", () => { loaded = true; });
    setTimeout(() => { if (!loaded) showText(frame, "Showing plain text (this browser doesn't display the formatted version)."); }, 3000);
  });
}

document.addEventListener("DOMContentLoaded", () => watchFrames(document));
document.body.addEventListener("htmx:afterSwap", (e) => watchFrames(e.detail.target));
document.addEventListener("click", (e) => {
  const link = e.target.closest("[data-show-text]");
  if (!link) return;
  e.preventDefault();
  const scope = link.closest(".preview, .msgmain") || document;
  showText(scope.querySelector("iframe[data-fallback]"), "");
});

// ---------------------------------------------------------------- job finished: update the page in place
document.body.addEventListener("job-finished", (e) => {
  for (const job of (e.detail && e.detail.jobs) || []) finishRows(job);
});

function finishRows({ id, state, action }) {
  const rows = [...document.querySelectorAll("tr.pending")].filter((r) => !r.dataset.jobId || r.dataset.jobId === id);
  if (!rows.length && state === "done" && action === "trash") {
    // A whole label/sender was trashed from a button, not from ticked rows: reload the affected lists.
    document.querySelectorAll("[data-refresh-on-job][id]").forEach((el) =>
      htmx.ajax("GET", location.pathname + location.search, { target: el, select: "#" + el.id, swap: "outerHTML" }));
  }
  const forms = new Set(rows.map((r) => r.closest("form")).filter(Boolean));
  for (const row of rows) {
    row.classList.remove("pending");
    const action = row.dataset.pendingAction || "trash";
    delete row.dataset.pendingAction;
    delete row.dataset.jobId;
    if (state !== "done") {
      setRowTag(row, "not changed — check and retry", "warntag");
      const box = row.querySelector("input[type=checkbox]");
      if (box) box.disabled = false;
      continue;
    }
    if (action === "label") {
      setRowTag(row, "labelled ✓", "oktag");
    } else if (action === "copy" || (action === "move" && row.classList.contains("locked"))) {
      setRowTag(row, "copied ✓", "oktag");
    } else {
      row.classList.add("trashed");
      setRowTag(row, action === "move" ? "moved ✓" : "in Trash ✓", "oktag");
      const box = row.querySelector("input[type=checkbox]");
      if (box) { box.checked = false; box.disabled = true; }
      setTimeout(() => row.classList.add("gone"), 1200);
      setTimeout(() => { row.remove(); forms.forEach(refreshSelection); }, 1700);
    }
  }
  forms.forEach(refreshSelection);
  if (state === "done") {
    setTimeout(() => {
      const banner = document.querySelector('#job[data-finished="done"]');
      if (banner && !banner.matches(":hover") && !banner.querySelector("button[hx-post], [data-keep]")) banner.style.opacity = "0";
      setTimeout(() => { if (banner && banner.style.opacity === "0") banner.replaceWith(Object.assign(document.createElement("div"), { id: "job" })); }, 600);
    }, 8000);
  }
}

document.addEventListener("click", (e) => {
  const dismiss = e.target.closest("[data-dismiss]");
  if (dismiss) dismiss.closest("#job").replaceWith(Object.assign(document.createElement("div"), { id: "job" }));
});

// ---------------------------------------------------------------- Move page: drag mail onto the other account's folders
// Mouse-driven (not HTML5 drag) so it works with the drag-to-select rows: press on an already
// selected row (or on a label/sender in the left list) and move the mouse to carry it to a folder.
let carry = null;  // {x, y, moving, ghost, values, form, text}
let swallowClick = false;

function selectedIds(form) {
  return rowsOf(form).map(boxOf).filter((b) => b && b.checked).map((b) => b.value);
}

function askMove(target, values, form) {
  // target: the folder element dropped on (a mail-account folder, or a OneDrive folder with data-drop-url)
  planForm = values.kind === "ids" ? form : null;
  planAction = "move";
  const url = target.dataset.dropUrl || "/move/plan";
  htmx.ajax("POST", url, { source: target, target: "#modal-body", swap: "innerHTML",
                           values: { ...values, folder: target.dataset.dropFolder } });
}

document.addEventListener("mousedown", (e) => {
  if (e.button !== 0 || e.shiftKey) return;
  const group = e.target.closest("[data-drag-kind]");
  const row = e.target.closest("form[data-dragmove] tr[data-size]");
  if (group) {
    carry = { x: e.clientX, y: e.clientY, text: group.dataset.dragText,
              values: { kind: group.dataset.dragKind, value: group.dataset.dragValue, q: group.dataset.dragQ || "" } };
    e.preventDefault();
  } else if (row && (boxOf(row) || {}).checked && !e.target.closest("a, button")) {
    const form = row.closest("form");
    const ids = selectedIds(form);
    const size = rowsOf(form).filter((r) => (boxOf(r) || {}).checked).reduce((t, r) => t + Number(r.dataset.size || 0), 0);
    carry = { x: e.clientX, y: e.clientY, form, row, text: `${ids.length} mail${ids.length === 1 ? "" : "s"} · ${humanSize(size)}`,
              values: { kind: "ids", ids: ids.join(",") } };
    e.preventDefault();
    e.stopPropagation();  // don't let the selection handler untick it; a plain click unticks on mouseup
  }
}, true);

function folderAt(x, y) {
  const el = document.elementFromPoint(x, y);
  return el && el.closest("[data-drop-folder]");
}

document.addEventListener("mousemove", (e) => {
  if (!carry) return;
  if (!carry.moving && Math.hypot(e.clientX - carry.x, e.clientY - carry.y) < 6) return;
  if (!carry.moving) {
    carry.moving = true;
    carry.ghost = Object.assign(document.createElement("div"), { className: "dragghost", textContent: "📨 " + carry.text });
    document.body.append(carry.ghost);
    document.body.classList.add("carrying");
  }
  carry.ghost.style.transform = `translate(${e.clientX + 14}px, ${e.clientY + 10}px)`;
  const over = folderAt(e.clientX, e.clientY);
  document.querySelectorAll(".drop-hover").forEach((f) => { if (f !== over) f.classList.remove("drop-hover"); });
  if (over) over.classList.add("drop-hover");
  carry.ghost.textContent = "📨 " + carry.text + (over ? ` → ${over.dataset.dropFolder}` : "  · drop on a folder");
  carry.ghost.classList.toggle("over", !!over);
});

document.addEventListener("mouseup", (e) => {
  if (!carry) return;
  const c = carry;
  carry = null;
  document.body.classList.remove("carrying");
  document.querySelectorAll(".drop-hover").forEach((f) => f.classList.remove("drop-hover"));
  if (c.ghost) c.ghost.remove();
  if (!c.moving) {
    if (c.row) { setRow(c.row, false); refreshSelection(c.form); }  // plain click on a selected row unticks it
    return;
  }
  swallowClick = true;
  setTimeout(() => { swallowClick = false; }, 0);
  const folder = folderAt(e.clientX, e.clientY);
  if (folder) askMove(folder, c.values, c.form);
}, true);

document.addEventListener("click", (e) => {
  if (swallowClick) { e.preventDefault(); e.stopPropagation(); swallowClick = false; return; }
  const here = e.target.closest("[data-send-here]");
  if (!here) return;
  const form = document.querySelector("form[data-dragmove]");
  const ids = form ? selectedIds(form) : [];
  if (!ids.length) {
    here.closest(".destpane").querySelector(".droptip").classList.add("flash");
    setTimeout(() => here.closest(".destpane").querySelector(".droptip").classList.remove("flash"), 1200);
    return;
  }
  askMove(here.closest("[data-drop-folder]"), { kind: "ids", ids: ids.join(",") }, form);
}, true);

// Move page account form: show only the fields for the chosen provider.
function syncProvider(form) {
  const provider = form.querySelector("[data-provider-select]").value;
  form.querySelectorAll("[data-for]").forEach((el) => { el.hidden = !el.dataset.for.split(" ").includes(provider); });
}
document.addEventListener("change", (e) => {
  if (e.target.matches("[data-provider-select]")) syncProvider(e.target.closest("form"));
});
document.body.addEventListener("htmx:afterSettle", () => document.querySelectorAll("[data-provider-form]").forEach(syncProvider));

// Setup: after a successful save, show the result briefly, then reload so the next step opens.
document.body.addEventListener("setup-saved", () => setTimeout(() => location.reload(), 1500));

// Unstarred mail can now be selected: unlock its rows in place; full views reload to update their panels.
document.body.addEventListener("mail-unstarred", (e) => {
  const { ids = [], bulk = false } = e.detail || {};
  const asked = e.target && e.target.closest ? e.target : null;
  if ((bulk && asked && asked.closest("[data-reload]")) || document.querySelector(".msgmain")) {
    setTimeout(() => location.reload(), 600);
    return;
  }
  const preview = document.querySelector("#modal[open] .preview");
  if (preview && ids.length === 1) {
    setTimeout(() => htmx.ajax("GET", `/message/${ids[0]}/preview`, { target: "#modal-body", swap: "innerHTML" }), 600);
  }
  for (const id of ids) {
    document.querySelectorAll(`input[name="pick"][value="${CSS.escape(id)}"]`).forEach((box) => {
      box.disabled = false;
      box.title = "";
      const row = box.closest("tr");
      if (!row) return;
      row.classList.remove("locked");
      row.querySelectorAll(".tag").forEach((t) => { if (t.textContent.startsWith("★")) t.remove(); });
    });
  }
});

// ---------------------------------------------------------------- click a column heading to sort
// Works on every table. Sizes ("6.2 MB"), counts ("1,234"), dates and year spans ("2004–2026") sort by
// value; text alphabetically. First click: largest/newest first for numbers and dates, A→Z for text.
// When a page shows only part of a long list (data-truncated), headings that the server can sort by
// (data-server-desc / data-server-asc) reload the page sorted by the server instead, so nothing is missed.
const UNITS = { B: 1, KB: 1024, MB: 1024 ** 2, GB: 1024 ** 3, TB: 1024 ** 4 };

function headerRow(table) {
  if (table.tHead && table.tHead.rows[0]) return table.tHead.rows[0];
  const first = table.rows[0];
  return first && first.querySelector("th") ? first : null;
}

function sortValue(cell) {
  if (!cell) return { kind: 2, v: "" };
  if (cell.dataset.sort !== undefined) {
    const n = Number(cell.dataset.sort);
    return Number.isNaN(n) ? { kind: 1, v: cell.dataset.sort.toLowerCase() } : { kind: 0, v: n };
  }
  const text = cell.textContent.replace(/\s+/g, " ").trim();
  let m = text.match(/^([\d.,]+)\s*(B|KB|MB|GB|TB)\b/);
  if (m) return { kind: 0, v: parseFloat(m[1].replace(/,/g, "")) * UNITS[m[2]] };
  if (/^\d{4}-\d{2}-\d{2}/.test(text)) return { kind: 1, v: text };
  m = text.match(/^(\d{4})\s*[–-]\s*(\d{4})$/) || text.match(/^(\d{4})$/);
  if (m) return { kind: 0, v: Number(m[2] || m[1]) * 10000 + Number(m[1]) };
  if (/^-?[\d,]+(\.\d+)?$/.test(text)) return { kind: 0, v: parseFloat(text.replace(/,/g, "")) };
  return { kind: 1, v: text.toLowerCase() };
}

function markSortable(root) {
  (root || document).querySelectorAll("table:not([data-nosort])").forEach((table) => {
    const head = headerRow(table);
    if (!head) return;
    [...head.cells].forEach((th) => {
      if (th.classList.contains("chk") || !th.textContent.trim() || th.dataset.nosort !== undefined) return;
      th.dataset.sortable = "";
      th.title = th.title || "Click to sort";
    });
    // Show the server's current order on headings that map to it.
    const sort = new URLSearchParams(location.search).get("sort");
    if (sort) {
      head.querySelectorAll("[data-server-desc], [data-server-asc]").forEach((th) => {
        if (th.dataset.serverDesc === sort) th.dataset.sorted = "desc";
        if (th.dataset.serverAsc === sort) th.dataset.sorted = "asc";
      });
    }
  });
}
document.addEventListener("DOMContentLoaded", () => markSortable());
document.body.addEventListener("htmx:afterSettle", (e) => markSortable(e.detail.elt));

document.addEventListener("click", (e) => {
  const th = e.target.closest("th[data-sortable]");
  if (!th || e.target.closest("input, button, a, select")) return;
  const table = th.closest("table");
  const head = headerRow(table);
  const col = [...head.cells].indexOf(th);
  const bodyRows = [...table.rows].filter((r) => r !== head && r.parentElement !== table.tHead);
  // Rows that belong to the row above (expanded details) move with it; rows that don't fill the
  // table (e.g. "Load more", "Nothing here") stay at the end.
  const units = [];
  const tail = [];
  for (const row of bodyRows) {
    if (row.classList.contains("detail") && units.length) units[units.length - 1].push(row);
    else if (row.cells.length < head.cells.length && row.cells.length <= 1) tail.push(row);
    else units.push([row]);
  }
  if (units.length < 2 && !table.dataset.truncated) return;
  const sample = units.map((u) => sortValue(u[0].cells[col])).find((v) => v.v !== "");
  const numeric = sample && sample.kind === 0;
  const isDate = sample && /^\d{4}-\d{2}-\d{2}/.test(String(sample.v));
  const dir = th.dataset.sorted ? (th.dataset.sorted === "desc" ? "asc" : "desc") : (numeric || isDate ? "desc" : "asc");

  const server = dir === "desc" ? th.dataset.serverDesc : th.dataset.serverAsc;
  if (table.dataset.truncated !== undefined && server) {
    const url = new URL(location.href);
    url.searchParams.set("sort", server);
    url.searchParams.delete("page");
    location.assign(url);
    return;
  }

  const sign = dir === "asc" ? 1 : -1;
  units.sort((a, b) => {
    const x = sortValue(a[0].cells[col]);
    const y = sortValue(b[0].cells[col]);
    if (x.kind !== y.kind) return x.kind - y.kind;  // numbers before text before empty
    return (x.v < y.v ? -1 : x.v > y.v ? 1 : 0) * sign;
  });
  const parent = bodyRows[0].parentElement;
  for (const unit of units) for (const row of unit) parent.append(row);
  for (const row of tail) parent.append(row);
  head.querySelectorAll("[data-sorted]").forEach((h) => { delete h.dataset.sorted; });
  th.dataset.sorted = dir;
});
