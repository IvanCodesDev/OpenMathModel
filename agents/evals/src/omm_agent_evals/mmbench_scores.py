"""Source-bound solutions, four MM-Bench evaluations, and paired comparisons."""

from __future__ import annotations

import ast
import json
import re
import tempfile
from pathlib import Path
from statistics import mean

from .mmbench_data import Benchmark, Case, canonical, receipt_lock, sha256, write_json

# The upstream loader passes only taskN objects to the four prompt generators.
DIMENSIONS = {
    "analysis_evaluation": ("generate_problem_analysis_prompt", "task_description"),
    "modeling_rigorousness_evaluation": ("generate_modeling_rigorousness_prompt", "task_analysis"),
    "practicality_and_scientificity_evaluation": (
        "generate_practicality_and_scientificity_prompt",
        "mathematical_modeling_process",
    ),
    "result_and_bias_analysis_evaluation": (
        "generate_result_and_bias_analysis_prompt",
        "subtask_outcome_analysis",
    ),
}
PUBLIC_SOLUTIONS = {"2024_C": "example1.json", "2024_D": "example2.json"}


def _check_solution(case: Case, solution: dict) -> None:
    if (
        solution.get("problem_background") != case.fields["background"]
        or solution.get("problem_requirement") != case.fields["problem_requirement"]
    ):
        raise ValueError("Solution background and requirements do not match the pinned problem")
    tasks = solution.get("tasks")
    if not isinstance(tasks, list) or not tasks or not all(isinstance(t, dict) for t in tasks):
        raise ValueError("An MM-Bench solution must contain at least one task")
    for task in tasks:
        for _, field in DIMENSIONS.values():
            value = task.get(
                field, task.get("answer", "") if field == "subtask_outcome_analysis" else ""
            )
            if not isinstance(value, str):
                raise ValueError(f"Invalid solution task field: {field}")


def save_solution(case: Case, folder: Path, solution: dict, provenance: dict) -> dict:
    _check_solution(case, solution)
    folder.parent.mkdir(parents=True, exist_ok=True)
    receipt = {
        "case": case.identity(),
        "solution_sha256": sha256(canonical(solution)),
        "source": provenance,
    }
    if folder.exists():
        _, recorded = read_solution(case, folder)
        if recorded != receipt:
            raise ValueError("Output directory contains another solution or version")
        return receipt
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        staged = Path(tmp) / "solution"
        staged.mkdir()
        write_json(staged / "solution.json", solution)
        write_json(staged / "source.json", receipt)
        staged.rename(folder)
    return receipt


def read_solution(case: Case, folder: Path, *, bench: Benchmark | None = None) -> tuple[dict, dict]:
    solution = json.loads((folder / "solution.json").read_bytes())
    receipt = json.loads((folder / "source.json").read_bytes())
    _check_solution(case, solution)
    if receipt["case"] != case.identity() or receipt["solution_sha256"] != sha256(
        canonical(solution)
    ):
        raise ValueError("Solution contents or problem identity changed")
    if bench is not None and receipt["source"].get("origin") == "upstream_example":
        example = PUBLIC_SOLUTIONS.get(case.id)
        if example is None:
            raise ValueError("No public baseline exists for this case")
        file = bench.files["MMBench/example_solution/" + example]
        data = bench.read(file)
        if (
            json.loads(data) != solution
            or receipt["source"].get("git_blob") != file.blob
            or receipt["source"].get("sha256") != sha256(data)
        ):
            raise ValueError("Baseline differs from the published example solution")
    return solution, receipt


def public_solution(bench: Benchmark, case: Case, folder: Path) -> dict:
    if case.id not in PUBLIC_SOLUTIONS:
        raise ValueError("This pinned release provides example solutions for 2024_C and 2024_D")
    source = bench.files["MMBench/example_solution/" + PUBLIC_SOLUTIONS[case.id]]
    data = bench.read(source)
    return save_solution(
        case,
        folder,
        json.loads(data),
        {
            "origin": "upstream_example",
            "path": source.path,
            "git_blob": source.blob,
            "sha256": sha256(data),
        },
    )


