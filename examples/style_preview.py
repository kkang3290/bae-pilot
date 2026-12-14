"""Offline style preview. No Store, Connector, external provider or outgoing message."""

import argparse
import asyncio
import json
from pathlib import Path

from bae_pilot import response_patterns, style_history, writing_style
from bae_pilot.agents.graph import ConversationGraph
from bae_pilot.config import Settings
from bae_pilot.domain import AppError
from bae_pilot.models.fake import FakeProvider

QUESTIONS = (
    "我又赖床了哈哈",
    "工资高和离家近，这两个工作怎么选？",
    "哈哈，今天真的好委屈",
    "今天很委屈，听我说就好",
)


def examples():
    subjects = (
        "刚下班",
        "路上有点堵",
        "风好大",
        "刚吃过饭",
        "午休了",
        "到家了",
        "去买花",
        "回来啦",
    )
    original = [f"嗯嗯\n{s}呀～🌷" for s in subjects]
    recent = [f"好嘞，{s}啦！" for s in subjects]
    care = [f"不着急，你慢慢讲，{s}呢" for s in subjects[:5]]
    playful = [f"嘿嘿，{s}呀😂" for s in subjects[:5]]
    yield "没有样本", []
    yield "第一次学习", original + care + playful
    yield "最近写法改变", original * 3 + care + playful + recent * 2


def load_samples(path):
    with path.open("rb") as f:
        data = f.read(1_048_577)
    if len(data) > 1_048_576:
        raise ValueError
    rows = json.loads(data.decode("utf-8"))
    if not isinstance(rows, list) or not all(isinstance(row, str) for row in rows):
        raise ValueError
    return rows


def learn_voice(messages):
    rows = [
        {"record_id": i, "text": text} for i, text in enumerate(messages, 1) if len(text) <= 240
    ]
    return writing_style.learn(rows[::-1])


def alternative():
    rows = []
    for i, name in enumerate(("唱歌", "跑步", "骑车", "做饭")):
        rows.extend(
            [
                ("peer", f"哈哈，今天{name}又翻车了", i),
                ("self", f"换成我，估计连{name}的机会都没了", i),
                ("peer", f"{name}课怎么选？", i),
                ("self", "先比较一下时间，再试一周看看", i),
            ]
        )
    return style_history.History.from_rows(rows)


async def preview(graph, label, learned, prompts):
    print(f"\n{label} · {learned['sample_size']} 条有效样本 · {learned['state']}")
    print(json.dumps(learned["scenes"], ensure_ascii=False))
    if patterns := learned.get("response_patterns"):
        print(f"配对学习 · {patterns['sample_size']} 轮")
        print(json.dumps(patterns["scenes"], ensure_ascii=False))
    style = graph.settings.conversations[0].style
    for prompt in prompts:
        inputs = (learned, [prompt], {"preferences": []}, style)
        result = await graph.run(
            {
                "messages": [
                    {
                        "record_id": 1,
                        "origin": "peer",
                        "direction": "inbound",
                        "message_type": "text",
                        "text": prompt,
                    }
                ],
                "style": style,
                "writing_style": writing_style.for_reply(*inputs),
                "reply_pattern": response_patterns.for_reply(*inputs),
            }
        )
        print(f"对方「{prompt}」  →  「{result.reply}」")


async def main():
    parser = argparse.ArgumentParser(description="用本地 Fake 模型预览表达习惯，不写入聊天记录")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument(
        "--samples", type=Path, help="可选，按时间从早到晚排列的本人消息 JSON 字符串数组"
    )
    sources.add_argument("--history", type=Path, help="按时间排列的双人聊天 JSON 文件")
    parser.add_argument("--prompt", action="append", help="测试指定来话，可重复使用")
    args = parser.parse_args()
    graph = ConversationGraph(FakeProvider(), Settings())
    try:
        if args.history:
            history = style_history.read(args.history)
            await preview(graph, "本地对话", history.learn(), args.prompt or QUESTIONS)
            return
        batches = examples() if args.samples is None else [("本地样本", load_samples(args.samples))]
        for label, messages in batches:
            await preview(
                graph,
                label,
                learn_voice(messages),
                args.prompt or ("在吗", "今天很委屈，听我说就好", "哈哈哈"),
            )
        if not args.samples:
            history = style_history.read(Path(__file__).with_name("style_history.json"))
            await preview(graph, "聊天习惯 A", history.learn(), args.prompt or QUESTIONS)
            await preview(graph, "聊天习惯 B", alternative().learn(), args.prompt or QUESTIONS)
    except AppError as exc:
        parser.error(f"无法完成预览（{exc.code}）。请核对文件格式、发言人和带时区的消息时间。")
    except (ValueError, OSError, RecursionError):
        parser.error("请提供可读取、最多 1 MiB 的 UTF-8 JSON 字符串数组。")


if __name__ == "__main__":
    asyncio.run(main())
