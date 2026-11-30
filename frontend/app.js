const LOGIN_NEXT = "/login?next=" + encodeURIComponent("/p/live-assist-next/");
const SPEECH_HTTP = "/p-api/live-assist-speech";
const SPEECH_HEALTH = SPEECH_HTTP + "/health";
const API = "/p-api/live-assist";
const KIND_LABEL = {
  pain: "痛点",
  cause: "根因",
  ai_entry: "可介入点",
  input: "输入",
  process: "过程",
  outcome: "业务结果",
};
const ROLE_OPTS = [
  ["unset", "未指定"],
  ["me", "我"],
  ["client", "客户"],
  ["other", "其他"],
];

const WHO_LABEL = { user: "我", customer: "客户", other: "其他参会人" };

const roles = {};
const speakerNames = {};
let tab = "answer";
let centerTab = "answer";
let rightTab = "transcript";
let currentUser = null;
let transcriptStore = TranscriptUI.createStore();
let livePayload = null;
let sessionId = null;
let sessionTitle = "";
let sessionTitleManual = false;
let sessionStarting = null;
let modelInflight = false;
let pendingTurns = [];
let askedQuestions = new Set();
let running = false;
let media = null;
let audioCtx = null;
let sourceNode = null;
let worklet = null;
let processor = null;
let sysWorklet = null;
let sysProcessor = null;
let muteNode = null;
let ws = null;
let sysWs = null;
let leftover = new Float32Array(0);
let sysLeftover = new Float32Array(0);
let speakersMeta = new Map();
let recStartedAt = 0;
let recTimerId = 0;
let snapshotTimer = 0;
let historyOpen = false;
let manualWorkspace = false;
let avAnchor = null;
let renderWindow = (window.TranscriptUI && TranscriptUI.RENDER_WINDOW) || 120;
let chipsExpanded = false;
let follow = null;
// M3: mic persistence across tab switches, mute, auto-reconnect, meeting audio.
let muted = false;
let pausedAt = 0;
let pausedTotalMs = 0;
let userStop = false;
let reconnectAttempt = 0;
let reconnectTimer = 0;
let meetingStream = null;
let displaySource = null;
let captureMode = "mic"; // "mic" or "meeting" (mic + additive system audio)
let routingStats = { filtered: 0, archived: 0, answered: 0 };
let demoRunning = false;
let demoTimers = [];
let activePreset = "";
let lastAnimatedMsgId = "";
const seenCardIds = new Set();
let lastRmsUpdate = 0;
let liveMicLevel = 0;
let lsRafId = 0;

const BAD_TITLE_RE = /待确认|待明确|未明确|未提供|未知|未命名|暂无/;
function cleanHistoryTitle(title, ts){
  const t = String(title || "").trim();
  if (t && !BAD_TITLE_RE.test(t) && t.length > 2) return t;
  const d = ts ? new Date(Number(ts) * 1000) : new Date();
  if (Number.isNaN(d.getTime())) return "新会议";
  const mm = d.getMonth() + 1;
  const dd = d.getDate();
  const hh = String(d.getHours()).padStart(2, "0");
  const mi = String(d.getMinutes()).padStart(2, "0");
  return `${mm}月${dd}日 ${hh}:${mi} 会议`;
}

function drawListeningWave(){
  const stage = $("listening-stage");
  const canvas = $("ls-canvas");
  if (!stage || stage.hidden || !canvas){
    lsRafId = 0;
    return;
  }
  const ctx = canvas.getContext("2d");
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const w = canvas.clientWidth || 420;
  const h = canvas.clientHeight || 84;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)){
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  ctx.save();
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);
  const t = performance.now() * 0.004;
  const amp = muted ? 0.03 : (running ? Math.max(0.16, Math.min(1, liveMicLevel * 1.4)) : 0.32);
  liveMicLevel *= 0.92;
  const bars = 36;
  const gap = w / bars;
  for (let i = 0; i < bars; i++){
    const norm = i / (bars - 1);
    const env = Math.sin(norm * Math.PI); // bell envelope
    const wave = 0.5 + 0.5 * Math.sin(t * 2.1 + i * 0.45) * Math.cos(t * 0.9 - i * 0.2);
    const bh = Math.max(4, env * (8 + wave * 52 * amp));
    const x = i * gap + gap * 0.25;
    const bw = Math.max(2.5, gap * 0.42);
    const y = (h - bh) / 2;
    ctx.fillStyle = i % 3 === 0 ? "rgba(37, 99, 235, 0.85)" : "rgba(37, 99, 235, 0.42)";
    ctx.beginPath();
    ctx.roundRect(x, y, bw, bh, bw / 2);
    ctx.fill();
  }
  ctx.restore();
  lsRafId = requestAnimationFrame(drawListeningWave);
}

function ensureListeningWave(){
  const stage = $("listening-stage");
  if (stage && !stage.hidden){
    if (!lsRafId) lsRafId = requestAnimationFrame(drawListeningWave);
  } else if (lsRafId){
    cancelAnimationFrame(lsRafId);
    lsRafId = 0;
  }
}

const SCENARIO_PRESETS = {
  discovery: {
    label: "首次需求调研",
    customer: "华晟精密制造",
    industry: "智能制造 / 汽车零部件",
    role: "生产总监",
    goal: "摸清产线质检与排产痛点，确认 AI 切入点与下周调研安排",
  },
  pricing: {
    label: "方案与报价谈判",
    customer: "盛华化工集团",
    industry: "精细化工 / 采购供应链",
    role: "采购总监 · 信息部负责人",
    goal: "守住标准包与行业包报价口径，推动 4 周 POC 立项",
  },
  tech: {
    label: "技术与安全评审",
    customer: "中科新材料",
    industry: "新材料 / 连续制造",
    role: "集团 CIO · IT 架构师",
    goal: "讲清私有化部署、数据不出厂与 ERP/MES 接口集成边界",
  },
  exec: {
    label: "高层阶段汇报",
    customer: "宏远实业",
    industry: "工业制造集团",
    role: "分管副总 · 业务一号位",
    goal: "汇报阶段验证成果与 ROI 测算，推动正式一期合同拍板",
  },
};

const DEMO_SCRIPT = [
  { delay: 400, speaker: "spk_demo_client", role: "client", text: "嗯嗯好的，咱们今天先随便聊聊，不着急。" },
  { delay: 2600, speaker: "spk_demo_client", role: "client", text: "我们两条产线 24 小时连轴转，如果上你们的 AI 质检方案，部署周期要多久？会不会要求我们停线改造？" },
  { delay: 11500, speaker: "spk_demo_me", role: "me", text: "完全不需要停线，我们支持旁路非侵入部署。本周五之前我把具体的零停线 POC 排期表发给您确认。" },
  { delay: 15000, speaker: "spk_demo_client", role: "client", text: "另外数据安全这块我们集团非常敏感，必须私有化部署，而且我们想知道整体报价大概在什么量级？" },
];

function $(id){ return document.getElementById(id); }
function escapeHtml(s){
  return String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
}
function roleLabel(id){
  const r = roles[id];
  if (r === "me") return "我";
  if (r === "client") return "客户";
  if (r === "other") return "其他";
  return id;
}
function speakerForModel(id){
  const r = roles[id];
  if (r === "me") return "user";
  if (r === "other") return "other";
  return "customer";
}
function isInWorkspace(){
  return running || manualWorkspace || !!sessionId || TranscriptUI.snapshotSegments(transcriptStore).length > 0;
}
function compactLiveBadge(text, cls){
  const t = String(text || "").trim();
  if (!t) return running ? "聆听中" : "待命";
  if (cls === "err") return "连接异常";
  if (t.includes("双轨")) return "双轨聆听";
  if (t.includes("正在聆听")) return "聆听中";
  if (t.includes("静音") || t.includes("暂停")) return "已暂停";
  if (t.includes("演练")) return "演练中";
  if (t.includes("说 3 秒") || t.includes("录入") || t.includes("声纹")) return "声纹录制";
  if (t.includes("历史")) return "历史记录";
  if (t.includes("已结束") || t.includes("已停止")) return "已结束";
  if (t.includes("启动台") || t.includes("清空") || t.includes("就绪") || t.includes("待命") || t.includes("未聆听")) return "待命";
  if (cls === "warn") return running ? "聆听中" : "注意";
  return t.length <= 6 ? t : (running ? "聆听中" : "待命");
}
function setLiveState(text, cls){
  const full = String(text || "").trim();
  const badge = compactLiveBadge(full, cls);
  const el = $("live-state");
  if (el){
    el.textContent = badge;
    el.title = full || badge;
    el.className = "live-state" + (cls ? " " + cls : "");
  }
  const fb = $("launch-feedback");
  if (fb){
    const quiet = !full || full === "未聆听" || full === "就绪" || full === "待命"
      || full.startsWith("当前会议已清空") || full.startsWith("已回到启动台");
    if (quiet || isInWorkspace()){
      fb.hidden = true;
      fb.textContent = "";
      fb.className = "launch-feedback";
    } else {
      fb.hidden = false;
      fb.textContent = full;
      fb.className = "launch-feedback" + (cls ? " " + cls : "");
    }
  }
}
function setModelStatus(text, cls){
  const el = $("model-state");
  if (!el) return;
  if (!text){ el.hidden = true; el.textContent = ""; return; }
  el.hidden = false;
  el.textContent = text;
  el.className = "model-state" + (cls ? " " + cls : "");
}
function redirectLogin(){
  window.location.href = LOGIN_NEXT;
}

async function api(method, path, body){
  const r = await fetch(API + path, {
    method,
    credentials: "include",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    cache: "no-store",
  });
  if (r.status === 401){
    // Mid-meeting 401 must not blow away the live session; offer re-login in a new tab.
    if (sessionId || running || TranscriptUI.snapshotSegments(transcriptStore).length) handleAuthExpired();
    else redirectLogin();
  }
  let data = null;
  try { data = await r.json(); } catch {}
  if (!r.ok) {
    const msg = (data && data.error && data.error.message) || ("HTTP " + r.status);
    throw new Error(msg);
  }
  return data;
}

function briefFields(){
  return {
    customer: ($("brief-customer").value || "").trim(),
    industry: ($("brief-industry").value || "").trim(),
    role: ($("brief-role").value || "").trim(),
    goal: ($("brief-goal") ? $("brief-goal").value : "").trim(),
    title: sessionTitle || "",
  };
}

function syncBackdrop(){
  const anyOpen = ["history-panel", "kb-panel", "recap-panel", "brief-panel", "vp-panel"].some(id => {
    const el = $(id);
    return el && !el.hidden;
  });
  const bd = $("history-backdrop");
  if (bd) bd.hidden = !anyOpen;
}
function closeAllDrawers(exceptId = ""){
  if (exceptId !== "history-panel") { const e = $("history-panel"); if (e) e.hidden = true; historyOpen = false; }
  if (exceptId !== "kb-panel") { const e = $("kb-panel"); if (e) e.hidden = true; }
  if (exceptId !== "recap-panel") { const e = $("recap-panel"); if (e) e.hidden = true; }
  if (exceptId !== "brief-panel") { const e = $("brief-panel"); if (e) e.hidden = true; }
  if (exceptId !== "vp-panel") { const e = $("vp-panel"); if (e) e.hidden = true; }
  if (exceptId !== "vp-tag-modal") { const e = $("vp-tag-modal"); if (e) e.hidden = true; }
  closeAvPopover();
  syncBackdrop();
}

function briefParts(){
  return [
    ($("brief-customer") ? $("brief-customer").value : "").trim(),
    ($("brief-industry") ? $("brief-industry").value : "").trim(),
    ($("brief-role") ? $("brief-role").value : "").trim(),
    ($("brief-goal") ? $("brief-goal").value : "").trim(),
  ].filter(Boolean);
}

function syncBriefBadge(){
  const parts = briefParts();
  const btn = $("btn-open-brief");
  const lbl = $("launch-brief-label");
  if (btn) btn.classList.toggle("has-val", parts.length > 0);
  if (lbl) lbl.textContent = parts.length > 0 ? "已填背景" : "添加背景";
  const editBtn = $("btn-edit-brief");
  if (editBtn) editBtn.classList.toggle("has-val", parts.length > 0);
}

// Show brief strip in workspace only when user has actually filled meeting context.
function updateBriefBar(){
  const bar = $("brief-bar");
  syncBriefBadge();
  if (!bar) return;
  const parts = briefParts();
  bar.hidden = !(isInWorkspace() && parts.length > 0);
  if (parts.length > 0) $("brief-bar-text").textContent = parts.join(" · ");
}

function openBriefPanel(){
  closeAvPopover();
  const panel = $("brief-panel");
  if (!panel) return;
  panel.hidden = false;
  const active = running || !!sessionId;
  const btn = $("btn-start-brief");
  if (btn) btn.textContent = active ? "保存并生效" : "保存并开始聆听";
  const saveOnly = $("btn-brief-save-only");
  if (saveOnly) saveOnly.hidden = active;
  syncBackdrop();
}

function closeBriefPanel(){
  const panel = $("brief-panel");
  if (panel) panel.hidden = true;
  syncBackdrop();
  updateBriefBar();
}

function setBriefMode(open){
  if (open) openBriefPanel();
  else closeBriefPanel();
}

function syncCaptureModeUI(mode){
  const m = mode === "meeting" ? "meeting" : "mic";
  captureMode = m;
  const chk = $("capture-system-check");
  if (chk) chk.checked = (m === "meeting");
  const addonBtn = $("btn-addon-system");
  const addonLbl = $("addon-system-label");
  if (addonBtn){
    addonBtn.classList.toggle("on", m === "meeting");
    addonBtn.setAttribute("aria-pressed", m === "meeting" ? "true" : "false");
  }
  if (addonLbl){
    addonLbl.textContent = m === "meeting" ? "✓ 已叠加线上会议音（麦 + 系统音）" : "+ 同步收录线上会议音";
  }
  const sysBtn = $("btn-sys-audio");
  const sysLbl = $("btn-sys-audio-label");
  const liveHasSys = !!(meetingStream && meetingStream.getAudioTracks().some(t => t.readyState === "live"));
  const sysActive = running ? liveHasSys : (m === "meeting");
  if (sysBtn) {
    sysBtn.classList.toggle("sys-on", sysActive);
    sysBtn.setAttribute("aria-pressed", sysActive ? "true" : "false");
  }
  if (sysLbl) sysLbl.textContent = running ? (liveHasSys ? "✓ 系统音已连" : "+ 系统音") : (m === "meeting" ? "✓ 已选系统音" : "+ 系统音");
}

async function toggleMidMeetingSystemAudio(){
  if (!running){
    syncCaptureModeUI(captureMode === "meeting" ? "mic" : "meeting");
    return;
  }
  const liveHasSys = !!(meetingStream && meetingStream.getAudioTracks().some(t => t.readyState === "live"));
  if (liveHasSys){
    try { if (displaySource) displaySource.disconnect(); } catch {}
    displaySource = null;
    if (meetingStream){ meetingStream.getTracks().forEach(t => t.stop()); meetingStream = null; }
    syncCaptureModeUI("mic");
    showToast("已关闭线上会议音，继续收录线下麦克风");
    return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia){
    showToast("当前浏览器不支持共享系统音频");
    return;
  }
  try {
    const stream = await navigator.mediaDevices.getDisplayMedia({
      video: true,
      audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false },
    });
    stream.getVideoTracks().forEach(t => t.stop());
    const tracks = stream.getAudioTracks();
    if (!tracks.length){
      stream.getTracks().forEach(t => t.stop());
      showToast("未勾选「共享音频」，请重试并勾选音频");
      return;
    }
    meetingStream = stream;
    if (muted) tracks.forEach(t => { t.enabled = false; });
    tracks[0].addEventListener("ended", () => {
      meetingStream = null;
      try { if (displaySource) displaySource.disconnect(); } catch {}
      displaySource = null;
      syncCaptureModeUI("mic");
      showToast("线上会议音已断开，继续收录麦克风");
    });
    if (audioCtx && (worklet || processor)){
      displaySource = audioCtx.createMediaStreamSource(new MediaStream(tracks));
      displaySource.connect(worklet || processor);
    }
    syncCaptureModeUI("meeting");
    showToast("已叠加线上会议音（麦克风 + 系统音同步收录）");
  } catch {
    showToast("已取消添加线上会议音");
  }
}

function syncMicLabel(){
  const sel = $("mic-select");
  const lbl = $("launch-mic-label");
  if (!sel || !lbl) return;
  const opt = sel.options[sel.selectedIndex];
  const raw = (opt && opt.textContent) || "默认麦克风";
  lbl.textContent = raw.replace(/\s*（[^）]*）\s*$/, "");
  const btn = $("btn-launch-mic");
  if (btn) btn.title = "麦克风：" + raw;
}

function closeAvPopover(){
  const pop = $("av-popover");
  if (pop) pop.hidden = true;
  avAnchor = null;
}

function toggleAvPopover(anchor){
  const pop = $("av-popover");
  if (!pop) return;
  if (!pop.hidden && avAnchor === anchor){
    closeAvPopover();
    return;
  }
  avAnchor = anchor;
  pop.hidden = false;
  populateMicSelect();
  const r = anchor.getBoundingClientRect();
  const pw = Math.min(312, window.innerWidth - 20);
  pop.style.width = pw + "px";
  let left = r.left + r.width / 2 - pw / 2;
  left = Math.max(10, Math.min(left, window.innerWidth - pw - 10));
  pop.style.left = Math.round(left) + "px";
  const ph = pop.offsetHeight || 220;
  if (r.bottom + 8 + ph <= window.innerHeight - 10){
    pop.style.top = Math.round(r.bottom + 8) + "px";
  } else {
    pop.style.top = Math.max(10, Math.round(r.top - ph - 8)) + "px";
  }
}

async function saveBrief(){
  if (!sessionId){
    closeBriefPanel();
    showToast("会议背景已保存");
    return;
  }
  try {
    const view = await api("POST", "/session/" + sessionId + "/brief", briefFields());
    if (view && view.title) sessionTitle = view.title;
    closeBriefPanel();
    showToast("会议背景已更新，下一轮回答生效");
  } catch (err) {
    setModelStatus("背景保存失败：" + (err.message || "失败"), "err");
  }
}

function scheduleSnapshot(){
  if (!sessionId) return;
  clearTimeout(snapshotTimer);
  snapshotTimer = setTimeout(pushSnapshot, 700);
}
async function pushSnapshot({ manualTitle = false } = {}){
  if (!sessionId) return;
  const finals = TranscriptUI.snapshotSegments(transcriptStore);
  const payload = {
    speaker_roles: { ...roles },
    transcript: finals,
    asked_questions: [...askedQuestions],
  };
  if (manualTitle || sessionTitleManual) {
    payload.title = sessionTitle;
    payload.title_manual = true;
  }
  try {
    const view = await api("POST", "/session/" + sessionId + "/snapshot", payload);
    if (view && view.title && !sessionTitleManual && view.title !== sessionTitle) {
      sessionTitle = view.title;
      if ($("framework-title")) $("framework-title").textContent = meetingTitle();
      loadRecentHistory();
    }
  } catch (err) {
    setModelStatus("保存记录失败：" + (err.message || "失败"), "err");
  }
}

async function ensureSession(){
  if (sessionId) return sessionId;
  if (sessionStarting) return sessionStarting;
  sessionStarting = api("POST", "/session/start", briefFields())
    .then(view => {
      sessionId = view.id;
      loadAsked();
      sessionTitle = view.title || sessionTitle;
      if (view.payload) {
        livePayload = view.payload;
        renderWorkspace();
      }
      if (view.payload && view.payload.model_status && view.payload.model_status !== "ok") {
        const err = (view.payload.error && view.payload.error.message) || view.payload.model_status;
        setModelStatus("模型初始结果：" + err, "warn");
      } else {
        setModelStatus("", "");
      }
      scheduleSnapshot();
      return sessionId;
    })
    .finally(() => { sessionStarting = null; });
  return sessionStarting;
}

async function resumeIfNeeded(){
  if (!sessionId) return;
  try { await api("POST", "/session/" + sessionId + "/resume", {}); } catch {}
}

function enqueueTurn(speaker, text, { force = false, utteranceId = "", styleHint = "", noRecord = false } = {}){
  pendingTurns.push({ speaker, text, force, utteranceId, styleHint, noRecord });
  pumpModel();
}

