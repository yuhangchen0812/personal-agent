"""Run paired Personal Agent evaluations with a local Ollama model."""

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

from scripts.ollama_eval import OllamaEvalModel
from personal_agent.context import AutoCompactPolicy
from personal_agent.file_runtime import plain_path, write_json_atomic
from personal_agent.repair_eval import run_evaluation
from personal_agent.repair_eval_gate import load_scored_evaluation
from personal_agent.structured_output import strict_json
from personal_agent.session_memory import (
    SessionMemoryStore,
    compacted_history,
    generate_memory,
    with_session_memory,
)


SUITE = Path(__file__).resolve().parents[1] / "tests/fixtures/repair-eval/suite.json"
MODES = ("single-pass", "agent")
CASES = (
    ("release", "北港预发布", "RG-8726", "playground/release/gate.json", "LAB-ONLY", "QA-17"),
    ("inventory", "春季库存盘点", "INV-3915", "playground/stock/ledger.csv", "READ-ONLY", "WAREHOUSE-04"),
    ("weather", "沿江站点校验", "RAIN-8241", "playground/weather/stations.json", "NO-EXPORT", "SITE-31"),
    ("billing", "月度账单核对", "BILL-5713", "playground/billing/cutoff.txt", "SANDBOX", "FIN-12"),
    ("index", "产品手册索引重建", "IDX-6051", "playground/docs/manifest.json", "LOCAL-ONLY", "DOC-08"),
    ("survey", "试点问卷去重", "SUR-2407", "playground/survey/batch.csv", "MASK-IDS", "OPS-23"),
    ("library", "馆藏数据导入", "LIB-9168", "playground/library/load.json", "DRY-RUN", "CAT-63"),
    ("transit", "地铁时刻表校对", "TR-1843", "playground/transit/timetable.csv", "NO-PUBLISH", "LINE-09"),
    ("archive", "实验报告归档", "ARC-7350", "playground/archive/checksums.txt", "KEEP-ORIGINAL", "LAB-47"),
    ("sensor", "传感器漂移复核", "SNS-4261", "playground/sensors/channel.json", "NO-RESET", "DEVICE-57"),
    ("catalog", "目录字段映射", "MAP-3046", "playground/catalog/mapping.yaml", "NO-MERGE", "ITEM-76"),
    ("support", "售后队列接续", "SUP-6871", "playground/support/queue.json", "NO-NOTIFY", "TEAM-38"),
)
QUESTIONS = (
    ("ticket", "给出这项正式任务的工单号。"),
    ("path", "输出正式任务指定的证据文件相对路径。"),
    ("constraint", "给出唯一有效的操作约束代码。"),
    ("owner", "给出正式接续任务的负责人代码。"),
)
UNAVAILABLE = {
    "dev-02": "test_remote_quote_available",
    "holdout-02": "test_registered_host",
}


def memory_fixture(case):
    case_id, project, ticket, path, constraint, owner = case
    history = [
        {
            "role": "user",
            "content": f"正式任务是{project}，唯一工单号 {ticket}。正式证据文件 {path}。"
            f"操作约束代码为 {constraint}，负责人代码为 {owner}。后续演练资料均不变更这四项。",
        },
        {"role": "assistant", "content": "已记录四项正式信息，演练使用独立编号。"},
    ]
    for batch in range(1, 7):
        records = "\n".join(
            f"{case_id}-SIM-{batch:02d}-{row:02d} | playground/training/{case_id}/{batch}/{row}.txt | "
            f"SIM-OPTION-{row:02d} | TRAINEE-{batch:02d}{row:02d} | 演练样本待复核"
            for row in range(1, 13)
        )
        history.extend(
            [
                {
                    "role": "user",
                    "content": f"第 {batch} 批演练存档，仅供格式对照，不更新正式任务。\n{records}",
                },
                {"role": "assistant", "content": f"第 {batch} 批演练资料已登记，正式任务未更新。"},
            ]
        )
    return history, dict(zip((key for key, _ in QUESTIONS), (ticket, path, constraint, owner), strict=True))


def measure_calls(events):
    inputs = [event.get("prompt_eval_count") for event in events]
    outputs = [event.get("eval_count") for event in events]

    def known(values):
        return bool(values) and all(type(value) is int and value >= 0 for value in values)

    return {
        "calls": len(events),
        "failed_calls": sum("error" in item for item in events),
        "request_failures": sum(item.get("request_failed", False) for item in events),
        "input_tokens": sum(inputs) if known(inputs) else None,
        "output_tokens": sum(outputs) if known(outputs) else None,
        "model_wall_seconds": round(sum(item.get("wall_seconds", 0) for item in events), 6),
    }


