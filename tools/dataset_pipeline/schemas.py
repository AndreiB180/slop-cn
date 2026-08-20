from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import yaml


DEFAULT_CONFIG: dict[str, Any] = {
    "database": "build/dataset.sqlite3",
    "input": None,
    "generation": {
        "level": 4,
        "concurrency": 4,
        "timeout_seconds": 180,
        "retries": 3,
        "retry_backoff_seconds": 1.0,
        "generators": [],
    },
    "judge": {
        "enabled": False,
        "name": "fact-judge",
        "backend": "openai",
        "model": "deepseek-chat",
        "base_url": "https://api.deepseek.com/v1",
        "key_env": "DEEPSEEK_API_KEY",
        "timeout_seconds": 180,
        "retries": 3,
        "retry_backoff_seconds": 1.0,
    },
    "selection": {
        "min_density": 10.0,
        "min_bucket_coverage": 0.8,
        "min_content_word_coverage": 0.7,
        "reject_suspect_added": True,
        "reject_meaning_warnings": False,
        "require_judge": None,
        "target_density": 13.0,
        "target_length_ratio": 2.5,
    },
    "export": {"directory": "build/dataset"},
}


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _resolve(base: Path, value: str | None) -> str | None:
    if not value:
        return value
    path = Path(value)
    return str(path if path.is_absolute() else (base / path).resolve())


def load_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path).resolve()
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("配置文件顶层必须是 YAML 对象")
    config = _merge(DEFAULT_CONFIG, raw)
    config["_config_path"] = str(config_path)
    config["database"] = _resolve(config_path.parent, config["database"])
    config["input"] = _resolve(config_path.parent, config.get("input"))
    config["export"]["directory"] = _resolve(config_path.parent, config["export"]["directory"])
    validate_config(config)
    return config


def validate_config(config: dict[str, Any]) -> None:
    generation = config["generation"]
    if not 1 <= int(generation["level"]) <= 5:
        raise ValueError("generation.level 必须在 1 到 5 之间")
    if int(generation["concurrency"]) < 1:
        raise ValueError("generation.concurrency 必须大于 0")
    names: set[str] = set()
    for generator in generation["generators"]:
        if not generator.get("enabled", True):
            continue
        for field in ("name", "backend", "model", "base_url"):
            if not generator.get(field):
                raise ValueError(f"generation.generators 每项都必须包含 {field}")
        if generator["backend"] not in ("openai", "ollama"):
            raise ValueError(f"不支持的后端：{generator['backend']}")
        if generator["name"] in names:
            raise ValueError(f"生成器 name 重复：{generator['name']}")
        names.add(generator["name"])
        if int(generator.get("candidates_per_source", 1)) < 1:
            raise ValueError("candidates_per_source 必须大于 0")
        if generator.get("max_tokens") is not None and generator.get("max_completion_tokens") is not None:
            raise ValueError(f"生成器 {generator['name']} 不能同时设置 max_tokens 和 max_completion_tokens")
        if generator["backend"] == "openai" and not generator.get("key_env"):
            raise ValueError(f"生成器 {generator['name']} 的 key_env 不能为空")
    if not names:
        raise ValueError("generation.generators 至少要启用一个生成器")
    judge = config["judge"]
    if judge["enabled"]:
        if judge["backend"] not in ("openai", "ollama"):
            raise ValueError(f"不支持的 judge 后端：{judge['backend']}")
        for field in ("name", "model", "base_url"):
            if not judge.get(field):
                raise ValueError(f"judge.{field} 不能为空")
        if judge["backend"] == "openai" and not judge.get("key_env"):
            raise ValueError("judge.key_env 不能为空")
        if judge.get("max_tokens") is not None and judge.get("max_completion_tokens") is not None:
            raise ValueError("judge 不能同时设置 max_tokens 和 max_completion_tokens")
    selection = config["selection"]
    for field in ("min_bucket_coverage", "min_content_word_coverage"):
        value = float(selection[field])
        if not 0 <= value <= 1:
            raise ValueError(f"selection.{field} 必须在 0 到 1 之间")


def stable_hash(value: Any, length: int = 64) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:length]


def source_id(text: str) -> str:
    return "src_" + hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:20]


def candidate_id(source: str, generator: dict[str, Any], sample_index: int, prompt_hash: str) -> str:
    identity = {
        "source_id": source,
        "generator": generator["name"],
        "backend": generator["backend"],
        "model": generator["model"],
        "sample_index": sample_index,
        "prompt_hash": prompt_hash,
    }
    return "cand_" + stable_hash(identity, 24)


def config_hash(config: dict[str, Any]) -> str:
    public = {key: value for key, value in config.items() if not key.startswith("_")}
    return stable_hash(public)


def judge_hash(config: dict[str, Any]) -> str:
    judge = config["judge"]
    public = {key: value for key, value in judge.items() if key not in {"timeout_seconds", "retries", "retry_backoff_seconds"}}
    return stable_hash(public)
