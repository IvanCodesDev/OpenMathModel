"""Bounded text extraction for public PDFs, invoked in a short-lived subprocess."""

import io
import json
import sys


def main() -> None:
    if sys.platform.startswith("linux"):
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (384 * 1024**2, 384 * 1024**2))
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(sys.stdin.buffer.read()), strict=False)
    parts = []
    size = 0
    for index, page in enumerate(reader.pages):
        if index >= 12 or size >= 6000:
            break
        text = (page.extract_text() or "").strip()[:6000 - size]
        if text:
            parts.append(f"p.{index + 1} {text}")
            size += len(text)
    title = str(reader.metadata.title or "")[:200] if reader.metadata else ""
    sys.stdout.buffer.write(json.dumps([title, "\n".join(parts)]).encode("ascii"))


if __name__ == "__main__":
    main()
