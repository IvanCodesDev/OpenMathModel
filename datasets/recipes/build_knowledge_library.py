#!/usr/bin/env python3
"""Normalize collected competition pages into the frontend knowledge library."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import urllib.parse
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT_ROOT = ROOT / "datasets" / "raw" / "snapshots"
DEFAULT_OUTPUT = ROOT / "apps" / "web" / "src" / "data" / "knowledge-library.json"
FULL_PROBLEMS_PATH = ROOT / "datasets" / "interim" / "github_zhanwen_mathmodel" / "full-problems.json"
ARCHIVE_FULL_PROBLEMS_PATH = ROOT / "datasets" / "interim" / "full_problem_sources" / "problems.json"
CPMCM_PAPER_FULLTEXT_PATH = ROOT / "datasets" / "interim" / "cpmcm_paper_fulltext" / "papers.json"
MCM_PAPER_FULLTEXT_PATH = ROOT / "datasets" / "interim" / "mcm_paper_fulltext" / "papers.json"
#: 第二批赛事的优秀论文：国赛、华数杯、亚太赛、MathorCup 与泰迪杯，各自由
#: 专用 recipe 采集与解析，这里只做合并与赛题挂接。
AWARD_PAPER_PATHS = (
    ROOT / "datasets" / "interim" / "cumcm_paper_fulltext" / "papers.json",
    ROOT / "datasets" / "interim" / "award_paper_bundles" / "papers.json",
    ROOT / "datasets" / "interim" / "tipdm_award_papers" / "papers.json",
    ROOT / "datasets" / "interim" / "community_award_papers" / "papers.json",
)


def strip_tags(value: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", value)).replace("\xa0", " ").split())


class AnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, str]] = []
        self.href: str | None = None
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            self.href = dict(attrs).get("href")
            self.text = []

    def handle_data(self, data: str) -> None:
        if self.href is not None:
            self.text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self.href is not None:
            self.items.append({"href": self.href, "text": " ".join("".join(self.text).split())})
            self.href = None
            self.text = []


def anchors(raw: str, base_url: str) -> list[dict[str, str]]:
    parser = AnchorParser()
    parser.feed(raw)
    output = []
    for item in parser.items:
        if not item["href"]:
            continue
        absolute = urllib.parse.urljoin(base_url, item["href"])
        parts = urllib.parse.urlsplit(absolute)
        normalized = urllib.parse.urlunsplit((
            parts.scheme,
            parts.netloc,
            urllib.parse.quote(urllib.parse.unquote(parts.path), safe="/:@"),
            urllib.parse.quote(urllib.parse.unquote(parts.query), safe="=&;%+,:/?"),
            parts.fragment,
        ))
        output.append({"url": normalized, "text": item["text"]})
    return output


def latest_records(source_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    candidates: list[tuple[Path, dict[str, Any]]] = []
    for path in (SNAPSHOT_ROOT / source_id).rglob("manifest.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        candidates.append((path, data))
    if not candidates:
        return {}, []
    _, best = max(candidates, key=lambda item: (item[1]["summary"]["fetched"], item[1].get("run_status") == "completed", item[1]["run_id"]))
    return best, best["records"]


def read_raw(record: dict[str, Any]) -> str:
    return (ROOT / record["stored_path"]).read_text(encoding="utf-8", errors="replace")


def classify(title: str) -> tuple[str, list[str], list[str]]:
    lower = title.lower()
    rules = [
        (("predict", "forecast", "wordle", "data with"), "预测分析", ["数据分析", "预测模型"]),
        (("tourism", "sustain", "agriculture", "wildlife", "drought", "pollution"), "可持续发展", ["评价模型", "多目标决策"]),
        (("roadmap", "city", "traffic", "sports", "olympic"), "规划优化", ["运筹优化", "情景分析"]),
        (("network", "cyber", "ai", "battery", "submersible"), "系统建模", ["系统分析", "仿真建模"]),
        (("price", "insurance", "resource", "medal", "gdp"), "评价与决策", ["统计分析", "决策模型"]),
    ]
    for keywords, problem_type, directions in rules:
        contains = lambda keyword: bool(re.search(rf"\b{re.escape(keyword)}\b", lower)) if len(keyword) <= 2 else keyword in lower
        if any(contains(keyword) for keyword in keywords):
            matched = [keyword.replace("predict", "预测").replace("forecast", "预测") for keyword in keywords if contains(keyword)]
            return problem_type, directions, matched or [problem_type]
    return "综合建模", ["综合分析"], ["数学建模"]


def attachment_kind(title: str, url: str) -> str:
    text = f"{title} {url}".lower()
    if "result" in text:
        return "results"
    if any(word in text for word in ("data", ".csv", ".xlsx", ".zip")):
        return "data"
    if "problem" in text:
        return "problem"
    return "other"


def comap_problems(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    output: dict[str, dict[str, Any]] = {}
    corrections = {"understanding used sailboat prices": "Y", "the future of the olympics": "Z"}
    for record in records:
        year_match = re.search(r"/contests/(202[1-5])/problems/?", record["url"])
        if not year_match:
            continue
        year = int(year_match.group(1))
        raw = read_raw(record)
        page_anchors = anchors(raw, record["url"])
        for item in page_anchors:
            match = re.match(r"(MCM|ICM)\s+Problem\s+([A-Z]):\s*(.+)", item["text"], re.I)
            if not match:
                continue
            family, letter, title = match.group(1).upper(), match.group(2).upper(), match.group(3).strip()
            letter = corrections.get(title.lower(), letter)
            problem_id = f"comap-{year}-{family.lower()}-{letter.lower()}"
            problem_type, directions, keywords = classify(title)
            output[problem_id] = {
                "id": problem_id,
                "code": f"{year} {family} {letter}",
                "title": title,
                "competition": "COMAP MCM/ICM",
                "category": "美赛",
                "year": year,
                "problem_type": problem_type,
                "modeling_directions": directions,
                "keywords": keywords,
                "data_requirement": "题面与外部资料",
                "status": "已索引",
                "summary": "已从 COMAP 往届赛题页提取题号、标题和来源；题面内容通过来源链接查看。",
                "source_id": "comap_mcm_icm",
                "source_url": item["url"],
                "source_status": "pending_human_confirmation",
                "access_scope": "linked_content",
                "attachments": [],
            }
        for item in page_anchors:
            if not re.search(r"\.(pdf|zip|csv|xlsx?)(?:$|\?)", item["url"], re.I):
                continue
            code_match = re.search(r"Problem[_ ]([A-Z])", f"{item['text']} {item['url']}", re.I)
            if not code_match:
                continue
            letter = code_match.group(1).upper()
            family = "ICM" if letter in {"D", "E", "F", "Z"} else "MCM"
            problem_id = f"comap-{year}-{family.lower()}-{letter.lower()}"
            if problem_id in output:
                output[problem_id]["attachments"].append({"title": item["text"] or Path(urllib.parse.urlparse(item["url"]).path).name, "url": item["url"], "kind": attachment_kind(item["text"], item["url"])})
                if attachment_kind(item["text"], item["url"]) == "data":
                    output[problem_id]["data_requirement"] = "含公开数据附件"
    return sorted(output.values(), key=lambda item: (-item["year"], item["code"]))


def collection_problems(source_id: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for record in records:
        raw = read_raw(record)
        page_links = anchors(raw, record["url"])
        if source_id == "cmathc_cpmcm" and record["url"].endswith("/tm/325.html"):
            source_link = next((item["url"] for item in page_links if "pan.baidu.com" in item["url"]), record["url"])
            output.append({
                "id": "cpmcm-2025-problems", "code": "2025 CPMCM A–F", "title": "第二十二届中国研究生数学建模竞赛题目合集（A–F）",
                "competition": "中国研究生数学建模竞赛", "category": "研究生赛", "year": 2025,
                "problem_type": "赛题合集", "modeling_directions": ["综合建模"], "keywords": ["华为杯", "研究生数学建模", "六道赛题"],
                "data_requirement": "加密赛题合集", "status": "元数据", "summary": "官方发布页说明本届比赛共六道题目，当前以合集元数据和下载入口呈现。",
                "source_id": source_id, "source_url": record["url"], "source_status": "pending_human_confirmation", "access_scope": "linked_content",
                "attachments": [{"title": "2025 赛题下载入口", "url": source_link, "kind": "collection"}],
            })
        if source_id == "apmcm_problems" and "/detail/" in record["url"]:
            title_match = re.search(r"<title[^>]*>(.*?)</title>", raw, re.I | re.S)
            page_title = strip_tags(title_match.group(1)).split("-APMCM", 1)[0] if title_match else "APMCM Contest Problems"
            year_match = re.search(r"(20\d{2})", page_title)
            if not year_match or not 2021 <= int(year_match.group(1)) <= 2025:
                continue
            year = int(year_match.group(1))
            bundle = next((item for item in page_links if re.search(r"\.(zip|pdf)(?:$|\?)", item["url"], re.I)), None)
            suffix = re.search(r"/detail/(\d+)", record["url"]).group(1)
            output.append({
                "id": f"apmcm-{year}-{suffix}", "code": f"{year} APMCM", "title": page_title,
                "competition": "APMCM 亚太地区大学生数学建模竞赛", "category": "亚太赛", "year": year,
                "problem_type": "赛题合集", "modeling_directions": ["综合建模"], "keywords": ["APMCM", "亚太赛", str(year)],
                "data_requirement": "含赛题压缩包" if bundle else "题面链接", "status": "已索引", "summary": "已从 APMCM 历年赛题详情页提取标题、年份和公开附件入口。",
                "source_id": source_id, "source_url": record["url"], "source_status": "pending_human_confirmation", "access_scope": "linked_content",
                "attachments": ([{"title": bundle["text"] or f"{year} APMCM Problems", "url": bundle["url"], "kind": "collection"}] if bundle else []),
            })
    unique = {item["id"]: item for item in output}
    return sorted(unique.values(), key=lambda item: (-item["year"], item["id"]))


def comap_papers(records: list[dict[str, Any]], problem_titles: dict[str, str]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for record in records:
        year_match = re.search(r"/contests/(202[1-5])/results/?", record["url"])
        if not year_match:
            continue
        year = int(year_match.group(1))
        raw = read_raw(record)
        markers: list[tuple[int, str]] = []
        for marker in re.finditer(r"<a\s+name=[\"']?([a-z])[\"']?", raw, re.I):
            letter = marker.group(1).upper()
            if letter in "ABCDEFYZ":
                markers.append((marker.start(), letter))
        collection_match = re.search(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>\s*Now Available:\s*View\s+unabridged", raw, re.I)
        full_text_url = urllib.parse.urljoin(record["url"], collection_match.group(1)) if collection_match else None
        for match in re.finditer(r"<strong>\s*(\d{6,8})[\s\t]+([^<]+)</strong>(.*?)(?=<p|</p>|<br|$)", raw, re.I | re.S):
            previous = [item for item in markers if item[0] < match.start()]
            if not previous:
                continue
            letter = previous[-1][1]
            team_id, institution = match.group(1), strip_tags(match.group(2)).rstrip(",")
            family = "ICM" if letter in {"D", "E", "F", "Z"} else "MCM"
            problem_id = f"comap-{year}-{family.lower()}-{letter.lower()}"
            tail = strip_tags(match.group(3))
            distinctions = []
            if "—" in tail:
                distinctions = [part.strip() for part in re.split(r"[&,]", tail.split("—", 1)[1]) if part.strip()]
            problem_title = problem_titles.get(problem_id, f"Problem {letter}")
            output.append({
                "id": f"comap-{year}-{family.lower()}-{letter.lower()}-{team_id}",
                "title": f"{problem_title} · Team {team_id}", "record_type": "paper", "problem_id": problem_id,
                "problem_code": f"{year} {family} {letter}", "competition": "COMAP MCM/ICM", "category": "Outstanding Winner", "year": year,
                "award": "Outstanding Winner", "distinctions": distinctions, "institution": institution, "team_id": team_id,
                "models": [], "innovation": "官方结果页未提供方法标签，待全文解析补充。",
                "summary": f"{institution} 团队在 {year} {family} Problem {letter} 中获得 Outstanding Winner。",
                "source_id": "comap_mcm_icm", "source_url": f"{record['url']}#{letter.lower()}", "full_text_url": full_text_url,
                "source_status": "pending_human_confirmation", "access_scope": "metadata_only",
            })
    return sorted(output, key=lambda item: (-item["year"], item["problem_code"], item["team_id"] or ""))


def paper_collections(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for record in records:
        if not record["url"].endswith("/lw/529.html"):
            continue
        raw = read_raw(record)
        page_links = anchors(raw, record["url"])
        download = next((item["url"] for item in page_links if "pan.baidu.com" in item["url"]), None)
        output.append({
            "id": "cpmcm-outstanding-papers-2004-2023", "title": "中国研究生数学建模竞赛优秀论文（2004–2023）",
            "record_type": "collection", "problem_id": None, "problem_code": "2004–2023 CPMCM", "competition": "中国研究生数学建模竞赛",
            "category": "优秀论文合集", "year": 2023, "award": "优秀论文合集", "distinctions": [], "institution": None, "team_id": None,
            "models": [], "innovation": "合集索引，单篇论文方法标签待附件解析后补充。",
            "summary": "来源页面提供 2004–2023 年中国研究生数学建模竞赛优秀论文合集下载入口。",
            "source_id": "cmathc_cpmcm", "source_url": record["url"], "full_text_url": download,
            "source_status": "pending_human_confirmation", "access_scope": "linked_content",
        })
    return output


def apply_cpmcm_fulltext(papers: list[dict[str, Any]]) -> int:
    """Overlay cover-sheet bibliography parsed by ingest_cpmcm_paper_fulltext.py.

    The repository tree only names files after team numbers, so inventory records
    carry placeholders until the PDFs are parsed. The fulltext recipe runs per
    year batch; papers without a parsed record keep their inventory fields.
    """
    if not CPMCM_PAPER_FULLTEXT_PATH.exists():
        return 0
    parsed = json.loads(CPMCM_PAPER_FULLTEXT_PATH.read_text(encoding="utf-8"))["papers"]
    enriched = 0
    for paper in papers:
        fields = parsed.get(paper.get("id", ""))
        if not fields or not fields.get("title"):
            continue
        paper["title"] = fields["title"]
        if fields.get("institution"):
            paper["institution"] = fields["institution"]
        if fields.get("team_id"):
            paper["team_id"] = fields["team_id"]
        if fields.get("models"):
            paper["models"] = fields["models"]
        if fields.get("summary"):
            paper["summary"] = fields["summary"]
        paper["innovation"] = parsed_innovation(fields.get("keywords", []))
        enriched += 1
    return enriched


def parsed_innovation(keywords: list[str]) -> str:
    cleaned = [part for part in keywords if part]
    return (
        "题目、摘要与关键词已从论文封面解析。"
        + (f"关键词：{'、'.join(cleaned[:8])}。" if cleaned else "")
    )


def apply_mcm_fulltext(papers: list[dict[str, Any]], problem_titles: dict[str, str]) -> tuple[int, int]:
    """Attach the pinned COMAP outstanding-paper snapshot to the paper list.

    Results-page records (2021-2025) get upgraded in place: the readable per-paper
    PDF replaces the collection landing page and the parsed cover fills title,
    methods and summary. Years the results snapshot does not cover (2013-2020)
    are appended as new records from the repository inventory.
    """
    if not MCM_PAPER_FULLTEXT_PATH.exists():
        return 0, 0
    parsed = json.loads(MCM_PAPER_FULLTEXT_PATH.read_text(encoding="utf-8"))["papers"]
    remaining = dict(parsed)
    upgraded = 0
    for paper in papers:
        fields = remaining.pop(paper.get("id", ""), None)
        if not fields:
            continue
        if fields.get("title"):
            paper["title"] = fields["title"]
        if fields.get("models"):
            paper["models"] = fields["models"]
        if fields.get("summary"):
            paper["summary"] = fields["summary"]
        paper["full_text_url"] = fields["source_url"]
        paper["access_scope"] = "linked_content"
        paper["source_file_bytes"] = fields["source_file_bytes"]
        paper["source_git_blob_sha"] = fields["git_blob_sha"]
        paper["innovation"] = parsed_innovation(fields.get("keywords", []))
        upgraded += 1
    for paper_id, fields in remaining.items():
        letter = fields.get("letter", "")
        family = "ICM" if letter in {"D", "E", "F"} else "MCM"
        problem_id = f"comap-{fields['year']}-{family.lower()}-{letter.lower()}" if letter else None
        papers.append({
            "id": paper_id,
            "title": fields.get("title") or fields["team_id"],
            "record_type": "paper",
            "problem_id": problem_id if problem_id in problem_titles else None,
            "problem_code": fields["problem_code"],
            "competition": "COMAP MCM/ICM",
            "category": "Outstanding Winner",
            "year": fields["year"],
            "award": "Outstanding Winner",
            "distinctions": [],
            "institution": None,
            "team_id": fields["team_id"],
            "models": fields.get("models", []),
            "innovation": parsed_innovation(fields.get("keywords", [])) if fields.get("title")
            else "已建立逐篇来源索引，封面解析未识别出题目。",
            "summary": fields.get("summary")
            or f"{fields['problem_code']} Outstanding Winner 论文全文。",
            "source_id": "github_jackksonns_mcm_icm",
            "source_url": fields["source_url"],
            "full_text_url": fields["source_url"],
            "source_status": "community_repository_snapshot",
            "access_scope": "linked_content",
            "source_file_bytes": fields["source_file_bytes"],
            "source_git_blob_sha": fields["git_blob_sha"],
        })
    return upgraded, len(remaining)


#: 每份来源清单在发布层的 provenance 标注：合集来自主办方报名平台的公告附件，
#: 泰迪杯取自主办方官网逐篇发布的 PDF，国赛论文只有固定提交的社区快照可用。
AWARD_PAPER_SOURCE_STATUS = {
    "github_personqianduixue_math_model": "community_repository_snapshot",
    "github_community_award_papers": "community_repository_snapshot",
    "tipdm_cup_official": "official_site_snapshot",
}
PUBLISHED_PAPER_FIELDS = (
    "title", "record_type", "problem_code", "competition", "category", "year", "award",
    "distinctions", "institution", "team_id", "models", "innovation", "summary",
    "page_count", "source_id", "source_url", "full_text_url", "local_pdf_path",
    "source_file_bytes", "source_sha256", "source_git_blob_sha",
)


def award_papers(problem_titles: dict[str, str]) -> list[dict[str, Any]]:
    """Fold the per-competition award-paper indexes into publishable records.

    赛题挂接只在赛题库真的收录了那道题时才建立：国赛论文可追溯到 1992 年，而完整
    题面从 2015 年起才有，挂一个不存在的 problem_id 只会在详情页留下死链。
    """
    papers: list[dict[str, Any]] = []
    for path in AWARD_PAPER_PATHS:
        if not path.exists():
            raise FileNotFoundError(
                f"Missing award-paper index: {path}. See datasets/README.md for the recipe that builds it."
            )
        data = json.loads(path.read_text(encoding="utf-8"))
        for paper_id, record in data["papers"].items():
            published = {"id": paper_id}
            published.update({key: record[key] for key in PUBLISHED_PAPER_FIELDS if key in record})
            # 个别扫描件读不出页数，与其发布一个 0 页，不如让阅读器自己数。
            if not published.get("page_count"):
                published.pop("page_count", None)
            problem_id = record.get("problem_id")
            published["problem_id"] = problem_id if problem_id in problem_titles else None
            published.setdefault("full_text_url", record.get("bundle_url"))
            published["source_status"] = AWARD_PAPER_SOURCE_STATUS.get(
                record["source_id"], "organiser_bundle_snapshot"
            )
            published["access_scope"] = "linked_content"
            papers.append(published)
    return papers


def repository_full_problems() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not FULL_PROBLEMS_PATH.exists():
        raise FileNotFoundError(
            "Missing extracted full problems. Run: python datasets/recipes/ingest_mathmodel_full_problems.py all"
        )
    data = json.loads(FULL_PROBLEMS_PATH.read_text(encoding="utf-8"))
    return data, data["problems"]


def archive_full_problems() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not ARCHIVE_FULL_PROBLEMS_PATH.exists():
        raise FileNotFoundError(
            "Missing full COMAP/APMCM/CUMCM statements. Run the bundled Python with "
            "datasets/recipes/ingest_full_problem_archives.py all"
        )
    data = json.loads(ARCHIVE_FULL_PROBLEMS_PATH.read_text(encoding="utf-8"))
    return data, data["problems"]


def build() -> dict[str, Any]:
    supplement_path = ROOT / "datasets/interim/cumcm_2026/supplement.json"
    if not supplement_path.exists():
        raise FileNotFoundError("Run datasets/recipes/refresh_cumcm_2026.py first")
    supplement = json.loads(supplement_path.read_text(encoding="utf-8"))
    manifests: list[dict[str, Any]] = []
    source_records: dict[str, list[dict[str, Any]]] = {}
    for source_id in ("comap_mcm_icm", "cmathc_cpmcm", "apmcm_problems"):
        manifest, records = latest_records(source_id)
        manifests.append(manifest)
        source_records[source_id] = records
    full_problem_data, full_problems = repository_full_problems()
    archive_problem_data, archive_problems = archive_full_problems()
    problems = archive_problems + full_problems + supplement["problems"]
    problems.sort(key=lambda item: (-item["year"], item["category"], item["code"]))
    problem_titles = {item["id"]: item["title"] for item in problems}
    papers = comap_papers(source_records["comap_mcm_icm"], problem_titles)
    papers += paper_collections(source_records["cmathc_cpmcm"])
    papers += full_problem_data["papers"]
    enriched_count = apply_cpmcm_fulltext(papers)
    print(f"CPMCM_FULLTEXT_ENRICHED {enriched_count}/{len(full_problem_data['papers'])}")
    upgraded_count, appended_count = apply_mcm_fulltext(papers, problem_titles)
    print(f"MCM_FULLTEXT_UPGRADED {upgraded_count} APPENDED {appended_count}")
    second_wave = award_papers(problem_titles)
    papers += second_wave
    # Organiser image galleries remain in the source catalog: the existing
    # reader requires a PDF and must not silently advertise unreadable records.
    for kind, records in (("problem", problems), ("paper", papers)):
        identifiers = [record["id"] for record in records]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError(f"Duplicate {kind} IDs in knowledge library")
    print(f"AWARD_PAPERS_APPENDED {len(second_wave)}")
    # 列表页按数组顺序渲染并标注“按年份从新到旧”；多来源拼接后统一排序兑现该承诺。
    papers.sort(key=lambda item: (-item["year"], item["problem_code"], str(item.get("team_id") or ""), item["id"]))
    latest_time = max(
        [item.get("finished_at", "") for item in manifests if item]
        + [full_problem_data.get("generated_at", ""), archive_problem_data.get("generated_at", ""), supplement["generated_at"]],
        default=datetime.now(timezone.utc).isoformat(),
    )
    fingerprint_input = json.dumps({"problems": problems, "papers": papers}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    version = hashlib.sha256(fingerprint_input).hexdigest()[:12]
    # 来源数按实际出现的 source_id 现算：第二批论文接进来之后，写死的 9 已经不成立。
    source_count = len({item["source_id"] for item in problems} | {item["source_id"] for item in papers})
    return {
        "schema_version": "1.0.0", "dataset_version": f"wave-a-{version}", "generated_at": latest_time,
        "stats": {"problem_count": len(problems), "paper_count": len(papers), "source_count": source_count},
        "problems": problems, "papers": papers,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--release", action="store_true",
        help="Stamp a changed directory for desktop refresh, including paper-only changes.",
    )
    args = parser.parse_args()
    result = build()
    if args.release:
        previous = json.loads(args.output.read_text(encoding="utf-8")) if args.output.is_file() else {}
        if previous.get("dataset_version") == result["dataset_version"]:
            result["generated_at"] = previous["generated_at"]
        else:
            result["generated_at"] = datetime.now(timezone.utc).isoformat()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(args.output), **result["stats"], "dataset_version": result["dataset_version"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
