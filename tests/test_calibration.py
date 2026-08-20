#!/usr/bin/env python3
"""校准回归。改了 patterns.yaml 或脚本以后跑一遍，防止分档漂掉。"""

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skill" / "scripts"))

import slopmeter  # noqa: E402
import slopify_rules  # noqa: E402

SOURCE = (ROOT / "samples" / "01_source.txt").read_text(encoding="utf-8")
GOLDEN = (ROOT / "samples" / "01_slop.txt").read_text(encoding="utf-8")

failures = []


def check(name, condition, detail=""):
    print(("通过 " if condition else "失败 ") + name + (f"　{detail}" if detail else ""))
    if not condition:
        failures.append(name)


plain = slopmeter.slop_score(SOURCE)
check("人话原稿腔调分为零", plain["density_per_100han"] == 0.0, f"实测 {plain['density_per_100han']}")

golden = slopmeter.slop_score(GOLDEN)
check("金标准腔调分不低于 10", golden["density_per_100han"] >= 10.0, f"实测 {golden['density_per_100han']}")
check("金标准点亮全部十五个桶", golden["coverage"] == 1.0, f"实测 {golden['coverage']:.0%}")
check("金标准等级为 A 或 S", golden["grade"][0] in "AS", golden["grade"])

meaning = slopmeter.meaning_report(SOURCE, GOLDEN)
check("金标准保意通过", meaning["passed"], "、".join(meaning["problems"]))
check("实词覆盖不低于 85%", meaning["content_word_coverage"] >= 0.85, f"实测 {meaning['content_word_coverage']:.0%}")
check("金标准没有新增事实", not meaning["added_facts"],
      "、".join(f"{x['category']}{x['token']}" for x in meaning["added_facts"]))

# 精确率方向本身要能抓到东西，否则等于没查
fabricated = GOLDEN + "\n\n那是二〇一九年三月的一个下午，周老板的女儿从哈尔滨赶了回来。"
caught = slopmeter.meaning_report(SOURCE, fabricated)
check("凭空添的时间地点人物能被抓到", not caught["passed"] and len(caught["added_facts"]) >= 3,
      "、".join(f"{x['category']}{x['token']}" for x in caught["added_facts"][:6]))

# 稻草人 A 位不该被误伤
strawman = "不是一次精心策划的撤退，也不是什么行业拐点，是周老板租了十一年的铺面上个月关了门。"
check("稻草人 A 位不算新增事实", not slopmeter.meaning_report(SOURCE, strawman)["added_facts"],
      "、".join(f"{x['category']}{x['token']}" for x in slopmeter.meaning_report(SOURCE, strawman)["added_facts"]))

rules_only = slopify_rules.run(SOURCE, 5)
rules_score = slopmeter.slop_score(rules_only)
check("机械引擎点亮的桶少于八个", len(rules_score["lit_buckets"]) < 8,
      f"实测 {len(rules_score['lit_buckets'])} 个，说明纯规则确实做不了翻案腔")
rules_meaning = slopmeter.meaning_report(SOURCE, rules_only)
check("机械引擎不改事实", rules_meaning["passed"], "、".join(rules_meaning["problems"]))

with tempfile.TemporaryDirectory() as temporary:
    pipeline_output = Path(temporary) / "slop_test_out.txt"
    pipeline = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "slopify.py"), str(ROOT / "samples" / "02_book.txt"),
         "-o", str(pipeline_output), "--backend", "rules", "--level", "4"],
        capture_output=True, text=True)
    check("流水线跑通", pipeline.returncode == 0,
          pipeline.stderr.strip().splitlines()[-1] if pipeline.stderr else "")
    out = pipeline_output.read_text(encoding="utf-8") if pipeline_output.exists() else ""
    check("章节标题原样保留", "第一章 铺面" in out and "第二章 代收点" in out)
    check("开场白全文只出现一次", out.count("先说结论") == 1, f"实测 {out.count('先说结论')} 次")

print()
print("全部通过。" if not failures else f"{len(failures)} 项失败　" + "、".join(failures))
sys.exit(1 if failures else 0)
