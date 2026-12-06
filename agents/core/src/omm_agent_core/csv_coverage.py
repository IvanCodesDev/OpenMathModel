"""Count exported records and distinct calendar months without retaining CSV rows."""
from __future__ import annotations

import csv
import re
from collections.abc import Iterable


def csv_coverage(lines: Iterable[str], *, max_rows: int | None = None) -> dict:
    reader = csv.reader(lines, strict=True)
    try:
        header = [field.strip().casefold() for field in next(reader, [])]
        if not header or len(set(header)) != len(header):
            return {}
        years = [i for i, field in enumerate(header) if field in {"year", "年", "年份"}]
        months = [i for i, field in enumerate(header) if field in {"month", "月", "月份"}]
        calendar = len(years) == len(months) == 1
        periods = set()
        count = 0
        truncated = False
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            if count == max_rows:
                truncated = True
                break
            if len(row) != len(header):
                return {}
            count += 1
            if calendar:
                year, month = row[years[0]].strip(), row[months[0]].strip()
                y = re.fullmatch(r"([0-9]{4})(?:\.0+)?", year)
                m = re.fullmatch(r"(0?[1-9]|1[0-2])(?:\.0+)?", month)
                if y and m:
                    periods.add((y[1], int(m[1])))
                else:
                    calendar = False
        return {"rows": count, "columns": len(header), "truncated": truncated,
                "distinct_months": len(periods) if calendar and count else None}
    except csv.Error:
        return {}
