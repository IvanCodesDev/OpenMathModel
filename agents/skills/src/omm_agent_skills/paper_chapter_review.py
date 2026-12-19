"""Blind review of a single chapter against immutable result-table records."""
from __future__ import annotations

import csv
import io
import json
import re
from itertools import islice

from .paper_audit import figure_links
from .paper_table_review import PaperTableReview


CHAPTER_REVIEW_PROMPT = "paper_chapter_review.default"
PREMISE_REVIEW_ERROR = "尚无查表回执。本章包含编号假设。"

_COORDINATION = re.compile(r"与|和|及|、|/|\b(?:and|both)\b", re.I)
_UNIVERSAL = re.compile(r"所有|全部|全体|(?<!平)均(?:为|在|用|按)|统一采用|\b(?:all|each|every|both)\b", re.I)
_MEASURE = re.compile(r"精度|准确率|指标|间隔|区间|差值|均值|平均|方差|偏差|误差|得分|占比|"
                      r"\b(?:percent\w*|averag\w*|scores?|means?|accuracy|rates?|intervals?|errors?)\b", re.I)
_COMPARISON = re.compile(r"相对|相比|对比|比较|优于|高于|低于|领先|落后|胜过|"
                         r"\b(?:against|versus|outperform\w*|higher|lower|compared)\b", re.I)
_CONDITION = re.compile(r"(?:中|时|内)[，,]|下|\b(?:across|under|during|for|on|within)\b", re.I)


def group_claims(text):
    """Locate scope qualifiers in prose and captions independently of model-selected numeric claims."""
    claims = []
    in_code = False
    captions = {index: alt for alt, _, index in figure_links(text)}
    for index, line in enumerate(text.splitlines()):
        line = line.strip()
        if line.startswith(("```", "~~~")):
            in_code = not in_code
            continue
        if in_code or line.startswith(("#", "|")):
            continue
        if index in captions:
            line = captions[index] if captions[index] in line else ""
        elif line.startswith(("![", "<img")):
            continue
        for clause in re.split(r"(?<=[。！？；;])\s*|(?<=\.)\s+(?=[A-Z])", line):
            compare = _COMPARISON.search(clause)
            if _UNIVERSAL.search(clause) and (compare or _MEASURE.search(clause)):
                claims.append(clause)
            elif compare:
                before, after = clause[:compare.start()], clause[compare.end():]
                if ("±" in clause and _COORDINATION.search(clause)
                        or _CONDITION.search(before) and _COORDINATION.search(before) and _COORDINATION.search(after)):
                    claims.append(clause)
    return list(dict.fromkeys(claims))


# A statement about agreement between a calculation and its independent
# replay is not a comparison between experimental groups. Keep the grammar
# narrow: measurements, named groups and additional outcomes stay in scope.
_REPLAY_AGREEMENT = re.compile(
    r"(?:所有|全部|各项)(?:统计)?指标(?:均|都)?(?:"
    r"通过(?:了)?一致性(?:检验|检查|复核)(?:[，,]表明统计结果在样本内具有一致性)?|"
    r"(?:在|经)?(?:实验(?:结果)?(?:与|和))?"
    r"(?:独立)?(?:复核|复算|检验)(?:中|后|结果)?(?:均|都)?(?:完全)?一致)"
    r"(?:[，,](?:未发现不一致项|未发现计算偏差|但?结论不具有外推性|仅限于样本内一致性))*[。；;]?"
)

# A summary table cannot establish the assumptions used to construct it.
# Leave actual measurements and test outcomes in scope, even on a labelled line.
_PREMISE = re.compile(r"^(?:[-*]\s*)?(?:\*\*)?[A-Za-z]+\d+(?:\*\*)?\s*[：:]")
_OBSERVATION = re.compile(r"实测|观察到|结果显示|检验|验证|复核|通过|失败|显著|样本量为|[0-9](?:\.\d+|[%％])")


def validation_only_claims(part):
    if not part.check_totals:
        return []
    return [quote for quote in group_claims(part.scope["text"])
            if _REPLAY_AGREEMENT.fullmatch("".join(quote.split()))]


def uncovered_group_claims(part):
    def normalize(quote):
        return "".join(quote.split()).rstrip("。！？；;.")
    reviewed = [normalize(v["claim_quote"]) for v in part.verdicts.values() if v["status"] != "unresolved"]
    routed = validation_only_claims(part)
    return [quote for quote in group_claims(part.scope["text"])
            if quote not in routed and not any(normalize(quote) in q for q in reviewed)]


