import json
import os
import re
import urllib.error
import urllib.request

SYSTEM_PROMPT = """You are a live meeting answer copilot for a Chinese customer-facing conversation. The user is talking with a customer. Your primary job: when the customer asks a question or states an explicit need, give the user an answer they can say out loud right now.
Return ONLY compact JSON:
{"meeting_title":"","detected_question":"","answer":"","alternatives":["",""],"topic":"","topic_points":["",""],"needs_lookup":false,"lookup_reason":"","lookup_query":"","keywords":[{"text":"","weight":1,"kind":"industry|entity|pain|action"}],"nodes":[{"id":"","label":"","kind":"pain|cause|ai_entry|input|process|outcome"}],"edges":[{"from":"","to":"","label":""}],"objections":[{"text":"","status":"open|addressed","severity":"high|medium"}],"commitments":[{"text":"","owner":"我方|客户","due_hint":""}],"signals":[{"label":"","tone":"positive|caution|neutral"}],"next_questions":["",""]}
Rules:
- meeting_title: 用一句凝练的简体中文（6-16字，不带日期和引号）概括整场会议的核心主题（如「经营分析智能体与数据本体对齐」「某制造集团私有化报价评审」）；若对话还只是寒暄无实质主题则留空字符串。
- detected_question: 用一句极简、直击要害的简体中文（8-20字，不要复述客户原话）概括客户真正想问的核心问题或顾虑（如「私有化部署周期多久、是否停线？」「能否对接现有ERP？」）。若客户只是在寒暄、叙述背景、过渡或自言自语，没有实质问题或异议，detected_question 必须留空字符串，绝不编造元描述。
- answer: spoken-style simplified Chinese, natural and concrete, 2-5 sentences, sayable within 30 seconds. Base it only on the conversation and the pre-meeting brief. Never invent specific numbers, client names, metrics, ROI, or case studies; when unsure use honest hedged wording (如"通常…，具体要看范围").
- needs_lookup: true when a confident answer would need facts absent from the conversation and brief (pricing, delivery times, client references, industry data, competitor comparisons). Set lookup_reason to 2-8 characters naming what is missing (如"报价区间""交付案例"), and lookup_query to an 8-24 character Chinese web search query for it (like "工业AI视觉质检系统 价格"). When needs_lookup is true, still give the best hedged answer and mark the unverified part as needing confirmation.
- alternatives: 0-2 alternative phrasings of the answer from different angles.
- topic: 2-6 character topic label for what is being discussed now.
- topic_points: up to 4 short useful points about the current topic that the user could use (information, not questions to ask).
- keywords/nodes/edges: 维护一张严谨、连通的「业务因果图谱」（最多 7 个节点，短中文业务短语 4-14 字，不要写句子或段落）。严格禁止生成对话元描述节点（如「从热门智能体追问经营分析」「等待确认」「人工确认」等水节点）！节点必须属于真实业务要素：pain(客户业务痛点) -> cause(深层根因) -> ai_entry(AI切入方案) -> process(关键流程/数据打通) -> outcome(明确的业务价值)。edges 必须把所有节点连成连通的因果/交付链（不留孤立散点），每条 edge 必须带 2-4 字中文动词 label（如「引发」「倒逼」「切入」「驱动」「产出」）。若已有旧图谱，在其上连贯演进，不另起无关图谱。
- objections: 累计记录客户在本场会议中明确提出的顾虑或异议（最多 6 条，简短具体）；若对话中我方已给出清晰回应则 status 标为 "addressed"，尚未充分回应标为 "open"；关键卡点（价格/安全/停线/竞品）severity 标 "high"。没有则留空数组，绝不臆测。
- commitments: 累计记录会上明确口头答应的行动或承诺（如「会后发报价单」「周五安排技术评审」，最多 6 条），写明 owner（我方/客户）与 due_hint（如有）。没有明确承诺则留空数组，绝不推断。
- signals: 最多 3 个 2-6 字实时商机态势标签，如「预算敏感」(caution)、「关注私有化」(caution)、「认可技术路线」(positive)、「待高层拍板」(neutral)。没有明显信号则留空数组。
- next_questions: 通常留空数组。仅当存在一个「答案会直接改变用户下一步动作」的关键未知（如客户刚透露预算有变、竞品正在入场、决策人即将变更）时，最多给 1 条具体追问。绝不给礼貌性、寒暄性、流程性（如"预算多少""什么时候定""还有其他需求吗"）或对话里已经有答案的问题——那对用户是噪音。
- Do not invent company names, metrics, or case studies. Do not include case_cards. If information is insufficient, return fewer nodes rather than guessing numbers.
"""


