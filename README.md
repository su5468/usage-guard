# claude-usage-guard

Claude Code가 자기 요금제 사용량(5시간·7일 한도)을 보고 알아서 작업 규모를 조절하게 해 주는 도구입니다.
Windows, Python 표준 라이브러리만 사용합니다 (추가 설치 없음).

```
평소 (기본)
  훅 ──몇 분마다──▶ Claude 실행 파일에 사용량만 조회 (get_usage, 사용량 소모 없음) ──▶ usage.json

조회가 계속 실패하면 (자동 전환)
  Claude Code ──▶ 로컬 프록시 127.0.0.1:8787 ──▶ api.anthropic.com
                     └─ 응답 헤더의 사용량만 기록 ──▶ usage.json

usage.json ──▶ 훅 4개 (시작 알림 / 연결 점검 / 단계 상승 알림 / 중단 시 차단)
           └─▶ usage-guard 스킬 (Claude가 직접 확인하고 계획에 반영)
```

- **조회**: Claude 실행 파일에 사용량만 묻습니다. 메시지를 보내지 않고, 로그인 토큰은 이 도구가 읽지 않습니다.
- **프록시**: 조회가 안 될 때의 대비책입니다. 요청과 응답을 그대로 넘기고 사용량 헤더만 기록합니다. 로그인 토큰과 대화 내용은 기록하지 않습니다.
- **훅**: VS Code 확장에서도 동작합니다.
  - 세션 시작: 현재 사용량을 Claude에게 알려 줍니다.
  - 메시지 전송 직전: 프록시를 쓰는 중인데 꺼져 있으면 다시 켜거나 원래 주소로 되돌립니다.
  - 도구 사용 후: 단계가 올라갈 때만 한 번 지시를 끼워 넣습니다.
  - 도구 사용 전: 중단 단계면 도구 실행을 막습니다.
- **스킬**: Claude가 긴 작업을 계획하거나 하위 에이전트를 띄우기 전에 직접 사용량을 확인하고, 단계별 대응 기준을 따릅니다.

## 사용량을 얻는 방법 (source)

| 값 | 동작 | Remote Control |
|---|---|---|
| `auto` (기본) | 조회. 3번 연속 실패하면 프록시로 전환하고, 30분마다 다시 조회해 성공하면 복귀 | 프록시로 전환된 동안만 불가 |
| `get_usage` | 조회만. 프록시는 절대 쓰지 않음 | 가능 |
| `proxy` | 항상 프록시. 응답마다 갱신되어 가장 정확 | 불가 |

바꾸려면 `ug install --source get_usage`처럼 다시 설치합니다. 전환이나 복귀가 일어나면 Claude가 알려 줍니다.

## 필요한 것

