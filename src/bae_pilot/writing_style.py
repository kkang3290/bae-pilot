"""Local writing habits, learned only from verified manual messages.

The output vocabulary is closed: never send arbitrary n-grams, names, quotes or
past answers to a model as examples of how to speak.
"""

import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from bae_pilot.profile import is_conflict, is_upset, requested_support

MIN_SAMPLES = 8
MIN_SCENE = 4
WINDOW = 128
HALF_LIFE = 8
# Greeting particles and discourse markers, not arbitrary text prefixes.
_OPENING = re.compile(
    r"^(嗯{1,4}哼?|唔{1,3}|诶{1,3}|欸{1,3}|哎呀|哎|噢{1,3}|哦{1,3}|"
    r"好[的滴哒嘞咧啦呀啊噢哦哇嘛哟]{0,2}|行[吧呀啊嘞]?|可以呀?|收到|"
    r"[oO][kK]{1,4}|嘿嘿{1,4}|哈{2,7}|[hH]{3,7})(?=[ ，,。!！~～\n]|$)"
)
_PARTICLE = re.compile(r"([呀啦呢鸭哇啊吧哦喔哟嗷嘛诶欸哈咯哒哩捏耶呐喽噢嘞滴]{1,3})$")
_ENDING = re.compile(r"([～~！!。…]{1,3})$")
_PHRASING = re.compile(
    r"(?:^|[\s，。！？、,.!?])"
    r"(我觉着|我觉得|我感觉|我寻思|我琢磨|说真的|讲真|说实话|怎么说呢|这么说吧|"
    r"其实吧|那啥|要不咱们|要不咱|要不然|要不|没事儿|没关系|不着急|不急|"
    r"你慢慢讲|你慢慢说|慢慢来|我在听|我听着|好家伙|真的假的|笑不活了)"
)
_EMOJI = re.compile(
    r"[😊🙂🥹🥺😄😁😆😂🤣😅😌😋😉😘🥰😍🤗🫂🙌👍👌💕💗💖❤🧡💛💚💙💜🤍🌷🌸🌹🌞🌙✨🎉🥳🤭😎😜🐶🐱]\ufe0f?"
)
_SKIP = re.compile(
    r"https?://|www\.|@|验证码|密码|密钥|转发[：:]|[「」『』“”\"‘’]|[0-9０-９]{5}|^\s*>", re.I
)
_CONFLICT = re.compile("对不起|我错了|我不该|吵架|冷静|道歉|别生气|争吵|冷战|闹矛盾")
_CARE = re.compile(
    "我在听|我听着|慢慢说|慢慢讲|别急|抱抱|我陪你|别难过|别怕|别担心|没关系|辛苦了|不着急"
)
_DISTRESS = re.compile(
    "住院|去世|生病|受伤|失业|失恋|离世|出事|病危|分手|急诊|手术|确诊|被裁|"
    "想死|不想活|自杀|自残|好痛|害怕|好怕|担心|哭了|撑不住|好惨|糟透了|"
    "被骂|挨骂|被批|被拒|失利|失败|强颜欢笑|苦笑|不理我|吵架|被欺负|倒霉|气死|好气|"
    "(?:没|未|并不|不是|不)(?:能|有|被|成功)?(?:拿到|通过|录取|升职|加薪|考上|得奖|成功|上岸|开心)"
)
_PLAYFUL = re.compile(r"哈哈|嘿嘿|[hH]{3}|笑死|太好笑|笑疯|笑不活|好家伙|😂|🤣")
_SERIOUS = {"comfort", "conflict"}
_NO_MIMIC = re.compile(
    "正式|严肃|正经|认真[点些一的]|认真说|认真听|说真的|没开玩笑|不是开玩笑|不开玩笑|"
    "(?:别|不要|不想|不许|不用|禁止|避免|不喜欢).{0,8}"
    "(?:玩笑|搞笑|玩梗|接梗|贫嘴|贫|逗|调侃|笑|打趣|幽默|语气词|模仿)"
)


def explicit_override(text, style):
    return bool(_NO_MIMIC.search(text) or _NO_MIMIC.search(style))


def usable(text):
    return bool(text.strip() and len(text) <= 240 and not _SKIP.search(text))


def scene_for(text, *, outgoing=False):
    if is_conflict(text) or (outgoing and _CONFLICT.search(text)):
        return "conflict"
    if (
        _DISTRESS.search(text)
        or is_upset(text)
        or (_CARE.search(text) if outgoing else requested_support(text))
    ):
        return "comfort"
    if _PLAYFUL.search(text):
        return "playful"
    return "chat"


