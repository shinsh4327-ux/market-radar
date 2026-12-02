"""수집기 공통 인터페이스.

수집기는 `collect(ctx) -> List[Item]` 하나만 구현한다.
- 같은 항목을 여러 번 돌려줘도 된다(저장소가 fingerprint 로 중복을 거른다).
- 네트워크 오류는 FetchError 를 그대로 던져도 된다(파이프라인이 수집기 단위로 격리한다).
- 수집 주기는 interval_min 으로 선언하고, 파이프라인이 kv 의 마지막 실행 시각과 비교해 건너뛴다.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from ..config import Config
from ..models import Item, now_utc
from ..store import Store

log = logging.getLogger("radar")


@dataclass
class RunContext:
    cfg: Config
    store: Store
    now: datetime = field(default_factory=now_utc)
    secrets: Optional[Callable[[str], Optional[str]]] = None   # 이름 → 비밀값(없으면 None)
    notes: List[str] = field(default_factory=list)              # 수집기가 남기는 경고(리포트에 표시)

    def secret(self, name: str) -> Optional[str]:
        return self.secrets(name) if self.secrets else None

    def warn(self, msg: str) -> None:
        log.warning(msg)
        self.notes.append(msg)


class Collector:
    name: str = "collector"
    interval_min: int = 10

    def enabled(self, ctx: RunContext) -> bool:
        return bool(ctx.cfg.get("collectors.%s.enabled" % self.name, True))

    def interval(self, ctx: RunContext) -> int:
        return int(ctx.cfg.get("collectors.%s.interval_min" % self.name, self.interval_min))

    def collect(self, ctx: RunContext) -> List[Item]:  # pragma: no cover - 인터페이스
        raise NotImplementedError