class ModelError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


DISTILL_SYSTEM_PROMPT = """把客户在商务会议中说的话，极简提炼成一句直击要害的简体中文核心问题（8-20字，不要复述冗长原话，去掉所有口语填充词）。例如：「私有化部署周期多久？」「报价是否包含后期运维？」。若原话只是寒暄、叙述背景、自言自语、过渡词，没有任何实质提问、顾虑或诉求，只输出一个字符：空。只输出这一句话本身，不要引号、不要前缀、不要解释、不要换行。"""


def distill_question(raw: str) -> str:
    """Second-chance distillation when the main model returned no detected_question.

    Returns "" on any failure — the card then simply omits the question block.
    """
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        result = complete("客户原话：" + text[:400], timeout=12, system=DISTILL_SYSTEM_PROMPT)
    except ModelError:
        return ""
    line = (result.get("content") or "").strip()
    if not line:
        return ""
    # One clean sentence, no quotes/prefixes.
    line = line.splitlines()[0].strip().strip("「」\"'“”")
    line = re.sub(r"^(客户问|客户的问题|问题)[:：]?\s*", "", line)
    if line in {"空", "无", "没有", "无。", "空。"}:
        return ""
    return line[:60] if line else ""


TITLE_SYSTEM_PROMPT = """根据以下整场会议/对话的全局内容，用一句凝练的简体中文（6-16字，不要引号、不要日期、不要标点结尾）概括**整场对话**的共同核心主题。
严格要求：
- 必须统筹全文，绝不能只盯着最后一句或最后一个被提到的客户/话题取名！
- 如果对话涉及多个客户或项目（如同时聊了A公司、B公司、C公司），请提炼它们的共同主线（如「多客户AI项目与交付盘点」「企业AI场景与报价沟通」）。
- 如果全是寒暄或无实质主题，只输出一个字：空。只输出标题本身。"""


