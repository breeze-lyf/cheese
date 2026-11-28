<div align="center">
  <img src="frontend/assets/cheese-logo.png" width="88" height="88" alt="芝士 Cheese Logo" />
  <h1>芝士（Cheese）· 面客会议实时智能体</h1>
  <p>
    <strong>面向 B2B 面客交流、售前调研、报价谈判与技术评审的实时 AI 会议副驾</strong><br/>
    线下麦克风 + 线上系统音双轨采音 · SenseVoiceSmall 句末精修 · ERes2NetV2 持久化声纹 · MCP 知识库 · 因果图谱
  </p>
</div>

---

## 核心特性

- **macOS 原生毛玻璃工作台 & PWA 安装**
  - 三栏协同布局：左侧历史会议（自动总结标题 + 创建时间与时长统计）、中栏「实时应答 / 业务图谱」、右侧「实时转写 / 异议与承诺 / 会议纪要」。
  - 支持 Chrome / Edge / Safari 一键安装为独立桌面或手机端 PWA 应用。
- **高精度本地私有化语音引擎（纯 CPU 运行，`sherpa-onnx`）**
  - **两阶段 ASR**：Streaming Zipformer 0.2s 实时草稿 + **阿里 SenseVoiceSmall (FP32)** 句末精修（自带数字 ITN 与中英标点，单句约 100ms）。
  - **ERes2NetV2 持久化声纹**：支持「我」3 秒注册与会中一键记住同事/客户，按登录账号隔离存储，高置信度 EMA 质心自演化。
  - **双源采音 + 即时暂停/停止**：默认采集线下麦克风，可随时叠加收录线上会议系统音（腾讯会议 / 钉钉 / 浏览器标签页）。
- **智能三级路由 & 实时递招**
  - 自动静默过滤寒暄、杂音与 ASR 单字母幻觉，仅针对真实业务问题流式推送可脱口而出的口语化话术，底部提供「更简短 (15s) / 更专业 / 换个切入点」及**随时私密提问框**（不写入转写）。
- **MCP 外部知识库 & 企业知识底座**
  - 原生支持标准 **MCP (Streamable HTTP / JSON-RPC 2.0)** 知识库连接（自动发现 `search/query` 工具、按用户隔离、2.5s 并行检索），同时预留只读企业记忆底座与台账桥接 (`enterprise_bridge.py`)。
- **交互式业务图谱（因果流 DAG + 思维导图）**
  - 零依赖自由画布，支持拖拽平移、滚轮缩放、因果链路高亮与一键切换「因果流 / 思维导图」。

---

## 目录结构

```text
├── frontend/          # 纯静态原生前端 (HTML / CSS / Vanilla JS + PWA)
│   ├── assets/        # 品牌图标与 PWA Manifest 资源
│   ├── index.html
│   ├── styles.css
│   ├── app.js
│   ├── graph-canvas.js
│   ├── transcript-ui.js
│   ├── pcm-worklet.js
│   ├── manifest.webmanifest
│   └── sw.js
├── backend/           # 会话、路由、LLM 流式应答、MCP 客户端与历史记录服务 (:8812)
│   ├── app.py
│   ├── model.py
│   ├── router.py
│   ├── mcp_client.py
│   ├── enterprise_bridge.py
│   ├── sessions.py
│   ├── history.py
│   ├── kb.py
│   ├── schema.py
│   ├── search.py
│   ├── platform_auth.py
│   └── .env.example
└── speech/            # 独立本地语音服务：Streaming ASR + SenseVoiceSmall + ERes2NetV2 (:8813)
    ├── app.py
    ├── engine.py
    ├── cluster.py
    ├── voiceprints.py
    ├── platform_auth.py
    ├── hotwords.txt
    └── .env.example
```

---

## 快速启动

### 1. 启动后端服务 (`:8812`)

```bash
cd backend
cp .env.example .env
# 编辑 .env 填入你的 OPENAI_API_KEY / MODEL / ACCESS_TOKEN
python3 app.py
```

### 2. 启动语音服务 (`:8813`)

需要 Python 环境安装 `sherpa-onnx` 与 `numpy`，并在 `speech/models/` 下放置：
- 流式草稿模型：`sherpa-onnx-streaming-zipformer-bilingual-zh-en-*`
- 句末精修模型：`sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17`
- 声纹模型：`3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx`
- VAD 模型：`silero_vad.onnx`

```bash
cd speech
cp .env.example .env
python3 app.py
```

### 3. 静态前端与反向代理

将 `frontend/` 挂载到 Nginx（或任意静态服务器），并将 `/p-api/live-assist/` 反代至 `127.0.0.1:8812`、`/p-api/live-assist-speech/`（含 WebSocket Upgrade）反代至 `127.0.0.1:8813` 即可访问。

---

## License

MIT
