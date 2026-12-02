"""알림 문구 조립: 카카오톡용 짧은 글, 이메일용 HTML/텍스트."""
from __future__ import annotations

import html
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import Config
from ..models import Impact, now_utc
from ..timeutil import ago, fmt_local

DISCLAIMER = "정보 정리용 자동 분석이며 투자 권유가 아닙니다. 점수·예상 변동은 규칙 기반 추정치입니다."

TIER_NAME = {1: "공식", 2: "통신·경제지", 3: "주요 매체", 4: "기타 매체", 5: "커뮤니티"}


def arrow(direction: float) -> str:
    if direction >= 0.25:
        return "▲"
    if direction <= -0.25:
        return "▼"
    return "◆"


def dir_word(direction: float) -> str:
    if direction >= 0.25:
        return "긍정"
    if direction <= -0.25:
        return "부정"
    return "방향 혼재"


def fmt_move(im: Impact, cfg: Optional[Config] = None) -> str:
    """예상 변동 표기. 방향이 불명확하면 변동폭만."""
    if im.components.get("factor"):
        unit = "bp" if im.components.get("unit_bp") else "%"
        if im.components.get("observed"):
            return "%+.2f%s (%.1fσ, 관측)" % (im.expected_move_pct, unit, abs(im.components.get("z", 0.0)))
        return "%+.2f%s 예상" % (im.expected_move_pct, unit)
    if abs(im.direction) < 0.25:
        ea = im.components.get("expected_abs", abs(im.expected_move_pct))
        return "±%.1f%%" % ea if ea else "-"
    return "%+.1f%%" % im.expected_move_pct


def _safe_url(u: str) -> bool:
    """피드가 준 URL 중 http(s) 만 링크로 쓴다(javascript:, data: 등은 글자로만)."""
    return bool(u) and u.strip().lower().startswith(("http://", "https://"))


def _one_line(s: str) -> str:
    """메일 제목줄용: 줄바꿈·제어문자를 공백으로(헤더 주입 방지)."""
    return " ".join("".join(ch if ch >= " " else " " for ch in (s or "")).split())


def _truncate(s: str, n: int) -> str:
    s = s.strip()
    return s if len(s) <= n else s[: max(0, n - 1)].rstrip() + "…"


def headline_emoji(sa: Any) -> str:
    d = sa.top.direction
    if sa.rumor:
        return "⚠️"
    return "🟢" if d >= 0.25 else ("🔴" if d <= -0.25 else "🟡")


def kakao_text(cfg: Config, sa: Any, limit: int = 200) -> str:
    """카카오톡 '나에게 보내기' 텍스트(기본 200자 제한)에 맞춘다."""
    top = sa.top
    lines: List[str] = []
    head = "%s %s %s %d점" % (headline_emoji(sa), cfg.asset_label(top.asset), dir_word(top.direction), round(top.score))
    lines.append(head)
    tail_parts = ["%s · 예상 %s · 신뢰 %d%%" % (sa.event_label, fmt_move(top), round(top.confidence * 100))]
    others = [im for im in sa.impacts[1:4]]
    if others:
        tail_parts.append("연관: " + ", ".join("%s%s%d" % (cfg.asset_name(im.asset), arrow(im.direction), round(im.score)) for im in others))
    meta = "%s · 매체 %d곳 · %s" % (top.path, sa.n_publishers, ago(sa.published_at))
    if sa.rumor:
        meta = "미확인 · " + meta
    fixed = "\n".join([head] + tail_parts + [meta])
    room = limit - len(fixed) - 1
    title = _truncate(sa.title, max(20, room))
    text = "\n".join([head, title] + tail_parts + [meta])
    return _truncate(text, limit)


def _score_bar(score: float, direction: float) -> str:
    color = "#1a7f37" if direction >= 0.25 else ("#cf222e" if direction <= -0.25 else "#9a6700")
    w = max(4, min(100, int(round(score))))
    return (
        '<div style="background:#eaeef2;border-radius:4px;width:90px;height:8px;display:inline-block;vertical-align:middle;">'
        '<div style="background:%s;border-radius:4px;width:%dpx;height:8px;"></div></div>' % (color, int(w * 0.9))
    )