def prompts(bench: Benchmark, solution: dict) -> dict[str, str]:
    """Read pinned prompt literals as data. No code from the upstream repository is executed."""
    source = bench.read(bench.files["MMBench/evaluation/prompts.py"])
    functions = {
        node.name: node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)
    }
    result = {}
    for dimension, (function, field) in DIMENSIONS.items():
        parts = []
        for i, task in enumerate(solution["tasks"], start=1):
            value = task.get(
                field, task.get("answer", "") if field == "subtask_outcome_analysis" else ""
            ).strip()
            parts.append(f"**Task {i}**: {value or 'No task analysis content.'}")
        variables = {
            "background": "None",
            "requirements": "[]",
            "all_task_analyses": "\n\n".join(parts),
        }
        (template,) = [
            node.value
            for node in functions[function].body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "prompt" for t in node.targets)
        ]
        content = []
        for token in template.values:
            if isinstance(token, ast.Constant) and isinstance(token.value, str):
                content.append(token.value)
            elif isinstance(token, ast.FormattedValue) and isinstance(token.value, ast.Name):
                content.append(variables[token.value.id])
            else:
                raise ValueError("Unsupported upstream prompt template")
        result[dimension] = "".join(content).strip()
    return result


def criteria(response: str) -> list[dict]:
    # The published judge discards continuations past its end marker or a second question.
    response = re.split(r"end\s+of\s+answer\.", response, maxsplit=1, flags=re.IGNORECASE)[0]
    questions = list(re.finditer(r"Question:", response))
    if len(questions) >= 2:
        response = response[: questions[1].start()]
    tags = re.findall(r"<(reason|score)>(.*?)</\1>", response, re.DOTALL)
    if [name for name, _ in tags] != ["reason", "score", "reason", "score"]:
        raise ValueError("Expected one reason and one score for each of the two criteria")
    values = []
    for pos in (0, 2):
        reason, score = tags[pos][1].strip(), tags[pos + 1][1].strip()
        if not reason or not re.fullmatch(r"(?:[1-9]|10)", score):
            raise ValueError("Each criterion requires a reason and an integer from 1 to 10")
        values.append({"reason": reason, "score": int(score)})
    return values


def _checked_result(item: dict, prompt: str) -> None:
    if (
        item["prompt_sha256"] != sha256(prompt.encode())
        or item["criteria"] != criteria(item["response"])
        or not item["model"]
    ):
        raise ValueError("Stored judgment does not match its prompt or raw response")


def evaluate(bench: Benchmark, case: Case, folder: Path, judge: dict, complete) -> dict:
    """Persist each completed dimension so an interrupted paid evaluation can resume."""
    with receipt_lock(folder / ".judgment.lock"):
        return _evaluate(bench, case, folder, judge, complete)


def _evaluate(bench, case, folder, judge, complete):
    solution, source = read_solution(case, folder, bench=bench)
    binding = {"source_sha256": sha256(canonical(source)), "case": case.identity(), "judge": judge}
    destination = folder / "judgment.json"
    progress = folder / "judging.json"
    path = destination if destination.exists() else progress
    report = json.loads(path.read_bytes()) if path.exists() else {**binding, "dimensions": {}}
    if any(report.get(k) != v for k, v in binding.items()):
        raise ValueError(
            "Judging configuration or solution changed; use a separate result directory"
        )
    items = report["dimensions"]
    if items.keys() - DIMENSIONS.keys() or (
        destination.exists() and items.keys() != DIMENSIONS.keys()
    ):
        raise ValueError("Unexpected or incomplete set of saved judgments")
    for key, prompt in prompts(bench, solution).items():
        if key in items:
            _checked_result(items[key], prompt)
            continue
        raw, model, usage = complete(prompt)
        if any(saved["model"] != model for saved in items.values()):
            raise ValueError("Judge changed resolved model; completed dimensions were retained")
        item = {
            "prompt_sha256": sha256(prompt.encode()),
            "model": model,
            "usage": usage,
            "response": raw,
            "criteria": criteria(raw),
        }
        _checked_result(item, prompt)
        items[key] = item
        write_json(progress, report)
    if len({item["model"] for item in items.values()}) != 1:
        raise ValueError("The judge returned different model versions across dimensions")
    write_json(destination, report)
    progress.unlink(missing_ok=True)
    return report


def _load_judgments(bench: Benchmark, root: Path, expected: set[str]) -> dict:
    found = {}
    if not root.is_dir():
        raise ValueError(f"Missing result directory: {root}")
    for path in sorted(root.rglob("judgment.json")):
        report = json.loads(path.read_bytes())
        case_id = report["case"]["case_id"]
        if case_id not in expected:
            continue
        case = bench.case(case_id)
        solution, source = read_solution(case, path.parent, bench=bench)
        if (
            case_id in found
            or report["case"] != case.identity()
            or report["source_sha256"] != sha256(canonical(source))
            or report["dimensions"].keys() != DIMENSIONS.keys()
        ):
            raise ValueError(f"Duplicate, unbound or incomplete judgments for {case_id}")
        for key, prompt in prompts(bench, solution).items():
            _checked_result(report["dimensions"][key], prompt)
        found[case_id] = report, source
    return found


