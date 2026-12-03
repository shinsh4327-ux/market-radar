"""명령줄 진입점:  python3 -m radar <명령>

  run            수집 → 분석 → 즉시 알림 발송 (+ 예약 시각이면 다이제스트)   [launchd 가 주기적으로 실행]
  digest         지금 다이제스트 발송 (--dry-run 이면 HTML 을 data/ 에 저장만)
  status         수집기·알림 채널·최근 실행 상태
  top            최근 영향도 상위 스토리 (점수 근거 포함)
  explain ID     스토리 하나의 점수 분해
  betas          종목별 팩터 민감도 표
  calibrate      알림 사후 점검(적중률) 보고
  setup          받는 주소·보내는 계정·비밀값 설정 (대화형)
  setup-kakao    카카오톡 나에게 보내기 로그인
  setup-telegram 텔레그램 봇 연결
  setup-email    보내는 Gmail·앱 비밀번호 입력 후 시험 메일
  setup-dart     OpenDART 인증키 저장(한국 내부자 거래 상세를 공식 API로)
  cloud-secrets  GitHub Actions 시크릿 값을 하나씩 클립보드로 복사
  test-notify    시험 알림 발송
  install / uninstall   launchd 등록 / 해제
"""
from __future__ import annotations

import argparse
import fcntl
import getpass
import json
import logging
import logging.handlers
import os
import signal
import socket
import sys
import time
from datetime import timedelta
from typing import Any, Dict, List, Optional

from . import secrets
from .config import Config
from .models import from_iso, now_utc, to_iso
from .store import Store

log = logging.getLogger("radar")
LABEL = "com.marketradar.run"


