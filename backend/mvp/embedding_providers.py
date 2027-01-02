"""Per-family request and response shapes for `/v1/embeddings` (#524).

Amazon Titan Text Embeddings V2 is the one family today. Its facts here (body and
response field names, dimensions, character limit) are ASSUMPTIONS from the
provider's documented API that have not been measured against the service;
`docs/design/embeddings.md` lists the live checks that settle them.

The input text is sent exactly as the caller wrote it: nothing is truncated,
prefixed or normalised. Normalisation below is used for SIZING only.
"""
from __future__ import annotations

import json
import math
import unicodedata
from typing import Optional

from .models import EmbeddingSpec

_FORMS = ("NFC", "NFD", "NFKC", "NFKD")


def input_token_bound(text: str, spec: EmbeddingSpec) -> int:
    """Upper bound on the input tokens one input bills.

    One token costs at least one byte of whatever the tokenizer reads. It is not
    known whether it reads the text as sent or a normalised or case-folded copy,
    so the longest of those byte lengths is used, plus `bound_overhead_tokens` for
    special tokens. Not capped at the model's context limit: a cap is sound only
    once it is confirmed that an over-long input is refused rather than cut.
    """
    longest = max(
        len(form.encode("utf-8"))
        for form in (text, text.casefold(),
                     *(unicodedata.normalize(f, text) for f in _FORMS))
    )
    return longest + spec.bound_overhead_tokens


def build_body(text: str, dimensions: int) -> bytes:
    """`dimensions` and `normalize` are always explicit, so a change of the
    provider's defaults cannot silently change the vectors."""
    return json.dumps(
        {"inputText": text, "dimensions": dimensions, "normalize": True},
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")


def parse_response(raw: bytes, dimensions: int) -> tuple[Optional[list], Optional[int]]:
    """`(vector, input_tokens)`; either is None when the response does not carry a
    usable one."""
    try:
        data = json.loads(raw)
        vector, tokens = data.get("embedding"), data.get("inputTextTokenCount")
    except (ValueError, AttributeError):
        return None, None
    if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens < 0:
        tokens = None
    if not (isinstance(vector, list) and len(vector) == dimensions and all(
            type(v) in (int, float) and math.isfinite(v) for v in vector)):
        vector = None
    return vector, tokens
