"""Lightweight turn router: decide whether a new utterance reaches the model.

Three outcomes:
- IGNORE: pure back-channel fillers ("嗯嗯好的") — record only, no model call.
- ARCHIVE_ONLY: our own speech or small talk — updates context/graph, never
  replaces the answer card the user may be reading mid-meeting.
- ANSWER_AND_UPDATE: a customer question/objection/need — new answer card.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request

_FILLERS = {
    "嗯", "嗯嗯", "嗯嗯嗯", "哦", "哦哦", "噢", "好", "好的", "好啊", "好嘞", "好滴", "好的好的",
    "行", "行的", "行吧", "对", "对的", "对对", "对对对", "是", "是的", "是的是的", "没错",
    "明白", "明白了", "了解", "收到", "ok", "okay", "嗯好", "嗯好的", "嗯嗯好", "嗯嗯好的",
    "好的呢", "好的呀", "好的吧", "好滴好滴", "哈哈", "呵呵", "谢谢", "谢谢啦", "辛苦", "辛苦了",
    "没问题", "ok的", "嗯呢", "啊这", "就这样", "可以的", "可以", "嗯嗯好滴",
}
# A string whose every CJK/latin char is a courtesy particle counts as a filler,
# so variants like "嗯嗯好的吧" never reach the model.
_PARTICLE_CHARS = set("嗯哦噢呃啊哈嘿诶唉哎呦哇的了呢吧啦呀嘛好行对是没问题的这样那然后就收到明白解辛苦谢不啦么ok啊那么现在我觉得")
_LATIN_OK = set("okaeihmms")
_IGNORE_RE = re.compile(r"^[\s，,。.!！~～?？]*$")


def _is_pure_filler(t: str) -> bool:
    core = t.strip()
    if not core or _IGNORE_RE.match(core):
        return True
    # Drop stray isolated single-letter ASR glitches like "N。Q。" or "M T。"
    if re.fullmatch(r"[\sA-Za-z.,，。！？!?…·、;；:：]+", core):
        tokens = re.findall(r"[A-Za-z]+", core)
        if not tokens or all(len(w) == 1 for w in tokens):
            return True
    cjk_or_latin = re.sub(r"[\s，,。.!！~～?？]", "", core)
    if not cjk_or_latin:
        return True
    if len(cjk_or_latin) >= 2 and len(set(cjk_or_latin)) == 1 and not cjk_or_latin.isdigit():
        return True
    ok = True
    for ch in cjk_or_latin:
        if "\u4e00" <= ch <= "\u9fff":
            if ch not in _PARTICLE_CHARS:
                ok = False
                break
        elif ch.isascii() and ch.isalpha():
            if ch.lower() not in _LATIN_OK:
                ok = False
                break
        else:
            ok = False
            break
    return ok


_IGNORE = "IGNORE"

# 强疑问信号：出现即大概率是真问题。裸「哪/几/呢/谁/什么」在普通陈述中假阳性高，
# 对「什么/怎么/多少/哪些/为什么/谁」配合非提问豁免正则过滤自言自语和过渡语。
_STRONG_Q = (
    "什么", "怎么", "怎么样", "多少", "哪些", "为什么", "能不能", "可不可以",
    "多久", "什么时候", "哪个", "哪家", "哪种", "哪位", "如何", "有没有",
    "想了解", "想问", "想咨询", "请教", "介绍一下", "吗", "能否", "是否",
)
# 纯陈述/过渡里高频出现、绝不是提问的口头禅，剥离后再判断。
_NARRATIVE_NOISE_RE = re.compile(
    r"(怎么说呢|不管怎么样|无论怎么样|无论如何|不知道为什么|也不知道为什么|"
    r"没什么|没有什么|算什么|凭什么|说什么|干什么呢|回头问一下|问问他们|"
    r"大概有多少|差不多多少|反正就是|你看啊|怎么讲呢|怎么讲)"
)
# 强商业异议/询价词：单独出现即可触发（哪怕陈述语气）。
_DIRECT_OBJECTION_WORDS = (
    "报价", "多少钱", "太贵", "预算不够", "预算有限", "担心", "顾虑", "质疑", "不太信", "不放心",
)
# 商业话题词：仅当伴随诉求/询问动作词时才触发，避免「我们去年上线了ERP」「我们有运维团队」这类背景陈述误触发！
_TOPIC_WORDS = (
    "价格", "费用", "成本", "预算", "案例", "周期", "交付", "对接",
    "资质", "对比", "区别", "数据安全", "私有化", "本地化",
    "接口", "集成", "培训", "售后", "合同", "运维", "落地", "上线",
)
_INTENT_CUES = (
    "需要", "想要", "希望", "要求", "支持", "兼容", "能做", "可以", "行吗", "行不行",
    "好不好", "贵不贵", "快不快", "稳不稳", "安不安全", "难不难", "复不复杂",
    "看下", "看看", "说说", "讲讲", "聊聊", "给个", "发个", "提供",
)
_SMALL_TALK_REMOVED = None  # (retired: small-talk handled by filler + archive rules)

# 句尾反问标签（对吧/好吧/是不是…）不是提问，剥离后再判断。
_TAG_TAIL_RE = re.compile(
    r"(对吧|好吧|行吧|是吧|对不对|好不好|行不行|是不是|明白吧|知道吧|懂吧|你看|你说是吧)"
    r"[？?!！。.\s、，,~～]*$"
)

IGNORE = "IGNORE"
ARCHIVE_ONLY = "ARCHIVE_ONLY"
ANSWER_AND_UPDATE = "ANSWER_AND_UPDATE"


def _is_real_question(t: str) -> bool:
    """真提问：剥掉句尾反问标签与口头禅后，仍以问号收尾或含强疑问词。"""
    core = (t or "").strip()
    for _ in range(4):
        # 注意：rstrip 不含 ？/?——句末问号是判断真提问的关键，不能剥掉。
        stripped = _TAG_TAIL_RE.sub("", core).rstrip("。.!！~～、，, \u3000嗯呃哦啊哈嘿")
        if stripped == core:
            break
        core = stripped
    if not core:
        return False  # 整句只是「对吧？」之类的反问标签
    cleaned = _NARRATIVE_NOISE_RE.sub("", core).strip("，,。.!！~～、 \u3000")
    if not cleaned:
        return False
    if cleaned.endswith("？") or cleaned.endswith("?"):
        # 极短纯语气问号（如「嗯？」「啊？」「是吗？」< 4字）不算业务真问题
        plain = re.sub(r"[\s，,。.!！?？~～、]", "", cleaned)
        if len(plain) < 4:
            return False
        return True
    return any(w in cleaned for w in _STRONG_Q)


_LAYA_QUESTIONS = {
    "intent": {
        "type": "choice",
        "instructions": "判断客户这句话属于哪一类？",
        "criteria": {
            "question": "客户在提问、咨询报价/周期/案例/对接、表达担心或要求确认细节",
            "statement": "客户只是在介绍自家背景、寒暄、过渡或发表普通陈述看法，没有提问",
        },
    }
}


def _system1_classify(text: str) -> str | None:
    """Call local Laya (or Jev-compatible) /v1/systemone for ~90ms semantic routing.

    Returns ANSWER_AND_UPDATE / ARCHIVE_ONLY on success, or None to fall back to rules.
    """
    url = (os.environ.get("DECISION_API_URL") or "").strip()
    if not url:
        return None
    threshold = float(os.environ.get("DECISION_Q_THRESHOLD", "0.52"))
    timeout_s = float(os.environ.get("DECISION_TIMEOUT_S", "0.8"))
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    api_key = (os.environ.get("DECISION_API_KEY") or "").strip()
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    payload = json.dumps({
        "model": os.environ.get("DECISION_MODEL", "multilingual"),
        "state": {"utterance": text[:400]},
        "questions": _LAYA_QUESTIONS,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        ans = ((data.get("answers") or {}).get("intent") or {})
        probs = ans.get("probabilities") or {}
        pq = float(probs.get("question", 0.0))
        if pq >= threshold:
            return ANSWER_AND_UPDATE
        if ans.get("choice") == "statement":
            return ARCHIVE_ONLY
    except Exception:
        return None
    return None


def classify(speaker: str, text: str, *, force: bool = False) -> str:
    if force:
        return ANSWER_AND_UPDATE
    t = (text or "").strip()
    if not t:
        return IGNORE
    if _is_pure_filler(t) or t in _FILLERS or t.lower() in _FILLERS:
        return IGNORE
    if speaker == "user":
        return ARCHIVE_ONLY
    # 极短片段（< 4 个有效字符且无直接询价词）大概率是截断或寒暄，不盲目出卡
    plain = re.sub(r"[\s，,。.!！?？~～、]", "", t)
    if len(plain) < 4 and not any(w in t for w in _DIRECT_OBJECTION_WORDS):
        return ARCHIVE_ONLY
    # 强异议/直接询价词无条件放行（避免遗漏委婉担心/报价诉求）
    if any(w in t for w in _DIRECT_OBJECTION_WORDS):
        return ANSWER_AND_UPDATE
    # 优先走本地 Laya / Jev System 1 语义决策（~90ms），彻底干掉陈述句假阳性
    s1 = _system1_classify(t)
    if s1 is not None:
        return s1
    # 降级规则兜底
    if _is_real_question(t):
        return ANSWER_AND_UPDATE
    if any(w in t for w in _TOPIC_WORDS) and any(c in t for c in _INTENT_CUES):
        return ANSWER_AND_UPDATE
    return ARCHIVE_ONLY
