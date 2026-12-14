"""Exercise paired scoring with fixed replies and actual snapshot/pytest verification."""

from copy import deepcopy
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts.benchmark_agent import (
    CASES,
    QUESTIONS,
    compare_repair,
    memory_fixture,
    memory_metrics,
    run_memory,
    run_repair,
)
from scripts.ollama_eval import OllamaEvalModel
from tests.support.verify_repair_eval import SUITE, fixed_model, reviews_for
from tests.support.verify_session_memory import memory
from personal_agent.repair_eval import verify_evaluation
from personal_agent.session_memory import MEMORY_PROMPT


class BenchmarkTests(unittest.TestCase):
    def test_paired_repair_shares_inputs_and_counts_verified_outcomes(self):
        fixed = fixed_model(regress=True)

        def model(history, definitions=None, **options):
            if not definitions and any(
                item.get("tool_call_id", "").startswith("prefill-") for item in history
            ):
                ids = {
                    "prefill-1": "run",
                    "prefill-2": "failures",
                    "prefill-3": "file0",
                    "prefill-4": "file1",
                }
                history = [
                    {**item, "tool_call_id": ids[item["tool_call_id"]]} if item["role"] == "tool" else item
                    for item in history
                ]
            model.audit.append({"prompt_eval_count": 2, "eval_count": 1})
            return fixed(history, definitions, **options)

        model.audit = []
        model.settings = None
        with TemporaryDirectory(prefix="benchmark-repair-") as temp:
            root = Path(temp).resolve()
            source = root / "diagnosis"
            result = run_repair(model, {"model": "fixed"}, source, SUITE, "all", 4)
            self.assertEqual(result["status"], "diagnosed", result)
            for mode, expected_calls in (("single-pass", 4), ("agent", 16)):
                directory = source / mode
                report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
                self.assertEqual(report["usage"]["calls"], expected_calls)
                reviews = root / (mode + ".json")
                self.assertEqual(len(reviews_for(report, reviews)), 3, report)
                verified = verify_evaluation(directory, reviews, output_dir=root / mode)
                self.assertEqual(verified["status"], "evaluated", verified)
            result = compare_repair(source, root / "single-pass", root / "agent", root / "comparison")
            verified_path = root / "agent/report.json"
            original = json.loads(verified_path.read_text(encoding="utf-8"))
            for change in ("missing", "duplicate", "reordered", "outcome", "strategy"):
                with self.subTest(change=change):
                    tampered = deepcopy(original)
                    rows = tampered["rows"]
                    if change == "missing":
                        rows.pop()
                    elif change == "duplicate":
                        rows[-1] = rows[0]
                    elif change == "reordered":
                        rows.reverse()
                    elif change == "outcome":
                        next(row for row in rows if row["outcome"] == "regression_detected")["outcome"] = (
                            "full_fix_verified"
                        )
                    else:
                        tampered["strategy"] = "single-pass"
                    verified_path.write_text(json.dumps(tampered), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        compare_repair(source, root / "single-pass", root / "agent", root / change)
                    self.assertFalse((root / change).exists())
            for arm in result["arms"].values():
                self.assertEqual((arm["complete_fixes"], arm["complete_fix_denominator"]), (1, 2))
                self.assertEqual(arm["regressions_after_public_pass"], 1)
                self.assertEqual(arm["insufficient_evidence_handled"], 2)

    def test_memory_comparison_scores_exact_answers_and_includes_summary_cost(self):
        _, answers = memory_fixture(CASES[0])
        values = {question: answers[key] for key, question in QUESTIONS}

        def model(messages, *, max_tokens):
            summary = messages[0]["content"] == MEMORY_PROMPT
            retained = "<session_memory>" in messages[-1]["content"]
            model.audit.append(
                {"prompt_eval_count": 60 if summary else 20 if retained else 100, "eval_count": 5}
            )
            value = (
                values[messages[-1]["content"].split(" 只输出")[0]]
                if not summary
                else json.dumps(memory(), ensure_ascii=False)
            )
            return {"role": "assistant", "content": value}

        model.audit = []
        with TemporaryDirectory(prefix="benchmark-memory-") as temp:
            report = run_memory(model, {"model": "fixed"}, Path(temp).resolve(), 1, 4500)
        self.assertEqual(report["status"], "evaluated")
        off, on = (report["metrics"][key] for key in ("off", "on"))
        self.assertEqual((off["tasks_passed"], on["tasks_passed"]), (1, 1))
        self.assertEqual(off["usage"]["input_tokens"], 400)
        self.assertEqual(on["successful_compactions"], 1)
        self.assertEqual(on["usage"]["input_tokens"], 140)
        self.assertEqual(report["metrics"]["input_token_reduction_pct"], 65)

    def test_ollama_round_trips_tool_messages_and_counts_reported_tokens(self):
        model = OllamaEvalModel(model="fixed", context=16384, max_tokens=256, seed=42, timeout=1)
        messages = [{"role": "user", "content": "read"}]
        tools = [
            {"name": "read_file", "description": "Read", "input_schema": {"type": "object", "properties": {}}}
        ]
        first = {
            "done": True,
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "read_file", "arguments": {"file_path": "source.py"}}}],
            },
            "prompt_eval_count": 15,
            "eval_count": 5,
        }
        second = {
            "done": True,
            "message": {"role": "assistant", "content": "{}"},
            "prompt_eval_count": 21,
            "eval_count": 2,
        }
        usage = []
        with patch.object(model, "request", side_effect=[first, second]) as request:
            reply = model(messages, tools, on_usage=usage.append)
            tool = {"role": "tool", "tool_call_id": reply["tool_calls"][0]["id"], "content": "evidence"}
            schema = {"type": "object"}
            self.assertEqual(
                model([*messages, reply, tool], response_schema=schema, on_usage=usage.append)["content"],
                "{}",
            )
        payload = request.call_args.args[1]
        self.assertEqual(payload["format"], schema)
        self.assertNotIn("tools", payload)
        self.assertEqual(
            payload["messages"][-1], {"role": "tool", "tool_name": "read_file", "content": "evidence"}
        )
        self.assertEqual(
            payload["messages"][-2]["tool_calls"][0]["function"]["arguments"], {"file_path": "source.py"}
        )
        self.assertEqual(usage[-1], {"prompt_tokens": 21, "completion_tokens": 2, "total_tokens": 23})

    def test_invalid_ollama_payload_cannot_look_like_a_completed_answer(self):
        model = OllamaEvalModel(model="fixed", context=16384, max_tokens=256, seed=42, timeout=1)
        for calls in (None, {}, [{"function": {"name": "read_file", "arguments": []}}]):
            response = {"done": True, "message": {"role": "assistant", "content": "ok", "tool_calls": calls}}
            with self.subTest(calls=calls), patch.object(model, "request", return_value=response):
                with self.assertRaises(ValueError):
                    model([{"role": "user", "content": "test"}])
                self.assertIn("error", model.audit[-1])

    def test_memory_run_requires_successful_compaction(self):
        def model(messages, *, max_tokens):
            model.audit.append({"prompt_eval_count": 10, "eval_count": 1})
            return {"role": "assistant", "content": "not-json"}

        for threshold in (4500, 999999):
            with self.subTest(threshold=threshold), TemporaryDirectory() as temp:
                model.audit = []
                report = run_memory(model, {}, Path(temp).resolve(), 1, threshold)
                self.assertEqual(report["status"], "partial")
                self.assertIsNone(report["metrics"]["input_token_reduction_pct"])

    def test_memory_rejects_unpaired_sessions(self):
        arm = {
            "case": "release",
            "task_passed": True,
            "checks": [],
            "compactions": 1,
            "compaction_errors": [],
            "calls": [{"prompt_eval_count": 10, "eval_count": 1}],
        }
        left = {**arm, "mode": "off", "compactions": 0}
        right = {**arm, "mode": "on"}
        for rows in ([left, {**right, "case": "another"}], [left, right, left, right]):
            self.assertIsNone(memory_metrics(rows)["input_token_reduction_pct"])