// ---- SSE client for /ask-stream ------------------------------------------
let streamingCard = null; // { id, questionRaw, text } while the answer types out
let searchConfigured = true;

function handleAuthExpired(){
  if (handleAuthExpired._t) return;
  handleAuthExpired._t = setTimeout(() => { delete handleAuthExpired._t; }, 60000);
  setModelStatus("登录已过期：现场记录不受影响，请在新标签页重新登录后回来继续。", "err");
  try { window.open(LOGIN_NEXT, "_blank"); } catch {}
}

async function askStream(body){
  const resp = await fetch(API + "/session/" + sessionId + "/ask-stream", {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (resp.status === 401){ handleAuthExpired(); return; }
  if (!resp.ok || !resp.body) throw new Error("HTTP " + resp.status);
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  const dispatch = (raw) => {
    let event = "message";
    const dataLines = [];
    raw.split("\n").forEach(line => {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
    });
    if (!dataLines.length) return;
    let data = {};
    try { data = JSON.parse(dataLines.join("\n")); } catch { return; }
    onSseEvent(event, data);
  };
  while (true){
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n\n")) >= 0){
      const raw = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      dispatch(raw);
    }
  }
}

function patchStreamingCardBody(){
  const flow = $("cards-flow");
  if (!flow || !streamingCard) return false;
  const art = flow.querySelector('article.acard.streaming');
  if (!art) return false;
  const pill = art.querySelector(".ac-stream-pill");
  if (pill && streamingCard.text) {
    pill.innerHTML = '<i class="ac-stream-dot"></i>正在生成回答';
  }
  const body = art.querySelector(".ac-a");
  if (body) {
    body.innerHTML = answerBodyHtml(streamingCard.text) + '<span class="cursor" aria-hidden="true"></span>';
  }
  return true;
}

function onSseEvent(event, data){
  if (event === "card_init"){
    const preserveManual = !!(streamingCard && streamingCard.manual);
    const alreadyEntered = !!(streamingCard && streamingCard._entered);
    streamingCard = {
      id: data.card_id,
      question: preserveManual ? streamingCard.question : (data.question || ""),
      questionRaw: preserveManual ? streamingCard.questionRaw : (data.question_raw || ""),
      manual: preserveManual || !!data.manual,
      _entered: alreadyEntered,
      text: "",
      kbRefs: data.kb_refs || [],
    };
    renderTimeline();
  } else if (event === "delta" && streamingCard){
    streamingCard.text += data.text || "";
    if (!patchStreamingCardBody()) renderTimeline();
  } else if (event === "note"){
    setModelStatus(data.message || "", "warn");
  } else if (event === "answer_done" && streamingCard){
    const qText = (streamingCard.manual ? streamingCard.question : (data.question || streamingCard.question || streamingCard.questionRaw || "")).trim();
    seenCardIds.add(streamingCard.id);
    answerCards.push({
      id: streamingCard.id,
      created_at: Date.now() / 1000,
      utterance_id: "",
      topic: data.topic || "",
      question: qText,
      question_raw: streamingCard.questionRaw,
      manual: !!streamingCard.manual,
      answer: streamingCard.text || data.answer || "",
      alternatives: [],
      topic_points: [],
      needs_lookup: false,
      lookup_reason: "",
      lookup_query: "",
      verified_note: "",
      sources: [],
      kb_refs: data.kb_refs || streamingCard.kbRefs || [],
      search_status: "idle",
      pinned: false,
    });
    streamingCard = null;
    renderTimeline();
    // Release queue immediately once the spoken answer finishes — never wait 10s for slow workspace/graph!
    modelInflight = false;
    setModelStatus("", "");
    if (pendingTurns.length) pumpModel();
  } else if (event === "workspace_ready" && data.payload){
    livePayload = Object.assign({}, livePayload || {}, data.payload);
    if (data.card_id && data.card_patch){
      const card = answerCards.find(c => c.id === data.card_id);
      if (card){
        const patch = Object.assign({}, data.card_patch);
        if (card.manual || !(patch.question || "").trim()) delete patch.question;
        if (card.manual || !(patch.question_raw || "").trim()) delete patch.question_raw;
        if (card.manual) {
          delete patch.topic;
          delete patch.topic_points;
        }
        Object.assign(card, patch);
      }
    }
    if (data.payload.error || (data.payload.model_status && data.payload.model_status !== "ok")){
      const err = data.payload.error && data.payload.error.message;
      setModelStatus("模型：" + (err || data.payload.model_status), "warn");
    } else {
      setModelStatus("", "");
    }
    renderWorkspace();
  } else if (event === "sources_ready"){
    const card = answerCards.find(c => c.id === data.card_id);
    if (card){
      card.verified_note = data.verified_note || "";
      card.sources = data.sources || [];
      card.search_status = data.search_status || "ready";
      renderTimeline();
    }
  } else if (event === "done"){
    if (data.routing_stats && typeof data.routing_stats === "object"){
      routingStats = Object.assign({ filtered: 0, archived: 0, answered: 0 }, data.routing_stats);
      renderRouterTelemetry();
    }
    if (Array.isArray(data.answer_cards) && data.answer_cards.length){
      const prevById = new Map(answerCards.map(c => [c.id, c]));
      answerCards = data.answer_cards.map(c => {
        const prev = prevById.get(c.id);
        if (!prev) return c;
        const merged = Object.assign({}, c);
        if (!(merged.question || "").trim() && (prev.question || "").trim()) merged.question = prev.question;
        if (!(merged.question_raw || "").trim() && (prev.question_raw || "").trim()) merged.question_raw = prev.question_raw;
        if ((!merged.kb_refs || !merged.kb_refs.length) && prev.kb_refs && prev.kb_refs.length) merged.kb_refs = prev.kb_refs;
        return merged;
      });
    }
    if (data.latency_s != null) setModelStatus("", "");
    streamingCard = null;
    renderTimeline();
    if (data.routed === "archive" && sessionId) {
      scheduleGraphSync();
    }
  } else if (event === "error"){
    setModelStatus(data.message || "生成失败", "err");
  }
}

async function pumpModel(){
  if (modelInflight || !pendingTurns.length) return;
  modelInflight = true;
  setModelStatus("更新中…", "");
  try {
    await ensureSession();
    await resumeIfNeeded();
    const batch = pendingTurns.splice(0, pendingTurns.length);
    const last = batch[batch.length - 1];
    // text 只放最后一句的原话；前面的句子作为独立 context 字段传，
    // 否则「客户：」这类角色标签会被后端当成原话的一部分。
    const text = last.text;
    const context = batch.length > 1
      ? batch.slice(0, -1).map(item => (WHO_LABEL[item.speaker] || "客户") + "：" + item.text).join("\n")
      : "";
    await askStream({
      text,
      context: context || undefined,
      speaker: last.speaker,
      force_answer: !!last.force,
      utterance_id: last.utteranceId || "",
      style_hint: last.styleHint || "",
      no_record: !!last.noRecord || undefined,
    });
    scheduleSnapshot();
  } catch (err) {
    if ((err && err.message === "HTTP 401")) handleAuthExpired();
    else setModelStatus("模型：" + (err.message || "失败"), "err");
  } finally {
    modelInflight = false;
    if (pendingTurns.length) pumpModel();
  }
}

function renderChips(list){
  const el = $("chips");
  const n = list.length;
  $("speaker-count-badge").textContent = n ? (n + "人") : "";
  if (!list.length){
    el.innerHTML = "";
    el.hidden = true;
    el.classList.remove("expanded");
    return;
  }
  el.hidden = false;
  const sortedList = list.slice().sort((a, b) => {
    const na = parseInt(String(a.id || "").replace(/\D+/g, ""), 10);
    const nb = parseInt(String(b.id || "").replace(/\D+/g, ""), 10);
    if (!Number.isNaN(na) && !Number.isNaN(nb) && na !== nb) return na - nb;
    return String(a.id || "").localeCompare(String(b.id || ""));
  });
  const fixedRoles = new Set(["customer", "client", "user", "me", "spk_me"]);
  // Only show unassigned speakers that actually need user tagging; hides redundant "客户 · 客户" / "我 · 我" chips!
  const needsTag = sortedList.filter(s => {
    if (!roles[s.id] && s.role) roles[s.id] = s.role;
    const cur = roles[s.id] || "unset";
    return !fixedRoles.has(s.id) && cur === "unset";
  });
  if (!needsTag.length){
    el.innerHTML = "";
    el.hidden = true;
    el.classList.remove("expanded");
    return;
  }
  const capped = TranscriptUI.capChips(needsTag, chipsExpanded);
  const parts = capped.visible.map(s => {
    const cur = roles[s.id] || "unset";
    const displayId = (window.TranscriptUI && TranscriptUI.prettySpeakerId) ? TranscriptUI.prettySpeakerId(s.id) : s.id;
    const opts = ROLE_OPTS.map(([v,l]) => `<option value="${v}" ${cur===v?"selected":""}>${l}</option>`).join("");
    return `<div class="chip ${escapeHtml(s.id)}">
      <span class="dot"></span>
      <span class="who">${escapeHtml(displayId)}</span>
      <span class="chip-sep" aria-hidden="true">·</span>
      <select data-spk="${escapeHtml(s.id)}" aria-label="为 ${escapeHtml(displayId)} 指定角色">${opts}</select>
    </div>`;
  });
  if (capped.capped) {
    parts.push(`<button type="button" class="chip" id="btn-chips-more">还有 ${capped.hidden} 人</button>`);
  } else if (chipsExpanded && list.length > TranscriptUI.CHIP_CAP) {
    parts.push('<button type="button" class="chip" id="btn-chips-more">收起</button>');
  }
  el.innerHTML = parts.join("");
  el.classList.toggle("expanded", chipsExpanded);
  el.querySelectorAll("select").forEach(sel => {
    sel.addEventListener("change", () => {
      roles[sel.dataset.spk] = sel.value;
      renderTranscript();
      scheduleSnapshot();
    });
  });
  const more = $("btn-chips-more");
  if (more) more.addEventListener("click", () => { chipsExpanded = !chipsExpanded; renderChips(list); });
}

function renderTranscript(){
  const el = $("transcript");
  const animId = lastAnimatedMsgId;
  lastAnimatedMsgId = "";
  const res = TranscriptUI.renderChat(el, transcriptStore, {
    roles,
    speakerNames,
    window: renderWindow,
    animateId: animId,
    emptyText: running
      ? "正在聆听，对话会按说话人实时出现在这里。"
      : (sessionId ? "本场会议无语音转写记录（可能仅使用了底部私密提问）。" : "点击「开始聆听」后，对话会按说话人实时出现在这里。"),
  });
  const older = el.querySelector("[data-older]");
  if (older){
    older.addEventListener("click", () => {
      renderWindow += TranscriptUI.RENDER_WINDOW;
      renderTranscript();
    });
  }
  // Per-bubble actions: fix a mislabelled speaker or force an answer on it.
  const visible = (res && res.visible) || [];
  el.querySelectorAll(".chat-msg").forEach((node, i) => {
    const row = visible[i];
    if (!row) return;
    node.querySelectorAll(".cm-expand").forEach(btn => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        const fold = node.querySelector(".cm-fold");
        if (!fold) return;
        const open = fold.hidden;
        fold.hidden = !open;
        btn.textContent = open ? "收起" : ("展开其余 " + (TranscriptUI.splitSentences(row.text).length - TranscriptUI.FOLD_SENTS) + " 句");
      });
    });
    node.querySelectorAll(".cm-acts button").forEach(btn => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        if (btn.dataset.act === "role" && row.speaker){
          roles[row.speaker] = btn.dataset.val;
          renderChips(liveChipList());
          renderTranscript();
          scheduleSnapshot();
        } else if (btn.dataset.act === "remember" && row.speaker){
          rememberSpeaker(row.speaker);
        } else if (btn.dataset.act === "answer"){
          const speaker = row.speaker ? speakerForModel(row.speaker) : "customer";
          enqueueTurn(speaker, row.text, { force: true, utteranceId: (row.ids && row.ids[0]) || "" });
          if (window.matchMedia("(max-width: 1023px)").matches){
            tab = "answer";
            applyMobileTab();
          }
        }
      });
    });
  });
  if (follow && follow.isFollowing()) follow.scheduleFollow();
}

function meetingTitle(){
  if (sessionTitle && sessionTitle !== "未命名会议") return sessionTitle;
  const nodes = (livePayload && livePayload.nodes) || [];
  const pain = nodes.find(n => n.kind === "pain" && n.label);
  return (pain && pain.label) || ($("brief-customer").value || "").trim() || ($("brief-industry").value || "").trim() || "新会议";
}

// ---- answer card timeline -------------------------------------------------
let answerCards = []; // newest last, from server answer_cards
const expandedCards = new Set();
const cardAltIdx = new Map();
let liveRecap = null;
let recapDismissed = false;

function fmtCardTime(ts){
  if (!ts) return "";
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  return d.toTimeString().slice(0, 5);
}

// 主问题只显示抽象提炼后的问句；原话永不顶替主行（只作小字注脚）。
function cardQuestion(card){
  return ((card && card.question) || "").trim();
}

function sameTextRough(a, b){
  const norm = s => String(s || "").replace(/[\s，,。.!！?？：:；;「」""''()（）]/g, "");
  return norm(a) === norm(b);
}

function cardAlt(card){
  const alts = [card.answer].concat((card.alternatives || []).filter(Boolean));
  if (!alts.length) return "";
  const idx = (cardAltIdx.get(card.id) || 0) % alts.length;
  return alts[idx];
}

// M7: first sentence = the takeaway, enlarged; bulk folds away so the card
// stays scannable mid-meeting. Copy/换说法 still use the full text.
function splitCoreAnswer(text){
  const sents = TranscriptUI.splitSentences(text);
  if (!sents.length) return { core: String(text || ""), rest: [] };
  let core = sents[0];
  let rest = sents.slice(1);
  if (core.length < 12 && rest.length){
    core += rest[0];
    rest = rest.slice(1);
  }
  return { core, rest };
}

function answerBodyHtml(full){
  const raw = String(full || "").trim();
  if (!raw) return "";
  const lines = raw.split(/\n+/).map(s => s.trim()).filter(Boolean);
  const hasBullets = lines.some(l => /^[•·\-*]\s*/.test(l));
  if (hasBullets) {
    let lead = "";
    const bullets = [];
    const paras = [];
    lines.forEach((l, idx) => {
      if (/^[•·\-*]\s*/.test(l)) {
        bullets.push(l.replace(/^[•·\-*]\s*/, "").trim());
      } else if (idx === 0 && !lead) {
        lead = l;
      } else {
        paras.push(l);
      }
    });
    let out = "";
    if (lead) out += '<p class="ac-a-text ac-a-core">' + escapeHtml(lead) + "</p>";
    if (bullets.length) {
      out += '<ul class="ac-bullet-list">' + bullets.map(b => "<li>" + escapeHtml(b) + "</li>").join("") + "</ul>";
    }
    if (paras.length) {
      out += paras.map(s => '<p class="ac-a-text ac-a-rest-text">' + escapeHtml(s) + "</p>").join("");
    }
    return out;
  }
  // Clean flowing answer without intrusive inline "收起/展开全部" interruption
  const { core, rest } = splitCoreAnswer(raw);
  const restP = rest.map(s => '<p class="ac-a-text ac-a-rest-text">' + escapeHtml(s) + "</p>").join("");
  return '<p class="ac-a-text ac-a-core">' + escapeHtml(core) + "</p>" + restP;
}

const ICON_BOOK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/></svg>';
const ICON_GLOBE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>';
const ICON_FILE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>';
const ICON_ALERT = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>';

function cardGroundingHtml(card){
  const badges = [];
  const kbRefs = Array.isArray(card.kb_refs) ? card.kb_refs : [];
  kbRefs.forEach((ref, idx) => {
    const st = ref.source_type || "kb";
    const cls = st === "memory" ? "memory" : st === "ledger" ? "ledger" : st === "mcp" ? "mcp" : "kb";
    const label = ([ref.category, ref.title].filter(Boolean).join(" · ") || "内部口径").replace(/T00:00:00(?:\+\d{2}:\d{2}|Z)?/g, "");
    badges.push('<button type="button" class="src-badge ' + cls + '" data-kb-idx="' + idx + '" title="' + escapeHtml(label) + '（点击查看命中原文）">' + ICON_BOOK + '<span class="src-badge-txt">' + escapeHtml(label) + "</span></button>");
  });
  if (card.verified_note){
    badges.push('<span class="src-badge web">' + ICON_GLOBE + '<span>联网已核实</span></span>');
  }
  if (briefParts().length > 0){
    badges.push('<span class="src-badge ctx">' + ICON_FILE + '<span>会前背景</span></span>');
  }
  if (card.needs_lookup && !card.verified_note){
    badges.push('<span class="src-badge warn">' + ICON_ALERT + '<span>会后核实' + (card.lookup_reason ? " · " + escapeHtml(card.lookup_reason) : "") + "</span></span>");
  }
  if (!badges.length) return "";
  return '<div class="ac-grounding"><div class="ac-badges">' + badges.join("") + '</div><div class="kb-preview" hidden></div></div>';
}

function embeddedFollowupsHtml(){
  const qs = ((livePayload && livePayload.next_questions) || []).map(questionText).filter(Boolean).filter(q => !askedQuestions.has(q));
  if (!qs.length) return "";
  return '<div class="ac-followups">' + qs.slice(0, 2).map(q =>
    '<div class="ac-fu-row">' +
      '<span class="ac-fu-tag">建议追问</span>' +
      '<span class="ac-fu-text">' + escapeHtml(q) + '</span>' +
      '<div class="ac-fu-acts">' +
        '<button type="button" class="ac-fu-btn" data-fu-copy="' + escapeHtml(q) + '">复制</button>' +
        '<button type="button" class="ac-fu-btn" data-fu-ask="' + escapeHtml(q) + '">已问</button>' +
      '</div></div>'
  ).join("") + '</div>';
}

function cardHtml(card, { expanded, showFollowups = false, isLatest = false }){
  const text = cardAlt(card);
  const verify = (card.needs_lookup && !card.verified_note)
    ? '<div class="ac-verify">需要核实' + (card.lookup_reason ? "：" + escapeHtml(card.lookup_reason) : "：答案含未核实信息，现场承诺要谨慎") + "</div>"
    : "";
  let note = "";
  if (card.verified_note){
    const links = (card.sources || []).map(s =>
      '<a href="' + escapeHtml(s.source_url || "") + '" target="_blank" rel="noopener">' +
      escapeHtml(s.source_title || s.title || "来源") + "</a>").join(" · ");
    note = '<div class="ac-note"><span class="ac-note-label">已核实补充 · 可接着说</span><p>' +
      escapeHtml(card.verified_note) + "</p>" +
      (links ? '<div class="ac-links">' + links + "</div>" : "") + "</div>";
  }
  const points = (card.topic_points || []).filter(Boolean);
  const pointsHtml = points.length
    ? '<div class="ac-points"><div class="ac-points-head">要点提示</div><ul class="ac-points-grid">' +
      points.map(p => "<li>" + escapeHtml(p) + "</li>").join("") + "</ul></div>"
    : "";
  const alts = [card.answer].concat((card.alternatives || []).filter(Boolean));
  const qMain = cardQuestion(card);
  const qRaw = (card.question_raw || "").trim();
  const normRaw = qRaw.replace(/[？?。！!，,、\s「」""]/g, "");
  const normMain = (qMain || "").replace(/[？?。！!，,、\s「」""]/g, "");
  const showRaw = qMain && qRaw && !sameTextRough(qMain, qRaw) && !(normRaw && normMain.includes(normRaw));
  let qHtml = "";
  if (qMain){
    qHtml = '<div class="ac-q"><span class="ac-q-tag">问</span><div class="ac-q-body"><p class="ac-q-main">' +
      escapeHtml(qMain) + "</p>" +
      (showRaw ? '<p class="ac-q-raw">原话：「' + escapeHtml(qRaw) + "」</p>" : "") +
      "</div></div>";
  } else if (card.topic){
    qHtml = '<div class="ac-q"><span class="ac-q-tag">题</span><div class="ac-q-body"><p class="ac-q-main">关于「' +
      escapeHtml(card.topic) + "」的现场回应</p></div></div>";
  }
  const isNewCard = !seenCardIds.has(card.id);
  seenCardIds.add(card.id);
  const recencyCls = isLatest ? " is-latest" : (card.pinned ? "" : " is-past");
  return '<article class="acard' + (expanded ? " open" : "") + (card.pinned ? " pinned" : "") + recencyCls + (isNewCard ? " card-enter" : "") +
    '" data-id="' + escapeHtml(card.id) + '">' +
    '<div class="ac-meta">' +
    (isLatest ? '<span class="ac-latest-pill"><i class="ac-latest-dot"></i>最新</span>' : "") +
    (card.topic ? '<span class="ac-topic">' + escapeHtml(card.topic) + "</span>" : "") +
    '<span class="ac-time">' + escapeHtml(fmtCardTime(card.created_at)) + "</span>" +
    '<button type="button" class="ac-pin" data-act="pin">' + (card.pinned ? "已钉住" : "钉住") + "</button></div>" +
    qHtml +
    '<div class="ac-a">' +
    answerBodyHtml(text) + verify + note + "</div>" +
    pointsHtml +
    cardGroundingHtml(card) +
    (showFollowups ? embeddedFollowupsHtml() : "") +
    '<div class="ac-acts">' +
    '<button type="button" data-act="copy">复制话术</button>' +
    (alts.length > 1 ? '<button type="button" data-act="alt">换个切入点</button>' : "") +
    '<button type="button" data-act="shorter" title="按同一问题重新生成 15 秒内可说完的简短版">更简短 (15s)</button>' +
    '<button type="button" data-act="pro" title="按同一问题重新生成更有行业深度的专业版">更专业</button>' +
    "</div></article>";
}