def _impact_rows(cfg: Config, impacts: Sequence[Impact]) -> str:
    rows = []
    for im in impacts:
        color = "#1a7f37" if im.direction >= 0.25 else ("#cf222e" if im.direction <= -0.25 else "#9a6700")
        rows.append(
            "<tr>"
            '<td style="padding:6px 8px;border-bottom:1px solid #eaeef2;font-weight:600;white-space:nowrap;">%s</td>'
            '<td style="padding:6px 8px;border-bottom:1px solid #eaeef2;color:%s;white-space:nowrap;">%s %s</td>'
            '<td style="padding:6px 8px;border-bottom:1px solid #eaeef2;white-space:nowrap;">%s <b>%d</b></td>'
            '<td style="padding:6px 8px;border-bottom:1px solid #eaeef2;white-space:nowrap;">%s</td>'
            '<td style="padding:6px 8px;border-bottom:1px solid #eaeef2;color:#57606a;font-size:12px;">%s · 신뢰 %d%%</td>'
            "</tr>"
            % (
                html.escape(cfg.asset_label(im.asset)), color, arrow(im.direction), dir_word(im.direction),
                _score_bar(im.score, im.direction), round(im.score), html.escape(fmt_move(im)),
                html.escape(im.path), round(im.confidence * 100),
            )
        )
    return (
        '<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;width:100%%;font-size:13px;">'
        '<tr style="text-align:left;color:#57606a;font-size:11px;">'
        '<th style="padding:4px 8px;">자산</th><th style="padding:4px 8px;">방향</th><th style="padding:4px 8px;">영향 점수</th>'
        '<th style="padding:4px 8px;">예상 변동</th><th style="padding:4px 8px;">경로</th></tr>%s</table>' % "".join(rows)
    )


def _why_line(sa: Any) -> str:
    c = sa.top.components
    if c.get("factor") or c.get("quant"):
        return "팩터(금리·환율·지수) 변동에 종목별 민감도(베타)를 곱한 정량 추정입니다. 베타가 통계적으로 유의하지 않은 종목은 표시하지 않습니다."
    parts = [
        "기본강도 %.2f" % c.get("base", 0), "관련도 %.2f" % c.get("relevance", 0), "신규성 %.2f" % c.get("novelty", 0),
        "출처 신뢰 %.2f" % c.get("credibility", 0), "교차확인 %.2f" % c.get("corroboration", 0),
        "시장반응 %.2f" % c.get("market_conf", 0), "시간감쇠 %.2f" % c.get("decay", 0),
    ]
    s = "점수 = " + " × ".join(parts)
    if c.get("contra"):
        s += " · ⚠️ 현재 시장 반응은 추정 방향과 반대"
    elif c.get("pending"):
        s += " · 시장 반응 미확인(장 마감 또는 시세 없음)"
    return s


