from __future__ import annotations

from typing import Any


def _requires_judge(config: dict[str, Any]) -> bool:
    value = config["selection"].get("require_judge")
    return bool(config["judge"]["enabled"]) if value is None else bool(value)


def assess(
    candidate: dict[str, Any],
    score: dict[str, Any] | None,
    judgment: dict[str, Any] | None,
    config: dict[str, Any],
    current_judge_hash: str,
) -> dict[str, Any]:
    reasons: list[str] = []
    if candidate["status"] != "complete":
        reasons.append("generation_failed" if candidate["status"] == "failed" else "generation_pending")
    if not score:
        reasons.append("not_scored")
        return {"eligible": False, "reasons": reasons, "rank_key": [], "metrics": {}}

    slop = score["slop"]
    meaning = score["meaning"]
    selection = config["selection"]
    density = float(slop["density_per_100han"])
    bucket_coverage = float(slop["coverage"])
    word_coverage = float(meaning["content_word_coverage"])
    length_ratio = float(meaning["length_ratio"])

    if density < float(selection["min_density"]):
        reasons.append("density_below_minimum")
    if bucket_coverage < float(selection["min_bucket_coverage"]):
        reasons.append("bucket_coverage_below_minimum")
    if word_coverage < float(selection["min_content_word_coverage"]):
        reasons.append("content_word_coverage_below_minimum")

    # slop-cn 的铁律：保意硬失败永远不能被更高的腔调分抵消。
    if meaning.get("problems"):
        reasons.append("meaning_check_failed")
    if selection.get("reject_meaning_warnings", False) and meaning.get("warnings"):
        reasons.append("meaning_warning")

    judge_is_current = bool(judgment and judgment.get("judge_hash") == current_judge_hash)
    judge_cleared = bool(judge_is_current and not judgment.get("error") and judgment.get("passed"))
    if _requires_judge(config):
        if not judgment or judgment.get("judge_hash") != current_judge_hash:
            reasons.append("judge_missing")
        elif judgment.get("error"):
            reasons.append("judge_failed")
        elif not judgment.get("passed"):
            reasons.append("judge_found_added_fact")
    # 词性标注产生的软告警可以由已经通过的独立 judge 复核放行。
    if selection.get("reject_suspect_added", True) and meaning.get("suspect_added") and not judge_cleared:
        reasons.append("suspect_added_fact")

    target_density = float(selection.get("target_density", 13.0))
    target_length = float(selection.get("target_length_ratio", 2.5))
    warning_count = len(meaning.get("warnings") or [])
    metrics = {
        "density": density,
        "bucket_coverage": bucket_coverage,
        "content_word_coverage": word_coverage,
        "length_ratio": length_ratio,
        "meaning_warning_count": warning_count,
    }
    # 密度在 target_density 处封顶；继续堆关键词不会在排序中获益。
    rank_key = [
        warning_count,
        -bucket_coverage,
        -word_coverage,
        -min(density, target_density),
        abs(length_ratio - target_length),
        candidate["candidate_id"],
    ]
    return {"eligible": not reasons, "reasons": reasons, "rank_key": rank_key, "metrics": metrics}


def select_best(
    rows: list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]],
    config: dict[str, Any],
    current_judge_hash: str,
) -> tuple[str | None, list[dict[str, Any]]]:
    ranking = []
    for candidate, score, judgment in rows:
        result = assess(candidate, score, judgment, config, current_judge_hash)
        ranking.append(
            {
                "candidate_id": candidate["candidate_id"],
                "generator": candidate["generator_name"],
                "model": candidate["model"],
                **result,
            }
        )
    ranking.sort(key=lambda item: (not item["eligible"], item["rank_key"] or [999], item["candidate_id"]))
    eligible = [item for item in ranking if item["eligible"]]
    return (eligible[0]["candidate_id"] if eligible else None), ranking
