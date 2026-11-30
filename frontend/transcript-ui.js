/* Shared transcript rail.
   Raw ASR segments stay internal. The visible list is presentation turns
   grouped by adjacent speaker identity — not by VAD/finals/pauses. */
(function (root) {
  const RENDER_WINDOW = 120;
  const FOLLOW_NEAR_PX = 96;
  const CHIP_CAP = 8;

  const KEEP_ACRONYMS = new Set([
    "AI", "IT", "UI", "UX", "BI", "OA", "HR", "PR", "QA", "OK", "IP", "ID", "OS", "DB", "VM",
    "ERP", "MES", "CRM", "WMS", "PLM", "PLC", "POC", "ROI", "API", "SDK", "KPI", "SLA", "SOP",
    "LLM", "RAG", "ASR", "OCR", "VPN", "GPU", "CPU", "B2B", "TOB", "TOC", "SAAS", "PAAS", "FDE",
  ]);
  const STRAY_FILLERS = new Set([
    "嗯", "呃", "哦", "噢", "啊", "唉", "哎", "诶", "哼", "哈", "嘿", "哇", "呀", "嘛", "啦", "呢", "吧", "的", "了", "呐", "哦哦", "嗯嗯", "呃呃", "啊啊",
  ]);
  const HALLUCINATION_RE = /^(?:谢谢观看|感谢收看|感谢观看|字幕由|请订阅|\[噪音\]|\(噪音\)|<unk>|music|applause)$/i;

  function cleanAsrText(text) {
    let s = String(text || "").replace(/\s+/g, " ").trim();
    if (!s) return "";
    // Remove stray single-letter Zipformer/BPE glitches before CJK, e.g. "是吧，N那他..."
    // Preserve real terms like B端 / C端 / A股 / X光 / U盘 / K线 / T恤
    s = s.replace(/(^|[\u4e00-\u9fff，,。.!！?？、\s])([A-Za-z])(?=[\u4e00-\u9fff])(?![端股光盘线恤])/g, "$1");
    // Remove trailing stray single-letter glitches after CJK/punctuation, e.g. "抖抖啊，N。" or "或者N。"
    s = s.replace(/([\u4e00-\u9fff])([，,、\s]*)([A-Za-z])(?=[。！？!?，,\s]*$)/g, "$1");
    // Clean dangling punctuation left after removal (e.g. "抖抖啊，。" -> "抖抖啊。")
    s = s.replace(/[，,、]+([。！？!?])/g, "$1");
    s = s.replace(/\s+/g, " ").trim();
    return s;
  }

  function isNoiseText(text) {
    const t = String(text || "").trim();
    if (!t) return true;
    if (t === "（空）" || t === "(空)" || t === "空") return true;
    if (/^[\s.,，。！？!?…·、;；:：'\"“”‘’\-—_~～*]+$/.test(t)) return true;
    // Strip all punctuation & whitespace for semantic check
    const bare = t.replace(/[\s.,，。！？!?…·、;；:：'\"“”‘’\-—_~～*\[\]()（）<>]+/g, "");
    if (!bare) return true;
    if (HALLUCINATION_RE.test(bare)) return true;
    if (STRAY_FILLERS.has(bare)) return true;
    // Pure repetition of a single character (e.g. "嗯嗯嗯嗯", "啊啊啊", "NNN")
    if (/^(.)\1{1,}$/.test(bare) && !/^\d+$/.test(bare)) return true;
    // Pure ASCII letters/spaces: reject isolated single letters like "N", "N Q", "M T", "A. B."
    if (/^[A-Za-z\s.,，。！？!?]+$/.test(t)) {
      const tokens = t.match(/[A-Za-z]+/g) || [];
      if (!tokens.length) return true;
      if (tokens.every((w) => w.length === 1)) return true;
      if (tokens.length === 1 && tokens[0].length <= 2 && !KEEP_ACRONYMS.has(tokens[0].toUpperCase())) return true;
    }
    return false;
  }

  function normalizeText(text) {
    return cleanAsrText(text);
  }

  function isKnownSpeaker(id) {
    if (id == null) return false;
    const s = String(id).trim();
    if (!s) return false;
    const lower = s.toLowerCase();
    return lower !== "unknown" && lower !== "unassigned" && s !== "…" && lower !== "pending";
  }

  function prettySpeakerId(id) {
    const s = String(id || "").trim();
    if (!s) return "说话人";
    if (s === "spk_me" || s === "spk_demo_me" || s === "spk_typed_me") return "我";
    if (s === "spk_demo_client" || s === "spk_typed_client") return "客户";
    const m = /^spk_(\d+)$/i.exec(s);
    if (m) return "说话人 " + m[1];
    return s;
  }

  function roleLabel(id, roles) {
    const r = roles && roles[id];
    if (r === "me") return "我";
    if (r === "client") return "客户";
    if (r === "other") return "其他";
    if (!isKnownSpeaker(id)) return "说话人";
    return prettySpeakerId(id);
  }

  function joinParagraph(left, right) {
    const a = String(left || "").trim();
    const b = String(right || "").trim();
    if (!a) return b;
    if (!b || a === b) return a;
    if (b.startsWith(a)) return b;
    if (a.endsWith(b)) return a;
    return a + "\n" + b;
  }

  function createStore(segments) {
    const segs = [];
    (segments || []).forEach((row) => {
      if (!row) return;
      const text = normalizeText(row.text);
      if (isNoiseText(text)) return;
      if (row.kind === "interim") return;
      segs.push({
        id: row.id || row.utterance_id || ("seg-" + segs.length),
        speaker: row.speaker || row.speaker_id || null,
        text: text,
        at: row.at,
        started_ms: row.started_ms,
        ended_ms: row.ended_ms,
        wall_ms: row.wall_ms != null ? row.wall_ms : null,
      });
    });
    return { segments: segs, pending: null };
  }

  function applyEvent(store, ev) {
    const next = {
      segments: ((store && store.segments) || []).slice(),
      pending: store && store.pending ? Object.assign({}, store.pending) : null,
    };
    if (!ev) return next;
    if (ev.type === "interim") {
      if (isNoiseText(ev.text)) return next;
      next.pending = {
        text: normalizeText(ev.text),
        speaker: ev.speaker_id || ev.speaker || null,
        wall_ms: ev.wall_ms != null ? ev.wall_ms : null,
      };
      return next;
    }
    if (ev.type === "final") {
      const text = normalizeText(ev.text);
      next.pending = null;
      if (isNoiseText(text)) return next;
      const seg = {
        id: ev.utterance_id || ev.id || ("f-" + Date.now() + "-" + next.segments.length),
        speaker: ev.speaker_id || ev.speaker || null,
        text: text,
        at: ev.at != null ? ev.at : (ev.ended_ms != null ? ev.ended_ms / 1000 : null),
        started_ms: ev.started_ms,
        ended_ms: ev.ended_ms,
        wall_ms: ev.wall_ms != null ? ev.wall_ms : null,
      };
      const last = next.segments[next.segments.length - 1];
      if (last && last.text === seg.text && last.speaker === seg.speaker) return next;
      next.segments.push(seg);
      return next;
    }
    if (ev.type === "reattribute") {
      const sid = ev.speaker_id || ev.speaker;
      next.segments.forEach((seg) => {
        if (seg.id === ev.utterance_id || (ev.ids && ev.ids.indexOf(seg.id) >= 0)) {
          seg.speaker = sid;
        }
      });
      if (next.pending && (next.pending.utterance_id === ev.utterance_id)) {
        next.pending.speaker = sid;
      }
      return next;
    }
    return next;
  }

  function buildTurns(store) {
    const segments = (store && store.segments) || [];
    const pending = store && store.pending;
    const turns = [];

    function pushTurn(speaker, text, ids, at, pendingPreview, wall) {
      turns.push({
        speaker: speaker,
        text: text,
        ids: ids.slice(),
        at: at,
        pending: !!pendingPreview,
        wall_ms: wall != null ? wall : null,
      });
    }

    function appendKnown(speaker, text, id, at, wall) {
      const last = turns[turns.length - 1];
      if (last && isKnownSpeaker(speaker) && last.speaker === speaker) {
        last.text = joinParagraph(last.text, text);
        if (id && last.ids.indexOf(id) < 0) last.ids.push(id);
        if (at != null) last.at = at;
        if (wall != null) last.wall_ms = wall;
        return;
      }
      pushTurn(speaker, text, id ? [id] : [], at, false, wall);
    }

    let held = [];
    function flushHeld() {
      if (!held.length) return;
      const text = held.reduce((acc, seg) => joinParagraph(acc, seg.text), "");
      const ids = held.map((s) => s.id);
      const wall = held.reduce((acc, seg) => (seg.wall_ms != null ? seg.wall_ms : acc), null);
      // One honest unassigned turn, never a card per fragment.
      pushTurn(null, text, ids, held[held.length - 1].at, false, wall);
      held = [];
    }

    segments.forEach((seg) => {
      if (!isKnownSpeaker(seg.speaker)) {
        held.push(seg);
        return;
      }
      flushHeld();
      appendKnown(seg.speaker, seg.text, seg.id, seg.at, seg.wall_ms);
    });

    if (pending && pending.text) {
      if (isKnownSpeaker(pending.speaker)) {
        flushHeld();
        const last = turns[turns.length - 1];
        if (last && last.speaker === pending.speaker) {
          const preview = joinParagraph(last.text, pending.text);
          last.text = preview;
          last.pending = true;
        } else {
          pushTurn(pending.speaker, pending.text, [], pending.at, true, pending.wall_ms);
        }
      }
      // Unknown interim: no fragment card, no guessed mapping.
    } else {
      flushHeld();
    }

    return turns;
  }

  function uniqueSpeakers(store, meta, roles) {
    const order = [];
    const seen = new Set();
    function add(id) {
      if (!isKnownSpeaker(id) || seen.has(id)) return;
      seen.add(id);
      order.push({ id, last: "", role: (roles && roles[id]) || "unset" });
    }
    if (meta && typeof meta.forEach === "function") {
      meta.forEach((_, id) => add(id));
    } else if (meta && typeof meta === "object") {
      Object.keys(meta).forEach(add);
    }
    ((store && store.segments) || []).forEach((s) => add(s.speaker));
    buildTurns(store).forEach((t) => add(t.speaker));
    return order;
  }

  function capChips(list, expanded) {
    if (expanded || list.length <= CHIP_CAP) {
      return { visible: list, hidden: 0, capped: false };
    }
    return { visible: list.slice(0, CHIP_CAP), hidden: list.length - CHIP_CAP, capped: true };
  }

  function visibleSlice(turns, offsetFromEnd) {
    const total = turns.length;
    const start = Math.max(0, total - (offsetFromEnd || RENDER_WINDOW));
    return { start, rows: turns.slice(start), older: start };
  }

  function isSelecting() {
    try {
      const sel = window.getSelection && window.getSelection();
      if (sel && String(sel).length > 0) return true;
    } catch (e) {}
    return false;
  }

  function isNearBottom(el, px) {
    if (!el) return true;
    return el.scrollHeight - el.scrollTop - el.clientHeight <= (px == null ? FOLLOW_NEAR_PX : px);
  }

  function createFollow(el, jumpBtn, onRender) {
    const state = { follow: true, unread: 0, ignore: 0, timer: 0 };
    function updateJump() {
      if (!jumpBtn) return;
      if (state.follow || state.unread <= 0) {
        jumpBtn.hidden = true;
        jumpBtn.textContent = "回到最新";
      } else {
        jumpBtn.hidden = false;
        jumpBtn.textContent = "回到最新 · " + state.unread;
      }
    }
    function onScroll() {
      if (state.ignore > 0) return;
      const near = isNearBottom(el);
      if (near) {
        state.follow = true;
        state.unread = 0;
      } else {
        state.follow = false;
      }
      updateJump();
    }
    if (el) el.addEventListener("scroll", onScroll, { passive: true });
    function jump() {
      state.follow = true;
      state.unread = 0;
      updateJump();
      if (typeof onRender === "function") onRender();
      scrollToLatest(true);
    }
    if (jumpBtn) jumpBtn.addEventListener("click", jump);
    function noteIncoming(count) {
      const n = count == null ? 1 : count;
      if (state.follow) return;
      state.unread += n;
      updateJump();
    }
    function scrollToLatest(force) {
      if (!el) return;
      if (!force && !state.follow) return;
      if (!force && isSelecting()) return;
      const active = typeof document !== "undefined" ? document.activeElement : null;
      if (active && el.contains(active) && (active.tagName === "INPUT" || active.tagName === "TEXTAREA" || active.tagName === "SELECT")) {
        if (!force) return;
      }
      state.ignore += 1;
      el.scrollTop = el.scrollHeight;
      setTimeout(() => { state.ignore = Math.max(0, state.ignore - 1); }, 80);
    }
    function scheduleFollow() {
      if (!state.follow) return;
      if (state.timer) return;
      const raf = (typeof requestAnimationFrame === "function") ? requestAnimationFrame : (fn) => setTimeout(fn, 16);
      state.timer = raf(() => {
        state.timer = 0;
        scrollToLatest(false);
      });
    }
    return {
      state,
      onScroll,
      jump,
      noteIncoming,
      scrollToLatest,
      scheduleFollow,
      updateJump,
      isFollowing: () => state.follow,
    };
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;",
    }[c]));
  }

  // M7: sentence-level rendering. The ASR punctuator (backend) supplies the
  // boundaries; without it a long final stays one paragraph (honest degrade).
  const SENT_END = "。！？!?；;…";
  const FOLD_SENTS = 5;

  function splitSentences(text) {
    const src = String(text || "").replace(/\r/g, "");
    if (!src.trim()) return [];
    const out = [];
    let buf = "";
    const flush = () => { if (buf.trim()) out.push(buf.trim()); buf = ""; };
    for (const ch of src) {
      if (ch === "\n") { flush(); continue; }
      buf += ch;
      if (SENT_END.indexOf(ch) >= 0) flush();
    }
    flush();
    // Ultra-short tails ("好的。") read worse on their own line — glue them
    // forward into the next sentence (backward only for a trailing tail).
    const merged = [];
    const bareOf = (s) => s.replace(/[。！？!?；;…\s]+$/, "");
    for (const s of out) {
      if (merged.length && bareOf(merged[merged.length - 1]).length <= 3) {
        merged[merged.length - 1] += s;
      } else {
        merged.push(s);
      }
    }
    return merged;
  }

  function isQuestion(s) {
    return /[？?]\s*$/.test(String(s || ""));
  }

  function fmtClock(ms) {
    const n = Number(ms);
    if (!ms || !Number.isFinite(n)) return "";
    const d = new Date(n);
    if (Number.isNaN(d.getTime())) return "";
    return d.toTimeString().slice(0, 5);
  }

  function parasHtml(text, fold) {
    // 用户要求：长气泡永远全部展开，不做「展开其余 N 句」折叠。
    const sents = splitSentences(text);
    if (!sents.length) return "";
    const one = (s) => '<p class="sen' + (isQuestion(s) ? " q" : "") + '">' + escapeHtml(s) + "</p>";
    return sents.map(one).join("");
  }

  function timeBadge(t) {
    return t.wall_ms ? '<span class="cm-time">' + fmtClock(t.wall_ms) + "</span>" : "";
  }

  function renderTranscript(el, store, opts) {
    opts = opts || {};
    const roles = opts.roles || {};
    const turns = buildTurns(store);
    if (!el) return { older: 0, turns: turns };
    if (!turns.length) {
      el.innerHTML = '<div class="bubble empty">' +
        escapeHtml(opts.emptyText || "还没有转写。点「开始聆听」后，这里只显示这场真实识别结果。") +
        "</div>";
      return { older: 0, turns: turns };
    }
    const slice = visibleSlice(turns, opts.window || RENDER_WINDOW);
    let html = "";
    if (slice.older > 0) {
      html += '<button type="button" class="older-link" data-older="1">查看更早的 ' +
        slice.older + " 段</button>";
    }
    html += slice.rows.map((t) => {
      const who = roleLabel(t.speaker, roles);
      const cls = (isKnownSpeaker(t.speaker) ? escapeHtml(String(t.speaker)) : "unassigned") +
        (t.pending ? " pending" : "");
      return '<div class="bubble fade-up ' + cls + '">' +
        '<div class="spk"><b>' + escapeHtml(who) + "</b>" + timeBadge(t) + "</div>" +
        parasHtml(t.text, false) + "</div>";
    }).join("");
    el.innerHTML = html;
    return { older: slice.older, turns: turns, visible: slice.rows };
  }

  function renderChat(el, store, opts) {
    opts = opts || {};
    const roles = opts.roles || {};
    const turns = buildTurns(store);
    if (!el) return { older: 0, turns: turns };
    if (!turns.length) {
      el.innerHTML = '<div class="chat-empty">' +
        escapeHtml(opts.emptyText || "开始聆听后，对话会像聊天记录一样出现在这里。客户在左，我在右。") +
        "</div>";
      return { older: 0, turns: turns };
    }
    const slice = visibleSlice(turns, opts.window || RENDER_WINDOW);
    let html = "";
    if (slice.older > 0) {
      html += '<button type="button" class="older-link" data-older="1">查看更早的 ' +
        slice.older + " 句</button>";
    }
    const names = opts.speakerNames || {};
    let lastFinalId = opts.animateId || "";
    html += slice.rows.map((t) => {
      const known = isKnownSpeaker(t.speaker);
      const mine = known && roles[t.speaker] === "me";
      const customName = names[t.speaker];
      const label = customName || (known ? roleLabel(t.speaker, roles) : "待确认");
      const isFresh = lastFinalId && t.ids && t.ids.indexOf(lastFinalId) >= 0;
      const cls = "chat-msg " + (mine ? "me" : known ? "them" : "unknown") +
        (t.pending ? " pending" : "") + (isFresh ? " msg-enter" : "");
      let acts = "";
      if (known && !t.pending){
        const canRemember = /^(?:spk|rmt)_\d+$/i.test(String(t.speaker || ""));
        acts = '<div class="cm-acts">'
          + '<button type="button" data-act="role" data-val="me" title="这是我说的">我</button>'
          + '<button type="button" data-act="role" data-val="client" title="这是客户说的">客户</button>'
          + '<button type="button" data-act="role" data-val="other" title="这是其他参会人说的">其他</button>'
          + (canRemember ? '<button type="button" data-act="remember" title="记住此人声纹，下次开会直接自动识别">记住声纹</button>' : "")
          + '<button type="button" data-act="answer" class="always" title="针对这句话生成答案">帮我答</button>'
          + "</div>";
      } else if (!t.pending){
        acts = '<div class="cm-acts"><button type="button" data-act="answer" class="always" title="针对这句话生成答案">帮我答</button></div>';
      }
      const typingDots = t.pending ? '<span class="typing-dots" aria-hidden="true"><i></i><i></i><i></i></span>' : "";
      return '<div class="' + cls + '">' +
        '<div class="cm-head"><span>' + escapeHtml(label) + "</span>" + typingDots + timeBadge(t) + "</div>" +
        '<div class="cm-bubble">' + parasHtml(t.text, true) + "</div>" + acts + "</div>";
    }).join("");
    el.innerHTML = html;
    return { older: slice.older, turns: turns, visible: slice.rows };
  }

  function snapshotSegments(store) {
    return ((store && store.segments) || []).map((s) => ({
      id: s.id,
      speaker: s.speaker,
      kind: "final",
      text: s.text,
      at: s.at,
      started_ms: s.started_ms,
      ended_ms: s.ended_ms,
      wall_ms: s.wall_ms != null ? s.wall_ms : null,
    }));
  }

  root.TranscriptUI = {
    RENDER_WINDOW,
    CHIP_CAP,
    FOLD_SENTS,
    isNoiseText,
    normalizeText,
    isKnownSpeaker,
    prettySpeakerId,
    roleLabel,
    joinParagraph,
    splitSentences,
    isQuestion,
    fmtClock,
    parasHtml,
    createStore,
    applyEvent,
    buildTurns,
    uniqueSpeakers,
    capChips,
    visibleSlice,
    isNearBottom,
    isSelecting,
    createFollow,
    escapeHtml,
    renderTranscript,
    renderChat,
    snapshotSegments,
  };
  if (typeof module !== "undefined" && module.exports) module.exports = root.TranscriptUI;
})(typeof window !== "undefined" ? window : globalThis);
