"""Learn how the owner responds to a situation, without retaining example dialogue."""

import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import chain, groupby

from bae_pilot import writing_style
from bae_pilot.profile import requested_support

EVENT_WINDOW = 512
PER_SCENE = 32
MAX_SECONDS = 30 * 60
MAX_BUBBLES = 5

_CHOICE = re.compile(
    r"怎么选|选哪|选什么|二选一|哪个好|哪个更|纠结|[选买去要].{1,16}还是|还是.{1,16}[？?]"
)
_ADVICE = re.compile("怎么办|咋办|怎么做|怎么处理|怎么解决|出个主意|有什么办法|怎么回")
_NEWS = re.compile(
    "好消息|成功了|上岸了|拿到.{0,6}了|被录取|通过了|升职|加薪|考上了|得奖|好开心|太开心"
)
_BANTER = re.compile("爱卿|朕|本宫|孤王|寡人|陛下|启禀|臣妾|大王饶命|本大王|本公主|本少爷")
# Without a laugh, require both a bare, low-stakes anecdote and evidence
# learned specifically from exchanges without laughter. Never match a clause
# inside a longer turn that might explain why the mishap actually matters.
_MISHAP = re.compile(
    r"(?:我|今天|今早|刚才|刚刚|又|不小心){0,4}"
    r"(?:坐过站|赖床|睡过头|(?:把)?(?:衣服|袜子|鞋子?)穿反|(?:把)?(?:面包|吐司|饼干)烤糊)"
    r"[了啦啊呀诶哦。！!～~]{0,4}"
)
_NO_PATTERN = re.compile(
    "(?:别|(?<!要)不要|不用|不必|不需要|不想).{0,6}(?:回|问|分析|讲道理|给方案|出主意|安慰|建议)|"
    "(?:只|就)想(?:吐槽|说说)|直接回答|先听着|记得吗|还记得"
)
_NEGATED = re.compile(
    r"(?:别|(?<!要)不(?!如)|没|无需|禁止|避免)(?:用|要|需要|必|再|急着|建议|去|让|你|我|想|先|比较){0,5}$"
)

# A laugh is a possible cue from the peer, never sufficient evidence of a joke by self.
_HUMOR = {
    "一本正经地重新定义": re.compile(
        r"(?:哪(?:里)?是|不叫|不是).{1,36}?(?:这叫|这是|那叫|那是|分明是|明明是|而是|叫做)", re.S
    ),
    "拿自己打趣": re.compile(
        r"换(?:成|作)我.{0,8}(?:估计|怕是|大概|只会|还得|早就|能)|"
        r"我(?:这种|这个|这位).{0,8}(?:选手|菜鸟|废柴|学渣|笨蛋)|我先自罚|我连.{1,12}都(?:能|不会)"
    ),
    "夸张到荒诞": re.compile(r"全(?:世界|宇宙)|银河系|下辈子|一万年|八辈子|绕地球|载入史册|吉尼斯"),
    "顺着设定接梗": re.compile(
        r"臣(?:遵旨|附议|领旨)|准奏|小的这就|陛下|启禀|报告.{0,6}(?:大人|长官)|收到.{0,5}指令|申请加入"
    ),
}
_MOVES = {
    "回应感受": re.compile(
        r"抱抱|辛苦了|心疼|我懂|我理解|听起来|换我也|换成我也|确实.{0,5}(?:难|累|气|委屈|烦)|肯定很"
    ),
    "邀请倾诉": re.compile(r"慢慢[讲说]|我在听|我听着|想说就说|愿意说|想跟我说|想讲讲|想聊聊"),
    "确认需要": re.compile(r"想让我|想我听|要我陪|想听建议|需要我|要我帮"),
    "问清取舍": re.compile(
        r"更(?:看重|在意|想要|想|重视|喜欢|倾向)|最(?:重要|想要|在意|看重)|优先考虑|最不能接受|底线是"
    ),
    "澄清情况": re.compile(
        r"怎么了|发生了什么|怎么回事|具体是|卡在|哪一步|什么情况|怎么回事儿|原因是什么"
    ),
    "权衡利弊": re.compile(
        r"利弊|优缺点|好处.{0,12}坏处|一边.{0,18}一边|对比|比较一下|算一算|算一下|划算|代价|成本"
    ),
    "小步试验": re.compile(
        r"(?:试试|试一[下天周次]|试个|先试|先做一|试着|试两天|跑一遍|先从.{1,8}开始)"
    ),
    "提出选项": re.compile(r"要不|不如|或者可以|可以考虑|我建议|我的建议|你可以先"),
    "一起庆祝": re.compile(r"恭喜|太棒|太厉害|真棒|为你高兴|好耶|庆祝|你做到了"),
    "先缓一缓": re.compile(r"缓一缓|先冷静|先停一下|缓缓|给你空间|等你想说"),
}
_ALLOWED = {
    "playful": (),
    "banter": (),
    "mishap": (),
    "good_news": ("一起庆祝", "回应感受", "邀请倾诉"),
    "choice": ("问清取舍", "澄清情况", "权衡利弊", "小步试验", "提出选项"),
    "advice": ("回应感受", "问清取舍", "澄清情况", "权衡利弊", "小步试验", "提出选项"),
    "comfort": ("回应感受", "邀请倾诉", "确认需要", "先缓一缓"),
    "conflict": ("回应感受", "确认需要", "邀请倾诉", "先缓一缓"),
    "chat": ("澄清情况", "邀请倾诉", "回应感受"),
}


