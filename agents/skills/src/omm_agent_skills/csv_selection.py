"""Verify first-occurrence selection only when the input and rule are unambiguous."""

from __future__ import annotations

import csv
import hashlib
import io
import math
import re
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date
from itertools import pairwise
from typing import Any

from .calculation_checks import number

_FIRST = (
    r"(?:首次出现|第一次出现|首次记录|首条(?:记录)?|第一(?:条|行)(?:记录)?)"
    r"(?!有效|非空|合格|通过|非缺失)"
)
_KEY = r"([A-Za-z_\u4e00-\u9fff][A-Za-z_0-9\u4e00-\u9fff]{0,79}?)"
_BY_KEY = re.compile(
    rf"(?:按|根据|以)\s*[\x60“「]?{_KEY}[\x60”」]?\s*(?:为(?:唯一)?键)?去重"
    rf"[，,。；; ]*(?:严格)?(?:按(?:照)?原(?:始)?(?:文件|表|数据)?(?:行序|顺序))?"
    rf"(?:仅|只)?保留(?:每个(?:编号|键)的?)?{_FIRST}"
)
_DIRECT = re.compile(
    r"(?:保留|取)(?:每个|各)?\s*[\x60“「]?([A-Za-z_][A-Za-z_0-9]{0,79})"
    rf"[\x60”」 ]*(?:的)?{_FIRST}"
)


def first_record_key(goal: str) -> str:
    """Recognise explicit first-in-file rules, never the first row after sorting/filtering."""
    if re.search(
        r"不(?:要|用|需|应|得|必)?(?:按|根据|以|保留|取|去重)|无需|禁止|不要|排序|升序|降序|"
        r"最后(?:一)?[条行次]|保留末|保留最|优先|联合键|组合键|多列去重|复合键|"
        r"不必|不需|并非|取消去重|示例|例如|假设|若按|如果",
        goal,
    ):
        return ""
    keys: set[str] = set(_BY_KEY.findall(goal)) | set(_DIRECT.findall(goal))
    if len(keys) != 1 or goal.count("去重") > 1:
        return ""
    key = keys.pop()
    return "" if re.search("和|与|及|或|以及|联合|组合", key) else key


def _records(
    text: str, *, limit: int = 20_000,
) -> tuple[tuple[str, ...], list[tuple[str, ...]]] | None:
    if not text or len(text) > limit:
        return None
    try:
        reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
        columns = tuple(next(reader, []))
        if not 1 <= len(columns) <= 80 or len(set(columns)) != len(columns) or not all(columns):
            return None
        rows = [tuple(row) for row in reader if row]
    except csv.Error:
        return None
    if not rows or any(len(row) != len(columns) for row in rows):
        return None
    return columns, rows


@dataclass(frozen=True)
class GroupHoldout:
    column: str
    groups: int
    rows: int
    input_sha256: str

    def guidance(self) -> str:
        return (
            f"按 {self.column} 的不同标识排序选出测试组，再按组标识取出全部原始行。"
            "不能按行数截尾。分别统计组数和行数，检查两侧组标识交集为空。"
        )


def group_order(goal: str) -> tuple[str, int] | None:
    """Require an explicit lexical order and whole-group test split, without row filtering."""
    if ("保留全部记录" not in goal or re.search(
        r"去重|排除|过滤|剔除|降序|随机|示例|例如|不按|无需|不要求|交叉验证", goal,
    )):
        return None
    rules = re.findall(
        r"按不同\s*([a-zA-Z_][a-zA-Z_0-9]{0,63})\s*字符串升序[，,]\s*"
        r"最后\s*([1-9]\d{0,3}|[一二两三四五六七八九十])\s*(?:个)?(?:组|场|批|类|站点|样本组)?"
        r"整体(?:留作|用作|作为)测试", goal,
    )
    if len(rules) != 1:
        return None
    field_name, count = rules[0]
    count = count.replace("两", "二")
    n = int(count) if count.isdecimal() else "一二三四五六七八九十".index(count) + 1
    return field_name, n