def compare(
    bench: Benchmark,
    candidate: Path,
    baseline: Path,
    cases: list[str],
    *,
    require_complete: bool = False,
) -> dict:
    expected = set(cases)
    if not expected or expected - set(bench.case_ids()) or len(expected) != len(cases):
        raise ValueError("Select unique cases from the pinned inventory")
    left = _load_judgments(bench, candidate, expected)
    right = _load_judgments(bench, baseline, expected)
    paired = sorted(left.keys() & right.keys())
    if not paired or (require_complete and set(paired) != expected):
        raise ValueError(
            f"Only {len(paired)} of {len(expected)} requested cases have paired judgments"
        )
    conditions = set()
    rows = []
    for cid in paired:
        values = {}
        for side, batch in (("candidate", left), ("baseline", right)):
            report, source = batch[cid]
            model_names = {d["model"] for d in report["dimensions"].values()}
            if len(model_names) != 1:
                raise ValueError(f"Judge model changed within {cid}")
            conditions.add(
                canonical({"judge": report["judge"], "resolved_model": model_names.pop()})
            )
            values[side] = {
                "solution_sha256": source["solution_sha256"],
                "origin": source["source"]["origin"],
                "source_sha256": report["source_sha256"],
                "run_id": source["source"].get("run_id"),
                "solver_models": sorted(source["source"].get("llm", {}).get("by_model", {})),
                "max_model_calls": source["source"].get("max_model_calls"),
                "model_calls": source["source"].get("llm", {}).get("calls"),
                "model_responses": source["source"].get("model_responses"),
                "scores": {
                    k: mean(c["score"] for c in v["criteria"])
                    for k, v in report["dimensions"].items()
                },
            }
        if left[cid][1] == right[cid][1]:
            raise ValueError(f"Candidate and baseline are the same recorded submission: {cid}")
        rows.append({"case": cid, **values})
    if len(conditions) != 1:
        raise ValueError("Model, provider or evaluation settings differ across comparison groups")
    summaries = {}
    for key in DIMENSIONS:
        a = mean(row["candidate"]["scores"][key] for row in rows)
        b = mean(row["baseline"]["scores"][key] for row in rows)
        summaries[key] = {"candidate": a, "baseline": b, "difference": a - b}
    return {
        "revision": bench.case(paired[0]).identity()["revision"],
        "protocol": json.loads(conditions.pop()),
        "expected": len(expected),
        "paired": len(rows),
        "missing_candidate": sorted(expected - left.keys()),
        "missing_baseline": sorted(expected - right.keys()),
        "dimensions": summaries,
        "includes_scripted_solution": any(
            row[side]["model_responses"] == "scripted integration fixture"
            for row in rows
            for side in ("candidate", "baseline")
        ),
        "cases": rows,
    }


def markdown(report: dict) -> str:
    lines = [
        "# MM-Bench 同题对比",
        "",
    ]
    if report["includes_scripted_solution"]:
        lines.extend(["本次包含固定模型回复的集成样例。分数仅用于验证评分流程。", ""])
    lines += [
        f"已配对 {report['paired']} / {report['expected']} 题。",
        f"裁判模型为 {report['protocol']['resolved_model']}。",
        "",
        "| 维度 | 候选 | 基线 | 配对差值 |",
        "| --- | ---: | ---: | ---: |",
    ]
    labels = ("问题分析", "建模严谨性", "实用性与科学性", "结果与偏差分析")
    for key, label in zip(DIMENSIONS, labels, strict=True):
        row = report["dimensions"][key]
        lines.append(
            f"| {label} | {row['candidate']:.2f} | {row['baseline']:.2f} "
            f"| {row['difference']:+.2f} |"
        )
    budgeted = [row for row in report.get("cases", []) if row["candidate"].get("max_model_calls") is not None]
    if budgeted:
        lines.extend(["", "| 赛题 | 候选运行 | 已用模型调用 | 登记上限 |", "| --- | --- | ---: | ---: |"])
        for row in budgeted:
            candidate = row["candidate"]
            calls = candidate.get("model_calls")
            lines.append(f"| {row['case']} | {candidate.get('run_id') or '未记录'} "
                         f"| {calls if calls is not None else '未记录'} | {candidate['max_model_calls']} |")
    for key, label in (("missing_candidate", "候选缺评"), ("missing_baseline", "基线缺评")):
        if report[key]:
            lines.extend(["", f"{label}共 {len(report[key])} 题", "", ", ".join(report[key])])
    return "\n".join(lines) + "\n"
