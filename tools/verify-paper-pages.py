"""核对导出 PDF 的实际页数。先列书签，再用核对过的物理页码指定正文和附录。

python tools/verify-paper-pages.py paper.pdf
python tools/verify-paper-pages.py paper.pdf --body 2 31 --appendix 31 36
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PdfReadError


def bookmarks(reader: PdfReader, entries: list, level: int = 0):
    for entry in entries:
        if isinstance(entry, list):
            yield from bookmarks(reader, entry, level + 1)
        else:
            index = reader.get_destination_page_number(entry)
            page = index + 1 if index is not None and index >= 0 else None
            yield {"title": entry.title, "level": level, "page": page}


def measure(reader: PdfReader, body: list[int] | None, appendix: list[int] | None,
            minimum: int, upper: int) -> dict:
    total = len(reader.pages)
    report = {"total_pages": total, "bookmarks": list(bookmarks(reader, reader.outline))}
    if not 1 <= minimum <= upper:
        raise ValueError("目标页数必须满足 1 ≤ 下限 ≤ 参考上沿")
    if body is None:
        if appendix is not None:
            raise ValueError("请同时指定正文区间")
        return {**report, "status": "needs_body_range"}
    for first, last in [body] + ([appendix] if appendix else []):
        if not 1 <= first <= last <= total:
            raise ValueError(f"页码必须是 1 至 {total} 内的闭区间")
    if appendix and appendix[0] < body[1]:
        raise ValueError("附录应位于正文之后，可以与正文末页共页")
    count = body[1] - body[0] + 1
    appendix_pages = appendix[1] - appendix[0] + 1 if appendix else 0
    shared = int(bool(appendix and appendix[0] == body[1]))
    status = "within_range"
    if count < minimum:
        status = "below_minimum"
    elif count > upper:
        status = "above_reference"
    return {
        **report, "status": status, "minimum_pages": minimum, "reference_upper_pages": upper,
        "body_range": body, "body_pages": count, "appendix_range": appendix,
        "appendix_pages": appendix_pages, "shared_boundary_pages": shared,
        "other_pages": total - count - appendix_pages + shared,
        "pages_short": max(0, minimum - count),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--body", nargs=2, type=int, metavar=("FIRST", "LAST"),
                        help="摘要至参考文献的实际物理页码，两端均计入")
    parser.add_argument("--appendix", nargs=2, type=int, metavar=("FIRST", "LAST"),
                        help="附录实际页码，无附录时省略")
    parser.add_argument("--minimum", type=int, default=30)
    parser.add_argument("--upper", type=int, default=50)
    args = parser.parse_args()
    try:
        with args.pdf.open("rb") as stream:
            pdf_digest = hashlib.sha256()
            while chunk := stream.read(256 * 1024):
                pdf_digest.update(chunk)
            digest = pdf_digest.hexdigest()
            stream.seek(0)
            report = measure(PdfReader(stream), args.body, args.appendix, args.minimum, args.upper)
    except (OSError, ValueError, PdfReadError) as exc:
        parser.error(str(exc))
    print(json.dumps({"pdf_sha256": digest, **report}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
