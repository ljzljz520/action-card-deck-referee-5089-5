/* 行动牌堆小牌堆实验台 · 前端逻辑（原生 JS，无依赖） */
"use strict";

const ZONE_LABEL = {
  draw: "牌库", discard: "弃牌堆", table: "桌面", exile: "移出游戏区",
};

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

function keyLabel(key) {
  if (key == null) return "牌面序列";
  if (key.startsWith("hand:")) return `手牌·${key.split(":")[1]}`;
  return ZONE_LABEL[key] || key;
}

const ZONE_CHROME = [
  ["zone-draw", "库", "牌库（抽牌堆）", "列表末尾为牌顶；仅在耗尽时洗回"],
  ["zone-discard", "弃", "弃牌堆", "耗尽洗回的唯一来源（均已结算）"],
  ["zone-exile", "移", "移出游戏区", "与弃置区独立，永不洗回"],
  ["zone-table", "桌", "桌面 · 在场", "公开区域"],
  ["zone-hand-P1", "P1", "玩家 P1 手牌", "仅持有人可见"],
  ["zone-hand-P2", "P2", "玩家 P2 手牌", "仅持有人可见"],
];

function initZones() {
  for (const [id, icon, title, hint] of ZONE_CHROME) {
    const el = $(id);
    el.innerHTML =
      `<div class="zone-head">
         <span class="zone-title"><span class="zone-icon zone-icon-badge">${esc(icon)}</span>${esc(title)}<span class="zone-hint">${esc(hint)}</span></span>
         <span class="count-badge">0 张</span>
       </div>
       <div class="zone-body"></div>`;
  }
}

let metaData = null;
let report = null;
let selectedIid = null;
let auditCollapsed = false;
let pendingDelta = null;
let deltaSeqs = new Set();
let migrationDismissed = false;

const $ = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* 非 JSON */ }
  if (!res.ok) {
    const err = new Error((data && data.error) || `HTTP ${res.status}`);
    err.data = data;
    throw err;
  }
  return data;
}

function toast(message, kind = "info") {
  const host = $("toast-host");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  host.appendChild(el);
  setTimeout(() => el.remove(), 4600);
}

function currentSpec() {
  return metaData.scenarios.find((s) => s.key === $("scenario-select").value) || metaData.scenarios[0];
}

/* ---------------- 渲染：顶栏与通知 ---------------- */

function renderPill() {
  const pill = $("invariant-pill");
  const text = $("invariant-text");
  if (!report) { text.textContent = "未连接"; return; }
  const inv = report.invariant;
  pill.classList.toggle("bad", !inv.ok);
  text.textContent = inv.ok
    ? `各区域合计 ${report.sum_zones}/${report.total_instances} 张 · 实例唯一 · 恒等成立`
    : `不变量失败：${inv.issues.join("；")}`;
  pill.title = inv.ok ? "每个实例恰好位于一个容器，各区域张数合计恒定" : inv.issues.join("\n");
  $("round-tag").textContent = `第 ${report.round_no} 轮 · ${report.phase}`;
}

function renderNotices() {
  const bar = $("notice-bar");
  const notices = report ? report.notices || [] : [];
  bar.innerHTML = notices.map((n) => `<div class="notice">${esc(n)}</div>`).join("");
}

/* ---------------- 渲染：区域与卡牌 ---------------- */

function faceCountMap() {
  const counts = {};
  if (!report) return counts;
  for (const row of report.container_map) {
    counts[row.face] = (counts[row.face] || 0) + 1;
  }
  return counts;
}

function cardChip(card, dupCounts) {
  const selected = card.iid === selectedIid;
  const dup = (dupCounts[card.face] || 0) > 1;
  return `<button type="button" class="card-chip${selected ? " selected" : ""}${dup ? " dup" : ""}"
    data-iid="${esc(card.iid)}" title="${esc(card.name)}（牌面 ${card.face}，实例 ${card.iid}）">
    <span class="chip-face">${card.face}</span>
    <span class="chip-body">
      <span class="chip-name">${esc(card.name)}</span>
      <span class="chip-iid">${esc(card.badge || card.iid)}</span>
    </span>
    ${dup ? `<span class="dup-tag">同名×${dupCounts[card.face]}</span>` : ""}
  </button>`;
}

function renderChipContainer(elId, view, dupCounts, emptyText) {
  const el = $(elId);
  const head = el.querySelector(".zone-head");
  const body = el.querySelector(".zone-body");
  if (!head || !body) return;
  head.querySelector(".count-badge").textContent = `${view.count} 张`;
  if (view.count === 0) {
    body.innerHTML = `<div class="zone-empty">${esc(emptyText)}</div>`;
    return;
  }
  body.innerHTML = `<div class="zone-cards">${view.cards.map((c) => cardChip(c, dupCounts)).join("")}</div>`;
}

