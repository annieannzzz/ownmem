"""Stable memory categories shared by storage, clients and the audit console."""

import re

LABELS = {
    "profile": "个人资料",
    "preference": "偏好",
    "rule": "规则",
    "decision": "决策",
    "progress": "进度与交接",
    "workflow": "工作方法",
    "reference": "参考资料",
    "uncategorized": "未分类",
}

_SIGNALS = {
    "profile": r"用户(?:档案|画像|基本信息)|个人资料|身份事实|(?:本名|出生于|就读于)|\b(?:user profile|born in|lives in|occupation)\b",
    "preference": r"(?:用户|个人|交付|格式|写作|排版|视觉)偏好|喜欢.{0,18}(?:风格|格式|语气|回复)|更喜欢|习惯用|倾向于|审美偏好|\b(?:user prefers|user likes|prefers|preference)\b",
    "rule": r"红线|铁律|硬约束|(?:必须|一律|永远)遵守|(?:用户|个人|团队|项目)规则|强制规范|长期规则|行为准则|(?:发布|部署|合并|交付)前.{0,10}(?:必须|一律)|\b(?:hard rule|must always|never allow|mandatory policy)\b",
    "decision": r"拍板|定案|定稿|最终决定|方向定为|明确选择|选型结论|决定(?:用|采用|改|切换|先|后)|\b(?:decided to|chosen design|we chose|final decision|selected architecture)\b",
    "progress": r"已(?:完成|落地|上线|部署|接入|提交|安装|修复|交付|发出)|尚未(?:完成|部署|上线|提交)|待办|待(?:上线|部署|验收|复查)|项目进度|会话交接|当前进展|\b(?:deployed|shipped|implemented|merged|completed|still pending|next steps?|hand(?:off|over))\b",
    "workflow": r"操作步骤|工作流|工作方法|方法论|可复用|实操方法|怎么排查|根因.{0,16}(?:修法|排查|解决)|排障流程|踩坑|教训|排查清单|\b(?:workflow|runbook|how to|workaround|step.by.step|debugging checklist)\b",
    "reference": r"官方(?:文档|通知|细则|规则|定价)|参考(?:资料|文章|链接|文档)|调研(?:记录|资料|报告)|路线对比|能力清单|规格表|来源汇总|\b(?:reference material|official documentation|pricing table|reference links|specification)\b",
}
_PATTERNS = {key: re.compile(signal, re.IGNORECASE) for key, signal in _SIGNALS.items()}
_HEADING = re.compile(r"^\s*(?:【([^】]{2,140})】|#{1,6}\s+([^\n]{2,140}))")


def infer(content: str, *, kind: str = "conclusion", importance: str = "normal") -> str:
    """Classify a single memory locally, leaving ambiguous prose for review."""
    if not isinstance(content, str) or not content.strip():
        return "uncategorized"
    if importance == "always":
        return "rule"
    text = content.strip()
    heading = _HEADING.match(text)
    lead = (heading[1] or heading[2]) if heading else text.splitlines()[0][:150]
    found = {key for key, pattern in _PATTERNS.items() if pattern.search(lead)}
    for key in ("profile", "preference", "rule"):
        if key in found:
            return key
    for key in ("decision", "progress", "workflow", "reference"):
        if key in found:
            return key
    if kind == "pitfall":
        return "workflow"
    # Brief labeled entries often put their main fact just below the heading.
    if heading:
        found = {key for key, pattern in _PATTERNS.items() if pattern.search(text[heading.end():heading.end() + 240])}
        if len(found) == 1:
            return found.pop()
    return "uncategorized"


def validate(value: str) -> str:
    if isinstance(value, str) and value in LABELS:
        return value
    raise ValueError("未知记忆分类。可选：" + ", ".join(LABELS))


def parse_scope(raw: str) -> tuple[str, ...]:
    if not isinstance(raw, str):
        raise ValueError("分类范围须使用逗号分隔的分类名称。")
    return tuple(dict.fromkeys(validate(value.strip()) for value in raw.split(",") if value.strip()))