def group_holdout(text: str, digest: str, column: str, count: int) -> GroupHoldout | None:
    """Use only the complete uploaded CSV. Never report group identifiers to the model."""
    if (not text or count <= 0 or len(text) > 400_000 or not _matches_digest(text, digest)
            or text.count("\n") > 25_000):
        return None
    parsed = _records(text, limit=400_000)
    if not parsed or column not in parsed[0]:
        return None
    index = parsed[0].index(column)
    keys = [row[index] for row in parsed[1]]
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", k) for k in keys):
        return None
    unique = sorted(set(keys))
    if count >= len(unique):
        return None
    held = set(unique[-count:])
    return GroupHoldout(column, count, sum(k in held for k in keys), digest)


def forecast_error_problem(goal: str, text: str, metrics: Mapping[str, Any]) -> str:
    """Compare explicit test MAEs to matching prediction columns on a complete daily table."""
    if (not re.search(r"平均绝对误差|\bmae", goal, re.I)
            or re.search(r"加权|标准化|归一|百分比|分组|部分|忽略|剔除|交叉验证|示例", goal)):
        return ""
    periods = re.findall(r"最后\s*([1-9]\d{0,3})\s*天(?:作为|为|留作)测试集", goal)
    parsed = _records(text)
    if not parsed or len(periods) != 1 or len(parsed[1]) != int(periods[0]):
        return ""
    columns, rows = parsed
    fields = [key.lower() for key in columns]
    if len(set(fields)) != len(fields) or not {"date", "actual"} <= set(fields):
        return ""
    try:
        days = [date.fromisoformat(row[fields.index("date")]) for row in rows]
    except ValueError:
        return ""
    if any((b - a).days != 1 for a, b in pairwise(days)):
        return ""
    numeric = re.compile(r"-?\d{1,15}(?:\.\d{1,16})?")
    def half_unit(token: str) -> float:
        return 0.5 * math.pow(10, -len(token.partition(".")[2]))

    for key, value in metrics.items():
        if (not isinstance(key, str) or type(value) not in (int, float)
                or not numeric.fullmatch(str(value)) or not re.fullmatch(r"mae_\w+", key, re.I)
                or not re.search(
                    r"(?<![a-z0-9_])" + re.escape(key) + r"(?![a-z0-9_])", goal, re.I,
                )):
            continue
        names = {f"{prefix}_{key[4:].lower()}" for prefix in ("predicted", "pred")}
        if len(names.intersection(fields)) != 1:
            continue
        column = fields.index(next(iter(names.intersection(fields))))
        pairs = [(r[fields.index("actual")], r[column]) for r in rows]
        if any(not numeric.fullmatch(v) for pair in pairs for v in pair):
            continue
        error = math.fsum(abs(float(a) - float(b)) for a, b in pairs) / len(rows)
        # Allow rounding of both exported columns and the reported aggregate.
        tolerance = half_unit(str(value)) + sum(
            half_unit(a) + half_unit(b) for a, b in pairs
        ) / len(rows)
        tolerance += 2 * max(math.ulp(float(v)) for pair in pairs for v in pair)
        if abs(error - value) > tolerance + 1e-12 * max(error, abs(value), 1):
            return (
                f"{key} 与逐日表 {columns[column]} 的平均绝对误差不一致。"
                "按日期对齐测试期实际值和预测值，检查窗口起点和训练期偏移。"
                "从同一组测试记录重算并导出，不可手填指标或删除记录。"
            )
    return ""


def _matches_digest(text: str, digest: str) -> bool:
    # Workspace text reads may consume the BOM and normalise CRLF. Do not
    # guess mixed line endings, trim cells, or accept a matching prefix.
    return not text.startswith("\ufeff\ufeff") and any(
        hashlib.sha256((prefix + body).encode("utf8")).hexdigest() == digest
        for body in (text, text.replace("\n", "\r\n"))
        for prefix in (("",) if text.startswith("\ufeff") else ("", "\ufeff"))
    )