function renderDrawZone(view, dupCounts) {
  const el = $("zone-draw");
  el.querySelector(".count-badge").textContent = `${view.count} 张`;
  const body = el.querySelector(".zone-body");
  if (view.count === 0) {
    body.innerHTML = `<div class="zone-empty">牌库为空——下次抽牌将触发弃牌洗回</div>`;
    return;
  }
  const top = view.cards[0];
  const layers = Math.min(view.count, 5);
  const backs = Array.from({ length: layers }, (_, i) =>
    `<div class="deck-back" style="transform: translate(${i * 3}px, ${-i * 2}px); z-index:${i}"></div>`).join("");
  body.innerHTML = `
    <div class="deck-stack" title="牌库共 ${view.count} 张；牌顶实例 ${esc(top.badge || top.iid)}">
      ${backs}<span class="deck-count">${view.count}</span>
    </div>
    <span class="deck-top-label">牌顶 ${esc(top.badge || top.iid)}<br>（展开下方核对表看全部实例）</span>`;
}

function renderZones() {
  if (!report) return;
  const dupCounts = faceCountMap();
  renderDrawZone(report.zones.draw, dupCounts);
  renderChipContainer("zone-discard", report.zones.discard, dupCounts, "弃牌堆为空");
  renderChipContainer("zone-table", report.zones.table, dupCounts, "桌面暂无在场牌");
  renderChipContainer("zone-exile", report.zones.exile, dupCounts, "移出游戏区为空（独立区域）");
  renderChipContainer("zone-hand-P1", report.zones.hands.P1, dupCounts, "P1 手牌为空");
  renderChipContainer("zone-hand-P2", report.zones.hands.P2, dupCounts, "P2 手牌为空");
}

/* ---------------- 渲染：操作区 ---------------- */

function selectedRow() {
  if (!selectedIid || !report) return null;
  return report.container_map.find((r) => r.iid === selectedIid) || null;
}

function renderOps() {
  const info = $("selected-info");
  const row = selectedRow();
  const discardBtn = $("discard-btn");
  const exileBtn = $("exile-btn");
  if (!row) {
    info.textContent = "未选择卡牌：点击手牌或桌面上的卡牌，再执行弃置 / 移出。";
    discardBtn.disabled = true;
    exileBtn.disabled = true;
    return;
  }
  const movable = row.key.startsWith("hand:") || row.key === "table";
  info.innerHTML =
    `已选 <strong>牌面 ${row.face} · ${esc(row.name)}</strong> ` +
    `<code class="iid-mono">${esc(row.badge || row.iid)}</code><br>` +
    `当前容器：<span class="sel-path">${esc(row.container_label)}${row.player ? "（" + esc(row.player) + "）" : ""}</span>` +
    (movable ? "" : "　<span class='muted'>（该容器的牌不能直接弃置/移出）</span>");
  discardBtn.disabled = !movable;
  exileBtn.disabled = !movable;
}

/* ---------------- 渲染：流转清单 ---------------- */

function flowHtml(entry) {
  return `<span class="log-flow">${esc(keyLabel(entry.from_key))}<span class="arrow">→</span>${esc(keyLabel(entry.to_key))}</span>`;
}

function traceHtml(entry) {
  if (entry.kind !== "reshuffle" || !entry.detail || !entry.detail.picks) return "";
  const d = entry.detail;
  const picks = JSON.stringify(d.picks || []);
  const result = (d.result || []).map((i) => esc(i)).join(" → ");
  return `<details class="log-trace" style="margin-top:3px">
    <summary class="muted" style="cursor:pointer;font-size:11px">有界随机轨迹（${esc(d.rng || "")}）</summary>
    <pre style="white-space:pre-wrap;margin:4px 0 0;font-size:10.5px;color:#93b3a4">picks=${esc(picks)}
result=${result}</pre>
  </details>`;
}

function renderLedger() {
  const body = $("ledger-body");
  const hideSetup = $("hide-setup").checked;
  const entries = (report?.ledger || []).filter((e) => !(hideSetup && e.kind === "setup"));
  if (!entries.length) {
    body.innerHTML = `<div class="zone-empty">暂无流转记录</div>`;
    return;
  }
  body.innerHTML = entries.map((e) => {
    const card = e.iid
      ? `<span class="log-card">${e.face ?? ""} ${esc(e.name || "")} <code>${esc(e.badge || e.iid)}</code></span>`
      : `<span class="muted">（汇总事件）</span>`;
    const visClass = { public: "vis-public", private: "vis-private", secret: "vis-secret", system: "vis-system" }[e.visibility] || "vis-system";
    const justAdded = deltaSeqs.has(e.seq) ? " just-added" : "";
    return `<div class="log-entry kind-${esc(e.kind)}${justAdded}" data-seq="${e.seq}">
      <div class="log-line1">
        <span class="log-order">${e.round_no}-${e.order_in_round}</span>
        <span class="kind-tag tag-${esc(e.kind)}">${esc(e.phase)}·${esc(e.kind)}</span>
        ${card}
        ${justAdded ? '<span class="new-tag">本次新增</span>' : ""}
      </div>
      ${flowHtml(e)}
      <div class="log-meta">
        <span class="vis-dot ${visClass}"></span>玩家：${esc(e.player || "—")}　｜　公开时点：${esc(e.reveal)}
      </div>
      <div class="log-meta log-reason">原因：${esc(e.reason)}</div>
      ${traceHtml(e)}
    </div>`;
  }).join("");
  body.scrollTop = body.scrollHeight;
}

/* ---------------- 渲染：清单前后差别（ledger delta） ---------------- */