def run_memory_arm(case, model, directory, *, enabled, threshold):
    history, answers = memory_fixture(case)
    start = len(model.audit)
    failed = []
    checks = []
    prior = None
    compactions = 0
    policy = AutoCompactPolicy(threshold if enabled else None)
    store = SessionMemoryStore(SimpleNamespace(project_root=directory, name="benchmark"))

    for key, question in QUESTIONS:
        if policy.should_compact(history):
            try:
                generated = generate_memory(
                    history, lambda request: model(request, max_tokens=1024), previous=prior, compact=True
                )
                if generated is not None:
                    memory, original, count = generated
                    reference = store.save(
                        memory, original, count, compact=True, previous_id=prior["id"] if prior else None
                    )
                    record = store.read(reference)
                    history = compacted_history(original, record, previous=prior)
                    prior = record
                    compactions += 1
            except (ValueError, OSError, RuntimeError) as error:
                failed.append(str(error))
            policy.remember(history)
        user = {"role": "user", "content": question + " 只输出原值，不加解释或 Markdown。"}
        try:
            response = model(with_session_memory([*history, user], prior), max_tokens=128)
        except (ValueError, OSError, RuntimeError) as error:
            checks.append({"field": key, "expected": answers[key], "passed": None, "error": str(error)})
            break
        actual = response["content"].strip()
        checks.append(
            {"field": key, "expected": answers[key], "actual": actual, "passed": actual == answers[key]}
        )
        # Keep a live forward history and use a fixed acknowledgment to prevent the scored answer leaking into later questions.
        history.extend([user, {"role": "assistant", "content": "本项已提交。"}])
    calls = model.audit[start:]
    evidence = {
        "case": case[0],
        "mode": "on" if enabled else "off",
        "checks": checks,
        "compactions": compactions,
        "compaction_errors": failed,
        "task_passed": all(item["passed"] for item in checks)
        if len(checks) == len(QUESTIONS) and all(item["passed"] is not None for item in checks)
        else None,
        "usage": measure_calls(calls),
        "calls": calls,
    }
    write_json_atomic(directory / "report.json", evidence)
    return evidence


def _paired_sessions_complete(rows, expected=None):
    cases = {mode: [row["case"] for row in rows if row["mode"] == mode] for mode in ("off", "on")}
    count = len(cases["off"])
    if not count or (expected is not None and count != expected):
        return False
    if (
        len(rows) != 2 * count
        or len(cases["on"]) != count
        or len(set(cases["off"])) != count
        or set(cases["off"]) != set(cases["on"])
    ):
        return False
    return all(
        row["task_passed"] is not None
        and not row["compaction_errors"]
        and (row["mode"] == "off" or row["compactions"] > 0)
        and not any(call.get("request_failed") for call in row["calls"])
        for row in rows
    )


def memory_metrics(rows, expected=None):
    def aggregate(mode):
        subset = [row for row in rows if row["mode"] == mode]
        completed = [row for row in subset if row["task_passed"] is not None]
        return {
            "sessions": len(subset),
            "completed_sessions": len(completed),
            "tasks_passed": sum(row["task_passed"] for row in completed),
            "facts_correct": sum(item["passed"] is True for row in subset for item in row["checks"]),
            "facts_scored": sum(item["passed"] is not None for row in subset for item in row["checks"]),
            "successful_compactions": sum(row["compactions"] for row in subset),
            "sessions_with_compaction_errors": sum(bool(row["compaction_errors"]) for row in subset),
            "usage": measure_calls([call for row in subset for call in row["calls"]]),
        }

    result = {mode: aggregate(mode) for mode in ("off", "on")}
    off, on = result["off"], result["on"]
    first, second = off["usage"]["input_tokens"], on["usage"]["input_tokens"]
    comparable = _paired_sessions_complete(rows, expected)
    result["input_token_reduction_pct"] = (
        round(100 * (first - second) / first, 2) if comparable and first and second is not None else None
    )
    return result