function collapsedHtml(card){
  const q = cardQuestion(card);
  const summary = q || (card.topic ? "关于「" + card.topic + "」" : "") ||
    (card.answer || "").replace(/\s+/g, " ").slice(0, 48);
  return '<button type="button" class="acard-collapsed" data-id="' + escapeHtml(card.id) + '">' +
    '<span class="ac-time">' + escapeHtml(fmtCardTime(card.created_at)) + "</span>" +
    '<span class="ac-sum">' + escapeHtml((card.topic && q ? "【" + card.topic + "】" : "") + summary) + "</span></button>";
}

function renderTimeline(){
  const flow = $("cards-flow");
  if (!flow) return;
  document.body.classList.toggle("idle", !isInWorkspace());
  const pinZone = $("pin-zone");
  const pinnedEl = $("pinned-cards");
  const items = answerCards.slice().sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
  const pinnedItems = items.filter(c => c.pinned);
  const rest = items.filter(c => !c.pinned);
  if (pinnedItems.length){
    pinZone.hidden = false;
    pinnedEl.innerHTML = pinnedItems.map(c => cardHtml(c, { expanded: true })).join("");
  } else {
    pinZone.hidden = true;
    pinnedEl.innerHTML = "";
  }
  let html = "";
  if (streamingCard){
    const streamKb = (streamingCard.kbRefs || []).map(ref => {
      const st = ref.source_type || "kb";
      const cls = st === "memory" ? "memory" : st === "ledger" ? "ledger" : st === "mcp" ? "mcp" : "kb";
      const rawLbl = [ref.category, ref.title].filter(Boolean).join(" · ") || "内部口径";
      const cleanLbl = rawLbl.replace(/T00:00:00(?:\+\d{2}:\d{2}|Z)?/g, "");
      return '<span class="src-badge ' + cls + '" title="' + escapeHtml(cleanLbl) + '">' + ICON_BOOK + '<span class="src-badge-txt">' + escapeHtml(cleanLbl) + "</span></span>";
    }).join("");
    const bodyHtml = streamingCard.text
      ? answerBodyHtml(streamingCard.text) + '<span class="cursor" aria-hidden="true"></span>'
      : '<div class="ac-skel-wrap" aria-label="正在生成回答"><div class="ac-skel s1"></div><div class="ac-skel s2"></div><div class="ac-skel s3"></div></div>';
    const enterCls = streamingCard._entered ? "" : " card-enter";
    streamingCard._entered = true;
    html += '<article class="acard open streaming' + enterCls + '" data-id="' + escapeHtml(streamingCard.id) + '">' +
      '<div class="ac-meta"><span class="ac-stream-pill"><i class="ac-stream-dot"></i>' + (streamingCard.text ? "正在生成回答" : "正在检索并组织回答…") + '</span></div>' +
      '<div class="ac-q"><span class="ac-q-tag">问</span><div class="ac-q-body"><p class="ac-q-main">' + escapeHtml(streamingCard.question || streamingCard.questionRaw) + "</p></div></div>" +
      '<div class="ac-a">' + bodyHtml + '</div>' +
      (streamKb ? '<div class="ac-grounding"><div class="ac-badges">' + streamKb + "</div></div>" : "") +
      "</article>";
  }
  rest.forEach((c, i) => {
    if (!streamingCard && i === 0){
      expandedCards.add(c.id);
    }
    const isTopCard = !streamingCard && i === 0;
    html += expandedCards.has(c.id) ? cardHtml(c, { expanded: true, showFollowups: isTopCard, isLatest: isTopCard }) : collapsedHtml(c);
  });
  flow.innerHTML = html;
  const hasCards = !!(answerCards.length || streamingCard);
  const segCount = TranscriptUI.snapshotSegments(transcriptStore).length;
  const isActive = running || demoRunning;
  const isHistoryNoCards = !!(sessionId && segCount > 0 && !hasCards && !isActive);
  const waiting = $("ans-waiting");
  if (waiting) {
    waiting.hidden = hasCards || isActive;
    const rt = waiting.querySelector(".ready-title");
    const lbtn = waiting.querySelector("#btn-launch-start span");
    const dbtn = waiting.querySelector("#btn-demo-run");
    const presets = waiting.querySelector(".preset-grid");
    if (rt) rt.textContent = isHistoryNoCards ? `已载入历史会议（${segCount} 句转写 · 暂无应答卡片）` : "准备就绪，随时开会";
    if (lbtn) lbtn.textContent = isHistoryNoCards ? "继续聆听" : "开始聆听";
    if (dbtn) dbtn.hidden = isHistoryNoCards;
    if (presets) presets.hidden = isHistoryNoCards;
  }
  const ls = $("listening-stage");
  if (ls) ls.hidden = hasCards || !isActive;
  ensureListeningWave();
  // Show top-right "继续聆听" for any loaded/active historical meeting; hide only on fresh empty launchpad
  const topStart = $("btn-start");
  if (topStart) topStart.hidden = isActive || (!hasCards && !isHistoryNoCards);
  flow.querySelectorAll(".ac-fu-btn[data-fu-copy]").forEach(btn => {
    btn.addEventListener("click", () => copyText(btn.dataset.fuCopy || "", "追问已复制"));
  });
  flow.querySelectorAll(".ac-fu-btn[data-fu-ask]").forEach(btn => {
    btn.addEventListener("click", () => {
      const q = btn.dataset.fuAsk || "";
      if (!q) return;
      askedQuestions.add(q);
      saveAsked();
      renderTimeline();
      renderMinutes(livePayload);
      scheduleSnapshot();
    });
  });
  flow.querySelectorAll(".acard-collapsed").forEach(btn => {
    btn.addEventListener("click", () => {
      expandedCards.add(btn.dataset.id);
      renderTimeline();
    });
  });
  flow.querySelectorAll(".ac-expand").forEach(btn => {
    btn.addEventListener("click", () => {
      const card2 = btn.closest(".acard");
      const rest = card2 && card2.querySelector(".ac-a-rest");
      if (!rest) return;
      rest.hidden = !rest.hidden;
      btn.textContent = rest.hidden ? "展开全部" : "收起";
    });
  });
  flow.querySelectorAll(".acard").forEach(node => bindCardActions(node));
  pinnedEl.querySelectorAll(".acard").forEach(node => bindCardActions(node));
  pinnedEl.querySelectorAll(".ac-expand").forEach(btn => {
    btn.addEventListener("click", () => {
      const rest = btn.closest(".ac-a") && btn.closest(".ac-a").querySelector(".ac-a-rest");
      if (!rest) return;
      rest.hidden = !rest.hidden;
      btn.textContent = rest.hidden ? "展开全部" : "收起";
    });
  });
}

function bindCardActions(node){
  const id = node.dataset.id;
  const card = answerCards.find(c => c.id === id);
  if (!card) return;
  node.querySelectorAll(".src-badge[data-kb-idx]").forEach(btn => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const idx = Number(btn.dataset.kbIdx || 0);
      const ref = (card.kb_refs || [])[idx];
      const box = node.querySelector(".kb-preview");
      if (!ref || !box) return;
      const same = !box.hidden && box.dataset.activeIdx === String(idx);
      node.querySelectorAll(".src-badge[data-kb-idx]").forEach(b => b.classList.remove("on"));
      if (same){
        box.hidden = true;
        box.dataset.activeIdx = "";
      } else {
        btn.classList.add("on");
        box.dataset.activeIdx = String(idx);
        box.innerHTML = '<div class="kb-preview-title">' + escapeHtml([ref.category, ref.title].filter(Boolean).join(" · ")) + "</div><div>" + escapeHtml(ref.snippet || "") + "</div>";
        box.hidden = false;
      }
    });
  });
  node.querySelectorAll(".ac-acts button, .ac-pin").forEach(btn => {
    btn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      const act = btn.dataset.act;
      if (act === "copy"){
        copyText(cardAlt(card) || "", "答案已复制");
        const prev = btn.textContent;
        btn.classList.add("copied");
        btn.textContent = "已复制 ✓";
        setTimeout(() => { btn.classList.remove("copied"); btn.textContent = prev; }, 1100);
      } else if (act === "alt"){
        cardAltIdx.set(id, ((cardAltIdx.get(id) || 0) + 1));
        renderTimeline();
      } else if (act === "pin"){
        card.pinned = !card.pinned;
        renderTimeline();
        try { await api("POST", "/session/" + sessionId + "/pin", { card_id: id }); }
        catch (err) { card.pinned = !card.pinned; renderTimeline(); setModelStatus("钉住失败：" + err.message, "err"); }
      } else if (act === "shorter" || act === "pro"){
        const hint = act === "shorter" ? "用更简短的说法，不超过两句" : "用更专业、更有行业深度的说法";
        const srcQ = (card.question_raw || cardQuestion(card) || card.topic || (card.answer || "").slice(0, 80)).trim();
        if (srcQ) enqueueTurn("customer", srcQ, { force: true, styleHint: hint });
      }
    });
  });
}

function renderAnswer(payload){ // kept name: legacy callers renderWorkspace
  renderTimeline();
}

let graphCanvas = null;

function ensureGraphCanvas(){
  if (!graphCanvas && window.BusinessGraphCanvas && $("graph-frame")) {
    graphCanvas = new window.BusinessGraphCanvas($("graph-frame"), {
      onNodeClick(label){
        if (label) highlightNodeInChat(label);
      },
      onNodeAsk(label){
        if (!label) return;
        enqueueTurn("customer", "围绕「" + label + "」这个点，给我一段能直接说的话", { force: true, noRecord: true });
        centerTab = "answer";
        applyCenterTab();
        if (window.matchMedia("(max-width: 1023px)").matches){
          tab = "answer";
          applyMobileTab();
        }
      },
    });
  }
  return graphCanvas;
}

let graphSyncTimer = 0;
function scheduleGraphSync(delayMs = 4500){
  if (!sessionId) return;
  clearTimeout(graphSyncTimer);
  graphSyncTimer = setTimeout(() => { syncSessionWorkspaceQuietly(); }, delayMs);
}
async function syncSessionWorkspaceQuietly(){
  if (!sessionId) return;
  const sid = sessionId;
  try {
    const view = await api("GET", "/session/" + encodeURIComponent(sid));
    if (sessionId !== sid || !view) return;
    if (view.title && !sessionTitleManual && view.title !== sessionTitle) {
      sessionTitle = view.title;
      if ($("framework-title")) $("framework-title").textContent = meetingTitle();
      loadRecentHistory();
    }
    if (view.payload && typeof view.payload === "object") {
      const prevN = ((livePayload && livePayload.nodes) || []).length;
      const nextN = (view.payload.nodes || []).length;
      const prevE = ((livePayload && livePayload.edges) || []).length;
      const nextE = (view.payload.edges || []).length;
      livePayload = Object.assign({}, livePayload || {}, view.payload);
      if (nextN !== prevN || nextE !== prevE || centerTab === "graph") {
        renderGraph(livePayload);
        renderMinutes(livePayload);
        renderObjections();
        renderQuestions();
      }
    }
  } catch {}
}

function renderGraph(payload){
  $("framework-title").textContent = meetingTitle();
  const nodes = (payload && payload.nodes) || [];
  const edges = (payload && payload.edges) || [];
  const gcBadge = $("graph-count");
  if (gcBadge) {
    gcBadge.textContent = String(nodes.length);
    gcBadge.hidden = nodes.length === 0;
  }
  const gc = ensureGraphCanvas();
  if (gc) {
    gc.render({ nodes, edges, title: meetingTitle() }, true);
  }
  const keys = (payload && payload.keywords || []).map(k => `<span>${escapeHtml(k.text || k)}</span>`).join("");
  $("keywords").innerHTML = keys;
}

function highlightNodeInChat(label){
  if (!label) return;
  const chat = $("transcript");
  if (!chat) return;
  const res = TranscriptUI.renderChat(chat, transcriptStore, { roles, window: renderWindow });
  const visible = (res && res.visible) || [];
  const nodes = chat.querySelectorAll(".chat-msg");
  let firstHit = null;
  nodes.forEach((node, i) => {
    const row = visible[i];
    const hit = row && (row.text || "").includes(label);
    node.classList.toggle("hl", !!hit);
    if (hit && !firstHit) firstHit = node;
  });
  if (firstHit){
    firstHit.scrollIntoView({ behavior: "smooth", block: "center" });
    showToast("已在对话中定位相关原话");
    setTimeout(() => nodes.forEach(n => n.classList.remove("hl")), 4000);
  } else {
    showToast("对话里没有出现「" + label + "」的原话");
  }
}

function drawEdges(edges){
  const svg = $("wires");
  const frame = $("graph-frame");
  if (!svg || !frame) return;
  const fr = frame.getBoundingClientRect();
  const w = Math.max(1, frame.clientWidth);
  const h = Math.max(1, frame.clientHeight);
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  svg.setAttribute("width", w);
  svg.setAttribute("height", h);
  const paths = ['<defs><linearGradient id="line-grad" x1="0%" y1="0%" x2="100%" y2="0%"><stop offset="0%" stop-color="#DC2626" stop-opacity="0.72"/><stop offset="50%" stop-color="#D97706" stop-opacity="0.9"/><stop offset="100%" stop-color="#0D9488" stop-opacity="0.9"/></linearGradient></defs>'];
  edges.forEach(e => {
    const a = frame.querySelector('[data-id="'+CSS.escape(e.from)+'"]');
    const b = frame.querySelector('[data-id="'+CSS.escape(e.to)+'"]');
    if (!a || !b) return;
    const ra = a.getBoundingClientRect();
    const rb = b.getBoundingClientRect();
    const x1 = ra.left - fr.left + ra.width / 2;
    const y1 = ra.top - fr.top + ra.height / 2;
    const x2 = rb.left - fr.left + rb.width / 2;
    const y2 = rb.top - fr.top + rb.height / 2;
    const mx = (x1 + x2) / 2;
    paths.push(`<path d="M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}"></path>`);
  });
  svg.innerHTML = paths.join("");
}

function questionText(q){
  return typeof q === "string" ? q : ((q && q.text) || "");
}

function askedStoreKey(){
  return "live-assist-asked:" + (sessionId || "none");
}
function loadAsked(){
  try {
    askedQuestions = new Set(JSON.parse(localStorage.getItem(askedStoreKey()) || "[]"));
  } catch {
    askedQuestions = new Set();
  }
}
function saveAsked(){
  try {
    localStorage.setItem(askedStoreKey(), JSON.stringify([...askedQuestions].slice(-30)));
  } catch {}
}
function toggleAsked(q){
  if (!q) return;
  if (askedQuestions.has(q)) askedQuestions.delete(q);
  else askedQuestions.add(q);
  saveAsked();
  scheduleSnapshot();
  renderWorkspace();
}
function showToast(msg){
  const el = $("toast");
  if (!el) return;
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => { el.hidden = true; }, 1600);
}
async function copyText(text, label){
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    showToast(label || "已复制");
  } catch {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      showToast(label || "已复制");
    } catch {
      showToast("复制失败，请手动选择文本");
    }
  }
}

function renderMinutes(payload){
  const el = $("minutes");
  if (!el) return;
  const nodes = (payload && payload.nodes) || [];
  const turns = TranscriptUI.buildTurns(transcriptStore) || [];
  const hasRecap = !!(liveRecap && Object.keys(liveRecap).length);
  if (!nodes.length && !turns.length && !hasRecap){
    el.innerHTML = '<div class="minutes-empty">对话开始后，这里会自动沉淀高层结论、客户诉求、异议与行动项；会后可一键生成正式复盘。</div>';
    return;
  }
  const sec = (title, bodyHtml, extraCls = "") =>
    `<section class="min-sec ${extraCls}"><div class="min-sec-h">${escapeHtml(title)}</div>${bodyHtml}</section>`;

  const metaParts = [
    turns.length ? `${turns.length} 句发言` : "",
    nodes.length ? `${nodes.length} 个要点` : "",
  ].filter(Boolean).join(" · ");

  let html = `<div class="min-header">
    <div class="min-header-top">
      <div class="min-doc-title">${escapeHtml(meetingTitle() || "当前会议")}</div>
      ${metaParts ? `<div class="min-doc-meta">${escapeHtml(metaParts)}</div>` : ""}
    </div>
    <div class="min-actions">
      <button type="button" class="btn-primary btn-mini" id="btn-min-recap">${hasRecap ? "更新复盘" : "生成正式复盘"}</button>
      <button type="button" class="btn-ghost btn-mini" id="btn-min-copy-md">复制纪要</button>
      <button type="button" class="btn-ghost btn-mini" id="btn-min-copy-tx">复制转写</button>
    </div>
  </div>`;

  // 1. 高层总结
  if (hasRecap && liveRecap.executive_summary && liveRecap.executive_summary.length){
    html += sec("高层总结", '<ul class="min-ul">' + liveRecap.executive_summary.map(s => `<li>${escapeHtml(s)}</li>`).join("") + "</ul>", "min-sec-accent");
  }

  // 2. 客户核心诉求
  if (hasRecap && liveRecap.customer_needs && liveRecap.customer_needs.length){
    html += sec("客户核心诉求", '<ul class="min-ul">' + liveRecap.customer_needs.map(s => `<li>${escapeHtml(s)}</li>`).join("") + "</ul>");
  }

  // 3. 关键异议与回应
  if (hasRecap && liveRecap.objections_and_answers && liveRecap.objections_and_answers.length){
    html += sec("关键异议与回应", liveRecap.objections_and_answers.map(o =>
      `<div class="min-qa">
        <div class="min-qa-q"><span class="min-tag warn">异议</span><span>${escapeHtml(o.objection || "")}</span></div>
        <div class="min-qa-a"><span class="min-tag ok">回应</span><span>${escapeHtml(o.answer || "")}</span></div>
      </div>`).join(""));
  }

  // 4. 行动项 & 口头承诺
  if (hasRecap && Array.isArray(liveRecap.action_items) && liveRecap.action_items.length){
    html += sec("行动项", '<ul class="min-action-list">' + liveRecap.action_items.map(a => {
      const badges = [a.owner ? `<span class="min-chip">${escapeHtml(a.owner)}</span>` : "", a.due_hint ? `<span class="min-chip muted">${escapeHtml(a.due_hint)}</span>` : ""].filter(Boolean).join("");
      return `<li><span class="min-act-txt">${escapeHtml(a.task || "")}</span>${badges ? `<span class="min-act-meta">${badges}</span>` : ""}</li>`;
    }).join("") + "</ul>");
  }
  if (hasRecap && liveRecap.commitments && liveRecap.commitments.length){
    html += sec("已口头承诺（发出前请核实）", '<ul class="min-ul min-commit-ul">' + liveRecap.commitments.map(s => `<li>${escapeHtml(s)}</li>`).join("") + "</ul>");
  }

  // 5. 跟进话术
  if (hasRecap && liveRecap.followup_message){
    html += sec("会后跟进话术", `<div class="min-follow-box">
      <p class="min-follow-txt">${escapeHtml(liveRecap.followup_message)}</p>
      <div class="min-follow-foot"><button type="button" class="btn-ghost btn-mini" id="btn-min-copy-follow">复制话术</button></div>
    </div>`);
  }

  // 6. 业务要点（紧凑结构化行布局，告别啰嗦缩进列表）
  if (nodes.length){
    const kindTone = { pain: "warn", cause: "danger", ai_entry: "blue", outcome: "ok", input: "muted", process: "muted" };
    const groups = {};
    nodes.forEach(n => {
      const k = n.kind || "other";
      (groups[k] = groups[k] || []).push(n);
    });
    const rows = Object.keys(groups).map(k => {
      const lbl = KIND_LABEL[k] || k;
      const tone = kindTone[k] || "muted";
      const pills = groups[k].map(n =>
        `<span class="min-node-pill" title="${escapeHtml(n.body || n.label)}">${escapeHtml(n.label)}</span>`
      ).join("");
      return `<div class="min-kv-row"><span class="min-k-badge ${tone}">${escapeHtml(lbl)}</span><div class="min-v-pills">${pills}</div></div>`;
    }).join("");
    html += sec(hasRecap ? "业务图谱要点" : "实时业务要点", `<div class="min-kv-list">${rows}</div>`);
  }

  // 7. 追问清单
  if (!(hasRecap && liveRecap.action_items && liveRecap.action_items.length)){
    const qs = ((payload && payload.next_questions) || []).map(questionText).filter(Boolean);
    if (qs.length){
      html += sec("建议追问", '<ul class="min-ul">' + qs.map(q =>
        `<li>${askedQuestions.has(q) ? "✓ " : ""}${escapeHtml(q)}</li>`).join("") + "</ul>");
    }
  }

  if (!hasRecap && !nodes.length && !((payload && payload.next_questions) || []).length){
    html += '<div class="minutes-empty" style="margin-top:8px">点击上方「生成正式复盘」，即可基于当前对话自动提炼高层总结、客户诉求、异议回应与行动项。</div>';
  }

  el.innerHTML = html;
  const recapBtn = $("btn-min-recap");
  if (recapBtn) recapBtn.addEventListener("click", generateRecap);
  const copyMdBtn = $("btn-min-copy-md");
  if (copyMdBtn) copyMdBtn.addEventListener("click", () => {
    if (liveRecap) copyText(recapMarkdown(liveRecap), "已复制完整复盘纪要");
    else copyMinutes();
  });
  const copyTxBtn = $("btn-min-copy-tx");
  if (copyTxBtn) copyTxBtn.addEventListener("click", copyTranscript);
  const copyFollowBtn = $("btn-min-copy-follow");
  if (copyFollowBtn) copyFollowBtn.addEventListener("click", () => {
    if (liveRecap && liveRecap.followup_message) copyText(liveRecap.followup_message, "已复制跟进话术");
  });
}

