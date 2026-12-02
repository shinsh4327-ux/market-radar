"""수집기 등록부. 모듈이 아직 없거나 임포트에 실패해도 나머지는 계속 돈다."""
from __future__ import annotations

import importlib
import logging
from typing import List, Type

from .base import Collector

log = logging.getLogger("radar")

_SPECS = [
    ("prices", "DailyPricesCollector"),
    ("prices", "QuotesCollector"),
    ("news", "RssCollector"),
    ("news", "YahooNewsCollector"),
    ("news", "GoogleNewsCollector"),
    ("sec", "SecInsiderCollector"),
    ("kr_disclosure", "KrDisclosureCollector"),
    ("macro", "MacroCalendarCollector"),
    ("macro", "KrExportsCollector"),
    ("trends", "TrendsCollector"),
]

ALL_COLLECTORS: List[Type[Collector]] = []
for _mod, _cls in _SPECS:
    try:
        ALL_COLLECTORS.append(getattr(importlib.import_module("." + _mod, __name__), _cls))
    except ModuleNotFoundError:
        continue
    except Exception as e:  # pragma: no cover
        log.error("collector %s.%s import failed: %s", _mod, _cls, e)
