"""Reviewer 静态检查：沙盒脚本先过一遍不烧模型的确定性检查，再给审稿人（§8.4，H4 待做项）。

生成者-评审者环今天是「复跑核对指标 + 独立审稿人判读」。审稿人是模型，判「这段代码有没有
联网 / 有没有固定种子 / 读了哪些文件」这种事实既慢又不稳；这里用 ``ast`` 把机器能判的事实
判掉：**阻断项**（危险调用、联网、无种子随机、绝对路径 / 越界路径、语法错误）不等审稿人，
直接作为一条驳回意见回沙盒修复波；**提示项**（读写不在白名单前缀、未用的 import、伪指标行）
只进审稿材料供参考。规则与严重度写死在表里，三个沙盒消费方（清洗 / 实验 / 检验）各带自己的
读写白名单 profile。

规则只有 Python ``ast`` 版：实现语言不是 python 时（§7.4 多语言 Runner），``run_static_checks``
返回一条 ``not_run`` 信息项而不是空列表——空列表在材料里读作「0 项发现」，那是「查过了没问题」，
和「没查」是两件事（R-C 纪律：如实标未执行，不装作查过）。阻断逻辑对它免疫（severity=info）。
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .holdout_checks import holdout_leaks
from .rate_checks import filtered_rate_denominator

__all__ = [
    "CLEANING_STATIC_PROFILE",
    "EXPERIMENT_STATIC_PROFILE",
    "NOT_RUN_RULE",
    "PAPER_FIGURE_STATIC_PROFILE",
    "SCORE_BLOCKERS",
    "STATIC_CHECK_LANGUAGES",
    "STATIC_RULES",
    "VALIDATION_STATIC_PROFILE",
    "StaticCheckProfile",
    "major_static_feedback",
    "run_static_checks",
    "static_checks_not_run",
    "static_material",
    "with_figure_rules",
]

#: 有静态检查规则的实现语言（契约小写标识）。R / MATLAB 的规则随 H7
#: 各语言 Runner 落地再补；在此之前对它们如实报「未执行」。
STATIC_CHECK_LANGUAGES: frozenset[str] = frozenset({"python"})

#: 「未执行」信息项的规则 id：进材料与节点输出，不进阻断、不算发现。
NOT_RUN_RULE = "not_run"
SCORE_BLOCKERS = frozenset({"holdout_leakage", "empty_sample_score", "literal_cv_scores"})

#: 规则表：id → (严重度, 一句话说明)。major = 阻断（回沙盒修复），minor = 提示（进审稿材料），
#: info = 说明（既不阻断也不是问题）。
STATIC_RULES: dict[str, tuple[str, str]] = {
    NOT_RUN_RULE: ("info", "静态检查未执行"),
    "syntax_error": ("major", "脚本无法解析"),
    "holdout_leakage": ("major", "评分样本进入拟合、基线估计或重采样，或实测值直接充当预测"),
    "empty_sample_score": ("major", "没有有效观测时将误差写成零"),
    "literal_cv_scores": ("major", "输出的交叉验证误差和基线误差均为字面常数"),
    "constant_check_verdict": ("major", "检验函数把随实测值变化的通过状态写成了常量"),
    "single_sample_score": ("minor", "误差调用只接收一对观测"),
    "unused_input_table": ("minor", "已读取的输入表变量在脚本中没有被引用"),
    "filtered_rate_denominator": ("major", "分母提前按分子条件筛选，非空时比例恒为 1"),
    "observation_fallback": ("minor", "读取实测值时使用替代值"),
    "banned_call": ("major", "调用了沙盒禁止的能力（子进程 / 动态执行 / 交互输入 / 删文件）"),
    "network": ("major", "导入或调用了联网库（沙盒不联网，结果不可复现也不可审）"),
    "no_seed": ("major", "使用了随机性却没有固定种子（任务卡要求 random_seed）"),
    "abs_path": ("major", "文件路径用了绝对路径或 .. 越界（只准在工作区内相对读写）"),
    "read_outside_whitelist": ("minor", "读取的文件不在任务卡数据清单 / 允许前缀内"),
    "write_outside_whitelist": ("minor", "写出的文件不在允许前缀内"),
    "unused_import": ("minor", "导入了但从未使用的模块"),
    "fake_metrics_line": ("minor", "打印了 OMM_ 开头但不是 OMM_METRICS_JSON 标记行的内容（易被误当指标）"),
    # 出图规则（借鉴 nature-figure 的确定性预检口径；只在脚本真的画图时启用）
    "plot_show": ("major", "出图脚本调用了 show()（沙盒无显示，GUI 后端会挂到超时；只准 savefig）"),
    "interactive_backend": ("major", "matplotlib.use 选了交互式后端（沙盒只准 Agg / svg / pdf 等无头后端）"),
    "low_dpi": ("minor", "位图分辨率不足论文级（savefig 未设 dpi 或 dpi < 200；论文级 300）"),
    "rainbow_colormap": ("minor", "用了彩虹类色标（jet / rainbow / hsv…），感知不均匀且色盲不可读；连续量用 viridis / cividis"),
    "tiny_font": ("minor", "字号小于 6 pt，最终尺寸下不可读（论文级 ≥ 7 pt）"),
    "missing_axis_labels": ("minor", "出图脚本没有任何坐标轴标签调用（xlabel / ylabel / set_xlabel / set(xlabel=…)）"),
    "no_uncertainty": ("minor", "脚本用了随机性且出图，却没有误差棒 / 误差带调用；多次随机运行的均值须画出离散度并在图注说明定义"),
}

#: 出图规则的启用条件：profile 打开 ``figure_rules`` 且脚本真的画图（导入绘图库或调用 savefig）。
#: 四个内置 profile 暂未打开——打开即改变实验 / 检验 / 补图三方审稿材料里「静态检查：0 项发现」
#: 的口径与既有节点用例的夹具脚本，随出图规范模板一起在接线刀统一切换（`with_figure_rules`）。
_PLOT_MODULES = {"matplotlib", "seaborn", "plotnine"}
#: 允许的无头后端（matplotlib.use 的参数，大小写不敏感）。
_HEADLESS_BACKENDS = {"agg", "svg", "pdf", "ps", "cairo", "pgf", "template"}
#: 彩虹 / 感知不均匀色标名（matplotlib 名称，大小写不敏感，含 _r 反转版）。
_RAINBOW_CMAPS = {"jet", "rainbow", "hsv", "gist_rainbow", "gist_ncar", "nipy_spectral", "turbo"}
#: 论文级位图分辨率下限（低于它记提示）。
_MIN_DPI = 200
#: 文字下限（pt）。
_MIN_FONT_PT = 6
#: 轴标签调用；`ax.set(xlabel=…)` 另以关键字判定。
_AXIS_LABEL_CALLS = {"xlabel", "ylabel", "set_xlabel", "set_ylabel"}
#: 不需要坐标轴标签的图型（热力图 / 图像 / 表格）：出现即不查轴标签。
_LABEL_FREE_PLOTS = {"imshow", "matshow", "heatmap", "table", "pie", "clustermap", "pcolormesh"}
#: 不确定性编码调用与关键字。
_UNCERTAINTY_CALLS = {"errorbar", "fill_between", "fill_betweenx", "boxplot", "violinplot", "bxp"}
_UNCERTAINTY_KWARGS = {"yerr", "xerr", "ci", "errorbar", "err_style"}

#: 危险调用：模块.函数 或 内建名。
_BANNED_ATTRIBUTES = {
    ("subprocess", "run"), ("subprocess", "Popen"), ("subprocess", "call"), ("subprocess", "check_output"),
    ("subprocess", "check_call"), ("os", "system"), ("os", "popen"), ("os", "remove"), ("os", "unlink"),
    ("os", "rmdir"), ("os", "removedirs"), ("shutil", "rmtree"), ("os", "execv"), ("os", "execvp"),
    ("os", "spawn"), ("os", "kill"), ("ctypes", "CDLL"),
}
_BANNED_BUILTINS = {"eval", "exec", "compile", "__import__", "input", "breakpoint"}
_BANNED_MODULES = {"subprocess", "ctypes", "pty", "multiprocessing"}
_NETWORK_MODULES = {
    "socket", "urllib", "urllib3", "requests", "httpx", "http", "ftplib", "smtplib", "aiohttp",
    "websocket", "websockets", "paramiko", "telnetlib", "xmlrpc",
}
#: 随机性来源（模块级导入或属性调用）与种子调用。
_RANDOM_MODULES = {"random", "secrets"}
_RANDOM_ATTRIBUTE_ROOTS = {"random", "np", "numpy", "torch", "jax", "scipy"}
_RANDOM_ATTRIBUTES = {
    "random", "rand", "randn", "randint", "choice", "shuffle", "permutation", "normal", "uniform",
    "sample", "randrange", "gauss", "binomial", "poisson", "exponential", "default_rng", "RandomState",
    "manual_seed", "seed",
}
_SEED_CALLS = {"seed", "manual_seed", "default_rng", "RandomState", "Generator", "PCG64", "SeedSequence"}
_SEED_KWARGS = {"random_state", "seed", "random_seed", "rng"}
#: 读 / 写文件的调用：函数名 → 路径参数位置（第一个位置参数）。
_READ_CALLS = {
    "open", "read_csv", "read_excel", "read_json", "read_parquet", "read_table", "loadtxt", "genfromtxt",
    "load", "read_text", "read_bytes", "imread", "load_workbook",
}
_WRITE_CALLS = {"to_csv", "to_excel", "to_json", "to_parquet", "savefig", "save", "savetxt", "write_text", "write_bytes", "imsave"}
_WRITE_MODES = re.compile(r"^[wax]")
#: 标记行前缀：只有这一种是节点解析的指标行。
_METRICS_LINE_PREFIX = "OMM_METRICS_JSON:"
_MATERIAL_LIMIT = 12


@dataclass(frozen=True)
class StaticCheckProfile:
    """某个沙盒消费方的静态检查口径：允许读 / 写的相对路径前缀（空 = 不查该项）、是否要求种子。"""

    name: str
    allowed_read_prefixes: tuple[str, ...] = ()
    allowed_write_prefixes: tuple[str, ...] = ()
    require_seed: bool = True
    #: 消费方额外允许读的具体文件（如检验阶段读实验脚本）。
    allowed_read_files: tuple[str, ...] = field(default=())
    #: 是否启用出图规则（论文级图件预检：show / 交互后端阻断，dpi / 色标 / 字号 / 轴标签 /
    #: 不确定性提示）。缺省关，见 ``with_figure_rules``。
    figure_rules: bool = False
    #: 检查显式固定的训练 / 测试分区是否混入拟合；不替代独立审稿。
    holdout_rules: bool = False
    #: 仅匹配交付约定中的具体文件，不扩展到同目录的其他表。
    allowed_write_files: tuple[str, ...] = ()


#: 清洗：读任务卡数据文件（data/），写 cleaned/ 与探索性图件 figures/。
CLEANING_STATIC_PROFILE = StaticCheckProfile(
    name="data_cleaning",
    allowed_read_prefixes=("data/", "cleaned/"),
    allowed_write_prefixes=("cleaned/", "figures/"),
)
#: 实验：读 data/ 与 cleaned/，写结果表 / 指标 / 图件（工作区根下的 results*、metrics* 也算）。
EXPERIMENT_STATIC_PROFILE = StaticCheckProfile(
    name="experiment",
    holdout_rules=True,
    allowed_read_prefixes=("data/", "cleaned/", "results", "metrics", "figures/", "outputs/"),
    allowed_write_prefixes=("results", "metrics", "predictions.csv", "figures/", "outputs/"),
)
#: 检验：在实验的基础上可读实验脚本与结果，写 validation/ 与图件。
VALIDATION_STATIC_PROFILE = StaticCheckProfile(
    name="validating",
    holdout_rules=True,
    allowed_read_prefixes=("data/", "cleaned/", "results", "metrics", "figures/", "outputs/", "validation/"),
    allowed_write_prefixes=("validation/", "figures/", "results", "outputs/"),
    allowed_read_files=("experiment.py", "predictions.csv"),
)
#: 论文补图：只读上游数据 / 指标 / 检验表，只写 figures/（含修复波的 figures/rev*/）；画图不该有随机性。
PAPER_FIGURE_STATIC_PROFILE = StaticCheckProfile(
    name="paper_figures",
    allowed_read_prefixes=("data/", "cleaned/", "results", "metrics", "validation/", "outputs/"),
    allowed_write_prefixes=("figures/",),
    allowed_read_files=("predictions.csv",),
)


def with_figure_rules(profile: StaticCheckProfile, enabled: bool = True) -> StaticCheckProfile:
    """同一 profile 打开 / 关闭出图规则的副本（装配方或接线刀按消费方切换，不改内置常量）。"""
    return replace(profile, figure_rules=enabled)


def _finding(rule: str, location: int | None, detail: str) -> dict[str, Any]:
    severity, _ = STATIC_RULES[rule]
    return {
        "id": rule,
        "severity": severity,
        "rule": STATIC_RULES[rule][1],
        "location": f"第 {location} 行" if location else "",
        "detail": detail,
    }


def _dotted(node: ast.AST) -> str:
    """``np.random.seed`` → ``"np.random.seed"``；非属性链给空串。"""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def _is_path_violation(literal: str) -> bool:
    text = literal.replace("\\", "/")
    return bool(re.match(r"^(?:[A-Za-z]:/|/|~)", text)) or "/../" in f"/{text}/" or text.startswith("../")


def _within(literal: str, prefixes: Iterable[str], files: Iterable[str] = ()) -> bool:
    text = literal.replace("\\", "/").lstrip("./")
    return text in set(files) or any(text.startswith(prefix) for prefix in prefixes)


def _literal_arg(call: ast.Call, index: int = 0) -> tuple[str, ast.AST] | None:
    arg = call.args[index] if len(call.args) > index else None
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value, arg
    return None


def _open_mode(call: ast.Call) -> str:
    if len(call.args) > 1 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
        return call.args[1].value
    for keyword in call.keywords:
        if keyword.arg == "mode" and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
            return keyword.value.value
    return "r"


def _not_run_finding(language: str) -> dict[str, Any]:
    return _finding(
        NOT_RUN_RULE,
        None,
        f"实现语言 {language} 尚无静态检查规则（当前只有 Python ast 规则）；本项未执行，不代表通过",
    )


def static_checks_not_run(findings: Sequence[Mapping[str, Any]] | None) -> str | None:
    """发现列表里若带「未执行」信息项，返回其说明；否则 None（材料 / 展示据此分流）。"""
    for item in findings or ():
        if item.get("id") == NOT_RUN_RULE:
            return str(item.get("detail") or STATIC_RULES[NOT_RUN_RULE][1])
    return None


def _boolean_selector(value: ast.expr, roots: dict[str, str]) -> bool:
    if isinstance(value, ast.BinOp) and isinstance(value.op, (ast.BitAnd, ast.BitOr)):
        return _boolean_selector(value.left, roots) and _boolean_selector(value.right, roots)
    if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.Invert):
        return _boolean_selector(value.operand, roots)
    if isinstance(value, ast.Call):
        module, _, name = _dotted(value.func).partition(".")
        return roots.get(module) == "numpy" and name in {"isnan", "isfinite", "isinf"}
    return isinstance(value, ast.Compare)


def _empty_sample_scores(tree: ast.Module, aliases: set[str], roots: dict[str, str]) -> list[dict[str, Any]]:
    """Match a scored sample count guard and the same score's literal zero fallback."""
    findings = []
    previous_statement: dict[ast.If, ast.AST] = {}
    for node in ast.walk(tree):
        for _, block in ast.iter_fields(node):
            if isinstance(block, list):
                previous_statement.update((b, a) for a, b in zip(block, block[1:]) if isinstance(b, ast.If))
    for branch in ast.walk(tree):
        if not isinstance(branch, ast.If) or not branch.orelse:
            continue
        fallback = [stmt for stmt in branch.orelse if not (
            isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) and _dotted(stmt.value.func) == "print"
        )]
        if len(fallback) != 1 or not isinstance(fallback[0], ast.Assign):
            continue
        default = fallback[0]
        if not (isinstance(default.value, ast.Constant) and type(default.value.value) in (float, int)
                and default.value.value == 0):
            continue
        test = branch.test
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Gt)
                and isinstance(test.comparators[0], ast.Constant) and test.comparators[0].value == 0):
            continue
        count = test.left
        if not isinstance(count, ast.Call) or len(count.args) != 1 or not isinstance(count.args[0], ast.Name):
            continue
        name = _dotted(count.func)
        sample = count.args[0].id
        module, _, func = name.partition(".")
        previous = previous_statement.get(branch)
        if name == "len":
            scored_inputs = {sample}
        elif (func == "sum" and roots.get(module) == "numpy"
              and not count.keywords and isinstance(previous, ast.Assign)
              and any(isinstance(t, ast.Name) and t.id == sample for t in previous.targets)
              and _boolean_selector(previous.value, roots)):
            # Only a boolean selector counts observations. Integer indices can sum to zero.
            scored_inputs = set()
        else:
            continue
        scores = set()
        for stmt in branch.body:
            if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)):
                continue
            target, value = stmt.targets[0].id, stmt.value
            scores.discard(target)
            if isinstance(value, ast.Call):
                function = _dotted(value.func)
                if function in aliases or (roots.get(function.split(".")[0]) == "sklearn"
                        and function.rsplit(".", 1)[-1] in {"mean_squared_error", "root_mean_squared_error"}):
                    args = [*value.args[:2], *(k.value for k in value.keywords if k.arg in {"y_true", "y_pred"})]
                    if any(isinstance(arg, ast.Name) and arg.id in scored_inputs for arg in args):
                        scores.add(target)
            scored_inputs.discard(target)
            if (name != "len" and isinstance(value, ast.Subscript)
                    and isinstance(value.slice, ast.Name) and value.slice.id == sample):
                scored_inputs.add(target)
        for target_node in default.targets:
            if isinstance(target_node, ast.Name) and target_node.id in scores:
                findings.append(_finding("empty_sample_score", default.lineno,
                    f"{target_node.id} 在缺少评分观测时直接赋零。请核对实际列和样本对数，缺测时报告无法评分。"))
    return findings