// Suggested follow-up questions live in a always-visible rail on top of the
// work pane — during a meeting nobody scrolls into the minutes tab for them.
function renderQuestions(){
  const el = $("q-rail");
  if (el) { el.innerHTML = ""; el.hidden = true; }
  // Suggested follow-ups are embedded inside the latest expanded answer card.
}

function bumpHudVal(id, nextText){
  const el = $(id);
  if (!el) return;
  if (el.textContent !== nextText){
    el.textContent = nextText;
    el.classList.remove("bump");
    void el.offsetWidth;
    el.classList.add("bump");
  }
}

function renderRouterTelemetry(){
  const el = $("rt-text");
  const f = Number(routingStats.filtered || 0);
  const a = Number(routingStats.archived || 0);
  const ans = Number(routingStats.answered || answerCards.length || 0);
  const quiet = f + a;
  if (el){
    if (!quiet && !ans) el.textContent = "降噪就绪";
    else el.textContent = "已过滤 " + quiet + " · 捕捉 " + ans;
  }
  const hud = $("hud-strip");
  if (hud){
    const showHud = answerCards.length > 0;
    hud.hidden = !showHud;
    bumpHudVal("hud-captured", String(ans));
    bumpHudVal("hud-filtered", String(quiet));
    const kbHits = answerCards.reduce((sum, c) => sum + ((c.kb_refs && c.kb_refs.length) || 0), 0);
    bumpHudVal("hud-kb", String(kbHits));
  }
  const lsSub = $("ls-sub");
  if (lsSub){
    lsSub.textContent = quiet > 0
      ? ("已静默过滤 " + quiet + " 句寒暄与杂音 · 随时准备递招")
      : "自动过滤寒暄与杂音，客户提出真实问题时即时递招";
  }
  const ac = $("answer-count");
  if (ac){
    ac.hidden = answerCards.length <= 0;
    ac.textContent = String(answerCards.length);
  }
}

function renderSignals(payload){
  const bar = $("signals-bar");
  if (!bar) return;
  const sigs = (payload && Array.isArray(payload.signals)) ? payload.signals : [];
  if (!sigs.length){
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  bar.hidden = false;
  bar.innerHTML = sigs.map(s =>
    '<span class="sig-pill ' + escapeHtml(s.tone || "neutral") + '">' + escapeHtml(s.label || "") + "</span>"
  ).join("");
}

function renderRadar(payload){
  const el = $("radar-content");
  const badge = $("radar-badge");
  const objs = (payload && Array.isArray(payload.objections)) ? payload.objections : [];
  const cmts = (payload && Array.isArray(payload.commitments)) ? payload.commitments : [];
  const openCount = objs.filter(o => o.status !== "addressed").length;
  const addressedCount = objs.length - openCount;
  if (badge){
    badge.hidden = openCount <= 0;
    badge.textContent = String(openCount);
  }
  if ($("hud-obj")){
    $("hud-obj").textContent = objs.length ? (addressedCount + "/" + objs.length) : "0/0";
  }
  const arc = $("hud-obj-arc");
  if (arc){
    const ratio = objs.length ? (addressedCount / objs.length) : 0;
    arc.setAttribute("stroke-dashoffset", String(Math.round(88 * (1 - ratio))));
    arc.setAttribute("stroke", openCount > 0 ? "#D97706" : "#059669");
  }
  if (!el) return;
  if (!objs.length && !cmts.length){
    el.hidden = true;
    el.innerHTML = "";
    return;
  }
  el.hidden = false;
  let html = "";
  if (objs.length){
    html += '<div class="min-card radar-sec"><div class="radar-sec-head"><h3 class="min-card-h" style="margin:0">异议拆弹清单</h3><span class="radar-count">' +
      openCount + " 待回应 / 共 " + objs.length + "</span></div>" +
      '<div class="radar-list">' + objs.map(o => {
        const isOpen = o.status !== "addressed";
        const cls = "obj-item " + (isOpen ? "open" : "addressed") + (o.severity === "high" ? " high" : "");
        return '<div class="' + cls + '">' +
          '<div class="obj-top"><span class="obj-st ' + (isOpen ? "open" : "addressed") + '">' +
          (isOpen ? (o.severity === "high" ? "关键卡点 · 待回应" : "待回应") : "已回应 ✓") + "</span>" +
          (isOpen ? '<button type="button" class="obj-reply-btn" data-obj="' + escapeHtml(o.text || "") + '">补答此异议 →</button>' : "") +
          '</div><div class="obj-text">' + escapeHtml(o.text || "") + "</div></div>";
      }).join("") + "</div></div>";
  }
  if (cmts.length){
    html += '<div class="min-card radar-sec"><div class="radar-sec-head"><h3 class="min-card-h" style="margin:0">口头承诺守护</h3>' +
      '<button type="button" class="btn-ghost btn-mini" id="btn-copy-commitments">复制承诺</button></div>' +
      '<div class="radar-list">' + cmts.map(c => {
      const isClient = (c.owner || "").includes("客户");
      return '<div class="cmt-item"><div class="cmt-top"><span class="cmt-owner' + (isClient ? " client" : "") + '">' +
        escapeHtml(c.owner || "我方") + "</span>" +
        (c.due_hint ? '<span class="cmt-due">截止 · ' + escapeHtml(c.due_hint) + "</span>" : "") +
        '</div><div class="cmt-text">' + escapeHtml(c.text || "") + "</div></div>";
    }).join("") + "</div></div>";
  }
  el.innerHTML = html;

  el.querySelectorAll(".obj-reply-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      const q = btn.dataset.obj || "";
      if (!q) return;
      enqueueTurn("customer", "针对客户的这个顾虑，请给我一段稳妥且有说服力的回应：" + q, { force: true, noRecord: true });
      if (window.matchMedia("(max-width: 1023px)").matches){
        tab = "answer";
        applyMobileTab();
      }
    });
  });
  const copyCmt = $("btn-copy-commitments");
  if (copyCmt){
    copyCmt.addEventListener("click", () => {
      const txt = cmts.map(c => "- [" + (c.owner || "我方") + "] " + c.text + (c.due_hint ? "（" + c.due_hint + "）" : "")).join("\n");
      copyText(txt, "承诺清单已复制");
    });
  }
}

function renderWorkspace(){
  renderAnswer(livePayload);
  renderGraph(livePayload);
  renderSignals(livePayload);
  renderRadar(livePayload);
  renderMinutes(livePayload);
  renderQuestions();
  renderRouterTelemetry();
}

function liveChipList(){
  return TranscriptUI.uniqueSpeakers(transcriptStore, speakersMeta, roles);
}

function buildMinutesText(){
  const payload = livePayload || {};
  const lines = ["# " + meetingTitle()];
  const turns = TranscriptUI.buildTurns(transcriptStore) || [];
  if (turns.length){
    lines.push("", "## 时间线");
    turns.slice(-40).forEach(t => {
      const who = t.speaker ? roleLabel(t.speaker) : "未识别";
      const when = t.wall_ms ? "[" + TranscriptUI.fmtClock(t.wall_ms) + "] " : "";
      lines.push("- " + when + who + "：" + String(t.text || "").replace(/\s+/g, " "));
    });
  }
  const nodes = payload.nodes || [];
  const groups = {};
  nodes.forEach(n => {
    const key = KIND_LABEL[n.kind] || n.kind || "其他";
    (groups[key] = groups[key] || []).push(n);
  });
  Object.keys(groups).forEach(key => {
    lines.push("", "## " + key);
    groups[key].forEach(n => lines.push("- " + n.label + (n.body ? "：" + n.body : "")));
  });
  const qs = (payload.next_questions || []).map(questionText).filter(Boolean);
  if (qs.length){
    lines.push("", "## 建议追问");
    qs.forEach(q => lines.push((askedQuestions.has(q) ? "- [已问] " : "- ") + q));
  }
  return lines.join("\n");
}

function buildTranscriptText(){
  const turns = TranscriptUI.buildTurns(transcriptStore) || [];
  return turns.map(t => (t.speaker ? roleLabel(t.speaker) : "未识别") + "：" + t.text).join("\n");
}

function formatTimer(ms){
  const s = Math.max(0, Math.floor(ms / 1000));
  const m = Math.floor(s / 60);
  return String(m).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
}
function tickTimer(){
  if (!running || !recStartedAt || muted) return;
  $("rec-timer").textContent = formatTimer(Date.now() - recStartedAt - pausedTotalMs);
}

function applyMobileTab(){
  const narrow = window.matchMedia("(max-width: 1023px)").matches;
  document.querySelectorAll(".mobile-tabs .tab").forEach(btn => {
    const on = btn.dataset.tab === tab;
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-selected", on ? "true" : "false");
  });
  document.querySelectorAll(".pane").forEach(p => {
    if (narrow) p.hidden = p.dataset.pane !== tab;
    else p.hidden = false;
  });
  applyCenterTab();
  if (livePayload && livePayload.edges) requestAnimationFrame(() => drawEdges(livePayload.edges));
}

function applyCenterTab(){
  document.querySelectorAll(".vtab").forEach(btn => {
    const on = btn.dataset.vtab === centerTab;
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-selected", on ? "true" : "false");
  });
  if ($("view-answer")) $("view-answer").hidden = centerTab !== "answer";
  if ($("view-graph")) $("view-graph").hidden = centerTab !== "graph";
  if (centerTab === "graph") {
    syncSessionWorkspaceQuietly();
    requestAnimationFrame(() => {
      const gc = ensureGraphCanvas();
      if (gc && typeof gc.resize === "function") gc.resize();
      if (livePayload) renderGraph(livePayload);
    });
  }
  if (centerTab === "graph" && graphCanvas) {
    requestAnimationFrame(() => graphCanvas.fitToView());
  }
}

function applyRightTab(){
  if (rightTab === "radar") rightTab = "minutes";
  document.querySelectorAll(".rtab").forEach(btn => {
    const on = btn.dataset.rtab === rightTab;
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-selected", on ? "true" : "false");
  });
  if ($("rview-transcript")) $("rview-transcript").hidden = rightTab !== "transcript";
  if ($("view-minutes")) $("view-minutes").hidden = rightTab !== "minutes";
}

function openRightTab(name){
  rightTab = name || "transcript";
  applyRightTab();
  if (document.body.classList.contains("focus")) {
    document.body.classList.remove("focus");
    const fb = $("btn-focus");
    if (fb) fb.classList.remove("on");
  }
  if (window.matchMedia("(max-width: 1023px)").matches){
    tab = "chat";
    applyMobileTab();
  }
}

async function initUserMenu(){
  const btn = $("btn-user-menu");
  const pop = $("user-popover");
  if (!btn || !pop) return;

  const setUserUI = (u) => {
    currentUser = u;
    const nameEl = $("user-name");
    const avEl = $("user-avatar");
    const upName = $("up-name");
    const upAv = $("up-avatar");
    const upSub = $("up-sub");
    if (!u) {
      if (nameEl) nameEl.textContent = "去登录";
      if (avEl) avEl.textContent = "?";
      if (upName) upName.textContent = "未登录";
      if (upAv) upAv.textContent = "?";
      if (upSub) upSub.textContent = "登录后查看个人专属会议与知识库";
      return;
    }
    const label = u.displayName || u.name || u.username || "已登录";
    const initial = label.trim().slice(0, 1).toUpperCase();
    if (nameEl) nameEl.textContent = label;
    if (avEl) avEl.textContent = initial;
    if (upName) upName.textContent = label;
    if (upAv) upAv.textContent = initial;
    if (upSub) upSub.textContent = (u.username && u.username !== label ? "@" + u.username + " · " : "") + "个人独立空间 · 数据已隔离";
  };

  // Resolve current platform user identity
  const tryFetchUser = async (url) => {
    try {
      const r = await fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!r.ok) return null;
      const d = await r.json();
      const u = (d && d.user) || d;
      if (u && (u.username || u.displayName || u.name || u.id)) return u;
    } catch {}
    return null;
  };
  const me = (await tryFetchUser("/api/auth/me")) || (await tryFetchUser("/api/platform-auth/me"));
  setUserUI(me);

  btn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    if (!currentUser) {
      window.location.href = LOGIN_NEXT;
      return;
    }
    const nextHidden = !pop.hidden;
    pop.hidden = nextHidden;
    btn.setAttribute("aria-expanded", nextHidden ? "false" : "true");
  });
  document.addEventListener("click", (ev) => {
    if (!pop.hidden && !ev.target.closest("#user-menu-wrap")) {
      pop.hidden = true;
      btn.setAttribute("aria-expanded", "false");
    }
  });

  const doLogoutAndRedirect = async () => {
    pop.hidden = true;
    try { await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" }); } catch {}
    try {
      Object.keys(localStorage).forEach(k => {
        if (k.startsWith("live-assist") && k !== "live-assist-mic") localStorage.removeItem(k);
      });
    } catch {}
    window.location.href = LOGIN_NEXT;
  };
  const swBtn = $("btn-switch-account");
  const outBtn = $("btn-logout");
  if (swBtn) swBtn.addEventListener("click", doLogoutAndRedirect);
  if (outBtn) outBtn.addEventListener("click", doLogoutAndRedirect);
}

function render(){
  const inWs = isInWorkspace();
  document.body.classList.toggle("idle", !inWs);
  document.body.classList.toggle("listening", running);
  document.body.classList.toggle("paused", running && muted);
  document.body.classList.toggle("demo-running", demoRunning);
  const btnStart = $("btn-start");
  if (btnStart){
    btnStart.disabled = running || demoRunning;
    btnStart.hidden = running || demoRunning;
    const lbl = $("btn-start-label");
    if (lbl) lbl.textContent = sessionId ? "继续聆听" : "开始聆听";
  }
  const btnDemoStop = $("btn-demo-stop");
  if (btnDemoStop) btnDemoStop.hidden = !demoRunning;
  const btnLaunch = $("btn-launch-start");
  if (btnLaunch) btnLaunch.disabled = running || demoRunning;
  const btnStop = $("btn-stop");
  if (btnStop){
    btnStop.disabled = !running;
    btnStop.hidden = !running;
  }
  const btnClear = $("btn-clear");
  if (btnClear) btnClear.hidden = false;
  const btnFocus = $("btn-focus");
  if (btnFocus) btnFocus.hidden = false;
  const mb = $("btn-mute");
  if (mb) mb.hidden = !running;
  const sb = $("btn-sys-audio");
  if (sb) sb.hidden = false;
  syncCaptureModeUI(captureMode);
  if (!running && !demoRunning && !recStartedAt) $("rec-timer").textContent = "00:00";
  renderChips(liveChipList());
  renderTranscript();
  renderWorkspace();
  updateBriefBar();
  maybeShowRecapBar();
  updateRoleHint();
  applyMobileTab();
}

// M7: nudge role labelling while unidentified speakers accumulate — the model
// treats unlabelled voices as 客户, so my own lines can trigger answer cards.
let roleHintDismissed = false;
function updateRoleHint(){
  const el = $("role-hint");
  if (!el) return;
  const chips = liveChipList();
  const unlabelled = chips.some(s => !roles[s.id]);
  const enoughContent = TranscriptUI.snapshotSegments(transcriptStore).length >= 2;
  el.hidden = roleHintDismissed || !(running && unlabelled && enoughContent);
}

function syncSidebarActive(){
  document.querySelectorAll("#sb-meetings .sb-item").forEach(btn => {
    btn.classList.toggle("active", !!(sessionId && btn.dataset.id === sessionId));
  });
}

function resetToFreshWorkspace(){
  clearTimeout(graphSyncTimer);
  sessionId = null;
  sessionTitle = "";
  sessionTitleManual = false;
  livePayload = null;
  answerCards = [];
  routingStats = { filtered: 0, archived: 0, answered: 0 };
  liveRecap = null;
  recapDismissed = false;
  pendingTurns = [];
  modelInflight = false;
  streamingCard = null;
  expandedCards.clear();
  cardAltIdx.clear();
  transcriptStore = TranscriptUI.createStore();
  Object.keys(roles).forEach(k => delete roles[k]);
  speakersMeta = new Map();
  if ($("recap-bar")) $("recap-bar").hidden = true;
  render();
  syncSidebarActive();
  setLiveState("就绪");
}

function applySessionView(view, { fromHistory=false }={}){
  clearTimeout(graphSyncTimer);
  pendingTurns = [];
  modelInflight = false;
  sessionId = view.id;
  loadAsked();
  if (Array.isArray(view.asked_questions)) {
    view.asked_questions.forEach(q => { if (q) askedQuestions.add(q); });
    saveAsked();
  }
  sessionTitle = view.title || "";
  sessionTitleManual = !!view.title_manual;
  livePayload = view.payload || null;
  answerCards = Array.isArray(view.answer_cards) ? view.answer_cards : [];
  routingStats = (view.routing_stats && typeof view.routing_stats === "object")
    ? Object.assign({ filtered: 0, archived: 0, answered: 0 }, view.routing_stats)
    : { filtered: 0, archived: 0, answered: answerCards.length };
  liveRecap = (view.recap && typeof view.recap === "object") ? view.recap : null;
  recapDismissed = false;
  roleHintDismissed = false;
  expandedCards.clear();
  cardAltIdx.clear();
  streamingCard = null;
  transcriptStore = TranscriptUI.createStore(view.transcript);
  Object.keys(roles).forEach(k => delete roles[k]);
  if (view.speaker_roles && typeof view.speaker_roles === "object") {
    Object.assign(roles, view.speaker_roles);
  }
  speakersMeta = new Map();
  TranscriptUI.snapshotSegments(transcriptStore).forEach(r => {
    if (TranscriptUI.isKnownSpeaker(r.speaker)) speakersMeta.set(r.speaker, "");
  });
  $("brief-customer").value = view.customer || "";
  $("brief-industry").value = view.industry || "";
  $("brief-role").value = view.role || "";
  if ($("brief-goal")) $("brief-goal").value = view.brief_goal || "";
  setBriefMode(false);
  render();
  syncSidebarActive();
  maybeShowRecapBar();
  if ($("answer-scroll")) $("answer-scroll").scrollTop = 0;
  if (fromHistory) {
    setLiveState("已载入历史会议 · 可点右上角「继续聆听」接续录音");
  }
}

