"""Deterministic offline development provider, not an emotional-intelligence benchmark."""

import re

from bae_pilot.agents.schemas import (
    Evidence,
    MemoryItem,
    MemoryUpdate,
    PlanningResult,
    RelationshipChange,
    ReviewResult,
    StrategyResult,
    TalkResult,
    UnderstandingResult,
    explicit_date,
)
from bae_pilot.models.context import asks_for_recap
from bae_pilot.profile import requested_support, temporary


def _communication_topic(text):
    if temporary(text):
        return None
    if requested_support(text):
        if re.match(r"(?:以后)?我(?:难过|心情不好|不开心)(?:的时候|时)", text):
            return "安慰方式"
        if re.match(r"(?:以后)?(?:我们)?(?:吵架|有分歧|闹矛盾)(?:的时候|时)", text):
            return "分歧处理"
    if match := re.fullmatch(
        r"(?:以后)?(?:别|不要)主动提(?:起)?(?:我的)?([^，。！？]{1,20})", text
    ):
        return "沟通边界/" + match[1]
    if re.fullmatch(r"(?:以后)?我(?:更)?喜欢(?:简短|详细)的回复", text):
        return "回复长短"
    if re.fullmatch(r"(?:以后)?我(?:不)?喜欢(?:你)?(?:用|发)表情(?:包)?", text):
        return "表情习惯"
    if re.fullmatch(r"(?:以后)?我喜欢(?:温柔|直接)的语气", text):
        return "表达语气"
    if re.fullmatch(r"以后(?:别|不要)?叫我[^，。！？]{1,12}", text):
        return "称呼"
    return None


def _demo_changes(context):
    """Small, explicit Chinese fixtures for exercising the offline memory lifecycle."""
    fresh = set(context.get("new_message_ids", []))
    changes = []
    for message in context["messages"]:
        if message["record_id"] not in fresh:
            continue
        text = message["text"].strip().rstrip("。！!")
        if not text or len(text) > 80 or text.endswith(("吗", "么", "?", "？")):
            continue
        action, subject = "remember", "shared"
        happened_on = None
        if communication := _communication_topic(text):
            category, topic = "preference", communication
            subject = "peer" if message["direction"] == "inbound" else "self"
            if text.startswith("以后"):
                action = "progress"
        elif match := re.fullmatch(r"我(?:现在)?(?:最)?喜欢(喝|吃)(.+)", text):
            category = "preference"
            topic = "饮品" if match[1] == "喝" else "食物"
            subject = "peer" if message["direction"] == "inbound" else "self"
            if text.startswith("我现在"):
                action = "progress"
        elif re.fullmatch(r"我们是[\d年月日号-]+认识的", text) and explicit_date(text):
            category, topic, happened_on = "experience", "认识", explicit_date(text)
        elif match := re.fullmatch(r"我们因为(.{1,20})吵架了", text):
            category, topic = "experience", match[1]
        elif match := re.fullmatch(r"(.{1,20})的事我们(?:已经)?(?:说开|和好)了", text):
            category, topic, action = "experience", match[1], "progress"
        elif match := re.fullmatch(
            r"(?:因为|关于)(.{1,20})[，,]我(现在)?(?:很难过|很委屈|很生气|释怀了|不生气了|很开心)",
            text,
        ):
            category, topic = "feeling", match[1]
            subject = "peer" if message["direction"] == "inbound" else "self"
            if match[2]:
                action = "progress"
        elif match := re.fullmatch(r"我们(第一次.{1,10}?)(?:去了|是在|在).+", text):
            category, topic = "experience", match[1]
        elif match := re.fullmatch(r"我们(?:约好|约定)(.+)", text):
            category, topic = "agreement", match[1]
        elif match := re.fullmatch(r"(.+)的约定(取消|完成)了", text):
            category, topic = "agreement", match[1]
            action = "cancel" if match[2] == "取消" else "complete"
        else:
            continue
        if action == "remember":
            changes = [
                c for c in changes if (c.category, c.subject, c.topic) != (category, subject, topic)
            ]
        changes.append(
            RelationshipChange(
                category=category,
                subject=subject,
                topic=topic,
                action=action,
                content=text,
                quote=text,
                source_event_id=message["record_id"],
                happened_on=happened_on,
            )
        )
    return changes[:10]