def _printed_metrics_dict(stmt: ast.Expr, previous: ast.AST | None, roots: dict[str, str]) -> ast.Dict | None:
    """Recognize the metrics print, optionally preceded by a literal dictionary assignment."""
    call = stmt.value
    if not isinstance(call, ast.Call) or _dotted(call.func) != "print":
        return None
    args = call.args
    if len(args) == 1 and isinstance(args[0], ast.BinOp) and isinstance(args[0].op, ast.Add):
        args = [args[0].left, args[0].right]
    if len(args) != 2 or (_string_constant(args[0]) or "").rstrip() != "OMM_METRICS_JSON:":
        return None
    dump = args[1]
    if not (isinstance(dump, ast.Call) and isinstance(dump.func, ast.Attribute)
            and dump.func.attr == "dumps" and roots.get(_dotted(dump.func.value)) == "json" and dump.args):
        return None
    payload = dump.args[0]
    if (isinstance(payload, ast.Name) and isinstance(previous, ast.Assign) and len(previous.targets) == 1
            and _dotted(previous.targets[0]) == payload.id):
        payload = previous.value
    return payload if isinstance(payload, ast.Dict) else None


def _reported_cv_constants(tree: ast.Module, roots: dict[str, str]) -> list[dict[str, Any]]:
    findings = []
    for parent in ast.walk(tree):
        for _, block in ast.iter_fields(parent):
            if not isinstance(block, list):
                continue
            for index, stmt in enumerate(block):
                if not isinstance(stmt, ast.Expr):
                    continue
                payload = _printed_metrics_dict(stmt, block[index - 1] if index else None, roots)
                if payload is None or not all(isinstance(key, ast.Constant) for key in payload.keys):
                    continue
                values = {key.value: value for key, value in zip(payload.keys, payload.values)
                          if isinstance(key, ast.Constant)}
                constants = {key for key, value in values.items() if isinstance(value, ast.Constant)
                             and type(value.value) in (int, float)}
                for metric in ("rmse", "mae", "mse"):
                    model, baseline = f"cv_{metric}", f"cv_baseline_{metric}"
                    if {model, baseline} <= constants:
                        findings.append(_finding("literal_cv_scores", payload.lineno,
                            f"输出中的 {model} 与 {baseline} 都是写死的数值。请在相同验证样本上分别计算"
                            "模型和基线的误差，再写入指标；没有验证观测时报告无法评分。"))
    return findings


