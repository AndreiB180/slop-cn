#!/usr/bin/env python3
"""slopmeter —— 双向验收。

一头量腔调够不够重，一头量原意有没有被改坏。

腔调分直接复用 human-writing 的 check_prose.py（MIT，见 vendor/LICENSE.human-writing）。
对方报警越多，这边分越高。

用法
    slopmeter.py 改写稿.txt
    slopmeter.py 改写稿.txt --source 原文.txt
    slopmeter.py 改写稿.txt --source 原文.txt --json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vendor import check_prose as cp  # noqa: E402

_PATTERNS = None


def patterns() -> dict:
    global _PATTERNS
    if _PATTERNS is None:
        import yaml

        _PATTERNS = yaml.safe_load((Path(__file__).resolve().parents[1] / "patterns.yaml").read_text(encoding="utf-8"))
    return _PATTERNS


def rhetoric_exempt() -> set[str]:
    """修辞支架豁免名单。

    C 类比喻按设计就要引入喻体（灯塔、浪潮、齿轮、入库），这些是明喻的本体之外的
    装置，不是在断言原文没有的事实，所以不算新增。豁免只给这一批，别的一律要查。
    """
    data = patterns()
    words = set()
    for group in data.get("metaphor_fields", {}).values():
        words.update(group)
    words.update(data["lexicons"]["lyric_words"])
    words.update(data["lexicons"]["jargon_hard"])
    words.update(data["lexicons"]["jargon_context"])
    words.update(data["lexicons"].get("pos_false_positives", []))
    return words

# 每个桶算几分。翻案腔是主心骨，给最高权重。
BUCKET_WEIGHTS = {
    "pivot": 3.0,
    "semantic_pivot": 3.0,
    "anaphora": 2.0,
    "nominalization": 1.5,
    "jargon": 2.0,
    "hard_stop": 2.0,
    "road_sign": 2.0,
    "context_jargon": 1.0,
    "lyric": 1.0,
    "marker": 1.5,
    "left_branch": 1.0,
    "dense_de": 1.0,
    "punctuation": 1.5,
    "metaphor": 2.0,
    "bracket": 1.0,
}

# 校准依据 samples/01。人话原稿 0.0，十五个桶全部点亮的手写稿 10.9。
# 分档按实测定，不按想象定。
GRADES = (
    (13.0, "S 无法直视"),
    (10.0, "A 浓度合格"),
    (7.0, "B 有味道但不够冲"),
    (4.0, "C 偏淡，回炉"),
    (0.0, "D 基本还是人话，重做"),
)

# 桶没点亮时告诉改写者该怎么点。这段提示是给模型迭代用的，也是 SKILL.md 硬指标的来源。
HINTS = {
    "pivot": "加一处 不是A而是B / 不在于A而在于B / 与其说A不如说B",
    "semantic_pivot": "加一处 不是A，是B / 你以为A其实B / A不重要重要的是B / 真正…的，是…",
    "anaphora": "同一句里放三个小句，前两个字必须完全相同，用逗号隔开。不是A，不是B，不是C 最省事",
    "nominalization": "把一个利索的动词泡发成 完成了对X的优化 / 实现了X的提升 / 起到了X的作用",
    "jargon": "塞硬黑话 赋能 抓手 底层逻辑 顶层设计 降本增效 全链路 组合拳",
    "hard_stop": "段首加 说白了 / 说穿了 / 先说结论",
    "road_sign": "段首加 更微妙的是 / 还有一层 / 值得注意的是 / 从某种意义上说 / 只说对了一半",
    "context_jargon": "塞语境黑话 沉淀 颗粒度 对齐 协同 链路 心智 范式 打法 闭环",
    "lyric": "把普通词换成 安放 抵达 微光 褶皱 丰盈 滚烫 轻盈 赤裸 剥开",
    "marker": "加软路标 真正 本质上 归根结底 换句话说 核心是 关键在于 这意味着",
    "left_branch": "段首用 在……的背景下，开场，前置成分撑到十二字以上；或者用 真正让……的，是……",
    "dense_de": "造一个四十字以上、含四个以上 的 的长句",
    "punctuation": "补破折号 —— 和提示性冒号 核心是：",
    "metaphor": "八百字内必须出现三套不同喻体领域，从 温度 生死战争 建筑灾害 仓储租赁 道路竞赛 机器器官 海洋航行 里挑",
    "bracket": "用「」括起自造短语，全文三处以上",
}


def count_buckets(text: str) -> dict[str, int]:
    prose = cp.mask_non_prose(text)
    counts: dict[str, int] = {}

    counts["pivot"] = len(cp.all_matches(prose, cp.PIVOT_PATTERNS))
    counts["semantic_pivot"] = len(cp.all_matches(prose, cp.SEMANTIC_PIVOT_PATTERNS))
    counts["nominalization"] = len(cp.all_matches(prose, cp.NOMINALIZATION_PATTERNS))
    counts["road_sign"] = len(cp.all_matches(prose, cp.ROAD_SIGN_PATTERNS))
    counts["left_branch"] = len(cp.all_matches(prose, cp.LEFT_BRANCH_PATTERNS))

    counts["hard_stop"] = len(cp.non_overlapping_terms(prose, cp.HARD_STOPS))
    counts["jargon"] = len(cp.non_overlapping_terms(prose, cp.HARD_JARGON))
    counts["context_jargon"] = len(cp.non_overlapping_terms(prose, cp.CONTEXT_JARGON))
    counts["lyric"] = len(cp.non_overlapping_terms(prose, cp.LYRIC_WORDS))
    counts["marker"] = len(cp.non_overlapping_terms(prose, cp.SOFT_MARKERS))

    counts["anaphora"] = len(cp.anaphora_runs(prose))
    counts["dense_de"] = len(cp.heavy_de_sentences(prose))
    counts["bracket"] = len(cp.bracket_highlights(prose))

    punctuation = 0
    for symbol in cp.FORBIDDEN_PUNCTUATION:
        for match in re.finditer(re.escape(symbol), prose):
            if symbol in ("：", ":"):
                tail = prose[match.end() : match.end() + 2].lstrip()
                if tail[:1] in ("「", "『", "“", "‘", '"'):
                    continue  # 引出原话的冒号不算，提示性冒号才算
            punctuation += 1
    counts["punctuation"] = punctuation

    cluster = cp.metaphor_cluster(prose)
    counts["metaphor"] = len(cluster[1]) if cluster else 0

    return counts


def slop_score(text: str) -> dict:
    counts = count_buckets(text)
    han = cp.han_count(cp.mask_non_prose(text))
    if han == 0:
        raise SystemExit("没有检测到汉字。")

    weighted = sum(BUCKET_WEIGHTS[key] * value for key, value in counts.items())
    density = weighted / han * 100
    lit = [key for key, value in counts.items() if value > 0]
    coverage = len(lit) / len(BUCKET_WEIGHTS)

    grade = next(name for floor, name in GRADES if density >= floor)
    # 光靠标点和词表堆出来的高密度不算数，桶覆盖太低就压等级。
    # 十五个桶里只点亮三四个，说明翻案腔根本没写出来。
    if coverage < 0.4:
        grade = "C 只有皮没有骨，翻案腔缺席"
    elif coverage < 0.6 and density >= 10.0:
        grade = "B 密度够了但句式太单一"

    return {
        "han": han,
        "counts": counts,
        "lit_buckets": lit,
        "dark_buckets": [key for key in BUCKET_WEIGHTS if key not in lit],
        "weighted_hits": round(weighted, 1),
        "density_per_100han": round(density, 2),
        "coverage": round(coverage, 3),
        "grade": grade,
    }


# ---------- 保意检查 ----------

NUMBER_RE = re.compile(r"\d+(?:\.\d+)?|[一二三四五六七八九十百千万亿两〇零]+")
LATIN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.+-]{1,}")
NEGATION_RE = re.compile(r"没有|不曾|未曾|从未|不会|不能|不是|没|未|无|非|别|莫")

# 翻案腔本身会引入大量“不”，比对否定极性时要先把模板里的否定扣掉
PIVOT_NEGATION_RE = re.compile(
    r"(?:并)?不是[^。！？\n]{0,90}?(?:而是|，是)|并非[^。！？\n]{0,90}?而是|"
    r"不在于[^。！？\n]{0,90}?而在于|从来(?:都)?不是|不重要|不只(?:是)?|不再是|不如说"
)

STOPWORD_FLAGS = {"x", "u", "p", "c", "d", "y", "e", "o", "w", "r", "uj", "ul", "uz", "ug", "ud"}


def content_words(text: str) -> set[str]:
    import jieba.posseg as pseg

    words = set()
    for word, flag in pseg.cut(text):
        if flag in STOPWORD_FLAGS:
            continue
        if not re.search(r"[一-鿿A-Za-z0-9]", word):
            continue
        if len(word) == 1 and not word.isdigit():
            continue
        words.add(word)
    return words


TIME_RE = re.compile(
    r"[0-9零一二三四五六七八九十百千两]+\s*(?:年|个月|月|日|号|天|周|星期|小时|分钟|秒|世纪|年代)"
    r"|那(?:天|年|晚|一年|一天|个下午|个早上|个夜里)"
    r"|当年|当天|去年|今年|明年|前年|昨天|今天|明天|清晨|傍晚|深夜|凌晨"
    r"|整整[0-9零一二三四五六七八九十百千两]+"
)

# 以这些字收尾的名词多半是在指一个原文没有的人
ROLE_SUFFIX = ("师", "员", "工", "长", "生", "家", "手", "匠", "民", "官", "者")

# 稻草人 A 位。翻案句"不是A，而是B"在语义上等价于"B"，A 是被否定掉的，
# 不构成断言，所以 A 位里出现原文没有的东西是设计本身，不算新增事实。
# 这几条正则的第一组捕获的就是 A 位。
STRAWMAN_PATTERNS = (
    re.compile(r"(?:并)?不是([^。！？\n]{1,60}?)(?:，\s*)?而是"),
    re.compile(r"并非([^。！？\n]{1,60}?)而是"),
    re.compile(r"不在于([^。！？\n]{1,60}?)而在于"),
    re.compile(r"与其说([^。！？\n]{1,60}?)(?:，\s*)?(?:不如|毋宁|倒不如)"),
    re.compile(r"(?:并)?不是([^。！？\n]{1,40}?)，(?:更|才)?是[^，。！？\n]"),
    re.compile(r"(?:并)?不是([^，。！？\n]{1,40}?)(?=，(?:并)?不是)"),
    re.compile(r"你以为([^。！？\n]{1,60}?)，(?:其实|实际|实则)"),
    re.compile(r"(?:总|一直|曾|都)?以为([^。！？\n]{1,60}?)(?:，|)(?:其实|才发现|才明白|才知道|后来才)"),
    re.compile(r"看似([^。！？\n]{1,60}?)(?:，\s*)?(?:其实|实际|实则)"),
    re.compile(r"表面(?:上)?(?:是)?([^。！？\n]{1,60}?)(?:，\s*)?(?:其实|实际|实则)"),
    re.compile(r"([^，。！？\n]{1,20})不重要，(?:重要|要紧)的是"),
    re.compile(r"不只(?:是)?([^。！？\n]{1,60}?)(?:，\s*)?(?:还|也)"),
    re.compile(r"从来(?:都)?不是([^。！？\n]{1,40}?)(?:，|。|$)"),
)

# jieba 会把"明明""往往"这类副词打成时间词，只认真正长得像时间的
TIME_TAIL = ("年", "月", "日", "天", "晚", "早", "夜", "时", "分", "秒", "周", "纪", "代", "午")

ADDED_CATEGORIES = {
    "数字": "新增数字",
    "时间": "新增时间",
    "地点": "新增地点或机构",
    "人物": "新增人名",
    "角色": "新增人物角色",
}


PUNCT_RE = re.compile(r"[\s，。、；：！？「」『』“”‘’（）()《》〈〉—…·\-\"\',.!?;:]+")


def added_facts(source: str, output: str, allow: tuple[str, ...] = ()) -> tuple[list, list]:
    """output → source 方向。输出里多出来的事实性成分，逐个揪出来。

    只有修辞支架可以豁免，新增事实一律判失败。规则先拦数字、时间词、地名、人名和
    角色词，剩下拦不住的交给 tools/fact_judge.py 那一次独立的 LLM 判定。

    返回两条队列。硬失败是规则有把握的，软告警是 jieba 词性可能认错的，
    交给人或者 LLM judge 复核，免得误报把整条流水线卡死。
    """
    import jieba.posseg as pseg

    exempt = rhetoric_exempt() | set(allow)
    # 原文去掉标点再比一次。"8月15日，市交通局"会被切出"日市"这种跨标点的假词。
    source_flat = PUNCT_RE.sub("", source)

    def standalone_flag(word: str) -> str:
        return next((flag for _, flag in pseg.cut(word, HMM=False)), "")

    strawman: list[tuple[int, int]] = []
    for pattern in STRAWMAN_PATTERNS:
        for match in pattern.finditer(output):
            strawman.append(match.span(1))

    def in_strawman(start: int, end: int) -> bool:
        return any(start >= a and end <= b for a, b in strawman)

    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    soft: list[tuple[str, str]] = []

    def record(token: str, category: str, start: int, end: int, hard: bool = True):
        token = token.strip()
        if not token or token in exempt or token in source or token in source_flat:
            return
        if in_strawman(start, end):
            return  # 只出现在被否定的 A 位里，不算断言
        if token in seen:
            return
        seen.add(token)
        (found if hard else soft).append((category, token))

    for match in NUMBER_RE.finditer(output):
        token = match.group()
        # 单个"一"在中文里当不定冠词用，"一次逃离""一个人"都不是数量断言
        if token == "一":
            continue
        if token not in source:
            record(token, "数字", *match.span())

    for match in TIME_RE.finditer(output):
        record(match.group(), "时间", *match.span())

    cursor = 0
    # 关掉 HMM 新词发现。开着的时候 jieba 会把"关了门"这种动词短语猜成人名，
    # 专名判定只认词典里确实有的词。
    for word, flag in pseg.cut(output, HMM=False):
        start = output.find(word, cursor)
        cursor = start + len(word) if start >= 0 else cursor
        end = start + len(word)
        if len(word) < 2 or start < 0:
            continue
        if flag in ("nr", "ns", "nt"):
            # jieba 的人名词典质量最差，连"关了门"都收成了 nr，所以人名一律降级成
            # 软告警，交给 tools/fact_judge.py 定夺。地名机构名的词典靠谱得多，保持硬失败。
            # 另外"朴素""立马"这类词单独再切一次也还是专名，只能靠 pos_false_positives 兜。
            category = "人物" if flag == "nr" else "地点"
            hard = flag != "nr" and standalone_flag(word) == flag
            record(word, category, start, end, hard=hard)
        elif flag == "t" and (TIME_RE.fullmatch(word) or word.endswith(TIME_TAIL)):
            record(word, "时间", start, end)
        elif flag.startswith("n") and word.endswith(ROLE_SUFFIX):
            record(word, "角色", start, end)

    return found, soft


def meaning_report(source: str, output: str, allow: tuple[str, ...] = (), judge: dict | None = None) -> dict:
    problems = []
    warnings = []

    src_numbers = NUMBER_RE.findall(source)
    out_numbers = NUMBER_RE.findall(output)
    missing_numbers = []
    pool = list(out_numbers)
    for token in src_numbers:
        if token in pool:
            pool.remove(token)
        else:
            missing_numbers.append(token)
    if missing_numbers:
        problems.append(f"原文数字在改写稿里找不到，共 {len(missing_numbers)} 个，{'、'.join(missing_numbers[:8])}")

    src_latin = set(LATIN_RE.findall(source))
    missing_latin = sorted(token for token in src_latin if token not in output)
    if missing_latin:
        problems.append(f"原文里的西文串丢了 {len(missing_latin)} 个，{'、'.join(missing_latin[:8])}")

    src_words = content_words(source)
    out_words = content_words(output)
    kept = src_words & out_words
    coverage = len(kept) / len(src_words) if src_words else 1.0
    dropped = sorted(src_words - out_words, key=len, reverse=True)
    if coverage < 0.55:
        problems.append(
            f"实词覆盖率 {coverage:.0%} 偏低，原文有 {len(dropped)} 个实词没落到改写稿里，"
            f"{'、'.join(dropped[:12])}"
        )
    elif coverage < 0.70:
        warnings.append(
            f"实词覆盖率 {coverage:.0%}，勉强及格。掉的词有 {'、'.join(dropped[:12])}"
        )

    src_neg = len(NEGATION_RE.findall(source))
    out_neg_raw = len(NEGATION_RE.findall(output))
    out_pivot_neg = sum(len(NEGATION_RE.findall(m.group())) for m in PIVOT_NEGATION_RE.finditer(output))
    out_neg = out_neg_raw - out_pivot_neg
    if out_neg < src_neg:
        warnings.append(
            f"扣掉翻案模板自带的否定以后，改写稿只剩 {out_neg} 处否定，原文有 {src_neg} 处。"
            f"逐句确认有没有把肯定改成否定，或者把否定吃掉。"
        )

    src_han = cp.han_count(source)
    ratio = cp.han_count(output) / max(src_han, 1)
    # 翻案腔天生膨胀，短原文膨胀得更狠，所以按原文长度分档。
    ceiling = 8.0 if src_han < 120 else (6.0 if src_han < 300 else (4.5 if src_han < 600 else 3.5))
    if ratio > ceiling:
        warnings.append(
            f"篇幅膨胀到 {ratio:.1f} 倍，超过 {ceiling} 倍的参考线。"
            f"腔调可以重，凭空添事实不行，逐段查有没有原文里没有的人、时间、地点和数字。"
        )
    elif ratio < 0.8:
        problems.append(f"改写稿只有原文的 {ratio:.0%}，多半是漏译了整句。")

    # ---- output → source，精确率那一半 ----
    added, soft_added = added_facts(source, output, allow)
    for category, token in added:
        problems.append(f"{ADDED_CATEGORIES[category]}「{token}」，原文里没有")
    for category, token in soft_added:
        warnings.append(f"疑似{ADDED_CATEGORIES[category]}「{token}」，词性可能认错，人工或 LLM 复核")

    judged_new = []
    if judge:
        for item in judge.get("claims", []):
            if item.get("verdict") == "新增事实":
                judged_new.append(item)
                problems.append(f"LLM 判定新增事实　{item.get('claim', '')[:40]}")

    return {
        "content_word_coverage": round(coverage, 3),
        "length_ratio": round(ratio, 2),
        "dropped_words": dropped[:30],
        "added_facts": [{"category": c, "token": t} for c, t in added],
        "suspect_added": [{"category": c, "token": t} for c, t in soft_added],
        "judged_new_facts": judged_new,
        "judge_ran": bool(judge),
        "problems": problems,
        "warnings": warnings,
        "passed": not problems,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="量一段中文的 AI 腔浓度，顺带查原意有没有被改坏")
    parser.add_argument("path", help="改写稿路径，- 表示标准输入")
    parser.add_argument("--source", help="原文路径，给了就做保意检查")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--min-density", type=float, default=10.0, help="腔调分下限，默认 10，对应 A 档")
    parser.add_argument("--min-coverage", type=float, default=0.8, help="桶覆盖下限，默认 0.8")
    parser.add_argument("--allow", default="", help="豁免的新增词，逗号分隔。只用来放行确实属于修辞支架的词")
    parser.add_argument("--judge", help="tools/fact_judge.py 输出的 JSON，接上以后连规则拦不住的新增事实也会判失败")
    args = parser.parse_args()

    output = cp.read_text(args.path)
    report = {"slop": slop_score(output)}

    if args.source:
        judge = json.loads(Path(args.judge).read_text(encoding="utf-8")) if args.judge else None
        allow = tuple(x for x in args.allow.split(",") if x)
        report["meaning"] = meaning_report(cp.read_text(args.source), output, allow, judge)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        slop = report["slop"]
        print(f"汉字数 {slop['han']}")
        print(f"腔调分 {slop['density_per_100han']} / 百字，等级 {slop['grade']}")
        print(f"桶覆盖 {slop['coverage']:.0%}，加权命中 {slop['weighted_hits']}")
        print("命中明细 " + "，".join(f"{k} {v}" for k, v in slop["counts"].items() if v))
        if slop["dark_buckets"]:
            print("\n还没点亮，照这个改")
            for bucket in slop["dark_buckets"]:
                print(f"- {bucket} {HINTS[bucket]}")
        if "meaning" in report:
            meaning = report["meaning"]
            print(f"\n保意检查　原文保留方向　实词覆盖 {meaning['content_word_coverage']:.0%}，篇幅 {meaning['length_ratio']} 倍")
            judged = "已接 LLM 判定" if meaning["judge_ran"] else "未接 LLM 判定，规则之外的新增事实查不到"
            print(f"　　　　　　新增事实方向　规则命中 {len(meaning['added_facts'])} 处，{judged}")
            for item in meaning["problems"]:
                print(f"- 不合格 {item}")
            for item in meaning["warnings"]:
                print(f"- 待确认 {item}")
            if meaning["passed"] and not meaning["warnings"]:
                print("- 两个方向都干净")

    slop_ok = (
        report["slop"]["density_per_100han"] >= args.min_density
        and report["slop"]["coverage"] >= args.min_coverage
    )
    meaning_ok = report.get("meaning", {}).get("passed", True)
    return 0 if (slop_ok and meaning_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