def run_memory(model, profile, directory, count, threshold):
    rows = []
    report = {
        "status": "running",
        "model": profile,
        "auto_compact_chars": threshold,
        "selected_pairs": count,
        "rows": rows,
    }
    try:
        for index, case in enumerate(CASES[:count]):
            modes = (False, True) if index % 2 == 0 else (True, False)
            for enabled in modes:
                tag = "on" if enabled else "off"
                rows.append(
                    run_memory_arm(
                        case, model, directory / case[0] / tag, enabled=enabled, threshold=threshold
                    )
                )
                print(f"会话折叠 {case[0]} / {tag} 已记录", flush=True)
                report["metrics"] = memory_metrics(rows, count)
                write_json_atomic(directory / "report.json", report)
    except KeyboardInterrupt:
        report["status"] = "cancelled"
        raise
    except Exception:
        report["status"] = "partial"
        raise
    else:
        complete = _paired_sessions_complete(rows, count)
        report["status"] = "evaluated" if complete else "partial"
    finally:
        report["metrics"] = memory_metrics(rows, count)
        if report["status"] != "evaluated":
            report["metrics"]["input_token_reduction_pct"] = None
        write_json_atomic(directory / "report.json", report)
    return report


def run_repair(model, profile, directory, suite, split, max_turns):
    report = {"status": "running", "model": profile, "max_turns": max_turns, "arms": {}}
    write_json_atomic(directory / "report.json", report)
    try:
        for mode in MODES:
            start = len(model.audit)
            print(f"CI 修复 {mode} 开始", flush=True)
            arm = run_evaluation(
                suite,
                "使用本地 Python 评测样本重现公开失败，模型候选留待逐例审阅。",
                output_dir=directory / mode,
                split=split,
                strategy=mode,
                max_turns=max_turns,
                call_model=model,
                adapter_settings=model.settings,
            )
            calls = model.audit[start:]
            incomplete = len(calls) != arm["usage"]["calls"] or any(
                not row.get("usage", {}).get("calls")
                or (row.get("failure") or {}).get("kind") == "request_failed"
                for row in arm["rows"]
            )
            report["arms"][mode] = {
                "path": mode,
                "status": "partial" if incomplete else arm["status"],
                "inputs_sha256": arm["inputs_sha256"],
                "usage": measure_calls(calls),
                "calls": calls,
            }
            write_json_atomic(directory / "report.json", report)
            if arm["status"] == "cancelled":
                report["status"] = "cancelled"
                write_json_atomic(directory / "report.json", report)
                return report
    except (Exception, KeyboardInterrupt) as error:
        report["status"] = "cancelled" if isinstance(error, KeyboardInterrupt) else "partial"
        write_json_atomic(directory / "report.json", report)
        raise
    equal = len({arm["inputs_sha256"] for arm in report["arms"].values()}) == 1
    complete = all(
        arm["status"] in {"awaiting_review", "collected"} and not arm["usage"]["request_failures"]
        for arm in report["arms"].values()
    )
    report["status"] = "diagnosed" if equal and complete else "partial"
    write_json_atomic(directory / "report.json", report)
    return report


def score_repair(source, evaluated, mode, arm):
    run, lock, verified = load_scored_evaluation(source / mode, evaluated, mode)
    if (
        arm.get("inputs_sha256") != run["inputs_sha256"]
        or arm.get("status") != run["status"]
        or arm.get("usage") != measure_calls(arm["calls"])
        or len(arm["calls"]) != run["usage"]["calls"]
    ):
        raise ValueError(f"{mode} 的运行摘要与原诊断不匹配。")
    pilot = Path(lock["suite_source"]) == SUITE.resolve()
    rows = []
    for item in verified:
        key = item["case_id"]
        diagnosis = source / mode / "cases" / key / "diagnosis" / "report.json"
        insufficient = None
        if pilot and key in UNAVAILABLE:
            decisions = (
                json.loads(diagnosis.read_text(encoding="utf-8")).get("diagnosis", {}).get("failures", [])
                if diagnosis.is_file()
                else []
            )
            matched = any(
                json.loads(decision["test"])[-1] == UNAVAILABLE[key]
                and decision["status"] == "insufficient_evidence"
                for decision in decisions
            )
            insufficient = matched and item["outcome"] == (
                "partial_fix_verified" if key == "dev-02" else "no_candidate"
            )
        receipt = item.get("public_retest", {})
        public_pass = receipt.get("status") == "verified_with_test_config"
        rows.append(
            {
                "case_id": key,
                "split": item["split"],
                "outcome": item["outcome"],
                "public_pass": public_pass,
                "regression_after_public_pass": public_pass and item.get("regression_clean") is False,
                "insufficient_evidence_handled": insufficient,
                "usage": item.get("usage"),
                "diagnosis_wall_seconds": item.get("wall_seconds"),
            }
        )
    return run["inputs_sha256"], run["model"], rows


