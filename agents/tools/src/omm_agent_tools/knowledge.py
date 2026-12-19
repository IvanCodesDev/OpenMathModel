"""knowledge_search / knowledge_read：赛题、获奖论文与项目方法卡片的只读检索。

``knowledge-library.json`` 提供赛题和论文。同目录的 ``method-cards.json`` 提供
方法、常见误用与逐条来源。方案节点和只读工具使用同一份进程内索引。

实现口径（MVP，stdlib-only，纯文件 + 内存，§10.3.4）：
- 分词 = ASCII 词（小写，≥2 字符）+ CJK 字二元组（不引入分词依赖：「调度」
  「排队论」都能召回）+ 受控词表的别名标签（线性规划 ↔ LP ↔ linear programming
  等，文档侧与查询侧打同一个 ``§g<n>`` 记号，做概念层的召回）；
- BM25 排序（k1=1.2，b=0.75）；标题 ×3、关键词 / 建模方向 / 论文 models ×2 加权；
  赛题正文只索引前 ``PROBLEM_CONTENT_INDEX_CHARS`` 字——全文 1.15 MB 进倒排换不来
  召回质量；
- 首次 ``search`` 才建索引（惰性）：API 每 tick 都重新装配节点，装配期付不起
  索引成本；建好后按卡片数不变复用；
- 每条结果都带出处（``source_id`` / ``source_url``）：没有出处的卡不是知识（§10.3.5）；
- 赛题卡聚合「挂接获奖论文用过的模型」（``linked_paper_models``），一次检索就能
  回答「同类题别人用了什么」。

检索策略写死在工具描述里：**先精确后概念，绝不从模糊匹配开始**——题面里的
专名 / 题号 / 竞赛名先查（高 idf 命中），再退到建模方向 / 别名标签这类概念词。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import unicodedata
from array import array
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from omm_agent_core import ToolResult

from .method_external import reviews_for_fields
from .method_cases import reviewed_cases
from .method_vault import GUIDE_ID, MethodRecord, parse_method_vault
from .registry import ToolCallContext, ToolSpec

__all__ = [
    "ALIAS_GROUPS",
    "CARD_KINDS",
    "KNOWLEDGE_LIBRARY_ENV",
    "KNOWLEDGE_READ_TOOL",
    "KNOWLEDGE_SEARCH_TOOL",
    "PROBLEM_CONTENT_INDEX_CHARS",
    "READ_CONTENT_MAX_CHARS",
    "SEARCH_DEFAULT_LIMIT",
    "SEARCH_MAX_LIMIT",
    "KnowledgeCard",
    "KnowledgeLibrary",
    "knowledge_tool_specs",
    "load_knowledge_library",
    "resolve_library_path",
    "tokenize",
]

CARD_KINDS: tuple[str, ...] = ("problem", "paper", "method", "pitfall")
KNOWLEDGE_SEARCH_TOOL = "knowledge_search"
KNOWLEDGE_READ_TOOL = "knowledge_read"
#: 环境变量：显式指定快照路径（部署时快照不一定随源码走）。
KNOWLEDGE_LIBRARY_ENV = "OMM_KNOWLEDGE_LIBRARY"
#: 未显式指定时按顺序查找的仓内快照。
DEFAULT_LIBRARY_CANDIDATES: tuple[str, ...] = (
    "datasets/knowledge/knowledge-library.json",
    "apps/web/src/data/knowledge-library.json",
)
#: 赛题正文进倒排的字数上限（标题 / 关键词 / 摘要 / 建模方向不受此限）。
PROBLEM_CONTENT_INDEX_CHARS = 1500
#: knowledge_read 返回的赛题正文上限（超长截断并标注）。
READ_CONTENT_MAX_CHARS = 6000
SEARCH_DEFAULT_LIMIT = 8
SEARCH_MAX_LIMIT = 20
#: 命中卡片里摘要类字段的截断长度（命中列表是给人 / 模型扫的，不是全文）。
_HIT_TEXT_CHARS = 200

_BM25_K1 = 1.2
_BM25_B = 0.75
_TITLE_WEIGHT = 3
_TAG_WEIGHT = 2
_METHOD_GOAL_WEIGHT = 3
_LINKED_CONTEXT_WEIGHT = 0.5
_OVERVIEW_CONTEXT_WEIGHT = 1.25
_LINKED_MODELS_LIMIT = 12
_LINKED_PAPERS_LIMIT = 20

#: 受控词表（§10.3.3 methods 卡的雏形）：同组任一说法出现即打同一标签。
#: ASCII 说法按词边界匹配（"ga" 不能命中 "game"），中文说法按子串匹配。
#: 有歧义的短缩写（nlp / logistic 等）刻意不收。
ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("线性规划", "lp", "linear programming"),
    ("整数规划", "混合整数规划", "mip", "milp", "ilp", "integer programming"),
    ("非线性规划", "nonlinear programming"),
    ("动态规划", "dp", "dynamic programming"),
    ("多目标", "多目标优化", "多目标规划", "nsga", "nsga-ii", "pareto", "multi-objective"),
    ("遗传算法", "ga", "genetic algorithm"),
    ("模拟退火", "simulated annealing"),
    ("粒子群", "pso", "particle swarm"),
    ("蚁群", "aco", "ant colony"),
    ("启发式", "元启发式", "heuristic", "metaheuristic"),
    ("图论", "网络流", "最短路", "dijkstra", "network flow", "shortest path"),
    ("路径规划", "车辆路径", "旅行商", "vrp", "tsp", "vehicle routing"),
    ("调度", "排程", "scheduling"),
    ("选址", "facility location", "p-median"),
    ("库存", "inventory"),
    ("排队论", "排队", "queueing", "queuing"),
    ("博弈", "博弈论", "game theory", "nash"),
    ("元胞自动机", "cellular automata", "cellular automaton"),
    ("微分方程", "常微分方程", "偏微分方程", "ode", "pde", "differential equation"),
    ("传染病模型", "sir", "seir", "compartmental model"),
    ("马尔可夫", "markov", "hmm"),
    ("蒙特卡洛", "monte carlo", "随机模拟"),
    ("仿真", "离散事件", "simulation", "agent-based"),
    ("回归", "线性回归", "逻辑回归", "regression"),
    ("时间序列", "arima", "sarima", "prophet", "time series", "lstm"),
    ("预测", "forecast", "forecasting", "prediction"),
    ("聚类", "k-means", "kmeans", "dbscan", "层次聚类", "clustering"),
    ("分类", "支持向量机", "svm", "classification", "classifier"),
    ("随机森林", "决策树", "梯度提升", "random forest", "xgboost", "lightgbm", "gbdt", "decision tree"),
    ("神经网络", "深度学习", "neural network", "deep learning", "cnn", "rnn", "transformer", "mlp"),
    ("主成分", "因子分析", "降维", "pca", "principal component"),
    ("层次分析", "综合评价", "熵权", "ahp", "topsis"),
    ("灰色预测", "灰色模型", "gm(1,1)", "grey model", "gray model"),
    ("模糊", "模糊综合评价", "fuzzy"),
    ("贝叶斯", "bayes", "bayesian"),
    ("假设检验", "方差分析", "显著性", "anova", "hypothesis test"),
    ("敏感性分析", "sensitivity analysis"),
    ("插值", "拟合", "interpolation", "curve fitting", "spline"),
    ("图像", "计算机视觉", "image", "computer vision"),
    ("文本", "自然语言", "text mining", "natural language"),
    ("优化", "optimization", "optimisation"),
    ("能源", "电力", "energy", "power grid"),
    ("交通", "traffic", "transportation"),
    ("物流", "供应链", "logistics", "supply chain"),
    ("环境", "生态", "environment", "ecology", "ecological"),
    ("金融", "投资", "资产", "finance", "portfolio"),
    ("排放", "碳", "carbon", "emission"),
    ("水", "水资源", "water"),
)

_ASCII_WORD = re.compile(r"[a-z0-9]+(?:[.\-/][a-z0-9]+)*")
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_CJK_PARTICLES = re.compile(r"[了的和或与及而]")
_HAS_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_CLAUSE_PUNCTUATION = "，,。；;.!?！？"  # noqa: RUF001 - match Chinese and ASCII punctuation
_GOAL_CLAUSE = re.compile(
    rf"[{_CLAUSE_PUNCTUATION}]\s*(?:(?:我们?)?(?:希望|想要|想|需要)|(?:目标|目的)(?:为|是)|"
    rf"(?:we (?:want|need) to|(?:our|the) (?:goal|aim) is to)\b)\s*([^{_CLAUSE_PUNCTUATION}]+)",
    re.IGNORECASE,
)
_COMPOUND_NAME = re.compile(
    r"[A-Za-z]+(?:_[A-Za-z]+)+|[A-Z]?[a-z]+(?:[A-Z][a-z]+)+"
)
_FORMULA_LABEL = re.compile(r"\\(?:text|mathrm)\{([A-Za-z ]+)\}")
_FUNCTION_CALL = re.compile(r"\b([A-Za-z][A-Za-z0-9_]*)\s*\(")
# Recognize a sum divided by the number of summands or the size of its index set.
_AVERAGE_FORMULA = re.compile(
    r"\\frac\{1\}\{(?P<count>[A-Za-z]+)\}\s*\\sum_\{[^{}]+=1\}\^\{(?P=count)\}"
    r"|\\frac\{1\}\{\|(?P<group>[A-Za-z][A-Za-z0-9_]*)\|\}\s*\\sum_\{[^{}]+?\\in\s*(?P=group)\}"
)
_ENGLISH_STOP_WORDS = frozenset({
    "a", "about", "above", "across", "after", "against", "all", "along", "also", "am",
    "among", "an", "and", "another", "any", "are", "around", "as", "at", "be", "been",
    "before", "being", "below", "between", "both", "but", "by", "can", "could", "did", "do",
    "does", "doing", "during", "each", "either", "every", "few", "for", "from", "had", "has",
    "have", "having", "he", "her", "here", "him", "his", "how", "i", "if", "in", "into",
    "is", "it", "its", "less", "many", "may", "me", "might", "more", "most", "must", "my",
    "not", "of", "on", "one", "only", "onto", "or", "other", "our", "out", "over", "own",
    "same", "several", "shall", "she", "should", "so", "some", "such", "than", "that", "the",
    "their", "them", "then", "there", "these", "they", "this", "those", "through", "to",
    "under", "us", "use", "used", "uses", "using", "very", "was", "we", "were", "what",
    "when", "where", "whether", "which", "who", "whom", "whose", "why", "will", "with",
    "within", "without", "would", "you", "your", "while", "two", "three", "four", "five",
    "six", "seven", "eight", "nine", "ten",
})


def _english_terms(text: str) -> set[str]:
    """Share words and adjacent pairs between prose and snake/camel recipe identifiers."""
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text).lower()
    terms: set[str] = set()
    for phrase in re.findall(r"[a-z]+(?:[ _-]+[a-z]+)*", text):
        previous = ""
        for word in re.split(r"[ _-]+", phrase):
            if len(word) < 3 or word in _ENGLISH_STOP_WORDS:
                previous = ""
                continue
            if len(word) > 4 and word.endswith("ies"):
                word = word[:-3] + "y"
            elif len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
                word = word[:-1]
            terms.add(word)
            if previous and word != previous:
                terms.add(f"{previous} {word}")
            previous = word
    return terms


def _method_english_terms(method: MethodRecord) -> set[str]:
    # Keep phrase boundaries between independent quantities and the guide introduction.
    passages = [method.english_introduction, *method.english_scenarios, *method.english_outputs]
    for field in ("python", "r", "matlab"):
        for row in method.claims[field]:
            passages.extend(_COMPOUND_NAME.findall(row["text"]))
            passages.extend(_FUNCTION_CALL.findall(row["text"]))
    for row in method.claims["formula"]:
        formula = row["text"]
        passages.extend(_FORMULA_LABEL.findall(formula))
        if _AVERAGE_FORMULA.search(formula):
            passages.extend(("arithmetic mean", "average"))
    return {term for passage in passages for term in _english_terms(passage)}


_MODELING_CONCEPTS = {
    "center": r"\b(?:centroids?|cent(?:er|re)s?|prototype[s]?)\b|质心|聚类中心",
    "segment": r"\b(?:groups?|segments?|cluster(?:s|ing)?|profiles?)\b|分群|分组|聚类",
    "vertex": r"\b(?:nodes?|vert(?:ex|ices)|junctions?|crossroads|intersections?)\b|节点|路口",
    "path": r"\b(?:paths?|routes?|trips?|journeys?)\b|路径|路线",
    "geodesic": r"\b(?:shortest|fastest|least.cost|lowest.cost)\b|最短|最小费用",
    "importance": r"\b(?:importance|centrality|rank(?:ing)?|critical|vulnerab\w*|disrupt\w*)\b|重要性|中心性|关键节点",
    "periodic": r"\b(?:cyclic|recurring|seasonal\w*|periodic\w*)\b|周期|季节|同月份",
    "month": r"\bmonths?\b|\bmonthly\b|每月|月份|月度",
    "forecast": r"\b(?:forecast\w*|predict\w*|extrapolat\w*)\b|预测|推测|预报",
    "distance": r"\b(?:distance[s]?|length[s]?|mileage|travel time|tolls?)\b|里程|距离|路程",
}
_CONCEPT_PATTERNS = {name: re.compile(pattern, re.I) for name, pattern in _MODELING_CONCEPTS.items()}


def _context_terms(text: str) -> set[str]:
    """Use content words from short guide fields and related problem descriptions."""
    terms = {"concept:" + name for name, pattern in _CONCEPT_PATTERNS.items() if pattern.search(text)}
    for term in _english_terms(text):
        if " " not in term:
            # Permit derivational matches in scenarios; keep exact phrases in the main index.
            for ending in ("ation", "ative", "ment", "ing", "ed"):
                if term.endswith(ending) and len(term) - len(ending) >= 5:
                    term = term[:-len(ending)]
                    break
        terms.add(term)
    for run in _CJK_RUN.findall(_CJK_PARTICLES.sub(" ", text)):
        terms.update(run[i : i + 2] for i in range(len(run) - 1))
    return terms


def _alias_matchers() -> tuple[tuple[str, tuple[str, ...], re.Pattern[str] | None], ...]:
    matchers: list[tuple[str, tuple[str, ...], re.Pattern[str] | None]] = []
    for index, group in enumerate(ALIAS_GROUPS):
        cjk = tuple(phrase for phrase in group if _HAS_CJK.search(phrase))
        ascii_phrases = [phrase for phrase in group if not _HAS_CJK.search(phrase)]
        pattern = None
        if ascii_phrases:
            alternatives = "|".join(re.escape(phrase) for phrase in sorted(ascii_phrases, key=len, reverse=True))
            pattern = re.compile(rf"(?<![a-z0-9])(?:{alternatives})(?![a-z0-9])")
        matchers.append((f"§g{index}", cjk, pattern))
    return tuple(matchers)


_ALIAS_MATCHERS = _alias_matchers()


def tokenize(text: str) -> list[str]:
    """文本 → 记号列表（ASCII 词 + CJK 字二元组；单字 CJK 串保留原字）。"""
    lowered = text.lower()
    tokens: list[str] = _ASCII_WORD.findall(lowered)
    tokens = [token for token in tokens if len(token) >= 2]
    for run in _CJK_RUN.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
            continue
        tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def alias_tags(text: str) -> list[str]:
    """文本里出现的受控词表标签（每组至多一次）。"""
    lowered = text.lower()
    tags: list[str] = []
    for tag, cjk_phrases, ascii_pattern in _ALIAS_MATCHERS:
        if any(phrase in lowered for phrase in cjk_phrases) or (
            ascii_pattern is not None and ascii_pattern.search(lowered)
        ):
            tags.append(tag)
    return tags


def _clean_strs(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    cleaned: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _optional_text(value: Any) -> str | None:
    text = _text(value)
    return text or None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


_READABLE = re.compile(r"[A-Za-z\u3400-\u4dbf\u4e00-\u9fff]")


def _readable_title(title: str, fallback: str) -> str:
    """封面解析失败的标题（如 ``!!!!"#$%``）没有任何字母 / 汉字：换成可读的兜底。"""
    return title if _READABLE.search(title) else fallback