- Windows 10/11
- [uv](https://docs.astral.sh/uv/) (권장). Python은 uv가 알아서 준비하므로 따로 설치하지 않아도 됩니다.
  - uv 없이 쓰려면 Python 3.8 이상을 설치하고, 아래 `uv run --no-project`를 `python`으로 바꿔 실행하세요.
    `python --version`에 버전 번호가 나오지 않으면 실제로는 설치되지 않은 상태입니다 (Microsoft Store 연결용 빈 명령).
- Claude Pro/Max 구독으로 로그인한 Claude Code (API 키 로그인에서는 사용량 헤더가 오지 않습니다)

## 설치

압축을 푼 폴더에서 PowerShell을 엽니다.

```powershell
uv run --no-project install.py
uv run --no-project "$env:USERPROFILE\.claude\usage-guard\ug.py" doctor
```

`사용량 조회: 성공`과 `이상 없음`이 나오면 끝입니다. 새로 여는 Claude Code 세션부터 적용됩니다.

- 항상 프록시를 쓰려면: `uv run --no-project install.py --source proxy`
  (로그인 시 자동 시작이 등록됩니다. 연결은 나중에 하려면 `--no-env`를 붙이고 `ug env on`으로 켭니다.)
- 특정 프로젝트에서만 쓰려면: `uv run --no-project install.py --project C:\path\to\repo`
  (그 프로젝트의 `.claude\settings.local.json`과 `.claude\skills`에만 설치)

### uv와 Python 경로

훅은 도구를 쓸 때마다 실행되므로, 매번 `uv run`을 거치지 않고 uv가 관리하는 Python을 직접 부릅니다 (약 0.05초 절약).
가상환경 안에서 설치해도 가상환경이 아닌 원래 Python 경로를 적습니다.
그 Python을 `uv python uninstall`로 지웠다면 `uv run --no-project install.py`를 다시 실행하세요. `ug doctor`가 알려 줍니다.

## 사용하기

설치한 뒤에는 따로 할 일이 없습니다. 이미 열려 있던 Claude Code 세션(VS Code 포함)은 다시 여세요.

**자동으로 되는 것 (훅)**: 세션을 열면 Claude가 현재 사용량을 받고, 단계가 올라가면 지시를 받습니다. 중단 단계에서는 도구 실행이 막힙니다.

**직접 확인하기 (스킬)**: Claude Code 채팅창에 이렇게 입력합니다.

```
/usage-guard
/usage-guard 이 리팩터링을 지금 시작해도 될까?
```

"남은 사용량 알려줘"처럼 물어봐도 됩니다. 긴 작업을 계획할 때는 Claude가 스스로 스킬을 쓰기도 하지만, 매번 그런다는 보장은 없습니다.

**작업이 막혔을 때**: 초기화 시각까지 기다리거나, 차단 안내문에 나온 `pause 30` 명령을 PowerShell에 붙여 넣으면 30분간 풀립니다.
막혀 있는 동안에는 스킬의 확인 명령도 막히므로 터미널에서 `ug status`로 확인하세요 (`ug`는 [명령 모음](#명령-모음) 참고).

### 업데이트와 제거

새 버전을 받은 폴더에서 설치 명령을 다시 실행하면 업데이트됩니다. 설정은 유지됩니다.

```powershell
uv run --no-project install.py
```

제거하면 훅과 스킬이 지워지고 원래 설정으로 돌아갑니다. 기록까지 지우려면 끝에 `--purge`를 붙입니다.

```powershell
uv run --no-project "$env:USERPROFILE\.claude\usage-guard\ug.py" uninstall
```

## 단계와 동작

기본 기준 (사용률 %):

| 단계 | 5시간 창 | 7일 창 | Claude가 하는 일 |
|---|---|---|---|
| ok | 60 미만 | 70 미만 | 평소대로 |
| warn | 60 | 70 | 하위 에이전트 수 줄이기, 큰 작업 전 사용자 확인 |
| wrapup | 80 | 90 | 새 작업 시작 안 함, 정리·메모(HANDOFF.md)·보고 후 멈춤 |
| stop | 95 | 98 | 도구 실행 차단, 보고 후 멈춤 |

초기화 시각이 지나면 해당 창은 0%로 봅니다. 서버가 이미 막았다고 응답하면(`rejected` 등) 초기화될 때까지 stop으로 봅니다.

## 명령 모음

자주 쓴다면 PowerShell 프로필(`notepad $PROFILE`)에 줄여 쓰는 함수를 추가해 두세요:

```powershell
function ug { uv run --no-project "$env:USERPROFILE\.claude\usage-guard\ug.py" @args }
```

| 명령 | 하는 일 |
|---|---|
| `ug status` | 현재 사용량 (Claude용은 `ug status --json`) |
| `ug doctor` | 설치 상태 점검 |
| `ug refresh` | 사용량을 지금 조회 |
| `ug start` / `ug stop` | 프록시 켜기/끄기 (끌 때 연결 주소도 원래대로 되돌림) |
| `ug run` | 프록시를 이 창에서 실행 (문제 확인용, Ctrl+C로 종료) |
| `ug env on` / `ug env off` | Claude Code가 프록시를 거칠지 켜기/끄기 |
| `ug pause 30` / `ug resume` | 30분간 stop 단계 차단 해제 / 해제 끝내기 |
| `ug uninstall` | 제거하고 원래 설정으로 되돌림 (`--purge`면 기록까지 삭제) |

## 설정 바꾸기

`%USERPROFILE%\.claude\usage-guard\config.json`을 고칩니다.

```json
{
  "source": "auto",
  "poll": {"interval_seconds": 300, "busy_interval_seconds": 120, "max_failures": 3, "retry_seconds": 1800},
  "claude_path": null,
  "port": 8787,
  "thresholds": {
    "five_hour": {"warn": 60, "wrapup": 80, "stop": 95},
    "seven_day": {"warn": 70, "wrapup": 90, "stop": 98}
  },
  "hard_stop": true,
  "stop_allow_tools": []
}
```

- `poll`: 조회 간격(주의 단계부터는 `busy_interval_seconds`), 프록시로 전환할 연속 실패 횟수, 전환 후 재시도 간격.
- `claude_path`: Claude 실행 파일을 자동으로 찾지 못할 때만 적습니다.
- `hard_stop`: `false`면 stop 단계에서도 막지 않고 알림만 보냅니다.
- `stop_allow_tools`: stop 단계에서도 허용할 도구 이름 (예: `["TodoWrite"]`).
- 기준을 바꾼 뒤 `ug install --no-start`를 다시 실행하면 스킬에 적힌 숫자도 갱신됩니다. 설정은 유지되고 중복 등록되지 않습니다.
- 포트를 바꾸려면 `uv run --no-project install.py --port 8899`처럼 다시 설치하세요. 프록시를 쓰는 중이었다면 이미 열려 있던 Claude Code 세션은 다시 여세요.
- `upstream` 등 프록시 설정을 바꾼 뒤 `ug start`를 실행하면 새 설정으로 다시 시작합니다.
- 파일에 오타가 있으면 기본값으로 동작하고 `ug status`, `ug doctor`, 세션 시작 알림이 알려 줍니다. 고치기 전에는 `install`, `env`, `uninstall`이 실행되지 않습니다.

## 문제 해결

**Claude Code가 "연결할 수 없음" 오류를 냅니다.**
프록시를 쓰는 중에 꺼진 상태입니다. 다음 메시지를 보내면 훅이 다시 켜거나 원래 주소로 되돌립니다. 그래도 안 되면 `ug env off`를 실행하고, 이미 오류로 재시도 중인 메시지는 취소한 뒤 다시 보내세요.

**사용량이 계속 "데이터 없음"입니다.**
`ug doctor`를 실행해 보세요.
- `사용량 조회 실패`에 이유가 함께 나옵니다. 실행 파일을 못 찾으면 `claude_path`를 적으세요.
- `source`가 `proxy`인데 `ANTHROPIC_BASE_URL가 프록시가 아닙니다`라고 나오면 `ug env on`을 실행하세요.
- 프록시를 쓰는데 기록이 없다면 API 키 로그인이거나 헤더 형식이 바뀐 것일 수 있습니다.
  `usage.json`의 `raw`에 들어온 헤더 원본이 남으니 확인해 보세요.

**포트 8787을 다른 프로그램이 쓰고 있습니다.**
`uv run --no-project install.py --port 8899`로 다시 설치하세요.

**회사망 프록시를 씁니다.**
`HTTPS_PROXY` 환경 변수가 있으면 그 경유로 연결합니다.

**기록 파일**: `%USERPROFILE%\.claude\usage-guard\proxy.log`, `hooks.log`

## 파일 위치

| 위치 | 내용 |
|---|---|
| `%USERPROFILE%\.claude\usage-guard\ug.py` | 실행 런처 |
| `...\usage-guard\lib\` | 프로그램 |
| `...\usage-guard\usage.json` | 최신 사용량 |
| `...\usage-guard\config.json` | 설정 |
| `...\usage-guard\source.json` | 조회·전환 상태 |
| `...\usage-guard\backups\` | 바꾸기 전 settings.json 백업 |
| `%USERPROFILE%\.claude\skills\usage-guard\SKILL.md` | 스킬 |
| `%USERPROFILE%\.claude\settings.json` | 훅 4개 추가됨 (프록시를 쓸 때는 `env.ANTHROPIC_BASE_URL`도) |
| 시작프로그램 폴더의 `claude-usage-guard.cmd` | 로그인 시 프록시 자동 시작 (`source`가 `proxy`일 때만) |

## 보안과 한계

- 프록시는 `127.0.0.1`에서만 열리고, 다른 기기의 접속은 거부합니다.
- 웹페이지가 프록시의 상태 확인·종료 주소를 부르지 못하게 막습니다.
- 로그에는 메서드, 경로, 상태 코드, 걸린 시간만 남습니다. 요청 헤더(로그인 토큰), 쿼리 문자열, 본문은 남기지 않습니다.
- 조회 기능(`get_usage`)과 사용량 헤더(`anthropic-ratelimit-unified-*`)는 공식 문서에 없어 예고 없이 바뀔 수 있습니다.
- 조회 방식의 값은 최대 5분(주의 단계부터 2분)쯤 늦을 수 있습니다.
- 프록시를 쓰는 동안에는 Claude Code의 Remote Control을 쓸 수 없습니다. 쓰려면 `ug env off` 후 세션을 다시 여세요.
- Claude Code 클라우드 세션에는 적용되지 않습니다 (내 컴퓨터에서 실행하는 세션 전용).
- 프록시가 응답 도중에 꺼지면 그때 처리 중이던 메시지는 실패할 수 있습니다. 다음 메시지부터 복구됩니다.

## 테스트

```powershell
uv run --no-project python -m unittest discover -s tests -v
```

가짜 API 서버와 가짜 Claude로 조회, 프록시 전환·복귀, 스트리밍 전달, 토큰 미기록, 훅 판단, 설치·제거 복원을 확인합니다.
