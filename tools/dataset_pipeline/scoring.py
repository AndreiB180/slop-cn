from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "skill" / "scripts"))
sys.path.insert(0, str(ROOT / "tools"))

import slopmeter  # noqa: E402
from fact_judge import SYSTEM as FACT_JUDGE_SYSTEM, VERDICTS  # noqa: E402


def score_candidate(source: str, output: str) -> dict[str, Any]:
    try:
        slop = slopmeter.slop_score(output)
    except SystemExit as error:
        slop = {
            "han": 0,
            "counts": {},
            "lit_buckets": [],
            "dark_buckets": list(slopmeter.BUCKET_WEIGHTS),
            "weighted_hits": 0.0,
            "density_per_100han": 0.0,
            "coverage": 0.0,
            "grade": "D 无有效中文",
            "scoring_error": str(error),
        }
    meaning = slopmeter.meaning_report(source, output)
    if slop.get("scoring_error"):
        meaning["problems"].append(f"腔调评分失败：{slop['scoring_error']}")
        meaning["passed"] = False
    return {"slop": slop, "meaning": meaning}


def judge_messages(source: str, output: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": FACT_JUDGE_SYSTEM},
        {"role": "user", "content": f"【原文】\n{source}\n\n【改写稿】\n{output}"},
    ]


def parse_judgment(raw: str) -> tuple[dict[str, Any], bool]:
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        raise ValueError(f"事实判定模型没有返回 JSON：{raw[:400]}")
    result = json.loads(match.group())
    claims = result.get("claims")
    if not isinstance(claims, list):
        raise ValueError("事实判定 JSON 缺少 claims 数组")
    for item in claims:
        if not isinstance(item, dict):
            raise ValueError("facts claims 中存在非对象项")
        if item.get("verdict") not in VERDICTS:
            item["verdict"] = "新增事实"
            item.setdefault("reason", "模型返回了未知 verdict，按最严格规则处理")
    passed = not any(item.get("verdict") == "新增事实" for item in claims)
    return result, passed
