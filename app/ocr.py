"""图片 OCR：供人工匹配和附件自动同步共用。"""
import json
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

_DATE_FULL_RE = re.compile(r"(2026)[-/.](\d{1,2})[-/.](\d{1,2})")
_DATE_COMPACT_RE = re.compile(r"(?<!\d)(2026)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")
_ENGINE: Any = None
_LOCK = threading.Lock()


def get_engine():
    global _ENGINE
    with _LOCK:
        if _ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR
            _ENGINE = RapidOCR()
        return _ENGINE


def ocr_image(path: Path) -> tuple[str, list[str]]:
    """识别图片并缓存结果。"""
    cache_path = Path("storage/manual_attachments") / "ocr_cache.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    stat = path.stat()
    key = f"{path.name}:{stat.st_size}:{int(stat.st_mtime)}"
    hit = cache.get(key)
    if isinstance(hit, dict) and "text" in hit:
        return hit["text"], hit.get("dates", [])

    result = get_engine()(str(path))
    items = result[0] if isinstance(result, tuple) else result
    texts = []
    if hasattr(items, "txts"):
        texts = list(items.txts)
    elif items:
        texts = [str(item[1]) for item in items]
    text = " ".join(texts)

    dates = []
    for pattern in (_DATE_FULL_RE, _DATE_COMPACT_RE):
        for match in pattern.finditer(text):
            try:
                value = datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                continue
            dates.append(value.date().isoformat())
    dates = sorted(set(dates))
    cache[key] = {"text": text, "dates": dates}
    cache_path.write_text(json.dumps(cache, ensure_ascii=False))
    return text, dates
