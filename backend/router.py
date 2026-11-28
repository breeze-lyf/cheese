"""Lightweight turn router: decide whether a new utterance reaches the model.

Three outcomes:
- IGNORE: pure back-channel fillers ("嗯嗯好的") — record only, no model call.
- ARCHIVE_ONLY: our own speech or small talk — updates context/graph, never
  replaces the answer card the user may be reading mid-meeting.
- ANSWER_AND_UPDATE: a customer question/objection/need — new answer card.
"""
from __future__ import annotations

import re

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

# 强疑问信号：出现即大概率是真问题。裸「哪/几/呢」太宽（"哪条线快到点了"
# 是陈述里的引用、"几乎""我呢"都是假阳性），不放进来。
_STRONG_Q = (
    "什么", "怎么", "怎么样", "多少", "哪些", "为什么", "能不能", "可不可以",
    "多久", "什么时候", "哪个", "哪家", "哪种", "哪位", "谁", "如何", "有没有",
    "想了解", "想问", "想咨询", "感兴趣", "请教", "介绍一下", "吗",
)
_NEED_WORDS = (
    # 只保留强商业意图词；「方案/功能/数据/部署」这类陈述里高频的词不放，
    # 否则客户的普通陈述句也会被误判成诉求。
    "报价", "价格", "多少钱", "费用", "成本", "预算", "案例", "周期", "交付", "对接",
    "资质", "对比", "区别", "担心", "顾虑", "数据安全", "私有化", "本地化",
    "接口", "集成", "培训", "售后", "合同", "运维", "落地", "上线",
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
    """真提问：剥掉句尾反问标签后，仍以问号收尾或含强疑问词。"""
    core = (t or "").strip()
    for _ in range(4):
        # 注意：rstrip 不含 ？/?——句末问号是判断真提问的关键，不能剥掉。
        stripped = _TAG_TAIL_RE.sub("", core).rstrip("。.!！~～、，, \u3000嗯呃哦啊哈嘿")
        if stripped == core:
            break
        core = stripped
    if not core:
        return False  # 整句只是「对吧？」之类的反问标签
    if core.endswith("？") or core.endswith("?"):
        return True
    return any(w in core for w in _STRONG_Q)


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
    # 陈述/讲解（哪怕很长、哪怕带反问语气）不调起答案卡，
    # 只归档——慢通道照常拿它更新图谱。宁缺毋滥。
    if _is_real_question(t):
        return ANSWER_AND_UPDATE
    if any(w in t for w in _NEED_WORDS):
        return ANSWER_AND_UPDATE
    return ARCHIVE_ONLY
