from __future__ import annotations

import logging
import re

import jieba

jieba.setLogLevel(logging.WARNING)

_SEGMENT_RE = re.compile(r"[\u4e00-\u9fff]+|[A-Za-z0-9]+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_CJK_ONLY_RE = re.compile(r"^[\u4e00-\u9fff]+$")
_MAX_COMPOUND_CJK_LEN = 10


def tokenize_to_list(text: str) -> list[str]:
    """Split bilingual identifiers and Chinese text into normalized unique tokens."""
    if not text or not text.strip():
        return []

    tokens: list[str] = []
    for segment in _SEGMENT_RE.findall(text):
        if _CJK_ONLY_RE.match(segment):
            cjk_tokens = [tok.strip() for tok in jieba.cut_for_search(segment) if tok.strip()]
            tokens.extend(cjk_tokens)
            if 1 < len(segment) <= _MAX_COMPOUND_CJK_LEN and segment not in cjk_tokens:
                tokens.append(segment)
        else:
            split_ascii = _CAMEL_BOUNDARY_RE.sub(" ", segment)
            tokens.extend(part.lower() for part in split_ascii.split() if part)

    return list(dict.fromkeys(tokens))


def tokenize_text(text: str) -> str:
    """Return space-joined normalized tokens suitable for PostgreSQL tsvector."""
    return " ".join(tokenize_to_list(text))


def tokenize_query(text: str) -> str:
    """Tokenize a user search query with the same normalization pipeline."""
    return tokenize_text(text)