def _unused_input_tables(tree: ast.Module, used_names: set[str], roots: dict[str, str]) -> list[dict[str, Any]]:
    if used_names.intersection({"globals", "locals", "vars", "eval", "exec"}):
        return []
    paths = []
    for stmt in tree.body:
        if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
            continue
        target, call = stmt.targets[0], stmt.value
        if not isinstance(target, ast.Name) or target.id in used_names or target.id == "_":
            continue
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        if not isinstance(call.func.value, ast.Name) or roots.get(call.func.value.id) != "pandas":
            continue
        if call.func.attr in {"read_csv", "read_table", "read_excel", "read_parquet"}:
            if literal := _literal_arg(call):
                paths.append((stmt.lineno, literal[0]))
    if not paths:
        return []
    names = "、".join(path[:100] for _, path in paths[:8])
    return [_finding("unused_input_table", paths[0][0],
                     f"{len(paths)} 项读取赋值未见变量引用，包括 {names}。核对结果表实际使用的来源及覆盖范围。")]


def _position_defaults_to_zero(value: ast.expr) -> bool:
    match value:
        case ast.IfExp(test=guard, body=ast.Subscript(value=ast.Attribute(value=table, attr="iloc")),
                       orelse=ast.Constant(value=default)) if type(default) in (int, float) and default == 0:
            for node in ast.walk(guard):
                match node:
                    case ast.Call(func=ast.Name(id="len"), args=[other]) if ast.dump(other) == ast.dump(table):
                        return True
    return False


