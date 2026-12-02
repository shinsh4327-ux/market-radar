# 클라우드 상시 실행 (GitHub Actions)

맥은 잠들면 멈춘다. 뚜껑을 닫아 둔 시간(미국 장 마감 후 Form 4가 몰리는 16~22시 ET, 한국 장 시간)에도
알림을 받으려면 같은 코드를 GitHub Actions에서 30분마다 돌린다. 워크플로 파일은 `.github/workflows/radar.yml`.

> 2026-12-02 실제 러너에서 확인: 수집기 10종이 데이터센터 IP에서도 모두 성공했고(첫 실행 3분 20초, 이후 실행은 수십 초~2분),
> 상태 캐시 복원과 텔레그램 발송이 동작했다. 저장소는 비공개(`shinsh4327-ux/market-radar`)이고 30분마다 돈다.
> 수동 실행 시 `test_notify`를 켜면 시험 메시지를 보낸다.

## 준비 (본인이 해야 하는 일)

1. GitHub에 **비공개(private)** 저장소를 만들고 이 폴더를 올린다. `data/`, `config/settings.local.json`은 `.gitignore`로 빠진다.
2. 저장소 Settings → Secrets and variables → Actions 에 아래 시크릿을 넣는다.

| 시크릿 | 값 |
|---|---|
| `RADAR_SETTINGS_JSON` | 개인 설정 JSON 한 줄. 예: `{"email":{"username":"보내는주소@gmail.com","to":["받는주소"]},"sec":{"user_agent":"market-radar 연락처이메일"}}` |
| `RADAR_SMTP_PASSWORD` | Gmail 앱 비밀번호 |
| `RADAR_TELEGRAM_BOT_TOKEN`, `RADAR_TELEGRAM_CHAT_ID` | 텔레그램 봇 토큰과 chat id (`python3 -m radar setup-telegram` 뒤 키체인에 저장된 값) |
| `RADAR_KAKAO_REST_KEY`, `RADAR_KAKAO_CLIENT_SECRET` | (선택) 카카오 REST API 키·클라이언트 시크릿 |
| `RADAR_KAKAO_TOKENS_JSON` | (선택) 맥에서 로그인해 생긴 `data/kakao_tokens.json` 내용. 첫 실행 때만 쓰이고 이후엔 캐시에 저장된 토큰이 스스로 갱신된다 |
| `RADAR_DART_API_KEY` | (선택) OpenDART 키 |

3. Actions 탭에서 워크플로를 한 번 수동 실행(Run workflow)해 로그를 확인한다. 첫 실행은 기준선만 저장하고 알림을 보내지 않는다.

## 중복 발송 막기

맥과 클라우드는 서로 다른 DB를 쓰므로 둘 다 발송하면 같은 알림이 두 번 온다. 클라우드를 켜면 맥은 둘 중 하나로:

- `python3 -m radar uninstall` 로 자동 실행을 끄거나,
- `config/settings.local.json` 에 `{"run": {"send": false}}` 를 넣어 수집·분석만 하게 한다(`top`, `explain` 등 조회용).

## 비용·한계

- 상태(SQLite, 카카오 토큰)는 Actions 캐시에 저장한다. 캐시는 7일간 접근이 없으면 지워지는데, 그 경우 첫 실행처럼 기준선부터 다시 쌓는다(알림 폭주 없음).
- 예약 실행은 GitHub 사정에 따라 몇 분 늦거나 건너뛸 수 있다.
- 비공개 저장소의 무료 사용량에는 한도가 있다. 실측으로 전체 수집 한 번에 2~3분이 걸리고 과금은 분 단위 올림이라,
  기본값을 30분 간격(하루 48회, 약 100~150분)으로 잡았다. 한 달이면 3,000~4,500분이므로 계정의 무료 한도
  (GitHub Settings → Billing 에서 확인)를 넘을 수 있다. 넘으면 그 달은 예약 실행이 멈춘다(결제 수단이 없으면 과금되지 않음).
  줄이려면 `cron`을 장 시간대만 돌게 바꾸거나 1시간 간격으로 늘린다. 저장소를 공개로 바꾸면 사용량 제한은 없지만 설정과 코드가 공개된다.
- 시크릿은 `python3 -m radar cloud-secrets` 로 하나씩 클립보드에 복사해 붙여넣으면 된다(값이 화면에 찍히지 않는다).
- LLM 해설(`llm.engine = claude_cli`)은 맥에서만 된다(데스크톱 앱에 든 CLI와 구독 로그인을 쓰기 때문).