def bound_csv_rows(
    text: str, digest: str, expected_rows: int, *, limit: int = 20_000,
) -> tuple[tuple[str, ...], list[tuple[str, ...]]] | None:
    """Accept a complete upload only when its bytes can be recovered from ws_read."""
    if (type(expected_rows) is not int or expected_rows <= 0 or not isinstance(text, str)
            or not text or len(text) > limit or "\x00" in text
            or not _matches_digest(text, digest)):
        return None
    parsed = _records(text, limit=limit)
    if not parsed or len(parsed[1]) != expected_rows:
        return None
    return parsed


def _format_counts(values: list[str]) -> dict[str, int | bool]:
    """Count formats, without inferring a field's role or emitting cell contents."""
    present = [v for v in values if v.strip()]
    numeric = nonnegative = integers = 0
    calendar = []
    for value in present:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            with suppress(ValueError):
                calendar.append(date.fromisoformat(value))
        try:
            parsed = number(value)
        except ValueError:
            continue
        numeric += 1
        if parsed >= 0:
            nonnegative += 1
            integers += int(parsed.denominator == 1)
    counts: dict[str, int | bool] = {
        "空白": len(values) - len(present), "非空原文去重数": len(set(present)),
        "可解析十进制数": numeric, "非负数": nonnegative, "非负整数": integers,
        "有效YYYY-MM-DD": len(calendar),
    }
    if len(calendar) == len(values) and len(calendar) > 1:
        counts["排序后逐日连续无重复"] = all(
            (later - earlier).days == 1 for earlier, later in pairwise(sorted(calendar))
        )
    return counts