def _observation_fallbacks(tree: ast.Module) -> list[dict[str, Any]]:
    findings = []
    for stmt in ast.walk(tree):
        if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
            continue
        name, value = stmt.targets[0].id, stmt.value
        if not (set(name.lower().split("_")) & {"actual", "observed"} or name.lower() == "y_true"):
            continue
        if _position_defaults_to_zero(value):
            findings.append(_finding("observation_fallback", stmt.lineno,
                f"{name} 按位置取观测，长度条件不满足时写入 0。核对样本键和行位置，"
                "分别记录实测零值与缺测，按真实观测计算误差。"))
            continue
        if not (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                and value.func.attr == "get" and len(value.args) == 2 and isinstance(value.args[1], ast.Name)):
            continue
        fallback = value.args[1].id
        if set(fallback.lower().split("_")) & {"target", "pred", "prediction", "predicted", "forecast"}:
            findings.append(_finding("observation_fallback", stmt.lineno,
                f"{name} 在找不到观测键时取 {fallback}。请核对键的命中数；缺测须单列，"
                "不要把代入的目标或预测当作实测值计算偏差。"))
    return findings


def _literal_check_verdicts(tree: ast.Module) -> Iterable[dict[str, Any]]:
    """Inspect simple, unconditional check builders, not previously filtered results.

    A helper that accepts a measurement and immediately appends or returns a
    check with a constant verdict cannot detect a change in the measurement.
    A concrete reported result, guarded return, or dynamic criterion is outside
    this proof. Never execute the submitted code to infer a counterexample.
    """
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef) or func.decorator_list:
            continue
        body = func.body[1:] if ast.get_docstring(func) is not None else func.body
        if len(body) != 1:
            continue
        stmt = body[0]
        if isinstance(stmt, ast.Return):
            row = stmt.value
        elif (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
              and isinstance(stmt.value.func, ast.Attribute) and stmt.value.func.attr == "append"
              and len(stmt.value.args) == 1 and not stmt.value.keywords):
            row = stmt.value.args[0]
        else:
            continue
        fields: dict[str, ast.expr] = {}
        if isinstance(row, ast.Dict):
            for key, value in zip(row.keys, row.values, strict=True):
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    break
                fields[key.value] = value
            if len(fields) != len(row.keys):
                continue
        elif (isinstance(row, ast.Call) and isinstance(row.func, ast.Name)
              and row.func.id == "dict" and not row.args):
            fields = {kw.arg: kw.value for kw in row.keywords if kw.arg is not None}
            if len(fields) != len(row.keywords):
                continue
        if not {"id", "value", "operator", "threshold", "passed"} <= fields.keys():
            continue
        params = [*func.args.posonlyargs, *func.args.args, *func.args.kwonlyargs]
        measured, limit = fields["value"], fields["threshold"]
        passed, op = fields["passed"], fields["operator"]
        if (isinstance(measured, ast.Name) and any(p.arg == measured.id for p in params)
                and isinstance(limit, ast.Constant) and type(limit.value) in (int, float)
                and isinstance(op, ast.Constant) and isinstance(op.value, str)
                and op.value in ("==", "!=", "<", "<=", ">", ">=")
                and isinstance(passed, ast.Constant) and type(passed.value) is bool):
            yield _finding(
                "constant_check_verdict", passed.lineno,
                f"{func.name} 接收 {measured.id}，却固定返回 passed={passed.value}。"
                f"请按实测值计算 passed=({measured.id} {op.value} {limit.value!r})，保留原判据。",
            )


