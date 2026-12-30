"""Claim-scoped lookups of adopted result tables during the final paper review."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any

from .paper_query_count import count_source, statistic_selection, sum_source, valid_evidence_quote

_QUERY_FIELDS = {"artifact_id", "scope_id", "claim_quote", "filters", "columns",
                 "record", "quote", "start_row", "limit"}
_LOOKUP_CONTEXT_CHARS = 24_000
_SOURCE_CONTEXT_CHARS = 40_000
_BATCH_WINDOWS = 16
_CONTINUATION_PAGES = 4

# One synchronous read, keyed by the immutable selection and starting row.
# A failed read is shared across the same selection just like a valid page.
ReadBatch = dict[tuple[tuple[Any, ...], int], dict[str, Any] | ValueError]
_Claim = tuple[str, str, str]


def _compact(text: str) -> str:
    return "".join(text.split())


def _anchor(item: Mapping[str, Any]) -> _Claim:
    return item["artifact_id"], item.get("scope_id", ""), _compact(item.get("claim_quote", ""))


def _read_key(
    entry: Mapping[str, Any], filters: Mapping[str, str], columns: Sequence[str], limit: int,
    *, record: int | None = None, quote: str = "",
) -> tuple[Any, ...]:
    return (entry["artifact_id"], entry["sha256"], tuple(sorted(filters.items())),
            tuple(columns), limit, record, quote)


def _selection(query: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "filters": query.get("filters", {}), "columns": query.get("columns", []),
        "start_row": query.get("start_row", 1), "limit": query.get("limit", 8),
        **{k: query[k] for k in ("record", "quote") if k in query},
    }


def _row_ids(entry: Mapping[str, Any], page: Mapping[str, Any]) -> list[str]:
    indices = ",".join(map(str, page["column_indices"]))
    return [f"artifact:{entry['artifact_id']}#row={row['row']}&cols={indices}" for row in page["rows"]]


def _prompt_lookups(receipts: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Point repeated statistic IDs at the first visible receipt for this exact claim."""
    origins = {}
    for row in receipts:
        if "count_source_id" not in row:
            yield row
            continue
        key = (row["artifact_id"], row["scope_id"], row["claim_quote"], row["count_source_id"],
               row.get("sum_source_id"), row.get("matched"), row.get("integer_sum"),
               row.get("decimal_sum"))
        if key not in origins:
            origins[key] = row["query_id"]
            yield row
            continue
        compact = {k: v for k, v in row.items() if k not in ("count_source_id", "sum_source_id")}
        yield {**compact, "statistics_query_id": origins[key]}


