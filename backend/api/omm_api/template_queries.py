"""Read-only method template commands in a task's existing local chat."""

from __future__ import annotations

import re
import shlex

from sqlalchemy import select
from sqlalchemy.orm import Session

from .blobstore import ArtifactBlobStore
from .errors import ApiError, NotFoundError
from .method_templates import get_template, list_templates
from .orm import ProjectRow, TaskRunRow
from .template_inputs import TemplateCheck, check_template, require_attachment, verified_snapshot
from .template_rules import ColumnRule, TableBinding
from .workbook_input import table_attachments

_ID = r"(?P<id>[a-z][a-z0-9_-]{0,79})"
_LIST = re.compile(
    r"(?:查看)?(?:方法)?模板库(?:[，,]?\s*第\s*(?P<page>[1-9][0-9]{0,5})\s*页)?[。]?"
)
_SHOW = re.compile(r"查看(?:方法)?模板\s+" + _ID + r"[。]?")
_SAVED = re.compile(r"查看本次(?:方法)?模板[。]?")
_CHECK = re.compile(r"(?:检查|核对)(?:方法)?模板\s+" + _ID + r"\s+(?P<args>[^\r\n]{1,3000})")
_HELP = re.compile(r"(?:方法)?模板帮助")
_INTRO = (
    "输入「查看模板库」浏览，或用「查看模板 linear-regression」查看角色与假设。"
    "用「检查模板 linear-regression x=温度 y=功率」核对本次任务的原始表。"
    "多份表可加「文件=实验.csv」，多工作表可加「工作表=样本」。"
    "名称含空格时用英文双引号括住。用「查看本次模板」回看创建任务时的选择。"
    "只读核对，不改变方案或运行进度。"
)
_PROBLEMS = {
    "blank": "存在空白",
    "invalid": "类型不符、公式或错误单元格",
    "outside_bounds": "超出范围",
    "duplicate": "不满足唯一性",
    "too_few_distinct": "不同取值过少",
    "too_many_distinct": "不同取值过多",
    "irregular_dates": "日期不足三种或未按等间隔递增",
}
_KINDS = {"category": "类别", "integer": "整数", "number": "数值", "date": "日期"}


def template_command(text: str) -> re.Match[str] | None:
    text = text.strip()
    for pattern in (_HELP, _LIST, _SHOW, _SAVED, _CHECK):
        if match := pattern.fullmatch(text):
            if pattern is _CHECK and "=" not in match["args"]:
                return None
            return match
    return None


def _literal(value: str) -> str:
    return "`" + " ".join(value.split()).translate(str.maketrans("`<>", "｀＜＞")) + "`"


def _rule_text(rule: ColumnRule) -> str:
    terms = [_KINDS[rule.kind], "可留空" if rule.allow_blank else "非空"]
    if rule.unique:
        terms.append("取值唯一")
    if rule.regular_dates:
        terms.append("日期等间隔递增且至少三种")
    if rule.min_distinct > 1:
        terms.append(f"至少 {rule.min_distinct} 种取值")
    if rule.max_distinct is not None:
        terms.append(f"至多 {rule.max_distinct} 种取值")
    if rule.minimum is not None:
        terms.append(f"下限 {rule.minimum}")
    if rule.maximum is not None:
        terms.append(f"上限 {rule.maximum}")
    return f"- {_literal(rule.role)} {_literal(rule.label)}，" + "，".join(terms)


def _details(db: Session, owner: str, key: str) -> str:
    info = get_template(db, owner, key)
    if info.guide is None:
        return "这份模板对应的方法卡已变化或本机尚未收录，暂时无法使用。"
    definition = info.definition
    sample = " ".join(f"{r.role}=列名{i}" for i, r in enumerate(definition.columns, 1))
    return "\n".join([
        f"{_literal(definition.name)} · 至少 {definition.min_rows} 行",
        *(_rule_text(rule) for rule in definition.columns),
        "", "还需核实" + "、".join(info.guide.assumptions) + "。",
        "可将下方列名换成原表中的列名。",
        _literal(f"检查模板 {key} {sample}"),
    ])


def _task(db: Session, owner: str, run_id: str) -> TaskRunRow:
    run = db.scalar(
        select(TaskRunRow).join(ProjectRow, ProjectRow.id == TaskRunRow.project_id)
        .where(TaskRunRow.id == run_id, ProjectRow.owner == owner)
    )
    if run is None:
        raise NotFoundError("找不到本次任务。")
    return run