def story_block_html(cfg: Config, sa: Any) -> str:
    badge_color = "#cf222e" if sa.tier == "instant" else "#0969da"
    badge = "즉시" if sa.tier == "instant" else "요약"
    flags = []
    if getattr(sa, "denied", False):
        flags.append('<span style="color:#9a6700;">⚠️ 당사자 부인·해명</span>')
    elif sa.rumor:
        flags.append('<span style="color:#9a6700;">⚠️ 미확인·루머성</span>')
    if getattr(sa, "urgent", False):
        flags.append("속보·단독 표시")
    flags.append("출처 등급: %s" % TIER_NAME.get(sa.best_tier, "기타"))
    flags.append("보도 매체 %d곳" % sa.n_publishers)
    flags.append(html.escape(fmt_local(cfg, sa.published_at)))
    src_links = " · ".join(
        ('<a href="%s" style="color:#0969da;text-decoration:none;">%s</a>' % (html.escape(u, quote=True), html.escape(p or "원문")))
        if _safe_url(u) else html.escape(p or "원문")
        for p, u in sa.sources[:6]
    )
    summary = ('<div style="color:#24292f;font-size:13px;margin:6px 0 8px;">%s</div>' % html.escape(_truncate(sa.summary, 320))) if sa.summary else ""
    commentary = (
        '<div style="background:#f6f8fa;border-left:3px solid #8250df;padding:8px 10px;margin:8px 0;font-size:13px;">%s</div>'
        % html.escape(sa.commentary) if sa.commentary else ""
    )
    return (
        '<div style="border:1px solid #d0d7de;border-radius:8px;padding:14px 14px 10px;margin:0 0 14px;">'
        '<div style="font-size:11px;color:#57606a;margin-bottom:4px;">'
        '<span style="background:%s;color:#fff;border-radius:10px;padding:1px 8px;font-weight:600;">%s</span> '
        '<span style="margin-left:4px;">%s</span></div>'
        '<div style="font-size:16px;font-weight:700;line-height:1.35;margin:2px 0 4px;">'
        '<a href="%s" style="color:#24292f;text-decoration:none;">%s</a></div>'
        '<div style="font-size:11px;color:#57606a;">%s</div>%s%s%s'
        '<div style="font-size:11px;color:#8c959f;margin-top:8px;">%s</div>%s'
        '<div style="font-size:12px;margin-top:6px;">원문: %s</div></div>'
        % (
            badge_color, badge, html.escape(sa.event_label), html.escape(sa.url if _safe_url(sa.url) else "#", quote=True), html.escape(sa.title),
            " · ".join(flags), summary, commentary, _impact_rows(cfg, sa.impacts), html.escape(_why_line(sa)),
            ('<div style="font-size:11px;color:#9a6700;margin-top:4px;">※ %s</div>' % html.escape(sa.note)) if getattr(sa, "note", "") else "",
            src_links,
        )
    )


def _wrap(title: str, inner: str, preheader: str = "") -> str:
    return (
        '<!doctype html><html><body style="margin:0;padding:0;background:#ffffff;">'
        '<div style="display:none;max-height:0;overflow:hidden;">%s</div>'
        '<div style="max-width:680px;margin:0 auto;padding:16px;font-family:-apple-system,BlinkMacSystemFont,\'Apple SD Gothic Neo\',\'Malgun Gothic\',sans-serif;color:#24292f;">'
        '<div style="font-size:18px;font-weight:700;margin:0 0 12px;">%s</div>%s'
        '<div style="font-size:11px;color:#8c959f;border-top:1px solid #eaeef2;padding-top:10px;margin-top:6px;">%s</div>'
        "</div></body></html>" % (html.escape(preheader), html.escape(title), inner, html.escape(DISCLAIMER))
    )


def story_text(cfg: Config, sa: Any) -> str:
    lines = ["[%s] %s" % (sa.event_label, sa.title)]
    for im in sa.impacts:
        lines.append(
            "  %s %s %s %d점 · 예상 %s · %s · 신뢰 %d%%"
            % (arrow(im.direction), cfg.asset_label(im.asset), dir_word(im.direction), round(im.score), fmt_move(im), im.path, round(im.confidence * 100))
        )
    lines.append("  매체 %d곳 · %s%s" % (sa.n_publishers, fmt_local(cfg, sa.published_at), " · 미확인" if sa.rumor else ""))
    lines.append("  " + sa.url)
    return "\n".join(lines)


def instant_email(cfg: Config, sa: Any) -> Tuple[str, str, str]:
    top = sa.top
    subject = "%s [%d점] %s %s — %s" % (
        headline_emoji(sa), round(top.score), cfg.asset_name(top.asset), dir_word(top.direction), _truncate(sa.title, 70)
    )
    body = story_block_html(cfg, sa)
    pre = "%s · 예상 %s · %s" % (sa.event_label, fmt_move(top), top.path)
    return _one_line(subject), _wrap("마켓 레이더 즉시 알림", body, pre), story_text(cfg, sa) + "\n\n" + DISCLAIMER