function downsample(input, inRate, outRate){
  if (inRate === outRate) return input;
  const ratio = inRate / outRate;
  const n = Math.floor(input.length / ratio);
  const out = new Float32Array(n);
  for (let i = 0; i < n; i++){
    const x = i * ratio;
    const i0 = Math.floor(x);
    const i1 = Math.min(i0 + 1, input.length - 1);
    const t = x - i0;
    out[i] = input[i0] * (1 - t) + input[i1] * t;
  }
  return out;
}
function floatTo16(f32){
  const out = new Int16Array(f32.length);
  for (let i = 0; i < f32.length; i++){
    const s = Math.max(-1, Math.min(1, f32[i]));
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return out;
}
function updateVoiceBars(f32){
  const now = performance.now();
  if (now - lastRmsUpdate < 65) return;
  lastRmsUpdate = now;
  const wrap = $("live-waves");
  if (!wrap) return;
  let sum = 0;
  for (let i = 0; i < f32.length; i += 4) sum += f32[i] * f32[i];
  const rms = Math.sqrt(sum / Math.max(1, f32.length / 4));
  const level = Math.min(1, rms * 14);
  liveMicLevel = Math.max(liveMicLevel * 0.7, level);
  const bars = wrap.querySelectorAll(".wave-bar");
  const weights = [0.75, 1.0, 0.85];
  bars.forEach((bar, i) => {
    bar.classList.add("rms-live");
    const h = Math.round(3 + level * 10 * weights[i % 3]);
    bar.style.height = h + "px";
  });
}

function feed(f32, sampleRate){
  if (muted) return; // muted: keep the session and mic alive, just drop audio
  updateVoiceBars(f32);
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  const resampled = downsample(f32, sampleRate, 16000);
  const merged = new Float32Array(leftover.length + resampled.length);
  merged.set(leftover);
  merged.set(resampled, leftover.length);
  const frame = 1600;
  let off = 0;
  while (off + frame <= merged.length){
    ws.send(floatTo16(merged.subarray(off, off + frame)).buffer);
    off += frame;
  }
  leftover = merged.subarray(off);
}

function feedSys(f32, sampleRate){
  if (muted) return;
  if (!sysWs || sysWs.readyState !== WebSocket.OPEN) return;
  const resampled = downsample(f32, sampleRate, 16000);
  const merged = new Float32Array(sysLeftover.length + resampled.length);
  merged.set(sysLeftover);
  merged.set(resampled, sysLeftover.length);
  const frame = 1600;
  let off = 0;
  while (off + frame <= merged.length){
    sysWs.send(floatTo16(merged.subarray(off, off + frame)).buffer);
    off += frame;
  }
  sysLeftover = merged.subarray(off);
}

function updateLiveInterimBubble(text){
  const el = $("transcript");
  if (!el) return;
  const clean = TranscriptUI.normalizeText(text);
  let live = el.querySelector(".chat-live-interim");
  if (!clean) {
    if (live) live.remove();
    return;
  }
  const empty = el.querySelector(".transcript-empty");
  if (empty) empty.remove();
  if (!live) {
    live = document.createElement("div");
    live.className = "chat-msg unknown pending chat-live-interim";
    live.innerHTML = '<div class="cm-head"><span>正在识别</span><span class="typing-dots" aria-hidden="true"><i></i><i></i><i></i></span></div><div class="cm-bubble"><p></p></div>';
    el.appendChild(live);
  }
  const p = live.querySelector(".cm-bubble p");
  if (p && p.textContent !== clean) p.textContent = clean;
  if (follow && follow.isFollowing()) follow.scheduleFollow();
}

function upsertTranscript(ev){
  if (ev && ev.wall_ms == null) ev.wall_ms = Date.now(); // wall clock for the bubble timestamp
  // Interim tokens: patch ONLY the single live preview node in place — ZERO innerHTML rebuild, ZERO flicker!
  if (ev && ev.type === "interim") {
    updateLiveInterimBubble(ev.text || "");
    return;
  }
  if (ev && ev.type === "final" && TranscriptUI.isKnownSpeaker(ev.speaker_id)) {
    speakersMeta.set(ev.speaker_id, "");
    if (ev.speaker_name) speakerNames[ev.speaker_id] = ev.speaker_name;
    if (ev.speaker_role && !roles[ev.speaker_id]) {
      roles[ev.speaker_id] = ev.speaker_role;
    } else if (ev.speaker_id === "spk_me" && roles["spk_me"] !== "me"){
      roles["spk_me"] = "me"; // voiceprint-locked "me": never re-ask the user
    }
  } else if (ev && ev.type === "reattribute" && TranscriptUI.isKnownSpeaker(ev.speaker_id)) {
    speakersMeta.set(ev.speaker_id, "");
  }
  const beforeTurns = TranscriptUI.buildTurns(transcriptStore).length;
  transcriptStore = TranscriptUI.applyEvent(transcriptStore, ev);
  const afterTurns = TranscriptUI.buildTurns(transcriptStore).length;
  if (ev.type === "final") {
    const text = TranscriptUI.normalizeText(ev.text);
    if (!TranscriptUI.isNoiseText(text)) {
      lastAnimatedMsgId = ev.utterance_id || ev.id || "";
      if (TranscriptUI.isKnownSpeaker(ev.speaker_id)) {
        enqueueTurn(speakerForModel(ev.speaker_id), text);
      } else {
        enqueueTurn("customer", text);
      }
      scheduleSnapshot();
    }
  } else if (ev.type === "reattribute") {
    scheduleSnapshot();
  }
  renderChips(liveChipList());
  renderTranscript();
  if (follow) {
    if (follow.isFollowing()) follow.scheduleFollow();
    else if (ev.type === "final" && !TranscriptUI.isNoiseText(ev.text)) follow.noteIncoming(Math.max(1, afterTurns - beforeTurns));
  }
}

// Explicit mic picker: macOS Continuity Camera can make a nearby iPhone the
// system default input, which silently hijacks recording. Let the user pick
// once; remember it; label iPhone devices so the trap is visible.
function savedMicId(){
  try { return localStorage.getItem("live-assist-mic") || ""; } catch { return ""; }
}

async function populateMicSelect(){
  const sel = $("mic-select");
  if (!sel || !navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return;
  try {
    const devs = await navigator.mediaDevices.enumerateDevices();
    const ins = devs.filter(d => d.kind === "audioinput");
    sel.innerHTML = '<option value="default">默认麦克风</option>' + ins.map((d, i) => {
      const label = d.label || ("麦克风 " + (i + 1));
      const tag = /iphone/i.test(label) ? "（iPhone·连续互通）" : "";
      return '<option value="' + escapeHtml(d.deviceId) + '">' + escapeHtml(label + tag) + "</option>";
    }).join("");
    const saved = savedMicId();
    if (saved && ins.some(d => d.deviceId === saved)) sel.value = saved;
    syncMicLabel();
  } catch {}
}

async function switchMic(deviceId){
  syncMicLabel();
  if (!deviceId || deviceId === "default"){
    try { localStorage.removeItem("live-assist-mic"); } catch {}
    showToast("已恢复默认麦克风，下次开始生效");
    return;
  }
  try {
    try { localStorage.setItem("live-assist-mic", deviceId); } catch {}
    if (!running){
      showToast("已记住所选麦克风，下次开始生效");
      return;
    }
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true, noiseSuppression: true, channelCount: 1,
        deviceId: { exact: deviceId },
      },
      video: false,
    });
    if (media) media.getTracks().forEach(t => t.stop());
    media = stream;
    const src = audioCtx.createMediaStreamSource(stream);
    src.connect(worklet || processor);
    if (sourceNode){ try { sourceNode.disconnect(); } catch {} }
    sourceNode = src;
    showToast("麦克风已切换");
  } catch (err) {
    setLiveState("切换麦克风失败：" + (err.message || "未知错误"), "err");
  }
}

async function startListening(){
  if (running) return;
  closeAvPopover();
  if (!window.isSecureContext){
    setLiveState("当前不是安全上下文，浏览器不能打开麦克风。请使用 HTTPS。", "err");
    return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia){
    setLiveState("这个浏览器不支持麦克风，可点「文字输入」继续。", "err");
    return;
  }
  const chkSys = $("capture-system-check");
  if (chkSys) captureMode = chkSys.checked ? "meeting" : "mic";
  const chosenMic = ($("mic-select") && $("mic-select").value) || savedMicId() || "";
  if ($("btn-start")) $("btn-start").disabled = true;
  if ($("btn-launch-start")) $("btn-launch-start").disabled = true;
  setLiveState("正在申请麦克风…");
  try {
    media = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true, noiseSuppression: true, channelCount: 1,
        ...(chosenMic && chosenMic !== "default" ? { deviceId: { exact: chosenMic } } : {}),
      },
      video: false,
    });
  } catch (err) {
    if ($("btn-start")) $("btn-start").disabled = false;
    if ($("btn-launch-start")) $("btn-launch-start").disabled = false;
    const name = err && err.name;
    if (name === "NotAllowedError") setLiveState("麦克风权限被拒绝，可点「文字输入」继续。", "err");
    else if (name === "NotFoundError") setLiveState("没有找到麦克风，可点「文字输入」继续。", "err");
    else setLiveState("无法打开麦克风：" + (name || "未知错误") + "，可点「文字输入」继续。", "err");
    return;
  }
  if (captureMode === "meeting" && navigator.mediaDevices.getDisplayMedia){
    setLiveState("请在弹窗选择线上会议窗口/标签页，并勾选「分享音频」…");
    try {
      meetingStream = await navigator.mediaDevices.getDisplayMedia({
        video: true,
        audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false },
      });
      // Only the audio track is wanted; drop video immediately.
      meetingStream.getVideoTracks().forEach(t => t.stop());
      if (!meetingStream.getAudioTracks().length){
        setLiveState("本次共享没有音频。若要收对方声音，请重新开始并勾选「分享标签页音频」。", "warn");
      }
    } catch (err) {
      meetingStream = null;
      setLiveState("未共享系统音频，本次将只收麦克风声音。", "warn");
    }
  } else if (captureMode === "meeting"){
    setLiveState("此浏览器不支持共享系统音频，本次将只收麦克风声音。", "warn");
  }
  userStop = false;
  reconnectAttempt = 0;
  audioCtx = new AudioContext();
  muteNode = audioCtx.createGain();
  muteNode.gain.value = 0;
  const hasSys = !!(meetingStream && meetingStream.getAudioTracks().length);
  const onAudio = (f32) => feed(f32, audioCtx.sampleRate);
  const onSysAudio = (f32) => feedSys(f32, audioCtx.sampleRate);
  try {
    await audioCtx.audioWorklet.addModule("pcm-worklet.js");
    worklet = new AudioWorkletNode(audioCtx, "pcm-tap");
    worklet.port.onmessage = (e) => onAudio(e.data);
    sourceNode = audioCtx.createMediaStreamSource(media);
    sourceNode.connect(worklet);
    worklet.connect(muteNode);
    if (hasSys){
      sysWorklet = new AudioWorkletNode(audioCtx, "pcm-tap");
      sysWorklet.port.onmessage = (e) => onSysAudio(e.data);
      displaySource = audioCtx.createMediaStreamSource(new MediaStream(meetingStream.getAudioTracks()));
      displaySource.connect(sysWorklet);
      sysWorklet.connect(muteNode);
    }
  } catch (err) {
    processor = audioCtx.createScriptProcessor(4096, 1, 1);
    processor.onaudioprocess = (e) => onAudio(e.inputBuffer.getChannelData(0).slice());
    sourceNode = audioCtx.createMediaStreamSource(media);
    sourceNode.connect(processor);
    processor.connect(muteNode);
    if (hasSys){
      sysProcessor = audioCtx.createScriptProcessor(4096, 1, 1);
      sysProcessor.onaudioprocess = (e) => onSysAudio(e.inputBuffer.getChannelData(0).slice());
      displaySource = audioCtx.createMediaStreamSource(new MediaStream(meetingStream.getAudioTracks()));
      displaySource.connect(sysProcessor);
      sysProcessor.connect(muteNode);
    }
  }
  muteNode.connect(audioCtx.destination);
  running = true;
  muted = false;
  recapDismissed = false;
  if ($("recap-bar")) $("recap-bar").hidden = true;
  pausedAt = 0;
  pausedTotalMs = 0;
  recStartedAt = Date.now();
  clearInterval(recTimerId);
  recTimerId = setInterval(tickTimer, 250);
  tickTimer();
  $("btn-stop").disabled = false;
  $("btn-start").disabled = true;
  render();
  connectSpeech();
  try {
    const resumingExisting = !!sessionId && TranscriptUI.snapshotSegments(transcriptStore).length > 0;
    await ensureSession();
    await resumeIfNeeded();
    if (resumingExisting) showToast("已接续当前会议继续聆听，原有记录完整保留");
    loadRecentHistory();
  } catch (err) {
    setLiveState("模型会话未能开始：" + err.message, "warn");
  }
}

function connectSpeech(){
  if (!running || userStop) return;
  const hasSys = !!(meetingStream && meetingStream.getAudioTracks().length);
  const proto = location.protocol === "https:" ? "wss" : "ws";
  if (!ws || (ws.readyState !== WebSocket.OPEN && ws.readyState !== WebSocket.CONNECTING)) {
    leftover = new Float32Array(0);
    ws = new WebSocket(`${proto}://${location.host}/p-api/live-assist-speech/ws`);
    ws.binaryType = "arraybuffer";
    ws.onopen = () => {
      reconnectAttempt = 0;
      ws.send(JSON.stringify({ type: "config", sample_rate: 16000, encoding: "pcm_s16le", track: hasSys ? "mic" : "mixed" }));
    };
    ws.onmessage = (ev) => {
      let data;
      try { data = JSON.parse(ev.data); } catch { return; }
      if (data.type === "ready") {
        setLiveState(muted ? "已静音。" : (hasSys ? "双轨声纹聆听中（本地麦克风 + 线上会议音独立防叠音）" : "正在聆听 · 说完一句自动出答案"), "ok");
        if (Array.isArray(data.voiceprints)) syncVoiceprintsState(data.voiceprints);
      }
      if (data.type === "speaker_saved" && data.profile) {
        const p = data.profile;
        speakerNames[data.speaker_id] = p.name;
        roles[data.speaker_id] = p.role;
        speakerNames[p.id] = p.name;
        roles[p.id] = p.role;
        renderChips(liveChipList());
        renderTranscript();
        showToast("已记住「" + p.name + "」的声纹" + (p.shared ? "（团队同事共享）" : "") + "，下次开会自动识别");
        loadVoiceprints();
      }
      if (data.type === "speaker_save_fail") {
        showToast(data.message || "保存声纹失败");
      }
      if (data.type === "error") setLiveState(data.message || data.code || "语音服务错误", "err");
      if (data.type === "interim" && data.text) upsertTranscript(data);
      if (data.type === "final" || data.type === "reattribute") upsertTranscript(data);
    };
    ws.onclose = () => {
      ws = null;
      if (!running || userStop) return;
      scheduleReconnect();
    };
    ws.onerror = () => {};
  }
  if (hasSys && (!sysWs || (sysWs.readyState !== WebSocket.OPEN && sysWs.readyState !== WebSocket.CONNECTING))) {
    sysLeftover = new Float32Array(0);
    sysWs = new WebSocket(`${proto}://${location.host}/p-api/live-assist-speech/ws`);
    sysWs.binaryType = "arraybuffer";
    sysWs.onopen = () => {
      sysWs.send(JSON.stringify({ type: "config", sample_rate: 16000, encoding: "pcm_s16le", track: "system" }));
    };
    sysWs.onmessage = (ev) => {
      let data;
      try { data = JSON.parse(ev.data); } catch { return; }
      if (data.utterance_id) data.utterance_id = "sys_" + data.utterance_id;
      if (data.type === "speaker_saved" && data.profile) {
        const p = data.profile;
        speakerNames[data.speaker_id] = p.name;
        roles[data.speaker_id] = p.role;
        speakerNames[p.id] = p.name;
        roles[p.id] = p.role;
        renderChips(liveChipList());
        renderTranscript();
        showToast("已记住「" + p.name + "」的声纹" + (p.shared ? "（团队同事共享）" : "") + "，下次开会自动识别");
        loadVoiceprints();
      }
      if (data.type === "speaker_save_fail") showToast(data.message || "保存声纹失败");
      if (data.type === "interim" && data.text) upsertTranscript(data);
      if (data.type === "final" || data.type === "reattribute") upsertTranscript(data);
    };
    sysWs.onclose = () => {
      sysWs = null;
      if (!running || userStop) return;
      scheduleReconnect();
    };
    sysWs.onerror = () => {};
  }
}

function scheduleReconnect(){
  if (reconnectTimer) return;
  reconnectAttempt += 1;
  if (reconnectAttempt > 5){
    setLiveState("语音服务多次重连失败，已停止录音。稍后可重新点「开始聆听」。", "err");
    stopListening({ fromClose: true });
    return;
  }
  const wait = Math.min(8000, 1000 * Math.pow(2, reconnectAttempt - 1));
  setLiveState("语音连接断开，" + Math.round(wait / 1000) + " 秒后自动重连（第 " + reconnectAttempt + "/5 次），麦克风保持开启…", "warn");
  reconnectTimer = setTimeout(() => {
    reconnectTimer = 0;
    if (running && !userStop) connectSpeech();
  }, wait);
}

function toggleMute(){
  if (!running) return;
  muted = !muted;
  if (muted){
    pausedAt = Date.now();
    liveMicLevel = 0;
  } else if (pausedAt){
    pausedTotalMs += (Date.now() - pausedAt);
    pausedAt = 0;
  }
  // Physically mute/unmute all active audio tracks so zero audio leaks while paused
  if (media) media.getAudioTracks().forEach(t => { t.enabled = !muted; });
  if (meetingStream) meetingStream.getAudioTracks().forEach(t => { t.enabled = !muted; });
  document.body.classList.toggle("paused", muted);
  const btn = $("btn-mute");
  const lbl = $("btn-mute-label");
  if (lbl) lbl.textContent = muted ? "继续" : "暂停";
  if (btn) btn.classList.toggle("on", muted);
  const lsTitle = document.querySelector("#listening-stage .ls-title");
  if (lsTitle) lsTitle.textContent = muted ? "已暂停聆听" : "正在专注聆听现场对话";
  setLiveState(muted ? "已暂停 · 点击「继续」恢复收音" : "正在聆听", muted ? "warn" : "ok");
  showToast(muted ? "已暂停收音" : "已恢复收音");
}

function syncVoiceprintsState(items){
  const list = Array.isArray(items) ? items : [];
  list.forEach(p => {
    if (p.id && p.name) speakerNames[p.is_me ? "spk_me" : p.id] = p.name;
    if (p.id && p.role) roles[p.is_me ? "spk_me" : p.id] = p.role;
  });
  const hasMe = list.some(p => p.is_me);
  const btn = $("btn-enroll");
  const lbl = $("btn-enroll-label");
  if (btn) btn.classList.toggle("has-val", hasMe || list.length > 0);
  if (lbl) lbl.textContent = list.length ? ("声纹库 (" + list.length + ")") : "声纹注册";
  const hint = $("vp-me-hint");
  if (hint) hint.textContent = hasMe ? "已持久化锁定你的声纹（ERes2NetV2），换设备登录也自动生效。" : "仅保存 192 维声纹特征向量，不保存原始录音。";
  const meBadge = $("vp-me-badge");
  if (meBadge) {
    meBadge.textContent = hasMe ? "已锁定" : "未录入";
    meBadge.classList.toggle("on", hasMe);
  }
}

