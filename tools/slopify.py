#!/usr/bin/env python3
"""slopify —— 把整本书喂进去，一段一段吐出 AI 腔版本。

设计成可以跑几天不管的样子。中断了再跑一次就从断点接上，
后端可以随时换，现在用规则引擎和云端大模型，等本地小模型蒸出来直接换成 ollama。

用法
    tools/slopify.py 原著.txt -o 输出.txt --level 4 --backend rules
    tools/slopify.py 原著.epub -o 输出.txt --backend openai --model deepseek-chat
    tools/slopify.py 原著.txt -o 输出.txt --backend ollama --model slop-cn:0.6b
    tools/slopify.py 原著.txt -o 输出.txt --report
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skill"
sys.path.insert(0, str(SKILL / "scripts"))

CHAPTER_RE = re.compile(r"^\s*(?:第[零一二三四五六七八九十百千0-9]+[章回卷节篇]|#{1,3} ).{0,40}$", re.MULTILINE)


# ---------- 读入 ----------

def read_epub(path: Path) -> str:
    parts = []
    with zipfile.ZipFile(path) as book:
        names = [n for n in book.namelist() if n.lower().endswith((".xhtml", ".html", ".htm"))]
        for name in sorted(names):
            raw = book.read(name).decode("utf-8", "ignore")
            raw = re.sub(r"(?is)<(script|style).*?</\1>", "", raw)
            raw = re.sub(r"(?i)</(p|div|h[1-6]|br)\s*>", "\n\n", raw)
            raw = re.sub(r"<[^>]+>", "", raw)
            raw = raw.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
            parts.append(re.sub(r"\n{3,}", "\n\n", raw).strip())
    return "\n\n".join(part for part in parts if part)


def read_any(path: Path) -> str:
    if path.suffix.lower() == ".epub":
        return read_epub(path)
    return path.read_text(encoding="utf-8", errors="ignore")


# ---------- 切分 ----------

def han_count(text: str) -> int:
    return len(re.findall(r"[一-鿿]", text))


def split_chunks(text: str, max_han: int = 400) -> list[dict]:
    """章 → 段 → 句群。以段为单位攒，不切断段落。"""
    chunks: list[dict] = []
    chapter = ""
    buffer: list[str] = []
    size = 0

    paragraph_offset = 0

    def flush():
        nonlocal buffer, size, paragraph_offset
        if buffer:
            chunks.append({"chapter": chapter, "text": "\n\n".join(buffer), "offset": paragraph_offset})
            paragraph_offset += len(buffer)
            buffer, size = [], 0

    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue
        if CHAPTER_RE.fullmatch(block) or (han_count(block) < 25 and CHAPTER_RE.match(block)):
            flush()
            chapter = block
            chunks.append({"chapter": chapter, "text": block, "verbatim": True, "offset": paragraph_offset})
            continue
        weight = han_count(block)
        if size + weight > max_han:
            flush()
        buffer.append(block)
        size += weight
    flush()
    return chunks


# ---------- 后端 ----------

def build_prompt() -> str:
    files = ["SKILL.md", "references/operators.md", "references/quota.md", "references/examples.md"]
    body = "\n\n".join((SKILL / name).read_text(encoding="utf-8") for name in files)
    return (
        body
        + "\n\n---\n\n你现在按上面这份 Skill 工作。用户会给你一段中文，"
        "你只输出改写后的正文，不输出任何说明、清单或检查过程。"
        "事实一条不许改，一条不许添。"
    )


def post_json(url: str, payload: dict, headers: dict, timeout: int = 180) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json", **headers}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def backend_rules(text: str, level: int, _prompt, args, offset: int = 0) -> str:
    import slopify_rules

    return slopify_rules.run(text, level, offset)


def backend_openai(text: str, level: int, prompt: str, args, offset: int = 0) -> str:
    key = os.environ.get(args.key_env)
    if not key:
        raise SystemExit(f"环境变量 {args.key_env} 没设。export {args.key_env}=你的key")
    data = post_json(
        args.base_url.rstrip("/") + "/chat/completions",
        {
            "model": args.model,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": f"slop_level = {level}\n\n{text}"},
            ],
            "temperature": 0.9,
        },
        {"Authorization": f"Bearer {key}"},
    )
    return data["choices"][0]["message"]["content"].strip()


def backend_ollama(text: str, level: int, prompt: str, args, offset: int = 0) -> str:
    data = post_json(
        args.base_url.rstrip("/") + "/api/chat",
        {
            "model": args.model,
            "stream": False,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": f"slop_level = {level}\n\n{text}"},
            ],
        },
        {},
    )
    return data["message"]["content"].strip()


BACKENDS = {"rules": backend_rules, "openai": backend_openai, "ollama": backend_ollama}


# ---------- 主流程 ----------

def main() -> int:
    parser = argparse.ArgumentParser(description="整本书的 AI 腔改写流水线")
    parser.add_argument("input")
    parser.add_argument("-o", "--output", required=True)
    parser.add_argument("--level", type=int, default=4, choices=range(1, 6))
    parser.add_argument("--backend", default="rules", choices=list(BACKENDS))
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument("--base-url", default="https://api.deepseek.com/v1")
    parser.add_argument("--key-env", default="DEEPSEEK_API_KEY")
    parser.add_argument("--max-han", type=int, default=400, help="每块最多多少汉字")
    parser.add_argument("--limit", type=int, help="只跑前 N 块，用来试水")
    parser.add_argument("--report", action="store_true", help="跑完对全文打分")
    parser.add_argument("--postprocess", action="store_true", help="模型输出再过一遍规则引擎")
    args = parser.parse_args()

    source = read_any(Path(args.input))
    chunks = split_chunks(source, args.max_han)
    if args.limit:
        chunks = chunks[: args.limit]

    state_path = Path(args.output + ".state.json")
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    prompt = build_prompt() if args.backend != "rules" else ""
    handler = BACKENDS[args.backend]

    started = time.time()
    for index, chunk in enumerate(chunks):
        key = str(index)
        if key in state:
            continue
        if chunk.get("verbatim"):
            state[key] = chunk["text"]
        else:
            try:
                result = handler(chunk["text"], args.level, prompt, args, chunk["offset"])
                if args.postprocess and args.backend != "rules":
                    import slopify_rules

                    result = slopify_rules.run(result, max(args.level - 1, 1), chunk["offset"])
                state[key] = result
            except Exception as error:  # 网络抖动不该让一夜的活白干
                print(f"第 {index} 块失败，已保存进度。{error}", file=sys.stderr)
                state_path.write_text(json.dumps(state, ensure_ascii=False))
                return 1
        state_path.write_text(json.dumps(state, ensure_ascii=False))
        done = len([k for k in state if int(k) < len(chunks)])
        speed = done / max(time.time() - started, 1e-6)
        print(f"\r{done}/{len(chunks)} 块，{speed:.2f} 块/秒", end="", file=sys.stderr)

    print("", file=sys.stderr)
    output = "\n\n".join(state[str(index)] for index in range(len(chunks)))
    Path(args.output).write_text(output, encoding="utf-8")
    print(f"写出 {args.output}，共 {han_count(output)} 汉字，原文 {han_count(source)} 汉字。")

    if args.report:
        import slopmeter

        report = slopmeter.slop_score(output)
        print(f"腔调分 {report['density_per_100han']}，等级 {report['grade']}，桶覆盖 {report['coverage']:.0%}")
        meaning = slopmeter.meaning_report(source, output)
        for item in meaning["problems"]:
            print(f"- 不合格 {item}")
        for item in meaning["warnings"]:
            print(f"- 待确认 {item}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
