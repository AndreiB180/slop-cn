#!/usr/bin/env python3
"""多模型候选生成、拒绝采样与 SFT 数据集导出。

典型用法：
    python tools/build_dataset.py run --config samples/dataset_config.yaml --input sources.jsonl
    python tools/build_dataset.py report --config samples/dataset_config.yaml

所有阶段都以 SQLite 为准保存状态。命令中断以后重跑即可，不会重复请求已经完成的候选。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from dataset_pipeline.backends import BackendError, call_model  # noqa: E402
from dataset_pipeline.schemas import (  # noqa: E402
    candidate_id,
    config_hash,
    judge_hash,
    load_config,
    source_id,
    stable_hash,
)
from dataset_pipeline.scoring import judge_messages, parse_judgment, score_candidate  # noqa: E402
from dataset_pipeline.selection import select_best  # noqa: E402
from dataset_pipeline.store import Store, utc_now  # noqa: E402
from slopify import build_prompt  # noqa: E402


DEFAULT_CONFIG_PATH = ROOT / "samples" / "dataset_config.yaml"


def read_sources(path: str | Path) -> list[dict[str, Any]]:
    input_path = Path(path)
    records: list[dict[str, Any]] = []
    if input_path.suffix.lower() == ".jsonl":
        for line_number, line in enumerate(input_path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"{input_path}:{line_number} 不是有效 JSON：{error}") from error
            if isinstance(item, str):
                text, input_id, metadata = item, None, {}
            elif isinstance(item, dict):
                text = item.get("text") or item.get("source")
                input_id = item.get("id")
                metadata = item.get("metadata") or {}
            else:
                raise ValueError(f"{input_path}:{line_number} 必须是字符串或对象")
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"{input_path}:{line_number} 缺少非空 text/source")
            if not isinstance(metadata, dict):
                raise ValueError(f"{input_path}:{line_number} 的 metadata 必须是对象")
            records.append({"text": text.strip(), "input_id": input_id, "metadata": metadata})
    else:
        text = input_path.read_text(encoding="utf-8")
        blocks = [block.strip() for block in re.split(r"\n\s*\n", text) if block.strip()]
        records.extend({"text": block, "input_id": str(index), "metadata": {}} for index, block in enumerate(blocks, 1))

    unique: dict[str, dict[str, Any]] = {}
    for record in records:
        identifier = source_id(record["text"])
        unique.setdefault(identifier, {"source_id": identifier, **record})
    return list(unique.values())


def _providers(config: dict[str, Any]) -> list[dict[str, Any]]:
    generation = config["generation"]
    inherited = {
        "timeout_seconds": generation["timeout_seconds"],
        "retries": generation["retries"],
        "retry_backoff_seconds": generation["retry_backoff_seconds"],
    }
    return [{**inherited, **item} for item in generation["generators"] if item.get("enabled", True)]


def _prompt_hash(prompt: str, level: int, provider: dict[str, Any]) -> str:
    request_identity = {
        "prompt": prompt,
        "level": level,
        "backend": provider["backend"],
        "model": provider["model"],
        "base_url": provider["base_url"],
        "temperature": provider.get("temperature"),
        "max_tokens": provider.get("max_tokens"),
        "max_completion_tokens": provider.get("max_completion_tokens"),
        "extra_body": provider.get("extra_body") or {},
    }
    return stable_hash(request_identity)


def _specs(sources: list[dict[str, Any]], config: dict[str, Any], prompt: str) -> list[dict[str, Any]]:
    specs = []
    level = int(config["generation"]["level"])
    for source in sources:
        for provider in _providers(config):
            hash_value = _prompt_hash(prompt, level, provider)
            for sample_index in range(int(provider.get("candidates_per_source", 1))):
                specs.append(
                    {
                        "candidate_id": candidate_id(source["source_id"], provider, sample_index, hash_value),
                        "source_id": source["source_id"],
                        "generator_name": provider["name"],
                        "backend": provider["backend"],
                        "model": provider["model"],
                        "sample_index": sample_index,
                        "prompt_hash": hash_value,
                        "params": {
                            key: value
                            for key, value in provider.items()
                            if key not in {"name", "enabled"}
                        },
                        "provider": provider,
                        "source_text": source["text"],
                    }
                )
    return specs


def collect(
    store: Store,
    config: dict[str, Any],
    input_path: str | None,
    *,
    dry_run: bool = False,
    max_requests: int | None = None,
) -> dict[str, int]:
    incoming = read_sources(input_path) if input_path else []
    if incoming and not dry_run:
        store.upsert_sources(incoming)
    sources = incoming if dry_run and incoming else store.list_sources()
    if not sources:
        raise ValueError("没有原文。请用 --input 传入 JSONL/TXT，或先执行 collect")
    prompt = build_prompt()
    specs = _specs(sources, config, prompt)
    pending = []
    for spec in specs:
        if dry_run:
            try:
                row = store.candidate(spec["candidate_id"])
            except KeyError:
                row = {"status": "pending"}
        else:
            row = store.ensure_candidate(spec)
        if row["status"] != "complete":
            pending.append(spec)
    if max_requests is not None:
        pending = pending[: max(0, max_requests)]
    result = {"planned": len(specs), "pending": len(pending), "completed": 0, "failed": 0, "requests": 0}
    if dry_run:
        print(f"dry-run：共 {len(sources)} 条原文、{len(specs)} 个候选，下一次会发出 {len(pending)} 个请求。")
        return result

    level = int(config["generation"]["level"])

    def generate(spec: dict[str, Any]):
        messages = [
            {"role": "system", "content": prompt},
            {"role": "user", "content": f"slop_level = {level}\n\n{spec['source_text']}"},
        ]
        return call_model(spec["provider"], messages)

    workers = int(config["generation"]["concurrency"])
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_specs = {executor.submit(generate, spec): spec for spec in pending}
        result["requests"] = len(future_specs)
        for future in as_completed(future_specs):
            spec = future_specs[future]
            try:
                response = future.result()
                store.complete_candidate(spec["candidate_id"], response)
                result["completed"] += 1
            except Exception as error:
                store.fail_candidate(spec["candidate_id"], error)
                result["failed"] += 1
                print(f"生成失败 {spec['candidate_id']}（{spec['generator_name']}）：{error}", file=sys.stderr)
            done = result["completed"] + result["failed"]
            print(f"\r生成 {done}/{len(pending)}", end="", file=sys.stderr)
    if pending:
        print("", file=sys.stderr)
    print(f"候选生成完成：成功 {result['completed']}，失败 {result['failed']}，已完成候选会在重跑时跳过。")
    return result


def score_all(store: Store, *, force: bool = False) -> dict[str, int]:
    completed = store.list_candidates(status="complete")
    result = {"planned": len(completed), "scored": 0, "skipped": 0}
    for candidate in completed:
        if store.score(candidate["candidate_id"]) and not force:
            result["skipped"] += 1
            continue
        source = store.source(candidate["source_id"])
        report = score_candidate(source["text"], candidate["response_text"])
        store.save_score(candidate["candidate_id"], report)
        result["scored"] += 1
    print(f"本地评分完成：新增 {result['scored']}，跳过 {result['skipped']}。")
    return result


def _eligible_for_judge(score: dict[str, Any], config: dict[str, Any]) -> bool:
    slop, meaning, selection = score["slop"], score["meaning"], config["selection"]
    return (
        float(slop["density_per_100han"]) >= float(selection["min_density"])
        and float(slop["coverage"]) >= float(selection["min_bucket_coverage"])
        and float(meaning["content_word_coverage"]) >= float(selection["min_content_word_coverage"])
        and not meaning.get("problems")
    )


def judge_all(
    store: Store,
    config: dict[str, Any],
    *,
    force: bool = False,
    max_requests: int | None = None,
) -> dict[str, int]:
    if not config["judge"]["enabled"]:
        print("事实判定未启用，跳过 judge 阶段。")
        return {"planned": 0, "judged": 0, "failed": 0, "skipped": 0, "requests": 0}
    hash_value = judge_hash(config)
    pending = []
    skipped = 0
    for candidate in store.list_candidates(status="complete"):
        score = store.score(candidate["candidate_id"])
        if not score or not _eligible_for_judge(score, config):
            skipped += 1
            continue
        old = store.judgment(candidate["candidate_id"])
        if old and old["judge_hash"] == hash_value and old.get("error") is None and not force:
            skipped += 1
            continue
        pending.append(candidate)
    if max_requests is not None:
        pending = pending[: max(0, max_requests)]
    result = {"planned": len(pending), "judged": 0, "failed": 0, "skipped": skipped, "requests": len(pending)}
    provider = config["judge"]

    workers = int(config["generation"]["concurrency"])
    # SQLite 只在主线程访问；worker 只拿已经拷出的字符串发请求。
    jobs = []
    for candidate in pending:
        source = store.source(candidate["source_id"])
        jobs.append((candidate, source["text"]))

    def run_job(job):
        candidate, source_text = job
        response = call_model(
            provider, judge_messages(source_text, candidate["response_text"]), response_format=True
        )
        return parse_judgment(response.text)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(run_job, job): job[0] for job in jobs}
        for future in as_completed(futures):
            candidate = futures[future]
            try:
                verdict, passed = future.result()
                store.save_judgment(candidate["candidate_id"], hash_value, provider["name"], verdict, passed)
                result["judged"] += 1
            except Exception as error:
                store.save_judgment(
                    candidate["candidate_id"], hash_value, provider["name"], None, None, str(error)[:4000]
                )
                result["failed"] += 1
                print(f"事实判定失败 {candidate['candidate_id']}：{error}", file=sys.stderr)
    print(f"事实判定完成：成功 {result['judged']}，失败 {result['failed']}，跳过 {result['skipped']}。")
    return result


def select_all(store: Store, config: dict[str, Any]) -> dict[str, int]:
    current_hash = judge_hash(config)
    result = {"selected": 0, "needs_retry": 0}
    for source in store.list_sources():
        rows = []
        for candidate in store.list_candidates(source_id=source["source_id"]):
            rows.append((candidate, store.score(candidate["candidate_id"]), store.judgment(candidate["candidate_id"])))
        best, ranking = select_best(rows, config, current_hash)
        if best:
            store.save_selection(source["source_id"], best, "selected", "best_eligible_candidate", ranking)
            result["selected"] += 1
        else:
            store.save_selection(
                source["source_id"], None, "needs_retry", "no_eligible_candidate", ranking
            )
            result["needs_retry"] += 1
    print(f"拒绝采样完成：选中 {result['selected']}，需要补采 {result['needs_retry']}。")
    return result


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    payload = "".join(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in records)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(payload, encoding="utf-8")
    temporary.replace(path)


def build_report(store: Store, config: dict[str, Any]) -> dict[str, Any]:
    selections = {item["source_id"]: item for item in store.selections()}
    selected_ids = {item["candidate_id"] for item in selections.values() if item["candidate_id"]}
    reason_counts: Counter[str] = Counter()
    generators: dict[str, Counter[str]] = defaultdict(Counter)
    for candidate in store.list_candidates():
        generator = generators[candidate["generator_name"]]
        generator["total"] += 1
        generator[candidate["status"]] += 1
        usage = candidate.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
        completion_tokens = usage.get("completion_tokens", usage.get("output_tokens"))
        if isinstance(prompt_tokens, (int, float)):
            generator["prompt_tokens"] += int(prompt_tokens)
        if isinstance(completion_tokens, (int, float)):
            generator["completion_tokens"] += int(completion_tokens)
        if isinstance(candidate.get("latency_ms"), int):
            generator["total_latency_ms"] += candidate["latency_ms"]
        selection = selections.get(candidate["source_id"])
        rank = next(
            (item for item in (selection or {}).get("ranking", []) if item["candidate_id"] == candidate["candidate_id"]),
            None,
        )
        if candidate["candidate_id"] in selected_ids:
            generator["selected"] += 1
        elif rank:
            reasons = rank["reasons"] or (["lower_ranked"] if rank["eligible"] else [])
            for reason in reasons:
                reason_counts[reason] += 1
    return {
        "schema_version": 1,
        "generated_at": utc_now(),
        "config_hash": config_hash(config),
        "counts": store.counts(),
        "rejection_reasons": dict(sorted(reason_counts.items())),
        "generators": {name: dict(counter) for name, counter in sorted(generators.items())},
    }


def export_all(store: Store, config: dict[str, Any]) -> dict[str, Any]:
    export_dir = Path(config["export"]["directory"])
    export_dir.mkdir(parents=True, exist_ok=True)
    candidates = {item["candidate_id"]: item for item in store.list_candidates()}
    selected_records, rejected_records = [], []
    selected_ids: set[str] = set()
    for selection in store.selections():
        if selection["status"] != "selected" or not selection["candidate_id"]:
            continue
        candidate = candidates[selection["candidate_id"]]
        source = store.source(selection["source_id"])
        score = store.score(candidate["candidate_id"])
        judgment = store.judgment(candidate["candidate_id"])
        selected_ids.add(candidate["candidate_id"])
        selected_records.append(
            {
                "messages": [
                    {"role": "user", "content": source["text"]},
                    {"role": "assistant", "content": candidate["response_text"]},
                ],
                "metadata": {
                    "source_id": source["source_id"],
                    "input_id": source.get("input_id"),
                    "candidate_id": candidate["candidate_id"],
                    "generator": candidate["generator_name"],
                    "provider": candidate["params"].get("provider", candidate["generator_name"]),
                    "backend": candidate["backend"],
                    "model": candidate["model"],
                    "sample_index": candidate["sample_index"],
                    "prompt_hash": candidate["prompt_hash"],
                    "slop": score["slop"],
                    "meaning": score["meaning"],
                    "fact_judge": judgment["verdict"] if judgment and not judgment.get("error") else None,
                    "source_metadata": source["metadata"],
                },
            }
        )

    selections = {item["source_id"]: item for item in store.selections()}
    for candidate in candidates.values():
        if candidate["candidate_id"] in selected_ids:
            continue
        selection = selections.get(candidate["source_id"])
        ranking = next(
            (item for item in (selection or {}).get("ranking", []) if item["candidate_id"] == candidate["candidate_id"]),
            None,
        )
        reasons = (ranking or {}).get("reasons", [])
        if ranking and ranking.get("eligible"):
            reasons = ["lower_ranked"]
        rejected_records.append(
            {
                "source_id": candidate["source_id"],
                "candidate_id": candidate["candidate_id"],
                "generator": candidate["generator_name"],
                "provider": candidate["params"].get("provider", candidate["generator_name"]),
                "model": candidate["model"],
                "status": candidate["status"],
                "response": candidate["response_text"],
                "reasons": reasons,
                "metrics": (ranking or {}).get("metrics", {}),
                "error": candidate.get("error"),
            }
        )

    report = build_report(store, config)
    manifest = {
        "schema_version": 1,
        "generated_at": utc_now(),
        "config_hash": config_hash(config),
        "database": str(store.path),
        "records": {"dataset": len(selected_records), "rejected": len(rejected_records)},
        "artifacts": ["dataset.jsonl", "rejected.jsonl", "manifest.json", "report.json"],
    }
    _write_jsonl(export_dir / "dataset.jsonl", selected_records)
    _write_jsonl(export_dir / "rejected.jsonl", rejected_records)
    (export_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (export_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"导出 {export_dir}：训练样本 {len(selected_records)}，拒绝候选 {len(rejected_records)}。")
    return manifest


def report_all(store: Store, config: dict[str, Any], *, write: bool = True) -> dict[str, Any]:
    report = build_report(store, config)
    if write:
        export_dir = Path(config["export"]["directory"])
        export_dir.mkdir(parents=True, exist_ok=True)
        (export_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return report


def _add_common(subparser: argparse.ArgumentParser, *, input_allowed: bool = False, request_options: bool = False) -> None:
    subparser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="YAML 配置文件")
    subparser.add_argument("--database", help="覆盖配置中的 SQLite 路径")
    if input_allowed:
        subparser.add_argument("--input", help="原文 JSONL 或 TXT；覆盖配置中的 input")
    if request_options:
        subparser.add_argument("--max-requests", type=int, help="本次最多处理多少个逻辑 API 请求")


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="多模型生产 slop-cn 平行语料并做拒绝采样")
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run", help="依次执行 collect、score、judge、select、export")
    _add_common(run, input_allowed=True, request_options=True)
    run.add_argument("--dry-run", action="store_true", help="只计算请求计划，不写库、不联网")
    collect_parser = subparsers.add_parser("collect", help="从多个模型采集候选")
    _add_common(collect_parser, input_allowed=True, request_options=True)
    collect_parser.add_argument("--dry-run", action="store_true", help="只计算请求计划，不写库、不联网")
    score_parser = subparsers.add_parser("score", help="运行 slopmeter 与规则保意检查")
    _add_common(score_parser)
    score_parser.add_argument("--force", action="store_true", help="重新评分已有候选")
    judge_parser = subparsers.add_parser("judge", help="可选的独立 LLM 事实判定")
    _add_common(judge_parser, request_options=True)
    judge_parser.add_argument("--force", action="store_true", help="重新判定已有候选")
    select_parser = subparsers.add_parser("select", help="应用硬门槛并选择每条原文的最佳候选")
    _add_common(select_parser)
    export_parser = subparsers.add_parser("export", help="导出 SFT JSONL、拒绝集与 manifest")
    _add_common(export_parser)
    report_parser = subparsers.add_parser("report", help="汇总当前流水线状态")
    _add_common(report_parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    try:
        config = load_config(args.config)
        if args.database:
            config["database"] = str(Path(args.database).resolve())
        input_path = getattr(args, "input", None) or config.get("input")
        database = ":memory:" if getattr(args, "dry_run", False) and input_path else config["database"]
        with Store(database) as store:
            if not getattr(args, "dry_run", False):
                store.set_metadata("last_config_hash", config_hash(config))
            if args.command == "collect":
                result = collect(store, config, input_path, dry_run=args.dry_run, max_requests=args.max_requests)
                return 1 if result["failed"] else 0
            if args.command == "score":
                score_all(store, force=args.force)
            elif args.command == "judge":
                result = judge_all(store, config, force=args.force, max_requests=args.max_requests)
                return 1 if result["failed"] else 0
            elif args.command == "select":
                select_all(store, config)
            elif args.command == "export":
                export_all(store, config)
            elif args.command == "report":
                report_all(store, config)
            elif args.command == "run":
                collected = collect(
                    store, config, input_path, dry_run=args.dry_run, max_requests=args.max_requests
                )
                if args.dry_run:
                    return 0
                score_all(store)
                remaining = None if args.max_requests is None else max(0, args.max_requests - collected["requests"])
                judged = judge_all(store, config, max_requests=remaining)
                select_all(store, config)
                export_all(store, config)
                return 1 if collected["failed"] or judged["failed"] else 0
        return 0
    except (OSError, ValueError, RuntimeError, BackendError) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