def _features(text):
    emojis = _EMOJI.findall(text)
    body = _EMOJI.sub("", text).rstrip()
    # A question mark depends on meaning. Never turn it into an automatic suffix.
    if not body.endswith(("?", "？")):
        mark = _ENDING.search(body)
        if mark:
            body = body[: mark.start()].rstrip()
            yield "ending", mark[1]
        elif body and not re.search(r"[,.，。:：、；;]$", body):
            yield "ending", ""
        if particle := _PARTICLE.search(body):
            yield "particles", particle[1]
    if opening := _OPENING.match(text):
        yield "openings", opening[1]
    for phrase in dict.fromkeys(_PHRASING.findall(text)):
        yield "phrasing", phrase
    if "\n" in text:
        yield "separator", "newline"
    elif "，" in text or "," in text:
        yield "separator", "comma"
    elif " " in text:
        yield "separator", "space"
    if emojis:
        yield "emojis", emojis[-1]


@dataclass(frozen=True)
class Sample:
    scene: str
    length: int
    markers: tuple[tuple[str, str], ...]
    fingerprint: bytes = field(repr=False)


def extract(text):
    """Keep only recognized features, even when reading an optional local export."""
    text = text.strip()
    if usable(text):
        return Sample(
            scene_for(text, outgoing=True),
            len(text),
            tuple(_features(text)),
            hashlib.sha256(text.encode()).digest(),
        )
    return None


def _summarize(samples):
    # Samples are newest first within each scene. A single striking expression
    # cannot dominate; require repetition as well as recency-weighted support.
    counts, weights = Counter(), Counter()
    lengths = []
    total = 0
    for i, sample in enumerate(samples):
        weight = 2 ** (-i / HALF_LIFE)
        total += weight
        lengths.append((sample.length, weight))
        for marker in sample.markers:
            counts[marker] += 1
            weights[marker] += weight
    summary = {"sample_size": len(samples)}
    cumulative = 0
    for size, weight in sorted(lengths):
        cumulative += weight
        if cumulative >= total / 2:
            summary["median_chars"] = size
            break
    for (name, value), weight in weights.most_common():
        if counts[name, value] < 3 or weight / total < 0.30:
            continue
        if name in ("ending", "separator"):
            if weight / total >= 0.5:
                summary.setdefault(name, value)
        elif len(summary.get(name, [])) < 3:
            summary.setdefault(name, []).append(value)
    return summary


def learn(rows, history=()):
    """Consume a bounded list in descending record order, retain aggregates only."""
    grouped = defaultdict(list)
    latest = None
    overlap = Counter()
    for row in rows[:WINDOW]:
        sample = extract(row["text"])
        if not sample:
            continue
        if latest is None:
            latest = row["record_id"]
        grouped[sample.scene].append(sample)
        overlap[sample.fingerprint] += 1
    # Repeated short replies within one source are meaningful. Subtract
    # overlapping copies only when combining the export and the local log.
    remaining = max(0, WINDOW - sum(map(len, grouped.values())))
    for sample in history:
        if remaining <= 0:
            break
        if overlap[sample.fingerprint]:
            overlap[sample.fingerprint] -= 1
            continue
        grouped[sample.scene].append(sample)
        remaining -= 1
    size = sum(map(len, grouped.values()))
    scenes = {
        scene: _summarize(group)
        for scene, group in grouped.items()
        if size >= MIN_SAMPLES and len(group) >= MIN_SCENE
    }
    return {
        "state": "ready" if scenes else "learning",
        "sample_size": size,
        "latest_source_id": latest,
        "scenes": scenes,
    }


def for_reply(learned, messages, profile, style):
    """Use only the matching scene. Explicit requests and operator style win."""
    text = "\n".join(messages)
    if explicit_override(text, style):
        return None
    scene = scene_for(text)
    summary = learned.get("scenes", {}).get(scene)
    if not summary:
        return None
    result = {"scene": scene, **summary}
    prefs = {p["dimension"] for p in profile["preferences"] if p["subject"] == "peer"}
    if scene in _SERIOUS:
        result.pop("emojis", None)
        if re.search("[！!~～]", result.get("ending", "")):
            result.pop("ending")
        for key in ("openings", "phrasing", "particles"):
            if key in result:
                filtered = [v for v in result[key] if not _PLAYFUL.search(v) and "哈" not in v]
                if filtered:
                    result[key] = filtered
                else:
                    result.pop(key)
    if "emoji" in prefs or re.search("表情|emoji", text + style, re.I):
        result.pop("emojis", None)
    if "length" in prefs or re.search("短一点|详细|长一点|展开说", text):
        result.pop("median_chars", None)
    if "tone" in prefs or re.search("语气|标点|不要换行", text + style):
        for key in ("particles", "openings", "phrasing", "ending", "separator"):
            result.pop(key, None)
    return result