def _setup_logging(cfg: Config, verbose: bool) -> None:
    logdir = os.path.join(cfg.data_dir, "logs")
    os.makedirs(logdir, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(os.path.join(logdir, "radar.log"), maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    if verbose:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        log.addHandler(sh)
    log.setLevel(logging.INFO)


def _online(tries: int = 6, wait: float = 3.0) -> bool:
    for _ in range(tries):
        try:
            socket.create_connection(("query1.finance.yahoo.com", 443), timeout=5).close()
            return True
        except OSError:
            time.sleep(wait)
    return False


def _apply_host_headers(cfg: Config) -> None:
    from . import net

    ua = cfg.get("sec.user_agent", "") or os.environ.get("SEC_USER_AGENT", "") or (secrets.get("sec_user_agent") or "")
    if ua:
        for host in ("www.sec.gov", "data.sec.gov", "efts.sec.gov"):
            net.HOST_HEADERS[host] = {"User-Agent": ua}


# ---------------------------------------------------------------- run
def cmd_run(args: argparse.Namespace, cfg: Config) -> int:
    from .digest import due_slot, send_digest
    from .notify import Notifier
    from .pipeline import Pipeline

    lock = open(os.path.join(cfg.data_dir, "run.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("이미 실행 중입니다.")
        return 0
    if not args.offline and not _online():
        log.info("offline; skip run")
        print("네트워크에 연결되어 있지 않아 건너뜁니다.")
        return 0
    from . import net

    # 두 단계 시한. (1) 수집 예산: 넘기면 새 요청을 시작하지 않고 남은 수집기를 다음 실행으로 미룬 뒤,
    #     이미 모은 것만으로 분석·발송까지 마친다. (2) 최종 시한: 그래도 안 끝나면 실행을 중단한다.
    #     최종 시한 예외는 BaseException 이라 수집기의 `except Exception` 에 삼켜지지 않는다.
    def _deadline(*_: Any) -> None:
        raise net.RunDeadline()

    net.set_budget(float(cfg.get("run.collect_budget_seconds", 240)))
    signal.signal(signal.SIGALRM, _deadline)
    signal.alarm(int(cfg.get("run.deadline_seconds", 420)))
    _apply_host_headers(cfg)
    store = Store(cfg.db_path)
    started = time.time()
    try:
        pipe = Pipeline(cfg, store)
        # 두 곳(맥·클라우드)에서 동시에 보내면 중복되므로, 한쪽은 RADAR_SEND=0 또는 run.send=false 로 끈다.
        send_on = os.environ.get("RADAR_SEND", "1") != "0" and bool(cfg.get("run.send", True))
        notifier = None if (args.no_send or args.dry_run or not send_on) else Notifier(cfg, store)
        only = set(args.only.split(",")) if args.only else None
        summary = pipe.run(notifier=notifier, only=only, force=args.force, dry_run=args.dry_run)
        # 맥이 실행 도중 잠들었다 깨면(벽시계가 크게 뜀) 다이제스트는 다음 실행으로 미룬다.
        if notifier is not None and time.time() - started < 600:
            slot = due_slot(cfg, store)
            if slot and not only:
                summary["digest"] = {k: v for k, v in send_digest(pipe, notifier).items() if k != "html"}
        line = "수집 %d · 스토리 %d · 즉시후보 %d" % (summary["collected"], summary["stories_touched"], summary["instant_candidates"])
        if "dispatch" in summary:
            d = summary["dispatch"]
            line += " · 발송 %d · 보류 %d · 요약행 %d" % (d.get("sent", 0), d.get("held", 0), d.get("downgraded", 0))
        if summary.get("seeding"):
            line += " · (첫 실행: 기존 기사는 알림 없이 기준선으로만 저장)"
        log.info("run %s %s", line, json.dumps(summary.get("collectors", {}), ensure_ascii=False))
        print(line)
        if not (args.dry_run or args.offline or only):
            try:
                from . import cloudwatch

                signal.alarm(0)                       # 여기서부터는 gh 자체 시한(25초×2)만 적용
                w = cloudwatch.check(cfg, store)
                if w not in ("off", "skipped", "ok"):
                    log.warning("cloud watch: %s", w)
                    print("클라우드 감시: %s" % w)
            except Exception as e:                    # 감시는 부가 기능 — 실패해도 실행 결과는 그대로
                log.warning("cloud watch failed: %s", e)
        if args.verbose or args.dry_run:
            print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
        if args.dry_run:
            _print_top(cfg, store, hours=6, limit=10)
        return 0
    except net.RunDeadline:
        # 쓰다 만 변경은 버린다. 이미 커밋된 수집분 중 채점 안 된 스토리는 다음 실행이 이어서 분석한다.
        store.db.rollback()
        log.error("run deadline exceeded; rolled back the unfinished step")
        return 1
    finally:
        signal.alarm(0)
        net.set_budget(None)
        try:
            last_prune = store.kv_get("last_prune_at")
            if not last_prune or now_utc() - from_iso(last_prune) > timedelta(hours=24):
                store.prune(int(cfg.get("store.keep_days", 120)))
        except Exception as e:
            log.warning("prune skipped: %s", e)
        store.close()


# ---------------------------------------------------------------- 조회
def _print_top(cfg: Config, store: Store, hours: float = 24, limit: int = 15, min_score: float = 0) -> None:
    from .notify import render
    from .pipeline import Pipeline

    pipe = Pipeline(cfg, store)
    since = to_iso(now_utc() - timedelta(hours=hours))
    rows = store.db.execute(
        "SELECT id FROM stories WHERE last_seen>=? AND max_score>=? ORDER BY max_score DESC LIMIT ?", (since, min_score, limit)
    ).fetchall()
    if not rows:
        print("(해당 기간에 점수가 매겨진 스토리가 없습니다)")
        return
    for r in rows:
        sa = pipe.story_alert(r["id"], "digest", min_score=0)
        if sa is None:
            continue
        print("#%d " % r["id"] + render.story_text(cfg, sa))
        print()


def cmd_top(args: argparse.Namespace, cfg: Config) -> int:
    store = Store(cfg.db_path)
    _print_top(cfg, store, hours=args.hours, limit=args.limit, min_score=args.min_score)
    store.close()
    return 0


def cmd_explain(args: argparse.Namespace, cfg: Config) -> int:
    store = Store(cfg.db_path)
    st = store.get_story(args.story_id)
    if st is None:
        print("그런 스토리가 없습니다.")
        return 1
    print("제목:", st["title"])
    print("유형:", cfg.event_types.get(st["event_type"], {}).get("label", st["event_type"]), "| 극성 %.2f" % st["polarity"],
          "| 매체 %d곳 | 출처 등급 %d" % (st["n_publishers"], st["best_tier"]))
    print("주체:", st["entities"])
    print("분석:", st["analysis"])
    for im in store.story_impacts(args.story_id):
        print("  %-22s 점수 %5.1f 방향 %+.2f 예상 %+.2f%% 신뢰 %.2f | %s" % (cfg.asset_label(im.asset), im.score, im.direction, im.expected_move_pct, im.confidence, im.path))
        print("      ", json.dumps(im.components, ensure_ascii=False))
    print("기사:")
    for it in store.story_items(args.story_id)[:12]:
        print("  [%d] %s — %s (%s)" % (it["tier"], it["title"][:90], it["publisher"] or it["source"], it["published_at"]))
    store.close()
    return 0


def cmd_betas(args: argparse.Namespace, cfg: Config) -> int:
    store = Store(cfg.db_path)
    rows = store.get_betas()
    if not rows:
        print("베타가 아직 없습니다. 먼저: python3 -m radar run --only daily_prices")
        return 1
    by: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        by.setdefault(r["asset"], {})[r["factor"]] = r
    factors = [f for f in cfg.factors]
    print("종목별 팩터 민감도 (단변량 회귀, 최근 %d거래일; * = |t|≥2 로 유의). 단위: 팩터 1%%(금리는 1bp) 변동당 종목 %% 변동" % int(cfg.get("betas.window_days", 120)))
    print("%-12s" % "" + "".join("%12s" % cfg.asset_name(f)[:6] for f in factors))
    for aid in cfg.watched_ids():
        if aid not in by:
            continue
        cells = []
        for f in factors:
            r = by[aid].get(f)
            cells.append("%11.3f%s" % (r["beta"], "*" if abs(r["tstat"]) >= 2 else " ") if r else "%12s" % "-")
        print("%-12s" % cfg.asset_name(aid)[:10] + "".join(cells))
    store.close()
    return 0


def cmd_status(args: argparse.Namespace, cfg: Config) -> int:
    from .notify import Notifier

    store = Store(cfg.db_path)
    print("데이터: %s" % cfg.db_path)
    for r in store.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 3").fetchall():
        print("  실행 %s → %s" % (r["started_at"], r["finished_at"] or "(미완료)"))
    print("수집기:")
    for r in store.db.execute("SELECT key,value FROM kv WHERE key LIKE 'last_ok:%' ORDER BY key").fetchall():
        name = r["key"].split(":", 1)[1]
        err = store.kv_get("last_error:" + name, "")
        print("  %-16s 마지막 성공 %s%s" % (name, json.loads(r["value"]), ("  ⚠ " + err[:80]) if err else ""))
    n = store.db.execute("SELECT COUNT(*) c FROM items").fetchone()["c"]
    s = store.db.execute("SELECT COUNT(*) c FROM stories").fetchone()["c"]
    a = store.db.execute("SELECT status, COUNT(*) c FROM alerts GROUP BY status").fetchall()
    print("저장: 기사 %d · 스토리 %d · 알림 %s" % (n, s, {r["status"]: r["c"] for r in a}))
    print("알림 채널:")
    for k, v in Notifier(cfg, store).status().items():
        print("  %-9s %s" % (k, v))
    print("SEC User-Agent: %s" % ("설정됨" if (cfg.get("sec.user_agent") or os.environ.get("SEC_USER_AGENT") or secrets.get("sec_user_agent")) else "미설정 (Form 4 상세 꺼짐)"))
    print("OpenDART 키: %s" % ("설정됨" if (secrets.get("dart_api_key") or os.environ.get("DART_API_KEY")) else "미설정 (한국 내부자 거래 상세 꺼짐)"))
    print("마지막 다이제스트: %s" % (store.kv_get("last_digest_at") or "-"))
    send_on = os.environ.get("RADAR_SEND", "1") != "0" and bool(cfg.get("run.send", True))
    print("발송: %s" % ("이 기기에서 보냄" if send_on else "꺼짐 (run.send=false — 수집·분석만, 발송은 다른 쪽이 담당)"))
    if cfg.get("cloud.repo", "") and not os.environ.get("GITHUB_ACTIONS"):
        print("클라우드 감시: %s · 마지막 확인 %s · 마지막 재시작 %s" % (
            cfg.get("cloud.repo"), store.kv_get("cloud_watch_at") or "-", store.kv_get("cloud_restarted_at") or "-"))
    plist = os.path.expanduser("~/Library/LaunchAgents/%s.plist" % LABEL)
    print("launchd: %s" % ("등록됨" if os.path.exists(plist) else "미등록 (python3 -m radar install)"))
    store.close()
    return 0


def cmd_digest(args: argparse.Namespace, cfg: Config) -> int:
    from .digest import send_digest
    from .notify import Notifier
    from .pipeline import Pipeline

    store = Store(cfg.db_path)
    if args.mark_sent:
        # 발송 주체를 맥↔클라우드로 옮길 때: 다른 쪽이 이미 보낸 요약을 이쪽에서 또 보내지 않도록, 보내지 않고 표시만 한다.
        now = now_utc()
        store.kv_set("last_digest_at", to_iso(now))
        n = store.db.execute(
            "UPDATE alerts SET status='digested' WHERE status IN ('queued','seeded') AND created_at<?", (to_iso(now),)
        ).rowcount
        store.commit()
        store.close()
        print("요약을 보내지 않고 지금까지를 보낸 것으로 표시했습니다(대기 중이던 %d행)." % n)
        return 0
    pipe = Pipeline(cfg, store)
    res = send_digest(pipe, None if args.dry_run else Notifier(cfg, store), title=args.title, hours=args.hours, dry_run=args.dry_run)
    if args.dry_run:
        out = os.path.join(cfg.data_dir, "digest_preview.html")
        with open(out, "w", encoding="utf-8") as f:
            f.write(res["html"])
        print("제목: %s\n스토리 %d건 → 미리보기 저장: %s" % (res["subject"], res["stories"], out))
    else:
        print("스토리 %d건 · 발송 채널: %s" % (res["stories"], ", ".join(res.get("channels", [])) or "없음(채널 미설정?)"))
    store.close()
    return 0


def cmd_calibrate(args: argparse.Namespace, cfg: Config) -> int:
    from . import calibrate

    store = Store(cfg.db_path)
    n = calibrate.measure(cfg, store)
    print("새로 측정한 건수: %d\n" % n)
    for h in calibrate.HORIZONS:
        print(calibrate.report(cfg, store, h))
        print()
    store.close()
    return 0


# ---------------------------------------------------------------- 설정
def _local_settings_path(cfg: Config) -> str:
    return os.path.join(cfg.config_dir, "settings.local.json")


def _update_local(cfg: Config, patch: Dict[str, Any]) -> None:
    p = _local_settings_path(cfg)
    cur: Dict[str, Any] = {}
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            cur = json.load(f)

    def merge(a: Dict[str, Any], b: Dict[str, Any]) -> None:
        for k, v in b.items():
            if isinstance(v, dict) and isinstance(a.get(k), dict):
                merge(a[k], v)
            else:
                a[k] = v

    merge(cur, patch)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)


def _ask(prompt: str, default: str = "") -> str:
    v = input("%s%s: " % (prompt, (" [%s]" % default) if default else "")).strip()
    return v or default


def cmd_setup(args: argparse.Namespace, cfg: Config) -> int:
    print("== 마켓 레이더 설정 ==  (엔터 = 현재 값 유지 / 건너뛰기)\n")
    to_cur = ", ".join(cfg.get("email.to", []) or [])
    to = _ask("알림 받을 이메일", to_cur)
    user = _ask("보내는 Gmail 주소 (받는 주소와 다른 계정 권장)", cfg.get("email.username", ""))
    patch: Dict[str, Any] = {"email": {}}
    if to:
        patch["email"]["to"] = [x.strip() for x in to.split(",") if x.strip()]
    if user:
        patch["email"]["username"] = user
    if patch["email"]:
        _update_local(cfg, patch)
    print("\nGmail 앱 비밀번호(16자리) — https://myaccount.google.com/apppasswords 에서 발급 (2단계 인증 필요). 입력은 화면에 보이지 않습니다.")
    pw = getpass.getpass("앱 비밀번호 (건너뛰려면 엔터): ").strip()
    if pw:
        print("  저장 위치:", secrets.put("smtp_password", pw.replace(" ", "")))
    print("\nSEC EDGAR 는 연락처가 든 User-Agent 를 요구합니다(미국 내부자 거래 상세용). 예: market-radar you@example.com")
    ua = _ask("SEC User-Agent (건너뛰려면 엔터)", cfg.get("sec.user_agent", ""))
    if ua:
        _update_local(cfg, {"sec": {"user_agent": ua}})
    print("\nOpenDART 인증키(무료, https://opendart.fss.or.kr) — 한국 내부자 거래의 매수/매도·단가 상세용.")
    dk = getpass.getpass("OpenDART 키 (건너뛰려면 엔터): ").strip()
    if dk:
        print("  저장 위치:", secrets.put("dart_api_key", dk))
    print("\n완료. 이어서:  python3 -m radar test-notify   |   python3 -m radar setup-kakao   |   python3 -m radar install")
    return 0


def cmd_setup_kakao(args: argparse.Namespace, cfg: Config) -> int:
    import http.server
    import secrets as pysecrets
    import urllib.parse
    import webbrowser

    from .notify.kakao import KakaoSender

    print("== 카카오톡 '나에게 보내기' 연결 ==")
    print("주의: 카카오 정책상 나에게 보내기 메시지는 푸시 알림이 울리지 않습니다(조용한 기록용).")
    print("사전 준비(https://developers.kakao.com): 앱 생성 → [앱 > 플랫폼 키 > REST API 키]에서 키 복사, 리다이렉트 URI 에")
    print("  %s  등록 → [카카오 로그인] 사용 ON → [동의항목] '카카오톡 메시지 전송' 선택 동의.\n" % cfg.get("kakao.redirect_uri", "http://localhost:8765/oauth/kakao"))
    if not secrets.get("kakao_rest_key") or args.reset:
        key = getpass.getpass("REST API 키: ").strip()
        if not key:
            print("취소했습니다.")
            return 1
        secrets.put("kakao_rest_key", key)
        cs = getpass.getpass("클라이언트 시크릿 (콘솔에서 사용 안 함이면 엔터): ").strip()
        if cs:
            secrets.put("kakao_client_secret", cs)
    ks = KakaoSender(cfg)
    state = pysecrets.token_urlsafe(16)
    url = ks.authorize_url(state)
    redirect = urllib.parse.urlsplit(ks.redirect_uri)
    got: Dict[str, str] = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            got["code"] = (q.get("code") or [""])[0]
            got["state"] = (q.get("state") or [""])[0]
            got["error"] = (q.get("error_description") or q.get("error") or [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<h3>마켓 레이더: 카카오 로그인 완료. 이 창은 닫아도 됩니다.</h3>".encode("utf-8"))

        def log_message(self, *a: Any) -> None:
            return

    srv = http.server.HTTPServer(("127.0.0.1", redirect.port or 8765), H)
    srv.timeout = 300
    print("브라우저에서 카카오 로그인·동의를 진행하세요. 열리지 않으면 아래 주소를 직접 여세요:\n%s\n" % url)
    webbrowser.open(url)
    srv.handle_request()
    srv.server_close()
    if got.get("error") or not got.get("code"):
        print("실패:", got.get("error") or "인가 코드를 받지 못했습니다.")
        return 1
    if got.get("state") != state:
        print("실패: state 불일치")
        return 1
    ks.exchange_code(got["code"])
    _st = Store(cfg.db_path)
    _st.kv_set("kakao_needs_login", False)
    _st.close()
    ks.send("마켓 레이더 연결 완료 ✅\n이 채팅방에 알림 기록이 쌓입니다(푸시 알림은 울리지 않음).")
    print("연결 완료. 카카오톡 '나와의 채팅'을 확인하세요.")
    return 0


def cmd_setup_telegram(args: argparse.Namespace, cfg: Config) -> int:
    from .notify.telegram import TelegramSender

    print("== 텔레그램 봇 연결 == (휴대폰이 실제로 울리는 채널)")
    print("1) 텔레그램에서 @BotFather → /newbot → 토큰 복사  2) 만든 봇 채팅방에서 Start 누르기\n")
    tok = getpass.getpass("봇 토큰: ").strip()
    if not tok:
        return 1
    from .notify.telegram import TelegramError

    secrets.put("telegram_bot_token", tok)
    ts = TelegramSender(cfg)
    try:
        cid = ts.find_chat_id()
    except TelegramError as e:
        print("실패: %s (토큰을 다시 확인하세요)" % e)
        return 1
    if not cid:
        print("봇에게 온 메시지가 없습니다. 봇 채팅방에서 Start(또는 아무 메시지)를 보낸 뒤 다시 실행하세요.")
        return 1
    secrets.put("telegram_chat_id", cid)
    ts.send("마켓 레이더 연결 완료 ✅")
    print("연결 완료.")
    return 0


def cmd_setup_email(args: argparse.Namespace, cfg: Config) -> int:
    """보내는 Gmail 과 앱 비밀번호만 넣고 바로 시험 메일을 보낸다."""
    from .notify.email import EmailError, EmailSender

    print("== 이메일 발송 설정 ==")
    print("받는 주소: %s" % (", ".join(cfg.get("email.to", []) or []) or "(없음 — python3 -m radar setup 으로 지정)"))
    user = _ask("보내는 Gmail 주소", cfg.get("email.username", ""))
    if not user:
        print("취소했습니다.")
        return 1
    _update_local(cfg, {"email": {"username": user}})
    print("앱 비밀번호(16자리): https://myaccount.google.com/apppasswords 에서 발급(2단계 인증 필요). 입력은 화면에 보이지 않습니다.")
    pw = getpass.getpass("앱 비밀번호: ").strip().replace(" ", "")
    if not pw:
        print("취소했습니다.")
        return 1
    print("저장 위치:", secrets.put("smtp_password", pw))
    cfg2 = Config()
    try:
        EmailSender(cfg2).send("마켓 레이더 시험 메일", "<p>이 메일이 보이면 이메일 알림이 정상입니다.</p>", "이 메일이 보이면 이메일 알림이 정상입니다.")
    except EmailError as e:
        print("발송 실패:", e)
        print("  · 535 오류면 앱 비밀번호가 틀렸거나 그 계정에 2단계 인증이 꺼져 있습니다.")
        return 1
    print("시험 메일을 보냈습니다. 받은편지함(또는 스팸함)을 확인하세요.")
    return 0


def cmd_setup_dart(args: argparse.Namespace, cfg: Config) -> int:
    """OpenDART 인증키(무료)를 저장하고 바로 확인한다."""
    from . import net

    print("== OpenDART 인증키 ==  (https://opendart.fss.or.kr → 인증키 신청/관리 → 인증키 신청, 이메일 인증 후 발급)")
    key = getpass.getpass("인증키(40자, 입력은 보이지 않음): ").strip()
    if not key:
        print("취소했습니다.")
        return 1
    try:
        j = net.get_json("https://opendart.fss.or.kr/api/list.json?crtfc_key=%s&page_count=1" % key, retries=0)
    except net.FetchError as e:
        print("확인 실패: HTTP %s" % e.status)
        return 1
    if j.get("status") not in ("000", "013"):
        print("키가 거부됐습니다: %s %s" % (j.get("status"), j.get("message")))
        return 1
    print("키 확인 완료. 저장 위치:", secrets.put("dart_api_key", key))
    return 0


def cmd_cloud_secrets(args: argparse.Namespace, cfg: Config) -> int:
    """GitHub Actions 시크릿을 하나씩 클립보드에 복사해 준다(값은 화면에 찍지 않는다). 붙여넣기는 사용자가 한다."""
    import subprocess

    settings = {"email": {"username": cfg.get("email.username", ""), "to": cfg.get("email.to", [])},
                "sec": {"user_agent": cfg.get("sec.user_agent", "")}}
    kakao_tokens = ""
    kt = os.path.join(cfg.data_dir, "kakao_tokens.json")
    if os.path.exists(kt):
        with open(kt, "r", encoding="utf-8") as f:
            kakao_tokens = f.read().strip()
    items = [
        ("RADAR_SETTINGS_JSON", json.dumps(settings, ensure_ascii=False)),
        ("RADAR_TELEGRAM_BOT_TOKEN", secrets.get("telegram_bot_token") or ""),
        ("RADAR_TELEGRAM_CHAT_ID", secrets.get("telegram_chat_id") or ""),
        ("RADAR_SMTP_PASSWORD", secrets.get("smtp_password") or ""),
        ("RADAR_DART_API_KEY", secrets.get("dart_api_key") or ""),
        ("RADAR_KAKAO_REST_KEY", secrets.get("kakao_rest_key") or ""),
        ("RADAR_KAKAO_CLIENT_SECRET", secrets.get("kakao_client_secret") or ""),
        ("RADAR_KAKAO_TOKENS_JSON", kakao_tokens),
    ]
    print("저장소 → Settings → Secrets and variables → Actions → New repository secret 에서, 아래 이름으로 하나씩 만드세요.")
    print("각 단계에서 값이 클립보드에 복사됩니다(화면에는 보이지 않음). Secret 칸에 붙여넣고 저장한 뒤 엔터를 누르세요.\n")
    n = 0
    for name, value in items:
        if not value:
            print("· %s — 이 맥에 값이 없어 건너뜁니다." % name)
            continue
        subprocess.run(["/usr/bin/pbcopy"], input=value, text=True)
        n += 1
        input("· Name: %s  → 값이 클립보드에 있습니다. 붙여넣고 저장했으면 엔터 " % name)
    subprocess.run(["/usr/bin/pbcopy"], input="", text=True)
    print("\n%d개 완료. 클립보드는 비웠습니다." % n)
    return 0


def cmd_test_notify(args: argparse.Namespace, cfg: Config) -> int:
    from .notify import Notifier

    store = Store(cfg.db_path)
    n = Notifier(cfg, store)
    for k, v in n.status().items():
        print("  %-9s %s" % (k, v))
    ok = n.send_plain("마켓 레이더 시험 알림", "이 메시지가 보이면 알림 채널이 정상입니다.\n%s" % to_iso(now_utc()))
    print("성공한 채널:", ", ".join(ok) or "없음")
    for e in n.errors:
        print("  오류:", e)
    store.close()
    return 0 if ok else 1


# ---------------------------------------------------------------- launchd
PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/caffeinate</string><string>-i</string>
    <string>/usr/bin/python3</string><string>-B</string><string>-m</string><string>radar</string><string>run</string>
  </array>
  <key>WorkingDirectory</key><string>{root}</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
    <key>LANG</key><string>en_US.UTF-8</string>
  </dict>
  <key>StartCalendarInterval</key><array>
{slots}  </array>
  <key>RunAtLoad</key><true/>
  <key>ExitTimeOut</key><integer>30</integer>
  <key>StandardOutPath</key><string>{root}/data/logs/launchd.out.log</string>
  <key>StandardErrorPath</key><string>{root}/data/logs/launchd.err.log</string>
</dict></plist>
"""


def cmd_install(args: argparse.Namespace, cfg: Config) -> int:
    import subprocess

    every = max(5, int(args.every))
    slots = "".join("    <dict><key>Minute</key><integer>%d</integer></dict>\n" % m for m in range(3, 60, every))
    os.makedirs(os.path.join(cfg.data_dir, "logs"), exist_ok=True)
    path = os.path.expanduser("~/Library/LaunchAgents/%s.plist" % LABEL)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(PLIST.format(label=LABEL, root=cfg.root, slots=slots))
    uid = os.getuid()
    subprocess.run(["/bin/launchctl", "bootout", "gui/%d/%s" % (uid, LABEL)], capture_output=True)
    r = subprocess.run(["/bin/launchctl", "bootstrap", "gui/%d" % uid, path], capture_output=True, text=True)
    if r.returncode != 0:
        print("등록 실패:", r.stderr.strip())
        return 1
    print("등록 완료: %d분마다 실행 (%s)" % (every, path))
    print("참고: 맥이 잠들어 있는 동안에는 실행되지 않고, 깨어나면 밀린 실행 1회가 돕니다.")
    return 0


def cmd_uninstall(args: argparse.Namespace, cfg: Config) -> int:
    import subprocess

    path = os.path.expanduser("~/Library/LaunchAgents/%s.plist" % LABEL)
    subprocess.run(["/bin/launchctl", "bootout", "gui/%d/%s" % (os.getuid(), LABEL)], capture_output=True)
    if os.path.exists(path):
        os.remove(path)
    print("해제 완료.")
    return 0


def cmd_wait_slot(args: argparse.Namespace, cfg: Config) -> int:
    """다음 요약 시각이 --within 분 안이면 그 시각까지 기다린다. 기다렸으면 0, 기다릴 것이 없으면 3.

    클라우드 워크플로가 `run` 뒤에 부른다: 0이면 `run`을 한 번 더 돌려 요약을 제때 보낸다.
    """
    from .digest import next_slot

    send_on = os.environ.get("RADAR_SEND", "1") != "0" and bool(cfg.get("run.send", True))
    if not send_on:
        return 3
    nxt = next_slot(cfg)
    if nxt is None:
        return 3
    slot_dt, name = nxt
    remaining = (slot_dt - now_utc()).total_seconds()
    if remaining > float(args.within) * 60:
        return 3
    print("%s 요약 시각까지 %d초 기다립니다." % (name, max(0, int(remaining))), flush=True)
    while True:
        remaining = (slot_dt - now_utc()).total_seconds()
        if remaining <= 0:
            break
        time.sleep(min(30.0, remaining))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="radar", description="마켓 레이더")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("run")
    p.add_argument("--dry-run", action="store_true", help="발송하지 않고 무엇이 나갈지만 본다")
    p.add_argument("--no-send", action="store_true", help="수집·분석만")
    p.add_argument("--only", default="", help="쉼표로 구분한 수집기 이름")
    p.add_argument("--force", action="store_true", help="수집 주기를 무시하고 전부 실행")
    p.add_argument("--offline", action="store_true")
    p = sub.add_parser("digest")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--hours", type=float, default=None)
    p.add_argument("--title", default=None)
    p.add_argument("--mark-sent", action="store_true", help="보내지 않고 지금까지를 보낸 것으로 표시(발송 주체를 옮길 때)")
    p = sub.add_parser("wait-slot")
    p.add_argument("--within", type=float, default=31, help="이 분 안에 요약 시각이 있으면 그때까지 기다린다")
    sub.add_parser("status")
    p = sub.add_parser("top")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--limit", type=int, default=15)
    p.add_argument("--min-score", type=float, default=0)
    p = sub.add_parser("explain")
    p.add_argument("story_id", type=int)
    sub.add_parser("betas")
    sub.add_parser("calibrate")
    sub.add_parser("setup")
    p = sub.add_parser("setup-kakao")
    p.add_argument("--reset", action="store_true")
    sub.add_parser("setup-telegram")
    sub.add_parser("setup-email")
    sub.add_parser("setup-dart")
    sub.add_parser("cloud-secrets")
    sub.add_parser("test-notify")
    p = sub.add_parser("install")
    p.add_argument("--every", default=10, help="실행 간격(분), 기본 10")
    sub.add_parser("uninstall")
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 0
    cfg = Config()
    _setup_logging(cfg, args.verbose)
    fn = {
        "run": cmd_run, "digest": cmd_digest, "wait-slot": cmd_wait_slot, "status": cmd_status, "top": cmd_top, "explain": cmd_explain, "betas": cmd_betas,
        "calibrate": cmd_calibrate, "setup": cmd_setup, "setup-kakao": cmd_setup_kakao, "setup-telegram": cmd_setup_telegram,
        "setup-email": cmd_setup_email, "setup-dart": cmd_setup_dart, "cloud-secrets": cmd_cloud_secrets,
        "test-notify": cmd_test_notify, "install": cmd_install, "uninstall": cmd_uninstall,
    }[args.cmd]
    return fn(args, cfg)


if __name__ == "__main__":
    sys.exit(main())