def unchanged_csv_facts(
    text: str, digest: str, rows: int, *, expected_header: str = "",
) -> dict[str, Any]:
    """Describe only observed properties, without sending any cell values to the judge."""
    # Only this aggregate, hash-bound review may consume multiple workspace pages.
    # First-record selection continues to require its original single-page input.
    parsed = bound_csv_rows(text, digest, rows, limit=400_000)
    if not parsed:
        return {}
    header, records = parsed
    facts: dict[str, Any] = {
        "记录数": rows, "字段数": len(header),
        "空白单元格数": sum(not cell.strip() for row in records for cell in row),
    }
    if (len(header) <= 8 and rows <= 25_000 and ",".join(header) == expected_header
            and all(re.fullmatch(_KEY, field) and len(field) <= 40 for field in header)):
        facts["逐列格式计数"] = {
            name: _format_counts([row[i] for row in records]) for i, name in enumerate(header)
        }
    if rows > 1:
        dates = []
        for index in range(len(header)):
            if not all(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", row[index]) for row in records):
                continue
            try:
                dates.append([date.fromisoformat(row[index]) for row in records])
            except ValueError:
                continue
        if len(dates) == 1:
            days = dates[0]
            facts["唯一完整的ISO日期列严格递增"] = all(a < b for a, b in pairwise(days))
    return facts


_OUTCOME_RULE = re.compile(
    r"(?:^|[。；\n])\s*(?P<rule>(?P<field>\w{1,40}?)\s*为\s*(?P<hit>\w{1,20}?)"
    r"\s*算(?:合格|通过|胜))[，,]"
)


def declared_outcome_assumptions(goal: str, assumptions: list[Any]) -> list[Any]:
    """Keep the declared numerator instead of a guessed exhaustive code list."""
    rules = list(_OUTCOME_RULE.finditer(goal))
    if len(rules) != 1:
        return assumptions
    rule = rules[0]
    token = r"""['"‘“]?[a-zA-Z]{1,16}['"’”]?"""
    enumeration = re.compile(
        rf"^\s*{re.escape(rule['field'])}\s*(?:字段)?(?:取值|值)?(?:仅|只能)?为\s*"
        rf"(?P<codes>{token}(?:\s*(?:、|/|或|和)\s*{token}){{1,7}})"
        rf"(?:[，,]其中\s*['‘“]?{re.escape(rule['hit'])}['’”]?\s*(?:表示|算|为)[\u4e00-\u9fff]{{1,6}})?[。.]?$"
    )
    result = []
    for item in assumptions:
        match = enumeration.fullmatch(item) if isinstance(item, str) else None
        if match:
            codes = re.findall(r"[a-zA-Z]+", match["codes"])
            if rule["hit"] in codes and any(
                not re.search(rf"(?<![a-zA-Z]){code}(?![a-zA-Z])", goal) for code in codes
            ):
                item = rule["rule"]
        result.append(item)
    return result


def observed_outcomes(goal: str, raw: str, rows: int | None) -> tuple[str, list[str]] | None:
    """Report literal outcome codes, never an assumed domain or a recoding rule."""
    rules = list(_OUTCOME_RULE.finditer(goal))
    if len(rules) != 1 or not rows:
        return None
    column = rules[0]["field"]
    parsed = _records(raw)
    if not parsed or len(parsed[1]) != rows or column not in parsed[0]:
        return None
    index = parsed[0].index(column)
    values = {row[index] for row in parsed[1]}
    # Do not expand a free text, identifier or high cardinality field into the prompt.
    if not 2 <= len(values) <= 8 or any(
        value and not re.fullmatch(r"[a-zA-Z]{1,16}|[\u4e00-\u9fff]{1,5}|[01]", value)
        for value in values
    ):
        return None
    return column, sorted(values)


@dataclass(frozen=True)
class FirstRecords:
    column: str
    header: tuple[str, ...]
    first: dict[str, tuple[str, ...]]
    later: frozenset[tuple[str, ...]]
    input_rows: int
    preserve_zeros: bool
    preserve_values: bool = False
    verified: set[str] = field(default_factory=set, compare=False, repr=False)
    preserve_order: bool = False

    @classmethod
    def capture(
        cls, goal: str, raw: str, rows: int | None, *, descriptive_csv: bool = False,
    ) -> FirstRecords | None:
        column = first_record_key(goal)
        if not column or not rows or not re.search(r"保留原列|原列不变|原样保留", goal):
            return None
        other_actions = re.sub(
            r"不(?:作|做|进行)?(?:补值|填补|插补)(?=[。，,；;\n]|$)", "", goal
        )
        if re.search(
            r"剔除|删[除行]|补值|填补|插补|合并|筛选|过滤|替换|统一格式|标准化|去[除掉]|"
            r"仅保留有效|抽样|抽取|分层取样|截取|舍弃|排除|忽略空|丢弃",
            other_actions,
        ):
            return None
        parsed = _records(raw)
        if not parsed or len(parsed[1]) != rows or column not in parsed[0]:
            return None
        header, original = parsed
        index = header.index(column)
        first: dict[str, tuple[str, ...]] = {}
        later = set()
        for row in original:
            key = row[index]
            if not key or key != key.strip():
                return None
            if first.setdefault(key, row) != row:
                later.add(row)
        preserve = bool(re.search(r"(?<!不)(?:保留|包括)前导零", goal))
        # Retaining columns alone does not imply unchanged cells. Only enforce
        # copying in the simple first-row export, never in transformation tasks.
        copy_rows = bool(
            descriptive_csv and re.search(r"清洗(?:时)?(?:原样)?保留原列输出", goal)
            and not re.search(
                r"转换|映射|归一|标准|改[成为写值]|更改|调整|空格|空白字符|截断|修正|修复|"
                r"大小写|小写|大写|重编码|重命名|新增|追加|派生|正则|脱敏|清理|纠正|替代|"
                r"trim|strip|lower|upper|replace|normalize",
                goal.replace("标准库", ""), re.I,
            )
        )
        # Choosing the first occurrence alone does not prescribe output order.
        ordered = copy_rows and bool(re.search(
            r"(?:按原(?:始)?(?:文件|表|数据)?(?:行序|顺序)(?:写出|导出|输出)"
            r"|(?:清洗表|清洗结果|输出文件)(?:须|需|应)?(?:保持|保留)原(?:始)?(?:行序|顺序))",
            goal,
        ))
        return cls(column, header, first, frozenset(later), rows, preserve, copy_rows,
                   preserve_order=ordered)

    def preparation_steps(self) -> list[str]:
        return [
            f"按文件行序读取，直接用 {self.column} 原字符串去重，不转数字。",
            f"原表 {self.input_rows} 行，{len(self.first)} 个不同键。"
            f"应跳过 {self.input_rows - len(self.first)} 条后续重复记录，"
            "保留全部首条，无论结果如何。",
            "保留表头和各字段原值，包括空值。不要改写、映射或筛选其他字段。",
            *(["清洗表按各键在原文件首次出现的顺序输出。"] if self.preserve_order else []),
            "分组、分子判定和计数留到实验阶段，不向清洗表写入统计结果。",
        ]

    def receipt(
        self, table: Mapping[str, object] | None, impact: Mapping[str, object],
    ) -> dict[str, str | int] | None:
        """Share the same measured evidence with the reviewer and the adoption gate."""
        if not table or impact.get("imputed_columns") != []:
            return None
        digest = table.get("sha256")
        if (not isinstance(digest, str) or digest not in self.verified
                or self.input_rows != impact.get("rows_before")
                or not table.get("rows") == impact.get("rows_after") == len(self.first)):
            return None
        return {
            "column": self.column,
            "duplicates": self.input_rows - len(self.first),
            "sha256": digest,
        }

    def problem(self, text: str, rows: int, digest: str) -> str | None:
        parsed = bound_csv_rows(text, digest, rows)
        if not parsed or set(parsed[0]) != set(self.header):
            return None
        header, output = parsed
        order = [header.index(name) for name in self.header]
        index = header.index(self.column)
        keys = [row[index] for row in output]
        distinct = set(keys)
        if self.preserve_zeros:
            missing = self.first.keys() - distinct
            stripped = sum(
                (key.lstrip("0") or "0") in distinct
                for key in missing if re.fullmatch(r"0[0-9]+", key)
            )
            if stripped:
                return (
                    f"按 {self.column} 核对，{stripped} 个带前导零的原编号缺失，"
                    "表中存在去掉前导零的同值编号。请按原字符串去重，保留前导零后重新导出。"
                )
        if self.preserve_values and distinct != self.first.keys():
            return (
                f"按 {self.column} 核对，缺少 {len(self.first.keys() - distinct)} 个原键，"
                f"多出 {len(distinct - self.first.keys())} 个新键。仅按原字符串去重，保留全部首条。"
            )
        if not self.first.keys() >= distinct:
            return None
        duplicates = len(keys) - len(distinct)
        normalized = [tuple(row[i] for i in order) for row in output]
        wrong = sum(row in self.later for row in normalized)
        if not (wrong or duplicates):
            if len(keys) == len(self.first) and all(
                row == self.first[key] for key, row in zip(keys, normalized, strict=True)
            ):
                if self.preserve_order and keys != list(self.first):
                    return "清洗表行序有误。请按各键在原文件首次出现的顺序输出，保留各字段原值。"
                self.verified.add(digest)
            elif self.preserve_values:
                changed = sum(
                    row != self.first[key] for key, row in zip(keys, normalized, strict=True)
                )
                return (
                    f"按 {self.column} 核对，{changed} 条首条记录的字段值已改变。"
                    "直接写出首次读取的原行，保留空值和原始类别，分组映射与判定留到实验阶段。"
                )
            return None
        # Report counts, never echo uploaded identifiers or values into instructions.
        problems = []
        if duplicates:
            problems.append(f"清洗表仍有 {duplicates} 条重复记录")
        if wrong:
            problems.append(f"{wrong} 条与原表首条不同且逐列匹配后续记录")
        return (
            f"按 {self.column} 核对，{'，'.join(problems)}。"
            "请按原文件行序保留每个键的第一次出现，不要以后续记录覆盖，重新导出并统计。"
        )
