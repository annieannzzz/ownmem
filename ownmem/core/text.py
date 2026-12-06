# -*- coding: utf-8 -*-
"""文本处理与相似度判重（移植自 MemLink 内核）。

设计原则：零依赖、纯本地、中英混排可用。
"""

from __future__ import annotations

import re

# 常见虚词/停用字：显著性判重时过滤，避免"然后/主要"这类连接词拉高相似度。
# 刻意排除否定字（不/没/别/勿/非/无）与高频方位/实词字（部/时/上/下/前/后），
# 否则"不要重启数据库"与"重启数据库"过滤后完全相同，会被误判成 100% 重复。
_STOP_CHARS = frozenset(
    "的了是在也和就都把吧吗呢啊个于与及或其等再您你他她它我们你们他们"
    "这那有很更越最要会能可以应该自己用户用来做制作通知得到作为对于关于从到向对加拉被让仍还却才只还有已经正在左右两侧十分非常之一二三四五"
    "开始结束主要首先然后最后例如比如此外同时这里那里一种一些一天一次一眼一遍"
)

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_ALNUM_RE = re.compile(r"[a-z0-9_]+")

# 非否定惯用词（含"不"字但不表达否定约束），极性检测前先剥离
_NON_NEG_PHRASES_RE = re.compile(
    r"不仅|不止|不错|不过|不管|不论|不光|不然|不料|不妨|不如|不禁|不断|不停|不同|不是吗"
)
# 明确的否定/禁止标记：一条有否定约束而另一条没有时，不应被判成「同一条记忆」
_NEGATION_RE = re.compile(
    r"(?:不要|不能|不可|不得|不许|不再|不用|不该|不应|不会|不行|禁止|切勿|严禁|别再|勿|避免|不要用|"
    r"不[\u4e00-\u9fff]|没[\u4e00-\u9fff]|未[\u4e00-\u9fff]|"
    r"\b(?:not|never|don't|doesn't|didn't|cannot|can't|won't|mustn't|shouldn't|avoid|forbid|prohibit)\b)",
    re.IGNORECASE,
)


def has_negation(text: str) -> bool:
    """文本是否包含明显的否定/禁止极性。用于防止正反两条结论被误判为重复。"""
    cleaned = _NON_NEG_PHRASES_RE.sub("", normalize(text))
    return bool(_NEGATION_RE.search(cleaned))


def polarity_factor(neg_a: bool, neg_b: bool) -> float:
    """正反极性冲突时对相似度打折，避免「禁止做 X」与「做 X」互相挡写。"""
    return 0.55 if neg_a != neg_b else 1.0


BOM = "\ufeff"


def strip_bom(text: str) -> str:
    """去掉 UTF-8 BOM。

    Windows 上 BOM 太常见了：PowerShell 管道、部分编码器都会加一个。
    而 str.strip() 不吃 U+FEFF（它不是空白字符），于是一行 JSON 会被
    json.loads 判为非法——hook 场景下整段 JSON 被当成 prompt 去检索，
    MCP 场景下整行被丢掉，服务端日志只留一句「忽略非 JSON 输入」。
    """
    s = (text or "").strip()
    if s.startswith(BOM):
        s = s[len(BOM):].strip()
    return s


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def tokenize(text: str) -> list[str]:
    """英文按单词、中文按连续片段内相邻双字切分（绝不跨标点/英文拼出假双字）。"""
    text = (text or "").lower()
    words = _WORD_RE.findall(text)
    cjk_tokens: list[str] = []
    for run in _CJK_RUN_RE.findall(text):
        if len(run) >= 2:
            cjk_tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
        else:
            cjk_tokens.append(run)
    return words + cjk_tokens


def bigrams(text: str) -> set[str]:
    """字符双字 gram 集合（英文/数字词整体作为一个 gram，保留单字母/数字如方案 A/B；中文仅在连续汉字段内切分）。"""
    t = normalize(text)
    grams = set(_ALNUM_RE.findall(t))
    runs = _CJK_RUN_RE.findall(t)
    has_bi = False
    for run in runs:
        if len(run) >= 2:
            has_bi = True
            grams.update(run[i:i + 2] for i in range(len(run) - 1))
    if not has_bi and not grams:
        grams.update(runs)
    return grams


def sig_tokens(text: str) -> set[str]:
    """显著性 token：英文/数字词原样保留，中文连续片段内双字去掉含停用字的。

    对"换措辞的同义重述"更鲁棒——连接词被滤掉后剩下的实体词更稳定。
    """
    t = normalize(text)
    out = set(_ALNUM_RE.findall(t))
    for run in _CJK_RUN_RE.findall(t):
        for i in range(len(run) - 1):
            tok = run[i:i + 2]
            if not any(ch in _STOP_CHARS for ch in tok):
                out.add(tok)
    return out


def overlap_ratio(a: set[str], b: set[str]) -> float:
    """重叠率 = |A∩B| / min(|A|,|B|)。短文本共享部分语义时也能检出。"""
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def dice_coef(a: set[str], b: set[str]) -> float:
    """Dice 系数 = 2|A∩B| / (|A|+|B|)。对长文本换措辞的重述更不敏感。"""
    if not a or not b:
        return 0.0
    return 2 * len(a & b) / (len(a) + len(b))


def similarity(content_a: str, content_b: str) -> float:
    """两条记忆的相似度：bigram 重叠率与显著性 Dice 取最大值，再叠加极性保护。

    - bigram 重叠率：捕捉措辞几乎一样的情况
    - 显著性 Dice：捕捉换措辞但实体一致的重述
    - 极性保护：一条含明显否定约束而另一条不含时打折，避免相反结论互挡
    """
    ratio = overlap_ratio(bigrams(content_a), bigrams(content_b))
    dice = dice_coef(sig_tokens(content_a), sig_tokens(content_b))
    raw = max(ratio, dice)
    return raw * polarity_factor(has_negation(content_a), has_negation(content_b))