class PaperTableReview:
    def __init__(
        self, evidence: Mapping[str, Any] | None, lookup: Callable[..., dict[str, Any]] | None,
        scopes: Sequence[Mapping[str, str]], *, query_prefix: str = "Q",
        lookup_pages: Callable[..., list[dict[str, Any]]] | None = None,
        lookup_batch: Callable[..., Sequence[list[dict[str, Any]] | ValueError]] | None = None,
    ) -> None:
        self.lookup = lookup
        self.lookup_pages = lookup_pages
        self.lookup_batch = lookup_batch
        # A truncated preview is recoverable by reading the original table.
        # A failed or unknown source check cannot seed a later review.
        problems = (evidence or {}).get("problems", ())
        status = (evidence or {}).get("status")
        self.reusable_sources = (
            (status == "verified" or (status == "incomplete" and bool(problems)))
            and all(p.get("code") == "text_truncated" for p in problems)
        )
        self.window_requests = 0
        self.reopened_windows = 0
        self.prefetched_windows = 0
        self.reader_calls = 0
        self.query_prefix = query_prefix
        self.tables = {
            row["artifact_id"]: row for row in (evidence or {}).get("manifest", ())
            if callable(lookup) and row.get("hash_verified") and isinstance(row.get("table"), Mapping)
        }
        self.scopes = {row["id"]: _compact(row["text"]) for row in scopes}
        self.receipts: list[dict[str, Any]] = []
        self.sources: dict[str, dict[str, Any]] = {}
        self._windows: dict[tuple[Any, ...], set[str]] = {}
        # An evicted window may be reopened. Do not alternate indefinitely
        # between old windows without reaching new evidence or a verdict.
        self._revisited: dict[tuple[Any, ...], str] = {}
        self._last_pages: dict[tuple[Any, ...], tuple[int, tuple[Any, ...], str]] = {}
        self._unique_quotes: dict[tuple[Any, ...], str] = {}
        self._restored: set[str] = set()
        self._read_problems: list[dict[str, Any]] = []
        self._ranked_leader: tuple[str, str, str] | None = None

    def bind_ranked_leader(self, calculation: Mapping[str, Any]) -> None:
        """Use only the identifier from the independently reproduced two-ranking table."""
        artifact = calculation.get("artifact_id")
        selected = calculation.get("selected_ids")
        self._ranked_leader = None
        if not isinstance(artifact, str):
            return
        columns = self.tables.get(artifact, {}).get("table", {}).get("columns")
        if (isinstance(selected, list) and len(selected) == 1
                and isinstance(selected[0], str) and re.fullmatch(r"[\w.-]{1,80}", selected[0])
                and isinstance(columns, list)
                and columns[1:] == [
                    "rank_main", "score_main", "rank_sensitivity", "score_sensitivity",
                ]):
            self._ranked_leader = (artifact, columns[0], selected[0])

    def _leader_score_problem(self, text: str, citations: Sequence[str]) -> str:
        """A real scalar from a neighbouring row still belongs to the wrong subject.

        Only direct attributions to the named main winner need that row. A
        counterexample to a broader ranking claim may use a different player.
        """
        if not self._ranked_leader:
            return ""
        artifact, column, name = self._ranked_leader
        addressed = rf"(?<![a-zA-Z0-9_.-]){re.escape(name)}(?![a-zA-Z0-9_.-])"
        if name.isdecimal():
            addressed = rf"(?:编号(?:为)?|对象|球员|选手)\s*{addressed}"
        if not re.search(
            addressed + r"\s*(?:在主方案中|在主权重下)?(?:的|以)?(?:综合|主方案)?"
            r"得分(?:为|是|等于)?\s*\d",
            text,
        ):
            return ""
        rows = [s for s in citations
                if s.startswith(f"artifact:{artifact}#row=") and s in self.sources]
        if not rows:
            return ""
        for source in rows:
            try:
                cells = json.loads(self.sources[source]["text"])
            except (ValueError, TypeError):
                continue
            if isinstance(cells, dict) and cells.get(column) == name and "score_main" in cells:
                return ""
        return (
            f"为 {name} 指定主方案得分时，须引用同一记录中的 {column} 和 score_main。"
            "请按标识精确查询并核对归属，其他对象的得分不能移用。"
        )

    def context(
        self, *, validation_claims: Sequence[Mapping[str, str]] = (),
        method_claims: Sequence[Mapping[str, str]] = (),
        metric_claims: Sequence[Mapping[str, str]] = (),
    ) -> str:
        queried = {ident.removeprefix("artifact:").partition("#row=")[0]
                   for ident in self.sources if "#row=" in ident}
        catalog = [{"artifact_id": ident, "stage": row["stage"], "name": row["name"],
                    **{k: row[k] for k in ("lane_id", "sha256", "execution_status")
                       if ident in queried and k in row},
                    "partial_preview": row.get("truncated", False), **row["table"]}
                   for ident, row in self.tables.items()]
        recent = []
        earlier: dict[tuple[str, str, str], dict[str, Any]] = {}
        chars = 0
        for receipt in reversed(self.receipts):
            chars += len(json.dumps(receipt, ensure_ascii=False))
            if chars <= _LOOKUP_CONTEXT_CHARS:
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
        payload: dict[str, Any] = {
            "tables": catalog, "lookups": list(_prompt_lookups(reversed(recent))),
            "earlier_lookups": list(earlier.values()), "reopened_source_ids": sorted(self._restored),
        }
        if validation_claims:
            payload["validation_claims"] = validation_claims
        if method_claims:
            payload["method_claims"] = method_claims
        if metric_claims:
            payload["metric_claims"] = metric_claims
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def visible_sources(self) -> list[dict[str, Any]]:
        # Keep recent windows in the prompt. Earlier rows are still independently
        # citable and can be fetched again using their immutable record coordinates.
        selected = []
        chars = 0
        for source in reversed(self.sources.values()):
            if chars + len(source["text"]) > _SOURCE_CONTEXT_CHARS and source["id"] not in self._restored:
                continue
            selected.append(source)
            chars += len(source["text"])
        return list(reversed(selected))

    def prompt_sources(self) -> list[dict[str, Any]]:
        """Row IDs already encode the record and projection. File metadata lives in the catalog."""
        return [
            {"id": row["id"], "text": row["text"]} if "#row=" in row["id"] else row
            for row in self.visible_sources()
        ]

    def _claim_exists(self, item: Mapping[str, Any]) -> bool:
        _, scope, text = _anchor(item)
        return len(text) >= 4 and text in self.scopes.get(scope, "")

    def _canonical_table_id(self, value: str) -> str:
        if value not in self.tables and value.startswith("artifact:"):
            return value.removeprefix("artifact:")
        return value

    def _key(self, query: Mapping[str, Any]) -> tuple[Any, ...]:
        return (*_anchor(query), tuple(sorted(query.get("filters", {}).items())),
                tuple(sorted(query.get("columns", []))), query.get("record"), query.get("quote", ""), query.get("start_row", 1),
                query.get("limit", 8))

    def _record_reference(self, source_id: str) -> tuple[str, int, list[str]] | None:
        match = re.fullmatch(r"artifact:([^#]+)#row=([1-9][0-9]{0,17})&cols=(.+)", source_id)
        if not match:
            return None
        entry = self.tables.get(match[1])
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

    def locate_citations(self, findings: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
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

    def query_problems(self, answer: dict[str, Any]) -> list[str]:
        queries = answer["table_queries"]
        if set(answer) != {"table_queries"} or not queries:
            return ["查表轮只提交非空 table_queries，完成查表后另行返回终审结论"]
        local = set()
        fresh: list[dict[str, Any]] = []
        reused: list[str] = []
        stalled: list[str] = []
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
            # A larger limit cannot reveal more rows on a complete, visible
            # last page. Keep the claim, selection and start row in the key.
            last = self._last_pages.get(key[:-1])
            if last and key[-1] >= last[0] and self._window_visible(last[1], visible_ids):
                reused.append(last[2])
                continue
            prior = last[1] if last and key[-1] >= last[0] else key
            if prior in self._revisited:
                stalled.append(self._revisited[prior])
                continue
            if key in local:
                continue
            local.add(key)
            fresh.append(query)
        if not fresh:
            if stalled:
                ids = ", ".join(list(dict.fromkeys(stalled))[-16:])
                return [f"反复重读 {ids} 未获得新证据。请提交核对结论、缩小范围或查新记录。"
                        "证据不足时如实标 unresolved。"]
            ids = ", ".join(list(dict.fromkeys(reused))[-16:])
            return ["本批请求均已有可见窗口（最多列出最近16项）：" + ids
                    + "。请引用已有查询编号、读取下一页或缩小筛选；不要重复整批请求。"]
        # Normalize only after every request has passed validation. Repeated
        # windows must not veto independent new reads or hide malformed inputs.
        queries[:] = fresh
        return []

    def _window_visible(self, key: tuple[Any, ...], visible_ids: set[str]) -> bool:
        return key in self._windows and self._windows[key] <= visible_ids

    def _prepare_batch(
        self, queries: Sequence[Mapping[str, Any]], batch: ReadBatch,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        """Group physical reads only. The caller issues receipts in the original claim order."""
        if not self.lookup_batch or len(queries) < 2:
            return
        groups: dict[str, dict[tuple[tuple[Any, ...], int], dict[str, Any]]] = {}
        for query in queries:
            ident = query["artifact_id"]
            args = _selection(query)
            start = args.pop("start_row")
            key = (_read_key(self.tables[ident], **args), start)
            if key not in batch:
                groups.setdefault(ident, {})[key] = {**args, "start_row": start}
        for ident, group in groups.items():
            keys = list(group)
            if len(keys) < 2:
                continue
            for index in range(0, len(keys), _BATCH_WINDOWS):
                if cancelled and cancelled():
                    return
                chunk = keys[index:index + _BATCH_WINDOWS]
                self.reader_calls += 1
                results: Sequence[list[dict[str, Any]] | ValueError]
                try:
                    results = self.lookup_batch(self.tables[ident], [group[k] for k in chunk])
                except ValueError as error:
                    # A failed integrity check applies to every request against this file.
                    results = [error] * len(chunk)
                for key, pages in zip(chunk, results, strict=True):
                    batch[key] = pages if isinstance(pages, ValueError) else pages[0]

    def _read(
        self, entry: Mapping[str, Any], filters: Mapping[str, str], columns: list[str],
        start_row: int, limit: int, *, batch: ReadBatch | None = None, page_count: int = 1,
        **selection: Any,
    ) -> dict[str, Any]:
        self.window_requests += 1
        try:
            key = _read_key(entry, filters, columns, limit, **selection)
            if batch is not None and (key, start_row) in batch:
                result = batch[key, start_row]
                if isinstance(result, ValueError):
                    raise result.with_traceback(None)
            elif batch is None or self.lookup_pages is None:
                if self.lookup is None:
                    raise ValueError("当前没有可用的结果表读取接口")
                self.reader_calls += 1
                result = self.lookup(entry, filters=filters, columns=columns, start_row=start_row,
                                     limit=limit, **selection)
            else:
                # Only share verified rows within this one synchronous request.
                # Every claim still gets its own receipt and evidence validation.
                self.reader_calls += 1
                pages = self.lookup_pages(entry, filters=filters, columns=columns,
                                          start_row=start_row, limit=limit,
                                          page_count=page_count, **selection)
                cursor = start_row
                for page in pages:
                    batch[key, cursor] = page
                    following = page["next_row"]
                    if type(following) is not int or following <= cursor:
                        break
                    cursor = following
                result = batch[key, start_row]
                if isinstance(result, ValueError):
                    raise result.with_traceback(None)
        except ValueError as exc:
            if code := getattr(exc, "code", None):
                problem = {"stage": entry["stage"], "artifact_id": entry["artifact_id"], "code": code,
                           "detail": f"{entry['name']} 回查失败：{exc}"}
                if problem not in self._read_problems:
                    self._read_problems.append(problem)
            raise
        ids = _row_ids(entry, result)
        for ident, row in zip(ids, result["rows"], strict=True):
            self.sources.pop(ident, None)
            self.sources[ident] = {"id": ident, "stage": entry["stage"], "text": row["text"],
                                   "role": f"{entry['stage']} {entry['name']} 第 {row['row']} 条数据记录；"
                                           f"SHA256={entry['sha256']}；执行状态={entry['execution_status']}"}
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
        totals = [key for key in ("integer_sum", "decimal_sum") if key in result]
        if len(columns) == 1 and len(totals) == 1:
            statistic = totals[0]
            summary = sum_source(entry, filters, columns[0], statistic, result[statistic],
                                 result["matched"], **selection)
            if summary is not None:
                previous = self.sources.get(summary["id"])
                if previous is not None and previous["text"] != summary["text"]:
                    detail = f"{entry['name']} 同一文件版本和筛选列返回了不同合计"
                    self._read_problems.append({"stage": entry["stage"], "artifact_id": entry["artifact_id"],
                                                "code": "sum_inconsistent", "detail": detail})
                    raise ValueError(detail)
                self.sources[summary["id"]] = summary
                response.update({statistic: result[statistic], "sum_source_id": summary["id"]})
        return response

    def fetch(
        self, queries: Sequence[Mapping[str, Any]], *, batch: ReadBatch | None = None,
        page_count: int = 1,
    ) -> None:
        if batch is None:
            batch = {}
        if page_count == 1:
            self._prepare_batch(queries, batch)
        for query in queries:
            query = {k: v for k, v in query.items() if k in _QUERY_FIELDS}
            entry = self.tables[query["artifact_id"]]
            try:
                response = self._read(entry, **_selection(query), batch=batch, page_count=page_count)
            except ValueError as exc:
                response = {"source_ids": [], "error": str(exc)}
            key = self._key(query)
            query_id = f"{self.query_prefix}{len(self.receipts) + 1}"
            if "error" not in response:
                last = self._last_pages.get(key[:-1])
                prior = last[1] if last and key[-1] >= last[0] else key
                if prior in self._windows:
                    self._revisited[key] = query_id
                else:
                    self._revisited.clear()
            self._windows[key] = set(response["source_ids"])
            if not self._windows[key] and response.get("count_source_id"):
                self._windows[key].add(response["count_source_id"])
            if query.get("quote") and response.get("matched") == 1 and len(response["source_ids"]) == 1:
                self._unique_quotes[key] = response["source_ids"][0]
            if "error" not in response and response["next_row"] is None:
                self._last_pages[key[:-1]] = (len(response["source_ids"]), key, query_id)
            self.receipts.append({**query, **response, "query_id": query_id})

    def fetch_review_queries(self, queries: Sequence[Mapping[str, Any]]) -> None:
        """Only extend an explicit full-text continuation, within the same verified read."""
        if (len(queries) != 1 or not self.lookup_pages or not self.reusable_sources
                or self._read_problems or not self.receipts):
            return self.fetch(queries)
        query = queries[0]
        entry = self.tables[query["artifact_id"]]
        start = query.get("start_row", 1)
        key = self._key(query)
        previous = self.receipts[-1]
        if (not 1 < start <= entry["table"]["rows"] or "record" in query
                or key in self._windows or not previous["source_ids"]
                or previous.get("next_row") != start or previous.get("start_row", 1) >= start
                or self._key(previous)[:-2] != key[:-2]):
            return self.fetch(queries)

        batch: ReadBatch = {}
        self.fetch(queries, batch=batch, page_count=_CONTINUATION_PAGES)
        self._append_cached_pages(query, self.receipts[-1], batch, _CONTINUATION_PAGES - 1)

    def _append_cached_pages(
        self, query: Mapping[str, Any], last: Mapping[str, Any], batch: ReadBatch, maximum: int,
        *, share_display_rows: bool = False,
    ) -> None:
        """Show additional pages from this same read, without another lookup."""
        shown: set[tuple[str, ...]] = set()

        def receipt_size(receipt: Mapping[str, Any]) -> int:
            # The chapter reader shows a repeated selection as a row reference.
            # Charge its full row IDs once and the per-claim metadata every time.
            # Never remove IDs from the actual receipts or share a verdict.
            if share_display_rows and receipt.get("source_ids"):
                rows = tuple(receipt["source_ids"])
                if rows in shown:
                    receipt = {**receipt, "source_ids": ["rows_ref"]}
                shown.add(rows)
            return len(json.dumps(receipt, ensure_ascii=False))

        entry = self.tables[query["artifact_id"]]
        args = _selection(query)
        args.pop("start_row")
        read_key = _read_key(entry, **args)
        # Extra pages must not displace any requested evidence or receipts from the prompt.
        room = _SOURCE_CONTEXT_CHARS - sum(len(s["text"]) for s in self.sources.values())
        budget = _LOOKUP_CONTEXT_CHARS - sum(receipt_size(r) for r in self.receipts)
        for _ in range(maximum):
            cursor = last.get("next_row")
            if (self._read_problems or type(cursor) is not int
                    or not last.get("source_ids")
                    or not last.get("start_row", 1) < cursor <= entry["table"]["rows"]):
                break
            candidate = {**query, "start_row": cursor}
            page = batch.get((read_key, cursor))
            if (not isinstance(page, dict) or not page.get("rows")
                    or self._key(candidate) in self._windows
                    or page["matched"] != last["matched"]
                    or any(page.get(k) != last.get(k) for k in ("integer_sum", "decimal_sum"))):
                break
            projected = {**last, "start_row": cursor, "next_row": page["next_row"],
                         "source_ids": _row_ids(entry, page),
                         "query_id": f"{self.query_prefix}{len(self.receipts) + 1}"}
            room -= sum(len(row["text"]) for row in page["rows"])
            budget -= receipt_size(projected)
            if room < 0 or budget < 0:
                break
            self.fetch([candidate], batch=batch)
            self.prefetched_windows += 1
            last = self.receipts[-1]

    def reopen_queries(
        self, report: Mapping[str, Any], unchanged: set[str], cancelled: Callable[[], bool] | None,
    ) -> None:
        """Replay only query parameters from the accepted draft, never its rows or decisions."""
        if (not self.reusable_sources or not unchanged
                or report.get("status") != "verified" or report.get("problems")
                or self._read_problems or self.receipts):
            return
        versions = {
            row["artifact_id"] for row in report["manifest"]
            if row.get("hash_verified") and row.get("sha256")
            and self.tables.get(row["artifact_id"]) == row
        }
        checked = {
            _anchor(row) for row in report.get("table_checks", ()) if row["status"] == "checked"
        }
        queries = []
        budget = _LOOKUP_CONTEXT_CHARS
        for receipt in report.get("table_queries", ()):
            # Chapter and group receipts are independent of the full-text pass.
            if (not re.fullmatch(r"Q[1-9]\d*", receipt["query_id"])
                    or receipt["scope_id"] not in unchanged or receipt["artifact_id"] not in versions
                    or "error" in receipt or _anchor(receipt) not in checked):
                continue
            budget -= len(json.dumps(receipt, ensure_ascii=False))
            if budget < 0:
                break
            queries.append({k: v for k, v in receipt.items() if k in _QUERY_FIELDS})
        if not queries or self.query_problems({"table_queries": queries}):
            return
        batch: ReadBatch = {}
        self._prepare_batch(queries, batch, cancelled)
        for query in queries:
            if cancelled and cancelled():
                break
            self.fetch([query], batch=batch)
            if "error" not in self.receipts[-1]:
                self.reopened_windows += 1
            if self._read_problems:
                break

    def merge_evidence(self, other: PaperTableReview) -> None:
        """Combine independent, already adjudicated chapter reads for the final evidence report."""
        self.receipts.extend(other.receipts)
        self.sources.update(other.sources)
        for problem in other._read_problems:
            if problem not in self._read_problems:
                self._read_problems.append(problem)

    def restore_citations(self, findings: Sequence[object] | None) -> None:
        """Re-read prior citations from current sources before exposing them to the reviewer."""
        pending = {}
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
                pending[citation[1]] = dict(artifact_id=ident, columns=[column], limit=1, **query)
                continue
            ref = self._record_reference(citation[1])
            if ref is None:
                continue
            canonical, record, columns = ref
            if canonical not in self._restored:
                ident = canonical.removeprefix("artifact:").partition("#")[0]
                pending[canonical] = dict(artifact_id=ident, columns=columns, limit=1, record=record)
        batch: ReadBatch = {}
        self._prepare_batch(list(pending.values()), batch)
        for canonical, query in pending.items():
            try:
                result = self._read(self.tables[query["artifact_id"]], **_selection(query), batch=batch)
            except ValueError:
                continue
            if canonical in (*result["source_ids"], result.get("count_source_id"), result.get("sum_source_id")):
                self._restored.add(canonical)

    def complete_decisions(self, decisions: Sequence[dict[str, Any]]) -> list[str]:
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

    def finding_problems(self, findings: Sequence[Mapping[str, Any]]) -> list[str]:
        full_table_ids = {f"artifact:{ident}" for ident in self.tables}
        if any(row["source_id"] in full_table_ids for row in findings):
            return ["结果表事实冲突须查表并引用 #row= 记录、#count= 计数或 #sum= 列合计及短引文"]
        for row in findings:
            for key in ("explanation", "suggestion", "replacement"):
                if problem := self._leader_score_problem(row.get(key) or "", [row["source_id"]]):
                    return [problem]
        return []

    def _complete_windows(self) -> set[tuple[_Claim, str]]:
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

    def original_support_lookups(
        self, outcomes: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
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

    def coverage_problems(
        self, decisions: Sequence[Mapping[str, Any]], findings: Sequence[Mapping[str, Any]],
        corrections: Sequence[Mapping[str, Any]], outcomes: Sequence[Mapping[str, Any]],
    ) -> list[str]:
        partial = {ident for ident, row in self.tables.items() if row.get("truncated")}
        hits: dict[_Claim, set[str]] = {}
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

    def evidence_report(
        self, evidence: Mapping[str, Any], review: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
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
