from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

METADATA_BYTE_LIMIT = 64 * 1024
_TRANSCRIPT_TYPES = frozenset({"response_item", "event_msg", "turn_context"})


@dataclass(frozen=True)
class Metadata:
    records: tuple[dict[str, object], ...]
    end: int
    prefix: bytes = b""
    more_bytes: bool = False

    def counts(self) -> Counter[str]:
        return Counter(provider for record in self.records if (provider := record_provider(record)) is not None)


def record_provider(record: dict[str, object]) -> str | None:
    record_type = record.get("type")
    if isinstance(record_type, str) and record_type in _TRANSCRIPT_TYPES:
        return None
    provider = record.get("model_provider")
    if isinstance(provider, str):
        return provider
    payload = record.get("payload")
    if record_type == "session_meta" and isinstance(payload, dict):
        provider = payload.get("model_provider")
        if isinstance(provider, str):
            return provider
    return None


def _is_opaque_tail_prefix(raw: bytes) -> bool:
    prefix = raw.lstrip()
    if not prefix:
        return False
    if not prefix.startswith(b"{"):
        return not prefix.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff", b"\x00"))
    # A canonical non-metadata type identifies a large transcript record
    # without loading its body or mistaking an unfinished header for a tail.
    decoder = json.JSONDecoder()
    try:
        fields = prefix[1:128].decode("utf-8", errors="replace").lstrip()
        envelope_keys = {"timestamp", "ordinal"}
        while fields:
            key, end = decoder.raw_decode(fields)
            rest = fields[end:].lstrip()
            if not rest.startswith(":"):
                return False
            value_text = rest[1:].lstrip()
            value, end = decoder.raw_decode(value_text)
            suffix = value_text[end:].lstrip()
            if key == "type":
                return isinstance(value, str) and value in _TRANSCRIPT_TYPES and suffix.startswith((",", "}"))
            if not isinstance(key, str) or key not in envelope_keys or not suffix.startswith(","):
                return False
            envelope_keys.remove(key)
            fields = suffix[1:].lstrip()
        return False
    except ValueError:
        return False


def parse_metadata_prefix(prefix: bytes, *, more_bytes: bool, path: Path) -> Metadata:
    records: list[dict[str, object]] = []
    end = 0
    with BytesIO(prefix) as handle:
        while handle.tell() < METADATA_BYTE_LIMIT:
            remaining = METADATA_BYTE_LIMIT - handle.tell()
            raw = handle.readline(remaining)
            if not raw:
                break
            if not raw.endswith(b"\n") and len(raw) == remaining and more_bytes:
                if records and _is_opaque_tail_prefix(raw):
                    return Metadata(tuple(records), end, prefix, more_bytes)
                raise ValueError(f"Session metadata exceeds {METADATA_BYTE_LIMIT} bytes: {path}")
            try:
                record = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                if records and _is_opaque_tail_prefix(raw):
                    break
                raise ValueError(f"Invalid initial session metadata: {path}") from exc
            if not isinstance(record, dict) or record_provider(record) is None:
                break
            records.append(record)
            end = handle.tell()
        if end == METADATA_BYTE_LIMIT and more_bytes:
            raise ValueError(f"Session metadata exceeds {METADATA_BYTE_LIMIT} bytes: {path}")
    return Metadata(tuple(records), end, prefix, more_bytes)


def read_metadata(path: Path) -> Metadata:
    with path.open("rb") as source:
        prefix = source.read(METADATA_BYTE_LIMIT)
        more_bytes = os.fstat(source.fileno()).st_size > len(prefix)
    return parse_metadata_prefix(prefix, more_bytes=more_bytes, path=path)
