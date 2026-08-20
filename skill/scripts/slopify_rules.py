#!/usr/bin/env python3
"""机械后处理 —— 不需要理解语义就能加上去的那部分 AI 腔。

分工是这样定的。需要读懂句子才能做的活（造稻草人、翻案、迁移、比喻）留给模型，
词表替换、标点、路标、段落形状这些纯机械的活全部在这里做掉。
将来换成 0.6B 小模型时，它只需要负责 A、B、C 三类，其余由这个脚本兜底。

这个脚本有一条铁律，不凭空添加原文没有的人、时间、地点、数字和事件。
它只做替换、插入连接词和切分段落。

用法
    slopify_rules.py 稿件.txt --level 3
    cat 稿件.txt | slopify_rules.py - --level 5 > 输出.txt
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PATTERNS = yaml.safe_load((ROOT / "patterns.yaml").read_text(encoding="utf-8"))
LEX = PATTERNS["lexicons"]

ROAD_SIGNS = ["更微妙的是，", "值得注意的是，", "还有一层原因，", "从某种意义上说，", "需要指出的是，"]
HARD_STOPS = ["说白了，", "说穿了，"]
SOFT_MARKERS = ["归根结底，", "本质上，", "换句话说，"]

SENTENCE_RE = re.compile(r"[^。！？!?\n]+(?:[。！？!?]+|$)")


def paragraphs(text: str) -> list[str]:
    return re.split(r"\n\s*\n", text.strip())


def swap_lexicon(text: str, table: dict[str, str], limit: int) -> tuple[str, int]:
    """按词表替换，长词优先，每个词最多替换一次，总数受 limit 限制。"""
    done = 0
    for source in sorted(table, key=len, reverse=True):
        if done >= limit:
            break
        target = table[source]
        if source in text and target not in text:
            text = text.replace(source, target, 1)
            done += 1
    return text, done


def inject_openers(blocks: list[str], level: int, offset: int = 0) -> list[str]:
    """在段首插路标。全文第一段用硬停词，之后按周期轮换。

    offset 是这一块之前已经有多少段，分块处理时传进来，
    免得每一块都顶着一句"先说结论"。
    """
    every = {1: 4, 2: 3, 3: 2, 4: 2, 5: 1}[level]
    pool = ROAD_SIGNS + SOFT_MARKERS
    out = []
    used = 0
    for index, block in enumerate(blocks):
        if block.startswith(("#", ">", "-", "*")):
            out.append(block)
            continue
        if index + offset == 0:
            out.append("先说结论：" + block)
            continue
        if (index + offset) % every == 0:
            if (used + offset) % 4 == 3 and level >= 3:
                marker = HARD_STOPS[(used + offset) % len(HARD_STOPS)]
            else:
                marker = pool[(used + offset) % len(pool)]
            block = marker + block
            used += 1
        out.append(block)
    return out


def add_dashes(block: str, level: int) -> str:
    """把一个短插入语用双破折号夹起来。只动标点，不动字。"""
    if level < 2 or "——" in block:
        return block
    match = re.search(r"，([^，。！？\n]{4,14})，", block)
    if not match:
        return block
    return block[: match.start()] + "——" + match.group(1) + "——" + block[match.end() :]


def split_last_sentence(blocks: list[str], level: int, offset: int = 0) -> list[str]:
    """每隔几段把最后一句单独拎出来成段，做出模型那种鼓点感。"""
    if level < 2:
        return blocks
    every = {2: 4, 3: 3, 4: 3, 5: 2}[level]
    out = []
    for index, block in enumerate(blocks):
        sentences = SENTENCE_RE.findall(block)
        if (index + offset) and (index + offset) % every == 0 and len(sentences) >= 3:
            tail = sentences[-1].strip()
            if 4 <= len(re.findall(r"[一-鿿]", tail)) <= 30:
                out.append("".join(sentences[:-1]).strip())
                out.append(tail)
                continue
        out.append(block)
    return out


def bracket_keyword(text: str, level: int) -> str:
    """把出现最多的那个二到四字实词括进「」，造金句的廉价版。"""
    if level < 2:
        return text
    import jieba.posseg as pseg

    counts: dict[str, int] = {}
    for word, flag in pseg.cut(text):
        if flag.startswith("n") and 2 <= len(word) <= 4:
            counts[word] = counts.get(word, 0) + 1
    if not counts:
        return text
    best = max(counts, key=lambda word: (counts[word], len(word)))
    if counts[best] < 2:
        return text
    quota = 3 if level >= 4 else 2
    return text.replace(best, f"「{best}」", quota)


def run(text: str, level: int, offset: int = 0) -> str:
    budget = {1: 2, 2: 4, 3: 6, 4: 9, 5: 12}[level]

    text, used = swap_lexicon(text, LEX["jargon_swaps"], budget)
    text, used2 = swap_lexicon(text, LEX["lyric_swaps"], max(budget - used, 1))
    if level >= 3:
        text, _ = swap_lexicon(text, LEX["nominalize_swaps"], max(budget - used - used2, 1))

    blocks = paragraphs(text)
    blocks = split_last_sentence(blocks, level, offset)
    blocks = inject_openers(blocks, level, offset)
    blocks = [add_dashes(block, level) for block in blocks]

    text = "\n\n".join(blocks)
    text = bracket_keyword(text, level)
    return text


def main() -> int:
    parser = argparse.ArgumentParser(description="给中文稿件做机械 AI 腔后处理")
    parser.add_argument("path", help="稿件路径，- 表示标准输入")
    parser.add_argument("--level", type=int, default=3, choices=range(1, 6))
    parser.add_argument("--offset", type=int, default=0, help="这一块之前已有多少段，分块处理时用")
    args = parser.parse_args()

    raw = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8")
    sys.stdout.write(run(raw, args.level, args.offset))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