function identityStatusTag(detail) {
  const status = detail && detail.identity_status;
  if (!status) return "";
  if (status === "undetermined") {
    return `<span class="id-tag id-undetermined" title="证据不足，实例未定；候选见迁移报告">实例未定</span>`;
  }
  if (status === "resolved" || status === "inferred-zone") {
    return `<span class="id-tag id-${esc(status)}">${status === "resolved" ? "实例已追踪" : "占区推断"}</span>`;
  }
  return `<span class="id-tag">${esc(status)}</span>`;
}

function renderDelta() {
  const panel = $("ledger-delta");
  if (!pendingDelta) {
    panel.hidden = true;
    panel.innerHTML = "";
    deltaSeqs = new Set();
    return;
  }
  const d = pendingDelta;
  deltaSeqs = new Set((d.added || []).map((e) => e.seq));
  const flows = d.card_flows || [];
  const summaryEntries = (d.added || []).filter((e) => !e.iid);
  const rows = flows.map((f) => `
    <div class="delta-row">
      <span class="delta-seq">#${f.seq}</span>
      <code class="iid-mono">${esc(f.badge || f.iid)}</code>
      <span class="log-flow">${esc(keyLabel(f.from_key))}<span class="arrow">→</span>${esc(keyLabel(f.to_key))}</span>
      <span class="kind-tag tag-${esc(f.kind)}">${esc(f.kind)}</span>
      ${identityStatusTag(f.detail)}
    </div>`).join("");
  const summ = summaryEntries.map((e) => `
    <div class="delta-row delta-summary-row">
      <span class="delta-seq">#${e.seq}</span>
      <span class="kind-tag tag-${esc(e.kind)}">${esc(e.phase)}·${esc(e.kind)}</span>
      <span class="muted">${esc(e.reason || "")}</span>
    </div>`).join("");
  panel.hidden = false;
  panel.innerHTML = `
    <div class="delta-head">
      <strong>流转清单前后差别</strong>
      <span class="delta-seq-range">seq ${d.before_seq} → ${d.after_seq} ｜ 新增 ${d.added_count} 条（逐牌 ${flows.length} 条${summaryEntries.length ? ` · 汇总 ${summaryEntries.length} 条` : ""}）</span>
    </div>
    <div class="delta-rows">${rows || '<div class="zone-empty">本次操作没有逐牌流转条目</div>'}${summ}</div>`;
}

/* ---------------- 渲染：审计表 ---------------- */

function renderAudit() {
  const body = $("audit-body");
  if (!report) return;
  const counts = report.counts;
  const summary = `
    <div class="audit-summary">
      <span>牌库 <b>${counts.draw ?? 0}</b></span>
      <span>弃牌 <b>${counts.discard ?? 0}</b></span>
      <span>桌面 <b>${counts.table ?? 0}</b></span>
      <span>移出游戏 <b>${counts.exile ?? 0}</b></span>
      <span>P1 手牌 <b>${counts["hand:P1"] ?? 0}</b></span>
      <span>P2 手牌 <b>${counts["hand:P2"] ?? 0}</b></span>
      <span>合计 <b>${report.sum_zones}</b> / 实例 <b>${report.total_instances}</b></span>
    </div>`;
  const rows = report.container_map.map((r) => `
    <tr>
      <td class="iid-mono">${esc(r.badge || r.iid)}</td>
      <td>${r.face}</td>
      <td>${esc(r.name)}</td>
      <td><span class="zone-chip z-${esc(r.zone)}">${esc(r.container_label)}${r.player ? "·" + esc(r.player) : ""}</span></td>
      <td class="iid-mono">#${r.position}</td>
    </tr>`).join("");
  body.innerHTML = summary +
    `<table class="audit-table"><thead><tr><th>实例</th><th>牌面</th><th>名称</th><th>所在容器</th><th>容器内位置</th></tr></thead>
     <tbody>${rows}</tbody></table>`;
  body.classList.toggle("collapsed", auditCollapsed);
  $("audit-toggle").textContent = auditCollapsed ? "展开" : "折叠";
}

/* ---------------- 渲染：旧版迁移报告（双标识 / 双口径对照 / 溯源） ---------------- */

function statusBadge(status) {
  const map = {
    resolved: ["ok", "唯一恢复"],
    "inferred-zone": ["zone", "占区推断"],
    undetermined: ["und", "显式未定"],
  };
  const [cls, label] = map[status] || ["muted", status || "—"];
  return `<span class="res-badge res-${cls}">${esc(label)}</span>`;
}

