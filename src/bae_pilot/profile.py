"""Per-turn projection of communication preferences. No independent profile state."""

import re

from bae_pilot.agents.schemas import normalize_topic

TOPICS = {
    "安慰方式": "comfort",
    "分歧处理": "conflict",
    "回复长短": "length",
    "表达语气": "tone",
    "表情习惯": "emoji",
    "称呼": "address",
}
BOUNDARY = "沟通边界/"


def dimension(topic):
    if topic.startswith(BOUNDARY) and topic[len(BOUNDARY) :].strip():
        return "boundary"
    return TOPICS.get(topic)


def temporary(text):
    # Check the full source, even when the quoted substring omits the qualifier.
    return bool(
        re.search(
            r"今天(?!开始|起)|今晚|这次|这一次|这回|这会儿|这两天|这一回|此刻|暂时|现在(?:只想|不想|先|需要)|仅限本次|先别说了",
            text,
        )
    )


_NEGATION_PREFIX = re.compile(
    r"(?:不|别|勿|禁止|拒绝|避免|讨厌)(?:想|希望|要|喜欢|需要|用|再|让|你|我|急着|直接|继续|被){0,6}$"
)


def clipped_negation(text, quote):
    # A literal substring such as “给我建议” can mean the opposite once the
    # speaker's “不希望你” is dropped. Check each occurrence locally so a
    # contrast like “以前不喜欢用表情，现在喜欢用表情” still finds the positive clause.
    found = False
    start = 0
    while (idx := text.find(quote, start)) != -1:
        found = True
        if not _NEGATION_PREFIX.search(text[:idx].rstrip()):
            return False
        start = idx + 1
    return found


_REQUEST = re.compile(
    r"(?P<listen>(?:先|只|就)?听我(?:说|讲|吐槽)"
    r"|(?:别|不要|不用|不想听|不想|不需要|不希望)(?:让)?(?:你)?(?:急着|直接|再)?"
    r"(?:(?:给我?|提)?(?:一些|点|任何)?建议|帮我(?:分析|想办法)|(?:给我)?讲(?:大)?道理))"
    r"|(?P<space>让我(?:自己)?(?:静静|冷静|缓一缓)|给我(?:点|一点)?空间)"
    r"|(?P<advice>(?:直接|请|帮我)?给我(?:点|些|一点|一些)?建议|帮我(?:想办法|分析)|我想听(?:听)?(?:你|你的)?建议)"
)


def requested_support(text):
    latest = None
    for match in _REQUEST.finditer(text):
        latest = match.lastgroup
    return latest


def _mentions(row, blocked):
    evidence = [row["topic"], row["quote"], row.get("content", "")]
    evidence.extend(step["quote"] for step in row.get("earlier", []))
    normalized = normalize_topic("\n".join(evidence))
    return any(term in normalized for term in blocked)


def is_conflict(text):
    return re.search(
        r"(?:我们|咱俩|咱们|我俩|和你|跟你|你跟我|你和我|对你|你对我)"
        r"[^，。！？\n]{0,8}(?:吵架|吵了|争吵|生气|误会|矛盾|冷战|分歧|闹别扭|争执)"
        r"|我生你的气|你生我的气",
        text,
    )


def is_upset(text):
    return re.search(
        r"难过|难受|不开心|烦|委屈|压力|低落|沮丧|失落|想哭|心情不好|崩溃|好累|伤心|安慰|焦虑|失望",
        text,
    )


def for_turn(profile, messages, memories):
    """Select the peer's stated preferences, separately from descriptive habits."""
    text = "\n".join(messages)
    override = requested_support(text)
    conflict = is_conflict(text)
    upset = is_upset(text)
    available = profile["preferences"]
    current = normalize_topic(text)
    blocked = {
        p["topic"][len(BOUNDARY) :]
        for p in available
        if p["dimension"] == "boundary" and p["topic"][len(BOUNDARY) :] not in current
    }
    has_conflict = conflict and any(
        p["subject"] == "peer" and p["dimension"] == "conflict" for p in available
    )
    # Explicit recall questions still need the original evidence and earlier
    # stages. Do not repeat a preference as an instruction as well.
    recalling = re.search(r"记得|曾经|以前|原来|变化|当时|最早", text) and not override
    retained = []
    evidence_ids = set()
    for m in memories:
        if blocked and _mentions(m, blocked):
            continue
        kind = dimension(m["topic"]) if m["category"] == "preference" else None
        if not kind:
            retained.append(m)
        elif recalling and (
            m.get("earlier")
            or m.get("semantic_match")
            or m["topic"] in current
            or (kind == "boundary" and m["topic"][len(BOUNDARY) :] in current)
        ):
            retained.append(m)
            evidence_ids.add(m["memory_id"])

    def applies(p):
        if p["subject"] != "peer" or p["memory_id"] in evidence_ids:
            return False
        if blocked and _mentions(p, blocked):
            return False
        kind = p["dimension"]
        if kind == "boundary":
            return True
        if kind == "comfort":
            return not override and not has_conflict and upset
        if kind == "conflict":
            return not override and conflict
        if kind == "length":
            return not re.search(r"简短|短一点|简洁|详细|长一点|展开说", text)
        if kind == "emoji":
            return not re.search("表情|emoji", text, re.I)
        if kind == "address":
            return not re.search("叫我|喊我|称呼我", text)
        if kind == "tone":
            return not re.search("语气|温柔点|直接点", text)
        return True

    priority = {"boundary": 0, "address": 1, "conflict": 2, "comfort": 2}
    selected = sorted(
        (p for p in available if applies(p)), key=lambda p: priority.get(p["dimension"], 3)
    )
    return {"preferences": selected, "observations": profile["observations"]}, retained
