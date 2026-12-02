"""RSS/Atom 공통 파서와 날짜 처리(파이썬 3.9 에서 실제로 걸린 함정들을 반영)."""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from ..models import UTC

_OFFSET_COLON = re.compile(r"([+-]\d\d):(\d\d)$")
_XML_DECL_ENC = re.compile(rb'^(<\?xml[^>]*encoding=["\'])([A-Za-z0-9_\-]+)(["\'])', re.I)


def parse_date(s: Optional[str], naive_tz: str = "UTC") -> Optional[datetime]:
    """여러 형식의 날짜를 UTC aware datetime 으로. 실패하면 None."""
    if not s:
        return None
    s = s.strip()
    if not s:
        return None
    tz = ZoneInfo(naive_tz) if naive_tz != "UTC" else UTC
    # epoch
    if s.isdigit() and len(s) in (10, 13):
        v = int(s)
        return datetime.fromtimestamp(v / 1000.0 if len(s) == 13 else v, UTC)
    # 네이버식 YYYYMMDDHHMM[SS]
    if s.isdigit() and len(s) in (12, 14):
        fmt = "%Y%m%d%H%M" if len(s) == 12 else "%Y%m%d%H%M%S"
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=tz).astimezone(UTC)
        except ValueError:
            return None
    # RFC822 (+09:00 처럼 콜론이 든 오프셋은 3.9 에서 naive 로 떨어지므로 고친다)
    fixed = _OFFSET_COLON.sub(r"\1\2", s)
    if "," in fixed or re.match(r"^\d{1,2} [A-Za-z]{3} \d{4}", fixed):
        try:
            dt = parsedate_to_datetime(fixed)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            return dt.astimezone(UTC)
        except (TypeError, ValueError, IndexError):
            pass
    # ISO 8601
    iso = s.replace("Z", "+00:00")
    if re.match(r"^\d{4}-\d\d-\d\dT", iso):
        iso = re.sub(r"\.\d+", "", iso)
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            return dt.astimezone(UTC)
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y.%m.%d %H:%M", "%Y-%m-%d", "%Y.%m.%d", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=tz).astimezone(UTC)
        except ValueError:
            continue
    return None


def decode_xml(body: bytes) -> str:
    """BOM·EUC-KR 선언을 처리해 ET 가 읽을 수 있는 문자열로."""
    m = _XML_DECL_ENC.match(body.lstrip(b"\xef\xbb\xbf \r\n\t"))
    enc = m.group(2).decode("ascii").lower() if m else "utf-8"
    if enc in ("euc-kr", "ks_c_5601-1987", "cp949"):
        text = body.decode("cp949", "replace")
        text = re.sub(r'encoding=["\'][A-Za-z0-9_\-]+["\']', 'encoding="utf-8"', text, count=1)
        return text
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return body.decode("utf-8", "replace")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_feed(body: bytes, naive_tz: str = "UTC") -> List[Dict[str, Any]]:
    """RSS 2.0 / Atom 을 [{title, link, id, published, summary, source, source_url}] 로."""
    text = decode_xml(body)
    # 선언에 encoding 이 남아 있으면 str 파싱에서 오류가 나므로 선언을 뗀다.
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text, count=1)
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        # 흔한 깨진 엔티티 보정 후 한 번 더
        text2 = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9A-Fa-f]+);)", "&amp;", text)
        root = ET.fromstring(text2)
    out: List[Dict[str, Any]] = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        d: Dict[str, Any] = {"title": "", "link": "", "id": "", "published": None, "summary": "", "source": "", "source_url": ""}
        date_s = ""
        for ch in el:
            name = _local(ch.tag)
            val = (ch.text or "").strip()
            if name == "title":
                d["title"] = html.unescape(html.unescape(val))
            elif name == "link":
                href = ch.attrib.get("href")
                if href:
                    if ch.attrib.get("rel", "alternate") == "alternate" or not d["link"]:
                        d["link"] = href
                elif val:
                    d["link"] = val
            elif name in ("guid", "id"):
                d["id"] = val
            elif name in ("pubdate", "published", "date") or (name == "updated" and not date_s):
                date_s = val or date_s
            elif name in ("description", "summary", "encoded", "content"):
                if val and len(val) > len(d["summary"]) and name in ("description", "summary"):
                    d["summary"] = val
                elif val and not d["summary"]:
                    d["summary"] = val
            elif name == "source":
                d["source"] = val
                d["source_url"] = ch.attrib.get("url", "")
            elif name in ("creator", "contributor") and not d["source"]:
                d["author"] = val
        d["published"] = parse_date(date_s, naive_tz)
        if d["title"] and (d["link"] or d["id"]):
            out.append(d)
    return out


def too_old(dt: Optional[datetime], now: datetime, max_age: timedelta) -> bool:
    return dt is None or (now - dt) > max_age