def run_static_checks(
    code: str, profile: StaticCheckProfile, language: str = "python"
) -> list[dict[str, Any]]:
    """脚本 × profile → 发现列表（按行号排序；每条 ``{id, severity, rule, location, detail}``）。不执行代码。

    ``language`` 是任务卡的实现语言（契约小写标识）：不在 :data:`STATIC_CHECK_LANGUAGES`
    里的语言不解析、不猜，只返回一条 ``not_run`` 信息项。
    """
    normalized = str(language or "python").strip().lower() or "python"
    if normalized not in STATIC_CHECK_LANGUAGES:
        return [_not_run_finding(normalized)]
    try:
        tree = ast.parse(code or "")
        # ast.parse accepts misplaced returns/breaks. Check module scope without execution.
        compile(tree, "<sandbox>", "exec", dont_inherit=True)
    except SyntaxError as exc:
        detail = exc.msg
        if exc.text and exc.offset:
            column = max(0, exc.offset - 1)
            snippet = exc.text[max(0, column - 60):column + 61].strip()
            detail += f"，第 {exc.offset} 列附近：{snippet}"
        return [_finding("syntax_error", exc.lineno, detail)]

    findings: list[dict[str, Any]] = []
    imported: dict[str, int] = {}
    squared_metrics = {"mean_squared_error", "root_mean_squared_error"}
    metric_aliases: set[str] = set()
    import_roots: dict[str, str] = {}
    used_names: set[str] = set()
    uses_random = False
    seeded = False
    random_lines: list[int] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = (alias.asname or alias.name).split(".", 1)[0]
                imported[local] = node.lineno
                import_roots[local] = alias.name.split(".", 1)[0]
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".", 1)[0]
            for alias in node.names:
                local = alias.asname or alias.name
                if node.module == "sklearn.metrics" and alias.name in squared_metrics:
                    metric_aliases.add(local)
                imported[local] = node.lineno
                import_roots[local] = root
                if root in _RANDOM_MODULES or (root in _RANDOM_ATTRIBUTE_ROOTS and alias.name in _RANDOM_ATTRIBUTES):
                    uses_random = True
                    random_lines.append(node.lineno)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            used_names.add(node.id)
        elif isinstance(node, ast.Attribute):
            base = node.value
            while isinstance(base, ast.Attribute):
                base = base.value
            if isinstance(base, ast.Name):
                used_names.add(base.id)

    for local, root in import_roots.items():
        if root in _BANNED_MODULES:
            findings.append(_finding("banned_call", imported[local], f"import {root}"))
        if root in _NETWORK_MODULES:
            findings.append(_finding("network", imported[local], f"import {root}"))
        if root in _RANDOM_MODULES:
            uses_random = True
            random_lines.append(imported[local])

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        dotted = _dotted(node.func)
        name = node.func.id if isinstance(node.func, ast.Name) else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
        parts = dotted.split(".") if dotted else []
        root = import_roots.get(parts[0], parts[0]) if parts else ""
        if profile.holdout_rules and root == "sklearn" and (
            dotted in metric_aliases or (len(parts) >= 2 and name in squared_metrics)
        ):
            kwargs = {kw.arg: kw.value for kw in node.keywords}
            truth = node.args[0] if node.args else kwargs.get("y_true")
            pred = node.args[1] if len(node.args) > 1 else kwargs.get("y_pred")
            if all(isinstance(arg, (ast.List, ast.Tuple)) and len(arg.elts) == 1
                   and not isinstance(arg.elts[0], ast.Starred) for arg in (truth, pred)):
                findings.append(_finding(
                    "single_sample_score", node.lineno,
                    f"{dotted} 本次只评一个样本。报告整期误差时请核对有效观测数及汇总方式。",
                ))
        # 危险调用与联网
        if isinstance(node.func, ast.Name) and node.func.id in _BANNED_BUILTINS:
            findings.append(_finding("banned_call", node.lineno, f"{node.func.id}(…)"))
        elif len(parts) >= 2 and (root, parts[-1]) in _BANNED_ATTRIBUTES:
            findings.append(_finding("banned_call", node.lineno, f"{dotted}(…)"))
        if len(parts) >= 2 and root in _NETWORK_MODULES:
            findings.append(_finding("network", node.lineno, f"{dotted}(…)"))
        # 随机性与种子
        if name in _SEED_CALLS and (node.args or node.keywords):
            seeded = True
        if any(keyword.arg in _SEED_KWARGS and keyword.value is not None for keyword in node.keywords):
            seeded = True
        if len(parts) >= 2 and root in _RANDOM_ATTRIBUTE_ROOTS and name in _RANDOM_ATTRIBUTES and name not in _SEED_CALLS:
            if "random" in parts or root in ("random", "torch"):
                uses_random = True
                random_lines.append(node.lineno)
        # 不带种子的生成器构造（default_rng() / RandomState()）= 用了随机性且没种子
        if name in ("default_rng", "RandomState", "Generator") and not (node.args or node.keywords):
            uses_random = True
            random_lines.append(node.lineno)
        # 文件读写
        if name == "open" and isinstance(node.func, ast.Name):
            literal = _literal_arg(node)
            if literal:
                path, _ = literal
                writing = bool(_WRITE_MODES.match(_open_mode(node)))
                findings.extend(_path_findings(path, node.lineno, profile, writing))
        elif name in _WRITE_CALLS:
            literal = _literal_arg(node)
            if literal:
                findings.extend(_path_findings(literal[0], node.lineno, profile, True))
        elif name in _READ_CALLS:
            literal = _literal_arg(node)
            if literal:
                findings.extend(_path_findings(literal[0], node.lineno, profile, False))
        # 伪指标行
        if isinstance(node.func, ast.Name) and node.func.id == "print" and node.args:
            head = node.args[0]
            text = None
            if isinstance(head, ast.Constant) and isinstance(head.value, str):
                text = head.value
            elif isinstance(head, ast.BinOp) and isinstance(head.left, ast.Constant) and isinstance(head.left.value, str):
                text = head.left.value
            elif isinstance(head, ast.JoinedStr) and head.values and isinstance(head.values[0], ast.Constant):
                text = str(head.values[0].value)
            if text is not None and text.lstrip().startswith("OMM_") and not text.lstrip().startswith(_METRICS_LINE_PREFIX):
                findings.append(_finding("fake_metrics_line", node.lineno, text.strip()[:60]))

    if profile.require_seed and uses_random and not seeded:
        line = min(random_lines) if random_lines else None
        findings.append(_finding("no_seed", line, "用了随机性（random / numpy.random / torch）但没有 seed(…) / random_state"))

    if profile.holdout_rules or profile.name == CLEANING_STATIC_PROFILE.name:
        if problem := filtered_rate_denominator(tree):
            findings.append(_finding("filtered_rate_denominator", *problem))

    if profile.figure_rules:
        findings.extend(_figure_findings(tree, import_roots, uses_random))

    if profile.name == VALIDATION_STATIC_PROFILE.name:
        findings.extend(_literal_check_verdicts(tree))

    if profile.holdout_rules:
        findings.extend(_finding("holdout_leakage", line, detail) for line, detail in holdout_leaks(tree))
        findings.extend(_empty_sample_scores(tree, metric_aliases, import_roots))
        findings.extend(_reported_cv_constants(tree, import_roots))
        findings.extend(_unused_input_tables(tree, used_names, import_roots))
        findings.extend(_observation_fallbacks(tree))

    for local, lineno in imported.items():
        if local not in used_names and local != "*":
            findings.append(_finding("unused_import", lineno, f"import {local}"))

    # 去重（同一行同一规则同一细节只留一条），按行号排序
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in findings:
        unique.setdefault((item["id"], item["location"], item["detail"]), item)
    return sorted(unique.values(), key=lambda item: (int(re.sub(r"\D", "", item["location"]) or 0), item["id"]))