def _competition_key(value: str) -> str:
    """Accept compact, spaced and full-width problem codes, including 2024 年 MCM C 题."""
    normalized = "".join(unicodedata.normalize("NFKC", value).casefold().split())
    return re.sub(r"^(\d{4})年", r"\1", normalized).removesuffix("题")


def _record_digest(record: Mapping[str, Any]) -> str:
    """Fingerprint the catalog entry, independently of the linked file's digest."""
    data = json.dumps(dict(record), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _source_digest(value: Any) -> str:
    raw = _text(value).lower()
    return raw if re.fullmatch(r"[0-9a-f]{64}", raw) else ""


def _blocks_text(blocks: Any) -> str:
    """content_blocks → 纯文本（heading / paragraph / list_item / code 取 text，
    table 取单元格，image / document_break 跳过）。"""
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        kind = block.get("type")
        if kind == "table":
            for row in block.get("rows") or []:
                if isinstance(row, list):
                    parts.append(" | ".join(str(cell) for cell in row))
            continue
        if kind in ("image", "document_break"):
            continue
        text = _text(block.get("text"))
        if text:
            parts.append(text)
    return "\n".join(parts)


@dataclass(frozen=True)
class KnowledgeCard:
    """一张可检索的卡片，id 带类别前缀。"""

    id: str
    kind: str
    raw_id: str
    title: str
    year: int | None
    competition: str
    code: str
    source_id: str
    source_url: str
    problem_type: str = ""
    modeling_directions: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    summary: str = ""
    content: str = ""
    data_requirement: str = ""
    attachments: tuple[str, ...] = ()
    award: str = ""
    models: tuple[str, ...] = ()
    innovation: str = ""
    institution: str = ""
    problem_id: str | None = None
    full_text_url: str = ""
    access_scope: str = ""
    method: MethodRecord | None = None
    source_sha256: str = ""
    record_sha256: str = ""
    title_is_fallback: bool = False

    def filter_text(self) -> str:
        """task_type 过滤用的口径：题型 + 建模方向（论文借挂接赛题的，见 library）。"""
        return " ".join((self.problem_type, *self.modeling_directions)).lower()


def _problem_card(record: Mapping[str, Any]) -> KnowledgeCard | None:
    raw_id = _text(record.get("id"))
    title = _text(record.get("title"))
    if not raw_id or not title:
        return None
    attachments = tuple(
        _text(item.get("title"))
        for item in record.get("attachments") or []
        if isinstance(item, Mapping) and _text(item.get("title"))
    )
    pdf = record.get("source_pdf")
    return KnowledgeCard(
        id=f"problem:{raw_id}",
        kind="problem",
        raw_id=raw_id,
        title=title,
        year=_int_or_none(record.get("year")),
        competition=_text(record.get("competition")),
        code=_text(record.get("code")),
        source_id=_text(record.get("source_id")),
        source_url=_text(record.get("source_url")),
        problem_type=_text(record.get("problem_type")),
        modeling_directions=tuple(_clean_strs(record.get("modeling_directions"))),
        keywords=tuple(_clean_strs(record.get("keywords"))),
        summary=_text(record.get("summary")),
        content=_blocks_text(record.get("content_blocks")),
        data_requirement=_text(record.get("data_requirement")),
        attachments=attachments,
        source_sha256=_source_digest(pdf.get("sha256")) if isinstance(pdf, Mapping) else "",
        record_sha256=_record_digest(record),
        access_scope=_text(record.get("access_scope")),
    )


def _paper_card(record: Mapping[str, Any]) -> KnowledgeCard | None:
    raw_id = _text(record.get("id"))
    title = _text(record.get("title"))
    linked = _text(record.get("problem_id"))
    code = _text(record.get("problem_code"))
    if not raw_id or (not title and not (code and _text(record.get("source_url")))):
        return None
    fallback = f"{code or _text(record.get('competition'))} 论文（标题解析失败）"
    if not title:
        # A catalog label identifies an untitled record without inventing a paper title.
        fallback = f"{code} · {_text(record.get('team_id')) or raw_id}（题名缺失）"
    return KnowledgeCard(
        id=f"paper:{raw_id}",
        kind="paper",
        raw_id=raw_id,
        title=_readable_title(title, fallback),
        title_is_fallback=not bool(_READABLE.search(title)),
        source_sha256=_source_digest(record.get("source_sha256")),
        record_sha256=_record_digest(record),
        year=_int_or_none(record.get("year")),
        competition=_text(record.get("competition")),
        code=code,
        source_id=_text(record.get("source_id")),
        source_url=_text(record.get("source_url")),
        summary=_text(record.get("summary")),
        award=_text(record.get("award")),
        models=tuple(_clean_strs(record.get("models"))),
        innovation=_text(record.get("innovation")),
        institution=_text(record.get("institution")),
        problem_id=f"problem:{linked}" if linked else None,
        full_text_url=_text(record.get("full_text_url")),
        access_scope=_text(record.get("access_scope")),
    )


@dataclass
class _Index:
    postings: dict[str, tuple[array[int], array[int]]]
    doc_len: array[int]
    avg_len: float
    doc_count: int
    english_method_postings: dict[str, list[int]]
    method_context: dict[str, dict[int, float]]
    method_count: int


class KnowledgeLibrary:
    """卡片库：加载 → （惰性）倒排 → ``search`` / ``read``（实现 core 的 KnowledgePort）。"""

    def __init__(
        self,
        problems: Iterable[Mapping[str, Any]] = (),
        papers: Iterable[Mapping[str, Any]] = (),
        *,
        methods: Iterable[MethodRecord] = (),
        source: str = "",
        dataset_version: str = "",
        unavailable_reason: str = "",
    ) -> None:
        self.source = source
        self.dataset_version = dataset_version
        self.unavailable_reason = unavailable_reason
        self.method_vault_issue = ""
        self.method_vault_sha256 = ""
        self._reviewed_cases: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.method_cases_issue = ""
        self._cards: list[KnowledgeCard] = []
        self._by_id: dict[str, int] = {}
        self._problem_codes: dict[str, list[int]] = defaultdict(list)
        self._paper_codes: dict[str, list[int]] = defaultdict(list)
        self._linked_papers: dict[str, list[int]] = defaultdict(list)
        for record in problems:
            card = _problem_card(record) if isinstance(record, Mapping) else None
            if card is not None and card.id not in self._by_id:
                if card.code:
                    self._problem_codes[_competition_key(card.code)].append(len(self._cards))
                self._by_id[card.id] = len(self._cards)
                self._cards.append(card)
        for record in papers:
            card = _paper_card(record) if isinstance(record, Mapping) else None
            if card is not None and card.id not in self._by_id:
                self._by_id[card.id] = len(self._cards)
                self._cards.append(card)
                if card.code and card.problem_id not in self._by_id:
                    # Historical catalogs may cover years without an accompanying problem.
                    self._paper_codes[_competition_key(card.code)].append(self._by_id[card.id])
                if card.problem_id:
                    self._linked_papers[card.problem_id].append(self._by_id[card.id])
        self._linked_methods: dict[str, list[str]] = defaultdict(list)
        self._method_names: dict[str, list[int]] = defaultdict(list)
        for method in methods:
            for kind in ("method", "pitfall"):
                identifier = f"{kind}:{method.slug}"
                if identifier in self._by_id:
                    raise ValueError(f"duplicate method card: {identifier}")
                self._by_id[identifier] = len(self._cards)
                self._cards.append(KnowledgeCard(
                    id=identifier, raw_id=method.slug, kind=kind,
                    title=method.title if kind == "method" else f"{method.title}的常见误用",
                    year=None, competition="", code=method.slug, source_id=GUIDE_ID,
                    source_url=method.source_url, access_scope="project_guide",
                    problem_type=method.category,
                    keywords=tuple(dict.fromkeys((method.title, method.slug, method.slug.replace("-", " "), *method.aliases))),
                    summary=method.excerpt(kind), content=method.search_text(kind), method=method,
                ))
                card = self._cards[-1]
                for name in {v.casefold() for v in (card.id, card.title, *card.keywords)}:
                    self._method_names[name].append(self._by_id[identifier])
            for problem in method.related:
                self._linked_methods[f"problem:{problem}"].append(f"method:{method.slug}")
        self._index: _Index | None = None
        self._lock = threading.Lock()

    # -- construction helpers --------------------------------------------------

    @classmethod
    def empty(cls, reason: str = "") -> "KnowledgeLibrary":
        return cls(unavailable_reason=reason or "知识库为空")

    @classmethod
    def from_payload(
        cls, payload: Mapping[str, Any], *, source: str = "", method_vault: Path | None = None,
    ) -> "KnowledgeLibrary":
        if not isinstance(payload, Mapping):
            raise ValueError("knowledge library payload must be a JSON object")
        methods: tuple[MethodRecord, ...] = ()
        issue = ""
        digest = ""
        if method_vault is not None:
            try:
                raw = method_vault.read_bytes()
                methods = parse_method_vault(raw)
                digest = hashlib.sha256(raw).hexdigest()
            except FileNotFoundError:
                pass  # Old deployments ship a standalone problem/paper snapshot.
            except (OSError, ValueError) as exc:
                issue = str(exc)
        library = cls(payload.get("problems") or [], payload.get("papers") or [], methods=methods,
                      source=source, dataset_version=_text(payload.get("dataset_version")))
        library.method_vault_issue = issue
        library.method_vault_sha256 = digest
        if method_vault is not None and methods:
            try:
                cases = json.loads(method_vault.with_name("method-cases.json").read_bytes())
                introductions = {m.slug: m.claims["introduction"][0]["sha256"] for m in methods}
                for ident, row in reviewed_cases(cases, introductions).items():
                    library._reviewed_cases[row["method"]].append({"id": ident, **row})
            except FileNotFoundError:
                pass
            except (ValueError, OSError) as exc:
                library.method_cases_issue = str(exc)
        return library

    @staticmethod
    def method_vault_path(file: Path) -> Path | None:
        return file.with_name("method-cards.json") if file.name == "knowledge-library.json" else None

    @classmethod
    def from_path(cls, path: str | os.PathLike[str]) -> "KnowledgeLibrary":
        file = Path(path)
        return cls.from_payload(json.loads(file.read_bytes()), source=str(file),
                                method_vault=cls.method_vault_path(file))

    # -- introspection -----------------------------------------------------------

    @property
    def available(self) -> bool:
        return bool(self._cards)

    @property
    def stats(self) -> dict[str, Any]:
        counts = Counter(card.kind for card in self._cards)
        return {
            "available": self.available,
            "problems": counts["problem"],
            "papers": counts["paper"],
            "methods": counts["method"],
            "pitfalls": counts["pitfall"],
            "method_vault_issue": self.method_vault_issue,
            "method_cases_issue": self.method_cases_issue,
            "method_vault_sha256": self.method_vault_sha256,
            "source": self.source,
            "dataset_version": self.dataset_version,
            "indexed": self._index is not None,
        }

    def __len__(self) -> int:
        return len(self._cards)

    # -- indexing --------------------------------------------------------------------

    def _card_terms(self, card: KnowledgeCard) -> Counter[str]:
        terms: Counter[str] = Counter()
        for _ in range(_TITLE_WEIGHT):
            terms.update(tokenize(card.title))
        boosted = " ".join((card.problem_type, *card.modeling_directions, *card.keywords, *card.models))
        for _ in range(2):
            terms.update(tokenize(boosted))
        plain = " ".join((card.competition, card.code, card.summary, card.innovation, card.award))
        terms.update(tokenize(plain))
        if card.content:
            terms.update(tokenize(card.content[:PROBLEM_CONTENT_INDEX_CHARS]))
        semantic = " ".join(
            (card.title, boosted, card.summary, card.innovation, card.content[:PROBLEM_CONTENT_INDEX_CHARS])
        )
        for tag in alias_tags(semantic):
            terms[tag] += _TAG_WEIGHT
        return terms

    def _method_passages(self, method: MethodRecord) -> Iterable[tuple[str, float]]:
        # Index weaker fields first so a direct claim wins even if a linked problem repeats it.
        for related in method.related:
            linked = self._by_id.get(f"problem:{related}")
            if linked is not None:
                problem = self._cards[linked]
                yield f"{problem.title}. {problem.summary}", _LINKED_CONTEXT_WEIGHT
        for text in (*method.english_scenarios, *method.english_outputs):
            yield text, 1.0
        for field in ("scenarios", "input", "output", "metrics"):
            for row in method.claims[field]:
                yield row["text"], 1.0
        yield method.english_introduction, _OVERVIEW_CONTEXT_WEIGHT
        for field in ("introduction", "subtitle"):
            for row in method.claims[field]:
                yield row["text"], _OVERVIEW_CONTEXT_WEIGHT

    def _build_index(self) -> _Index:
        postings: dict[str, tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
        english_method_postings: dict[str, list[int]] = defaultdict(list)
        method_context: dict[str, dict[int, float]] = defaultdict(dict)
        method_count = 0
        doc_len = array("L")
        for doc_id, card in enumerate(self._cards):
            if card.kind == "method" and card.method is not None:
                method_count += 1
                for term in _method_english_terms(card.method):
                    english_method_postings[term].append(doc_id)
                for passage, weight in self._method_passages(card.method):
                    for term in _context_terms(passage):
                        method_context[term][doc_id] = weight
            terms = self._card_terms(card)
            doc_len.append(sum(terms.values()))
            for term, tf in terms.items():
                ids, tfs = postings[term]
                ids.append(doc_id)
                tfs.append(min(tf, 65535))
        packed = {
            term: (array("L", ids), array("H", tfs)) for term, (ids, tfs) in postings.items()
        }
        count = len(self._cards)
        avg_len = (sum(doc_len) / count) if count else 0.0
        return _Index(
            postings=packed, doc_len=doc_len, avg_len=avg_len or 1.0, doc_count=count,
            english_method_postings=english_method_postings, method_context=method_context,
            method_count=method_count,
        )

    def ensure_index(self) -> None:
        if self._index is not None:
            return
        with self._lock:
            if self._index is None:
                self._index = self._build_index()

    # -- query -------------------------------------------------------------------------

    @staticmethod
    def query_terms(query: str) -> list[str]:
        """查询 → 去重记号（词 + 二元组 + 别名标签）；空查询 → []。"""
        seen: dict[str, None] = {}
        for token in tokenize(query):
            seen.setdefault(token, None)
        for tag in alias_tags(query):
            seen.setdefault(tag, None)
        return list(seen)

    def _scores(self, terms: Sequence[str]) -> dict[int, float]:
        index = self._index
        assert index is not None
        scores: dict[int, float] = defaultdict(float)
        n_docs = index.doc_count
        for term in terms:
            posting = index.postings.get(term)
            if posting is None:
                continue
            ids, tfs = posting
            df = len(ids)
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            for doc_id, tf in zip(ids, tfs):
                norm = _BM25_K1 * (1.0 - _BM25_B + _BM25_B * index.doc_len[doc_id] / index.avg_len)
                scores[doc_id] += idf * tf * (_BM25_K1 + 1.0) / (tf + norm)
        return scores

    def _matches_task_type(self, card: KnowledgeCard, needle: str) -> bool:
        if needle in card.filter_text():
            return True
        if card.kind == "paper" and card.problem_id:
            linked = self._by_id.get(card.problem_id)
            if linked is not None and needle in self._cards[linked].filter_text():
                return True
        return False

    def _english_method_scores(self, query: str) -> dict[int, float]:
        index = self._index
        assert index is not None
        matched: Counter[int] = Counter()
        scores: dict[int, float] = defaultdict(float)
        for term in sorted(_english_terms(query)):
            ids = index.english_method_postings.get(term)
            if ids:
                idf = math.log((1 + index.method_count) / len(ids))
                for doc_id in ids:
                    matched[doc_id] += 1
                    scores[doc_id] += idf
        # Require corroborating terms, whether they come from the guide or the recipe.
        return {doc_id: score for doc_id, score in scores.items() if matched[doc_id] >= 2}

    def _method_context_scores(self, query: str) -> dict[int, float]:
        index = self._index
        assert index is not None
        terms = _context_terms(query)
        if len(terms) < 2:
            return {}
        scores: dict[int, float] = defaultdict(float)
        direct: set[int] = set()
        for term in sorted(terms):
            entries = index.method_context.get(term)
            if entries:
                idf = math.log((1 + index.method_count) / len(entries))
                for doc_id, weight in entries.items():
                    scores[doc_id] += weight * idf * (3 if term.startswith("concept:") else 1)
                    if weight > _LINKED_CONTEXT_WEIGHT:
                        direct.add(doc_id)
        return {doc_id: scores[doc_id] for doc_id in direct}

    def search(
        self,
        query: str,
        *,
        kind: str | None = None,
        task_type: str | None = None,
        limit: int = SEARCH_DEFAULT_LIMIT,
    ) -> list[dict[str, Any]]:
        """先按卡片 ID 或完整题号定位，其余查询用 BM25 排序。两种路径均按类型过滤。"""
        if kind is not None and kind not in CARD_KINDS:
            raise ValueError(f"unknown card kind {kind!r}; expected one of {CARD_KINDS}")
        limit = max(1, min(int(limit), SEARCH_MAX_LIMIT))
        needle = str(task_type or "").strip().lower()
        query = str(query or "").strip()
        # Never replace a missing or filtered card with a similarly named one.
        if query.partition(":")[0] in CARD_KINDS and ":" in query and " " not in query:
            card = self._lookup(query)
            if card is None or (kind and card.kind != kind):
                return []
            if needle and not self._matches_task_type(card, needle):
                return []
            return [self._hit(card, 1.0)]
        # A full competition code can match dozens of papers. Keep only
        # explicit links to this problem; BM25 alone can confuse C and D.
        code = _competition_key(query)
        problems = self._problem_codes.get(code, ())
        papers = self._paper_codes.get(code, ())
        if problems or papers:
            candidates = list(problems)
            for index in problems:
                candidates.extend(self._linked_papers.get(self._cards[index].id, ()))
            if not problems:
                candidates.extend(papers)
            exact_hits = []
            for index in candidates:
                card = self._cards[index]
                if kind and card.kind != kind:
                    continue
                if needle and not self._matches_task_type(card, needle):
                    continue
                exact_hits.append(self._hit(card, 2.0 if card.kind == "problem" else 1.0))
                if len(exact_hits) == limit:
                    break
            return exact_hits
        if re.fullmatch(r"\d{4}(?:mcm|icm|cumcm|apmcm|cpmcm|mathorcup|华数杯|泰迪杯)(?:中文)?[a-z]", code):
            # A specific but unavailable year/problem must not retrieve another year.
            return []
        terms = self.query_terms(query)
        if not terms or not self._cards:
            return []
        self.ensure_index()
        goal = _GOAL_CLAUSE.search(query) if kind in ("method", "pitfall") else None
        if goal:
            # Retain input conditions, but weight the requested outcome over the preamble.
            terms.extend(self.query_terms(goal[1]) * (_METHOD_GOAL_WEIGHT - 1))
        if kind == "method":
            terms = [term for term in terms if term not in _ENGLISH_STOP_WORDS]
        scores = self._scores(terms)
        if kind == "method":
            for doc_id, extra in self._english_method_scores(query).items():
                scores[doc_id] = scores.get(doc_id, 0.0) + extra
            for doc_id, extra in self._method_context_scores(goal[1] if goal else query).items():
                scores[doc_id] = scores.get(doc_id, 0.0) + extra
        if kind in (None, "method", "pitfall"):
            # A related method can mention the requested name many times (CRITIC vs 熵权法).
            # Reserve the first rank for an explicitly named guide entry.
            exact = query.strip().casefold()
            bonus = max(scores.values(), default=0.0) + 1.0
            for doc_id in self._method_names.get(exact, ()):
                card = self._cards[doc_id]
                if kind is not None and kind != card.kind:
                    continue
                if kind is None and card.kind == "pitfall" and exact not in (card.id, card.title.casefold()):
                    continue
                scores[doc_id] = scores.get(doc_id, 0.0) + bonus
        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        hits: list[dict[str, Any]] = []
        for doc_id, score in ranked:
            card = self._cards[doc_id]
            if kind is not None and card.kind != kind:
                continue
            if needle and not self._matches_task_type(card, needle):
                continue
            hits.append(self._hit(card, score))
            if len(hits) >= limit:
                break
        return hits

    def read(self, card_id: str) -> dict[str, Any] | None:
        """全卡：赛题带正文（截断标注）与挂接论文清单；论文带全部元数据与全文链接。"""
        card = self._lookup(card_id)
        if card is None:
            return None
        payload = self._hit(card, None)
        payload.pop("score", None)
        if card.record_sha256:
            payload["record_sha256"] = card.record_sha256
        if card.method is not None:
            payload.update(card.method.details(card.kind))
            payload["aliases"] = list(card.method.aliases)
            if card.kind == "pitfall" and self._reviewed_cases.get(card.method.slug):
                payload["reviewed_cases"] = [dict(row, returned=list(row["returned"]))
                                            for row in self._reviewed_cases[card.method.slug]]
        elif card.kind == "problem":
            payload["summary"] = card.summary
            if card.content:
                payload["evidence_scope"] = "problem_text"
            payload["data_requirement"] = card.data_requirement
            payload["attachments"] = list(card.attachments)
            payload["content"] = card.content[:READ_CONTENT_MAX_CHARS]
            payload["content_truncated"] = len(card.content) > READ_CONTENT_MAX_CHARS
            payload["content_chars"] = len(card.content)
            payload["linked_papers"] = [
                {
                    "id": paper.id,
                    "title": paper.title,
                    "year": paper.year,
                    "award": paper.award,
                    "models": list(paper.models),
                    "source_id": paper.source_id,
                    "source_url": paper.source_url,
                    "access_scope": paper.access_scope,
                    "title_is_fallback": paper.title_is_fallback,
                }
                for paper in self._linked(card.id)[:_LINKED_PAPERS_LIMIT]
            ]
            if card.id in self._linked_methods:
                payload["related_methods"] = list(self._linked_methods[card.id])
        else:
            payload["summary"] = card.summary
            payload["innovation"] = card.innovation
            linked = self._by_id.get(card.problem_id or "")
            payload["problem_title"] = self._cards[linked].title if linked is not None else None
        return payload

    # -- helpers ------------------------------------------------------------------------

    def _lookup(self, card_id: str) -> KnowledgeCard | None:
        wanted = str(card_id or "").strip()
        if not wanted:
            return None
        index = self._by_id.get(wanted)
        if index is None:
            # 容忍无前缀 id（模型抄卡片 id 时常把前缀丢了）：唯一匹配才认
            candidates = [self._by_id[f"{kind}:{wanted}"] for kind in CARD_KINDS if f"{kind}:{wanted}" in self._by_id]
            if len(candidates) != 1:
                return None
            index = candidates[0]
        return self._cards[index]

    def _linked(self, problem_card_id: str) -> list[KnowledgeCard]:
        return [self._cards[index] for index in self._linked_papers.get(problem_card_id, [])]

    def linked_paper_models(self, problem_card_id: str) -> list[dict[str, Any]]:
        """挂接获奖论文用过的模型，按出现次数降序、同次数按首次出现序。"""
        counts: Counter[str] = Counter()
        order: dict[str, int] = {}
        for paper in self._linked(problem_card_id):
            for model in paper.models:
                counts[model] += 1
                order.setdefault(model, len(order))
        ranked = sorted(counts.items(), key=lambda item: (-item[1], order[item[0]]))
        return [{"model": model, "count": count} for model, count in ranked[:_LINKED_MODELS_LIMIT]]

    def _hit(self, card: KnowledgeCard, score: float | None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": card.id,
            "kind": card.kind,
            "title": card.title,
            "year": card.year,
            "competition": card.competition,
            "code": card.code,
            "source_id": card.source_id,
            "source_url": card.source_url,
            "access_scope": card.access_scope,
        }
        if self.dataset_version and card.method is None:
            payload["dataset_version"] = self.dataset_version
        if card.source_sha256:
            payload["source_sha256"] = card.source_sha256
        if card.title_is_fallback:
            payload["title_is_fallback"] = True
        if score is not None:
            payload["score"] = round(score, 3)
        if card.method is not None:
            method = card.method
            payload.update({
                "category": method.category, "summary": _clip(card.summary, _HIT_TEXT_CHARS),
                "evidence_scope": "method_guide",
                "source_sha256": method.sources["guide"]["sha256"],
                "source_loc": f"L{method.line}",
                "related_problems": [f"problem:{p}" for p in method.related if f"problem:{p}" in self._by_id],
            })
            other = "pitfall" if card.kind == "method" else "method"
            payload["related_card"] = f"{other}:{method.slug}"
        elif card.kind == "problem":
            payload.update(
                {
                    "problem_type": card.problem_type,
                    "evidence_scope": "problem_summary",
                    "modeling_directions": list(card.modeling_directions),
                    "keywords": list(card.keywords),
                    "summary": _clip(card.summary, _HIT_TEXT_CHARS),
                    "linked_paper_count": len(self._linked_papers.get(card.id, [])),
                    "linked_paper_models": self.linked_paper_models(card.id),
                }
            )
        else:
            payload.update(
                {
                    "award": card.award,
                    "models": list(card.models),
                    "institution": card.institution,
                    "evidence_scope": (
                        "paper_metadata" if card.access_scope == "metadata_only"
                        or not (card.summary or card.innovation) else "paper_summary"
                    ),
                    "problem_id": card.problem_id if card.problem_id in self._by_id else None,
                    "summary": _clip(card.summary, _HIT_TEXT_CHARS),
                    "innovation": _clip(card.innovation, _HIT_TEXT_CHARS),
                    "full_text_url": card.full_text_url,
                }
            )
        return payload


# ── 加载与缓存 ────────────────────────────────────────────────────────────────


def _repo_root() -> Path:
    # agents/tools/src/omm_agent_tools/knowledge.py → 仓库根（editable 安装下成立；
    # 打包部署时靶不中，走环境变量显式指定）。
    return Path(__file__).resolve().parents[4]


def resolve_library_path(path: str | os.PathLike[str] | None = None) -> Path | None:
    """显式路径 → ``OMM_KNOWLEDGE_LIBRARY`` → 仓内候选；都不存在 → None。"""
    if path is not None:
        candidate = Path(path)
        return candidate if candidate.is_file() else None
    env_value = os.environ.get(KNOWLEDGE_LIBRARY_ENV, "").strip()
    if env_value:
        candidate = Path(env_value)
        return candidate if candidate.is_file() else None
    root = _repo_root()
    for relative in DEFAULT_LIBRARY_CANDIDATES:
        candidate = root / relative
        if candidate.is_file():
            return candidate
    return None


_CACHE: dict[str, tuple[tuple[int, int | None, int | None], KnowledgeLibrary]] = {}
_CACHE_LOCK = threading.Lock()


def load_knowledge_library(path: str | os.PathLike[str] | None = None) -> KnowledgeLibrary:
    """进程内缓存的加载入口：找不到 / 解析失败 → ``available=False`` 的空库（记原因，不抛）。

    缓存键 = 解析后的绝对路径，mtime 变了重新加载（快照被重新导出时不用重启进程）。
    """
    resolved = resolve_library_path(path)
    if resolved is None:
        wanted = str(path) if path is not None else (
            os.environ.get(KNOWLEDGE_LIBRARY_ENV, "").strip() or " / ".join(DEFAULT_LIBRARY_CANDIDATES)
        )
        return KnowledgeLibrary.empty(f"知识库快照不存在：{wanted}")
    key = str(resolved.resolve())
    try:
        sidecar_mtime = None
        sidecar = KnowledgeLibrary.method_vault_path(resolved)
        if sidecar is not None:
            try:
                sidecar_mtime = sidecar.stat().st_mtime_ns
            except OSError:
                pass
        cases_file = resolved.with_name("method-cases.json")
        mtime = (resolved.stat().st_mtime_ns, sidecar_mtime,
                 cases_file.stat().st_mtime_ns if cases_file.is_file() else None)
    except OSError as exc:
        return KnowledgeLibrary.empty(f"知识库快照不可读：{exc}")
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        try:
            library = KnowledgeLibrary.from_path(resolved)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            library = KnowledgeLibrary.empty(f"知识库快照解析失败（{resolved.name}）：{exc}")
        _CACHE[key] = (mtime, library)
        return library


# ── ToolBus 规格（只读；worker `_open_run` 与 API `_build_tool_invoker` 两个装配点注册）─────


def knowledge_tool_specs(library: Any) -> list[ToolSpec]:
    """两个只读工具：``knowledge_search`` / ``knowledge_read``（tier=readonly）。

    ``library`` 按鸭子 KnowledgePort 使用（``search`` / ``read``）：装配方注入的
    通常是 :class:`KnowledgeLibrary`，但测试替身与其它端口实现也能直接注册——
    ``available`` / ``unavailable_reason`` 缺席时按「可用」处理。
    """

    def search_handler(arguments: dict[str, Any], _ctx: ToolCallContext) -> ToolResult:
        query = str(arguments.get("query") or "").strip()
        if not query:
            return ToolResult(status="failed", error="query 不能为空")
        kind = _optional_text(arguments.get("kind"))
        if kind is not None and kind not in CARD_KINDS:
            return ToolResult(
                status="failed", error=f"kind 只能是 {' / '.join(CARD_KINDS)}，收到 {kind!r}"
            )
        task_type = _optional_text(arguments.get("task_type"))
        raw_limit = arguments.get("limit", SEARCH_DEFAULT_LIMIT)
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return ToolResult(status="failed", error=f"limit 必须是整数，收到 {raw_limit!r}")
        if not getattr(library, "available", True):
            return ToolResult(
                status="succeeded",
                output={
                    "query": query,
                    "hits": [],
                    "total": 0,
                    "note": getattr(library, "unavailable_reason", None) or "知识库不可用",
                },
            )
        hits = library.search(query, kind=kind, task_type=task_type, limit=limit)
        output: dict[str, Any] = {"query": query, "hits": hits, "total": len(hits)}
        if kind:
            output["kind"] = kind
        if task_type:
            output["task_type"] = task_type
        if kind in ("method", "pitfall") and (
            vault_issue := getattr(library, "method_vault_issue", None)
        ):
            output["note"] = f"方法卡快照读取失败：{vault_issue}"
        elif not hits:
            output["note"] = "未命中：先换更精确的专名 / 题号 / 竞赛名，再退到建模方向等概念词"
        return ToolResult(status="succeeded", output=output)

    def read_handler(arguments: dict[str, Any], _ctx: ToolCallContext) -> ToolResult:
        card_id = str(arguments.get("card_id") or "").strip()
        if not card_id:
            return ToolResult(status="failed", error="card_id 不能为空")
        card = library.read(card_id)
        if card is None:
            return ToolResult(status="failed", error=f"未找到卡片：{card_id}")
        section = _optional_text(arguments.get("section"))
        if section:
            sections = card.get("sections") or {}
            origin = {
                key: card[key] for key in (
                    "id", "title", "kind", "source_id", "source_url", "source_loc", "source_sha256",
                ) if key in card
            }
            if section == "cases" and card.get("kind") == "pitfall":
                output = {**origin, "evidence_scope": "reviewed_cases",
                          "reviewed_cases": card.get("reviewed_cases", [])}
                if issue := getattr(library, "method_cases_issue", ""):
                    output["note"] = f"案例目录未通过核验：{issue}"
                return ToolResult(status="succeeded", output=output)
            if section == "external" and card.get("kind") in ("method", "pitfall"):
                return ToolResult(status="succeeded", output={
                    **origin, "evidence_scope": "external_reviews",
                    "external_reviews": card.get("external_reviews", []),
                    "external_review_warnings": card.get("external_review_warnings", []),
                })
            if section not in sections:
                return ToolResult(status="failed", error=f"此卡可选章节：{', '.join(sections) or '无'}")
            card = {**card, "sections": {section: sections[section]}}
            if "external_reviews" in card:
                fields = {c["field"] for c in sections[section]}
                card["external_reviews"] = reviews_for_fields(card["external_reviews"], fields)
        return ToolResult(status="succeeded", output=card)

    return [
        ToolSpec(
            name=KNOWLEDGE_SEARCH_TOOL,
            description=(
                "检索赛题、论文、方法与陷阱卡，返回带出处的命中列表。"
                "参数：query（必填）、kind（problem / paper / method / pitfall）、"
                f"task_type（题型或建模方向子串）、limit（≤{SEARCH_MAX_LIMIT}）。"
                "策略：先精确后概念——先用题面里的专名 / 题号 / 竞赛名查，未命中再退到建模方向、"
                "方法名等概念词，绝不从模糊匹配开始；命中后用 knowledge_read 顺链读全卡。只读。"
            ),
            handler=search_handler,
            risk="low",
            timeout_s=15.0,
            required_args=("query",),
            tier="readonly",
        ),
        ToolSpec(
            name=KNOWLEDGE_READ_TOOL,
            description=(
                "按卡片 id（如 problem:cumcm-2021-c / paper:…）读全卡：赛题含正文"
                f"（至多 {READ_CONTENT_MAX_CHARS} 字）与挂接论文。论文仅提供目录或摘要，链接不代表已读全文。"
                "title_is_fallback 表示替代标题。方法与陷阱卡带逐条出处，"
                "可用 section 仅读 overview、selection、procedure、validation、recipe（方法）"
                "或 avoid、corrections、checks（陷阱）。cases 返回陷阱卡已复核的检索案例。"
                "external 返回已核对的外部出处与分歧。只读。"
            ),
            handler=read_handler,
            risk="low",
            timeout_s=10.0,
            required_args=("card_id",),
            tier="readonly",
        ),
    ]