function renderMigration() {
  const section = $("migration-section");
  const m = report ? report.migration : null;
  if (!m || migrationDismissed) {
    section.hidden = true;
    return;
  }
  section.hidden = false;
  $("migration-badge").textContent = `${m.source_format} → ${m.target_format} · ${m.converter}`;
  const s = m.source || {};
  const att = m.attribution || {};
  const sum = att.summary || {};
  const physicalCount = (s.print_order || []).length || s.slot_count || "—";

  const strategyCards = Object.entries(att.strategies || {}).map(([key, st]) => `
    <div class="strat-card strat-${esc(key)}">
      <div class="strat-label">${esc(st.label)}</div>
      <div class="strat-counts">
        <span class="strat-resolved">已恢复 ${st.resolved}</span>
        ${st.undetermined ? `<span class="strat-und">未定 ${st.undetermined}</span>` : ""}
        <span class="muted">槽位 ${(st.rows || []).length}</span>
      </div>
    </div>`).join("");

  const riskBanners = (att.swap_risks || []).map((r) => `
    <div class="risk-banner">
      <strong>交换风险 · 牌种 F${String(r.face).padStart(2, "0")}（${esc(r.player)}）</strong>
      <span>${esc(r.detail)}</span>
      <code class="iid-mono">占区口径 ${esc(r.zone_iid)} ↔ 历史回放 ${esc(r.history_iid)}</code>
    </div>`).join("");

  const pairBlocks = (att.pair_diffs || []).map((pd) => {
    const rows = pd.slots.map((sl) => {
      const diverge = !sl.zone_history_agree;
      return `<tr class="${diverge ? "diverge-row" : ""}">
        <td class="legacy-field">${esc(sl.raw_path)}<br><span class="muted">${esc(keyLabel(sl.key))}${sl.player ? "·" + esc(sl.player) : ""} · 位置 #${sl.position}</span></td>
        <td><code class="iid-mono">${esc(sl.zone_iid || "—")}</code> ${statusBadge(sl.zone_status)}</td>
        <td><code class="iid-mono">${esc(sl.history_iid || "—")}</code> ${statusBadge(sl.history_status)}</td>
        <td><code class="iid-mono">${esc(sl.evidence_iid || "—")}</code> ${statusBadge(sl.evidence_status)}</td>
        <td>${diverge ? '<span class="diverge-flag">口径分歧</span>' : '<span class="agree-flag">一致</span>'}</td>
      </tr>`;
    }).join("");
    return `<details class="pair-block" open>
      <summary><strong>重印牌 F${String(pd.face).padStart(2, "0")} · ${esc(pd.name)}</strong>
        ｜ ${pd.copies} 张重复印刷
        ${pd.zone_history_diverges ? '<span class="diverge-flag">占区 vs 历史存在分歧</span>' : '<span class="agree-flag">两口径一致</span>'}
      </summary>
      <div class="table-scroll">
      <table class="mig-table pair-table">
        <thead><tr><th>旧档槽位 / 原字段</th><th>① 占区识别</th><th>② 抽牌历史恢复</th><th>融合证据（生产采用）</th><th>对照</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      </div>
    </details>`;
  }).join("");

  const unresolvedRows = (m.unresolved || []).map((p) => `
    <tr class="und-row">
      <td><code class="iid-mono">${esc(p.iid || "（暂缺）")}</code><br>${statusBadge(p.resolution)}</td>
      <td>F${String(p.legacy_serial).padStart(2, "0")} · ${esc(p.name)}</td>
      <td class="legacy-field"><code>${esc(p.legacy_field)}</code></td>
      <td>${esc(keyLabel(p.key))}${p.player ? "·" + esc(p.player) : ""} #${p.position}</td>
      <td>${(p.candidates || []).map((c) => `<span class="cand-chip">${esc(c)}</span>`).join("") || "—"}</td>
      <td class="evidence-cell">${esc(p.fusion || "")}<br><span class="muted">${(p.evidence || []).map(esc).join("；")}</span></td>
    </tr>`).join("");

  const auditRows = (m.source_audit || []).map((a) => `
    <tr class="${a.status === "undetermined" ? "und-row" : ""}">
      <td><code class="iid-mono">${esc(a.iid || "（未定）")}</code></td>
      <td>F${String(a.serial).padStart(2, "0")} · ${esc(a.name)}</td>
      <td>${esc(a.container_label)}${a.player ? "·" + esc(a.player) : ""}</td>
      <td>${statusBadge(a.status)}</td>
      <td>${esc(a.source_kind)}</td>
      <td class="source-cell">${a.draw_source ? esc(a.draw_source) : '<span class="muted">—</span>'}</td>
      <td class="source-cell">${a.discard_source ? esc(a.discard_source) : '<span class="muted">—</span>'}</td>
      <td class="evidence-cell"><details><summary class="muted">链路 ${(a.source_chain || []).length} 步</summary>${(a.source_chain || []).map((c) => `<div class="chain-step">${esc(c)}</div>`).join("") || "—"}</details></td>
    </tr>`).join("");

  const provRows = (m.provenance || []).map((p) => `
    <tr class="${p.resolution === "undetermined" ? "und-row" : ""}">
      <td><code class="iid-mono">${esc(p.iid || "（未定）")}</code></td>
      <td>F${String(p.face).padStart(2, "0")} · ${esc(p.name)} <span class="muted">#印刷${p.print_index ?? "?"}</span></td>
      <td>旧序号 <b>${p.legacy_serial}</b></td>
      <td class="legacy-field"><code>${esc(p.legacy_field)}</code></td>
      <td>${esc(keyLabel(p.key))}${p.player ? "·" + esc(p.player) : ""} #${p.position}</td>
      <td>${statusBadge(p.resolution)}</td>
      <td>${(p.candidates || []).map((c) => `<span class="cand-chip">${esc(c)}</span>`).join("") || '<span class="muted">唯一</span>'}</td>
    </tr>`).join("");

  const fieldRows = (m.field_map || []).map((f) => `
    <tr>
      <td class="legacy-field">${esc(f.legacy_path)}</td>
      <td class="legacy-field">${esc(f.target_path)}</td>
      <td>${esc(f.transform)}</td>
      <td class="muted">${esc(f.note)}</td>
    </tr>`).join("");

  $("migration-body").innerHTML = `
    <div class="mig-overview">
      <div class="mig-stat"><span>旧档标题</span><b>${esc(m.title)}</b></div>
      <div class="mig-stat"><span>格式识别</span><b>${esc(m.source_format)}${s.format && s.format !== m.source_format ? "（" + esc(s.format) + "）" : ""}</b></div>
      <div class="mig-stat"><span>牌槽 / 物理牌</span><b>${s.slot_count ?? "—"} / ${physicalCount}</b></div>
      <div class="mig-stat"><span>历史事件 / 布置</span><b>${s.event_count ?? "—"} / ${s.placement_count ?? "—"}</b></div>
      <div class="mig-stat"><span>旧种子</span><b>${esc(s.seed ?? "—")}</b></div>
      <div class="mig-stat"><span>印刷序列 print_order</span><b class="print-order">[${(s.print_order || []).join(", ")}]</b></div>
    </div>
    <div class="holder-integrity ${sum.holder_integrity ? "ok" : "bad"}">
      <strong>持有人完整性：${sum.holder_integrity ? "通过" : "异常"}</strong>
      <span>${esc(sum.holder_integrity_note || "")}</span>
      <span class="muted">占区口径误配 ${sum.zone_misassignments_vs_history ?? 0} 槽 ｜ 未定 ${sum.undetermined_slots ?? 0} 槽 ｜ 无法回放事件 ${(sum.unplayable_events || []).join("、") || "无"}</span>
    </div>
    <h3 class="mig-h">两种归属方法在重印牌处的表现对比</h3>
    <div class="strat-cards">${strategyCards}</div>
    ${riskBanners}
    ${pairBlocks || '<div class="zone-empty">本旧档没有重复印刷牌，无需归属对照。</div>'}
    ${m.unresolved && m.unresolved.length ? `
      <h3 class="mig-h und-h">证据不足 · 显式未定（${m.unresolved.length} 槽）——只挂候选，不交换私人持有者</h3>
      <div class="table-scroll"><table class="mig-table und-table"><thead><tr><th>临时双标识</th><th>牌种</th><th>旧字段路径</th><th>旧档槽位（持有人原样保留）</th><th>候选实例</th><th>证据与处置</th></tr></thead>
      <tbody>${unresolvedRows}</tbody></table></div>` : ""}
    <h3 class="mig-h">洗牌前一手 · 逐张比较弃牌来源与摸牌来源</h3>
    <div class="table-scroll"><table class="mig-table source-table"><thead><tr><th>实例</th><th>牌种</th><th>当前容器</th><th>判定</th><th>来源类型</th><th>摸牌来源</th><th>弃牌来源</th><th>证据链路</th></tr></thead>
      <tbody>${auditRows}</tbody></table></div>
    <h3 class="mig-h">双标识溯源：新实例 ↔ 旧序号 / 原字段</h3>
    <div class="table-scroll"><table class="mig-table prov-table"><thead><tr><th>稳定实例 iid</th><th>牌种 / 名称</th><th>旧牌面序号</th><th>旧字段对应</th><th>迁移后槽位</th><th>判定</th><th>候选</th></tr></thead>
      <tbody>${provRows}</tbody></table></div>
    <h3 class="mig-h">版本识别与字段转换映射（可追到原字段）</h3>
    <div class="table-scroll"><table class="mig-table field-table"><thead><tr><th>旧字段 / 格式</th><th>新字段</th><th>转换</th><th>说明</th></tr></thead>
      <tbody>${fieldRows}</tbody></table></div>`;
}

