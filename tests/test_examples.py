#!/usr/bin/env python3
"""文档里的每一组前后对照，都要通过本 Skill 自己的保意检查。

写这个测试的原因很直接：第一版的模板样例自己就在编造事实，
原文只有"这道菜咸了"，示范却凭空长出"那天""厨师"和"手里那把盐"。
示例不能成为规则的第一个反例。
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skill" / "scripts"))

import slopmeter  # noqa: E402
import yaml  # noqa: E402

pairs: list[tuple[str, str, str]] = []

data = yaml.safe_load((ROOT / "skill" / "patterns.yaml").read_text(encoding="utf-8"))
for pattern in data["patterns"]:
    for i, example in enumerate(pattern.get("examples") or []):
        pairs.append((f"patterns.yaml {pattern['id']}#{i + 1}", example["before"], example["after"]))

text = (ROOT / "skill" / "references" / "examples.md").read_text(encoding="utf-8")
blocks = re.findall(r"> \*\*原文\*\*(?:　| )(.+?)\n(.*?)> \*\*改写\*\*(?:　| )(.+?)\n", text, re.S)
for i, (before, _, after) in enumerate(blocks, 1):
    title = re.findall(r"^## (.+)$", text[: text.find(before)], re.M)
    pairs.append((f"examples.md {title[-1] if title else i}", before.strip(), after.strip()))

failures = []
for name, before, after in pairs:
    report = slopmeter.meaning_report(before, after)
    bad = [item for item in report["problems"] if "新增" in item]
    if bad:
        failures.append(name)
        print(f"失败 {name}")
        for item in bad:
            print(f"     {item}")
    else:
        print(f"通过 {name}")

print()
print(f"共 {len(pairs)} 组样例，" + ("全部通过。" if not failures else f"{len(failures)} 组编造了事实。"))
sys.exit(1 if failures else 0)