def _numeric_constant(node: ast.AST) -> float | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    return None


def _string_constant(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _figure_findings(
    tree: ast.AST, import_roots: Mapping[str, str], uses_random: bool
) -> list[dict[str, Any]]:
    """出图规则：只对真的画图的脚本（导入绘图库或调用 savefig）生效；规则见 STATIC_RULES 尾段。

    借鉴 nature-figure 的源码预检（字体 / dpi / 色标 / 交互后端 / 不确定性编码），按本项目沙盒
    口径分级：会让运行挂死的（show、GUI 后端）阻断，其余是给审稿人的提示。
    """
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    saves = [
        call
        for call in calls
        if (isinstance(call.func, ast.Attribute) and call.func.attr == "savefig")
        or (isinstance(call.func, ast.Name) and call.func.id == "savefig")
    ]
    plotting = bool(saves) or any(root in _PLOT_MODULES for root in import_roots.values())
    if not plotting:
        return []

    findings: list[dict[str, Any]] = []
    rc_dpi_set = False
    axis_labels_seen = False
    label_free_plot = False
    uncertainty_seen = False
    plotted_something = False

    def rc_setting(key: str | None, value: float | None, lineno: int, shown: str) -> None:
        """rcParams 里的两个关心项；``shown`` 是带 ``{value}`` 占位的原样写法。"""
        nonlocal rc_dpi_set
        if key == "savefig.dpi":
            rc_dpi_set = True
            if value is not None and value < _MIN_DPI:
                findings.append(_finding("low_dpi", lineno, shown.format(value=f"{value:g}")))
        if key == "font.size" and value is not None and value < _MIN_FONT_PT:
            findings.append(_finding("tiny_font", lineno, shown.format(value=f"{value:g}")))

    for node in ast.walk(tree):
        # rcParams["font.size"] = 5 / rcParams.update({"font.size": 5, "savefig.dpi": 300})
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            assigned = node.targets[0]
            if isinstance(assigned, ast.Subscript):
                key = _string_constant(assigned.slice)
                rc_setting(key, _numeric_constant(node.value), node.lineno, f'rcParams["{key}"] = {{value}}')
        if isinstance(node, ast.Dict):
            for key_node, value_node in zip(node.keys, node.values, strict=True):
                key = _string_constant(key_node) if key_node is not None else None
                rc_setting(key, _numeric_constant(value_node), node.lineno, f'"{key}": {{value}}')
        # plt.cm.jet 一类属性引用
        if isinstance(node, ast.Attribute):
            dotted = _dotted(node)
            parts = dotted.split(".") if dotted else []
            if len(parts) >= 2 and parts[-2] == "cm" and parts[-1].lower().removesuffix("_r") in _RAINBOW_CMAPS:
                findings.append(_finding("rainbow_colormap", node.lineno, dotted))

    for call in calls:
        func = call.func
        name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
        dotted = _dotted(func)
        parts = dotted.split(".") if dotted else []
        root = import_roots.get(parts[0], parts[0]) if parts else ""
        kwargs = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg}

        if name == "show":
            findings.append(_finding("plot_show", call.lineno, f"{dotted or name}(…)"))
        if name == "use" and root == "matplotlib" and call.args:
            backend = _string_constant(call.args[0])
            if backend is not None and backend.lower() not in _HEADLESS_BACKENDS:
                findings.append(_finding(
                    "interactive_backend", call.lineno, f'matplotlib.use("{backend}")',
                ))
        if name == "savefig":
            dpi = kwargs.get("dpi")
            dpi_value = _numeric_constant(dpi) if dpi is not None else None
            if dpi is not None and dpi_value is not None and dpi_value < _MIN_DPI:
                findings.append(_finding("low_dpi", call.lineno, f"savefig(dpi={dpi_value:g})"))
            elif dpi is None and not rc_dpi_set:
                save_target = _literal_arg(call)
                suffix = (
                    save_target[0].rsplit(".", 1)[-1].lower()
                    if save_target and "." in save_target[0]
                    else ""
                )
                if suffix in ("png", "jpg", "jpeg", "tif", "tiff", "bmp", ""):
                    findings.append(_finding("low_dpi", call.lineno, "savefig(…) 未指定 dpi 且未设 rcParams[\"savefig.dpi\"]"))
        cmap = kwargs.get("cmap")
        cmap_name = _string_constant(cmap) if cmap is not None else None
        if cmap_name is not None and cmap_name.lower().removesuffix("_r") in _RAINBOW_CMAPS:
            findings.append(_finding("rainbow_colormap", call.lineno, f'cmap="{cmap_name}"'))
        if name == "get_cmap" and call.args:
            literal = _string_constant(call.args[0])
            if literal is not None and literal.lower().removesuffix("_r") in _RAINBOW_CMAPS:
                findings.append(_finding("rainbow_colormap", call.lineno, f'get_cmap("{literal}")'))
        for key in ("fontsize", "labelsize", "titlesize"):
            size = kwargs.get(key)
            size_value = _numeric_constant(size) if size is not None else None
            if size_value is not None and size_value < _MIN_FONT_PT:
                findings.append(_finding("tiny_font", call.lineno, f"{name}({key}={size_value:g})"))
        if name in _AXIS_LABEL_CALLS or (name == "set" and ("xlabel" in kwargs or "ylabel" in kwargs)):
            axis_labels_seen = True
        if name in _LABEL_FREE_PLOTS:
            label_free_plot = True
        if name in _UNCERTAINTY_CALLS or any(key in kwargs for key in _UNCERTAINTY_KWARGS):
            uncertainty_seen = True
        if name in ("plot", "bar", "barh", "scatter", "hist", "step", "stem", "stackplot", "lineplot", "barplot", "pointplot"):
            plotted_something = True

    if saves and plotted_something and not axis_labels_seen and not label_free_plot and "seaborn" not in import_roots.values():
        findings.append(_finding("missing_axis_labels", saves[0].lineno, "savefig 前没有 xlabel / ylabel / set_xlabel / set_ylabel / set(xlabel=…)"))
    if saves and uses_random and not uncertainty_seen:
        findings.append(_finding("no_uncertainty", saves[0].lineno, "有随机性（random / numpy.random / torch）且出图，但没有 errorbar / fill_between / boxplot / yerr…；单次确定量可忽略本条"))
    return findings


