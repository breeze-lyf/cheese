const stateEl = document.getElementById("state");
const logEl = document.getElementById("log");
const chipsEl = document.getElementById("chips");
const startBtn = document.getElementById("btn-start");
const stopBtn = document.getElementById("btn-stop");
const tokenInput = document.getElementById("token");

let media = null;
let audioCtx = null;
let source = null;
let worklet = null;
let processor = null;
let ws = null;
let running = false;
const speakers = new Map();
let leftover = new Float32Array(0);

function setState(text, cls){
  stateEl.textContent = text;
  stateEl.className = "mic-state" + (cls ? " " + cls : "");
}

function addLine(speaker, text, kind){
  const li = document.createElement("div");
  li.className = "case-card";
  li.innerHTML = `<h3>${speaker || "unassigned"} · ${kind}</h3><p></p>`;
  li.querySelector("p").textContent = text;
  logEl.prepend(li);
}

function renderChips(){
  if (!speakers.size){
    chipsEl.innerHTML = "";
    return;
  }
  chipsEl.innerHTML = [...speakers.entries()].map(([id, meta]) =>
    `<div class="chip ${id}"><span class="dot"></span><span class="who">${id}</span><span class="meta">${meta}</span></div>`
  ).join("");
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

function feed(f32, sampleRate){
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  const resampled = downsample(f32, sampleRate, 16000);
  const merged = new Float32Array(leftover.length + resampled.length);
  merged.set(leftover);
  merged.set(resampled, leftover.length);
  const frame = 1600; // 100ms at 16k
  let off = 0;
  while (off + frame <= merged.length){
    const slice = merged.subarray(off, off + frame);
    ws.send(floatTo16(slice).buffer);
    off += frame;
  }
  leftover = merged.subarray(off);
}

async function start(){
  if (running) return;
  const token = tokenInput.value.trim();
  if (!token){
    setState("请先粘贴访问令牌。令牌不会写入页面。", "err");
    return;
  }
  if (!window.isSecureContext){
    setState("当前不是安全上下文，浏览器不能打开麦克风。请使用 HTTPS。", "err");
    return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia){
    setState("这个浏览器不支持 getUserMedia。仍可在设计预览里看版式，或换浏览器再试。", "err");
    return;
  }
  startBtn.disabled = true;
  setState("正在申请麦克风…");
  try {
    media = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 },
      video: false,
    });
  } catch (err) {
    startBtn.disabled = false;
    const name = err && err.name;
    if (name === "NotAllowedError") setState("麦克风权限被拒绝。", "err");
    else if (name === "NotFoundError") setState("没有找到麦克风设备。", "err");
    else setState("无法打开麦克风：" + (name || "未知错误"), "err");
    return;
  }
  leftover = new Float32Array(0);
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/p-api/live-assist-speech/ws`);
  ws.binaryType = "arraybuffer";
  ws.onopen = () => {
    ws.send(JSON.stringify({ type: "auth", token }));
    ws.send(JSON.stringify({ type: "config", sample_rate: 16000, encoding: "pcm_s16le" }));
  };
  ws.onmessage = (ev) => {
    let data;
    try { data = JSON.parse(ev.data); } catch { return; }
    if (data.type === "ready") setState("已连接，正在转写。停止后会关闭麦克风。");
    if (data.type === "error") setState((data.message || data.code || "服务错误"), "err");
    if (data.type === "interim" && data.text) addLine(data.speaker_id || "…", data.text, "中间结果");
    if (data.type === "final"){
      if (data.speaker_id) speakers.set(data.speaker_id, data.uncertain ? "不确定" : "已确定");
      renderChips();
      addLine(data.speaker_id || "Unknown", data.text || "（空）", data.uncertain ? "已确定 · 说话人不确定" : "已确定");
    }
    if (data.type === "reattribute"){
      addLine(data.speaker_id, `更正 ${data.utterance_id}：${data.previous} → ${data.speaker_id}`, "重新归属");
    }
  };
  ws.onclose = () => {
    if (running) setState("连接已断开。麦克风将关闭。", "warn");
  };
  ws.onerror = () => setState("WebSocket 出错。", "err");

  audioCtx = new AudioContext({ sampleRate: 48000 });
  source = audioCtx.createMediaStreamSource(media);
  const onAudio = (f32) => feed(f32, audioCtx.sampleRate);
  const mute = audioCtx.createGain();
  mute.gain.value = 0;
  try {
    await audioCtx.audioWorklet.addModule("pcm-worklet.js");
    worklet = new AudioWorkletNode(audioCtx, "pcm-tap");
    worklet.port.onmessage = (e) => onAudio(e.data);
    source.connect(worklet);
    worklet.connect(mute);
  } catch (err) {
    processor = audioCtx.createScriptProcessor(4096, 1, 1);
    processor.onaudioprocess = (e) => onAudio(e.inputBuffer.getChannelData(0).slice());
    source.connect(processor);
    processor.connect(mute);
  }
  mute.connect(audioCtx.destination);
  running = true;
  stopBtn.disabled = false;
  setState("已开始。请对着麦克风说中文；说话人标签来自声纹聚类，不是身份识别。");
}

async function stop(){
  running = false;
  startBtn.disabled = false;
  stopBtn.disabled = true;
  leftover = new Float32Array(0);
  try { if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "stop" })); } catch {}
  try { if (ws) ws.close(); } catch {}
  ws = null;
  try { if (worklet) worklet.disconnect(); } catch {}
  try { if (processor) processor.disconnect(); } catch {}
  try { if (source) source.disconnect(); } catch {}
  worklet = processor = source = null;
  if (audioCtx){ try { await audioCtx.close(); } catch {} audioCtx = null; }
  if (media){
    media.getTracks().forEach(t => t.stop());
    media = null;
  }
  setState("已停止。麦克风和连接已释放。");
}

startBtn.addEventListener("click", start);
stopBtn.addEventListener("click", stop);
window.addEventListener("pagehide", stop);
document.addEventListener("visibilitychange", () => {
  if (document.hidden && running){
    setState("页面已进入后台。转写可能被中断；如需结束请点停止，以释放麦克风。", "warn");
  }
});