def _snapshot_html(cfg: Config, snapshot: Sequence[Dict[str, Any]]) -> str:
    if not snapshot:
        return ""
    cells = []
    for q in snapshot:
        ch = q.get("change_pct")
        color = "#57606a" if ch is None else ("#1a7f37" if ch >= 0 else "#cf222e")
        cells.append(
            '<td style="padding:6px 10px;border:1px solid #eaeef2;font-size:12px;white-space:nowrap;">'
            '<div style="color:#57606a;">%s</div><div style="font-weight:600;">%s <span style="color:%s;">%s</span></div></td>'
            % (html.escape(q["name"]), html.escape(q.get("price_s", "-")), color, html.escape(q.get("change_s", "")))
        )
    rows = []
    for i in range(0, len(cells), 4):
        rows.append("<tr>%s</tr>" % "".join(cells[i:i + 4]))
    return '<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;margin:0 0 14px;">%s</table>' % "".join(rows)


def digest_email(
    cfg: Config, title: str, alerts: Sequence[Any], snapshot: Sequence[Dict[str, Any]] = (), notes: Sequence[str] = (),
    extra_html: str = "",
) -> Tuple[str, str, str]:
    now = now_utc()
    n_inst = sum(1 for a in alerts if a.tier == "instant")
    subject = "📊 %s — %d건%s" % (title, len(alerts), (" (즉시 %d)" % n_inst if n_inst else ""))
    parts: List[str] = []
    parts.append('<div style="font-size:12px;color:#57606a;margin:-6px 0 12px;">%s 기준</div>' % html.escape(fmt_local(cfg, now)))
    parts.append(_snapshot_html(cfg, snapshot))
    if extra_html:
        parts.append(extra_html)
    if not alerts:
        parts.append('<div style="font-size:13px;color:#57606a;margin:8px 0 14px;">이 기간에 기준 점수를 넘은 항목이 없습니다.</div>')
    # 자산별 한 줄 요약
    by_asset: Dict[str, List[Tuple[Any, Impact]]] = {}
    for sa in alerts:
        for im in sa.impacts:
            by_asset.setdefault(im.asset, []).append((sa, im))
    if by_asset:
        rows = []
        for asset, lst in sorted(by_asset.items(), key=lambda kv: -max(im.score for _, im in kv[1])):
            lst.sort(key=lambda t: -t[1].score)
            net = sum(im.direction * im.score for _, im in lst)
            tot = sum(im.score for _, im in lst) or 1.0
            bias = net / tot
            color = "#1a7f37" if bias >= 0.25 else ("#cf222e" if bias <= -0.25 else "#9a6700")
            rows.append(
                '<tr><td style="padding:5px 8px;border-bottom:1px solid #eaeef2;font-weight:600;white-space:nowrap;">%s</td>'
                '<td style="padding:5px 8px;border-bottom:1px solid #eaeef2;color:%s;white-space:nowrap;">%s %s</td>'
                '<td style="padding:5px 8px;border-bottom:1px solid #eaeef2;white-space:nowrap;">%d건 · 최고 %d점</td>'
                '<td style="padding:5px 8px;border-bottom:1px solid #eaeef2;color:#57606a;font-size:12px;">%s</td></tr>'
                % (
                    html.escape(cfg.asset_label(asset)), color, arrow(bias), dir_word(bias), len(lst), round(lst[0][1].score),
                    html.escape(_truncate(lst[0][0].title, 60)),
                )
            )
        parts.append(
            '<div style="font-size:14px;font-weight:700;margin:4px 0 6px;">내 자산별 요약</div>'
            '<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;width:100%%;font-size:13px;margin:0 0 16px;">%s</table>'
            % "".join(rows)
        )
    if alerts:
        parts.append('<div style="font-size:14px;font-weight:700;margin:4px 0 8px;">항목별 상세 (영향 점수 순)</div>')
        for sa in alerts:
            parts.append(story_block_html(cfg, sa))
    if notes:
        parts.append(
            '<div style="font-size:11px;color:#9a6700;margin:4px 0 10px;">수집 경고: %s</div>'
            % html.escape(" / ".join(notes[:6]))
        )
    text_lines = [title, fmt_local(cfg, now) + " 기준", ""]
    for sa in alerts:
        text_lines.append(story_text(cfg, sa))
        text_lines.append("")
    text_lines.append(DISCLAIMER)
    pre = "; ".join(_truncate(sa.title, 40) for sa in alerts[:3])
    return _one_line(subject), _wrap(title, "".join(parts), pre), "\n".join(text_lines)