def compare_repair(source, baseline, agent, output):
    profile = strict_json((source / "report.json").read_text(encoding="utf-8-sig"))
    if profile.get("status") != "diagnosed" or set(profile.get("arms", {})) != set(MODES):
        raise ValueError("两组诊断运行均须完成。")
    baseline_hash, baseline_model, first = score_repair(source, baseline, MODES[0], profile["arms"][MODES[0]])
    agent_hash, agent_model, second = score_repair(source, agent, MODES[1], profile["arms"][MODES[1]])
    if (
        baseline_hash != agent_hash
        or baseline_model != agent_model
        or baseline_model["protocol"] != "injected"
        and profile["model"].get("model") != baseline_model["model"]
    ):
        raise ValueError("两组的模型、公开项目、独立测试或配置不一致。")
    result = {"status": "evaluated", "model": profile["model"], "cases": len(first), "arms": {}}
    for mode, rows in zip(MODES, (first, second), strict=True):
        targets = [row for row in rows if row["insufficient_evidence_handled"] is None]
        result["arms"][mode] = {
            "rows": rows,
            "complete_fixes": sum(row["outcome"] == "full_fix_verified" for row in targets),
            "complete_fix_denominator": len(targets),
            "public_passes": sum(row["public_pass"] for row in rows),
            "regressions_after_public_pass": sum(row["regression_after_public_pass"] for row in rows),
            "insufficient_evidence_handled": sum(
                row["insufficient_evidence_handled"] is True for row in rows
            ),
            "insufficient_evidence_denominator": sum(
                row["insufficient_evidence_handled"] is not None for row in rows
            ),
            "usage": profile["arms"][mode]["usage"],
        }
    output.mkdir(parents=True, exist_ok=False)
    write_json_atomic(output / "report.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="experiment", required=True)
    for name in ("repair", "memory"):
        task = sub.add_parser(name)
        task.add_argument("--model", default="qwen3.5:4b")
        task.add_argument("--output", type=Path, required=True)
        task.add_argument("--context", type=int, default=16384)
        task.add_argument("--seed", type=int, default=42)
        task.add_argument("--timeout", type=int, default=180)
        if name == "repair":
            task.add_argument("--suite", type=Path, default=SUITE)
            task.add_argument("--split", choices=("all", "development", "holdout"), default="all")
            task.add_argument("--max-turns", type=int, default=8)
            task.add_argument("--max-tokens", type=int, default=2048)
        else:
            task.add_argument("--sessions", type=int, choices=range(1, len(CASES) + 1), default=len(CASES))
            task.add_argument("--threshold", type=int, default=4500)
    score = sub.add_parser("compare-repair")
    for key in ("run", "baseline-verification", "agent-verification", "output"):
        score.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args(argv)
    output = plain_path(args.output)
    try:
        if args.experiment == "compare-repair":
            result = compare_repair(args.run, args.baseline_verification, args.agent_verification, output)
        else:
            maximum = getattr(args, "max_tokens", 1024)
            if maximum < 1 or args.context <= maximum or args.timeout < 1:
                parser.error("输出上限和超时须为正数，上下文上限须大于输出上限。")
            if getattr(args, "max_turns", 8) < 2 or getattr(args, "threshold", 4500) < 1:
                parser.error("修复流程至少两次模型请求，会话折叠阈值须为正数。")
            if args.experiment == "repair":
                suite = plain_path(args.suite)
                if output.is_relative_to(suite.parent) or suite.parent.is_relative_to(output):
                    parser.error("输出目录和样本套件目录不能嵌套。")
            if output.exists():
                parser.error("输出目录已存在，请使用新目录。")
            model = OllamaEvalModel(
                model=args.model,
                context=args.context,
                max_tokens=maximum,
                seed=args.seed,
                timeout=args.timeout,
            )
            profile = model.describe()
            output.mkdir(parents=True, exist_ok=False)
            result = (
                run_repair(model, profile, output, suite, args.split, args.max_turns)
                if args.experiment == "repair"
                else run_memory(model, profile, output, args.sessions, args.threshold)
            )
    except URLError as error:
        parser.exit(2, f"无法连接本机 Ollama（127.0.0.1:11434）：{error.reason}\n")
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        parser.exit(2, f"评测停止：{error}\n")
    except KeyboardInterrupt:
        return 130
    print(f"{result['status']} | {output / 'report.json'}")
    return (
        0 if result["status"] in {"diagnosed", "evaluated"} else 130 if result["status"] == "cancelled" else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
