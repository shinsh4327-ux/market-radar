"""제목 정규화·토큰화·유사도. 형태소 분석기 없이 한/영을 처리한다."""
from __future__ import annotations

import html
import re
import unicodedata
from typing import Iterable, List, Set

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9&'\-]*|\d+(?:[.,]\d+)*%?|[가-힣]+")

EN_STOP = {
    "a", "an", "the", "and", "or", "but", "of", "to", "in", "on", "for", "with", "at", "by", "from", "as", "is", "are",
    "was", "were", "be", "been", "it", "its", "this", "that", "these", "those", "after", "before", "over", "into", "amid",
    "says", "say", "said", "will", "would", "could", "may", "might", "new", "how", "why", "what", "when", "here", "s",
    "stock", "stocks", "shares", "share", "inc", "corp", "co", "ltd", "news", "today", "now", "just", "than", "more",
    "up", "down", "vs", "about", "you", "your", "need", "know", "has", "have", "had", "not", "no", "can", "do", "does",
}
KO_STOP = {
    "관련", "종합", "속보", "단독", "오늘", "내일", "어제", "이번", "지난", "올해", "내년", "대한", "위해", "통해", "따라",
    "기자", "뉴스", "것으로", "한다", "했다", "있다", "된다", "이다", "주가", "특징주", "마감", "장중", "개장",
}
# 어절 끝 조사(길이 3 이상인 어절에서만 제거)
_KO_SUFFIX = re.compile(
    r"(으로부터|에서는|으로는|에게서|이라는|라는|에서|으로|에게|까지|부터|보다|처럼|이나|에는|에도|와의|과의|로의|은|는|이|가|을|를|의|에|로|도|와|과|만|서)$"
)

# "제목 - 매체명" 꼬리표 제거용
_TAIL = re.compile(r"\s+[-–—|]\s+[^-–—|]{1,40}$")


def strip_html(s: str) -> str:
    if not s:
        return ""
    s = html.unescape(_TAG.sub(" ", s))
    return _WS.sub(" ", s).strip()


def strip_publisher_tail(title: str, publisher: str = "") -> str:
    """구글 뉴스식 '제목 - 매체' 꼬리를 뗀다. 매체명을 알면 정확히, 모르면 건드리지 않는다."""
    t = title.strip()
    if publisher:
        for sep in (" - ", " – ", " — ", " | "):
            tail = sep + publisher.strip()
            if t.lower().endswith(tail.lower()):
                return t[: -len(tail)].strip()
    return t


def normalize(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return _WS.sub(" ", s).strip()


def detect_lang(s: str) -> str:
    ko = sum(1 for ch in s if "가" <= ch <= "힣")
    return "ko" if ko >= max(2, len(s) * 0.15) else "en"


def tokens(s: str) -> List[str]:
    """중복 판정용 토큰. 영어는 소문자 단어, 한글은 조사 제거한 어절."""
    out: List[str] = []
    for m in _TOKEN.finditer(normalize(s)):
        w = m.group(0)
        if "가" <= w[0] <= "힣":
            if len(w) >= 3:
                w2 = _KO_SUFFIX.sub("", w)
                if len(w2) >= 2:
                    w = w2
            if w in KO_STOP or len(w) < 2:
                continue
            out.append(w)
        else:
            w = w.lower().strip("'-")
            if w.endswith("'s"):
                w = w[:-2]
            if not w or w in EN_STOP:
                continue
            if len(w) == 1 and not w.isdigit():
                continue
            out.append(w)
    return out


def token_set(s: str) -> Set[str]:
    return set(tokens(s))


def jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    return inter / float(len(sa | sb))


def containment(a: Iterable[str], b: Iterable[str]) -> float:
    """작은 쪽 집합이 큰 쪽에 얼마나 포함되는가."""
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(min(len(sa), len(sb)))


def similar(a: Iterable[str], b: Iterable[str]) -> float:
    """중복 기사 판정 점수(0..1). 자카드와 포함도를 섞는다."""
    sa, sb = set(a), set(b)
    if len(sa) < 3 or len(sb) < 3:
        return 1.0 if sa == sb and sa else 0.0
    j = jaccard(sa, sb)
    c = containment(sa, sb)
    # 짧은 제목이 긴 제목에 거의 다 포함되면 같은 기사로 본다(단, 공통 토큰 4개 이상).
    if len(sa & sb) >= 4:
        return max(j, 0.85 * c)
    return j


# ---- 중복 묶기용 특징(조사에서 실측: IDF 가중 자카드 0.30 이 한국어 제목에 가장 깔끔) ----
_BRACKET_TAG = re.compile(r"[\[\(<【]\s*(속보|단독|종합|종합2보|1보|2보|3보|특징주|포토|영상|인터뷰|fn마켓워치|마켓인|LEAD|2nd LD|3rd LD|URGENT|Exclusive|Breaking|Update\s*\d*|Updated)\s*[\]\)>】]", re.I)
_URGENT = re.compile(r"(속보|단독|URGENT|Exclusive|Breaking)", re.I)


def urgency_flag(title: str) -> bool:
    """[속보]/[단독]/Exclusive/Breaking 꼬리표가 있는가."""
    m = _BRACKET_TAG.search(title or "")
    if m and _URGENT.search(m.group(0)):
        return True
    return bool(re.match(r"^\s*(Exclusive|Breaking)\s*[:\-–]", title or "", re.I))


def strip_tags_in_title(title: str) -> str:
    return _WS.sub(" ", _BRACKET_TAG.sub(" ", title or "")).strip()


def features(title: str) -> List[str]:
    """영어는 단어, 한글은 어절 안의 글자 2-그램. 순서 없는 집합으로 쓴다."""
    out: List[str] = []
    for m in _TOKEN.finditer(normalize(strip_tags_in_title(title))):
        w = m.group(0)
        if "\uac00" <= w[0] <= "\ud7a3":
            if w in KO_STOP:
                continue
            if len(w) == 1:
                continue
            if len(w) == 2:
                out.append(w)
            else:
                out.extend(w[i:i + 2] for i in range(len(w) - 1))
        else:
            w = w.lower().strip("'-")
            if w.endswith("'s"):
                w = w[:-2]
            if not w or w in EN_STOP or (len(w) == 1 and not w.isdigit()):
                continue
            out.append(w)
    return out


def weighted_jaccard(a: Iterable[str], b: Iterable[str], idf) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    inter = sum(idf(t) for t in sa & sb)
    union = sum(idf(t) for t in sa | sb)
    return inter / union if union > 0 else 0.0
