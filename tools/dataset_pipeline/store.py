from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import SCHEMA_VERSION


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def loads(value: str | None, default: Any = None) -> Any:
    return json.loads(value) if value else default


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self._create_schema()

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def _create_schema(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sources (
                source_id TEXT PRIMARY KEY,
                input_id TEXT,
                text TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS candidates (
                candidate_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL REFERENCES sources(source_id),
                generator_name TEXT NOT NULL,
                backend TEXT NOT NULL,
                model TEXT NOT NULL,
                sample_index INTEGER NOT NULL,
                prompt_hash TEXT NOT NULL,
                params_json TEXT NOT NULL,
                request_json TEXT,
                response_text TEXT,
                usage_json TEXT,
                finish_reason TEXT,
                latency_ms INTEGER,
                status TEXT NOT NULL,
                error TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(source_id, generator_name, model, sample_index, prompt_hash)
            );
            CREATE INDEX IF NOT EXISTS candidates_source_idx ON candidates(source_id);
            CREATE INDEX IF NOT EXISTS candidates_status_idx ON candidates(status);
            CREATE TABLE IF NOT EXISTS scores (
                candidate_id TEXT PRIMARY KEY REFERENCES candidates(candidate_id),
                slop_json TEXT NOT NULL,
                meaning_json TEXT NOT NULL,
                scored_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS judgments (
                candidate_id TEXT PRIMARY KEY REFERENCES candidates(candidate_id),
                judge_hash TEXT NOT NULL,
                judge_name TEXT NOT NULL,
                verdict_json TEXT,
                passed INTEGER,
                error TEXT,
                judged_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS selections (
                source_id TEXT PRIMARY KEY REFERENCES sources(source_id),
                candidate_id TEXT REFERENCES candidates(candidate_id),
                status TEXT NOT NULL,
                reason TEXT NOT NULL,
                ranking_json TEXT NOT NULL,
                selected_at TEXT NOT NULL
            );
            """
        )
        existing = self.connection.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
        if existing and int(existing[0]) != SCHEMA_VERSION:
            raise RuntimeError(f"不支持的数据表版本 {existing[0]}，当前版本 {SCHEMA_VERSION}")
        self.connection.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),)
        )
        self.connection.commit()

    def set_metadata(self, key: str, value: Any) -> None:
        self.connection.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES(?, ?)", (key, dumps(value)))
        self.connection.commit()

    def upsert_sources(self, records: Iterable[dict[str, Any]]) -> int:
        count = 0
        now = utc_now()
        with self.connection:
            for record in records:
                old = self.connection.execute(
                    "SELECT text FROM sources WHERE source_id=?", (record["source_id"],)
                ).fetchone()
                if old and old["text"] != record["text"]:
                    raise ValueError(f"source_id 冲突：{record['source_id']}")
                self.connection.execute(
                    """INSERT INTO sources(source_id, input_id, text, metadata_json, created_at)
                       VALUES(?, ?, ?, ?, ?)
                       ON CONFLICT(source_id) DO UPDATE SET
                           input_id=excluded.input_id,
                           metadata_json=excluded.metadata_json""",
                    (
                        record["source_id"],
                        record.get("input_id"),
                        record["text"],
                        dumps(record.get("metadata") or {}),
                        now,
                    ),
                )
                count += 1
        return count

    def list_sources(self) -> list[dict[str, Any]]:
        rows = self.connection.execute("SELECT * FROM sources ORDER BY created_at, source_id").fetchall()
        return [self._source(row) for row in rows]

    def source(self, source_id: str) -> dict[str, Any]:
        row = self.connection.execute("SELECT * FROM sources WHERE source_id=?", (source_id,)).fetchone()
        if not row:
            raise KeyError(source_id)
        return self._source(row)

    @staticmethod
    def _source(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        value["metadata"] = loads(value.pop("metadata_json"), {})
        return value

    def ensure_candidate(self, spec: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        with self.connection:
            self.connection.execute(
                """INSERT OR IGNORE INTO candidates(
                       candidate_id, source_id, generator_name, backend, model, sample_index,
                       prompt_hash, params_json, status, created_at, updated_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (
                    spec["candidate_id"], spec["source_id"], spec["generator_name"], spec["backend"],
                    spec["model"], spec["sample_index"], spec["prompt_hash"], dumps(spec["params"]), now, now,
                ),
            )
        return self.candidate(spec["candidate_id"])

    def candidate(self, candidate_id: str) -> dict[str, Any]:
        row = self.connection.execute("SELECT * FROM candidates WHERE candidate_id=?", (candidate_id,)).fetchone()
        if not row:
            raise KeyError(candidate_id)
        return self._candidate(row)

    @staticmethod
    def _candidate(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        for key in ("params_json", "request_json", "usage_json"):
            value[key.removesuffix("_json")] = loads(value.pop(key), {})
        return value

    def complete_candidate(self, candidate_id: str, result) -> None:
        with self.connection:
            self.connection.execute(
                """UPDATE candidates SET request_json=?, response_text=?, usage_json=?, finish_reason=?,
                       latency_ms=?, status='complete', error=NULL, attempt_count=attempt_count+1, updated_at=?
                   WHERE candidate_id=?""",
                (
                    dumps(result.request), result.text, dumps(result.usage), result.finish_reason,
                    result.latency_ms, utc_now(), candidate_id,
                ),
            )

    def fail_candidate(self, candidate_id: str, error: Exception) -> None:
        with self.connection:
            self.connection.execute(
                """UPDATE candidates SET status='failed', error=?, attempt_count=attempt_count+1, updated_at=?
                   WHERE candidate_id=?""",
                (str(error)[:4000], utc_now(), candidate_id),
            )

    def list_candidates(self, *, status: str | None = None, source_id: str | None = None) -> list[dict[str, Any]]:
        clauses, params = [], []
        if status:
            clauses.append("status=?")
            params.append(status)
        if source_id:
            clauses.append("source_id=?")
            params.append(source_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self.connection.execute(
            "SELECT * FROM candidates" + where + " ORDER BY created_at, candidate_id", params
        ).fetchall()
        return [self._candidate(row) for row in rows]

    def save_score(self, candidate_id: str, report: dict[str, Any]) -> None:
        with self.connection:
            self.connection.execute(
                """INSERT OR REPLACE INTO scores(candidate_id, slop_json, meaning_json, scored_at)
                   VALUES(?, ?, ?, ?)""",
                (candidate_id, dumps(report["slop"]), dumps(report["meaning"]), utc_now()),
            )

    def score(self, candidate_id: str) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT * FROM scores WHERE candidate_id=?", (candidate_id,)).fetchone()
        if not row:
            return None
        return {"slop": loads(row["slop_json"], {}), "meaning": loads(row["meaning_json"], {})}

    def save_judgment(
        self,
        candidate_id: str,
        hash_value: str,
        name: str,
        verdict: dict[str, Any] | None,
        passed: bool | None,
        error: str | None = None,
    ) -> None:
        with self.connection:
            self.connection.execute(
                """INSERT OR REPLACE INTO judgments(
                       candidate_id, judge_hash, judge_name, verdict_json, passed, error, judged_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?)""",
                (
                    candidate_id, hash_value, name, dumps(verdict) if verdict is not None else None,
                    None if passed is None else int(passed), error, utc_now(),
                ),
            )

    def judgment(self, candidate_id: str) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT * FROM judgments WHERE candidate_id=?", (candidate_id,)).fetchone()
        if not row:
            return None
        value = dict(row)
        value["verdict"] = loads(value.pop("verdict_json"), {})
        value["passed"] = None if value["passed"] is None else bool(value["passed"])
        return value

    def save_selection(
        self, source_id: str, candidate_id: str | None, status: str, reason: str, ranking: list[dict[str, Any]]
    ) -> None:
        with self.connection:
            self.connection.execute(
                """INSERT OR REPLACE INTO selections(
                       source_id, candidate_id, status, reason, ranking_json, selected_at)
                   VALUES(?, ?, ?, ?, ?, ?)""",
                (source_id, candidate_id, status, reason, dumps(ranking), utc_now()),
            )

    def selections(self) -> list[dict[str, Any]]:
        rows = self.connection.execute("SELECT * FROM selections ORDER BY source_id").fetchall()
        result = []
        for row in rows:
            value = dict(row)
            value["ranking"] = loads(value.pop("ranking_json"), [])
            result.append(value)
        return result

    def counts(self) -> dict[str, Any]:
        candidate_status = {
            row["status"]: row["n"]
            for row in self.connection.execute("SELECT status, COUNT(*) AS n FROM candidates GROUP BY status")
        }
        selection_status = {
            row["status"]: row["n"]
            for row in self.connection.execute("SELECT status, COUNT(*) AS n FROM selections GROUP BY status")
        }
        return {
            "sources": self.connection.execute("SELECT COUNT(*) FROM sources").fetchone()[0],
            "candidates": candidate_status,
            "scored": self.connection.execute("SELECT COUNT(*) FROM scores").fetchone()[0],
            "judged": self.connection.execute("SELECT COUNT(*) FROM judgments WHERE error IS NULL").fetchone()[0],
            "selections": selection_status,
        }