def digest_kakao(cfg: Config, title: str, alerts: Sequence[Any], limit: int = 200) -> str:
    lines = ["📊 %s %d건" % (title, len(alerts))]
    for sa in alerts[:4]:
        top = sa.top
        lines.append("%s%s %d %s" % (arrow(top.direction), cfg.asset_name(top.asset), round(top.score), _truncate(sa.title, 26)))
    lines.append("상세는 이메일 확인")
    return _truncate("\n".join(lines), limit)


# ---------------------------------------------------------------- 텔레그램(HTML)
def _tg_link(url: str, label: str) -> str:
    if not url or not url.lower().startswith(("http://", "https://")):
        return html.escape(label)
    return '<a href="%s">%s</a>' % (html.escape(url, quote=True), html.escape(label))


def telegram_story_html(cfg: Config, sa: Any, max_impacts: int = 6, with_why: bool = True) -> str:
    """텔레그램용 스토리 한 건. 제목은 원문 링크, 자산별 영향은 한 줄씩."""
    flags = []
    if getattr(sa, "denied", False):
        flags.append("부인·해명")
    elif sa.rumor:
        flags.append("미확인")
    if getattr(sa, "urgent", False):
        flags.append("속보")
    head = "%s <b>%s</b> · %s%s" % (
        headline_emoji(sa), html.escape(sa.event_label), _tg_link(sa.url, _truncate(sa.title, 140)),
        (" <i>(%s)</i>" % ", ".join(flags)) if flags else "",
    )
    lines = [head]
    for im in sa.impacts[:max_impacts]:
        lines.append(
            "%s <b>%s</b> %s %d점 · 예상 %s · %s"
            % (arrow(im.direction), html.escape(cfg.asset_label(im.asset)), dir_word(im.direction), round(im.score),
               html.escape(fmt_move(im)), html.escape(_truncate(im.path, 60)))
        )
    if len(sa.impacts) > max_impacts:
        lines.append("… 외 %d개 자산" % (len(sa.impacts) - max_impacts))
    meta = "매체 %d곳 · 신뢰 %d%% · %s" % (sa.n_publishers, round(sa.top.confidence * 100), html.escape(fmt_local(cfg, sa.published_at)))
    lines.append("<i>%s</i>" % meta)
    if sa.commentary:
        lines.append(html.escape(_truncate(sa.commentary, 400)))
    if with_why and getattr(sa, "note", ""):
        lines.append("<i>※ %s</i>" % html.escape(_truncate(sa.note, 160)))
    return "\n".join(lines)


def telegram_digest_html(cfg: Config, title: str, alerts: Sequence[Any], snapshot: Sequence[Dict[str, Any]] = (), limit: int = 3900) -> str:
    parts = ["📊 <b>%s</b> — %d건" % (html.escape(title), len(alerts))]
    if snapshot:
        snap = " · ".join("%s %s" % (html.escape(q["name"]), html.escape(q.get("change_s", ""))) for q in snapshot[:9] if q.get("change_s"))
        if snap:
            parts.append("<i>%s</i>" % snap)
    if not alerts:
        parts.append("이 기간에 기준 점수를 넘은 항목이 없습니다.")
    used = sum(len(x) for x in parts) + 60
    shown = 0
    for sa in alerts:
        block = telegram_story_html(cfg, sa, max_impacts=3, with_why=False)
        if used + len(block) + 2 > limit:
            break
        parts.append(block)
        used += len(block) + 2
        shown += 1
    if shown < len(alerts):
        parts.append("… 외 %d건" % (len(alerts) - shown))
    parts.append("<i>정보 정리용 자동 분석, 투자 권유 아님</i>")
    return "\n\n".join(parts)
