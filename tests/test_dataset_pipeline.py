#!/usr/bin/env python3
"""多模型拒绝采样流水线的离线端到端测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import build_dataset  # noqa: E402
from dataset_pipeline.schemas import candidate_id, load_config, source_id  # noqa: E402

SOURCE = (ROOT / "samples" / "01_source.txt").read_text(encoding="utf-8")
GOOD = (ROOT / "samples" / "01_slop.txt").read_text(encoding="utf-8")
BAD = GOOD + "\n\n那是二〇一九年三月的一个下午，周老板的女儿从哈尔滨赶了回来。"


class FakeModelHandler(BaseHTTPRequestHandler):
    calls: list[str] = []
    payloads: list[dict] = []
    lock = threading.Lock()

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        model = payload["model"]
        with self.lock:
            self.calls.append(model)
            self.payloads.append(payload)
        if model == "judge-model":
            content = json.dumps(
                {"claims": [{"claim": "改写保留原文事实", "verdict": "原文蕴含", "reason": "测试判定"}]},
                ensure_ascii=False,
            )
        else:
            content = GOOD if model == "good-model" else BAD
        body = json.dumps(
            {
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        return


class DatasetPipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        FakeModelHandler.calls = []
        FakeModelHandler.payloads = []
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModelHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        FakeModelHandler.calls = []
        FakeModelHandler.payloads = []
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.input_path = self.directory / "sources.jsonl"
        self.input_path.write_text(
            json.dumps({"id": "golden", "text": SOURCE, "metadata": {"split": "test"}}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.database = self.directory / "state.sqlite3"
        self.export = self.directory / "export"
        config = {
            "database": str(self.database),
            "generation": {
                "level": 4,
                "concurrency": 2,
                "timeout_seconds": 5,
                "retries": 0,
                "generators": [
                    {
                        "name": "good",
                        "backend": "openai",
                        "model": "good-model",
                        "base_url": base_url,
                        "key_env": "TEST_MODEL_API_KEY",
                        "candidates_per_source": 1,
                        "max_completion_tokens": 123,
                    },
                    {
                        "name": "fabricated",
                        "backend": "openai",
                        "model": "bad-model",
                        "base_url": base_url,
                        "key_env": "TEST_MODEL_API_KEY",
                        "candidates_per_source": 1,
                    },
                ],
            },
            "judge": {
                "enabled": True,
                "name": "independent-test-judge",
                "backend": "openai",
                "model": "judge-model",
                "base_url": base_url,
                "key_env": "TEST_MODEL_API_KEY",
                "timeout_seconds": 5,
                "retries": 0,
            },
            "selection": {
                "min_density": 10,
                "min_bucket_coverage": 0.8,
                "min_content_word_coverage": 0.7,
                "reject_suspect_added": True,
                "require_judge": None,
            },
            "export": {"directory": str(self.export)},
        }
        self.config_path = self.directory / "config.yaml"
        # JSON 是合法 YAML；这样测试本身不依赖 YAML 字符串转义细节。
        self.config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")

    def tearDown(self):
        self.temporary.cleanup()

    def test_full_pipeline_rejects_fabrication_and_resumes(self):
        arguments = ["run", "--config", str(self.config_path), "--input", str(self.input_path)]
        with patch.dict(os.environ, {"TEST_MODEL_API_KEY": "fake-key"}):
            self.assertEqual(build_dataset.main(arguments), 0)
            first_calls = list(FakeModelHandler.calls)
            self.assertCountEqual(first_calls, ["good-model", "bad-model", "judge-model"])
            good_payload = next(item for item in FakeModelHandler.payloads if item["model"] == "good-model")
            self.assertEqual(good_payload["max_completion_tokens"], 123)
            self.assertNotIn("max_tokens", good_payload)
            self.assertEqual(build_dataset.main(arguments), 0)
        self.assertEqual(FakeModelHandler.calls, first_calls, "断点续跑不应重复调用已经完成的请求")

        dataset = [json.loads(line) for line in (self.export / "dataset.jsonl").read_text(encoding="utf-8").splitlines()]
        rejected = [json.loads(line) for line in (self.export / "rejected.jsonl").read_text(encoding="utf-8").splitlines()]
        manifest = json.loads((self.export / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(len(dataset), 1)
        self.assertEqual(dataset[0]["metadata"]["model"], "good-model")
        self.assertEqual(dataset[0]["metadata"]["slop"]["coverage"], 1.0)
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["model"], "bad-model")
        self.assertIn("meaning_check_failed", rejected[0]["reasons"])
        self.assertEqual(manifest["records"], {"dataset": 1, "rejected": 1})

    def test_dry_run_does_not_write_or_call_api(self):
        result = build_dataset.main(
            ["run", "--config", str(self.config_path), "--input", str(self.input_path), "--dry-run"]
        )
        self.assertEqual(result, 0)
        self.assertFalse(self.database.exists())
        self.assertFalse(self.export.exists())
        self.assertEqual(FakeModelHandler.calls, [])

    def test_stable_ids(self):
        source = source_id("同一段文字")
        generator = {"name": "a", "backend": "openai", "model": "m"}
        self.assertEqual(source, source_id("同一段文字"))
        self.assertEqual(candidate_id(source, generator, 0, "prompt"), candidate_id(source, generator, 0, "prompt"))
        self.assertNotEqual(candidate_id(source, generator, 0, "prompt"), candidate_id(source, generator, 1, "prompt"))

    def test_sample_config_has_four_typical_providers(self):
        config = load_config(ROOT / "samples" / "dataset_config.yaml")
        providers = {
            item["name"]: (item["provider"], item["model"], item["key_env"])
            for item in config["generation"]["generators"]
            if item.get("enabled", True)
        }
        self.assertEqual(set(providers), {"openai-gpt", "deepseek", "doubao", "gemini"})
        self.assertEqual(providers["doubao"][2], "ARK_API_KEY")
        self.assertEqual(providers["gemini"][2], "GEMINI_API_KEY")


if __name__ == "__main__":
    unittest.main()