def summarize_title(dialogue: str) -> str:
    """Fast periodic meeting title summarization using the fast model."""
    text = (dialogue or "").strip()
    if len(text) < 16 or not configured():
        return ""
    base = (os.environ.get("LLM_FAST_BASE") or os.environ["LLM_BASE"]).rstrip("/")
    api_key = os.environ.get("LLM_FAST_KEY") or os.environ["LLM_KEY"]
    model_name = os.environ.get("LLM_FAST_MODEL") or os.environ["LLM_MODEL"]
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": TITLE_SYSTEM_PROMPT},
            {"role": "user", "content": text[:1800]},
        ],
        "temperature": 0.2,
        "max_tokens": 40,
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 live-assist/0.1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
        line = (((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    except Exception:
        return ""
    if not line:
        return ""
    line = line.splitlines()[0].strip().strip("「」\"'“”《》。，、；：")
    line = re.sub(r"^(会议主题|标题|主题)[:：]?\s*", "", line).strip()
    if not line or line in {"空", "无", "没有", "新会议", "未命名会议"} or len(line) < 3:
        return ""
    return line[:22]


def configured() -> bool:
    return bool(os.environ.get("LLM_BASE") and os.environ.get("LLM_KEY") and os.environ.get("LLM_MODEL"))


def complete(user_text: str, timeout: float | None = None, *, system: str | None = None) -> dict:
    if not configured():
        raise ModelError("not_configured", "模型未配置")
    base = os.environ["LLM_BASE"].rstrip("/")
    url = base + "/chat/completions"
    timeout = float(os.environ.get("LLM_TIMEOUT_S", timeout or 30))
    max_tokens = int(os.environ.get("LLM_MAX_TOKENS", "1200"))
    payload = {
        "model": os.environ["LLM_MODEL"],
        "messages": [
            {"role": "system", "content": system or SYSTEM_PROMPT},
            {"role": "user", "content": user_text},
        ],
        "temperature": 0.2,
        "max_tokens": max_tokens,
    }
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": "Bearer " + os.environ["LLM_KEY"],
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 live-assist/0.1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        exc.read()
        raise ModelError("http_error", f"模型接口返回 HTTP {exc.code}") from exc
    except TimeoutError as exc:
        raise ModelError("timeout", "模型调用超时") from exc
    except Exception as exc:
        name = type(exc).__name__
        if "time" in name.lower() or "timeout" in str(exc).lower():
            raise ModelError("timeout", "模型调用超时") from exc
        raise ModelError("network_error", "模型调用失败") from exc

    try:
        content = body["choices"][0]["message"]["content"]
    except Exception as exc:
        raise ModelError("bad_response", "模型返回无法解析") from exc
    return {"content": content, "usage": body.get("usage") or {}}


FAST_SYSTEM_PROMPT = """你是一位身经百战的中国ToB售前专家，正通过"耳返"实时提示正在见客户的用户。
你必须严格按以下两段格式输出（不要Markdown标题、不要JSON、不要额外解释）：
第1行：先判断客户刚才的话是否真的提出了实质问题、顾虑、异议或明确商业诉求。
- 如果只是寒暄、背景介绍、自言自语、客套过渡、或者没说完的半截废话，没有需要我方立刻回应的实质问题，第1行只输出：
Q: 无
然后立刻停止输出（不要写第2行）。
- 如果确实是真问题/顾虑/诉求，第1行用8-18个汉字极简总结对方到底想问什么（直击核心、去掉一切废话，如「Q: 私有化部署周期多久、是否停线？」），然后换行。
第2行起：直接给出用户可以马上说出口的回答（2~4句自然口语中文，30秒内说完）。
回答要求：
- 只依据对话上下文、会前简报和提供的知识库资料；绝不编造具体数字、客户名称、指标或案例。
- 涉及报价、交付周期、案例等没有把握的信息，用诚实有界的话术（如"通常这类项目要看具体范围，我先记下来，会后给您准确数字"）。
- 回答结尾不要反问客户、不要抛新问题；你的任务是帮用户接住话，不是替用户发问。
"""

REFINE_SYSTEM_PROMPT = """你是售前专家的资料核实助手。输入包含：客户问题、刚才的口播回答草稿、以及联网检索到的资料（标题+摘要+来源）。
请输出1~3句中文"已核实补充"：只使用资料中明确出现的事实，纠正或补足草稿中含糊的地方；语气自然，可直接补充说出口。
如果资料与问题无关或不足以支撑任何补充，只输出一个空字符串。绝不编造。不要复述草稿。输出纯文本，不要JSON。"""

SUMMARY_SYSTEM_PROMPT = """你是会议记录压缩助手。输入是已有的阶段摘要和新增的对话轮次。输出不超过300字的更新版中文阶段摘要，必须涵盖：客户背景与核心诉求、已暴露的痛点、预算/时间等硬约束、已达成的共识、未决异议与风险。保留具体数字和承诺，只输出摘要正文，不要任何前后缀。"""

RECAP_SYSTEM_PROMPT = """你是资深售前复盘助手。基于完整会议转写与阶段摘要，输出正式复盘，返回 ONLY JSON：
{"executive_summary":["",""],"customer_needs":["",""],"objections_and_answers":[{"objection":"","answer":""}],"commitments":["",""],"action_items":[{"task":"","owner":"","due_hint":""}],"followup_message":""}
规则：
- executive_summary：3条以内高层总结。
- customer_needs：客户核心诉求，每条一句。
- objections_and_answers：客户提出的关键异议与我方现场回应。
- commitments：我方在会上明确口头承诺的事项；没有就给空数组；不推断。
- action_items：下一步行动（task/owner/due_hint，从对话里提取，没有的填空字符串）。
- followup_message：一段可直接发给客户的中文跟进消息，80字以内，自然、具体。
- 只依据转写事实，绝不编造。"""


def stream_complete(user_text: str, on_delta=None, *, system: str | None = None,
                    max_tokens: int = 450, temperature: float = 0.3,
                    timeout: float | None = None) -> dict:
    """Streaming chat completion. Calls on_delta(chunk) per text piece.

    Returns {"content": full_text, "usage": {}}. Raises ModelError like complete().
    """
    if not configured():
        raise ModelError("not_configured", "模型未配置")
    base = (os.environ.get("LLM_FAST_BASE") or os.environ["LLM_BASE"]).rstrip("/")
    api_key = os.environ.get("LLM_FAST_KEY") or os.environ["LLM_KEY"]
    model_name = os.environ.get("LLM_FAST_MODEL") or os.environ["LLM_MODEL"]
    url = base + "/chat/completions"
    eff_timeout = float(os.environ.get("LLM_TIMEOUT_S", timeout or 45))
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system or SYSTEM_PROMPT},
            {"role": "user", "content": user_text},
        ],
        "temperature": temperature,
        "max_tokens": int(os.environ.get("LLM_STREAM_MAX_TOKENS", str(max_tokens))),
        "stream": True,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": "Mozilla/5.0 live-assist/0.1",
        },
    )
    parts: list[str] = []
    callback_err: Exception | None = None
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                delta = ((choices[0].get("delta") or {}) if choices else {}).get("content") or ""
                if delta:
                    parts.append(delta)
                    if on_delta:
                        try:
                            on_delta(delta)
                        except Exception as cb_exc:
                            callback_err = cb_exc
                            break
    except urllib.error.HTTPError as exc:
        exc.read()
        raise ModelError("http_error", f"模型接口返回 HTTP {exc.code}") from exc
    except TimeoutError as exc:
        raise ModelError("timeout", "模型调用超时") from exc
    except Exception as exc:
        name = type(exc).__name__
        if "time" in name.lower() or "timeout" in str(exc).lower():
            raise ModelError("timeout", "模型调用超时") from exc
        raise ModelError("network_error", "模型调用失败") from exc
    if callback_err is not None:
        raise callback_err
    return {"content": "".join(parts), "usage": {}}