function fmtVpTime(ts){
  if (!ts) return "";
  try {
    const d = new Date(ts * 1000);
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");
    return `${mm}/${dd} ${hh}:${mi}`;
  } catch { return ""; }
}

async function loadVoiceprints(){
  const el = $("vp-list");
  const rel = $("vp-recent-list");
  try {
    const r = await fetch(SPEECH_HTTP + "/voiceprints", { credentials: "include", cache: "no-store" });
    if (!r.ok) return;
    const data = await r.json();
    const items = (data && data.items) || [];
    const recent = (data && data.recent) || [];
    syncVoiceprintsState(items);
    if ($("vp-saved-count")) $("vp-saved-count").textContent = String(items.length);
    if ($("vp-recent-count")) $("vp-recent-count").textContent = String(recent.length);
    if (el){
      if (!items.length){
        el.innerHTML = '<div class="vp-empty">还没有已保存的声纹。可在上方直接录制自己或他人，或从下方近期会话声音中一键登记。</div>';
      } else {
        el.innerHTML = items.map(p => {
          const roleTag = p.is_me ? "我" : p.shared ? "同事·共享" : (p.role === "me" ? "我方同事" : "客户");
          const roleCls = p.is_me ? "vp-role-me" : p.shared ? "vp-role-team" : (p.role === "me" ? "vp-role-team" : "vp-role-client");
          const initChar = (p.name || "人").slice(0, 1);
          return `<div class="vp-row">
            <div class="vp-row-main">
              <span class="vp-av ${roleCls}">${escapeHtml(initChar)}</span>
              <div class="vp-row-info">
                <div class="vp-row-top">
                  <span class="vp-row-name">${escapeHtml(p.name)}</span>
                  <span class="vp-role-tag ${roleCls}">${escapeHtml(roleTag)}</span>
                </div>
                <span class="vp-row-meta">已融合 ${p.samples || 1} 句声纹特征</span>
              </div>
            </div>
            <button type="button" class="vp-del-icon" data-vp-del="${escapeHtml(p.id)}" title="删除声纹" aria-label="删除">×</button>
          </div>`;
        }).join("");
        el.querySelectorAll("button[data-vp-del]").forEach(btn => {
          btn.addEventListener("click", async () => {
            try {
              await fetch(SPEECH_HTTP + "/voiceprints/" + encodeURIComponent(btn.dataset.vpDel), { method: "DELETE", credentials: "include" });
              showToast("已删除该声纹");
              loadVoiceprints();
            } catch (e) { showToast("删除失败"); }
          });
        });
      }
    }
    if (rel){
      if (!recent.length){
        rel.innerHTML = '<div class="vp-empty">暂无待登记的历史声音。开会时未识别的说话人会自动汇总到这里，随时可补登记入库。</div>';
      } else {
        rel.innerHTML = recent.map(rc => {
          const t = fmtVpTime(rc.updated_at);
          const quote = rc.sample_text ? `「${escapeHtml(rc.sample_text)}」` : "（会话发言片段）";
          return `<div class="vp-recent-card">
            <div class="vp-recent-top">
              <span class="vp-recent-time">${escapeHtml(t || "近期会话")} · ${rc.samples || 1} 句</span>
              <div class="vp-recent-acts">
                <button type="button" class="vp-promote-btn" data-vp-promote="${escapeHtml(rc.id)}">登记声纹</button>
                <button type="button" class="vp-del-btn" data-vp-dismiss="${escapeHtml(rc.id)}">忽略</button>
              </div>
            </div>
            <div class="vp-recent-quote" title="${escapeHtml(rc.sample_text || "")}">${quote}</div>
          </div>`;
        }).join("");
        rel.querySelectorAll("button[data-vp-promote]").forEach(btn => {
          btn.addEventListener("click", () => openRecentPromoteModal(btn.dataset.vpPromote));
        });
        rel.querySelectorAll("button[data-vp-dismiss]").forEach(btn => {
          btn.addEventListener("click", async () => {
            try {
              await fetch(SPEECH_HTTP + "/voiceprints/recent/" + encodeURIComponent(btn.dataset.vpDismiss), { method: "DELETE", credentials: "include" });
              loadVoiceprints();
            } catch {}
          });
        });
      }
    }
  } catch {}
}

function openVpPanel(){
  const p = $("vp-panel");
  if (!p) return;
  closeAllDrawers("vp-panel");
  p.hidden = false;
  syncBackdrop();
  loadVoiceprints();
}
function closeVpPanel(){
  const p = $("vp-panel");
  if (p) p.hidden = true;
  syncBackdrop();
}

let vpTagTargetSpk = "";
let vpTagTargetRecent = "";
let vpTagKind = "colleague";

function openRecentPromoteModal(recentId){
  const modal = $("vp-tag-modal");
  const nameInp = $("vp-tag-name");
  if (!modal || !nameInp || !recentId) return;
  vpTagTargetSpk = "";
  vpTagTargetRecent = recentId;
  vpTagKind = "client";
  modal.querySelectorAll(".vp-kind").forEach(b => b.classList.toggle("on", b.dataset.kind === vpTagKind));
  nameInp.value = "";
  modal.hidden = false;
  nameInp.focus();
}

function initVpTagModal(){
  const modal = $("vp-tag-modal");
  const form = $("vp-tag-form");
  const nameInp = $("vp-tag-name");
  if (!modal || !form) return;
  const close = () => { modal.hidden = true; vpTagTargetSpk = ""; vpTagTargetRecent = ""; };
  if ($("btn-vptag-close")) $("btn-vptag-close").addEventListener("click", close);
  if ($("btn-vptag-cancel")) $("btn-vptag-cancel").addEventListener("click", close);
  modal.querySelectorAll(".vp-kind").forEach(btn => {
    btn.addEventListener("click", () => {
      vpTagKind = btn.dataset.kind || "colleague";
      modal.querySelectorAll(".vp-kind").forEach(b => b.classList.toggle("on", b.dataset.kind === vpTagKind));
      if (vpTagKind === "me" && nameInp) {
        nameInp.value = "我";
      } else if (nameInp && nameInp.value === "我") {
        nameInp.value = "";
        nameInp.focus();
      }
    });
  });
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const name = (nameInp && nameInp.value || "").trim();
    if (!name) return;
    const role = (vpTagKind === "colleague" || vpTagKind === "me") ? "me" : "client";
    const shared = vpTagKind === "colleague";
    if (vpTagTargetRecent) {
      const rid = vpTagTargetRecent;
      close();
      try {
        const r = await fetch(SPEECH_HTTP + "/voiceprints/promote", {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id: rid, name, role, shared }),
        });
        const data = await r.json().catch(() => ({}));
        if (r.ok && data.ok) {
          showToast(`已将「${name}」登记到声纹库，下次开会自动识别`);
          loadVoiceprints();
        } else {
          showToast("登记失败：" + (data.error || "请重试"));
        }
      } catch {
        showToast("登记失败，请稍后重试");
      }
      return;
    }
    const targetWs = (sysWs && sysWs.readyState === 1 && vpTagTargetSpk.startsWith("rmt_")) ? sysWs : ws;
    if (!targetWs || targetWs.readyState !== 1) {
      showToast("当前未在实时开会，请从声纹库下方「近期会话出现的声音」中补登记");
      close();
      return;
    }
    if (!vpTagTargetSpk) return;
    targetWs.send(JSON.stringify({
      type: "save_speaker",
      speaker_id: vpTagTargetSpk,
      name,
      role,
      shared,
    }));
    close();
  });
}

function rememberSpeaker(spkId){
  if (!ws || ws.readyState !== 1) {
    openVpPanel();
    showToast("可在声纹库下方「近期会话出现的声音」里补登记声纹");
    return;
  }
  const modal = $("vp-tag-modal");
  const nameInp = $("vp-tag-name");
  if (!modal || !nameInp) return;
  vpTagTargetRecent = "";
  vpTagTargetSpk = spkId;
  vpTagKind = roles[spkId] === "me" ? "colleague" : "client";
  modal.querySelectorAll(".vp-kind").forEach(b => b.classList.toggle("on", b.dataset.kind === vpTagKind));
  nameInp.value = speakerNames[spkId] || "";
  modal.hidden = false;
  nameInp.focus();
  nameInp.select();
}

async function enrollVoiceprint({ name="我", role="me", shared=false, triggerBtn=null, hintEl=null, isSelf=true }={}){
  if (running){ showToast("会议中无需单独录制，可直接悬停发言气泡点「记住声纹」"); return; }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia){
    showToast("当前浏览器不支持麦克风");
    return;
  }
  const btn = $("btn-enroll");
  const lbl = $("btn-enroll-label");
  const vpBtn = triggerBtn || $("btn-vp-enroll-me");
  const vpHint = hintEl || $("vp-me-hint");
  const origBtnText = vpBtn ? vpBtn.textContent : "录制 3 秒";
  if (btn) btn.disabled = true;
  if (vpBtn) { vpBtn.disabled = true; vpBtn.textContent = "准备麦克风…"; }
  if (vpHint) vpHint.textContent = isSelf ? "请允许麦克风权限，并用平时开会的音量自然说 3 秒话…" : `正在为「${name}」录音，请让对方说 3 秒话或播放对方语音…`;
  if (isSelf && lbl) lbl.textContent = "正在听 3 秒…";
  setLiveState(isSelf ? "请用平时开会的音量自然说 3 秒话…" : `正在录入「${name}」的声纹（3 秒）…`);
  const proto = location.protocol === "https:" ? "wss" : "ws";
  let ews = null, ectx = null, emedia = null, eworklet = null, emute = null, eleft = new Float32Array(0);
  let cdTimer = 0, commitTimer = 0;
  const cleanup = async () => {
    clearInterval(cdTimer);
    clearTimeout(commitTimer);
    try { if (eworklet) eworklet.disconnect(); } catch {}
    try { if (emute) emute.disconnect(); } catch {}
    if (ectx){ try { await ectx.close(); } catch {} }
    if (emedia) emedia.getTracks().forEach(t => t.stop());
    if (ews){ try { ews.close(); } catch {} }
    if (btn) btn.disabled = false;
    if (vpBtn) { vpBtn.disabled = false; vpBtn.textContent = origBtnText; }
  };
  try {
    const enrollMic = ($("mic-select") && $("mic-select").value) || savedMicId() || "";
    emedia = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true, noiseSuppression: true, channelCount: 1,
        ...(enrollMic && enrollMic !== "default" ? { deviceId: { exact: enrollMic } } : {}),
      },
      video: false,
    });
    ews = new WebSocket(`${proto}://${location.host}/p-api/live-assist-speech/ws`);
    await new Promise((resolve, reject) => {
      ews.onopen = resolve;
      ews.onerror = () => reject(new Error("语音服务连接失败"));
      setTimeout(() => reject(new Error("连接超时")), 8000);
    });
    ews.binaryType = "arraybuffer";
    ews.send(JSON.stringify({ type: "config", sample_rate: 16000, encoding: "pcm_s16le" }));
    ews.send(JSON.stringify({ type: "enroll_start" }));
    const sendAudio = (f32, rate) => {
      if (!ews || ews.readyState !== WebSocket.OPEN) return;
      const resampled = downsample(f32, rate, 16000);
      const merged = new Float32Array(eleft.length + resampled.length);
      merged.set(eleft);
      merged.set(resampled, eleft.length);
      let off = 0;
      while (off + 1600 <= merged.length){
        ews.send(floatTo16(merged.subarray(off, off + 1600)).buffer);
        off += 1600;
      }
      eleft = merged.subarray(off);
    };
    ectx = new AudioContext();
    if (ectx.state === "suspended") { try { await ectx.resume(); } catch {} }
    emute = ectx.createGain();
    emute.gain.value = 0;
    await ectx.audioWorklet.addModule("pcm-worklet.js");
    eworklet = new AudioWorkletNode(ectx, "pcm-tap");
    eworklet.port.onmessage = (e) => sendAudio(e.data, ectx.sampleRate);
    ectx.createMediaStreamSource(emedia).connect(eworklet);
    eworklet.connect(emute);
    emute.connect(ectx.destination);

    let leftSec = 3;
    if (vpBtn) vpBtn.textContent = "正在听 3s…";
    cdTimer = setInterval(() => {
      leftSec -= 1;
      if (leftSec > 0 && vpBtn) vpBtn.textContent = `正在听 ${leftSec}s…`;
    }, 1000);
    commitTimer = setTimeout(() => {
      clearInterval(cdTimer);
      if (vpBtn) vpBtn.textContent = "提取声纹中…";
      if (ews && ews.readyState === WebSocket.OPEN) {
        if (eleft.length > 0) {
          ews.send(floatTo16(eleft).buffer);
          eleft = new Float32Array(0);
        }
        ews.send(JSON.stringify({ type: "enroll_commit", name, role, shared }));
      }
    }, 3300);

    const result = await new Promise((resolve, reject) => {
      ews.onmessage = (ev) => {
        let data;
        try { data = JSON.parse(ev.data); } catch { return; }
        if (data.type === "enroll_ok" || data.type === "enroll_fail") resolve(data);
      };
      setTimeout(() => reject(new Error("注册超时，请检查麦克风权限后重试")), 12000);
    });
    if (result.type === "enroll_ok"){
      if (isSelf) {
        roles["spk_me"] = "me";
        speakerNames["spk_me"] = "我";
        scheduleSnapshot();
      } else if ($("vp-other-name")) {
        $("vp-other-name").value = "";
        if (vpHint) vpHint.textContent = `已录入「${name}」的声纹，下次开会自动识别。`;
      }
      loadVoiceprints();
      showToast(isSelf ? "已永久记住你的声纹（ERes2NetV2），下次开会自动生效" : `已录入「${name}」的声纹（ERes2NetV2）`);
      setLiveState(isSelf ? "已记住你的声音，开会时你的发言将自动标为「我」。" : `已记住「${name}」的声音。`, "ok");
    } else {
      const msg = result.message || "请靠近麦克风多说两句重试";
      if (vpHint) vpHint.textContent = "未成功：" + msg;
      showToast("声纹注册失败：" + msg);
      setLiveState("未成功记住声音：" + msg, "warn");
    }
  } catch (err) {
    const msg = (err && err.message) || "请检查麦克风权限后重试";
    if (vpHint) vpHint.textContent = "未成功：" + msg;
    showToast("声纹注册失败：" + msg);
    setLiveState("未成功记住声音：" + msg, "warn");
  } finally {
    await cleanup();
  }
}

function enrollMe(){
  return enrollVoiceprint({ name: "我", role: "me", shared: false, triggerBtn: $("btn-vp-enroll-me"), hintEl: $("vp-me-hint"), isSelf: true });
}

function enrollOther(){
  const nameInp = $("vp-other-name");
  const kindSel = $("vp-other-kind");
  const name = (nameInp && nameInp.value || "").trim();
  if (!name){
    showToast("请先输入对方姓名或称呼");
    if (nameInp) nameInp.focus();
    return;
  }
  const kind = (kindSel && kindSel.value) || "colleague";
  const role = kind === "colleague" ? "me" : "client";
  const shared = kind === "colleague";
  return enrollVoiceprint({ name, role, shared, triggerBtn: $("btn-vp-enroll-other"), hintEl: $("vp-other-hint"), isSelf: false });
}

async function stopListening({ fromClose=false }={}){
  const wasRunning = running;
  userStop = true;
  running = false;
  muted = false;
  pausedAt = 0;
  pausedTotalMs = 0;
  liveMicLevel = 0;
  clearTimeout(reconnectTimer);
  reconnectTimer = 0;
  reconnectAttempt = 0;
  clearInterval(recTimerId);
  recTimerId = 0;
  if ($("btn-start")) $("btn-start").disabled = false;
  if ($("btn-launch-start")) $("btn-launch-start").disabled = false;
  if ($("btn-stop")) $("btn-stop").disabled = true;
  if (ws && !fromClose){
    try { ws.close(); } catch {}
  }
  if (sysWs && !fromClose){
    try { sysWs.close(); } catch {}
  }
  ws = null;
  sysWs = null;
  sysLeftover = new Float32Array(0);
  try { if (worklet) worklet.disconnect(); } catch {}
  try { if (processor) processor.disconnect(); } catch {}
  try { if (sysWorklet) sysWorklet.disconnect(); } catch {}
  try { if (sysProcessor) sysProcessor.disconnect(); } catch {}
  try { if (displaySource) displaySource.disconnect(); } catch {}
  try { if (sourceNode) sourceNode.disconnect(); } catch {}
  try { if (muteNode) muteNode.disconnect(); } catch {}
  worklet = processor = sysWorklet = sysProcessor = displaySource = sourceNode = muteNode = null;
  const ctxToClose = audioCtx;
  audioCtx = null;
  if (media){ media.getTracks().forEach(t => t.stop()); media = null; }
  if (meetingStream){ meetingStream.getTracks().forEach(t => t.stop()); meetingStream = null; }
  const mb = $("btn-mute");
  const ml = $("btn-mute-label");
  if (ml) ml.textContent = "暂停";
  if (mb) mb.classList.remove("on");
  document.body.classList.remove("paused");
  // Update UI immediately (0ms) before async cleanup/network calls
  if (wasRunning) {
    recapDismissed = false;
    setLiveState("会议已结束 · 记录已保存，可点「继续聆听」或「生成复盘」");
  }
  maybeShowRecapBar();
  render();
  if (ctxToClose){ try { await ctxToClose.close(); } catch {} }
  if (sessionId){
    try { await api("POST", "/session/" + sessionId + "/stop", {}); } catch {}
    await pushSnapshot();
    await loadRecentHistory();
    syncSidebarActive();
  }
}

async function clearSession(){
  const hasContent = TranscriptUI.snapshotSegments(transcriptStore).length || livePayload || sessionId;
  if (hasContent && !window.confirm("开始新会议？当前记录已自动保存到历史。")) return;
  clearTimeout(snapshotTimer);
  clearTimeout(graphSyncTimer);
  await stopListening();
  stopLiveDemo();
  manualWorkspace = false;
  document.body.classList.remove("teleprompter");
  syncTeleprompterBtn();
  transcriptStore = TranscriptUI.createStore();
  livePayload = null;
  pendingTurns = [];
  speakersMeta = new Map();
  sessionTitle = "";
  sessionTitleManual = false;
  recStartedAt = 0;
  answerCards = [];
  routingStats = { filtered: 0, archived: 0, answered: 0 };
  expandedCards.clear();
  cardAltIdx.clear();
  streamingCard = null;
  liveRecap = null;
  recapDismissed = false;
  renderWindow = TranscriptUI.RENDER_WINDOW;
  chipsExpanded = false;
  roleHintDismissed = false;
  if (follow) { follow.state.follow = true; follow.state.unread = 0; follow.updateJump(); }
  sessionId = null;
  activePreset = "";
  document.querySelectorAll(".scene-tile").forEach(btn => btn.classList.remove("on"));
  if ($("preset-active-hint")) $("preset-active-hint").textContent = "默认通用面客";
  $("brief-customer").value = "";
  $("brief-industry").value = "";
  $("brief-role").value = "";
  if ($("brief-goal")) $("brief-goal").value = "";
  askedQuestions = new Set();
  saveAsked();
  closeBriefPanel();
  closeAvPopover();
  setLiveState("已回到启动台，点「开始聆听」开始新会议。");
  render();
  loadRecentHistory();
}

function openHistory(){
  closeAvPopover();
  historyOpen = true;
  $("history-panel").hidden = false;
  syncBackdrop();
  loadHistoryList();
}
function closeHistory(){
  historyOpen = false;
  $("history-panel").hidden = true;
  syncBackdrop();
}

// ---- post-meeting recap ----------------------------------------------------
function recapMarkdown(r){
  const lines = ["# 会议复盘：" + meetingTitle()];
  if (r.executive_summary && r.executive_summary.length){
    lines.push("", "## 高层总结");
    r.executive_summary.forEach(s => lines.push("- " + s));
  }
  if (r.customer_needs && r.customer_needs.length){
    lines.push("", "## 客户核心诉求");
    r.customer_needs.forEach(s => lines.push("- " + s));
  }
  if (r.objections_and_answers && r.objections_and_answers.length){
    lines.push("", "## 关键异议与现场回应");
    r.objections_and_answers.forEach(o => lines.push("- 异议：" + (o.objection || "") + "\n  回应：" + (o.answer || "")));
  }
  if (r.commitments && r.commitments.length){
    lines.push("", "## 已口头承诺（发出前请核实）");
    r.commitments.forEach(s => lines.push("- " + s));
  }
  if (r.action_items && r.action_items.length){
    lines.push("", "## Action Items");
    r.action_items.forEach(a => lines.push("- [ ] " + (a.task || "") + ((a.owner || a.due_hint) ? "（" + [a.owner, a.due_hint].filter(Boolean).join(" · ") + "）" : "")));
  }
  if (r.followup_message){
    lines.push("", "## 跟进话术（可直接发客户）", "", r.followup_message);
  }
  return lines.join("\n");
}