def chapter_catalog(tables, sources):
    """A few literal selector values help find records. Samples are never citable evidence."""
    previews = {s["id"]: s["text"] for s in sources if s["id"].startswith("artifact:")}
    catalog = {}
    for i, (ident, entry) in enumerate(tables.items(), 1):
        header = entry["table"]["columns"]
        samples = dict(entry["table"].get("sample_values", {}))
        preview = previews.get(f"artifact:{ident}", "")
        rows = csv.reader(io.StringIO(preview, newline=""),
                          delimiter="\t" if entry["name"].lower().endswith(".tsv") else ",")
        if next(rows, None) == header:
            for row in islice(rows, 96):
                for col, value in zip(header, row):
                    if not value or len(value) > 80 or not any(c.isalpha() for c in value):
                        continue
                    try:
                        float(value)
                    except ValueError:
                        values = samples.setdefault(col, [])
                        if value not in values and len(values) < 8:
                            values.append(value)
        catalog[f"T{i}"] = {"artifact_id": ident, "name": entry["name"], "stage": entry["stage"],
                             **entry["table"], "sample_values": samples}
    return catalog


class ChapterTableReview(PaperTableReview):
    def __init__(self, evidence, lookup, scope, catalog, *, group_quotes=(), check_totals=None):
        super().__init__(evidence, lookup, [scope], query_prefix=scope["id"] + (".groups.Q" if group_quotes else ".Q"))
        self.scope = scope
        self.catalog = catalog
        self.check_totals = check_totals if not any(
            row.get("stage") == "VALIDATING" for row in catalog.values()
        ) and not group_quotes else None
        self.group_quotes = {f"C{i}": quote for i, quote in enumerate(group_quotes, 1)}
        self.claims = {quote: ref for ref, quote in self.group_quotes.items()}
        self.verdicts = {}
        self.decisions = []
        self.findings = []
        self.reason = ""
        self.pending_errors = {}
        self._omitted_windows = set()
        self._auto_pages = {}
        # These are addresses into this chapter, not preselected claims. A
        # sentence must still be selected, queried and judged by the reviewer.
        self.sentences = {}
        if not self.group_quotes and len(scope["text"]) <= 6000:
            for line in scope["text"].splitlines():
                for sentence in re.split(r"(?<=[。！？])|(?<=\.)\s+(?=[A-Z])", line.strip()):
                    sentence = sentence.strip()
                    if len("".join(sentence.split())) >= 4 and not sentence.startswith(("#", "|", "```")):
                        self.sentences[f"S{len(self.sentences) + 1}"] = sentence

    def _next_page(self, quote):
        fields = ("artifact_id", "scope_id", "claim_quote", "filters", "columns", "quote", "record")
        for receipt in reversed(self.receipts):
            cursor = receipt.get("next_row")
            if (receipt["claim_quote"] != quote or not receipt.get("source_ids")
                    or type(cursor) is not int or cursor <= receipt.get("start_row", 1)
                    or cursor > self.tables[receipt["artifact_id"]]["table"]["rows"]
                    or receipt.get("record") is not None):
                continue
            query = {key: receipt[key] for key in fields if key in receipt}
            query.update(start_row=cursor, limit=16)
            if self._key(query) not in self._windows:
                return query
        return None

    def _continue_claims(self, claims):
        """Read available continuations before treating a preview limit as missing evidence.

        Never adjudicate a claim here. The reviewer sees the new rows and must
        decide again. Bound automatic work per claim and do not retry bad cursors.
        """
        deferred = set()
        for claim, quote in claims.items():
            for _ in range(16 - self._auto_pages.get(claim, 0)):
                continuation = self._next_page(quote)
                if continuation is None:
                    break
                self.fetch([continuation])
                self._auto_pages[claim] = self._auto_pages.get(claim, 0) + 1
                deferred.add(claim)
        return deferred

    def variables(self):
        visible = {s["id"] for s in self.visible_sources()}
        windows, older = [], {}
        self._omitted_windows.clear()
        shown = set()
        size = 0
        for i in range(len(self.receipts), 0, -1):
            receipt = self.receipts[i - 1]
            claim = self.claims[receipt["claim_quote"]]
            if claim in self.verdicts:
                continue
            key = self._key(receipt)
            if size >= 64_000:
                if key not in shown:
                    self._omitted_windows.add(key)
                anchor = older.setdefault(claim, {"windows": 0, "latest_query": f"Q{i}",
                                                 "artifact_id": receipt["artifact_id"],
                                                 **{k: receipt[k] for k in ("filters", "columns", "start_row", "record",
                                                                            "quote", "next_row") if k in receipt}})
                anchor["windows"] += 1
                continue
            window = {k: receipt[k] for k in (
                "matched", "count_source_id", "integer_sum", "sum_source_id", "next_row", "error", "filters", "columns", "selector_hints"
            ) if k in receipt}
            window.update(query=f"Q{i}", query_id=receipt["query_id"], claim=claim, artifact_id=receipt["artifact_id"], rows=[
                {"row": int(source.split("#row=")[1].split("&")[0]), "cells": json.loads(self.sources[source]["text"])}
                for source in receipt["source_ids"] if source in visible
            ])
            windows.append(window)
            shown.add(key)
            size += len(json.dumps(window, ensure_ascii=False))
        claims = {ref: quote for quote, ref in self.claims.items() if ref not in self.verdicts}
        observations = {"claims": claims, "windows": list(reversed(windows))}
        if self.sentences and not self.receipts:
            observations["sentences"] = self.sentences
        if older:
            observations["earlier_windows"] = older
        if self.group_quotes:
            observations["review_task"] = ("请按 claims 中每一处原句核查各组的实测范围和统计口径。"
                                           "条件、方法或组别并列时分别核对组合的实际覆盖范围。")
        if self.pending_errors:
            observations["corrections_needed"] = self.pending_errors
        # Keep the active reply shape next to the evidence. A competing example
        # for the other phase led small models to reissue an entire read batch.
        if not self.receipts:
            observations["next_action"] = (
                "尚无查表回执。只选实验或检验表能核对的实测断言，跳过题面规则、假设、定义与操作步骤。"
                "确无此类断言只返回含具体理由的 no_table_claims。否则按下列格式查询，"
                "claim_quote 填本章实际编号或连续原文。此轮不能提交 verdicts。"
            )
            if self.check_totals:
                observations["full_text_review_only"] = {
                    "source": "VALIDATING.robustness.current_totals", "text": self.check_totals,
                }
                observations["next_action"] += (
                    "本目录只有实验表。检验是否通过、通过项数和可靠性由整稿审稿对照本轮检验明细核验。"
                    "不要为这些断言查询实验表，也不能引用上述提示当作表格单元。"
                    "若同一句有实验数值，仍须截取连续的数值断言逐项查表。"
                )
            observations["response_format"] = {"table_queries": [
                {"claim_quote": "C1" if self.group_quotes else "S1" if self.sentences else "连续原文",
                 "artifact_id": "T1"}
            ]}
        else:
            observations["next_action"] = (
                "已查表。现在返回 verdicts。逐项填写 claim、status、reason 和 evidence，reason 必填，"
                "写明原句与哪些记录相符、矛盾或缺证。每项只引用 claim 相同的 Q 编号，"
                "row 和 column 取该窗口的行号和列名，value 逐字复制字符串。conflict 还须写 suggestion。"
                "只有原文与所引证据存在具体矛盾才判 conflict。数值和组别均一致时，摘要未重述计算公式本身不构成矛盾。"
                "统计口径确实无法核实则判 unresolved 并指出缺少什么。"
                "禁止重复查询已展示的窗口。仅当需要新表、新范围或下一页时才补查。"
            )
            observations["response_format"] = {"verdicts": [
                {"claim": "C编号", "status": "supported|conflict|unresolved", "reason": "具体核对依据",
                 "evidence": [{"query": "Q编号", "row": "实际行号", "column": "列名", "value": "原值"}]}
            ]}
        return {"chapter": json.dumps(self.scope, ensure_ascii=False),
                "catalog": json.dumps(self.catalog, ensure_ascii=False),
                "observations": json.dumps(observations, ensure_ascii=False)}

    def _window_visible(self, key, visible_ids):
        return key not in self._omitted_windows and super()._window_visible(key, visible_ids)

    def _premise(self, quote):
        return ("假设" in self.scope.get("scope", "") and _PREMISE.match(quote.strip())
                and re.search(r"假设|设定|规则|标准|定义|标识|剔除|确保|需按|可基于|应当|需满足", quote)
                and not _OBSERVATION.search(quote) and not _COMPARISON.search(quote))

    def _queries(self, queries):
        if not queries:
            return ["请提交非空的 table_queries。"]
        registered = {ref: text for text, ref in self.claims.items()}
        for q in queries:
            table = q["artifact_id"]
            if table in self.catalog:
                q["artifact_id"] = self.catalog[table]["artifact_id"]
            q["scope_id"] = self.scope["id"]
            quote = q["claim_quote"].strip()
            quote = registered.get(quote, self.sentences.get(quote, quote))
            if self.group_quotes:
                if quote not in self.claims:
                    return ["专项核查的 claim_quote 请填写待核 C 编号或其完整原句。"]
            if quote not in self.scope["text"] and quote:
                # Reconcile only a unique whitespace difference, then store the actual manuscript text.
                chars = [i for i, char in enumerate(self.scope["text"]) if not char.isspace()]
                compact = "".join(self.scope["text"][i] for i in chars)
                target = "".join(quote.split())
                start = compact.find(target)
                if target and start >= 0 and compact.find(target, start + 1) < 0:
                    quote = self.scope["text"][chars[start]:chars[start + len(target) - 1] + 1]
            if quote not in self.scope["text"] or len("".join(quote.split())) < 4:
                return ["claim_quote 须逐字复制本章同一处连续原句。已登记原句可直接使用 observations.claims 中的本章 C 编号。"]
            if self._premise(quote):
                return ["编号假设是计算前提。不能用计算后的结果表证明前提，请只查询实际报告的观测结果。"
                        "确无此类结果时，用 no_table_claims 说明本章具体定义了什么。"]
            if self.claims.get(quote) in self.verdicts:
                return ["该原句已经有核对结论。"]
            q["claim_quote"] = quote
        return self.query_problems({"table_queries": queries})

    def fetch(self, queries):
        for q in queries:
            quote = q["claim_quote"]
            if quote not in self.claims:
                self.claims[quote] = f"C{len(self.claims) + 1}"
        super().fetch(queries)

    def _citations(self, verdict, receipts):
        refs = []
        for cell in verdict.get("evidence", []):
            is_sum = cell.get("statistic") == "integer_sum"
            is_count = cell.get("statistic") == "matched" or cell.get("row") == "matched"
            required = ({"query", "statistic", "value"} if "statistic" in cell
                        else {"query", "row", "column", "value"})
            if set(cell) != required or not isinstance(cell.get("value"), str):
                raise ValueError("单元格引用使用 query/row/column/value；统计引用使用 query/statistic/value，statistic 可选 matched 或 integer_sum。")
            if is_count:
                if "statistic" not in cell and cell.get("column") != "matched":
                    raise ValueError("matched 是筛选记录数，不是可用于其他列的行号。")
            elif not is_sum and ("statistic" in cell or type(cell.get("row")) is not int or cell["row"] < 1):
                raise ValueError("row 必须为实际返回的正整数记录号；计数请使用 statistic=matched。")
            receipt = receipts.get(cell["query"])
            if receipt is None:
                # Accept the exact ID emitted in coverage/duplicate feedback.
                # Never strip a chapter/group prefix: that could borrow another review's Q number.
                receipt = next((r for r in receipts.values() if r["query_id"] == cell["query"]), None)
            if receipt is None or self.claims[receipt["claim_quote"]] != verdict["claim"]:
                own_queries = [key for key, row in receipts.items()
                               if self.claims[row["claim_quote"]] == verdict["claim"]]
                raise ValueError(
                    f"{verdict['claim']} 引用的 {cell['query']} 不属于本句。"
                    f"本句已读查询（最多列出最近16项）：{', '.join(own_queries[-16:]) or '无'}。"
                    "请从对应窗口复制证据，不能借用其他原句的查询编号。"
                )
            if is_sum:
                source = receipt.get("sum_source_id")
                if (receipt.get("error") or source not in self.sources
                        or cell["value"] != receipt.get("integer_sum")):
                    raise ValueError("合计须逐字复制本句成功单列查询的 integer_sum。")
                refs.append((receipt, source, json.dumps({"integer_sum": cell["value"]})[1:-1]))
                continue
            if is_count:
                source = receipt.get("count_source_id")
                if (receipt.get("error") or source not in self.sources
                        or type(receipt.get("matched")) is not int
                        or cell["value"] != str(receipt["matched"])):
                    raise ValueError("计数须逐字复制本句成功查询的 matched，且来源哈希与筛选条件须已核验。")
                refs.append((receipt, source, json.dumps({"matched": cell["value"]})[1:-1]))
                continue
            prefix = f"artifact:{receipt['artifact_id']}#row={cell['row']}&cols="
            source = next((s for s in receipt["source_ids"] if s.startswith(prefix)), None)
            if source is None:
                rows = list(dict.fromkeys(
                    s.split("#row=")[1].split("&")[0] for s in receipt["source_ids"]
                ))
                raise ValueError(
                    f"{cell['query']} 的 row={cell['row']} 未返回。"
                    f"本窗口实际绝对记录号：{', '.join(rows) or '无匹配记录'}。"
                    "请使用对应记录号，不能按窗口内的位置编号。"
                )
            column, value = cell["column"], cell["value"]
            if json.loads(self.sources[source]["text"]).get(column) != value:
                raise ValueError("column 与 value 须逐字复制该行返回的字段和原始字符串。")
            literal = json.dumps({column: value}, ensure_ascii=False)[1:-1]
            refs.append((receipt, source, literal))
        return refs

    def _verdicts(self, verdicts):
        pending = {ref: quote for quote, ref in self.claims.items() if ref not in self.verdicts}
        receipts = {f"Q{i}": r for i, r in enumerate(self.receipts, 1)}
        completed = self._complete_windows()
        decisions, findings, results, errors, pagination = [], [], {}, {}, {}
        for v in verdicts:
            claim, status, reason = v["claim"], v["status"], v["reason"].strip()
            if claim not in pending or claim in results or claim in errors:
                raise ValueError(
                    f"{claim} 已结项、无效或在本批重复；每项判定须使用未结项的 C 编号。"
                    f"当前待核编号：{', '.join(pending)}。不要重新提交已结项判定。"
                )
            quote = pending[claim]
            if not reason:
                errors[claim] = "须说明核对理由。"
                continue
            try:
                refs = self._citations(v, receipts)
            except ValueError as exc:
                errors[claim] = str(exc)
                continue
            if status != "unresolved" and not refs:
                errors[claim] = "须引用为本句实际返回的表格单元或匹配计数。"
                continue
            used = {r["artifact_id"] for r, _, _ in refs}
            requested = {r["artifact_id"] for r in self.receipts if r["claim_quote"] == quote}
            if status == "supported":
                if used != requested:
                    errors[claim] = (
                        "以下已查表尚未提供本句的引用依据：" + ", ".join(sorted(requested - used))
                        + "。请补充实际依据；缺证据时标 unresolved。"
                    )
                    continue
                incomplete = [r for r, source, _ in refs if
                    ((r["artifact_id"], self.scope["id"], "".join(quote.split())), source) not in completed
                ]
                if incomplete:
                    queries = list(dict.fromkeys(r["query_id"] for r in incomplete))
                    errors[claim] = (
                        "以下引用的选择范围尚未读完：" + ", ".join(queries)
                        + "。请查全所需范围、缩小筛选或标 unresolved。"
                    )
                    if self._auto_pages.get(claim, 0) < 16 and self._next_page(quote) is not None:
                        pagination[claim] = quote
                    continue
            if status == "conflict":
                if not v.get("suggestion", "").strip():
                    errors[claim] = "事实冲突需要修改建议。"
                    continue
                _, ident, literal = refs[0]
                findings.append({"scope_id": self.scope["id"], "claim_quote": quote, "source_id": ident,
                                 "source_quote": literal, "explanation": reason, "suggestion": v["suggestion"],
                                 "replacement": v.get("replacement", "")})
            for ident in sorted(requested):
                ids = list(dict.fromkeys(s for r, s, _ in refs if r["artifact_id"] == ident))
                # A counterexample resolves the claim even if a second table did not supply a row.
                if status == "conflict" and not ids:
                    continue
                decisions.append({"artifact_id": ident, "scope_id": self.scope["id"], "claim_quote": quote,
                                  "status": "unresolved" if status == "unresolved" else "checked",
                                  "source_ids": ids, "reason": reason})
            results[claim] = {"claim_quote": quote, "status": status, "reason": reason,
                              "source_ids": list(dict.fromkeys(s for _, s, _ in refs)),
                              "evidence": [{"source_id": source, "column": r["columns"][0] if "#sum=" in source else cell.get("column", "matched"),
                                            **({"statistic": "integer_sum"} if "#sum=" in source else
                                               {"statistic": "matched"} if "#count=" in source else {}),
                                            "value": cell["value"]}
                                           for (r, source, _), cell in zip(refs, v.get("evidence", []))]}
        if not results and not pagination:
            raise ValueError("；".join(f"{k} {v}" for k, v in errors.items()) or "请核对待查原句并返回至少一项判定。")
        return results, decisions, findings, errors, pagination

    def validate(self, answer):
        if set(answer) == {"table_queries"}:
            return self._queries(answer["table_queries"])
        if set(answer) == {"no_table_claims"} and not self.receipts:
            reason = re.sub(r"[\s，,。！？?!]", "", answer["no_table_claims"])
            if reason and reason not in {"本章内容和无需查表的具体理由", "本章谈了什么为何没有数据结论"}:
                return []
        if set(answer) == {"verdicts"} and self.receipts:
            try:
                self._verdicts(answer["verdicts"])
            except ValueError as exc:
                return [str(exc)]
            return []
        if not self.receipts:
            # A small model may echo the example verbatim. Point it to the
            # query format, never supply a ready-made rationale to skip a check.
            if any(self._premise(s) for s in self.sentences.values()):
                return [PREMISE_REVIEW_ERROR + "结果表不能证明计算前提、清洗规则或符号定义。"
                        "没有实测数据结论时，仅用 no_table_claims 指出本章定义的具体假设及无需查表的原因。"
                        "另有实测结果时，仅为那些原句提交 table_queries。"]
            return ["尚无查表回执，不能提交 verdicts 或引用 Q 编号。按 response_format 提交 table_queries，"
                    "为实测数值选择实际原句编号和表号。仅在没有可查表的断言时使用 no_table_claims，"
                    "用自己的话指出本章具体内容和原因，不能照抄格式说明。"]
        return ["已有窗口，请提交非空 verdicts 或不同的查表请求。"]

    def accept(self, answer):
        if "table_queries" in answer:
            self.fetch(answer["table_queries"])
            return False
        if "no_table_claims" in answer:
            self.reason = answer["no_table_claims"]
            return True
        results, checks, findings, errors, pagination = self._verdicts(answer["verdicts"])
        pagination.update({claim: result["claim_quote"] for claim, result in results.items()
                           if result["status"] == "unresolved"})
        deferred = self._continue_claims(pagination)
        deferred_quotes = {pagination[claim] for claim in deferred}
        for claim in deferred:
            results.pop(claim, None)
            errors[claim] = (
                "已自动续读本句所查表的后续记录，请根据新增窗口重新核对。"
                "自动读取不代表结论成立；真实缺证据仍须标 unresolved。"
            )
        checks = [check for check in checks if check["claim_quote"] not in deferred_quotes]
        self.verdicts.update(results)
        self.pending_errors.update(errors)
        for claim in results:
            self.pending_errors.pop(claim, None)
        self.decisions.extend(checks)
        self.findings.extend(findings)
        return len(self.verdicts) == len(self.claims)

    def table_decisions(self, issue):
        pending = {(r["artifact_id"], r["claim_quote"]) for r in self.receipts
                   if self.claims[r["claim_quote"]] not in self.verdicts}
        return [*self.decisions, *(
            {"artifact_id": ident, "scope_id": self.scope["id"], "claim_quote": quote, "status": "unresolved",
             "reason": self.pending_errors.get(self.claims[quote], issue), "source_ids": []}
            for ident, quote in sorted(pending)
        )]

    def record(self, issue):
        unresolved = any(v["status"] == "unresolved" for v in self.verdicts.values())
        return {"scope_id": self.scope["id"], "scope": self.scope["scope"],
                "review_pass": "group_comparisons" if self.group_quotes else "chapter",
                "status": "incomplete" if issue else "unresolved" if unresolved else "no_table_claims" if self.reason else "reviewed",
                "reason": issue or self.reason, "claims": [
                    self.verdicts.get(ref, {"claim_quote": quote, "status": "not_applicable" if self.reason else "unresolved",
                                            "reason": self.pending_errors.get(ref, issue or self.reason), "source_ids": []})
                    for quote, ref in self.claims.items()
                ]}