def situation(text):
    """Classify the input independently of the answer. Distress wins over laughter."""
    scene = writing_style.scene_for(text)
    if scene == "conflict":
        return scene
    mode = requested_support(text)
    if scene == "comfort" and mode != "advice":
        return scene
    if _CHOICE.search(text):
        return "choice"
    if mode == "advice" or _ADVICE.search(text):
        return "advice"
    if _NEWS.search(text):
        return "good_news"
    if _BANTER.search(text):
        return "banter"
    if _MISHAP.fullmatch(text.strip()):
        return "mishap"
    return scene


@dataclass(frozen=True)
class Example:
    fingerprint: bytes = field(repr=False)
    scene: str
    moves: tuple[str, ...]
    humor: str | None


def _first_move(name, reply):
    for match in _MOVES[name].finditer(reply):
        before = reply[: match.start()].rstrip()
        if _NEGATED.search(before):
            continue
        if name == "问清取舍" and (
            before.endswith("我") or not re.search("你|哪|什么|[？?]", reply)
        ):
            continue
        return match.start()
    return None


def _example(peer, reply):
    scene = situation(peer)
    humor = None
    if scene in ("playful", "banter", "mishap") and not writing_style.explicit_override(peer, ""):
        humor = next((label for label, rule in _HUMOR.items() if rule.search(reply)), None)
    positions = sorted(
        (pos, name) for name in _ALLOWED[scene] if (pos := _first_move(name, reply)) is not None
    )
    moves = tuple(name for _, name in positions[:3])
    digest = hashlib.sha256((peer + "\0" + reply).encode()).digest()
    return Example(digest, scene, moves, humor)


def exchanges(rows):
    """Chronological (speaker, text, epoch seconds). Never bridge a disallowed event."""
    examples = []
    previous = None
    for speaker, group in groupby(rows, key=lambda row: row[0]):
        bubbles = list(group)
        if speaker == "self" and previous:
            combined = previous + bubbles
            times = [row[2] for row in combined]
            if (
                max(len(previous), len(bubbles)) <= MAX_BUBBLES
                and times == sorted(times)
                and times[-1] - times[0] <= MAX_SECONDS
                and all(writing_style.usable(row[1]) for row in combined)
            ):
                peer, reply = (
                    "\n".join(row[1].strip() for row in part) for part in (previous, bubbles)
                )
                examples.append(_example(peer, reply))
        previous = bubbles if speaker == "peer" else None
    return tuple(_recent(reversed(examples)))


def _recent(examples):
    """Protect rarer situations from being displaced by everyday chatter."""
    seen = set()
    counts = Counter()
    for sample in examples:
        if sample.fingerprint in seen or counts[sample.scene] >= PER_SCENE:
            continue
        seen.add(sample.fingerprint)
        counts[sample.scene] += 1
        yield sample


def _summarize(samples):
    summary = {"sample_size": len(samples)}
    if len(samples) < writing_style.MIN_SCENE:
        return summary
    counts, weights = Counter(), Counter()
    total = 0
    for i, sample in enumerate(samples):
        weight = 2 ** (-i / writing_style.HALF_LIFE)
        total += weight  # Also count turns that contain no recognized move or joke.
        # Count complete ordered prefixes. A popular second step alone cannot
        # manufacture a two-step sequence the owner has never used.
        markers = [sample.moves[:n] for n in range(1, len(sample.moves) + 1)]
        if sample.humor:
            markers.append(sample.humor)
        for marker in markers:
            counts[marker] += 1
            weights[marker] += weight
    for marker, weight in weights.most_common():
        if counts[marker] < 3 or weight / total < 0.55:
            continue
        if isinstance(marker, str):
            summary.update(humor=marker, humor_matches=counts[marker])
        elif len(marker) > len(summary.get("moves", [])):
            summary.update(moves=list(marker), move_matches=counts[marker])
    return summary


def learn(live, history=()):
    """Live observations are newer. Identical exchanges count only once across sources."""
    scenes = defaultdict(list)
    for sample in _recent(chain(live, history)):
        scenes[sample.scene].append(sample)
    return {
        "sample_size": sum(map(len, scenes.values())),
        "scenes": {name: _summarize(items) for name, items in scenes.items()},
    }


def for_reply(learned, messages, profile, style):
    """Give a small optional hint, never examples, quotes or a personality assessment."""
    text = "\n".join(messages)
    if (
        writing_style.explicit_override(text, style)
        or _NO_PATTERN.search(text)
        or _NO_PATTERN.search(style)
        or requested_support(text) in ("listen", "space")
    ):
        return None
    scene = situation(text)
    prefs = {p["dimension"] for p in profile["preferences"] if p["subject"] == "peer"}
    if prefs & {"boundary", "tone", scene}:
        return None
    stats = learned.get("response_patterns", {}).get("scenes", {}).get(scene, {})
    hints = {k: stats[k] for k in ("moves", "humor") if k in stats}
    return {"scene": scene, **hints} if hints else None