function renderRecap(r){
  const el = $("recap-body");
  if (!r || Object.keys(r).length === 0){
    el.innerHTML = '<div class="hist-empty">复盘内容为空。会议内容太少时无法生成有效复盘。</div>';
    return;
  }
  const sec = (title, bodyHtml) => '<div class="min-block"><h3>' + escapeHtml(title) + "</h3>" + bodyHtml + "</div>";
  let html = "";
  if (r.executive_summary && r.executive_summary.length){
    html += sec("高层总结", "<ul>" + r.executive_summary.map(s => "<li>" + escapeHtml(s) + "</li>").join("") + "</ul>");
  }
  if (r.customer_needs && r.customer_needs.length){
    html += sec("客户核心诉求", "<ul>" + r.customer_needs.map(s => "<li>" + escapeHtml(s) + "</li>").join("") + "</ul>");
  }
  if (r.objections_and_answers && r.objections_and_answers.length){
    html += sec("关键异议与回应", r.objections_and_answers.map(o =>
      '<div class="rc-objection"><b>异议：</b>' + escapeHtml(o.objection || "") + "</div>" +
      '<div class="rc-answer"><b>回应：</b>' + escapeHtml(o.answer || "") + "</div>").join(""));
  }
  if (r.commitments && r.commitments.length){
    html += sec("已口头承诺（请核实）", '<ul class="rc-commit">' + r.commitments.map(s => "<li>" + escapeHtml(s) + "</li>").join("") + "</ul>");
  }
  if (r.action_items && r.action_items.length){
    html += sec("Action Items", "<ul>" + r.action_items.map(a =>
      "<li>" + escapeHtml(a.task || "") + ((a.owner || a.due_hint) ? "（" + escapeHtml([a.owner, a.due_hint].filter(Boolean).join(" · ")) + "）" : "") + "</li>").join("") + "</ul>");
  }
  if (r.followup_message){
    html += sec("跟进话术（可直接发客户）", '<p class="rc-follow">' + escapeHtml(r.followup_message) + "</p>");
  }
  el.innerHTML = html;
  openRecapPanel();
}

function openRecapPanel(){
  closeAvPopover();
  $("recap-panel").hidden = false;
  syncBackdrop();
}
function closeRecapPanel(){
  $("recap-panel").hidden = true;
  syncBackdrop();
}

async function generateRecap(){
  if (!sessionId){ showToast("还没有会议可复盘"); return; }
  const btn = $("btn-recap");
  if (btn){ btn.disabled = true; btn.textContent = "生成中…约半分钟"; }
  setModelStatus("正在生成正式复盘纪要…", "");
  try {
    const view = await api("POST", "/session/" + sessionId + "/recap", {});
    liveRecap = (view && view.recap) || {};
    renderRecap(liveRecap);
    renderMinutes(livePayload);
    setModelStatus("", "");
    $("recap-bar").hidden = true;
    pushSnapshot();
  } catch (err) {
    setModelStatus("复盘生成失败：" + (err.message || "失败"), "err");
  } finally {
    if (btn){ btn.disabled = false; btn.textContent = "生成正式复盘纪要"; }
  }
}

function downloadRecap(){
  const r = liveRecap;
  if (!r){ showToast("先生成复盘"); return; }
  const blob = new Blob([recapMarkdown(r)], { type: "text/markdown;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "复盘-" + (meetingTitle() || "会议") + ".md";
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(a.href);
}

function maybeShowRecapBar(){
  const bar = $("recap-bar");
  if (!bar) return;
  bar.hidden = !(sessionId && !running && TranscriptUI.snapshotSegments(transcriptStore).length && !recapDismissed);
}


function openKb(){
  closeAllDrawers("kb-panel");
  $("kb-panel").hidden = false;
  syncBackdrop();
  loadKbList();
  loadHotwords();
}
function closeKb(){
  $("kb-panel").hidden = true;
  syncBackdrop();
}

// M7: ASR hotwords (contextual biasing). Editing is possible any time; the
// speech service picks the list up on its next restart.
async function loadHotwords(){
  const el = $("hotwords-input");
  if (!el) return;
  try {
    const r = await fetch("/p-api/live-assist-speech/hotwords", { credentials: "include", cache: "no-store" });
    const j = await r.json();
    el.value = (j.words || []).join("\n");
    const note = $("hotwords-note");
    if (note) note.textContent = "当前 " + (j.words || []).length + " 个热词 · 保存后重启语音服务生效";
  } catch {
    const note = $("hotwords-note");
    if (note) note.textContent = "热词读取失败（语音服务不可达）";
  }
}
async function saveHotwords(){
  const el = $("hotwords-input");
  if (!el) return;
  const words = el.value.split("\n").map(s => s.trim()).filter(Boolean);
  try {
    const r = await fetch("/p-api/live-assist-speech/hotwords", {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ words }),
    });
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || "保存失败");
    showToast("热词已保存，重启语音服务后生效");
    loadHotwords();
  } catch (err) {
    showToast("热词保存失败：" + (err.message || ""));
  }
}
function renderMcpList(servers){
  const el = $("mcp-list");
  if (!el) return;
  if (!servers || !servers.length){
    el.innerHTML = '<div class="mcp-empty">暂未接入外部 MCP 知识库；接入后开会时将实时检索并标注引用。</div>';
    return;
  }
  el.innerHTML = servers.map(s => {
    const ok = s.last_status === "ok";
    const err = s.last_status === "error";
    const dotCls = ok ? "ok" : err ? "err" : "";
    const toolCount = (s.tools || []).length;
    const meta = ok
      ? (`已连通 · ${toolCount} 个工具` + (s.last_latency_ms != null ? ` · ${s.last_latency_ms}ms` : ""))
      : err ? (`连接失败：${s.last_error || "无法访问"}`) : "待测试";
    return `<div class="mcp-item${s.enabled ? "" : " off"}">
      <div class="mcp-item-top">
        <span class="kb-dot ${dotCls}"></span>
        <span class="mcp-item-name">${escapeHtml(s.name)}</span>
        <div class="kb-acts">
          <button type="button" data-mcp-act="test" data-id="${escapeHtml(s.id)}">测试</button>
          <button type="button" data-mcp-act="toggle" data-id="${escapeHtml(s.id)}" data-on="${s.enabled ? 1 : 0}">${s.enabled ? "停用" : "启用"}</button>
          <button type="button" data-mcp-act="del" data-id="${escapeHtml(s.id)}">删除</button>
        </div>
      </div>
      <div class="mcp-item-meta">${escapeHtml(meta)}</div>
    </div>`;
  }).join("");
  el.querySelectorAll("button[data-mcp-act]").forEach(btn => {
    btn.addEventListener("click", async () => {
      const act = btn.dataset.mcpAct;
      const id = btn.dataset.id;
      try {
        if (act === "test") {
          btn.textContent = "测试中…";
          const res = await api("POST", "/mcp/servers/test", { id });
          const srv = res && res.server;
          showToast(srv && srv.last_status === "ok"
            ? `MCP 已连通（${(srv.tools || []).length} 个工具，${srv.last_latency_ms}ms）`
            : "MCP 连接失败：" + ((srv && srv.last_error) || "请检查地址与鉴权"));
          loadKbList();
        } else if (act === "toggle") {
          await api("POST", "/mcp/servers/toggle", { id, enabled: btn.dataset.on !== "1" });
          loadKbList();
        } else if (act === "del") {
          await api("DELETE", "/mcp/servers/" + id);
          showToast("已移除 MCP 连接");
          loadKbList();
        }
      } catch (e) {
        showToast("MCP 操作失败：" + (e.message || ""));
      }
    });
  });
}

function initPwaInstall(){
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("sw.js?v=20261128-m33", { scope: "./" }).catch(() => {});
  }
  let deferredPrompt = null;
  const installBtn = $("btn-install-pwa");
  window.addEventListener("beforeinstallprompt", (ev) => {
    ev.preventDefault();
    deferredPrompt = ev;
    if (installBtn) installBtn.hidden = false;
  });
  window.addEventListener("appinstalled", () => {
    deferredPrompt = null;
    if (installBtn) installBtn.hidden = true;
    showToast("芝士已安装为桌面应用");
  });
  if (installBtn) {
    installBtn.addEventListener("click", async () => {
      if (!deferredPrompt) return;
      const pop = $("user-popover");
      if (pop) pop.hidden = true;
      deferredPrompt.prompt();
      try { await deferredPrompt.userChoice; } catch {}
      deferredPrompt = null;
      installBtn.hidden = true;
    });
  }
}

function parseMcpConnectionString(raw){
  const text = (raw || "").trim();
  if (!text) return null;
  if (text.startsWith("{")) {
    try {
      const obj = JSON.parse(text);
      let name = "", cfg = obj;
      if (obj.mcpServers && typeof obj.mcpServers === "object") {
        const keys = Object.keys(obj.mcpServers);
        if (keys.length) {
          name = keys[0];
          cfg = obj.mcpServers[name] || {};
        }
      } else if (obj.servers && typeof obj.servers === "object") {
        const keys = Object.keys(obj.servers);
        if (keys.length) {
          name = keys[0];
          cfg = obj.servers[name] || {};
        }
      }
      const url = String(cfg.url || cfg.serverUrl || cfg.endpoint || "").trim();
      const headers = (cfg.headers && typeof cfg.headers === "object") ? cfg.headers : {};
      let token = String(cfg.token || cfg.apiKey || cfg.auth_token || "").trim();
      if (!token && (headers.Authorization || headers.authorization)) {
        token = String(headers.Authorization || headers.authorization).trim();
      }
      if (url) {
        return { name: String(cfg.name || name || "").trim(), url, token, headers, tool: String(cfg.tool_name || cfg.tool || "").trim() };
      }
    } catch {}
  }
  if (/^https?:\/\//i.test(text)) {
    return { name: "", url: text.split(/\s+/)[0], token: "", headers: {}, tool: "" };
  }
  return null;
}

function initMcpForm(){
  const toggleBtn = $("btn-mcp-add-toggle");
  const form = $("mcp-form");
  const cancelBtn = $("btn-mcp-cancel");
  const connInput = $("mcp-conn");
  let parsedHeaders = null;
  if (!toggleBtn || !form) return;
  toggleBtn.addEventListener("click", () => {
    form.hidden = !form.hidden;
    if (!form.hidden && connInput) connInput.focus();
  });
  if (cancelBtn) cancelBtn.addEventListener("click", () => { form.hidden = true; });
  if (connInput) {
    connInput.addEventListener("input", () => {
      const parsed = parseMcpConnectionString(connInput.value);
      if (!parsed) return;
      if (parsed.name && !$("mcp-name").value.trim()) $("mcp-name").value = parsed.name;
      if (parsed.url) $("mcp-url").value = parsed.url;
      if (parsed.token) $("mcp-token").value = parsed.token;
      if (parsed.tool) $("mcp-tool").value = parsed.tool;
      parsedHeaders = (parsed.headers && Object.keys(parsed.headers).length) ? parsed.headers : null;
      showToast("已自动解析 MCP 连接串");
    });
  }
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const saveBtn = $("btn-mcp-save");
    const name = ($("mcp-name").value || "").trim();
    const url = ($("mcp-url").value || "").trim();
    const auth_token = ($("mcp-token").value || "").trim();
    const tool_name = ($("mcp-tool").value || "").trim();
    if (!url) return;
    if (saveBtn) { saveBtn.disabled = true; saveBtn.textContent = "连接中…"; }
    try {
      const res = await api("POST", "/mcp/servers", { name, url, auth_token, headers: parsedHeaders, tool_name, enabled: true });
      const srv = res && res.server;
      form.reset();
      parsedHeaders = null;
      form.hidden = true;
      showToast(srv && srv.last_status === "ok"
        ? `已接入 ${srv.name}（发现 ${(srv.tools || []).length} 个工具）`
        : `已保存 ${srv ? srv.name : "MCP"}，但握手失败：${(srv && srv.last_error) || "请检查地址"}`);
      loadKbList();
    } catch (e) {
      showToast("添加失败：" + (e.message || ""));
    } finally {
      if (saveBtn) { saveBtn.disabled = false; saveBtn.textContent = "连接并保存"; }
    }
  });
}

async function loadKbList(){
  const el = $("kb-list");
  if (el) el.innerHTML = '<div class="hist-empty">正在读取…</div>';
  try {
    const data = await api("GET", "/kb/docs");
    const br = $("kb-bridge-rows");
    if (br && data.enterprise_sources){
      const es = data.enterprise_sources;
      br.innerHTML =
        '<div class="kb-bridge-row"><span class="kb-dot ' + (es.memory_ok ? "ok" : "") + '"></span><span>企业记忆底座 · ' +
        (es.memory_ok ? (Number(es.memory_count || 0).toLocaleString("zh-CN") + " 条治理记忆 / " + Number(es.memory_docs || 0).toLocaleString("zh-CN") + " 份文档") : "未连接") +
        "</span></div>" +
        '<div class="kb-bridge-row"><span class="kb-dot ' + ((es.ledger_rows || es.packs) ? "ok" : "") + '"></span><span>专家智能体 AI 台账 · ' +
        Number(es.ledger_rows || 0).toLocaleString("zh-CN") + " 条台账记录 / " + Number(es.packs || 0) + " 份客户记忆包</span></div>";
    }
    renderMcpList(data.mcp_servers || []);
    if (!el) return;
    if (data.stats && $("kb-stats")){
      $("kb-stats").textContent = "共 " + data.stats.docs + " 份资料，启用 " + data.stats.enabled +
        " 份。生成答案时优先引用这里的事实；停用即不参与回答。";
    }
    const items = data.items || [];
    if (!items.length){
      el.innerHTML = '<div class="hist-empty">还没有资料。把公司简介、产品方案、报价口径、成功案例、常见异议话术贴进来，现场回答会明显更专业、更像自己人。</div>';
      return;
    }
    el.innerHTML = items.map(d =>
      '<div class="kb-item' + (d.enabled ? "" : " off") + '">' +
      '<div class="kb-meta"><span class="kb-cat">' + escapeHtml(d.category_label || d.category) + "</span>" +
      '<span class="ht">' + escapeHtml(d.title) + "</span>" +
      '<span class="kb-chunks">' + d.chunks + " 段</span></div>" +
      '<div class="kb-acts">' +
      '<button type="button" data-act="toggle" data-id="' + escapeHtml(d.id) + '" data-on="' + (d.enabled ? 1 : 0) + '">' + (d.enabled ? "停用" : "启用") + "</button>" +
      '<button type="button" data-act="del" data-id="' + escapeHtml(d.id) + '">删除</button>' +
      "</div></div>"
    ).join("");
    el.querySelectorAll("button").forEach(btn => {
      btn.addEventListener("click", async () => {
        try {
          if (btn.dataset.act === "toggle"){
            await api("POST", "/kb/docs/toggle", { id: btn.dataset.id, enabled: btn.dataset.on !== "1" });
            loadKbList();
          } else if (btn.dataset.act === "del"){
            await api("DELETE", "/kb/docs/" + btn.dataset.id);
            loadKbList();
          }
        } catch (err) {
          showToast("操作失败：" + (err.message || ""));
        }
      });
    });
  } catch (err) {
    el.innerHTML = '<div class="hist-empty">无法读取知识库：' + escapeHtml(err.message || "失败") + "</div>";
  }
}
function formatWhen(ts){
  if (!ts) return "";
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleString("zh-CN", { hour12: false });
}
function formatShortWhen(ts){
  if (!ts) return "";
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  const now = new Date();
  const hhmm = String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
  if (d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()){
    return "今天 " + hhmm;
  }
  const yest = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  if (d.getFullYear() === yest.getFullYear() && d.getMonth() === yest.getMonth() && d.getDate() === yest.getDate()){
    return "昨天 " + hhmm;
  }
  return (d.getMonth() + 1) + "/" + d.getDate() + " " + hhmm;
}
function formatDurationShort(sec){
  const s = Math.max(0, Math.round(Number(sec) || 0));
  if (!s) return "";
  if (s < 60) return s + "秒";
  const mins = Math.round(s / 60);
  if (mins < 60) return mins + "分钟";
  const h = Math.floor(mins / 60);
  const rem = mins % 60;
  return rem ? (h + "小时" + rem + "分") : (h + "小时");
}
function renderRecentHistory(items){
  const sb = $("sb-meetings");
  if (!sb) return;
  const list = (Array.isArray(items) ? items : []).slice(0, 18);
  if (!list.length){
    sb.innerHTML = '<div class="sb-empty">暂无历史会议</div>';
    return;
  }
  sb.innerHTML = list.map(item => {
    const active = sessionId && item.id === sessionId ? " active" : "";
    const createdTs = item.created_at || item.updated_at;
    const dur = formatDurationShort(item.duration_sec);
    const meta = [
      formatShortWhen(createdTs),
      dur,
      item.turn_count ? (item.turn_count + " 句") : "",
    ].filter(Boolean).join(" · ");
    const displayTitle = cleanHistoryTitle(item.title, createdTs);
    return `<div class="sb-item-wrap">
      <button type="button" class="sb-item${active}" data-id="${escapeHtml(item.id)}">
        <div class="sb-item-title">${escapeHtml(displayTitle)}</div>
        <div class="sb-item-meta">${escapeHtml(meta)}</div>
      </button>
      <button type="button" class="sb-del" data-del="${escapeHtml(item.id)}" title="删除这条记录" aria-label="删除">×</button>
    </div>`;
  }).join("");
  sb.querySelectorAll(".sb-item").forEach(btn => {
    btn.addEventListener("click", () => {
      document.body.classList.remove("sb-mobile-open");
      restoreHistory(btn.dataset.id);
    });
  });
  sb.querySelectorAll(".sb-del").forEach(btn => {
    btn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      const id = btn.dataset.del;
      if (!id) return;
      try {
        await api("DELETE", "/history/" + encodeURIComponent(id));
        if (sessionId === id) { resetToFreshWorkspace(); }
        showToast("已删除记录");
        loadRecentHistory();
      } catch (err) {
        showToast("删除失败：" + (err.message || ""));
      }
    });
  });
}
async function loadRecentHistory(){
  const sb = $("sb-meetings");
  if (!sb) return;
  try {
    const r = await fetch(API + "/history", { credentials: "include", cache: "no-store" });
    if (!r.ok) return;
    const data = await r.json();
    renderRecentHistory((data && data.items) || []);
  } catch {}
}
async function loadHistoryList(){
  const el = $("history-list");
  el.innerHTML = '<div class="hist-empty">正在读取历史…</div>';
  try {
    const data = await api("GET", "/history");
    if (data.retention) $("history-retention").textContent = data.retention;
    const items = data.items || [];
    if (!items.length){
      el.innerHTML = '<div class="hist-empty">还没有保存过的会议。开过会并产生转写或图谱后，会出现在这里。不会放入示例会议。</div>';
      return;
    }
    el.innerHTML = items.map(item => {
      const createdTs = item.created_at || item.updated_at;
      const meta = [
        formatWhen(createdTs),
        formatDurationShort(item.duration_sec),
        item.turn_count ? (item.turn_count + " 句") : "",
        item.industry,
        item.has_graph ? "有图谱" : "",
      ].filter(Boolean).join(" · ");
      return `<button type="button" class="hist-item" data-id="${escapeHtml(item.id)}">
        <div class="ht">${escapeHtml(item.title || "未命名会议")}</div>
        <div class="hm">${escapeHtml(meta)}</div>
      </button>`;
    }).join("");
    el.querySelectorAll(".hist-item").forEach(btn => {
      btn.addEventListener("click", () => restoreHistory(btn.dataset.id));
    });
  } catch (err) {
    el.innerHTML = '<div class="hist-empty">无法读取历史：' + escapeHtml(err.message || "失败") + "</div>";
  }
}

