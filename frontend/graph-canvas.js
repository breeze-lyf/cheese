/* ===== 芝士 · Interactive Business Graph & Mindmap Canvas (m20) =====
 * Zero-dependency, Apple Freeform / Whimsical / XMind-grade interactive canvas.
 * Supports:
 *  - Mode 1: 因果流 (Topological Layered DAG with port-to-port Bézier arrows & edge labels)
 *  - Mode 2: 思维导图 (Organic Mindmap tree rooted at meeting title -> category branches -> leaves)
 *  - Pan (drag), Zoom (wheel / +/-), Auto-Fit-to-Viewport, Causal Path Highlighting
 */
(function (global) {
  "use strict";

  const STAGE_META = {
    pain:     { rank: 0, order: 0, label: "客户痛点", short: "痛点", color: "#FF3B30", soft: "rgba(255,59,48,0.10)", branch: "痛点与根因" },
    cause:    { rank: 0, order: 1, label: "深层根因", short: "根因", color: "#FF9500", soft: "rgba(255,149,0,0.12)", branch: "痛点与根因" },
    ai_entry: { rank: 1, order: 0, label: "AI 切入点", short: "AI 切入", color: "#0071E3", soft: "rgba(0,113,227,0.10)", branch: "AI 切入方案" },
    input:    { rank: 1, order: 1, label: "数据与输入", short: "输入", color: "#5856D6", soft: "rgba(88,86,214,0.10)", branch: "AI 切入方案" },
    process:  { rank: 2, order: 0, label: "落地流程", short: "流程", color: "#0D9488", soft: "rgba(13,148,136,0.10)", branch: "流程与价值" },
    outcome:  { rank: 2, order: 1, label: "业务价值", short: "价值", color: "#1B873F", soft: "rgba(52,199,89,0.13)", branch: "流程与价值" },
  };

  function metaOf(kind) {
    return STAGE_META[kind] || STAGE_META.ai_entry;
  }

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function inferEdgeLabel(fromKind, toKind) {
    if (fromKind === "pain" && toKind === "cause") return "源于";
    if ((fromKind === "pain" || fromKind === "cause") && (toKind === "ai_entry" || toKind === "input")) return "切入";
    if ((fromKind === "ai_entry" || fromKind === "input") && toKind === "process") return "驱动";
    if (toKind === "outcome") return "产出";
    return "关联";
  }

  class BusinessGraphCanvas {
    constructor(frameEl, opts) {
      this.frame = frameEl;
      this.opts = opts || {};
      this.mode = "flow"; // "flow" | "mindmap"
      this.scale = 1;
      this.tx = 0;
      this.ty = 0;
      this.dragging = false;
      this.dragStart = null;
      this.selectedId = null;
      this.lastData = null;
      this._bound = false;
      this._ensureChrome();
    }

    _ensureChrome() {
      if (this._bound) return;
      this._bound = true;
      this.frame.innerHTML = `
        <div class="gc-viewport" id="gc-viewport">
          <div class="gc-world" id="gc-world">
            <svg class="gc-svg" id="gc-svg" aria-hidden="true"></svg>
            <div class="gc-nodes" id="gc-nodes"></div>
          </div>
        </div>
        <div class="gc-empty" id="gc-empty" hidden>
          <div class="gc-empty-ico">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="5" cy="12" r="2.5"/><circle cx="19" cy="6" r="2.5"/><circle cx="19" cy="18" r="2.5"/><path d="M7.5 11.2L16.5 7M7.5 12.8L16.5 17"/></svg>
          </div>
          <div class="gc-empty-t">对话开始后，自动生成业务因果图谱</div>
          <div class="gc-empty-s">实时梳理客户痛点、AI 切入点与业务价值，支持拖拽缩放与思维导图切换</div>
        </div>
        <div class="gc-bar gc-bar-tl" id="gc-mode-bar" hidden>
          <button type="button" class="gc-seg on" data-mode="flow">因果流</button>
          <button type="button" class="gc-seg" data-mode="mindmap">思维导图</button>
        </div>
        <div class="gc-bar gc-bar-br" id="gc-zoom-bar" hidden>
          <button type="button" class="gc-tool" data-zoom="out" title="缩小">−</button>
          <span class="gc-zoom-val" id="gc-zoom-val">100%</span>
          <button type="button" class="gc-tool" data-zoom="in" title="放大">+</button>
          <span class="gc-sep"></span>
          <button type="button" class="gc-tool gc-tool-fit" data-zoom="fit" title="自适应居中">居中</button>
        </div>
      `;

      this.viewport = this.frame.querySelector("#gc-viewport");
      this.world = this.frame.querySelector("#gc-world");
      this.svg = this.frame.querySelector("#gc-svg");
      this.nodesEl = this.frame.querySelector("#gc-nodes");
      this.emptyEl = this.frame.querySelector("#gc-empty");
      this.modeBar = this.frame.querySelector("#gc-mode-bar");
      this.zoomBar = this.frame.querySelector("#gc-zoom-bar");
      this.zoomValEl = this.frame.querySelector("#gc-zoom-val");

      // Mode switch
      this.modeBar.querySelectorAll(".gc-seg").forEach((btn) => {
        btn.addEventListener("click", () => {
          const m = btn.dataset.mode;
          if (m === this.mode) return;
          this.mode = m;
          this.selectedId = null;
          this.modeBar.querySelectorAll(".gc-seg").forEach((b) => b.classList.toggle("on", b.dataset.mode === m));
          if (this.lastData) this.render(this.lastData, true);
        });
      });

      // Zoom controls
      this.zoomBar.querySelectorAll(".gc-tool").forEach((btn) => {
        btn.addEventListener("click", () => {
          const act = btn.dataset.zoom;
          if (act === "in") this.zoomBy(1.16);
          else if (act === "out") this.zoomBy(1 / 1.16);
          else this.fitToView();
        });
      });

      // Pan via pointer drag
      this.viewport.addEventListener("pointerdown", (e) => {
        if (e.target.closest(".gc-node, .gc-bar")) return;
        this.dragging = true;
        this.dragStart = { x: e.clientX - this.tx, y: e.clientY - this.ty };
        this.viewport.classList.add("grabbing");
        this.viewport.setPointerCapture(e.pointerId);
        if (this.selectedId) {
          this.selectedId = null;
          this._applyHighlight(null);
        }
      });
      this.viewport.addEventListener("pointermove", (e) => {
        if (!this.dragging || !this.dragStart) return;
        this.tx = e.clientX - this.dragStart.x;
        this.ty = e.clientY - this.dragStart.y;
        this._applyTransform();
      });
      const endDrag = () => {
        this.dragging = false;
        this.dragStart = null;
        this.viewport.classList.remove("grabbing");
      };
      this.viewport.addEventListener("pointerup", endDrag);
      this.viewport.addEventListener("pointercancel", endDrag);

      // Wheel zoom
      this.viewport.addEventListener("wheel", (e) => {
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.09 : 1 / 1.09;
        const rect = this.viewport.getBoundingClientRect();
        this.zoomBy(factor, e.clientX - rect.left, e.clientY - rect.top);
      }, { passive: false });
    }

    zoomBy(factor, cx, cy) {
      const next = Math.max(0.48, Math.min(1.75, this.scale * factor));
      if (Math.abs(next - this.scale) < 0.001) return;
      const rect = this.viewport.getBoundingClientRect();
      const ox = cx != null ? cx : rect.width / 2;
      const oy = cy != null ? cy : rect.height / 2;
      const ratio = next / this.scale;
      this.tx = ox - (ox - this.tx) * ratio;
      this.ty = oy - (oy - this.ty) * ratio;
      this.scale = next;
      this._applyTransform();
    }

    _applyTransform() {
      this.world.style.transform = `translate3d(${this.tx}px, ${this.ty}px, 0) scale(${this.scale})`;
      this.zoomValEl.textContent = Math.round(this.scale * 100) + "%";
    }

    fitToView() {
      if (!this._bounds) return;
      const rect = this.viewport.getBoundingClientRect();
      if (rect.width < 40 || rect.height < 40) return;
      const padX = 56, padY = 64;
      const bw = Math.max(1, this._bounds.w);
      const bh = Math.max(1, this._bounds.h);
      const s = Math.min(1.06, Math.max(0.42, Math.min((rect.width - padX * 2) / bw, (rect.height - padY * 2) / bh)));
      this.scale = s;
      this.tx = (rect.width - bw * s) / 2 - this._bounds.minX * s;
      this.ty = (rect.height - bh * s) / 2 - this._bounds.minY * s;
      this._applyTransform();
    }

    render(data, shouldFit) {
      this.lastData = data;
      const rawNodes = (data && Array.isArray(data.nodes)) ? data.nodes.filter((n) => n && n.label) : [];
      const rawEdges = (data && Array.isArray(data.edges)) ? data.edges : [];
      const title = (data && data.title) || "当前会议主题";

      if (!rawNodes.length) {
        this.emptyEl.hidden = false;
        this.modeBar.hidden = true;
        this.zoomBar.hidden = true;
        this.nodesEl.innerHTML = "";
        this.svg.innerHTML = "";
        this._bounds = null;
        return;
      }

      this.emptyEl.hidden = true;
      this.modeBar.hidden = false;
      this.zoomBar.hidden = false;

      if (this.mode === "mindmap") {
        this._renderMindmap(rawNodes, title);
      } else {
        this._renderFlow(rawNodes, rawEdges);
      }

      if (shouldFit !== false) {
        requestAnimationFrame(() => this.fitToView());
      } else {
        this._applyTransform();
      }
    }

    /* ===== Mode 1: Topological Causal Flow DAG ===== */
    _renderFlow(rawNodes, rawEdges) {
      const nodeMap = new Map();
      rawNodes.forEach((n, idx) => {
        const id = String(n.id || ("n" + idx));
        nodeMap.set(id, { ...n, id, kind: n.kind || "ai_entry" });
      });
      const nodes = Array.from(nodeMap.values());

      // Normalize valid edges & deduplicate
      const edgeSet = new Set();
      const edges = [];
      rawEdges.forEach((e) => {
        if (!e || !nodeMap.has(String(e.from)) || !nodeMap.has(String(e.to)) || e.from === e.to) return;
        const key = `${e.from}->${e.to}`;
        if (edgeSet.has(key)) return;
        edgeSet.add(key);
        const a = nodeMap.get(String(e.from)), b = nodeMap.get(String(e.to));
        edges.push({
          from: a.id, to: b.id,
          label: (e.label || "").trim() || inferEdgeLabel(a.kind, b.kind),
          inferred: false,
        });
      });

      // Group into non-empty business stage columns (collapsing empty ranks!)
      const stageBuckets = new Map();
      nodes.forEach((n) => {
        const r = metaOf(n.kind).rank;
        if (!stageBuckets.has(r)) stageBuckets.set(r, []);
        stageBuckets.get(r).push(n);
      });
      const activeRanks = Array.from(stageBuckets.keys()).sort((a, b) => a - b);

      // Synthesize logical bridge edges for any disconnected node so graph is ALWAYS coherent
      const connected = new Set();
      edges.forEach((e) => { connected.add(e.from); connected.add(e.to); });
      if (activeRanks.length > 1) {
        activeRanks.forEach((r, colIdx) => {
          const colNodes = stageBuckets.get(r);
          colNodes.forEach((n) => {
            if (connected.has(n.id)) return;
            const neighborRank = colIdx > 0 ? activeRanks[colIdx - 1] : activeRanks[colIdx + 1];
            const target = stageBuckets.get(neighborRank)[0];
            if (!target) return;
            const from = colIdx > 0 ? target : n;
            const to = colIdx > 0 ? n : target;
            const key = `${from.id}->${to.id}`;
            if (!edgeSet.has(key)) {
              edgeSet.add(key);
              edges.push({ from: from.id, to: to.id, label: inferEdgeLabel(from.kind, to.kind), inferred: true });
              connected.add(from.id); connected.add(to.id);
            }
          });
        });
      }

      // Compute clean coordinates (3 compact stages fit at ~85-100% zoom!)
      const NODE_W = 208, NODE_H = 92, COL_GAP = 78, ROW_GAP = 42, TOP_PAD = 40;
      const pos = new Map();
      const colHeaders = [];
      let maxH = 0;
      activeRanks.forEach((r) => {
        stageBuckets.get(r).sort((a, b) => (metaOf(a.kind).order || 0) - (metaOf(b.kind).order || 0));
        const h = stageBuckets.get(r).length * NODE_H + (stageBuckets.get(r).length - 1) * ROW_GAP;
        if (h > maxH) maxH = h;
      });

      const RANK_LABELS = { 0: "痛点与根因", 1: "AI 切入方案", 2: "流程与业务价值" };
      activeRanks.forEach((r, ci) => {
        const list = stageBuckets.get(r);
        const colX = ci * (NODE_W + COL_GAP);
        const colH = list.length * NODE_H + (list.length - 1) * ROW_GAP;
        const startY = TOP_PAD + (maxH - colH) / 2;
        colHeaders.push({ x: colX, y: 0, w: NODE_W, text: RANK_LABELS[r] || "关键节点", count: list.length });
        list.forEach((n, ri) => {
          pos.set(n.id, { x: colX, y: startY + ri * (NODE_H + ROW_GAP), w: NODE_W, h: NODE_H });
        });
      });

      const totalW = Math.max(NODE_W, activeRanks.length * NODE_W + (activeRanks.length - 1) * COL_GAP);
      const totalH = TOP_PAD + maxH + 16;
      this._bounds = { minX: 0, minY: 0, w: totalW, h: totalH };

      // Render column headers + node cards
      let html = colHeaders.map((h) =>
        `<div class="gc-col-head" style="left:${h.x}px;top:${h.y}px;width:${h.w}px"><span>${esc(h.text)}</span><i>${h.count}</i></div>`
      ).join("");

      nodes.forEach((n) => {
        const p = pos.get(n.id);
        const m = metaOf(n.kind);
        html += `
          <article class="gc-node" data-id="${esc(n.id)}" data-label="${esc(n.label)}"
            style="left:${p.x}px;top:${p.y}px;width:${p.w}px;min-height:${p.h}px;--node-accent:${m.color};--node-soft:${m.soft}">
            <span class="gc-port gc-port-l" aria-hidden="true"></span>
            <span class="gc-port gc-port-r" aria-hidden="true"></span>
            <div class="gc-node-top">
              <span class="gc-kind-pill"><i class="gc-kind-dot"></i>${esc(m.short)}</span>
              <button type="button" class="gc-ask-pill" data-ask="${esc(n.label)}" title="围绕此节点生成可直说话术">给话术 →</button>
            </div>
            <div class="gc-node-title">${esc(n.label)}</div>
            ${n.body ? `<div class="gc-node-body">${esc(n.body)}</div>` : ""}
          </article>
        `;
      });
      this.nodesEl.innerHTML = html;

      // Render crisp port-to-port SVG Bézier curves + arrowheads + edge pill labels
      this._edges = edges;
      this._drawFlowSvg(edges, pos, totalW + 80, totalH + 60);
      this._bindNodeEvents();
    }

    _drawFlowSvg(edges, pos, w, h) {
      this.svg.setAttribute("width", w);
      this.svg.setAttribute("height", h);
      this.svg.setAttribute("viewBox", `0 0 ${w} ${h}`);

      let out = `<defs>
        <marker id="gc-arrow" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#94A3B8"/>
        </marker>
        <marker id="gc-arrow-hl" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#0071E3"/>
        </marker>
      </defs>`;

      edges.forEach((e, idx) => {
        const a = pos.get(e.from), b = pos.get(e.to);
        if (!a || !b) return;
        const sameCol = Math.abs(a.x - b.x) < 10;
        let d, mx, my;
        if (sameCol) {
          const down = b.y >= a.y;
          const x = a.x + a.w / 2;
          const y1 = down ? (a.y + a.h) : a.y;
          const y2 = down ? (b.y - 4) : (b.y + b.h + 4);
          d = `M ${x} ${y1} L ${x} ${y2}`;
          mx = x; my = (y1 + y2) / 2;
        } else {
          const forward = b.x >= a.x;
          const x1 = forward ? (a.x + a.w) : a.x;
          const y1 = a.y + a.h / 2;
          const x2 = forward ? (b.x - 4) : (b.x + b.w + 4);
          const y2 = b.y + b.h / 2;
          const dx = Math.max(36, Math.abs(x2 - x1) * 0.48);
          const c1x = forward ? x1 + dx : x1 - dx;
          const c2x = forward ? x2 - dx : x2 + dx;
          d = `M ${x1} ${y1} C ${c1x} ${y1}, ${c2x} ${y2}, ${x2} ${y2}`;
          mx = (x1 + x2) / 2; my = (y1 + y2) / 2;
        }
        const dash = e.inferred ? ' stroke-dasharray="4 4"' : "";
        out += `<g class="gc-edge" data-from="${esc(e.from)}" data-to="${esc(e.to)}" data-idx="${idx}">
          <path class="gc-edge-path" d="${d}"${dash} marker-end="url(#gc-arrow)"/>
          ${e.label ? `<g class="gc-edge-lbl" transform="translate(${mx},${my})">
            <rect x="-19" y="-10" width="38" height="20" rx="10"/>
            <text text-anchor="middle" dy="3.8">${esc(e.label)}</text>
          </g>` : ""}
        </g>`;
      });

      this.svg.innerHTML = out;
    }

    /* ===== Mode 2: Organic Mindmap Tree (XMind / MindNode style) ===== */
    _renderMindmap(rawNodes, title) {
      const branches = [
        { key: "pain", label: "痛点与根因", color: "#FF3B30", soft: "rgba(255,59,48,0.10)", kinds: ["pain", "cause"], items: [] },
        { key: "entry", label: "AI 切入方案", color: "#0071E3", soft: "rgba(0,113,227,0.10)", kinds: ["ai_entry", "input"], items: [] },
        { key: "value", label: "流程与价值", color: "#1B873F", soft: "rgba(52,199,89,0.13)", kinds: ["process", "outcome"], items: [] },
      ];
      rawNodes.forEach((n, i) => {
        const item = { ...n, id: String(n.id || ("m" + i)) };
        const b = branches.find((br) => br.kinds.includes(item.kind)) || branches[1];
        b.items.push(item);
      });
      const activeBranches = branches.filter((b) => b.items.length > 0);

      const ROOT_W = 196, ROOT_H = 54;
      const BR_W = 132, BR_H = 40;
      const LEAF_W = 252, LEAF_H = 48;
      const GAP_X1 = 84, GAP_X2 = 76, LEAF_GAP = 16, BR_GAP = 32;

      const rootX = 0;
      const brX = ROOT_W + GAP_X1;
      const leafX = brX + BR_W + GAP_X2;

      // Measure total vertical height
      let curY = 0;
      const brLayouts = [];
      const leafLayouts = [];
      activeBranches.forEach((b, bi) => {
        if (bi > 0) curY += BR_GAP;
        const startY = curY;
        const leaves = b.items.map((item) => {
          const y = curY;
          curY += LEAF_H + LEAF_GAP;
          return { item, x: leafX, y, w: LEAF_W, h: LEAF_H, color: b.color, soft: b.soft };
        });
        curY -= LEAF_GAP;
        const endY = curY;
        const brY = (startY + endY) / 2 - BR_H / 2;
        brLayouts.push({ b, x: brX, y: brY, w: BR_W, h: BR_H, leaves });
        leaves.forEach((l) => leafLayouts.push(l));
      });

      const totalH = Math.max(ROOT_H, curY);
      const rootY = (totalH - ROOT_H) / 2;
      const totalW = leafX + LEAF_W;
      this._bounds = { minX: 0, minY: 0, w: totalW, h: totalH };

      // Render HTML nodes
      let html = `<div class="gc-mm-root" style="left:${rootX}px;top:${rootY}px;width:${ROOT_W}px;height:${ROOT_H}px">
        <span class="gc-mm-root-dot"></span><span>${esc(title)}</span>
      </div>`;

      brLayouts.forEach((bl) => {
        html += `<div class="gc-mm-branch" style="left:${bl.x}px;top:${bl.y}px;width:${bl.w}px;height:${bl.h}px;--node-accent:${bl.b.color};--node-soft:${bl.b.soft}">
          <span class="gc-kind-dot"></span><span>${esc(bl.b.label)}</span>
        </div>`;
      });

      leafLayouts.forEach((ll) => {
        const m = metaOf(ll.item.kind);
        html += `<article class="gc-node gc-mm-leaf" data-id="${esc(ll.item.id)}" data-label="${esc(ll.item.label)}"
          style="left:${ll.x}px;top:${ll.y}px;width:${ll.w}px;min-height:${ll.h}px;--node-accent:${m.color};--node-soft:${m.soft}">
          <div class="gc-mm-leaf-row">
            <span class="gc-node-title">${esc(ll.item.label)}</span>
            <button type="button" class="gc-ask-pill" data-ask="${esc(ll.item.label)}" title="围绕此节点生成话术">话术</button>
          </div>
        </article>`;
      });
      this.nodesEl.innerHTML = html;

      // Render smooth organic Mindmap SVG branches
      this.svg.setAttribute("width", totalW + 40);
      this.svg.setAttribute("height", totalH + 40);
      this.svg.setAttribute("viewBox", `0 0 ${totalW + 40} ${totalH + 40}`);
      let svgOut = "";
      const rx = rootX + ROOT_W, ry = rootY + ROOT_H / 2;
      brLayouts.forEach((bl) => {
        const bx1 = bl.x, by = bl.y + bl.h / 2;
        const mx1 = (rx + bx1) / 2;
        svgOut += `<path class="gc-mm-wire" d="M ${rx} ${ry} C ${mx1} ${ry}, ${mx1} ${by}, ${bx1} ${by}" stroke="${bl.b.color}" stroke-width="2.4" fill="none" opacity="0.65"/>`;
        const bx2 = bl.x + bl.w;
        bl.leaves.forEach((ll) => {
          const lx = ll.x, ly = ll.y + ll.h / 2;
          const mx2 = (bx2 + lx) / 2;
          svgOut += `<path class="gc-mm-wire" d="M ${bx2} ${by} C ${mx2} ${by}, ${mx2} ${ly}, ${lx} ${ly}" stroke="${bl.b.color}" stroke-width="1.8" fill="none" opacity="0.45"/>`;
        });
      });
      this.svg.innerHTML = svgOut;
      this._edges = [];
      this._bindNodeEvents();
    }

    _bindNodeEvents() {
      this.nodesEl.querySelectorAll(".gc-node").forEach((node) => {
        const id = node.dataset.id;
        const label = node.dataset.label || "";
        node.addEventListener("mouseenter", () => {
          if (!this.selectedId) this._applyHighlight(id);
        });
        node.addEventListener("mouseleave", () => {
          if (!this.selectedId) this._applyHighlight(null);
        });
        node.addEventListener("click", (ev) => {
          if (ev.target.closest(".gc-ask-pill")) return;
          this.selectedId = this.selectedId === id ? null : id;
          this._applyHighlight(this.selectedId);
          if (this.opts.onNodeClick) this.opts.onNodeClick(label, id);
        });
      });

      this.nodesEl.querySelectorAll(".gc-ask-pill").forEach((btn) => {
        btn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          if (this.opts.onNodeAsk) this.opts.onNodeAsk(btn.dataset.ask || "");
        });
      });
    }

    _applyHighlight(focusId) {
      const nodeEls = this.nodesEl.querySelectorAll(".gc-node");
      const edgeEls = this.svg.querySelectorAll(".gc-edge");
      if (!focusId || this.mode !== "flow") {
        nodeEls.forEach((n) => n.classList.remove("hl", "dim"));
        edgeEls.forEach((e) => {
          e.classList.remove("hl", "dim");
          const p = e.querySelector(".gc-edge-path");
          if (p) p.setAttribute("marker-end", "url(#gc-arrow)");
        });
        return;
      }
      // BFS upstream & downstream connected causal chain
      const related = new Set([focusId]);
      const edges = this._edges || [];
      let changed = true;
      while (changed) {
        changed = false;
        edges.forEach((e) => {
          if (related.has(e.from) && !related.has(e.to)) { related.add(e.to); changed = true; }
          if (related.has(e.to) && !related.has(e.from)) { related.add(e.from); changed = true; }
        });
      }
      nodeEls.forEach((n) => {
        const on = related.has(n.dataset.id);
        n.classList.toggle("hl", n.dataset.id === focusId);
        n.classList.toggle("dim", !on);
      });
      edgeEls.forEach((e) => {
        const on = related.has(e.dataset.from) && related.has(e.dataset.to);
        e.classList.toggle("hl", on);
        e.classList.toggle("dim", !on);
        const p = e.querySelector(".gc-edge-path");
        if (p) p.setAttribute("marker-end", on ? "url(#gc-arrow-hl)" : "url(#gc-arrow)");
      });
    }
  }

  global.BusinessGraphCanvas = BusinessGraphCanvas;
})(window);
