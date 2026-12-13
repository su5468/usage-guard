# claude-usage-guard

Claude Code가 자기 요금제 사용량(5시간·7일 한도)을 보고 알아서 작업 규모를 조절하게 해 주는 도구입니다.
Windows, Python 표준 라이브러리만 사용합니다 (추가 설치 없음).

```
Claude Code ──(http)──▶ 로컬 프록시 127.0.0.1:8787 ──(https)──▶ api.anthropic.com
  (터미널, VS Code 확장)        │
                               └─ 응답 헤더의 사용량만 usage.json에 기록
                                        │
          훅 3개 ◀──────────────────────┘  (세션 시작 알림 / 단계 상승 알림 / 중단 시 차단)
          usage-guard 스킬                 (Claude가 직접 확인하고 계획에 반영)
```

- **프록시**: 요청과 응답을 그대로 넘기고, 응답 헤더에서 사용량만 뽑아 기록합니다. 로그인 토큰과 대화 내용은 기록하지 않습니다.
- **훅**: VS Code 확장에서도 동작합니다.
  - 세션 시작: 현재 사용량을 Claude에게 알려 줍니다.
  - 도구 사용 후: 단계가 올라갈 때만 한 번 지시를 끼워 넣습니다.
  - 도구 사용 전: 중단 단계면 도구 실행을 막습니다.
- **스킬**: Claude가 긴 작업을 계획하거나 하위 에이전트를 띄우기 전에 직접 사용량을 확인하고, 단계별 대응 기준을 따릅니다.

## 필요한 것

- Windows 10/11, Python 3.8 이상 (`python --version`으로 확인)
- Claude Pro/Max 구독으로 로그인한 Claude Code (API 키 로그인에서는 사용량 헤더가 오지 않습니다)

## 설치 (권장 순서)

압축을 푼 폴더에서 PowerShell을 엽니다.

**1. 설치하되, Claude Code 연결은 아직 하지 않기**

```powershell
python install.py --no-env
```

프로그램, 훅, 스킬, 자동 시작이 설치되고 프록시가 켜집니다. 이 단계에서는 기존 Claude Code가 그대로 동작합니다.

**2. 한 번만 시험해 보기**

```powershell
$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:8787"
claude -p "hi"
python "$env:USERPROFILE\.claude\usage-guard\ug.py" status
```

`5시간: 3.2% 사용 ...`처럼 사용량이 나오면 성공입니다. 이 창을 닫으면 시험용 설정도 사라집니다.

**3. 모든 세션에 적용하기**

```powershell
python "$env:USERPROFILE\.claude\usage-guard\ug.py" env on
python "$env:USERPROFILE\.claude\usage-guard\ug.py" doctor
```

이제 새로 여는 모든 Claude Code 세션(터미널, VS Code 확장)이 프록시를 거칩니다.
VS Code는 창을 다시 열어야 적용됩니다.

> 한 번에 전부 하려면 `python install.py` 하나로 1~3단계가 끝납니다.
> 특정 프로젝트에서만 쓰려면 `python install.py --project C:\path\to\repo`
> (그 프로젝트의 `.claude\settings.local.json`과 `.claude\skills`에만 설치).

## 단계와 동작

기본 기준 (사용률 %):

| 단계 | 5시간 창 | 7일 창 | Claude가 하는 일 |
|---|---|---|---|
| ok | 60 미만 | 70 미만 | 평소대로 |
| warn | 60 | 70 | 하위 에이전트 수 줄이기, 큰 작업 전 사용자 확인 |
| wrapup | 80 | 90 | 새 작업 시작 안 함, 정리·메모(HANDOFF.md)·보고 후 멈춤 |
| stop | 95 | 98 | 도구 실행 차단, 보고 후 멈춤 |

초기화 시각이 지나면 해당 창은 0%로 봅니다. 서버가 이미 막았다고 응답하면(`rejected` 등) 바로 stop으로 봅니다.

## 명령 모음

자주 쓴다면 PowerShell 프로필(`notepad $PROFILE`)에 줄여 쓰는 함수를 추가해 두세요:

```powershell
function ug { python "$env:USERPROFILE\.claude\usage-guard\ug.py" @args }
```