async function restoreHistory(id){
  if (!id) return;
  if (sessionId === id && !running && TranscriptUI.snapshotSegments(transcriptStore).length) {
    closeHistory();
    syncSidebarActive();
    return;
  }
  if (running) {
    if (!window.confirm("当前正在聆听，切换会议将自动结束本次录音并保存记录，确定切换吗？")) return;
    await stopListening();
  }
  try {
    const view = await api("GET", "/history/" + encodeURIComponent(id));
    applySessionView(view, { fromHistory: true });
    closeHistory();
  } catch (err) {
    setLiveState("无法打开这条历史：" + (err.message || "失败"), "err");
  }
}

function surfaceError(err, label){
  const msg = (err && err.message) ? err.message : String(err || "未知错误");
  try { console.error(label || "app", err); } catch {}
  const live = $("live-state");
  if (live) {
    live.textContent = (label || "操作失败") + "：" + msg;
    live.className = "live-state err";
  }
}

function onAction(fn, label){
  return function wrapped(ev){
    try {
      const result = fn(ev);
      if (result && typeof result.then === "function") {
        return result.catch((err) => surfaceError(err, label));
      }
      return result;
    } catch (err) {
      surfaceError(err, label);
    }
  };
}

function bindOne(target, event, fn, label){
  const el = typeof target === "string" ? $(target) : target;
  if (!el) {
    surfaceError(new Error("找不到控件 " + (label || target)), "界面控件缺失");
    return false;
  }
  el.addEventListener(event, onAction(fn, label));
  return true;
}

function applyPreset(key){
  const p = SCENARIO_PRESETS[key];
  if (!p) return;
  const same = activePreset === key;
  activePreset = same ? "" : key;
  document.querySelectorAll(".scene-tile").forEach(btn => {
    btn.classList.toggle("on", btn.dataset.preset === activePreset);
  });
  const hint = $("preset-active-hint");
  if (same){
    if ($("brief-goal")) $("brief-goal").value = "";
    if (hint) hint.textContent = "默认通用面客";
    syncBriefBadge();
    showToast("已取消场景预设");
    return;
  }
  // Only set the meeting goal for the chosen scenario; never inject fake company names!
  if ($("brief-goal")) $("brief-goal").value = p.label + "：" + p.goal;
  if (hint) hint.textContent = "已选：" + p.label;
  syncBriefBadge();
  showToast("已切换为「" + p.label + "」模式");
}

function stopLiveDemo(){
  demoTimers.forEach(t => clearTimeout(t));
  demoTimers = [];
  if (!demoRunning) return;
  demoRunning = false;
  clearInterval(recTimerId);
  recTimerId = 0;
  setLiveState("演练已结束，可继续对话或生成复盘");
  render();
}

async function startLiveDemo(){
  if (running || demoRunning) return;
  if (!briefParts().length){
    applyPreset("pricing");
  }
  demoRunning = true;
  manualWorkspace = true;
  recStartedAt = Date.now();
  clearInterval(recTimerId);
  recTimerId = setInterval(() => {
    if (demoRunning && recStartedAt) $("rec-timer").textContent = formatTimer(Date.now() - recStartedAt);
  }, 250);
  setLiveState("实景演练中 · 真实走路由与知识检索", "ok");
  render();
  try {
    await ensureSession();
  } catch (err) {
    stopLiveDemo();
    setLiveState("演练启动失败：" + (err.message || "失败"), "err");
    return;
  }
  DEMO_SCRIPT.forEach((step, idx) => {
    const tid = setTimeout(() => {
      if (!demoRunning) return;
      roles[step.speaker] = step.role;
      speakersMeta.set(step.speaker, "");
      upsertTranscript({
        type: "final",
        utterance_id: "demo-" + Date.now() + "-" + idx,
        speaker_id: step.speaker,
        text: step.text,
        uncertain: false,
      });
      if (idx === DEMO_SCRIPT.length - 1){
        const endTid = setTimeout(() => {
          if (demoRunning) stopLiveDemo();
        }, 12000);
        demoTimers.push(endTid);
      }
    }, step.delay);
    demoTimers.push(tid);
  });
}

function syncTeleprompterBtn(){
  const on = document.body.classList.contains("teleprompter");
  const btn = $("btn-teleprompter");
  const lbl = $("btn-teleprompter-label");
  if (btn) btn.classList.toggle("on", on);
  if (lbl) lbl.textContent = on ? "退出提词" : "提词大字";
}

function toggleTeleprompter(){
  if (!isInWorkspace()) return;
  document.body.classList.toggle("teleprompter");
  syncTeleprompterBtn();
  if (!document.body.classList.contains("teleprompter") && livePayload && livePayload.edges){
    requestAnimationFrame(() => drawEdges(livePayload.edges));
  }
}

function bindControls(){
  bindOne("btn-start", "click", startListening, "开始聆听");
  bindOne("btn-launch-start", "click", startListening, "启动台开始聆听");
  bindOne("btn-demo-run", "click", startLiveDemo, "30秒实景演练");
  bindOne("btn-demo-stop", "click", stopLiveDemo, "停止演练");
  bindOne("btn-teleprompter", "click", toggleTeleprompter, "提词大字模式");
  bindOne("btn-sidebar-toggle", "click", () => {
    if (window.matchMedia("(max-width: 1023px)").matches) document.body.classList.remove("sb-mobile-open");
    else document.body.classList.toggle("sb-collapsed");
  }, "收起侧边栏");
  bindOne("btn-sidebar-open", "click", () => {
    if (window.matchMedia("(max-width: 1023px)").matches) document.body.classList.toggle("sb-mobile-open");
    else document.body.classList.remove("sb-collapsed");
  }, "展开侧边栏");
  if ($("hud-obj-btn")){
    bindOne("hud-obj-btn", "click", () => { openRightTab("minutes"); }, "打开异议与纪要");
  }
  document.querySelectorAll(".scene-tile").forEach(btn => {
    bindOne(btn, "click", () => applyPreset(btn.dataset.preset), "选择会议场景");
  });
  bindOne("btn-stop", "click", () => stopListening(), "停止");
  bindOne("btn-clear", "click", clearSession, "清空");
  bindOne("btn-mute", "click", toggleMute, "静音切换");
  bindOne("btn-enroll", "click", openVpPanel, "打开声纹库");
  if ($("btn-vp-close")) bindOne("btn-vp-close", "click", closeVpPanel, "关闭声纹库");
  if ($("btn-vp-enroll-me")) bindOne("btn-vp-enroll-me", "click", enrollMe, "录制我的声纹");
  if ($("btn-vp-enroll-other")) bindOne("btn-vp-enroll-other", "click", enrollOther, "录制他人声纹");
  document.querySelectorAll(".vp-seg-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      const m = btn.dataset.vpMode || "me";
      document.querySelectorAll(".vp-seg-btn").forEach(b => {
        const on = b.dataset.vpMode === m;
        b.classList.toggle("on", on);
        b.setAttribute("aria-selected", on ? "true" : "false");
      });
      if ($("vp-mode-me")) $("vp-mode-me").hidden = m !== "me";
      if ($("vp-mode-other")) $("vp-mode-other").hidden = m !== "other";
      if (m === "other" && $("vp-other-name")) $("vp-other-name").focus();
    });
  });
  document.querySelectorAll(".vp-ltab").forEach(btn => {
    btn.addEventListener("click", () => {
      const t = btn.dataset.vpTab || "saved";
      document.querySelectorAll(".vp-ltab").forEach(b => {
        const on = b.dataset.vpTab === t;
        b.classList.toggle("on", on);
        b.setAttribute("aria-selected", on ? "true" : "false");
      });
      if ($("vp-list")) $("vp-list").hidden = t !== "saved";
      if ($("vp-recent-list")) $("vp-recent-list").hidden = t !== "recent";
    });
  });
  loadVoiceprints();
  bindOne("mic-select", "change", () => switchMic($("mic-select").value), "切换麦克风");
  if ($("capture-system-check")){
    bindOne("capture-system-check", "change", () => {
      if (running) toggleMidMeetingSystemAudio();
      else syncCaptureModeUI($("capture-system-check").checked ? "meeting" : "mic");
    }, "切换线上会议音");
  }
  if ($("btn-addon-system")){
    bindOne("btn-addon-system", "click", () => {
      syncCaptureModeUI(captureMode === "meeting" ? "mic" : "meeting");
    }, "切换同步收录线上会议音");
  }
  if ($("btn-sys-audio")){
    bindOne("btn-sys-audio", "click", () => {
      if (running) {
        toggleMidMeetingSystemAudio();
      } else {
        const next = captureMode === "meeting" ? "mic" : "meeting";
        syncCaptureModeUI(next);
        showToast(next === "meeting" ? "已开启系统音：点「开始聆听」时将同步收录电脑声音" : "已切换为仅麦克风收音");
      }
    }, "切换收录系统声音");
  }
  bindOne("btn-launch-mic", "click", () => toggleAvPopover($("btn-launch-mic")), "打开麦克风设置");
  bindOne("btn-av-live", "click", () => toggleAvPopover($("btn-av-live")), "切换音频设置");
  bindOne("btn-av-close", "click", closeAvPopover, "关闭音频设置");
  if (navigator.mediaDevices && navigator.mediaDevices.addEventListener){
    try { navigator.mediaDevices.addEventListener("devicechange", populateMicSelect); } catch {}
  }
  populateMicSelect();
  bindOne("text-form", "submit", ev => {
    ev.preventDefault();
    const text = $("text-input").value.trim();
    if (!text) return;
    const speakerKey = $("text-speaker").value === "user" ? "spk_typed_me" : "spk_typed_client";
    roles[speakerKey] = $("text-speaker").value === "user" ? "me" : "client";
    speakersMeta.set(speakerKey, "");
    upsertTranscript({ type: "final", utterance_id: "typed-" + Date.now(), speaker_id: speakerKey, text, uncertain: false });
    $("text-input").value = "";
  }, "文字发送");
  bindOne("btn-start-brief", "click", () => {
    if (running || sessionId) saveBrief();
    else {
      closeBriefPanel();
      startListening();
    }
  }, "背景保存或开始");
  bindOne("btn-brief-save-only", "click", () => {
    closeBriefPanel();
    showToast("会议背景已保存");
  }, "仅保存背景");
  if ($("btn-open-brief")) bindOne("btn-open-brief", "click", openBriefPanel, "填写会前背景");
  bindOne("btn-brief-close", "click", closeBriefPanel, "关闭会议背景");
  if ($("btn-edit-brief")) bindOne("btn-edit-brief", "click", openBriefPanel, "编辑会议背景");
  if ($("btn-edit-brief-inline")) bindOne("btn-edit-brief-inline", "click", openBriefPanel, "修改会议背景");
  const titleEl = $("framework-title");
  if (titleEl){
    titleEl.addEventListener("keydown", ev => {
      if (ev.key === "Enter"){ ev.preventDefault(); titleEl.blur(); }
    });
    titleEl.addEventListener("blur", () => {
      const next = (titleEl.textContent || "").trim().slice(0, 60);
      const prev = meetingTitle();
      if (next && next !== "新会议" && next !== prev){
        sessionTitle = next;
        sessionTitleManual = true;
        pushSnapshot({ manualTitle: true }).then(() => loadRecentHistory());
        showToast("已手动修改标题（后续不再自动更改）");
      } else {
        titleEl.textContent = meetingTitle();
      }
    });
  }
  document.querySelectorAll(".ls-chip").forEach(btn => {
    bindOne(btn, "click", () => {
      const q = btn.dataset.q || "";
      if (q) enqueueTurn("customer", q, { force: true, noRecord: true });
    }, "主动递招");
  });
  if ($("copilot-ask-form")){
    bindOne("copilot-ask-form", "submit", ev => {
      ev.preventDefault();
      const inp = $("copilot-ask-input");
      const q = (inp && inp.value || "").trim();
      if (!q) return;
      manualWorkspace = true;
      centerTab = "answer";
      applyCenterTab();
      // 0ms Optimistic Card: show user's exact verbatim question at the top immediately with shimmer loading!
      streamingCard = {
        id: "pending_" + Date.now(),
        question: q,
        questionRaw: q,
        manual: true,
        text: "",
        kbRefs: [],
      };
      renderTimeline();
      enqueueTurn("customer", q, { force: true, noRecord: true });
      inp.value = "";
      const sc = $("answer-scroll");
      if (sc) sc.scrollTo({ top: 0, behavior: "smooth" });
    }, "私密提问");
  }
  bindOne("btn-focus", "click", () => {
    document.body.classList.toggle("focus");
    const on = document.body.classList.contains("focus");
    const b = $("btn-focus");
    if (b) b.classList.toggle("on", on);
    if (!on && livePayload && livePayload.edges) requestAnimationFrame(() => drawEdges(livePayload.edges));
  }, "专注模式");
  bindOne("btn-history", "click", openHistory, "打开历史");
  bindOne("btn-history-close", "click", closeHistory, "关闭历史");
  bindOne("history-backdrop", "click", () => {
    closeAllDrawers();
  }, "关闭面板");
  document.addEventListener("click", ev => {
    const pop = $("av-popover");
    if (!pop || pop.hidden) return;
    if (pop.contains(ev.target)) return;
    if ($("btn-launch-mic") && $("btn-launch-mic").contains(ev.target)) return;
    if ($("btn-av-live") && $("btn-av-live").contains(ev.target)) return;
    closeAvPopover();
  });
  bindOne("btn-kb", "click", openKb, "打开知识库");
  bindOne("btn-kb-close", "click", closeKb, "关闭知识库");
  if ($("btn-hotwords-save")) bindOne("btn-hotwords-save", "click", saveHotwords, "保存热词");
  bindOne("role-hint", "click", () => { roleHintDismissed = true; updateRoleHint(); }, "关闭角色提示");
  if ($("kb-search-form")){
    bindOne("kb-search-form", "submit", async ev => {
      ev.preventDefault();
      const q = ($("kb-search-input").value || "").trim();
      const box = $("kb-search-results");
      if (!q || !box) return;
      box.hidden = false;
      box.innerHTML = '<div class="kb-hit">正在检索记忆底座与 AI 台账…</div>';
      try {
        const res = await api("POST", "/kb/search", { query: q, customer: ($("brief-customer").value || "").trim() });
        const all = (res.enterprise_hits || []).concat((res.hits || []).map(h => ({ category: h.category, title: h.title, snippet: h.chunk_text })));
        if (!all.length){
          box.innerHTML = '<div class="kb-hit">未命中相关条目</div>';
          return;
        }
        box.innerHTML = all.map(h =>
          '<div class="kb-hit"><div class="kb-hit-head">' + escapeHtml([h.category, h.title].filter(Boolean).join(" · ")) +
          "</div><div>" + escapeHtml((h.snippet || "").slice(0, 140)) + "</div></div>"
        ).join("");
      } catch (err) {
        box.innerHTML = '<div class="kb-hit">检索失败：' + escapeHtml(err.message || "") + "</div>";
      }
    }, "检索企业知识源");
  }
  if ($("kb-form")) bindOne("kb-form", "submit", ev => {
    ev.preventDefault();
    const content = $("kb-content").value.trim();
    if (!content){ showToast("内容不能为空"); return; }
    const title = $("kb-title-input").value.trim();
    api("POST", "/kb/docs", {
      category: $("kb-category").value,
      title: title || content.replace(/\s+/g, " ").slice(0, 20),
      content,
    }).then(() => {
      $("kb-title-input").value = "";
      $("kb-content").value = "";
      showToast("已保存到知识库");
      loadKbList();
    }).catch(err => showToast("保存失败：" + (err.message || "")));
  }, "知识库保存");
  window.copyMinutes = () => {
    const payload = livePayload || {};
    const has = (payload.nodes || []).length || (payload.next_questions || []).length;
    if (!has) { showToast("还没有纪要可复制"); return; }
    copyText(buildMinutesText(), "纪要已复制");
  };
  window.copyTranscript = () => {
    const turns = TranscriptUI.buildTurns(transcriptStore) || [];
    if (!turns.length) { showToast("还没有转写内容"); return; }
    copyText(buildTranscriptText(), "转写已复制");
  };
  if ($("btn-copy-minutes")) bindOne("btn-copy-minutes", "click", window.copyMinutes, "复制纪要");
  if ($("btn-copy-transcript")) bindOne("btn-copy-transcript", "click", window.copyTranscript, "复制转写全文");
  bindOne("btn-recap", "click", generateRecap, "生成复盘");
  bindOne("btn-recap-dismiss", "click", () => { recapDismissed = true; maybeShowRecapBar(); }, "暂不复盘");
  bindOne("btn-recap-close", "click", closeRecapPanel, "关闭复盘");
  bindOne("btn-recap-copy", "click", () => {
    if (!liveRecap){ showToast("先生成复盘"); return; }
    copyText(recapMarkdown(liveRecap), "复盘已复制");
  }, "复制复盘");
  bindOne("btn-recap-download", "click", downloadRecap, "下载复盘");
  document.addEventListener("keydown", onAction(ev => {
    if (ev.key === "Escape"){
      closeAllDrawers();
      if (document.body.classList.contains("teleprompter")) toggleTeleprompter();
    } else if ((ev.key === "t" || ev.key === "T") && !ev.metaKey && !ev.ctrlKey && !ev.altKey){
      const tag = (document.activeElement && document.activeElement.tagName) || "";
      if (!["INPUT", "TEXTAREA", "SELECT"].includes(tag) && isInWorkspace()){
        toggleTeleprompter();
      }
    }
  }, "快捷键"));
  document.querySelectorAll(".mobile-tabs .tab").forEach(btn => {
    bindOne(btn, "click", () => { tab = btn.dataset.tab; applyMobileTab(); }, "切换栏目");
  });
  document.querySelectorAll(".vtab").forEach(btn => {
    bindOne(btn, "click", () => { centerTab = btn.dataset.vtab; applyCenterTab(); }, "切换主视图");
  });
  document.querySelectorAll(".rtab").forEach(btn => {
    bindOne(btn, "click", () => { rightTab = btn.dataset.rtab; applyRightTab(); }, "切换右侧视图");
  });
  applyRightTab();
  initUserMenu();
  initMcpForm();
  initPwaInstall();
  initVpTagModal();
  window.addEventListener("resize", onAction(() => {
    closeAvPopover();
    applyMobileTab();
  }, "窗口尺寸"));
  document.addEventListener("visibilitychange", onAction(() => {
    // Keep listening when the tab goes to the background: real meetings
    // require switching to slides/pricing docs/DingTalk mid-conversation.
    if (document.visibilityState === "hidden" && running){
      setLiveState("页面已切到后台，仍在聆听。", "ok");
    }
  }, "后台提示"));
  window.addEventListener("pagehide", onAction(() => { if (running) stopListening(); }, "离开页面"));
}


async function probe(){
  const notes = [];
  try {
    const me = await api("GET", "/auth/status");
    if (!(me && me.ok)) notes.push("登录状态异常");
  } catch {
    notes.push("需要先登录");
  }
  try {
    const r = await fetch(SPEECH_HEALTH, { cache: "no-store" });
    const j = await r.json();
    if (!j.ready) notes.push("语音服务未就绪");
  } catch {
    notes.push("语音服务不可达");
  }
  try {
    const r = await fetch(API + "/health", { cache: "no-store" });
    const j = await r.json();
    if (!j.model_configured) notes.push("模型未配置");
    searchConfigured = !!j.search_configured;
    if (!searchConfigured) notes.push("检索未配置，不展示未核实资料");
  } catch {
    notes.push("模型服务不可达");
  }
  const st = $("st-main");
  if (st){
    st.textContent = notes.length ? "部分就绪：" + notes.join("；") : "已就绪";
    // Keep the pill skin: className was previously overwritten, losing
    // status-pill (and with it the dot, ellipsis and mobile hiding).
    st.className = "status-pill " + (notes.length ? "warn" : "ok");
    st.title = st.textContent;
  }
}

try {
  bindControls();
} catch (err) {
  surfaceError(err, "无法绑定按钮");
}
try {
  follow = TranscriptUI.createFollow($("transcript"), $("btn-jump-latest"), () => {
    renderWindow = TranscriptUI.RENDER_WINDOW;
    renderTranscript();
  });
  render();
} catch (err) {
  surfaceError(err, "界面初始化失败");
}
Promise.resolve()
  .then(() => Promise.all([probe(), loadRecentHistory()]))
  .catch((err) => surfaceError(err, "健康检查失败"));