/* ---------------- 渲染：恒等复核检查点 ---------------- */

const VERIFY_ZONE_KEYS = [
  ["draw", "牌库"], ["discard", "弃牌"], ["table", "桌面"], ["exile", "移出"],
  ["hand:P1", "P1手牌"], ["hand:P2", "P2手牌"],
];

function renderVerify(data) {
  const body = $("verify-body");
  body.hidden = false;
  const cps = data.checkpoints || [];
  const head = VERIFY_ZONE_KEYS.map(([, label]) => `<th>${label}</th>`).join("");
  const rows = cps.map((cp) => {
    const tds = VERIFY_ZONE_KEYS.map(([k]) => `<td>${cp.counts[k] ?? 0}</td>`).join("");
    const marker = (cp.reshuffle_seqs || []).length
      ? `<span class="cp-shuffle">洗回 #${cp.reshuffle_seqs.join(",#")}</span>` : "";
    const stop = cp.stage === "停止" ? " cp-stop" : "";
    return `<tr class="cp-row${stop}">
      <td>${cp.index}</td>
      <td>${esc(cp.stage)}${marker}</td>
      ${tds}
      <td><b>${cp.sum_zones}</b></td>
      <td>${cp.invariant_ok ? '<span class="res-badge res-ok">恒定</span>' : '<span class="res-badge res-und">破坏</span>'}</td>
      <td class="cp-detail">${esc(cp.detail || "")}${(cp.issues || []).length ? `<br><span class="run-err">${esc(cp.issues.join("；"))}</span>` : ""}</td>
    </tr>`;
  }).join("");
  body.innerHTML = `
    <div class="verify-summary">
      <span><b>${esc(data.title || data.scenario)}</b>（${esc(data.scenario)} · ${esc(data.rng)}${data.seed != null ? " seed=" + data.seed : ""}）</span>
      <span>检查点 <b>${cps.length}</b> 个</span>
      <span>洗牌触发 <b>${data.reshuffle_count}</b> 次</span>
      <span class="${data.invariants_constant_every_step ? "verify-ok" : "verify-bad"}">
        每步合计恒定：${data.invariants_constant_every_step ? "是 ✓" : "否 ✗"}（总数 ${data.total_instances}）
      </span>
      ${data.error ? `<span class="verify-error">脚本停止：${esc(data.error)}</span>` : '<span class="verify-ok">脚本全程无耗尽错误</span>'}
    </div>
    <div class="verify-table-wrap"><table class="mig-table verify-table">
      <thead><tr><th>#</th><th>阶段</th>${head}<th>合计</th><th>恒等</th><th>说明</th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>`;
}

