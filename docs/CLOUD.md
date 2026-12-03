# 클라우드 상시 실행 (GitHub Actions)

맥은 잠들면 멈춘다. 뚜껑을 닫아 둔 시간(미국 장 마감 후 Form 4가 몰리는 16~22시 ET, 한국 장 시간)에도
알림을 받으려면 같은 코드를 GitHub Actions에서 약 30분마다 돌린다. 워크플로 파일은 `.github/workflows/radar.yml`.

## 어떻게 30분마다 도는가 (연쇄 실행)

GitHub의 예약(`schedule`) 이벤트에 맡기지 않는다. 2026-12-02~03에 이 저장소에서 예약이 하루 넘게 한 번도
발생하지 않았기 때문이다(계정 이메일 인증·워크플로 활성 상태·기본 브랜치는 모두 정상이었고 원인은 확인하지 못했다).

대신 실행이 시작될 때마다 **다음 실행을 스스로 걸어 둔다.**

1. 실행의 첫 단계가 `chain=true`로 같은 워크플로를 다시 시작한다(저장소 기본 토큰 사용, 별도 토큰 불필요).
2. 그렇게 걸린 실행은 `pacer` 환경의 **대기 타이머(29분)** 를 기다린 뒤 돈다. 기다리는 동안 러너를 쓰지 않는다.
3. 돌기 시작하면 다시 1번을 한다.

안전장치:

- 대기 타이머가 적용되지 않은 채 시작된 연쇄 실행(환경이 지워졌거나 타이머가 0)은 다음 실행을 걸지 않는다 — 쉬지 않고 도는 일을 막는다.
- 나보다 나중에 만들어진 미완료 실행이 있으면 그 실행에 넘긴다 — 수동 실행을 섞어도 연쇄가 둘로 늘어나지 않는다.
- 연쇄가 끊기면(다음 실행을 거는 호출이 실패한 경우 등) 셋 중 하나가 되살린다: 보조 예약(매시 43분, 발생한다면),
  맥의 감시(`radar/cloudwatch.py` — 맥이 깨어 있을 때 30분에 한 번 확인해 75분 넘게 실행이 없으면 수동 실행을 건다),
  또는 Actions 탭에서 수동 실행(Run workflow) 한 번.

맥의 감시를 켜려면 `config/settings.local.json`에 `{"cloud": {"repo": "소유자/저장소"}}`를 넣고, GitHub CLI(`gh`)가
로그인되어 있어야 한다(`tools/gh` 또는 PATH). `python3 -m radar status`에 마지막 확인·재시작 시각이 나온다.

## 저장소는 공개여야 한다

`pacer` 환경의 대기 타이머는 **공개 저장소**(또는 유료 요금제의 비공개 저장소)에서만 쓸 수 있고, 공개 저장소는
표준 러너 사용 시간이 무료다. 공개되는 것과 아닌 것:

- 공개: 이 저장소의 코드·설정 파일(`config/*.json` — 관심 종목 목록 포함)·문서, 그리고 **Actions 실행 로그**
  (수집 건수와 `status` 출력. 알림 내용·수신처·키는 찍히지 않는다).
- 비공개: 시크릿(텔레그램 토큰·chat id·OpenDART 키·`RADAR_SETTINGS_JSON` 안의 연락처), `config/settings.local.json`,
  `data/`(둘 다 `.gitignore`).
- 상태 캐시(SQLite: 수집한 기사·점수·알림 이력)는 저장소 밖에서 내려받을 수 없다. 다만 외부인이 낸 풀 리퀘스트의
  워크플로를 **승인하면** 그 워크플로가 캐시를 읽을 수 있으므로, 모르는 사람의 풀 리퀘스트 워크플로는 승인하지 않는다
  (Settings → Actions → General 에서 "모든 외부 기여자에게 승인 요구"로 설정해 둔다).
- **카카오를 클라우드에서 쓰지 말 것.** 카카오 토큰은 `data/`에 저장되어 캐시에 들어간다.

비공개로 되돌리면 대기 타이머가 사라져 연쇄가 멈춘다(위 안전장치). 그 경우 외부 서비스가 주기적으로
`workflow_dispatch` API를 부르게 하거나(저장소 한정 토큰 필요), 예약 이벤트에 의존해야 한다.

## 준비

1. GitHub에 저장소를 만들고 이 폴더를 올린 뒤 공개로 둔다.
2. Settings → Environments 에 `pacer` 환경을 만들고 Wait timer 를 29분으로 둔다.
   (`gh api -X PUT repos/소유자/저장소/environments/pacer -F wait_timer=29`)
3. Settings → Secrets and variables → Actions 에 시크릿을 넣는다.

| 시크릿 | 값 |
|---|---|
| `RADAR_SETTINGS_JSON` | 개인 설정 JSON 한 줄. 예: `{"email":{"enabled":false},"sec":{"user_agent":"market-radar 연락처이메일"}}` |
| `RADAR_TELEGRAM_BOT_TOKEN`, `RADAR_TELEGRAM_CHAT_ID` | 텔레그램 봇 토큰과 chat id (`python3 -m radar setup-telegram` 뒤 키체인에 저장된 값) |
| `RADAR_DART_API_KEY` | (선택) OpenDART 키 |
| `RADAR_SMTP_PASSWORD` | (선택) Gmail 앱 비밀번호 — 이메일을 쓸 때만 |

   시크릿은 `python3 -m radar cloud-secrets` 로 하나씩 클립보드에 복사해 붙여넣으면 된다(값이 화면에 찍히지 않는다).
4. Actions 탭에서 워크플로를 한 번 수동 실행한다. 그 실행이 연쇄를 시작한다. 첫 실행은 기준선만 저장하고 알림을 보내지 않는다.

수동 실행 옵션: `test_notify`(시험 메시지 발송), `mark_digest_sent`(요약을 보내지 않고 지금까지를 보낸 것으로 표시 —
맥이 방금 요약을 보낸 뒤 발송 주체를 클라우드로 옮길 때 중복을 막는다).

## 중복 발송 막기

맥과 클라우드는 서로 다른 DB를 쓰므로 둘 다 발송하면 같은 알림이 두 번 온다. 발송은 한쪽만 한다.

- 클라우드가 발송(권장): 맥의 `config/settings.local.json`에 `{"run": {"send": false}}`. 맥은 수집·분석과 조회(`top`, `explain`),
  클라우드 감시만 한다.
- 맥이 발송: `RADAR_SETTINGS_JSON` 시크릿에 `"run":{"send":false}` 를 넣는다.

## 한계

- 상태(SQLite)는 Actions 캐시에 저장한다. 캐시는 7일간 접근이 없으면 지워지는데, 그 경우 첫 실행처럼 기준선부터 다시 쌓는다(알림 폭주 없음).
- 대기 타이머를 쓰는 실행마다 저장소의 Deployments 목록에 `pacer` 기록이 한 줄씩 쌓인다(동작과 무관).
- 실행 간격은 타이머 29분 + 러너 배정 시간이라 정확히 30분은 아니다. GitHub 장애 중에는 늦어지거나 끊길 수 있다.
- LLM 해설(`llm.engine = claude_cli`)은 맥에서만 된다(데스크톱 앱에 든 CLI와 구독 로그인을 쓰기 때문).
