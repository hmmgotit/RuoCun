# Adapted from InsightMem b34b7c00f1994ea042b83bee318d2a1b33f6cdec; see NOTICE.md.
"""Chunking and ranking limits for the evidence service."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass

PROFILE_VERSION = "coding-pilot-v2"
_encode = json.JSONEncoder(sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode


@dataclass(frozen=True)
class CodingConfig:
    """Tunable limits only; retrieval behavior itself is fixed."""

    chunk_units: int = 320
    overlap_units: int = 40
    max_chunk_chars: int = 6000
    rrf_k: int = 60
    leg_max: int = 200
    evidence_bundle_chars: int = 4000
    evidence_max_chars: int = 12000

    def __post_init__(self) -> None:
        if type(self.chunk_units) is not int or self.chunk_units <= 0:
            raise ValueError("chunk units must be a positive integer")
        if type(self.overlap_units) is not int or not 0 <= self.overlap_units < self.chunk_units:
            raise ValueError("chunk overlap must be smaller than chunk units")
        for value, label in ((self.max_chunk_chars, "chunk character limit"), (self.rrf_k, "rrf k"),
                             (self.leg_max, "leg limit"), (self.evidence_max_chars, "evidence item limit")):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{label} must be positive")
        if type(self.evidence_bundle_chars) is not int or not 0 < self.evidence_bundle_chars <= self.evidence_max_chars:
            raise ValueError("evidence bundle limit must not exceed the item limit")

    def fingerprint(self, identity: str) -> str:
        return digest([asdict(self), PROFILE_VERSION, identity])


def _canonical_bytes(value: object) -> bytes:
    """沿用历史索引的严格 UTF-8 编码。"""
    return _encode(value).encode()


def digest(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def stable_id(*values: object) -> str:
    return "c1-" + digest(values)