def _demo_recall(context, text):
    memories = context.get("relationship_memories", [])
    if asks_for_recap(text):
        experiences = [
            m for m in memories if m["subject"] == "shared" and m["category"] == "experience"
        ]
        if not experiences:
            return None
        highlights = experiences if len(experiences) <= 3 else [*experiences[:2], experiences[-1]]
        return "我记得说起过这些事，" + "、".join(f"「{m['quote']}」" for m in highlights) + "。"
    if "记得" not in text:
        return None
    for item in memories:
        if (item["category"] == "feeling") != ("感受" in text or "心情" in text):
            continue
        topic = item["topic"]
        if item["category"] in ("preference", "feeling"):
            if item["subject"] != "peer":
                continue
            topic = {"饮品": "我喜欢喝", "食物": "我喜欢吃"}.get(topic, topic)
            if topic.startswith("我喜欢") and "我" in text and topic[1:] in text:
                topic = topic[1:]
        earlier = item.get("earlier", [])
        if (
            topic in text
            or item["topic"] in text
            or item.get("semantic_match")
            or any(step["quote"] in text for step in earlier)
        ):
            who = "你" if item["reported_by"] == "peer" else "我"
            if earlier:
                statements = []
                for step in [*earlier, item]:
                    speaker = "你" if step["reported_by"] == "peer" else "我"
                    statements.append(f"{speaker}说过「{step['quote']}」")
                return "，后来".join(statements) + "。"
            return f"{who}之前说过「{item['quote']}」。"
    return None


_LISTEN = "我在，慢慢说，我听着。"
_PLAY = "笑什么呢？"


def _demo_pattern(pattern, text):
    """Small deterministic illustrations of a few techniques for offline comparisons."""
    if humor := pattern.get("humor"):
        sleep = "赖床" in text
        reframe = "这叫给今天的喜剧节目攒素材。"
        if sleep:
            reframe = "这哪是赖床，明明是在给被窝续租。"
        elif "坐过站" in text:
            reframe = "这哪是坐过站，明明是在考察下一站。"
        joke = {
            "一本正经地重新定义": reframe,
            "拿自己打趣": (
                "比赖床的话，我能连比赛都睡过头。" if sleep else "换成我，估计连笑点都得慢半拍。"
            ),
            "夸张到荒诞": "这下整个银河系都得跟着乐了。",
            "顺着设定接梗": "申请加入，给我安排个角色呗？",
        }[humor]
        return humor, joke

    moves = pattern["moves"]
    work = "工资" in text and "离家近" in text
    choices = {
        "问清取舍": "你更想多挣一点，还是每天多留点时间给自己？" if work else "你更看重哪一点？",
        "权衡利弊": "把每周多挣的钱和多花在通勤上的时间放一起算算。"
        if work
        else "把各自的好处和代价摆在一起看看。",
        "小步试验": "要不挑个早高峰走一趟试试？" if work else "能不能先小范围试一次？",
        "提出选项": "要不先从最容易改的地方入手？",
        "回应感受": "抱抱你。" if pattern["scene"] == "comfort" else "我听到了。",
        "确认需要": "你想让我听你说，还是一起想想办法？",
        "邀请倾诉": "你慢慢讲，我听着。",
        "先缓一缓": "咱们先缓一缓。",
        "澄清情况": "具体是怎么回事呀？",
        "一起庆祝": "太棒了，真替你开心！",
    }
    reply = ""
    for step in moves[:2]:
        if "？" in reply and "？" in choices[step]:
            continue
        reply += choices[step]
    return "，再".join(moves), reply


