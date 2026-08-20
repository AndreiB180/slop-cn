#!/usr/bin/env python3
"""独立的事实判定 —— output → source 方向里规则拦不住的那一半。

规则层只认数字、时间词、地名、人名和角色词。像"他其实早就想走了"这种
凭空长出来的心理活动和事件，词性标注是看不出来的，必须让一个模型逐句判。

判定分三档。
    原文蕴含    这句话说的事情原文已经有了，换了说法而已
    修辞支架    翻案句被否定掉的 A 位、明喻的喻体、评价和态度，不构成新事实
    新增事实    原文没有的人、时间、地点、数字、事件、动作、因果或引语

只有修辞支架和原文蕴含可以放行，新增事实一律判失败。

用法
    tools/fact_judge.py --source 原文.txt --output 改写稿.txt -o verdict.json
    skill/scripts/slopmeter.py 改写稿.txt --source 原文.txt --judge verdict.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

VERDICTS = ("原文蕴含", "修辞支架", "新增事实")

SYSTEM = """你是一个严格的事实核查员。用户会给你一段原文和一段改写稿。
改写稿是把原文改成浓重 AI 腔的产物，允许加入大量修辞，但不允许加入原文没有的事实。

请把改写稿切成一条一条的事实性断言，逐条判定它属于下面哪一档。

原文蕴含　这条断言说的事情原文里已经有了，只是换了说法、加了修辞或者调整了语序。
修辞支架　这条断言不构成对世界的新主张。包括翻案句里被否定掉的那一半（"不是A，而是B"里的 A）、
　　　　　明喻和暗喻的喻体、作者的评价与态度、对文本本身的评论。
新增事实　原文里没有的人物、时间、地点、数字、事件、动作、因果关系、心理活动或引语。
　　　　　哪怕它听上去很合理、很可能是真的，只要原文没有，就是新增事实。

判定从严。拿不准的时候判新增事实，不要放行。

只输出 JSON，格式如下，不要输出任何别的内容。
{"claims": [{"claim": "断言原文", "verdict": "原文蕴含|修辞支架|新增事实", "reason": "一句话理由"}]}"""


def post_json(url: str, payload: dict, headers: dict, timeout: int = 300) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def judge(source: str, output: str, args) -> dict:
    key = os.environ.get(args.key_env)
    if not key:
        raise SystemExit(
            f"环境变量 {args.key_env} 没设。\n"
            f"export {args.key_env}=你的key\n"
            f"没有 key 时保意检查只有规则那一层，规则之外的新增事实查不到。")
    data = post_json(
        args.base_url.rstrip("/") + "/chat/completions",
        {
            "model": args.model,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"【原文】\n{source}\n\n【改写稿】\n{output}"},
            ],
            "temperature": 0,
            "response_format": {"type": "json_object"},
        },
        {"Authorization": f"Bearer {key}"})
    raw = data["choices"][0]["message"]["content"]
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        raise SystemExit(f"模型没有返回 JSON。\n{raw[:400]}")
    result = json.loads(match.group())
    for item in result.get("claims", []):
        if item.get("verdict") not in VERDICTS:
            item["verdict"] = "新增事实"  # 判不出来的按最严的算
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="逐句判定改写稿有没有凭空添事实")
    parser.add_argument("--source", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("-o", "--json-out", required=True)
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument("--base-url", default="https://api.deepseek.com/v1")
    parser.add_argument("--key-env", default="DEEPSEEK_API_KEY")
    args = parser.parse_args()

    result = judge(Path(args.source).read_text(encoding="utf-8"),
                   Path(args.output).read_text(encoding="utf-8"), args)
    Path(args.json_out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    tally: dict[str, int] = {}
    for item in result.get("claims", []):
        tally[item["verdict"]] = tally.get(item["verdict"], 0) + 1
    print("　".join(f"{k} {v}" for k, v in tally.items()))
    for item in result.get("claims", []):
        if item["verdict"] == "新增事实":
            print(f"- {item['claim'][:60]}　{item.get('reason', '')[:40]}")
    print(f"\n写出 {args.json_out}")
    return 1 if tally.get("新增事实") else 0


if __name__ == "__main__":
    raise SystemExit(main())