def _saved(run: TaskRunRow) -> str:
    snapshot = (run.params or {}).get("method_template")
    if snapshot is None:
        return "创建本次任务时没有指定方法模板。可用「模板帮助」查看核对方法。"
    record = verified_snapshot(snapshot)
    if record is None:
        return "无法核实创建任务时保存的模板记录。"
    selection = record.check.selection
    return "\n".join([
        f"创建任务时的模板 · {_literal(record.definition.name)}",
        f"模板编号 {_literal(selection.template_id)}",
        f"方法卡 {_literal(record.guide.title)}",
        f"模板摘要前 12 位 {_literal(selection.template_sha256[:12])}",
        f"原表摘要前 12 位 {_literal(selection.artifact_sha256[:12])}",
        "以下是创建时的核对结果，实际采用的方法以建模方案为准。",
        "", _report(record.check),
    ])


def _binding(run: TaskRunRow, args: str) -> TableBinding:
    options = {}
    for item in shlex.split(args):
        key, sep, value = item.partition("=")
        if not sep or not value or key in options:
            raise ValueError
        options[key] = value
    filename = options.pop("文件", None)
    sheet = options.pop("工作表", None)
    raw = (run.params or {}).get("attachment_metadata")
    tables = [
        item for item, name in table_attachments(raw) if filename is None or filename == name
    ]
    if len(tables) != 1:
        raise ApiError(422, "TABLE_REQUIRED", "请用「文件=文件名」指定本次任务中唯一的原始表。")
    return TableBinding(
        artifact_id=tables[0].get("artifact_id", ""), columns=options, sheet=sheet,
    )


def _report(result: TemplateCheck) -> str:
    report = result.report
    source = _literal(result.filename) + (" · " + _literal(report.sheet) if report.sheet else "")
    lines = [f"已核对 {source} 的 {report.rows} 行数据。"]
    if report.problems:
        lines.append("记录数低于模板要求。")
    for col in report.columns:
        problems = "、".join(_PROBLEMS[key] for key in col.problems)
        lines.append(
            f"- {_literal(col.role)} → {_literal(col.column)}，{col.distinct} 种取值，"
            f"空白 {col.blank}，无效 {col.invalid}，越界 {col.outside_bounds}。"
            + (f"需处理{problems}。" if problems else "")
        )
    lines.append("")
    if report.status == "matched":
        lines.append("输入符合模板的字段条件。仍需核实" + "、".join(result.review_required) + "。")
    else:
        lines.append("输入尚未满足模板条件。请核对所选列和数据范围。")
    return "\n".join(lines)


def template_reply(
    db: Session, blobs: ArtifactBlobStore, owner: str, run_id: str, command: re.Match[str],
) -> str:
    try:
        if command.re is _HELP:
            return _INTRO
        if command.re is _LIST:
            number = int(command["page"] or 1)
            page = list_templates(db, owner, offset=(number - 1) * 8, limit=8)
            if not page.items:
                return "本机暂未加载方法卡。" if not page.total else "这一页没有方法模板。"
            lines = [f"方法模板 · 第 {number} 页 · 共 {page.total} 项"]
            for item in page.items:
                state = "" if item.guide_status == "current" else "（方法卡待核对）"
                lines.append(f"- {_literal(item.name)}  {_literal(item.id)}{state}")
            lines += ["", "输入「查看模板 编号」查看要求，或输入「模板帮助」。"]
            if page.offset + len(page.items) < page.total:
                lines.append(f"下一页「查看模板库 第 {number + 1} 页」。")
            return "\n".join(lines)
        if command.re is _SHOW:
            return _details(db, owner, command["id"])
        run = _task(db, owner, run_id)
        if command.re is _SAVED:
            return _saved(run)
        binding = _binding(run, command["args"])
        info = get_template(db, owner, command["id"])
        result = check_template(db, blobs, owner, info, binding, project_id=run.project_id)
        require_attachment(result, (run.params or {}).get("attachment_metadata"))
        return _report(result)
    except ApiError as exc:
        return str(exc.message)
    except ValueError:
        return "请逐项填写字段绑定，每个角色只填一次。" + _INTRO
