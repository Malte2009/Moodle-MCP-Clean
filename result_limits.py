"""Per-call limits for model-facing MCP results, including encoded media."""

import json

MAX_RESULT_BYTES = 16 * 1024
TEXT_LIMIT = 6000
# Reserve room for headers and the MCP content block.
TEXT_BYTES = MAX_RESULT_BYTES - 1024


def text_page(source: str, offset: int) -> str:
    if offset < 0 or (offset and offset >= len(source)):
        raise ValueError("Text offset is outside the result.")
    chunk = source[offset:offset + TEXT_LIMIT]
    while len(json.dumps(chunk, ensure_ascii=False).encode("utf-8")) > TEXT_BYTES:
        chunk = chunk[:len(chunk) // 2]
    end = offset + len(chunk)
    if end < len(source):
        return f"[Continue on request with offset={end}]\n{chunk}"
    return chunk