async function runVerify() {
  const btn = $("verify-btn");
  btn.disabled = true;
  const oldText = btn.textContent;
  btn.textContent = "复核中…";
  try {
    const data = await api("/api/verify", {
      method: "POST",
      body: JSON.stringify({ scenario: $("scenario-select").value }),
    });
    renderVerify(data);
    if (data.invariants_constant_every_step) {
      toast(`恒等复核通过：${data.checkpoints.length} 个检查点各区域合计均为 ${data.total_instances} 张`, "ok");
    } else {
      toast("恒等复核发现合计不一致，请看检查表", "error");
    }
  } catch (err) {
    $("verify-body").hidden = false;
    $("verify-body").innerHTML = `<div class="notice error">恒等复核失败：${esc(err.message)}</div>`;
    toast(`恒等复核失败：${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = oldText;
  }
}

function renderAll() {
  renderPill();
  renderNotices();
  renderZones();
  renderOps();
  renderDelta();
  renderLedger();
  renderAudit();
  renderMigration();
}

/* ---------------- 会话动作 ---------------- */

async function openSession() {
  const spec = currentSpec();
  const seedRaw = parseInt($("seed-input").value, 10);
  try {
    report = await api("/api/sessions", {
      method: "POST",
      body: JSON.stringify({ scenario: spec.key, seed: Number.isFinite(seedRaw) ? seedRaw : spec.seed }),
    });
    selectedIid = null;
    pendingDelta = null;
    migrationDismissed = false;
    renderAll();
  } catch (err) {
    toast(`打开小牌堆失败：${err.message}`, "error");
  }
}

async function postAction(body) {
  if (!report) return;
  try {
    report = await api(`/api/sessions/${report.session_id}/action`, {
      method: "POST",
      body: JSON.stringify(body),
    });
    pendingDelta = report.ledger_delta || null;
    renderAll();
  } catch (err) {
    if (err.data && err.data.report) {
      report = err.data.report;
      pendingDelta = (err.data.report.ledger_delta || null);
      renderAll();
    }
    toast(err.message, "error");
  }
}

async function runDemoScript() {
  if (!report) return;
  const spec = currentSpec();
  try {
    report = await api(`/api/sessions/${report.session_id}/script`, {
      method: "POST",
      body: JSON.stringify({ steps: spec.steps }),
    });
    pendingDelta = report.ledger_delta || null;
    renderAll();
    toast("演练脚本执行完成，流转清单已更新", "ok");
  } catch (err) {
    if (err.data && err.data.report) {
      report = err.data.report;
      pendingDelta = (err.data.report.ledger_delta || null);
      renderAll();
    }
    toast(`脚本停止：${err.message}`, "error");
  }
}

async function loadSavePayload(payload, { scrollMigration = true } = {}) {
  try {
    report = await api("/api/load", { method: "POST", body: JSON.stringify({ save: payload }) });
    selectedIid = null;
    pendingDelta = null;
    migrationDismissed = false;
    if (report.seed != null) $("seed-input").value = report.seed;
    renderAll();
    if (scrollMigration && report.migration) {
      $("migration-section").scrollIntoView({ behavior: "smooth", block: "start" });
      toast("旧版 v0 小牌堆已按正常读取入口迁移：双标识、归属对照与原字段映射见迁移报告", "ok");
    } else {
      toast("存档已读取并载入虚拟桌面", "ok");
    }
  } catch (err) {
    toast(`读取存档失败：${err.message}`, "error");
  }
}

async function loadLegacySample(name) {
  if (!name) { toast("请先选择一个旧版样例", "error"); return; }
  try {
    const payload = await api(`/api/legacy-samples/${encodeURIComponent(name)}`);
    await loadSavePayload(payload);
  } catch (err) {
    toast(`旧档样例读取失败：${err.message}`, "error");
  }
}

async function populateLegacySamples() {
  const select = $("legacy-sample-select");
  const fallback = [
    { name: "actiondeck-project-v0-pre-reshuffle.json", title: "旧档：洗牌前一手（重印归属对照）" },
    { name: "actiondeck-project-v0-ambiguous-private.json", title: "旧档：证据不足·私人手牌（显式未定）" },
  ];
  let samples = fallback;
  try {
    const data = await api("/api/legacy-samples");
    if (Array.isArray(data.samples) && data.samples.length) samples = data.samples;
  } catch (_) { /* 旧后端或缺目录时用内置两条 */ }
  select.innerHTML = samples.map((s) =>
    `<option value="${esc(s.name)}">${esc(s.title || s.name)}</option>`).join("");
}

async function downloadSave() {
  if (!report) return;
  try {
    const res = await fetch(`/api/sessions/${report.session_id}/save`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `actiondeck-save-${report.scenario}-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    toast("核验存档已保存：含原始牌序、重复印刷牌实例与持有人清单", "ok");
  } catch (err) {
    toast(`保存失败：${err.message}`, "error");
  }
}

/* ---------------- 并排核对 ---------------- */

function syncCompareInputs() {
  const axis = $("axis-select").value;
  const d = currentSpec().compare_defaults;
  const a = $("a-value"), b = $("b-value");
  if (axis === "seed") {
    a.value = d.seed_a; b.value = d.seed_b;
    a.disabled = false; b.disabled = false;
  } else if (axis === "draw_n") {
    a.value = d.draw_n_a; b.value = d.draw_n_b;
    a.disabled = false; b.disabled = false;
  } else {
    a.value = ""; b.value = "";
    a.disabled = true; b.disabled = true;
  }
}

function compactEntry(e) {
  if (!e) return `<div class="cmp-empty">（无对应条目）</div>`;
  const card = e.iid ? `${e.face ?? ""} ${esc(e.name || "")} <code class="iid-mono">${esc(e.badge || e.iid)}</code>` : "汇总事件";
  return `<div class="cmp-top">
      <span class="log-order">${e.round_no}-${e.order_in_round}</span>
      <span class="kind-tag tag-${esc(e.kind)}">${esc(e.phase)}</span>
      <span class="log-card">${card}</span>
    </div>
    <div class="cmp-flow">${esc(keyLabel(e.from_key))} → ${esc(keyLabel(e.to_key))}</div>
    <div class="log-meta">${esc(e.player || "—")} · ${esc(e.reveal)}</div>
    <div class="log-reason" style="font-size:11px">${esc(e.reason)}</div>`;
}

function runSummary(run) {
  return `合计 ${run.sum_zones}/${run.total_instances} 张` +
    (run.run_error ? ` <span class="run-err">！${esc(run.run_error)}</span>` : "");
}

function renderCompare(data) {
  $("compare-axis-label").textContent = data.axis_label;
  const diffRows = data.location_diff.map((d) => `
    <tr>
      <td class="iid-mono">${esc(d.badge || d.iid)}</td>
      <td>${d.face}</td><td>${esc(d.name)}</td>
      <td class="${d.changed ? "changed" : ""}">${esc(d.a_label || d.a || "—")}${d.a_position != null ? ` #${d.a_position}` : ""}</td>
      <td class="${d.changed ? "changed" : d.order_changed ? "order-changed" : ""}">${esc(d.b_label || d.b || "—")}${d.b_position != null ? ` #${d.b_position}` : ""}</td>
    </tr>`).join("");

  const mismatchRows = data.alignment.filter((r) => !r.match).length;
  const changedCards = data.location_diff.filter((d) => d.changed).map((d) => d.badge);
  const hasAbsorb = (data.b.ledger || []).some((e) => e.kind === "whole-pending-absorb");
  let contextHint = "";
  if (data.axis === "strategy" && !hasAbsorb && changedCards.length === 0) {
    const lab = metaData && metaData.scenarios.find((s) => s.key === "strategy_lab");
    const labTitle = lab ? lab.title : "分阶段 vs 整次事务";
    contextHint = `<div class="compare-note info">当前场景的脚本顺序是「先弃置、后抽牌」，洗牌触发时弃牌均已结算，两种结算边界终局相同、仅台账措辞不同。要查看整次事务把本次尚未结算的牌吸回牌库的越界差异，请把左上角场景切换到「${esc(labTitle)}」，再以「结算边界」轴运行核对。</div>`;
  }
  const notes = [...(data.a.notices || []), ...(data.b.notices || [])]
    .map((n) => {
      const warn = /尚未结算|停止|失败|越界/.test(n);
      return `<div class="compare-note${warn ? "" : " info"}">${esc(n)}</div>`;
    }).join("");

  $("compare-result").innerHTML = `
    <div class="compare-heads">
      <div class="compare-col-head col-a"><span>运行 A（基线）</span><span>${runSummary(data.a)}</span></div>
      <div class="compare-col-head col-b"><span>运行 B（仅改一处输入）</span><span>${runSummary(data.b)}</span></div>
    </div>
    <div class="compare-pairs">
      ${data.alignment.map((row) => `
        <div class="cmp-cell ${row.match ? "match" : "mismatch"}">${compactEntry(row.a)}</div>
        <div class="cmp-cell ${row.match ? "match" : "mismatch"}">${compactEntry(row.b)}</div>
      `).join("")}
    </div>
    <div class="compare-diff">
      <h3>逐牌容器对照差异 ｜ 清单对齐 ${data.alignment.length} 行，签名不同 ${mismatchRows} 行；容器归属变化：${changedCards.length ? esc(changedCards.join("、")) : "无（仅容器内次序/清单措辞不同）"}</h3>
      <table class="diff-table"><thead><tr><th>实例</th><th>牌面</th><th>名称</th><th>A 容器+位置</th><th>B 容器+位置</th></tr></thead>
      <tbody>${diffRows}</tbody></table>
      <div class="compare-notes">${contextHint}${notes}</div>
    </div>`;
}

async function runCompare() {
  const axis = $("axis-select").value;
  const body = { scenario: $("scenario-select").value, axis };
  if (axis !== "strategy") {
    body.a_value = parseInt($("a-value").value, 10);
    body.b_value = parseInt($("b-value").value, 10);
  }
  $("compare-section").hidden = false;
  $("compare-result").innerHTML = `<div class="zone-empty">正在并行执行两份小牌堆…</div>`;
  try {
    const data = await api("/api/compare", { method: "POST", body: JSON.stringify(body) });
    renderCompare(data);
    $("compare-section").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (err) {
    $("compare-result").innerHTML = `<div class="notice error">核对失败：${esc(err.message)}</div>`;
    toast(`并排核对失败：${err.message}`, "error");
  }
}

/* ---------------- 事件绑定与启动 ---------------- */

function bindEvents() {
  $("scenario-select").addEventListener("change", () => {
    $("seed-input").value = currentSpec().seed;
    syncCompareInputs();
  });
  $("open-btn").addEventListener("click", openSession);
  $("demo-btn").addEventListener("click", runDemoScript);
  $("save-btn").addEventListener("click", downloadSave);
  $("load-btn").addEventListener("click", () => $("file-input").click());
  $("sample-save-btn").addEventListener("click", () => loadSavePayload([7, 7, 1, 3, 1]));
  $("file-input").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (!file) return;
    try {
      const parsed = JSON.parse(await file.text());
      await loadSavePayload(parsed);
    } catch (err) {
      toast(`存档解析失败：${err.message}`, "error");
    }
  });

  document.querySelector(".table-area").addEventListener("click", (e) => {
    const chip = e.target.closest("button.card-chip[data-iid]");
    if (!chip) return;
    selectedIid = chip.dataset.iid;
    renderZones();
    renderOps();
  });

  $("discard-btn").addEventListener("click", () => {
    const row = selectedRow();
    if (!row) return;
    postAction({ action: "discard", iid: row.iid, player: $("player-select").value });
  });
  $("exile-btn").addEventListener("click", () => {
    const row = selectedRow();
    if (!row) return;
    postAction({ action: "exile", iid: row.iid, player: $("player-select").value });
  });
  $("draw1-btn").addEventListener("click", () =>
    postAction({ action: "draw", player: $("player-select").value, n: 1 }));
  $("draw3-btn").addEventListener("click", () =>
    postAction({ action: "draw", player: $("player-select").value, n: 3 }));

  $("hide-setup").addEventListener("change", renderLedger);
  $("audit-toggle").addEventListener("click", () => {
    auditCollapsed = !auditCollapsed;
    renderAudit();
  });

  $("compare-btn").addEventListener("click", () => {
    syncCompareInputs();
    runCompare();
  });
  $("compare-close").addEventListener("click", () => { $("compare-section").hidden = true; });
  $("axis-select").addEventListener("change", syncCompareInputs);
  $("compare-run").addEventListener("click", runCompare);

  $("legacy-load-btn").addEventListener("click", () =>
    loadLegacySample($("legacy-sample-select").value));
  $("verify-btn").addEventListener("click", runVerify);
  $("migration-close").addEventListener("click", () => {
    migrationDismissed = true;
    $("migration-section").hidden = true;
  });

  // 支持把存档 JSON 直接拖进窗口读取
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", async (e) => {
    e.preventDefault();
    const file = e.dataTransfer.files && e.dataTransfer.files[0];
    if (!file || !/\.json$/i.test(file.name)) { toast("请拖入 .json 存档文件", "error"); return; }
    try {
      await loadSavePayload(JSON.parse(await file.text()));
    } catch (err) {
      toast(`存档解析失败：${err.message}`, "error");
    }
  });
}

async function init() {
  try {
    metaData = await api("/api/meta");
    const select = $("scenario-select");
    select.innerHTML = metaData.scenarios
      .map((s) => `<option value="${esc(s.key)}">${esc(s.title)}</option>`).join("");
    select.value = metaData.default_scenario;
    $("seed-input").value = currentSpec().seed;
    syncCompareInputs();
    initZones();
    bindEvents();
    populateLegacySamples();
    await openSession();
  } catch (err) {
    $("invariant-text").textContent = "后端连接失败";
    toast(`初始化失败：${err.message}（请先运行 python3 run_app.py）`, "error",);
  }
}

document.addEventListener("DOMContentLoaded", init);