| 명령 | 하는 일 |
|---|---|
| `ug status` | 현재 사용량 (Claude용은 `ug status --json`) |
| `ug doctor` | 설치 상태 점검 |
| `ug start` / `ug stop` | 프록시 켜기/끄기 |
| `ug run` | 프록시를 이 창에서 실행 (문제 확인용, Ctrl+C로 종료) |
| `ug env on` / `ug env off` | Claude Code가 프록시를 거칠지 켜기/끄기 |
| `ug pause 30` / `ug resume` | 30분간 stop 단계 차단 해제 / 해제 끝내기 |
| `ug uninstall` | 제거하고 원래 설정으로 되돌림 (`--purge`면 기록까지 삭제) |

## 설정 바꾸기

`%USERPROFILE%\.claude\usage-guard\config.json`을 고칩니다.

```json
{
  "port": 8787,
  "thresholds": {
    "five_hour": {"warn": 60, "wrapup": 80, "stop": 95},
    "seven_day": {"warn": 70, "wrapup": 90, "stop": 98}
  },
  "hard_stop": true,
  "stop_allow_tools": []
}
```

- `hard_stop`: `false`면 stop 단계에서도 막지 않고 알림만 보냅니다.
- `stop_allow_tools`: stop 단계에서도 허용할 도구 이름 (예: `["TodoWrite"]`).
- 기준을 바꾼 뒤 `ug install --no-start`를 다시 실행하면 스킬에 적힌 숫자도 갱신됩니다. 설정은 유지되고 중복 등록되지 않습니다. 아직 `env on` 전이라면 `--no-env`도 붙이세요.
- 포트를 바꾸려면 `python install.py --port 8899`처럼 다시 설치하세요 (설정 파일과 자동 시작이 함께 바뀝니다).

## 문제 해결

**Claude Code가 "연결할 수 없음" 오류를 냅니다.**
프록시가 꺼진 상태입니다. `ug start`로 켜세요. 급하면 `ug env off`로 프록시를 거치지 않게 되돌리면 바로 원래대로 동작합니다.

**사용량이 계속 "데이터 없음"입니다.**
`ug doctor`를 실행해 보세요.
- `ANTHROPIC_BASE_URL가 프록시가 아닙니다`라고 나오면 `ug env on` 후 새 세션을 여세요.
- 연결은 되는데 기록이 없다면 API 키 로그인이거나 헤더 형식이 바뀐 것일 수 있습니다.
  `usage.json`의 `raw`에 들어온 헤더 원본이 남으니 확인해 보세요.

**포트 8787을 다른 프로그램이 쓰고 있습니다.**
`python install.py --port 8899`로 다시 설치하세요.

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
| `...\usage-guard\backups\` | 바꾸기 전 settings.json 백업 |
| `%USERPROFILE%\.claude\skills\usage-guard\SKILL.md` | 스킬 |
| `%USERPROFILE%\.claude\settings.json` | 훅 3개와 `env.ANTHROPIC_BASE_URL` 추가됨 |
| 시작프로그램 폴더의 `claude-usage-guard.cmd` | 로그인 시 프록시 자동 시작 |

## 보안과 한계

- 프록시는 `127.0.0.1`에서만 열리고, 다른 기기의 접속은 거부합니다.
- 로그에는 메서드, 경로, 상태 코드, 걸린 시간만 남습니다. 요청 헤더(로그인 토큰), 쿼리 문자열, 본문은 남기지 않습니다.
- 사용량 헤더(`anthropic-ratelimit-unified-*`)는 공식 문서에 없는 내부 사항이라 예고 없이 바뀔 수 있습니다.
- 값은 API 응답이 올 때만 갱신됩니다. 오래 쉬었다면 첫 응답 전까지는 예전 값입니다.
- Claude Code 클라우드 세션에는 적용되지 않습니다 (내 컴퓨터에서 실행하는 세션 전용).
- 프록시가 꺼져 있으면 `env on` 상태의 Claude Code는 API에 연결하지 못합니다. 자동 시작을 켜 두는 것을 권합니다.

## 테스트

```powershell
python -m unittest discover -s tests -v
```

가짜 API 서버로 스트리밍 전달, 사용량 기록, 토큰 미기록, 훅 판단, 설치·제거 복원을 확인합니다.