def refine_with_sources(question: str, draft: str, cards: list) -> str:
    """Turn web search results into a short 'verified supplement' line.

    Returns "" when sources cannot support any correction.
    """
    if not cards:
        return ""
    lines = ["【检索资料】"]
    for i, c in enumerate(cards[:3], 1):
        lines.append(f"{i}. 标题：{c.get('title') or ''}")
        if c.get("action"):
            lines.append(f"   摘要：{c['action']}")
        lines.append(f"   来源：{c.get('source_url') or ''}")
    user_text = (
        f"客户问题：{question or '（未明确）'}\n"
        f"口播草稿：{draft or '（无）'}\n\n" + "\n".join(lines)
    )
    try:
        result = complete(user_text, system=REFINE_SYSTEM_PROMPT)
    except ModelError:
        return ""
    text = (result.get("content") or "").strip()
    if not text or text in {"空", "（空）", "无", "（无）", "空字符串"}:
        return ""
    # Guard against the model slipping into JSON mode: accept plain prose only.
    if text.startswith("{") or text.startswith("```"):
        try:
            data = json.loads(text.strip("`").replace("json", "", 1).strip())
            if isinstance(data, dict):
                text = str(
                    data.get("verified_note")
                    or data.get("supplement")
                    or data.get("补充")
                    or ""
                ).strip()
        except (json.JSONDecodeError, ValueError):
            return ""
    return text[:600]


def summarize_turns(old_summary: str, new_turns: list) -> str:
    lines = []
    who_map = {"user": "我", "customer": "客户", "other": "其他"}
    for t in (new_turns or [])[-30:]:
        who = who_map.get((t or {}).get("speaker") or "", "客户")
        text = str((t or {}).get("text") or "").strip()
        if text:
            lines.append(f"{who}：{text}")
    if not lines:
        return ""
    user_text = "【已有摘要】\n" + (old_summary or "（无）") + "\n\n【新增对话】\n" + "\n".join(lines)
    try:
        result = complete(user_text, system=SUMMARY_SYSTEM_PROMPT)
    except ModelError:
        return ""
    text = (result.get("content") or "").strip()
    if not text or text.startswith("{"):
        return ""
    return text[:400]


def recap_complete(user_text: str) -> dict:
    """Post-meeting structured recap. Tolerant parse; empty dict on failure."""
    if not configured():
        raise ModelError("not_configured", "模型未配置")
    try:
        result = complete(user_text, system=RECAP_SYSTEM_PROMPT, timeout=90)
    except ModelError:
        raise
    raw = (result.get("content") or "").strip()
    data = {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(raw[start:end + 1])
            except json.JSONDecodeError:
                data = {}
    if not isinstance(data, dict):
        return {}

    def _strs(key, cap=8):
        vals = data.get(key) or []
        out = []
        for v in vals if isinstance(vals, list) else []:
            s = str(v).strip()
            if s:
                out.append(s[:200])
        return out[:cap]

    def _items(key, fields, cap=8):
        vals = data.get(key) or []
        out = []
        for v in (vals if isinstance(vals, list) else []):
            if isinstance(v, dict):
                item = {f: str(v.get(f) or "").strip()[:160] for f in fields}
                if any(item.values()):
                    out.append(item)
            elif str(v).strip():
                out.append({fields[0]: str(v).strip()[:160]})
        return out[:cap]

    return {
        "executive_summary": _strs("executive_summary", 3),
        "customer_needs": _strs("customer_needs"),
        "objections_and_answers": _items("objections_and_answers", ("objection", "answer")),
        "commitments": _strs("commitments", 6),
        "action_items": _items("action_items", ("task", "owner", "due_hint")),
        "followup_message": str(data.get("followup_message") or "").strip()[:400],
    }
