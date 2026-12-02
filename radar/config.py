"""설정 로더. config/*.json 을 읽어 색인을 만든다."""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _deep_merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self, config_dir: Optional[str] = None, data_dir: Optional[str] = None):
        self.root = ROOT
        self.config_dir = config_dir or os.environ.get("RADAR_CONFIG_DIR") or os.path.join(ROOT, "config")
        self.data_dir = data_dir or os.environ.get("RADAR_DATA_DIR") or os.path.join(ROOT, "data")
        os.makedirs(self.data_dir, exist_ok=True)

        self.settings: Dict[str, Any] = _load(os.path.join(self.config_dir, "settings.json"))
        local = os.path.join(self.config_dir, "settings.local.json")
        if os.path.exists(local):
            self.settings = _deep_merge(self.settings, _load(local))
        # 클라우드 실행용: 개인 설정을 환경변수(JSON 문자열)로도 줄 수 있다.
        env_json = os.environ.get("RADAR_SETTINGS_JSON", "").strip()
        if env_json:
            self.settings = _deep_merge(self.settings, json.loads(env_json))

        wl = _load(os.path.join(self.config_dir, "watchlist.json"))
        self.assets: Dict[str, Dict[str, Any]] = {a["id"]: a for a in wl["assets"]}
        self.sectors: Dict[str, Dict[str, Any]] = {s["id"]: s for s in wl.get("sectors", [])}
        self.factors: Dict[str, Dict[str, Any]] = {f["id"]: f for f in wl.get("factors", [])}

        rel = _load(os.path.join(self.config_dir, "relations.json"))
        self.relations: List[Dict[str, Any]] = [r for r in rel["relations"] if r["src"] in self.assets and r["dst"] in self.assets]

        ev = _load(os.path.join(self.config_dir, "events.json"))
        self.event_types: Dict[str, Dict[str, Any]] = ev["event_types"]
        self.polarity_lexicon: Dict[str, Dict[str, List[str]]] = ev["polarity"]
        self.rumor_markers: Dict[str, List[str]] = ev.get("rumor_markers", {})
        self.macro_releases: List[Dict[str, Any]] = ev.get("macro_releases", [])
        self.surprise_markers: Dict[str, List[str]] = ev.get("surprise", {})
        self.denial_markers: List[str] = ev.get("denial_markers", [])

        src = _load(os.path.join(self.config_dir, "sources.json"))
        self.sources: Dict[str, Any] = src

    # ---- 편의 접근자 ----
    @property
    def db_path(self) -> str:
        return os.path.join(self.data_dir, "radar.sqlite")

    def watched_assets(self) -> List[Dict[str, Any]]:
        return [a for a in self.assets.values() if a.get("watch", True)]

    def watched_ids(self) -> List[str]:
        return [a["id"] for a in self.watched_assets()]

    def asset_name(self, asset_id: str) -> str:
        a = self.assets.get(asset_id)
        if a:
            return a.get("name_ko") or a.get("name") or asset_id
        s = self.sectors.get(asset_id)
        if s:
            return s.get("name_ko") or asset_id
        f = self.factors.get(asset_id)
        if f:
            return f.get("name_ko") or asset_id
        return asset_id

    def asset_label(self, asset_id: str) -> str:
        """알림에 쓰는 표시명: '엔비디아(NVDA)'."""
        if asset_id in self.assets:
            return "%s(%s)" % (self.asset_name(asset_id), asset_id)
        return self.asset_name(asset_id)

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.settings
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def priority(self, asset_id: str) -> float:
        a = self.assets.get(asset_id) or self.sectors.get(asset_id) or self.factors.get(asset_id) or {}
        return float(a.get("priority", 1.0))

    def edges_from(self, src: str) -> List[Dict[str, Any]]:
        return [r for r in self.relations if r["src"] == src]

    def edges_to(self, dst: str) -> List[Dict[str, Any]]:
        return [r for r in self.relations if r["dst"] == dst]
