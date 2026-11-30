"""Claim-scoped lookups of adopted result tables during the final paper review."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping

from .paper_query_count import count_source, integer_sum_source, statistic_selection, valid_evidence_quote

_QUERY_FIELDS = {"artifact_id", "scope_id", "claim_quote", "filters", "columns",
                 "record", "quote", "start_row", "limit"}


def _compact(text):
    return "".join(text.split())


def _anchor(item):
    return item["artifact_id"], item.get("scope_id", ""), _compact(item.get("claim_quote", ""))


class PaperTableReview:
    def __init__(self, evidence, lookup, scopes, *, query_prefix="Q"):
        self.lookup = lookup
        self.query_prefix = query_prefix
        self.tables = {
            row["artifact_id"]: row for row in (evidence or {}).get("manifest", ())
            if callable(lookup) and row.get("hash_verified") and isinstance(row.get("table"), Mapping)
        }
        self.scopes = {row["id"]: _compact(row["text"]) for row in scopes}
        self.receipts = []
        self.sources = {}
        self._windows = {}
        self._unique_quotes = {}
        self._restored = set()
        self._read_problems = []

    def context(self):
        catalog = [{"artifact_id": ident, "stage": row["stage"], "name": row["name"],
                    "partial_preview": row.get("truncated", False), **row["table"]}
                   for ident, row in self.tables.items()]
        recent, earlier = [], {}
        chars = 0
        for receipt in reversed(self.receipts):
            chars += len(json.dumps(receipt, ensure_ascii=False))
            if chars <= 24_000:
                recent.append(receipt)
                continue
            # Preserve a reference per claim, without repeating the same paper
            # passage and every observed row ID throughout a long pagination run.
            summary = earlier.setdefault(_anchor(receipt), {
                key: receipt[key] for key in ("query_id", "artifact_id", "scope_id", "claim_quote")
            })
            summary["windows"] = summary.get("windows", 0) + 1
            if receipt["source_ids"]:
                summary.setdefault("last_source_id", receipt["source_ids"][-1])
        return json.dumps({"tables": catalog, "lookups": list(reversed(recent)),
                           "earlier_lookups": list(earlier.values()),
                           "reopened_source_ids": sorted(self._restored)}, ensure_ascii=False)

    def visible_sources(self):
        # Keep recent windows in the prompt. Earlier rows are still independently
        # citable and can be fetched again using their immutable record coordinates.
        selected = []
        chars = 0
        for source in reversed(self.sources.values()):
            if chars + len(source["text"]) > 40_000 and source["id"] not in self._restored:
                continue
            selected.append(source)
            chars += len(source["text"])
        return list(reversed(selected))

    def _claim_exists(self, item):
        _, scope, text = _anchor(item)
        return len(text) >= 4 and text in self.scopes.get(scope, "")

    def _canonical_table_id(self, value):
        if value not in self.tables and value.startswith("artifact:"):
            return value.removeprefix("artifact:")
        return value

    def _key(self, query):
        return (*_anchor(query), tuple(sorted(query.get("filters", {}).items())),
                tuple(sorted(query.get("columns", []))), query.get("record"), query.get("quote", ""), query.get("start_row", 1),
                query.get("limit", 8))

    def _record_reference(self, source_id):
        match = re.fullmatch(r"artifact:([^#]+)#row=([1-9][0-9]{0,17})&cols=(.+)", source_id)
        entry = self.tables.get(match[1]) if match else None
        if not entry or int(match[2]) > entry["table"]["rows"]:
            return None
        header = entry["table"]["columns"]
        parts = match[3].split(",")
        if all(re.fullmatch(r"[1-9][0-9]{0,8}", part) for part in parts):
            indices = [int(part) for part in parts]
        elif all(part in header for part in parts):
            indices = [header.index(part) + 1 for part in parts]
        else:
            return None
        if len(set(indices)) != len(indices) or any(i > len(header) for i in indices):
            return None
        indices.sort()
        canonical = f"artifact:{match[1]}#row={match[2]}&cols=" + ",".join(map(str, indices))
        return canonical, int(match[2]), [header[i - 1] for i in indices]

    def locate_citations(self, findings):
        """Treat an unobserved table citation as a read request, never as a verdict."""
        queries = {}
        for finding in findings:
            source = finding["source_id"]
            ident = source.removeprefix("artifact:").partition("#")[0]
            if ident not in self.tables or source in self.sources:
                continue
            query = {"artifact_id": ident, "scope_id": finding["scope_id"], "claim_quote": finding["claim_quote"]}
            if not self._claim_exists(query):
                continue
            if "#count=" in source or "#sum=" in source:
                selection = statistic_selection(source, self.tables)
                if selection is not None:
                    _, params = selection
                    column = params.pop("sum_column", self.tables[ident]["table"]["columns"][0])
                    query.update(params, columns=[column], limit=1)
                    if self._key(query) not in self._windows:
                        queries[self._key(query)] = query
                continue
            ref = self._record_reference(source)
            if ref is not None:
                canonical, record, columns = ref
                if canonical in self.sources:
                    finding["source_id"] = canonical
                    continue
                query.update(record=record, columns=columns)
            else:
                quote = finding["source_quote"].strip()
                if len(quote) < 4:
                    continue
                query["quote"] = quote
            key = self._key(query)
            if source == f"artifact:{ident}" and key in self._unique_quotes:
                canonical = self._unique_quotes[key]
                finding["source_id"] = canonical
                if query["quote"] not in self.sources[canonical]["text"]:
                    # The repeated raw CSV quote matched exactly one complete record.
                    # Cite that same record in the column-labelled representation shown to the reviewer.
                    finding["source_quote"] = self.sources[canonical]["text"]
                continue
            if key not in self._windows:
                queries[key] = query
        return list(queries.values())

    def query_problems(self, answer):
        queries = answer["table_queries"]
        if set(answer) != {"table_queries"} or not queries:
            return ["查表轮只提交非空 table_queries，完成查表后另行返回终审结论"]
        local = set()
        fresh, reused = [], []
        visible_ids = {row["id"] for row in self.visible_sources()}
        for position, query in enumerate(queries):
            if query.keys() - _QUERY_FIELDS:
                return ["查表请求不能包含 matched、count_source_id 或其他查询结果字段"]
            query["artifact_id"] = self._canonical_table_id(query["artifact_id"])
            entry = self.tables.get(query["artifact_id"])
            if not entry or not self._claim_exists(query):
                return ["每次查表须使用目录中的 artifact_id 和对应 scope_id 的论文连续原句"]
            cols = entry["table"]["columns"]
            filters, projection = query.get("filters", {}), query.get("columns", [])
            label = f"table_queries[{position}]《{entry['name']}》"
            unknown = [name for name in (*filters, *projection) if name not in cols]
            if unknown:
                return [f"{label} 没有列 {unknown[0]!r}。请从目录复制精确列名，可用列包括 {cols[:16]}。"]
            if any(not isinstance(v, str) for v in filters.values()):
                return [f"{label} 的 filters 值须使用原表字符串。"]
            if len(set(projection)) != len(projection):
                return [f"{label} 的 columns 重复，请将每个返回列只列一次。"]
            if any(type(query.get(k, 1)) is not int or query.get(k, 1) < 1 for k in ("start_row", "limit")):
                return [f"{label} 的 start_row 和 limit 须为正整数，首条记录为 1。"]
            if "limit" in query:
                query["limit"] = min(query["limit"], 16)
            if "record" in query and (query["record"] < 1 or query.get("start_row", 1) != 1):
                return ["单条定位使用正整数 record，并省略翻页用的 start_row"]
            if "quote" in query and not valid_evidence_quote(query["quote"], json_values=entry["table"].get("format") == "json_pointer"):
                return [f"{label} 的 quote 至少需要四个字符。定位短值请省略 quote，用 filters 指定该值及其精确列名。"]
            key = self._key(query)
            if self._window_visible(key, visible_ids):
                reused.extend(row["query_id"] for row in self.receipts if self._key(row) == key)
                continue
            if key in local:
                continue
            local.add(key)
            fresh.append(query)
        if not fresh:
            ids = ", ".join(list(dict.fromkeys(reused))[-16:])
            return ["本批请求均已有可见窗口（最多列出最近16项）：" + ids
                    + "。请引用已有查询编号、读取下一页或缩小筛选；不要重复整批请求。"]
        # Normalize only after every request has passed validation. Repeated
        # windows must not veto independent new reads or hide malformed inputs.
        queries[:] = fresh
        return []

    def _window_visible(self, key, visible_ids):
        return key in self._windows and self._windows[key] <= visible_ids

    def _read(self, entry, filters, columns, start_row, limit, **selection):
        try:
            result = self.lookup(entry, filters=filters, columns=columns, start_row=start_row, limit=limit, **selection)
        except ValueError as exc:
            if code := getattr(exc, "code", None):
                problem = {"stage": entry["stage"], "artifact_id": entry["artifact_id"], "code": code,
                           "detail": f"{entry['name']} 回查失败：{exc}"}
                if problem not in self._read_problems:
                    self._read_problems.append(problem)
            raise
        indices = ",".join(map(str, result["column_indices"]))
        ids = []
        for row in result["rows"]:
            ident = f"artifact:{entry['artifact_id']}#row={row['row']}&cols={indices}"
            self.sources.pop(ident, None)
            self.sources[ident] = {"id": ident, "stage": entry["stage"], "text": row["text"],
                                   "role": f"{entry['stage']} {entry['name']} 第 {row['row']} 条数据记录；"
                                           f"SHA256={entry['sha256']}；执行状态={entry['execution_status']}"}
            ids.append(ident)
        response = {"source_ids": ids, "matched": result["matched"], "next_row": result["next_row"]}
        if result.get("selector_hints"):
            response["selector_hints"] = result["selector_hints"]
        if count := count_source(entry, filters, result["matched"], **selection):
            previous = self.sources.get(count["id"])
            if previous is not None and previous["text"] != count["text"]:
                detail = f"{entry['name']} 同一文件版本和筛选条件返回了不同匹配数"
                self._read_problems.append({"stage": entry["stage"], "artifact_id": entry["artifact_id"],
                                            "code": "count_inconsistent", "detail": detail})
                raise ValueError(detail)
            self.sources[count["id"]] = count
            response["count_source_id"] = count["id"]
        if len(columns) == 1 and "integer_sum" in result:
            summary = integer_sum_source(entry, filters, columns[0], result["integer_sum"],
                                         result["matched"], **selection)
            if summary is not None:
                previous = self.sources.get(summary["id"])
                if previous is not None and previous["text"] != summary["text"]:
                    detail = f"{entry['name']} 同一文件版本和筛选列返回了不同合计"
                    self._read_problems.append({"stage": entry["stage"], "artifact_id": entry["artifact_id"],
                                                "code": "sum_inconsistent", "detail": detail})
                    raise ValueError(detail)
                self.sources[summary["id"]] = summary
                response.update(integer_sum=result["integer_sum"], sum_source_id=summary["id"])
        return response

    def fetch(self, queries):
        for query in queries:
            query = {k: v for k, v in query.items() if k in _QUERY_FIELDS}
            entry = self.tables[query["artifact_id"]]
            try:
                response = self._read(entry, query.get("filters", {}), query.get("columns", []),
                                      query.get("start_row", 1), query.get("limit", 8),
                                      **{k: query[k] for k in ("record", "quote") if k in query})
            except ValueError as exc:
                response = {"source_ids": [], "error": str(exc)}
            key = self._key(query)
            self._windows[key] = set(response["source_ids"])
            if not self._windows[key] and response.get("count_source_id"):
                self._windows[key].add(response["count_source_id"])
            if query.get("quote") and response.get("matched") == 1 and len(response["source_ids"]) == 1:
                self._unique_quotes[key] = response["source_ids"][0]
            self.receipts.append({**query, **response, "query_id": f"{self.query_prefix}{len(self.receipts) + 1}"})

    def merge_evidence(self, other):
        """Combine independent, already adjudicated chapter reads for the final evidence report."""
        self.receipts.extend(other.receipts)
        self.sources.update(other.sources)
        for problem in other._read_problems:
            if problem not in self._read_problems:
                self._read_problems.append(problem)

    def restore_citations(self, findings):
        """A previous verdict is reusable only if its exact row is still an adopted source."""
        for finding in findings or ():
            if not isinstance(finding, Mapping):
                continue
            citation = re.search(r"」；依据 (artifact:[^：]+)：「", str(finding.get("detail", "")))
            if not citation or citation[1] in self._restored:
                continue
            if "#count=" in citation[1] or "#sum=" in citation[1]:
                selection = statistic_selection(citation[1], self.tables)
                if selection is None:
                    continue
                ident, query = selection
                column = query.pop("sum_column", self.tables[ident]["table"]["columns"][0])
                try:
                    result = self._read(self.tables[ident], query.pop("filters"),
                                        [column], 1, 1, **query)
                except ValueError:
                    continue
                if citation[1] in (result.get("count_source_id"), result.get("sum_source_id")):
                    self._restored.add(citation[1])
                continue
            ref = self._record_reference(citation[1])
            if ref is None:
                continue
            canonical, record, columns = ref
            ident = canonical.removeprefix("artifact:").partition("#")[0]
            try:
                result = self._read(self.tables[ident], {}, columns, 1, 1, record=record)
            except ValueError:
                continue
            if canonical in result["source_ids"]:
                self._restored.add(canonical)

    def complete_decisions(self, decisions):
        by_id = {r["query_id"]: r for r in self.receipts}
        for item in decisions:
            ids = item.get("source_ids", [])
            for i, ident in enumerate(ids):
                ref = self._record_reference(ident)
                if ref is not None and ref[0] in self.sources:
                    ids[i] = ref[0]
            if "artifact_id" in item:
                item["artifact_id"] = self._canonical_table_id(item["artifact_id"])
            if "query_id" in item:
                query = by_id.get(item["query_id"])
                if query is None:
                    return ["table_checks.query_id 必须来自当前已返回的窗口"]
                for key in ("artifact_id", "scope_id", "claim_quote"):
                    if item.get(key, query[key]) != query[key]:
                        return ["table_checks 的章节、原句和产物必须与查询回执一致"]
                    item[key] = query[key]
            if "artifact_id" not in item:
                return ["未查过的表须填写 artifact_id；已查询的可直接填 query_id"]
        return []

    def finding_problems(self, findings):
        full_table_ids = {f"artifact:{ident}" for ident in self.tables}
        if any(row["source_id"] in full_table_ids for row in findings):
            return ["结果表事实冲突须实际查表，再引用返回的 #row= 记录、#count= 计数或 #sum= 整数合计出处和短引文"]
        return []

    def _complete_windows(self):
        """Track paginated selections that were actually followed through to their end."""
        complete = set()
        finished = set()
        reachable = set()
        windows = []
        for query in sorted(self.receipts, key=lambda r: r.get("start_row", 1)):
            for field in ("count_source_id", "sum_source_id"):
                if query.get(field) in self.sources:
                    complete.add((_anchor(query), query[field]))
            key = (_anchor(query), query.get("record"), query.get("quote", ""), tuple(sorted(query.get("filters", {}).items())),
                   tuple(sorted(query.get("columns", []))))
            start = query.get("start_row", 1)
            if query["source_ids"] and (start == 1 or (key, start) in reachable):
                windows.append((key, start, query))
                reachable.add((key, query["next_row"]))
        for key, start, query in reversed(windows):
            if query["next_row"] is None or (key, query["next_row"]) in finished:
                finished.add((key, start))
                complete.update((key[0], ident) for ident in query["source_ids"])
        return complete

    def original_support_lookups(self, outcomes):
        """Reopen a verified single-row selection under the disputed sentence before deciding."""
        requests = {}
        for outcome in outcomes:
            if outcome["status"] != "original_supported":
                continue
            source = outcome["evidence_id"]
            scope, claim = outcome["scope_id"], outcome["claim_quote"]
            candidates = [r for r in self.receipts if r["scope_id"] == scope and source in r["source_ids"]]
            if any(_compact(r["claim_quote"]) == _compact(claim) for r in candidates):
                continue
            for receipt in candidates:
                if receipt.get("matched") != 1 or receipt.get("next_row") or receipt.get("start_row", 1) != 1:
                    continue
                query = {k: v for k, v in receipt.items() if k in _QUERY_FIELDS}
                query["claim_quote"] = claim
                key = self._key(query)
                if key not in self._windows:
                    requests[key] = query
                break
        return list(requests.values())

    def coverage_problems(self, decisions, findings, corrections, outcomes):
        partial = {ident for ident, row in self.tables.items() if row.get("truncated")}
        hits = {}
        for query in self.receipts:
            hits.setdefault(_anchor(query), set()).update(query["source_ids"])
            for field in ("count_source_id", "sum_source_id"):
                if query.get(field) in self.sources:
                    hits[_anchor(query)].add(query[field])
        seen = set()
        decisions_seen = set()
        used_tables = {anchor[0] for anchor in hits}
        complete = self._complete_windows()
        corrected_sources = {r["id"]: r["source_id"] for r in corrections if not r.get("chapter_only")}
        active_sources = [r["source_id"] for r in findings]
        active_sources.extend(corrected_sources[r["id"]] for r in outcomes
                              if r["status"] != "absent" and r["id"] in corrected_sources)
        for row in outcomes:
            if row["status"] != "original_supported":
                continue
            source = row["evidence_id"]
            key = (source.removeprefix("artifact:").partition("#")[0],
                   row["scope_id"], _compact(row["claim_quote"]))
            if (self._read_problems or (key, source) not in complete
                    or not any(_anchor(d) == key and d["status"] == "checked"
                               and source in d.get("source_ids", ()) for d in decisions)
                    or any(_anchor(d)[1:] == key[1:] and d["status"] == "unresolved" for d in decisions)):
                message = f"{row['id']}：原句的反证须为本轮针对该句查全并确认的记录。"
                windows = [r["query_id"] for r in self.receipts if _anchor(r) == key and source in r["source_ids"]]
                if windows:
                    message += f"本句引用该记录的查询为 {', '.join(windows[-4:])}；查全后在 table_checks 引用对应编号和记录。"
                else:
                    message += "请用该纠正项的完整 old_claim 和原章节查表，其他句子的查询不能用于确认本句。"
                return [message]
            active_sources.append(source)
        for source_id in active_sources:
            if source_id.startswith("artifact:") and ("#row=" in source_id or "#count=" in source_id or "#sum=" in source_id):
                used_tables.add(source_id.removeprefix("artifact:").partition("#")[0])
        for item in decisions:
            key = _anchor(item)
            ident = key[0]
            decision_key = (key, item.get("query_id"))
            if ident not in self.tables or decision_key in decisions_seen or not item["reason"].strip():
                return ["table_checks 须用有效且不重复的表和原句，并说明核对依据"]
            decisions_seen.add(decision_key)
            seen.add(key)
            if item["status"] == "not_used":
                if ident not in partial or ident in used_tables or key[1:] != ("", "") or item.get("source_ids"):
                    return ["not_used 只适用于未经查表且与待核结论无关的节选表，留空原句、章节和来源"]
            elif not self._claim_exists(item):
                return ["table_checks 须引用实际核对的章节与连续原句"]
            elif item["status"] == "checked":
                ids = item.get("source_ids", [])
                restored = {s for s in self._restored if s.startswith(f"artifact:{ident}#")}
                if not ids or not set(ids) <= (hits.get(key, set()) | restored):
                    return ["checked 必须引用为同一论文原句实际查到的记录 id；没有匹配行时标 unresolved"]
                counterexample = any(
                    f["source_id"] in hits.get(key, set()) and f["scope_id"] == key[1]
                    and (_compact(f["claim_quote"]) in key[2] or key[2] in _compact(f["claim_quote"]))
                    for f in findings
                )
                if not counterexample and any((key, source) not in complete and source not in restored for source in ids):
                    return ["查询仍有后续记录，不能据节选确认整组成立。继续翻页、按行键缩小筛选或标 unresolved"]
        if hits.keys() - seen or partial - {key[0] for key in seen}:
            return ["table_checks 必须逐项说明全部已查询原句，并交代每张 partial_preview 表的使用情况"]
        return []

    def evidence_report(self, evidence, review):
        report = {k: evidence[k] for k in ("status", "manifest", "issues")}
        problems = list(evidence.get("problems", []))
        report["problems"] = problems
        if not self.tables:
            return report
        decisions = review.get("table_checks", []) if review is not None else []
        addressed = {item["artifact_id"] for item in decisions}
        handled = [p for p in problems if p["code"] == "text_truncated" and p["artifact_id"] in addressed]
        unresolved = [item for item in decisions if item["status"] == "unresolved"]
        issues = list(report["issues"])
        for p in handled:
            if p["detail"] in issues:
                issues.remove(p["detail"])
        problems = [p for p in problems if p not in handled]
        for problem in self._read_problems:
            issues.append(problem["detail"])
            problems.append(problem)
        for item in unresolved:
            entry = self.tables[item["artifact_id"]]
            detail = f"{entry['name']} 的论文结论尚未核实：{item['reason']}"
            issues.append(detail)
            problems.append({"stage": entry["stage"], "code": "table_claim_unverified",
                             "artifact_id": item["artifact_id"], "scope_id": item["scope_id"],
                             "claim_quote": item["claim_quote"], "detail": detail})
        report.update(preview_status=evidence["status"], table_queries=self.receipts, table_checks=decisions,
                      reopened_source_ids=sorted(self._restored), issues=issues, problems=problems)
        if issues or problems:
            report["status"] = "incomplete"
        elif handled:
            report["status"] = "verified"
        return report