def _demo_strategy(context, text):
    if len(context["current_turn_ids"]) == 1 and _communication_topic(text.strip().rstrip("。！!")):
        return "确认听懂对方的偏好，不假设此刻正在发生", "好，我明白你的意思了。"
    prefs = {
        p["dimension"]: p["quote"]
        for p in context.get("relationship_profile", {}).get("preferences", [])
    }
    mode = requested_support(text)
    if not mode:
        mode = requested_support(prefs.get("conflict", prefs.get("comfort", "")))
    if mode == "listen":
        return "先听对方说，不急着给建议", _LISTEN
    if mode == "space":
        return "给对方冷静的空间，不追问", "好，先给你一点时间冷静，想聊了再找我。"
    pattern = context.get("reply_pattern")
    if mode == "advice":
        if pattern and pattern["scene"] in ("advice", "choice"):
            return _demo_pattern(pattern, text)
        return "一起想一个能做到的小步骤", "我们一起想想办法。可以先把最着急的那件事单独列出来。"
    if "boundary" in prefs:
        return "尊重话题边界，不展开追问", "我在，想聊什么都听你的。"
    if text in ("你好", "早安", "晚安") and prefs.keys() & {"address", "tone", "emoji"}:
        name = re.fullmatch(r"以后叫我([\u4e00-\u9fff]{1,6})", prefs.get("address", ""))
        greeting = (name[1] + "，" if name else "") + text
        if prefs.get("tone") == "我喜欢温柔的语气":
            greeting += "呀"
        if prefs.get("emoji") in ("我喜欢你用表情", "我喜欢用表情") and not re.search(
            "表情|emoji", context.get("style", ""), re.I
        ):
            greeting += "😊"
        return "按对方明确的偏好问候", greeting
    if "简短" in prefs.get("length", ""):
        return "简短回应", "我在。"
    if pattern:
        return _demo_pattern(pattern, text)
    if re.fullmatch(r"哈{2,8}[！!]*", text):
        return "轻松回应", _PLAY
    return "先回应感受，再确认对方想聊什么", None


def _demo_voice(context, text, personalized):
    """Compose a small offline example inside Talk, before review or validation."""
    voice = context.get("writing_style")
    if not voice:
        return None
    if voice["scene"] == "comfort" and personalized == _LISTEN:
        phrases = voice.get("phrasing", [])
        invitation = next((p for p in phrases if p in ("你慢慢讲", "你慢慢说")), "")
        listener = "我听着" if "我听着" in phrases else "我在听"
        body = (invitation + "，" if invitation else "") + listener
    elif voice["scene"] == "playful" and personalized == _PLAY:
        body = "笑啥"
    elif personalized:
        return None
    elif voice["scene"] == "chat" and text.rstrip("。！？!?") in (
        "你好",
        "嗨",
        "早安",
        "晚安",
        "在吗",
    ):
        greeting = text.rstrip("。！？!?")
        body = "我在" if greeting == "在吗" else greeting
    else:
        return None

    def first(name):
        return next(iter(voice.get(name, ())), "")

    opening = first("openings")
    if opening:
        separator = {"newline": "\n", "space": " ", "comma": "，"}.get(voice.get("separator"), "，")
        body = opening + separator + body
    return body + first("particles") + voice.get("ending", "") + first("emojis")


class FakeProvider:
    async def complete(self, role, context, schema):
        peer = [
            m
            for m in context["messages"]
            if m["direction"] == "inbound" and m["message_type"] == "text"
        ]
        if role in ("understanding", "plan"):
            understanding = UnderstandingResult(
                facts=[
                    Evidence(
                        statement="对方表示：" + m["text"][:980], source_event_ids=[m["record_id"]]
                    )
                    for m in peer[-10:]
                ],
                unknowns=["对方未明确说明希望倾听还是获得建议"],
            )
            if role == "understanding":
                return understanding
        if role in ("plan", "strategy", "talk"):
            ids = set(context["current_turn_ids"])
            text = "\n".join(m["text"] for m in peer if m["record_id"] in ids)
            goal, personalized = _demo_strategy(context, text)
            if role in ("strategy", "plan"):
                strategy = StrategyResult(goal=goal, avoid=["虚构原因", "未经确认的新承诺"])
                if role == "plan":
                    return PlanningResult(understanding=understanding, strategy=strategy)
                return strategy
            return TalkResult(
                reply=_demo_recall(context, text)
                or _demo_voice(context, text, personalized)
                or personalized
                or (
                    "我在，想聊什么？"
                    if not context.get("strategy")
                    else "我在认真听。你愿意说说，最让你在意的是哪一点吗？"
                )
            )
        if role == "review":
            return ReviewResult(verdict="pass", reason="离线流程示例，不代表真实语义审核")
        if role == "memory":
            items = []
            if peer:
                items.append(
                    MemoryItem(
                        kind="summary",
                        content="对方最近表示：" + peer[-1]["text"][:1500],
                        source_event_ids=[peer[-1]["record_id"]],
                    )
                )
            return MemoryUpdate(items=items, changes=_demo_changes(context))
        raise ValueError("unknown model role")

    async def close(self):
        return None
