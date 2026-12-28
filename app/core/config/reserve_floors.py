from __future__ import annotations

from functools import lru_cache
from types import MappingProxyType
from typing import Mapping


@lru_cache(maxsize=32)
def parse_reserve_floors(raw: str) -> Mapping[str, float]:
    floors: dict[str, float] = {}
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            continue
        account_id, separator, percent = entry.rpartition("=")
        account_id = account_id.strip()
        try:
            floor = float(percent)
        except ValueError:
            floor = -1.0
        if not separator or not account_id or not 0.0 < floor <= 100.0:
            raise ValueError("pool_reserve_floors must look like 'account-id=20,other-id=30' with percents in (0, 100]")
        floors[account_id] = floor
    return MappingProxyType(floors)


def valid_reserve_floors(raw: str) -> str:
    parse_reserve_floors(raw)
    return raw