def _path_findings(path: str, lineno: int, profile: StaticCheckProfile, writing: bool) -> list[dict[str, Any]]:
    if _is_path_violation(path):
        return [_finding("abs_path", lineno, f"{'写' if writing else '读'} {path}")]
    if writing:
        if profile.allowed_write_prefixes and not _within(
            path, profile.allowed_write_prefixes, profile.allowed_write_files,
        ):
            return [_finding("write_outside_whitelist", lineno, f"写 {path}（允许前缀：{'、'.join(profile.allowed_write_prefixes)}）")]
        return []
    prefixes = (*profile.allowed_read_prefixes, *profile.allowed_write_prefixes)
    allowed = tuple(dict.fromkeys(prefixes))
    if allowed and not _within(path, allowed, profile.allowed_read_files):
        return [_finding("read_outside_whitelist", lineno, f"读 {path}（允许前缀：{'、'.join(allowed)}）")]
    return []


def major_findings(findings: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [dict(item) for item in findings if item.get("severity") == "major"]


def static_material(findings: Sequence[Mapping[str, Any]] | None, profile: StaticCheckProfile | None = None) -> str:
    """审稿材料段：逐条发现（严重度 / 行号 / 规则 / 细节），最多列 _MATERIAL_LIMIT 条；未执行 / 0 项如实写。"""
    if findings is None:
        return "静态检查：未执行（本消费方未配置检查口径）。"
    not_run = static_checks_not_run(findings)
    if not_run is not None:
        return (
            f"静态检查：未执行——{not_run}。"
            "危险调用 / 联网 / 种子 / 越界路径 / 读写范围请你在读码时自行核对。"
        )
    if not findings:
        scope = f"（{profile.name}）" if profile else ""
        return f"静态检查{scope}：0 项发现（危险调用 / 联网 / 无种子随机 / 越界路径 / 读写白名单 / 未用导入 / 伪指标行均未触发）。"
    majors = sum(1 for item in findings if item.get("severity") == "major")
    lines = [f"静态检查：{len(findings)} 项发现（阻断 {majors} 项，提示 {len(findings) - majors} 项）。阻断项已作为驳回意见回沙盒修复；提示项供你参考。"]
    for item in list(findings)[:_MATERIAL_LIMIT]:
        where = f"{item.get('location')}：" if item.get("location") else ""
        lines.append(f"- [{item.get('severity')}] {where}{item.get('rule')}——{item.get('detail')}")
    if len(findings) > _MATERIAL_LIMIT:
        lines.append(f"- …（共 {len(findings)} 项）")
    return "\n".join(lines)


def major_static_feedback(findings: Sequence[Mapping[str, Any]]) -> str | None:
    """阻断项 → 喂给沙盒修复波的一段话（没有阻断项给 None）。"""
    majors = major_findings(findings)
    if not majors:
        return None
    lines = [f"静态检查有 {len(majors)} 项阻断性问题，必须修正后重新运行："]
    for item in majors:
        where = f"{item['location']}：" if item.get("location") else ""
        lines.append(f"- {where}{item['rule']}（{item['detail']}）")
    if all(item.get("id") == "syntax_error" for item in majors):
        lines.append("请按报错行列检查源码的 Python 语法，并重新提交完整脚本。")
    elif all(item.get("id") in SCORE_BLOCKERS | {
        "filtered_rate_denominator", "constant_check_verdict",
    } for item in majors):
        if any(item.get("id") == "holdout_leakage" for item in majors):
            lines.append(
                "先按任务卡划分训练集和留出集。用训练集拟合模型和估计基线。"
                "把两者应用到同一批留出样本后再用留出真值计算误差。"
            )
    else:
        lines.append(
            "修法：删除或替换被禁止的调用；随机性显式 seed（任务卡给的 random_seed）；"
            "文件只用工作区内的相对路径。其余逻辑不变。"
        )
    return "\n".join(lines)
