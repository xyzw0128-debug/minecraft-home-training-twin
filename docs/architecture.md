# 운동으로 길을 여는 마인크래프트 어드벤처 — 상세 아키텍처 설계서

> 자세 추정 기반 홈트레이닝 디지털 트윈 시스템 (자율지능 IoT 시스템 프로젝트, 202478128 장성원)
>
> - 문서 버전: 1.0.0 (2026-12-16)
> - 통합 설정 파일: [`config/settings.json`](../config/settings.json) — 이 문서의 모든 수치·좌표·블록·임계값은 settings.json 키와 1:1로 대응한다. 둘이 다르면 **settings.json이 우선**이다.
> - 참고 범위: 프로젝트 계획서(`장성원+202478128+자율지능+IoT+시스템+프로젝트+계획서.hwp`), 강의 정리(`MD정리/README.md` 및 Ch.02/03/05 각 페이지 md), `C:\Projects\school\minecraft server\server.properties`, `RaspberryJuice\config.yml`. **과거 작업물(FitQuest_Minecraft_Twin, AirDraw_Minecraft_Twin, world_magic_arena 등)은 읽지도, 복사하지도, 참고하지도 않았다.**

---

## 목차

1. [개요와 계획서 반영표](#1-개요와-계획서-반영표)
2. [시스템 아키텍처](#2-시스템-아키텍처)
3. [프로젝트 구조와 모듈 책임](#3-프로젝트-구조와-모듈-책임)
4. [실행 환경·배포](#4-실행-환경배포)
5. [oneM2M 리소스와 통신 프로토콜](#5-onem2m-리소스와-통신-프로토콜)
6. [자세 추정과 운동 판정 알고리즘](#6-자세-추정과-운동-판정-알고리즘)
7. [게임 엔진 (스테이지·진행·보상)](#7-게임-엔진-스테이지진행보상)
8. [난이도와 시작 광장 제어판](#8-난이도와-시작-광장-제어판)
9. [마인크래프트 월드·코스 설계](#9-마인크래프트-월드코스-설계)
10. [이동 연출 (Motion Controller)](#10-이동-연출-motion-controller)
11. [HUD와 Spigot 26.3 SNBT 문법](#11-hud와-spigot-263-snbt-문법)
12. [RCON 클라이언트와 RaspberryJuice](#12-rcon-클라이언트와-raspberryjuice)
13. [모듈 인터페이스 명세](#13-모듈-인터페이스-명세)
14. [테스트 계획](#14-테스트-계획)
15. [실행 절차 (Runbook)](#15-실행-절차-runbook)
16. [오류 처리·보안·한계](#16-오류-처리보안한계)
17. [부록: 명령 예시 모음](#17-부록-명령-예시-모음)

---

## 1. 개요와 계획서 반영표

혼자 홈트레이닝을 하는 사용자를 Raspberry Pi 5 웹캠으로 측면 촬영하고, MediaPipe Pose Landmarker(lite)로 33개 관절을 추정해 **스쿼트·플랭크·푸시업**의 횟수/유지 시간/자세 적합성을 판정한다. 판정 결과는 &Cube(TAS) → Mobius(oneM2M) → MQTT 알림으로 PC의 디지털 트윈에 전달되고, 트윈은 Spigot 마인크래프트 서버에 **RCON**으로 코스를 건설·이동·보상·HUD 연출한다. 트윈이 판단한 진행/보상 상태는 다시 Mobius `/exercise_status`에 기록되어 Pi 디바이스가 현재 스테이지에 맞는 운동으로 자동 전환한다(폐루프).

| 계획서 항목 | 설계 반영 위치 |
|---|---|
| MediaPipe Pose Landmarker(lite), 관절 33개, 무릎·팔꿈치·어깨-엉덩이-발목 각도 | §6 (Tasks API, 측면 자동 선택, EMA) |
| `/exercise`: 운동 종류, 누적 횟수/유지 시간, 인정 여부·점수, 1회 시간, 시각 | §5.4 컨테이너 1 스키마 |
| `/exercise_status`: 보상(석탄·철·다이아), 코스 단계 | §5.5 컨테이너 2 스키마 |
| ① 스쿼트 무릎 ≤100°, 푸시업·플랭크 일직선 ≥160° 아니면 불인정 + 교정 메시지 | §6.5~6.7, §11 (tellraw/actionbar) |
| ② 인정 동작마다 코스 진행·자원 지급 | §7, §9.6~9.9 |
| 절벽(스쿼트 1회=계단 1구간), 계곡(플랭크 중 다리 연장), 돌벽(푸시업 1회=벽 파괴) | §9.6, §9.7, §9.8 |
| 보상: 스쿼트→석탄, 푸시업→철, 플랭크 12초→다이아, 보물 창고 누적 표시 | §7.3, §9.9 |
| 재사용: conf.js, `send_cin()` TAS 전송부, 구독 생성·MQTT 수신 구조 | §5.2, §5.3, §5.6 |
| RCON `/give` 보상 + 보물 창고 누적 | §7.3, §12 |

---

## 2. 시스템 아키텍처

### 2.1 전체 구성도

```mermaid
flowchart LR
    subgraph PI["Raspberry Pi 5 (192.168.75.9, user lael)"]
        CAM["USB 웹캠 (측면 촬영)"] --> PA["pose_analyzer.py · PoseLandmarker lite + 판정 FSM"]
        PA --> ED["exercise_device.py · 메인 루프 / 키보드 / 오버레이"]
        SS["stage_sync.py · exercise_status/la 폴링"] -->|"expected_exercise"| ED
        ED --> TC["tas_client.py · JSON + EOF"]
        TC -->|"TCP 127.0.0.1:3105"| TH["&Cube thyme.js · (nCube-Thyme-Nodejs)"]
    end

    subgraph PC["Windows PC (192.168.75.25)"]
        MB["Mobius CSE · HTTP 7579 / MQTT 1883 · CSE Mobius, ID Mobius2"]
        MQ["Mosquitto 1883"]
        MT["mobius_twin.py · 구독/알림/상태 기록"]
        GE["game_engine.py · 스테이지·보상"]
        CB["course_builder.py"]
        MC["motion_controller.py"]
        HUD["snbt_hud.py"]
        RC["rcon_client.py"]
        SP["Spigot 26.3 · RCON 25575 / RaspberryJuice 4711"]
        MB -->|"notification"| MQ -->|"/oneM2M/req/Mobius2/SSOPHIE_DEMO/json"| MT
        MT --> GE
        GE --> CB & MC & HUD
        CB & MC & HUD --> RC -->|"RCON TCP"| SP
        MT -->|"POST CIN ty=4"| MB
    end

    TH -->|"HTTP POST CIN · /Mobius/SOPHIE_DEMO/exercise"| MB
    SS -->|"HTTP GET 192.168.75.25:7579"| MB
```

### 2.2 이벤트 1건의 처리 시퀀스

```mermaid
sequenceDiagram
    participant U as 사용자
    participant D as Pi exercise_device
    participant T as &Cube (TAS 3105)
    participant M as Mobius (PC)
    participant Q as MQTT 1883
    participant W as mobius_twin
    participant G as game_engine
    participant S as Spigot (RCON)
    U->>D: 스쿼트 1회 (서기→하강→복귀)
    D->>D: FSM 판정 (valid, 2.1s, score 92)
    D->>T: {"ctname":"exercise","con":{...}}<EOF>
    T->>M: POST /Mobius/SOPHIE_DEMO/exercise (m2m:cin)
    M->>Q: publish /oneM2M/req/Mobius2/SSOPHIE_DEMO/json (m2m:sgn)
    Q->>W: on_message → parse_con(con)
    W->>Q: (옵션) /oneM2M/resp/... rsc 2000
    W->>G: handle_event(payload, ri)
    G-->>W: Effects [BuildSegment, Move, Give, Hud, Status]
    W->>S: setblock/fill/tp/give/title/bossbar ...
    W->>M: POST /Mobius/SOPHIE_DEMO/exercise_status (m2m:cin)
    D->>M: GET /exercise_status/la (1초 주기)
    M-->>D: stage=cliff, expected=squat
```

### 2.3 노드·포트 표

| 노드 | 주소 | 포트 | 용도 |
|---|---|---|---|
| Mobius HTTP | PC `127.0.0.1` / LAN `192.168.75.25` | 7579 | oneM2M REST (CIN 생성, la 조회, 구독) |
| Mobius WebSocket | PC | 7577 | 미사용 (참고) |
| Mosquitto MQTT | PC `127.0.0.1` | 1883 | Mobius 알림 수신 |
| MySQL | PC | 3306 | `mobiusdb` (Mobius 내부) |
| &Cube TAS | Pi `127.0.0.1` | 3105 | 디바이스 → &Cube 데이터 업로드 |
| &Cube AE | Pi | 9727 | thyme 기본값 |
| Spigot 게임 | PC | 25565 | 클라이언트 접속 |
| Spigot RCON | PC `127.0.0.1` | 25575 | **모든** 블록/엔티티/이동/HUD/보상 명령 |
| RaspberryJuice | PC `127.0.0.1` | 4711 | 보조(헬스체크 전용), `location: ABSOLUTE` |

> [!IMPORTANT]
> PC Windows 방화벽에서 TCP 7579(Mobius)와 1883(MQTT, 선택) 인바운드를 허용해야 Pi(&Cube, stage_sync)가 접근할 수 있다.

---

## 3. 프로젝트 구조와 모듈 책임

### 3.1 PC 프로젝트 루트

`C:\Users\xyzw0\OneDrive\문서\학교\2026-2\자율지능IoT시스템\exercise_adventure_twin\`

```text
exercise_adventure_twin/
├── device/                       # Pi 5에서 실행 (PC에서는 테스트만)
│   ├── __init__.py
│   ├── pose_analyzer.py          # PoseLandmarker 래퍼 + 각도/EMA/측면 선택 + 운동별 FSM
│   ├── tas_client.py             # &Cube TAS 소켓 클라이언트 (JSON + "<EOF>", 재연결·큐)
│   ├── stage_sync.py             # /exercise_status/la 백그라운드 폴링 → 기대 운동 동기화
│   ├── exercise_device.py        # 엔트리: 카메라 루프, 키보드, 오버레이, 이벤트 송신
│   └── requirements.txt
├── twin/                         # PC에서 실행
│   ├── __init__.py
│   ├── rcon_client.py            # Source RCON 프로토콜 구현 (외부 라이브러리 없음)
│   ├── snbt_hud.py               # 1.21.5+ 인라인 SNBT 텍스트 컴포넌트 + title/bossbar/tellraw/text_display
│   ├── motion_controller.py      # 마이크로 스텝 보간 tp, 포물선 점프, 발소리/파티클
│   ├── course_builder.py         # 지형 준비, 코스 건설, 세그먼트 생성, 보물 창고 적재
│   ├── game_engine.py            # 순수 로직: 스테이지/진행/보상 → Effect 리스트
│   └── mobius_twin.py            # 엔트리: Mobius 컨테이너·구독, MQTT 수신, 워커, 상태 기록
├── tests/
│   ├── test_pose_analyzer.py
│   ├── test_game_engine.py
│   └── test_snbt_and_rcon.py
├── tools/
│   └── mock_exercise_sender.py   # 디바이스 없이 시나리오 이벤트 송신 (TAS 또는 Mobius HTTP)
├── scripts/
│   ├── start_pc_stack.ps1        # 포트 점검 + 환경변수 + 트윈 실행
│   └── deploy_to_pi.ps1          # scp 배포 + venv + requirements + 모델 다운로드
├── config/settings.json
├── docs/architecture.md          # (본 문서)
└── README.md
```

### 3.2 Pi 5 배포 루트

`/home/lael/Project/exercise_adventure_twin/`

```text
exercise_adventure_twin/
├── .venv/                        # Python 3.11 venv
├── device/ ...                   # PC device/ 복사본
├── config/settings.json          # PC와 동일 파일
├── models/pose_landmarker_lite.task
└── logs/
```

&Cube는 강의 실습 위치(`/home/lael/Downloads/nCube-Thyme-Nodejs-2.3.3`, `paths.ncube_dir_pi`)를 그대로 사용한다(경로가 다르면 settings만 수정).

### 3.3 모듈 책임과 의존 방향

| 모듈 | 책임 | 의존 | 외부 I/O |
|---|---|---|---|
| `device/pose_analyzer.py` | 랜드마크 → 각도 → FSM → `ExerciseEvent` | numpy, (지연 import) mediapipe | 없음 (순수 로직 + 모델 추론) |
| `device/tas_client.py` | 이벤트 직렬화·전송, 재연결, 오프라인 큐 | socket, json | TCP 3105 |
| `device/stage_sync.py` | 상태 폴링, stage→exercise 매핑, 콜백 | requests, threading | HTTP GET |
| `device/exercise_device.py` | 오케스트레이션, 키보드, 화면 | 위 3개, cv2 | 카메라, 창 |
| `twin/rcon_client.py` | RCON 로그인/명령/재연결, 비ASCII 이스케이프 | socket, threading | TCP 25575 |
| `twin/snbt_hud.py` | SNBT 문자열 생성, HUD 명령 문자열 생성 | 없음 (순수) | 없음 |
| `twin/motion_controller.py` | 경로 → tp 명령 스트림 | rcon_client, snbt_hud | RCON |
| `twin/course_builder.py` | 코스 전체/세그먼트/제어판/창고 명령 생성·실행 | rcon_client, snbt_hud | RCON |
| `twin/game_engine.py` | 상태머신·보상 판단 → `Effect` | 없음 (순수, 테스트 대상) | 없음 |
| `twin/mobius_twin.py` | Mobius HTTP, MQTT, 이벤트 큐, Effect 실행기 | 위 전부, paho-mqtt, requests | HTTP, MQTT, RCON |

> [!TIP]
> `game_engine.py`와 `snbt_hud.py`, `pose_analyzer.py`의 FSM 부분은 **I/O가 없는 순수 로직**으로 유지한다. 그래야 MediaPipe·RCON·Mobius 없이 PC에서 pytest로 전부 검증할 수 있다. `pose_analyzer.py`는 mediapipe를 `PoseEstimator` 생성 시점에만 import한다.

---

## 4. 실행 환경·배포

### 4.1 소프트웨어 버전

| 구분 | PC (Windows) | Pi 5 (Raspberry Pi OS 64-bit) |
|---|---|---|
| Python | 3.11+ (트윈) | **3.11 venv** (`/home/lael/Project/exercise_adventure_twin/.venv`) |
| 주요 패키지 | `paho-mqtt>=2.0`, `requests>=2.31`, `mcpi`(보조), `pytest` | `mediapipe>=0.10.14,<0.11`, `numpy`, `requests>=2.31` (opencv는 mediapipe 의존성 `opencv-contrib-python`으로 설치) |
| 서버 | Mobius(Node.js) + MySQL + Mosquitto, Spigot 26.3 | &Cube thyme.js (Node.js) |
| 모델 | – | `models/pose_landmarker_lite.task` |

`device/requirements.txt` (설계 확정안):

```text
mediapipe>=0.10.14,<0.11
numpy>=1.24,<2
requests>=2.31
```

PC 트윈 의존성은 README에 `pip install "paho-mqtt>=2.0" "requests>=2.31" mcpi pytest`로 기재한다.

### 4.2 Spigot 서버 설정 (확인된 값)

`C:\Projects\school\minecraft server\server.properties` 기준: `enable-rcon=true`, `rcon.port=25575`, `level-name=world_exercise_adventure`, `difficulty=peaceful`, `spawn-protection=0`, `gamemode=survival`. `plugins/RaspberryJuice/config.yml`: `port: 4711`, `location: ABSOLUTE`, `hitclick: RIGHT`.

> [!IMPORTANT]
> `server.properties`의 `rcon.password`와 트윈이 사용하는 비밀번호(환경변수 `FIT_RCON_PASSWORD` → 없으면 settings `rcon.password` 기본값 `fitquest1234`)가 일치해야 한다.

### 4.3 배포 스크립트 설계

**`scripts/deploy_to_pi.ps1`** (PC에서 실행)

1. 파라미터: `-PiHost 192.168.75.9 -PiUser lael -PiRoot /home/lael/Project/exercise_adventure_twin` (기본값은 settings와 동일).
2. `ssh lael@192.168.75.9 "mkdir -p <PiRoot>/models <PiRoot>/logs"`.
3. `scp -r device config lael@192.168.75.9:<PiRoot>/` (tests/twin은 배포하지 않음).
4. `ssh ... "cd <PiRoot> && python3.11 -m venv .venv && .venv/bin/pip install -U pip && .venv/bin/pip install -r device/requirements.txt"`.
5. 모델이 없으면 `curl -L -o models/pose_landmarker_lite.task <paths.pose_model_url>`.
6. 종료 시 Pi에서의 실행 명령을 출력: `cd <PiRoot> && .venv/bin/python -m device.exercise_device --config config/settings.json`.

**`scripts/start_pc_stack.ps1`** (PC에서 실행)

1. `Test-NetConnection 127.0.0.1 -Port 7579/1883/25575`로 Mobius·Mosquitto·RCON 확인(실패 시 안내 후 종료). 서버 프로세스를 직접 띄우지는 않는다.
2. `$env:FIT_RCON_PASSWORD`가 없으면 `Read-Host -AsSecureString`으로 입력받아 현재 세션에만 설정(파일 저장 금지).
3. `.venv\Scripts\python.exe -m twin.mobius_twin --config config\settings.json [--rebuild]` 실행. 스위치 `-Rebuild`, `-NoBuild`, `-DryRcon` 전달.

---

## 5. oneM2M 리소스와 통신 프로토콜

### 5.1 리소스 트리

```text
/Mobius                                   (CSE base, CSE-ID /Mobius2)
└── SOPHIE_DEMO                           (AE, aei = SSOPHIE_DEMO, &Cube가 등록)
    ├── exercise                          (CNT) ← Pi 디바이스 CIN (TAS 경유)
    │   └── sub_exercise                  (SUB) → nu mqtt://127.0.0.1/SSOPHIE_DEMO?ct=json
    └── exercise_status                   (CNT) ← PC 트윈 CIN (HTTP 직접)
```

| 항목 | 값 (settings 키) |
|---|---|
| CSE Base / CSE ID | `Mobius` / `Mobius2` (`mobius.cse_base`, `mobius.cse_id`; MQTT 토픽에는 슬래시 없이) |
| AE / Origin | `SOPHIE_DEMO` / `SSOPHIE_DEMO` (`mobius.ae_name`, `mobius.origin`; &Cube 기본 규칙 `"S" + AE`) |
| HTTP | PC 내부 `http://127.0.0.1:7579`, Pi에서 `http://192.168.75.25:7579` |

### 5.2 &Cube `conf.js` 수정 사항 (Pi)

강의 Ch.03 p.46~48 구조를 그대로 쓰고 값만 바꾼다.

```javascript
cse.host     = '192.168.75.25';   // PC Mobius
cse.port     = '7579';
cse.name     = 'Mobius';
cse.id       = '/Mobius2';
cse.mqttport = '1883';
ae.name      = 'SOPHIE_DEMO';
ae.id        = 'S' + ae.name;     // SSOPHIE_DEMO
ae.parent    = '/' + cse.name;
ae.appid     = 'exercise_twin';
ae.port      = '9727';
ae.bodytype  = 'json';
ae.tasport   = '3105';

// build cnt
var count = 0;
cnt_arr[count] = {};
cnt_arr[count].parent = '/' + cse.name + '/' + ae.name;
cnt_arr[count++].name = 'exercise';
cnt_arr[count] = {};
cnt_arr[count].parent = '/' + cse.name + '/' + ae.name;
cnt_arr[count++].name = 'exercise_status';

// build sub  → 주석 처리 (구독은 PC 트윈이 생성)
```

`x-m2m-rsc 4105`(이미 존재)는 정상 진행으로 간주한다.

### 5.3 TAS 프레임 규격 (Pi 내부 TCP 127.0.0.1:3105)

```text
<UTF-8 bytes of json.dumps({"ctname": "exercise", "con": <payload>}, ensure_ascii=True)> + "<EOF>"
```

- `ctname`: 항상 `"exercise"` (`tas.ctname`).
- `con`: `tas.con_mode`에 따라 **dict(기본)** 또는 **JSON 직렬화 문자열**(`json.dumps(payload)`). 강의 원본은 문자열 라벨을 보냈으므로 두 형태 모두 지원한다.
- `ensure_ascii=True`(기본): 한글 `feedback_ko`를 `\uXXXX`로 보내 TCP 분할 시 멀티바이트 문자가 잘리는 문제를 원천 차단한다.
- 재연결: 연결 실패/`BrokenPipe` 시 `[1,2,4,8]`초 백오프, 최대 `queue_max=100`건을 메모리 큐에 보관 후 재연결 시 순서대로 flush(초과 시 가장 오래된 것부터 폐기).

### 5.4 컨테이너 1 — `/Mobius/SOPHIE_DEMO/exercise` CIN `con` 스키마

| 필드 | 타입 | 의미 |
|---|---|---|
| `exercise` | `"squat" \| "pushup" \| "plank"` | 운동 종류 |
| `event_type` | `"rep" \| "plank_tick" \| "invalid"` | 유효 반복 / 플랭크 2초 tick / 불인정 |
| `count` | int | 현재 운동 모드 누적 유효 횟수. 플랭크는 tick 순번(첫 tick 전 불인정은 0) |
| `hold_sec` | float | 플랭크 누적 유지 시간(초), 타 운동은 `0.0` |
| `valid` | bool | 인정 여부 (`rep`, `plank_tick` → true, `invalid` → false) |
| `score` | int | 0~100 자세 점수 (§6.8) |
| `rep_duration_sec` | float | 스쿼트/푸시업: 하강 시작~복귀 시간. 플랭크 tick: 직전 tick(또는 플랭크 시작) 이후 경과 벽시계 시간. 플랭크 invalid: 붕괴 지속 시간 |
| `feedback_code` | str | `OK`, `SQUAT_DEPTH`, `BODY_LINE`, `INCOMPLETE_REP`, `PLANK_SAG` |
| `feedback_ko` | str | 한글 교정/칭찬 메시지 (§6.9) |
| `angles` | `{"knee","elbow","body_line"}` float | 판정 근거 각도 (§6.10) |
| `timestamp` | str | ISO-8601, 로컬 타임존 포함 (`2026-12-16T12:15:59.123+09:00`) |

예시 (유효 스쿼트 / 깊이 부족 / 플랭크 tick):

```json
{"exercise":"squat","event_type":"rep","count":3,"hold_sec":0.0,"valid":true,"score":92,
 "rep_duration_sec":2.14,"feedback_code":"OK","feedback_ko":"좋아요! 정확한 스쿼트입니다",
 "angles":{"knee":88.6,"elbow":162.0,"body_line":171.3},"timestamp":"2026-12-16T12:20:01.512+09:00"}

{"exercise":"squat","event_type":"invalid","count":3,"hold_sec":0.0,"valid":false,"score":30,
 "rep_duration_sec":1.62,"feedback_code":"SQUAT_DEPTH","feedback_ko":"무릎을 100도 이하로 더 깊게 굽혀주세요",
 "angles":{"knee":120.4,"elbow":158.2,"body_line":169.0},"timestamp":"2026-12-16T12:20:05.020+09:00"}

{"exercise":"plank","event_type":"plank_tick","count":4,"hold_sec":8.0,"valid":true,"score":88,
 "rep_duration_sec":2.07,"feedback_code":"OK","feedback_ko":"좋아요! 몸통 일직선 유지 중 (8초)",
 "angles":{"knee":172.5,"elbow":91.0,"body_line":168.0},"timestamp":"2026-12-16T12:24:10.300+09:00"}
```

### 5.5 컨테이너 2 — `/Mobius/SOPHIE_DEMO/exercise_status` CIN `con` 스키마

| 필드 | 타입 | 의미 |
|---|---|---|
| `stage` | `"cliff" \| "valley" \| "wall" \| "cleared"` | 현재 코스 단계 |
| `expected_exercise` | `"squat" \| "plank" \| "pushup" \| "none"` | 디바이스가 동기화할 운동 |
| `stage_progress` | float | 스쿼트/푸시업: 인정 횟수, 플랭크: 인정 유지 초(tick×2.0). cleared: 1.0 |
| `stage_goal` | float | 현재 난이도의 목표. 기본 5.0 / 24.0 / 5.0. cleared: 1.0 |
| `rewards` | `{"coal","iron","diamond"}` int | 세션 누적 지급 수 |
| `difficulty` | `"easy" \| "normal" \| "hard"` | 현재 난이도 (`game.difficulties`). 목표는 3/12/3, 5/24/5, 10/36/10 |
| `tolerance_deg` | float | 디바이스가 AUTO 모드에서 적용할 허용 각도. `max(exercise.tolerance_deg, 난이도 값)` |
| `timestamp` | str | ISO-8601 |

```json
{"stage":"cliff","expected_exercise":"squat","stage_progress":4.0,"stage_goal":5.0,
 "rewards":{"coal":4,"iron":0,"diamond":0},
 "difficulty":"normal","tolerance_deg":0.0,
 "timestamp":"2026-12-16T12:21:30.004+09:00"}
```

기록 시점: 트윈 시작(초기 상태), 처리한 모든 이벤트(유효·불인정·불일치 무시 제외) 직후, 스테이지 전환 직후.

### 5.6 HTTP 요청 규격 (트윈·stage_sync 공통)

| 동작 | 메서드·경로 | 헤더 | 바디 |
|---|---|---|---|
| 컨테이너 보장 | `POST /Mobius/SOPHIE_DEMO` | `Content-Type: application/vnd.onem2m-res+json; ty=3` | `{"m2m:cnt":{"rn":"exercise_status"}}` (201 또는 409 = 성공) |
| 상태 기록 | `POST /Mobius/SOPHIE_DEMO/exercise_status` | `...; ty=4` | `{"m2m:cin":{"con":{...status...}}}` (con은 **dict**) |
| 최신값 | `GET .../exercise_status/la` | – | 응답 `{"m2m:cin":{"con":...}}`, 404 = 아직 없음 |
| 구독 삭제 | `DELETE /Mobius/SOPHIE_DEMO/exercise/sub_exercise` | – | (recreate_on_start=true일 때, 404 무시) |
| 구독 생성 | `POST /Mobius/SOPHIE_DEMO/exercise` | `...; ty=23` | 아래 |

공통 헤더: `Accept: application/json`, `X-M2M-RI: eat-<uuid4 hex 12자리>`, `X-M2M-Origin: SSOPHIE_DEMO`. 타임아웃 3초.

구독 바디(강의 Ch.05 p.19 구조 유지):

```json
{"m2m:sub":{"rn":"sub_exercise","enc":{"net":[3]},
            "nu":["mqtt://127.0.0.1/SSOPHIE_DEMO?ct=json"],"exc":0}}
```

`nu`의 `127.0.0.1`은 **Mobius(PC) 기준** 브로커 주소다. 트윈은 시작 시 `exercise` 컨테이너도 ty=3으로 보장(409 허용)하여 Pi가 아직 꺼져 있어도 구독 생성이 실패하지 않게 한다.

### 5.7 MQTT 알림 수신

- 브로커 `127.0.0.1:1883`, `paho-mqtt>=2.0` (`mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="exercise_adventure_twin", clean_session=True)`).
- 구독 토픽: `/oneM2M/req/Mobius2/SSOPHIE_DEMO/json`, QoS 0.
- 파싱 경로: `msg = json.loads(payload)` → `sgn = msg["pc"]["m2m:sgn"]` → `sgn.get("vrq")`가 true면 검증 요청으로 응답만 하고 종료 → `cin = sgn["nev"]["rep"]["m2m:cin"]` → `ri = cin.get("ri")`, `con = parse_con(cin["con"])`.
- (옵션, 기본 on) 응답: `/oneM2M/resp/Mobius2/SSOPHIE_DEMO/json`에 `{"m2m:rsp":{"rsc":2000,"rqi":msg.get("rqi"),"to":msg.get("fr"),"fr":"SSOPHIE_DEMO","pc":""}}` 발행.
- 예외는 **절대 `except: pass`로 삼키지 않고** 로그로 남긴다(강의 노트 지적 사항 반영).
- MQTT가 `fallback_poll_interval_sec` 이상 끊겨 있으면 `GET /exercise/la` 폴링으로 대체(중복은 `ri` 디듀프로 제거).

### 5.8 `con` 안전 파싱 규칙 (`mobius_twin.parse_con`, `stage_sync`도 동일 함수 사용)

```python
def parse_con(con, max_depth=2) -> dict:
    """dict, JSON 문자열, 이중 직렬화 문자열, bytes를 모두 dict로 변환."""
    for _ in range(max_depth + 1):
        if isinstance(con, dict):
            return con
        if isinstance(con, (bytes, bytearray)):
            con = con.decode("utf-8", errors="replace")
        if isinstance(con, str):
            s = con.strip()
            if not s:
                break
            con = json.loads(s)        # JSONDecodeError → ValueError로 재포장
            continue
        break
    raise ValueError(f"unsupported con: {type(con).__name__}")
```

- 필수 키 검증: `exercise`, `event_type`, `valid`, `count`. 누락 시 이벤트 폐기 + 경고 로그.
- 타입 강제: `count→int`, `hold_sec/rep_duration_sec→float`, `score→int(clamp 0..100)`, `valid→bool`.

### 5.9 중복 제거

키 우선순위: ① CIN `ri` ② `(exercise, event_type, count, timestamp)` 튜플. 최근 `game.dedupe_window=256`개를 `deque + set`으로 유지.

---

## 6. 자세 추정과 운동 판정 알고리즘

### 6.1 파이프라인

```mermaid
flowchart LR
    F["카메라 프레임 640x480 BGR"] --> R["RGB 변환 → mp.Image"]
    R --> L["PoseLandmarker.detect_for_video · (VIDEO 모드, 단조증가 ms)"]
    L --> S["측면 선택 · (visibility 합 + 히스테리시스)"]
    S --> A["각도 계산 · knee / elbow / body_line + 기울기"]
    A --> E["중앙값 필터 (3프레임) → EMA (alpha 0.4)"]
    E --> M{"현재 모드"}
    M -->|squat| SQ["SquatFSM"]
    M -->|pushup| PU["PushupFSM"]
    M -->|plank| PL["PlankFSM"]
    M -->|none| N["대기 (이벤트 없음)"]
    SQ & PU & PL --> EV["ExerciseEvent → TAS"]
```

### 6.2 MediaPipe Tasks API (구 `mp.solutions` 사용 금지)

```python
import mediapipe as mp
BaseOptions = mp.tasks.BaseOptions
PoseLandmarker = mp.tasks.vision.PoseLandmarker
PoseLandmarkerOptions = mp.tasks.vision.PoseLandmarkerOptions
RunningMode = mp.tasks.vision.RunningMode

options = PoseLandmarkerOptions(
    base_options=BaseOptions(model_asset_path="models/pose_landmarker_lite.task"),
    running_mode=RunningMode.VIDEO,
    num_poses=1,
    min_pose_detection_confidence=0.5,
    min_pose_presence_confidence=0.5,
    min_tracking_confidence=0.5,
)
landmarker = PoseLandmarker.create_from_options(options)
mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb_frame)
result = landmarker.detect_for_video(mp_image, timestamp_ms)   # timestamp_ms는 반드시 단조 증가
lms = result.pose_landmarks[0] if result.pose_landmarks else None   # 33개, x/y 정규화 + visibility
```

### 6.3 측면 자동 선택

| 관절 | 왼쪽 | 오른쪽 |
|---|---|---|
| 어깨 | 11 | 12 |
| 팔꿈치 | 13 | 14 |
| 손목 | 15 | 16 |
| 엉덩이 | 23 | 24 |
| 무릎 | 25 | 26 |
| 발목 | 27 | 28 |

- `V_L = Σ visibility(11,13,15,23,25,27)`, `V_R = Σ visibility(12,14,16,24,26,28)` (범위 0~6).
- 초기 선택: 큰 쪽. 이후 **히스테리시스**: 반대쪽이 `side_switch_margin=0.3` 이상 클 때만 전환(측면 촬영 중 깜빡임 방지).
- **측면 잠금**: 스쿼트 `DESCENT`, 푸시업 `DOWN` 중에는 선택한 측면을 바꾸지 않는다(동작 중 전환으로 각도가 튀는 것을 방지).
- 운동별 필수 관절(스쿼트: 엉덩이·무릎·발목 / 푸시업: 어깨·팔꿈치·손목·엉덩이·발목 / 플랭크: 어깨·엉덩이·발목) 중 하나라도 visibility < `min_joint_visibility=0.5`이면 그 프레임도 `NO_POSE`로 본다.
- 선택 측 평균 visibility < `min_side_visibility_mean=0.5`이면 해당 프레임은 `NO_POSE`로 FSM에 전달하지 않는다. `no_pose_reset_sec=2.0` 이상 지속되면 진행 중 반복(하강 상태)을 이벤트 없이 초기화한다.

### 6.4 각도·기울기 공식과 필터

좌표는 픽셀 스케일로 변환 후 2D 계산한다: `P = (x·W, y·H)` (종횡비 왜곡 방지).

```text
angle(A, B, C) = degrees( arccos( clamp( (BA·BC) / (|BA||BC|), -1, 1 ) ) )   # B가 꼭짓점, 0~180°
knee      = angle(hip, knee, ankle)
elbow     = angle(shoulder, elbow, wrist)
body_line = angle(shoulder, hip, ankle)           # 180°에 가까울수록 일직선
incline_body  = degrees(atan2(|ankle.y - shoulder.y|, |ankle.x - shoulder.x|))   # 0°=수평
incline_torso = degrees(atan2(|hip.y - shoulder.y|,   |hip.x - shoulder.x|))
```

중앙값 필터(각 각도 독립): 최근 `pose.median_window (3)`프레임의 중앙값을 `raw_t`로 쓴다. 한 프레임짜리 랜드마크 튐을 EMA에 넣기 전에 제거한다.

EMA(각 각도 독립): `s_t = α·raw_t + (1-α)·s_{t-1}`, `α = pose.ema_alpha (0.4)`, 첫 값은 raw로 초기화. 측면이 바뀌거나 `NO_POSE`가 `no_pose_reset_sec` 이상 이어지면 중앙값 필터와 EMA를 모두 초기화한다(반대쪽·오래된 각도와 섞지 않음).
`dt = min(now - prev, pose.max_dt_sec=0.25)` — 프레임 끊김 시 플랭크 시간이 튀지 않게 한다.

### 6.5 유효 임계값 (tolerance 적용 규칙)

`t = exercise.tolerance_deg` (기본 0.0). **판정을 느슨하게 하는 방향으로만** 적용한다.

| 임계값 | 수식 | 기본값 |
|---|---|---|
| 스쿼트 유효 깊이 | `min_knee ≤ down_deg + t` | ≤ 100° |
| 스쿼트 시도 인정(불인정 판정 대상) | `down_deg + t < min_knee ≤ shallow_max_deg` | 100° < x ≤ 135° |
| 푸시업 유효 깊이 | `min_elbow ≤ down_deg + t` | ≤ 95° |
| 푸시업 깊이 부족 | `down_deg + t < min_elbow ≤ shallow_max_deg` | 95° < x ≤ 135° |
| 몸통 일직선 (푸시업·플랭크) | `body_line ≥ body_line_min_deg − t` | ≥ 160° |
| 서기/준비/복귀 | `> stand_deg` / `> ready_deg` (t 미적용) | > 155° |
| 하강 시작 감지 | `< descent_start_deg` (t 미적용) | < 145° |

### 6.6 스쿼트 FSM

스쿼트와 푸시업은 같은 반복 추적 로직(`_RepFSM`)을 쓰고 설정값만 다르다.

| 설정 키 | 스쿼트 | 푸시업 | 의미 |
|---|---|---|---|
| `enter_confirm_frames` | 2 | 3 | 하강 조건이 이 프레임 수만큼 연속이어야 동작 시작. `t0`은 첫 프레임 시각 |
| `exit_confirm_frames` | 2 | 3 | 복귀 조건이 이 프레임 수만큼 연속이어야 판정. 중간에 다시 굽히면 처음부터 센다 |
| `min_rep_sec` / `max_rep_sec` | 0.6 / 10.0 | 0.8 / 10.0 | 이보다 짧거나 길면 이벤트 없이 폐기 |
| `cooldown_sec` | 0.4 | 0.8 | 이벤트(유효·불인정)를 낸 뒤 이 시간 동안 새 하강을 시작하지 않음 |

시작·리셋·폐기 뒤에는 주 관절이 `descent_start_deg` 이상으로 펴진 것을 한 번 확인해야 하강을 감지한다.

```mermaid
stateDiagram-v2
    [*] --> STAND
    STAND --> DESCENT: knee 145 미만 2프레임 연속 (t0 기록, min_knee 초기화)
    DESCENT --> DESCENT: min_knee 갱신
    DESCENT --> STAND: knee 155 초과 2프레임 연속 → 판정
    DESCENT --> STAND: 10s 초과 또는 NO_POSE 2s → 폐기
```

복귀(`knee > stand_deg`가 2프레임 연속) 시 `d = now − t0`:

| 조건 | 결과 |
|---|---|
| `d < min_rep_sec (0.6)` | 노이즈로 폐기 |
| `min_knee ≤ 100 + t` | **valid**, `event_type="rep"`, `count += 1`, `feedback_code="OK"`, `rep_duration_sec=d` |
| `100 + t < min_knee ≤ 135` | **invalid**, `event_type="invalid"`, `feedback_code="SQUAT_DEPTH"`, "무릎을 100도 이하로 더 깊게 굽혀주세요" |
| `min_knee > 135` | 시도가 아닌 흔들림으로 보고 폐기 |

### 6.7 푸시업 FSM

```mermaid
stateDiagram-v2
    [*] --> READY
    READY --> DOWN: elbow 145 미만, torso 기울기 45 이하 3프레임 연속
    DOWN --> DOWN: min_elbow, min_body_line 갱신
    DOWN --> READY: elbow 155 초과 3프레임 연속 → 판정
    DOWN --> READY: 10s 초과 또는 NO_POSE 2s → 폐기
```

`incline_torso ≤ max_torso_incline_deg(45°)` 조건은 서서 팔만 굽히는 동작이 푸시업으로 세어지는 것을 막는다. 연속 확인 프레임과 쿨다운(§6.6 표)은 한 번의 푸시업이 두 번 세어지는 것을 막는다. 복귀 시 판정 **우선순위**:

| 순위 | 조건 | 결과 |
|---|---|---|
| 0 | `d < min_rep_sec (0.8)` 또는 `min_elbow > 135` | 폐기 |
| 1 | `min_body_line < 160 − t` | **invalid** `BODY_LINE` "허리와 다리를 일직선(160도 이상)으로 유지하세요" (안전 우선) |
| 2 | `95 + t < min_elbow ≤ 135` | **invalid** `INCOMPLETE_REP` "팔꿈치를 95도 이하까지 굽혀 가슴을 더 내려주세요" |
| 3 | 그 외 (`min_elbow ≤ 95 + t`, 일직선 유지) | **valid** `rep`, `count += 1` |

### 6.8 플랭크 FSM

```mermaid
stateDiagram-v2
    [*] --> OUT
    OUT --> HOLD: 수평(35 이하) 그리고 일직선 160 이상
    OUT --> SAG: 수평(35 이하) 그리고 일직선 160 미만
    HOLD --> SAG: 일직선 160 미만
    SAG --> HOLD: 일직선 160 이상 (sag_time 리셋)
    HOLD --> OUT: 기울기 35 초과 또는 NO_POSE (누적 유지)
    SAG --> OUT: 기울기 35 초과 또는 NO_POSE
```

- `incline_body ≤ max_body_incline_deg(35°)`(몸이 수평)일 때만 플랭크 자세로 본다. 서 있으면 body_line≈180°이므로 이 조건이 없으면 서 있는 동안 시간이 누적되는 오류가 생긴다.
- **HOLD** 매 프레임: `hold_sec += dt`, `tick_acc += dt`. `tick_acc ≥ tick_sec(2.0)`이면 `tick_acc -= 2.0`, `tick_no += 1`, **valid `plank_tick`** 송신(`count=tick_no`, `hold_sec=round(hold_sec,2)`, `rep_duration_sec=now − last_tick_wall`).
- **SAG** 매 프레임: `sag_time += dt`. `sag_time ≥ sag_invalid_sec(1.5)`에서 최초 1회 **invalid `PLANK_SAG`**, 붕괴가 계속되면 이후 `sag_repeat_sec(3.0)`마다 추가 invalid.
- 붕괴 중에는 `hold_sec`·`tick_acc`를 증가시키지 않지만 **리셋하지도 않는다**(누적 유지).
- OUT 상태는 시간을 멈출 뿐 불인정을 만들지 않는다.

### 6.9 자세 점수 (0~100, `exercise.scoring`)

| 운동 | 공식 (`clamp(round(·), 0, 100)`) | 예 |
|---|---|---|
| 스쿼트 | `100 − 2.0·max(0, min_knee − 85)` | 88°→94, 100°→70, 120°→30 |
| 푸시업 | `100 − 2.0·max(0, min_elbow − 80) − 3.0·max(0, 170 − min_body_line)` | 90°/168°→74 |
| 플랭크 tick | `100 − 3.0·max(0, 172 − mean_body_line_tick)` | 168°→88 |
| 플랭크 invalid | 위 식에 `min_body_line` 사용 | 150°→34 |

### 6.10 피드백 코드·메시지 (`exercise.feedback`, 템플릿은 기본 임계값으로 채움)

| code | 대상 | feedback_ko (기본값 렌더링) |
|---|---|---|
| `OK` | squat | 좋아요! 정확한 스쿼트입니다 |
| `OK` | pushup | 좋아요! 정확한 푸시업입니다 |
| `OK` | plank | 좋아요! 몸통 일직선 유지 중 (N초) |
| `SQUAT_DEPTH` | squat | 무릎을 100도 이하로 더 깊게 굽혀주세요 |
| `BODY_LINE` | pushup | 허리와 다리를 일직선(160도 이상)으로 유지하세요 |
| `INCOMPLETE_REP` | pushup | 팔꿈치를 95도 이하까지 굽혀 가슴을 더 내려주세요 |
| `PLANK_SAG` | plank | 허리가 처졌습니다. 어깨-엉덩이-발목을 일직선(160도 이상)으로 유지하세요 |

`angles` 필드에 담는 값: 스쿼트 → `knee=min_knee`, 나머지는 복귀 시점 EMA값. 푸시업 → `elbow=min_elbow`, `body_line=min_body_line`. 플랭크 tick → `body_line=tick 구간 평균`, invalid → `body_line=붕괴 구간 최소`.

### 6.11 운동 모드 동기화와 키보드

`stage_sync.StageSync`(데몬 스레드):

1. `poll_interval_sec=1.0`마다 `GET http://192.168.75.25:7579/Mobius/SOPHIE_DEMO/exercise_status/la` (Origin `SSOPHIE_DEMO`, timeout 2s).
2. `parse_con` → `stage` → `stage_to_exercise` 매핑 (`cliff→squat`, `valley→plank`, `wall→pushup`, `cleared→none`). 404/오류 시 마지막 값 유지(최초엔 `default_exercise=squat`).
3. 값이 바뀌면 `on_change(expected, status)` 콜백 → 디바이스가 **AUTO 모드일 때만** 분석기 모드를 전환하고 카운터를 0으로 초기화.

`exercise_device.py` 키 (`keyboard.*`):

| 키 | 동작 |
|---|---|
| `1` / `2` / `3` | MANUAL 모드로 squat / plank / pushup 고정 (카운터 초기화) |
| `a` | AUTO(스테이지 동기화) 복귀 → 즉시 최신 기대 운동 적용 |
| `r` | 현재 운동 카운터·플랭크 누적·FSM 초기화 |
| `q` | 종료 (TAS 큐 flush 시도 후 소켓/카메라 해제) |

- 창 모드: `cv2.waitKey(1)`로 키 입력. 오버레이는 OpenCV가 한글을 그리지 못하므로 **영문/코드**(모드, 기대 운동, 각도, count, hold, feedback_code)만 표시한다.
- `--headless`(SSH 실행): stdin 비정형(raw) 단일 문자 리더 스레드(termios)로 같은 키를 처리, 상태는 1초마다 콘솔 한 줄 출력.
- `expected=none`(코스 클리어) 동안은 FSM을 돌리지 않고 `COURSE CLEARED`만 표시.

CLI: `python -m device.exercise_device --config config/settings.json [--headless] [--camera 0] [--mode auto|squat|plank|pushup] [--dry-run]` (`--dry-run`: TAS 대신 콘솔 출력).

---

## 7. 게임 엔진 (스테이지·진행·보상)

### 7.1 스테이지 상태머신

```mermaid
stateDiagram-v2
    [*] --> cliff: 시작 (코스 빌드, 시작 광장 대기)
    cliff --> valley: progress ≥ goal (기본 스쿼트 5회)
    valley --> wall: progress ≥ goal (기본 플랭크 24초 = 12 tick)
    wall --> cleared: progress ≥ goal (기본 푸시업 5회)
    cleared --> [*]: 보물 창고 도착, 폭죽
```

| stage | exercise | unit | 기본 goal | 물리 세그먼트 | 보상 |
|---|---|---|---|---|---|
| `cliff` | squat | rep | 5 | 계단 5구간 | 1회당 `minecraft:coal` ×1 |
| `valley` | plank | sec | 24.0 (tick 2.0s ×12) | 다리 12구간 | 누적 12초마다 `minecraft:diamond` ×1 (총 2) |
| `wall` | pushup | rep | 5 | 파괴 5단계 | 1회당 `minecraft:iron_ingot` ×1 |

### 7.2 이벤트 처리 알고리즘 (`GameEngine.handle_event`)

```text
handle_event(payload, ri):
  if duplicate(ri, payload): return []
  st = current stage; if st == cleared: return []
  if payload.exercise != stage.exercise:
      쿨다운(10s) 지나면 Hud.hint("현재 스테이지는 <운동>입니다") ; return []     # 진행에서 제외
  effects = []
  if payload.valid and event_type in (rep, plank_tick):
      progress += 1 (rep) | tick_sec 2.0 (plank_tick)
      target = min(segments, ⌊progress × segments / goal⌋)
      for i in segment_index+1 .. target: effects += BuildSegment(stage, i) + MoveSegment(stage, i)
      effects += Reward(...)  (§7.3)
      effects += Hud.valid(...)
  else:   # invalid: 교정 안내만 하고 진행·목표는 그대로
      effects += Hud.invalid(payload.feedback_ko, payload.angles)
  if progress ≥ goal: effects += StageClear + Transition(next)
  effects += StatusRecord(snapshot())
  return effects
```

- 진행은 디바이스의 `count`/`hold_sec`를 그대로 믿지 않고 **이벤트 단위 증분**으로 계산한다(디바이스 재시작·`r` 리셋에 강건). 디바이스 값은 HUD 표시/로그용.
- 이벤트는 MQTT 스레드에서 `queue.Queue`에 넣고 **단일 워커 스레드**가 순차 처리한다(애니메이션 겹침 방지). 대기 이벤트가 `motion.backlog_speedup_threshold=2`건 이상이면 이동 간격을 0.03s로 줄인다.
- 목표는 난이도로만 정해진다. 동작 시간이나 불인정 횟수로 바뀌지 않으므로, 클리어 시점에는 항상 모든 세그먼트가 지어져 있다.

### 7.3 보상 규칙

| 스테이지 | 규칙 | RCON | 보물 창고 |
|---|---|---|---|
| cliff | valid rep 1회마다 | `give GuiltyDagger minecraft:coal 1` | coal 슬롯 i에 `coal_block` + 석탄 상자 `item replace ... with minecraft:coal <n>` |
| valley | `floor(progress/12)`가 증가할 때마다 | `give GuiltyDagger minecraft:diamond 1` | diamond 슬롯에 `diamond_block` + 다이아 상자 갱신 |
| wall | valid rep 1회마다 | `give GuiltyDagger minecraft:iron_ingot 1` | iron 슬롯에 `iron_block` + 철 상자 갱신 |

- 보상 직후: `text_display`(tag `eat_treasure_counter`) 텍스트 갱신, 보상 사운드·`totem_of_undying` 파티클(플레이어 위치).

### 7.4 스테이지 전환 연출

1. `title` 순서: `times` → **subtitle** `{text:"다음: 2단계 계곡 · 플랭크",color:"aqua"}` → **title** `{text:"1단계 클리어!",color:"gold",bold:true}`.
2. `execute at GuiltyDagger run playsound minecraft:ui.toast.challenge_complete master GuiltyDagger ~ ~ ~ 1 1`.
3. 전환 경로 이동(`waypoints.cliff_to_valley` 등), 진행 보스바 재설정(이름/색/스타일/max/value).
4. 진행·세그먼트 번호 초기화, `/exercise_status` 기록 → Pi가 1초 내 운동 자동 전환.
5. `cleared`: 보물 창고 최종 위치 이동, 폭죽 3발, `entity.player.levelup`, 최종 title, `expected_exercise="none"`.

---

## 8. 난이도와 시작 광장 제어판

### 8.1 난이도 (`game.difficulties`)

| 난이도 | 목표 (스쿼트 / 플랭크 / 푸시업) | 허용 각도 |
|---|---|---|
| `easy` 쉬움 | 3회 / 12초 / 3회 | 10° |
| `normal` 보통 (기본) | 5회 / 24초 / 5회 | 0° |
| `hard` 어려움 | 10회 / 36초 / 10회 | 0° |

물리 세그먼트 수는 난이도와 무관하게 고정이므로 `min(segments, ⌊progress × segments / 난이도 목표⌋)`까지 짓는다. 허용 각도는 `max(exercise.tolerance_deg, 난이도 값)`을 `/exercise_status`로 디바이스에 알린다.

### 8.2 버튼 (`course.control_panel`)

| 버튼 | 커맨드 블록 | 받침 | 동작 |
|---|---|---|---|
| `[▶ 시연용 실행]` | `(104,65,95)` | emerald_block | 액션 `demo_full`: 현재 난이도의 목표만큼 이벤트를 넣어 완주 |
| `[↺ 초기화]` | `(106,65,95)` | gold_block | 액션 `reset`: 코스와 진행을 처음으로 |
| `[✕ 인벤토리 제거]` | `(108,65,95)` + 체인 `(108,65,94)` | redstone_ore | `clear @p` (트윈 없이 동작) |
| `[★ 난이도 변경]` | `(110,65,95)` | lapis_block | 액션 `cycle_difficulty`: 보통 → 어려움 → 쉬움 |
| `↺ 다시 도전` (보물 창고) | `(184,85,103)`, 버튼 `(184,85,102)` | emerald_block | 액션 `retry`: 인벤토리를 비우고 같은 난이도로 재시작 |

버튼 4개와 기둥 2개(x = 103, 111)는 난이도 표시의 중심 `x = 107.5`에 대칭이다. 설치할 때 `clear_box`(`(102,64,94)`~`(112,67,96)`)를 먼저 air로 지우므로, 배치가 다르던 예전 제어판이 있는 월드도 전체 재건설 없이 정리된다.

### 8.3 액션 처리

버튼 → 커맨드 블록이 `data modify storage adventure:ui action set value "<액션>"` → 트윈의 `CommandPanelPoller`가 0.25초마다 읽고 지운 뒤 워커 큐에 넣는다. 액션이 들어오면 진행 중인 이동을 그 자리에서 멈추고, 엔진·코스를 처음 상태로 되돌린 다음 실행한다. 시연(`DemoRunner`)은 별도 데몬 스레드가 이벤트를 하나씩 보내고 처리는 워커가 한다. `TwinApp.ACTIONS`에 없는 값은 경고만 남기고 무시한다.

---

## 9. 마인크래프트 월드·코스 설계

### 9.1 좌표계 원칙

- **양수 좌표 고정 구역**: 코스 원점 `origin = (100, 64, 100)` (`course.origin`). 모든 좌표는 이 원점 기준으로 설계한 절대좌표이며 `x ∈ [96,199]`, `y ∈ [54,110]`, `z ∈ [88,112]`.
- 진행 방향은 **+X(동쪽)**, 플레이어 yaw = **−90°**(동쪽). 코스 중심선 `z = 100`(블록), 이동 시 `z = 100.5`.
- **블록 중앙 보정**: 모든 텔레포트/보간 웨이포인트는 블록 좌표 `(x, y, z)`를 `(x + 0.5, y, z + 0.5)`로 변환한다. `y`만 실수 허용(슬래브 위 `84.5` 등).
- origin 변경 시 `shift = origin − origin_design`을 모든 좌표에 더한다(설정 한 곳만 수정).
- RaspberryJuice는 `location: ABSOLUTE`이므로 RCON 좌표와 동일하다.

### 9.2 서버 초기화 (`minecraft.init_commands` → `extra_init_commands`)

플레이어 `GuiltyDagger` 접속을 `list` 응답으로 확인(2초 주기, 최대 300초) 후 실행:

```text
gamerule fallDamage false
gamerule sendCommandFeedback false
gamerule doDaylightCycle false
gamerule doWeatherCycle false
time set day
effect give GuiltyDagger minecraft:resistance infinite 255 true
weather clear
gamemode adventure GuiltyDagger
spawnpoint GuiltyDagger 107 64 100
```

> [!WARNING]
> 최신 버전은 gamerule 이름이 snake_case 레지스트리 ID로 바뀌었을 수 있다. 응답에 `error_markers`(예: `Unknown game rule`, `Incorrect argument`)가 있으면 `gamerule_fallbacks`(`fall_damage`, `send_command_feedback`, `advance_time`, `advance_weather`)로 **한 번 더 시도**한다. 원래 명령을 먼저 보내는 순서는 지킨다.

빌드 전 `forceload add 96 88 199 112`로 청크를 고정한다(미로드 청크에서 setblock이 실패하는 것을 막음, 약 24청크).

### 9.3 전체 레이아웃

측면도 (X–Y, z=100 단면):

```text
 y
 98 |                                                               ▲tower
 92 |                                                   ┌──────── vault roof (skylight 182..186) ──┐
 88 |                                                 ┌─┤
 84 |                         ____summit(139..143)__ =bridge 12seg= __far bank__|W|▶ vault floor 84 ▶ final(184.5)
    |                     ___|                      |                        |a|
 80 |                 ___|  k=4                     |   gorge (air)          |l|
 76 |             ___|  k=3       cliff massif      |   y 56..83             |l|
 72 |         ___|  k=2           (deepslate)       |   mist y60/63          |
 68 |     ___|  k=1                                 |                        |
 64 |____|k=0__________________                    |  soul lanterns y56     |
 63 | plaza  ▌gate                                  | floor y55              |
 54 | ═══════════════════ barrier net (y54) ═══════════════════════════════════════════════
      x:100   114 120                          139 143 144           167 168 174 176 177        191
```

평면도 (X–Z, 위가 북쪽 −Z):

```text
 z\x  96   100      114 115 119 120                 143 144          167 168  173 174-176 177       191 199
  88  .....................................................................................................
  91  .                         ┌─────── highland / cliff massif ─┐┌ gorge wall ┐┌─tower─┬───────────────┐
  93  .    ┌───── plaza ────┬───┤ vines on west face              ││           ││       │   vault       │
  97  .    │ lantern posts  ▌ap.│        corridor wall z=97       ││  bridge   ││ gate  │ coal  z95     │
 100  .    │  ★spawn(107)  gate │ ═══ stairs/ladders (z98..102) ═ ││ z99..101  ││ ═wall═│ ▶ ★final 184  │
 103  .    │                 ▌    │      corridor wall z=103        ││           ││       │ iron  z105    │
 107  .    └────────────────┴───┤                                 ││(gorge)    ││       │               │
 109  .                         └─────────────────────────────────┘└───────────┘└─tower─┴───────────────┘
 112  .....................................................................................................
```

### 9.4 지형 준비와 안전망 (`course.terrain`, `course.safety_nets`)

| 순서 | 명령/영역 | 블록 | 비고 |
|---|---|---|---|
| 1 | `x 96..199, y 64..110, z 88..112` | air | 122,200블록 → x 방향 26칸씩 4회 `fill` 분할(각 ≤ 32,768) |
| 2 | `x 96..199, y 55..62, z 88..112` | stone | 기초 |
| 3 | `x 96..199, y 63, z 88..112` | grass_block | 지표 |
| 4 | `x 96..199, y 54, z 88..112` | **barrier** | `course_floor_net`, 코스 전체 하단 투명 안전망 |
| 5 | `x 144..167, y 82, z 99..101` | **barrier** | `valley_catch_net`, 다리 경로 바로 아래(갑판 2칸 아래) 낙하 방지망 |

`course_builder.fill_split(from, to, block)`는 부피가 `fill_max_blocks=32768`을 넘으면 가장 긴 축으로 재귀 분할한다. 빌드 시작 시 `kill @e[type=text_display,tag=eat]`, `kill @e[type=item_frame,tag=eat]`, 종료 시 영역 내 `kill @e[type=item,x=96,y=54,z=88,dx=103,dy=56,dz=24]`.

### 9.5 블록 팔레트 해시 (결정적 “자연스러운 질감”)

```text
h(x,y,z) = (((x*73856093) ^ (y*19349663) ^ (z*83492791)) & 0x7fffffff) % 100
팔레트 [(block, weight), ...]를 누적 가중치 구간으로 매핑 (가중치 합 100)
```

같은 좌표는 항상 같은 블록 → 재빌드/테스트 재현성 보장. 성능을 위해 질감은 **보이는 면에만** setblock한다(내부는 base_block `fill`).

| 팔레트 | 구성 (%) |
|---|---|
| `plaza_floor` | stone_bricks 60, mossy_stone_bricks 25, cracked_stone_bricks 10, polished_andesite 5 |
| `cliff_face` | deepslate_bricks 45, cracked_deepslate_bricks 25, cobbled_deepslate 20, mossy_cobblestone 10 |
| `cliff_base` (y ≤ 65 띠) | mossy_cobblestone 50, cobbled_deepslate 50 |
| `cliff_top` | moss_block 50, mossy_cobblestone 30, cobbled_deepslate 20 |
| `gorge_wall` | deepslate 40, cobbled_deepslate 30, tuff 20, deepslate_bricks 10 |
| `gorge_floor` | smooth_basalt 60, deepslate 40 |
| `far_bank_top` | grass_block 40, moss_block 40, coarse_dirt 20 |
| `castle_wall` | stone_bricks 60, cracked_stone_bricks 20, mossy_stone_bricks 20 |

### 9.6 시작 광장 (Spawn Plaza)

| 요소 | 좌표 | 블록 |
|---|---|---|
| 바닥(광장+진입로) | `x 100..119, y 63, z 93..107` | `plaza_floor` 해시 |
| 중앙 보행로 | `x 100..119, y 63, z 99..101` | stone_bricks |
| 중앙 문양 | `(107, 63, 100)` | chiseled_stone_bricks |
| 이끼 카펫 | `y 64`, 해시 < 8 그리고 `z ∉ 99..101` | moss_carpet |
| 모서리 랜턴 기둥 | `(101,64,94) (101,64,106) (113,64,94) (113,64,106)`, y 64~65 | stone_brick_wall ×2 + `lantern[hanging=false]`(y 66) |
| 아치 게이트 기둥 | `x 114, y 64..67, z 97..98` / `z 102..103` | stone_bricks |
| 상인방 | `x 114, y 68..69, z 97..103` | stone_bricks |
| 아치 모서리 | `(114,67,99)` / `(114,67,101)` | `stone_brick_stairs[facing=north,half=top]` / `[facing=south,half=top]` |
| 쐐기돌 | `(114, 68, 100)` | chiseled_stone_bricks |
| 게이트 위 랜턴 | `(114,70,97) (114,70,103)` | `lantern[hanging=false]` |
| 웰컴 표지판 | `(114.5, 71.2, 100.5)` scale 1.6 | text_display `{text:"운동으로 길을 여는 마인크래프트 어드벤처",color:"gold",bold:true}` (tag `eat_welcome`) |
| 안내판 | `(107.5, 69.2, 95.2)` | text_display 4줄: 단계별 운동 (tag `eat_info`) |
| 제어판 기둥 | `(103,64..66,95)` `(111,64..66,95)` + 랜턴 | chiseled_stone_bricks |
| 제어판 버튼 | 받침 `(x,64,95)`, 커맨드 블록 `(x,65,95)`, 버튼 `(x,65,96)`, x = 104 시연 / 106 초기화 / 108 인벤토리 제거 / 110 난이도 (§8.2) | 받침은 전원을 내지 않는 블록만 사용(`redstone_block` 금지) |
| 난이도 표시 | `(107.5, 67.6, 95.5)` scale 1.2 | 현재 난이도와 목표 (tag `eat_difficulty_display`) |
| 스폰 | 블록 `(107, 64, 100)` → tp `(107.5, 64.0, 100.5) yaw −90 pitch 0` | – |

인트로 이동: 스폰 → `(114.5, 64, 100.5)` 게이트 → `(119.5, 64, 100.5)` 절벽 앞(`cliff_start`). 시작할 때가 아니라 절벽의 첫 세그먼트로 이동할 때 플레이어가 아직 광장(x < 118)에 있으면 실행한다.

### 9.7 1단계 절벽 `cliff` (스쿼트 5회)

**고지대 매스(highland)**: `x 120..191, y 64..83, z 91..109` base `deepslate_bricks` 단일 `fill`(27,360블록). 정상 표면 `y = 83`(서는 높이 84). 절벽 구간은 `x 120..143`.

**질감·장식**

| 요소 | 좌표 | 블록 |
|---|---|---|
| 서쪽 절벽면 | `x 120, y 64..83, z 91..109` | `cliff_face`, y ≤ 65는 `cliff_base` |
| 남/북 측면 | `z 91`·`z 109`, `x 120..143, y 64..83` | `cliff_face` |
| 회랑 내벽 (미리 질감) | `z 97`·`z 103`, `x 120..139, y 64..83` | `cliff_face` |
| 정상 표면 | `x 120..143, y 83, z 91..109` | `cliff_top` |
| 덩굴 커튼 | `x 119`, z ∈ {93,95,96,104,105,107}, y 83에서 아래로 길이 {7,10,5,9,6,11} | `vine[east=true]` |
| 매달린 랜턴 | 돌출 슬래브 `(119,76,94) (119,80,96) (119,72,106)` 바로 아래 `(119,75,94) (119,79,96) (119,71,106)` | `deepslate_brick_slab[type=top]` + `lantern[hanging=true]` |
| 단계 표지판 | `(118.5, 67.5, 97.5)` | text_display `1단계 · 절벽 — 스쿼트 5회` (yellow) |

**세그먼트 공식** (스쿼트 1회 = 1세그먼트, `k = 0..4`):

```text
xs = 120 + 4k        F = 64 + 4k        (F = 세그먼트 시작 시 발 높이)
```

세그먼트 k는 회랑 `z 98..102`를 깎아(carve, 하늘까지 개방) 다음을 만든다. 상대좌표 `(dx, dy)`는 `(xs+dx, F+dy)`.

| 열 | carve(air) 범위 | 계단/바닥 (z 99..101) | 난간 (z 98, 102) | 기타 |
|---|---|---|---|---|
| dx=0 | `y F+1 .. 83` | `(0,0)` `stone_brick_stairs[facing=east,half=bottom]` | `(0,1)` `cobblestone_wall[east=low,west=low,up=true]` | – |
| dx=1 | `y F+2 .. 83` | `(1,1)` 같은 계단 | `(1,2)` 난간 | – |
| dx=2 | `y F+2 .. 83` | `(2,1)` `polished_deepslate` 층계참 | `(2,2)` 난간 + `(2,3)` `lantern[hanging=false]` | 사다리 `(2,2)(2,3)` z=100 `ladder[facing=west]`, 덩굴 `(2,2)(2,3)` z=99·101 `vine[east=true]` |
| dx=3 | `y F+4 .. 83` (k=4는 생략) | (암반 그대로 = 사다리 지지·라이저) | `(3,4)` 난간 | – |

생성 순서: carve → 계단/층계참 → 난간 → 사다리 → 덩굴 → 랜턴(지지 블록 먼저 배치되어야 사다리·덩굴·랜턴이 떨어지지 않음). 생성 연출: 각 열마다 `block.stone.place` 사운드 + `happy_villager` 파티클.

세그먼트별 절대 좌표:

| k | xs | F | 계단 | 층계참 | 사다리 | 라이저 상면(도착) |
|---|---|---|---|---|---|---|
| 0 | 120 | 64 | (120,64) (121,65) | (122,65) | (122,66..67) | (123, 발 68) |
| 1 | 124 | 68 | (124,68) (125,69) | (126,69) | (126,70..71) | (127, 발 72) |
| 2 | 128 | 72 | (128,72) (129,73) | (130,73) | (130,74..75) | (131, 발 76) |
| 3 | 132 | 76 | (132,76) (133,77) | (134,77) | (134,78..79) | (135, 발 80) |
| 4 | 136 | 80 | (136,80) (137,81) | (138,81) | (138,82..83) | (139, 발 84 = 정상) |

**이동 웨이포인트** (블록 중앙 보정 후 tp 좌표, z = 100.5):

| # | 좌표 | 종류 | pitch | 연출 |
|---|---|---|---|---|
| W0 | `(xs−0.5, F)` | 시작(현재 위치) | 0 | – |
| W1 | `(xs+0.5, F+1)` | walk | −10 | 돌 발소리 |
| W2 | `(xs+1.5, F+2)` | walk | −10 | 돌 발소리 |
| W3 | `(xs+2.5, F+2)` | walk | **−20** | 층계참, 위를 올려다봄 |
| W4 | `(xs+2.5, F+4)` | climb | **−20** | 사다리 등반, `block.ladder.step` 0.5블록마다 |
| W5 | `(xs+3.5, F+4)` | hop (h=0.5) | 0 | 포물선 점프, 착지 `poof` 파티클 |

정상 도착(k=4 W5 = `(139.5, 84, 100.5)`) 후 클리어 시 `(142.5, 84, 100.5)` → `(143.5, 84.5, 100.5)`(다리 교대) 이동.

### 9.8 2단계 계곡 `valley` (플랭크 24초 = 12 tick)

**협곡**

| 요소 | 좌표 | 블록 |
|---|---|---|
| 협곡 굴착 | `x 144..167, y 56..83, z 92..108` | air (11,424블록) |
| 협곡 바닥 | `x 144..167, y 55, z 92..108` | `gorge_floor` |
| 양안 절벽면 | `x 143`·`x 168`, `y 56..83, z 92..108` | `gorge_wall` |
| 협곡 끝벽 | `z 91`·`z 109`, `x 144..167, y 56..83` | `gorge_wall` |
| 안개층 1 | `y 60`, `(x+z) % 3 == 0` | `blue_stained_glass` |
| 안개층 2 | `y 63`, `(3x+z) % 7 == 0` | `light_blue_stained_glass` |
| 바닥 영혼 랜턴 | `y 56`, x ∈ {146,150,154,158,162,166}, z ∈ {95,105} | `soul_lantern[hanging=false]` |
| 다리 교대(양안) | 서 `(143,84,99..101)` / 동 `(168,84,99..101)` + 난간 z 98·102 | `oak_slab[type=bottom]` + `spruce_fence[east=true,west=true]` |
| 낙하 방지망 | `x 144..167, y 82, z 99..101` | barrier |
| 표지판 | `(141.5, 87.2, 97.5)` | text_display `2단계 · 계곡 — 플랭크 24초` (aqua) |

**다리 세그먼트** (플랭크 tick 1회 = 2칸, `i = 1..12`):

```text
a = 144 + 2(i−1),  b = a + 1
x ∈ {a, b}:
  (x, 83, 98), (x, 83, 102)   stripped_spruce_log[axis=x]     # 하부 보
  (x, 84, 99..101)            oak_slab[type=bottom]            # 3폭 갑판 (발 높이 84.5)
  (x, 84, 98), (x, 84, 102)   spruce_fence[east=true,west=true] # 난간
i % 3 == 0 (i = 3, 6, 9, 12) 이면 x = b에 랜턴 기둥:
  (b, 85, 98/102) spruce_fence,  (b, 86, 98/102) lantern[hanging=false],
  (b, 82, 98/102) soul_lantern[hanging=true]                    # 보 아래 매달림
이동: 현재 위치 → (b + 0.5, 84.5, 100.5), 보간 간격 0.22블록/0.06s, pitch 5, block.wood.step
```

| i | 세그먼트 x | 이동 목표 x | 누적 유지 | 이벤트 |
|---|---|---|---|---|
| 1 | 144–145 | 145.5 | 2초 | – |
| 3 | 148–149 | 149.5 | 6초 | 랜턴 기둥 |
| 6 | 154–155 | 155.5 | 12초 | 랜턴 기둥 + **다이아 1** |
| 9 | 160–161 | 161.5 | 18초 | 랜턴 기둥 |
| 12 | 166–167 | 167.5 | 24초 | 랜턴 기둥 + **다이아 2**, 클리어 |

생성 연출: `block.wood.place` + `block{block_state:{Name:"minecraft:oak_planks"}}` 파티클. 클리어 이동: `(168.5, 84.5, 100.5)` → `(171.5, 84, 100.5)`.

### 9.9 3단계 돌벽 `wall` (푸시업 5회)

| 요소 | 좌표 | 블록 |
|---|---|---|
| 맞은편 기슭 표면 | `x 168..173, y 83, z 91..109` | `far_bank_top` |
| 접근로 | `x 168..173, y 83, z 99..101` | `plaza_floor` |
| 성벽 본체 | `x 174..176, y 84..93, z 91..109` (두께 3) | `castle_wall` |
| 총안(크레넬) | `x 174..176, y 94`, `z % 2 == 1` | stone_bricks |
| 탑 2기 | `x 173..177, y 84..97, z 91..93` / `z 107..109` | `castle_wall` |
| 탑 상부 메를론 | y 98, (x,z) ∈ {(173,91),(177,91),(173,93),(177,93),(173,107),(177,107),(173,109),(177,109)} | stone_brick_wall |
| 통로 예정 블록 | `x 174..176, y 84..86, z 99..101` (27블록) | **stone_bricks**(균열 대비를 위해 단색) |
| 쐐기돌 | `(174, 87, 100)` | chiseled_stone_bricks |
| 화살구멍 | `(174,90,96) (174,90,104)` | iron_bars |
| 게이트 랜턴 기둥 | `(173,84,97) (173,84,103)` 2단 + y 86 랜턴 | stone_brick_wall + lantern |
| 표지판 | `(171.5, 88.5, 97.5)` | text_display `3단계 · 돌벽 — 푸시업 5회` (red) |

**푸시업 1회마다 단계별 균열/파괴** (각 [x,z] 열은 y 84..86 세 칸 전체):

| rep | 파괴(air) | 균열(`cracked_stone_bricks`) | 플레이어 이동 목표 |
|---|---|---|---|
| (시작) | – | – | `(171.5, 84, 100.5)` |
| 1 | (174,100) | (174,99) (174,101) | `(172.5, 84, 100.5)` |
| 2 | (174,99) (174,101) | x=175 3열 | `(173.5, 84, 100.5)` |
| 3 | (175,100) | – | `(174.5, 84, 100.5)` |
| 4 | (175,99) (175,101) | x=176 3열 | `(175.5, 84, 100.5)` |
| 5 | x=176 3열 → **통로 개통** | – | `(176.5, 84, 100.5)` → 보물 창고 |

파괴 블록마다(`destroy` 모드는 아이템이 떨어지므로 쓰지 않음):

```text
setblock X Y Z minecraft:air
execute at GuiltyDagger run particle minecraft:block{block_state:{Name:"minecraft:stone_bricks"}} X+0.5 Y+0.5 Z+0.5 0.3 0.3 0.3 0.15 25 force
execute at GuiltyDagger run playsound minecraft:block.stone.break block GuiltyDagger ~ ~ ~ 1.0 0.9
```

균열 블록에는 `block.stone.hit` 사운드. 이동 목표는 열린 구간까지만이며 보간 간격 0.25블록.

### 9.10 보물 창고 (`vault`, 실시간 적립 + `cleared`)

| 요소 | 좌표 | 블록/엔티티 |
|---|---|---|
| 외피 | `x 177..191, y 84..92, z 93..107` | stone_bricks (내부 air `x 178..190, y 84..91, z 94..106`) |
| 바닥 | `x 178..190, y 83, z 94..106` | 체커 `(x+z)%2`: polished_andesite / smooth_stone |
| 기둥 장식 | x ∈ {180,183,186,189}, z ∈ {93,107}, y 84..91 | chiseled_stone_bricks |
| 천창 | `x 182..186, y 92, z 98..102` | glass |
| 아치 입구 | 개구부 `x 177, y 84..87, z 99..101` + `(177,87,99)` `[facing=north,half=top]`, `(177,87,101)` `[facing=south,half=top]` 계단 + 쐐기돌 `(177,88,100)` | stone_brick_stairs / chiseled |
| 석탄 적재 | 슬롯 i → `(180 + i%5, 84 + i//5, 95)`, 받침 `x 180..184, y 83, z 95` polished_deepslate | coal_block |
| 철 적재 | 슬롯 i → `(180 + i%5, 84 + i//5, 105)`, 받침 smooth_stone | iron_block |
| 다이아 제단 | 받침 `(188, 84, 99..101)` quartz_pillar, 슬롯 i → `(188, 85 + i//3, 99 + i%3)` | diamond_block |
| 상자 | 석탄 `(186,84,95)` `chest[facing=south]`, 철 `(186,84,105)` `chest[facing=north]`, 다이아 `(189,84,100)` `chest[facing=west]` | `item replace block X Y Z container.0 with <item> <n>` |
| 아이템 액자 | `(190,87,98)` 석탄, `(190,87,100)` 다이아, `(190,87,102)` 철 — `Facing:4b`(서향, x=191 벽에 부착) | item_frame `Fixed:1b` |
| 매달린 랜턴 | `(180,91,97) (180,91,103) (188,91,97) (188,91,103)` | `lantern[hanging=true]` (지붕 y 92 아래) |
| 금 장식 | 바닥 네 모서리 `(178/190, 83, 94/106)` | gold_block |
| 구역 라벨 | 석탄 `(182.5,87.0,95.5)`, 철 `(182.5,87.0,105.5)`, 다이아 `(188.5,88.0,100.5)` | text_display |
| 실시간 카운터 | `(184.5, 89.5, 100.5)` scale 1.4, tag `eat_treasure_counter` | text_display (§11.5) |
| 클리어 폭죽 | `(184.5,94,100.5) (180.5,94,96.5) (188.5,94,104.5)` (천창 너머) | firework_rocket |
| 최종 위치 | `(184.5, 84, 100.5)` yaw −90 | – |

벽→창고 이동: `(176.5,84,100.5)` → `(177.5,84,100.5)` → `(184.5,84,100.5)`.

---

## 10. 이동 연출 (Motion Controller)

### 10.1 보간 규칙

```text
입력: 블록 웨이포인트 목록 [(x, y, z, kind, pitch, hop_height)]
변환: P = (x + 0.5, y, z + 0.5)
구간 P_a → P_b:
  step_len = walk 0.25 | climb 0.2 | bridge 0.22 (블록)
  n = max(1, ceil(|P_b − P_a| / step_len))          (hop은 hop_steps = 10 고정)
  for j in 1..n:  u = j / n
     pos = P_a + (P_b − P_a)·u
     hop이면  pos.y += 4·h·u·(1 − u)               (포물선, h = 0.5)
     pitch = lerp(pitch_a, pitch_b, u),  yaw = −90
     RCON: tp GuiltyDagger {x:.3f} {y:.3f} {z:.3f} -90.0 {pitch:.1f}
     sleep(step_interval_sec = 0.06)   # backlog ≥ 2 이면 0.03
  누적 이동 ≥ 1.0블록마다 발소리 (+ climb은 0.5블록마다 ladder.step)
  hop 착지 시 poof 파티클
```

- 사운드/파티클은 항상 `execute at GuiltyDagger run ...` 형식(§11.4).
- 플레이어 오프라인(`No entity was found`)이면 이동을 건너뛰고 `checkpoint`(마지막 목표 좌표)만 갱신, 재접속 감지 시 checkpoint로 tp.
- 텔레포트 간 중력에 의한 미세 낙하는 0.06s 간격과 블록 위 최종 정지로 무시 가능하며, `fallDamage false` + resistance 255 + 안전망으로 안전을 보장한다.

### 10.2 발소리·파티클

| 구간 | 사운드 | 파티클 |
|---|---|---|
| 계단/석재 | `block.stone.step` (vol 0.6) | `block{block_state:{Name:"minecraft:stone_bricks"}}` 4개 |
| 사다리 | `block.ladder.step` | – |
| 다리 | `block.wood.step` | `block{...oak_planks}` |
| 착지 | – | `poof` 8개 |

---

## 11. HUD와 Spigot 26.3 SNBT 문법

### 11.1 필수 문법 규칙

1. `/title`, `/bossbar`, `/tellraw`, `text_display`의 텍스트는 **1.21.5+ 인라인 SNBT 컴포넌트**: `{text:"...",color:"gold",bold:true}`. 키는 따옴표 없이, 문자열 값은 `"..."`, 불리언은 `true/false`.
2. **금지**: `{"text":"..."}` JSON 겹따옴표 문법, 텍스트를 다시 문자열로 감싼 `'{"text":...}'`.
3. `/title`은 `times` → **`subtitle` 먼저** → `title` 나중.
4. `/playsound`, `/particle`은 `execute at GuiltyDagger run ...`.
5. 데이터 컴포넌트 키처럼 네임스페이스(콜론)가 들어간 **NBT 키**(`"minecraft:fireworks"`)는 SNBT 규칙상 따옴표가 필요하다. 이는 텍스트 컴포넌트 규칙과 별개다.

### 11.2 `snbt_hud` 문자열 규칙

```text
snbt_str(s):  "\"" + escape(s) + "\""
escape: \ → \\,  " → \",  개행 → \n,  (escape_non_ascii=true면) 비ASCII BMP 문자 → \uXXXX, 그 외 → \UXXXXXXXX
component(text, color=None, bold=None, italic=None, extra=None)
  → {text:"…",color:"gold",bold:true,extra:[{…},{…}]}   (None 키는 생략, 키 순서 고정: text,color,bold,italic,extra)
```

`escape_non_ascii=true`(기본)이면 RCON 패킷이 순수 ASCII가 되어 서버 측 문자셋 문제를 피한다(1.21.5+ SNBT는 `\u` 이스케이프 지원). 문제가 있으면 `rcon.escape_non_ascii=false`로 UTF-8 원문 전송.

### 11.3 HUD 명령 템플릿

```text
# 진행 보스바 (시작/전환 시)
bossbar remove adventure:progress
bossbar add adventure:progress {text:"1단계 절벽 · 스쿼트 0/5",color:"gold",bold:true}
bossbar set adventure:progress color yellow
bossbar set adventure:progress style progress            # valley: notched_12
bossbar set adventure:progress max 5                     # valley: goal/2 (tick 수)
bossbar set adventure:progress value 0
bossbar set adventure:progress players GuiltyDagger
bossbar set adventure:progress visible true

# 유효 동작
title GuiltyDagger actionbar {text:"✔ 스쿼트 3/5 · 점수 92 · 석탄 +1",color:"green"}
execute at GuiltyDagger run playsound minecraft:entity.experience_orb.pickup master GuiltyDagger ~ ~ ~ 0.8 1.2

# 불인정 (교정 메시지)
tellraw GuiltyDagger [{text:"[자세 교정] ",color:"red",bold:true},{text:"무릎을 100도 이하로 더 깊게 굽혀주세요",color:"yellow"},{text:" (최저 120°)",color:"gray"}]
title GuiltyDagger actionbar {text:"✖ 불인정 · 무릎을 100도 이하로 더 깊게 굽혀주세요",color:"red"}
execute at GuiltyDagger run playsound minecraft:block.note_block.bass master GuiltyDagger ~ ~ ~ 1 0.6

# 스테이지 클리어
title GuiltyDagger times 10 50 15
title GuiltyDagger subtitle {text:"다음: 2단계 계곡 · 플랭크 24초",color:"aqua"}
title GuiltyDagger title {text:"1단계 클리어!",color:"gold",bold:true}
```

| 스테이지 | 진행 보스바 color / style | 이름 예시 |
|---|---|---|
| cliff | yellow / progress | `1단계 절벽 · 스쿼트 3/5` |
| valley | green / notched_12 | `2단계 계곡 · 플랭크 10/24초` |
| wall | red / progress | `3단계 돌벽 · 푸시업 2/5` |
| cleared | purple / progress (100%) | `코스 클리어! 석탄 5 · 철 5 · 다이아 2` |

### 11.4 사운드·파티클 형식

```text
execute at GuiltyDagger run playsound <sound> <source> GuiltyDagger ~ ~ ~ <volume> <pitch>
execute at GuiltyDagger run particle <particle> <x y z | ~ ~ ~> <dx dy dz> <speed> <count> [normal|force]
```

블록 파티클은 1.20.5+ 문법 `minecraft:block{block_state:{Name:"minecraft:stone_bricks"}}`를 사용한다.

### 11.5 text_display 생성·갱신

```text
summon minecraft:text_display 184.5 89.5 100.5 {Tags:["eat","eat_treasure_counter"],billboard:"center",alignment:"center",line_width:240,shadow:1b,background:1342177280,transformation:{left_rotation:[0f,0f,0f,1f],right_rotation:[0f,0f,0f,1f],translation:[0f,0f,0f],scale:[1.4f,1.4f,1.4f]},text:{text:"보물 창고\n",color:"gold",bold:true,extra:[{text:"석탄 0  ",color:"dark_gray"},{text:"철 0  ",color:"white"},{text:"다이아 0",color:"aqua"}]}}

data modify entity @e[type=text_display,tag=eat_treasure_counter,limit=1] text set value {text:"보물 창고\n",color:"gold",bold:true,extra:[{text:"석탄 3  ",color:"dark_gray"},{text:"철 0  ",color:"white"},{text:"다이아 0",color:"aqua"}]}
```

`background:1342177280` = `0x50000000`(반투명 검정). 모든 표지판은 `Tags:["eat", "<개별 tag>"]`를 달아 재빌드 시 일괄 삭제한다.

---

## 12. RCON 클라이언트와 RaspberryJuice

### 12.1 Source RCON 프로토콜 (`twin/rcon_client.py`, 외부 라이브러리 미사용)

```text
packet = int32_le(length) + int32_le(request_id) + int32_le(type) + body(bytes) + b"\x00\x00"
length = 4 + 4 + len(body) + 2
type: 3 = LOGIN, 2 = COMMAND, 0 = RESPONSE_VALUE
로그인 응답 request_id == −1 → 인증 실패 (RconAuthError)
```

- 접속: `127.0.0.1:25575`, timeout 5s, **비밀번호 = `os.environ["FIT_RCON_PASSWORD"]`가 있으면 최우선, 없으면 `settings.rcon.password`(기본 `fitquest1234`)**.
- `threading.Lock`으로 명령 직렬화(워커·제어판 폴러·접속 확인 스레드 공유).
- 명령 바이트 길이 > `max_command_bytes=1400`이면 전송 전 `ValueError`(분할은 호출자 책임; text_display는 간결하게 유지).
- 소켓 오류 시 `reconnect_attempts=5`회, `reconnect_backoff_sec=1.0` 간격 재연결 후 1회 재전송.
- `command(cmd) -> str`는 응답 문자열을 반환하고, `check(cmd)`는 `error_markers`가 포함되면 `RconCommandError`(단 `benign_markers` 포함 시 정상 처리) — 예: 이미 같은 블록인 setblock의 `Could not set the block`.
- `--dry-rcon` 모드: 실제 전송 없이 명령을 로그/리스트에 기록(테스트·리허설용).

### 12.2 RaspberryJuice (보조 연결)

- `mcpi.minecraft.Minecraft.create("127.0.0.1", 4711)`로 시작 시 1회 연결 시도 → 성공하면 `mc.postToChat("[twin] connected")`와 `world.getPlayerIds` 헬스체크만 수행.
- 블록/상태/엔티티/이동/HUD/보상은 **전부 RCON 단일 경로**. RaspberryJuice는 Spigot 26.3의 현대 블록 상태·엔티티를 다루지 못할 수 있으므로 실패해도 무시(`fail_silently=true`).
- `location: ABSOLUTE`이므로 디버깅 시 조회한 좌표가 RCON 좌표와 같다.

---

## 13. 모듈 인터페이스 명세

### 13.1 공통

```python
# 모든 엔트리포인트: --config 경로 인자 (기본 config/settings.json)
def load_settings(path: str) -> dict          # 각 패키지에 동일 구현 (device/twin 독립 배포를 위해 중복 허용)
def now_iso() -> str                           # datetime.now().astimezone().isoformat(timespec="milliseconds")
```

### 13.2 device

```python
# device/pose_analyzer.py
@dataclass
class ExerciseEvent:
    exercise: str; event_type: str; count: int; hold_sec: float; valid: bool; score: int
    rep_duration_sec: float; feedback_code: str; feedback_ko: str
    angles: dict[str, float]; timestamp: str
    def to_payload(self) -> dict                # §5.4 스키마 그대로

@dataclass
class FrameAngles:
    knee: float; elbow: float; body_line: float
    incline_body: float; incline_torso: float; side: str; visible: bool

class AngleMedianFilter:                        # 최근 window 프레임 중앙값 (EMA 앞단)
    def __init__(self, window: int); def update(self, raw: dict) -> dict; def reset(self)

class AngleSmoother:                            # EMA
    def __init__(self, alpha: float); def update(self, raw: dict) -> dict; def reset(self)

class SideSelector:
    def __init__(self, margin: float, min_mean_vis: float)
    def select(self, landmarks, locked: bool = False) -> tuple[str | None, float]   # ("left"/"right"/None, mean_vis)

def compute_angles(landmarks, side: str, width: int, height: int) -> FrameAngles

class SquatFSM / PushupFSM / PlankFSM:
    def __init__(self, cfg: dict, tolerance_deg: float, feedback: dict)
    def update(self, a: FrameAngles, t: float) -> ExerciseEvent | None   # t = monotonic 초
    def reset(self)

class PoseEstimator:                            # mediapipe 지연 import
    def __init__(self, model_path: str, pose_cfg: dict)
    def detect(self, bgr_frame, timestamp_ms: int) -> list | None        # 33 landmarks
    def close(self)

class PoseAnalyzer:                             # 측면선택+각도+중앙값+EMA+FSM 묶음
    def __init__(self, settings: dict)
    def set_mode(self, exercise: str)           # "squat"|"plank"|"pushup"|"none", 카운터 초기화
    def reset(self)
    def process_landmarks(self, landmarks, w: int, h: int, t: float) -> ExerciseEvent | None
    def process_angles(self, a: FrameAngles, t: float) -> ExerciseEvent | None   # 테스트용 진입점

# device/tas_client.py
class TasClient:
    def __init__(self, host="127.0.0.1", port=3105, ctname="exercise", con_mode="dict",
                 ensure_ascii=True, queue_max=100, backoff=(1, 2, 4, 8))
    @staticmethod
    def encode_frame(ctname: str, payload: dict, con_mode: str, ensure_ascii: bool) -> bytes
    def send(self, payload: dict) -> bool       # 실패 시 큐 적재 후 False
    def flush(self) -> int
    def close(self)

# device/stage_sync.py
class StageSync(threading.Thread):
    def __init__(self, settings: dict, on_change: Callable[[str, dict], None])
    expected_exercise: str                       # 최신 값 (thread-safe property)
    last_status: dict | None
    def run(self); def stop(self)
def parse_con(con) -> dict                       # §5.8

# device/exercise_device.py
def main(argv=None) -> int                       # CLI §6.11
```

### 13.3 twin

```python
# twin/rcon_client.py
class RconError(Exception); class RconAuthError(RconError); class RconCommandError(RconError)
def resolve_password(settings: dict) -> str      # env FIT_RCON_PASSWORD 최우선
def encode_packet(req_id: int, ptype: int, body: str) -> bytes
def decode_packet(data: bytes) -> tuple[int, int, str]
class RconClient:
    def __init__(self, host, port, password, timeout=5.0, error_markers=(), benign_markers=(),
                 escape_non_ascii=True, max_command_bytes=1400, dry_run=False)
    def connect(self); def close(self)
    def command(self, cmd: str) -> str
    def check(self, cmd: str) -> str             # error_markers → RconCommandError
    def run_many(self, cmds: Iterable[str], delay: float = 0.0) -> list[str]
    sent: list[str]                              # dry_run 기록

# twin/snbt_hud.py  (순수 함수)
def snbt_escape(s: str, non_ascii: bool = True) -> str
def snbt_str(s: str, non_ascii: bool = True) -> str
def component(text, color=None, bold=None, italic=None, extra=None) -> str
def component_list(parts: list[str]) -> str
def title_cmds(player, title, subtitle=None, times=(10, 50, 15)) -> list[str]   # subtitle → title 순서 보장
def actionbar_cmd(player, comp) -> str
def tellraw_cmd(player, comp_or_list) -> str
def bossbar_create_cmds(bar_id, name_comp, color, style, max_v, value, player) -> list[str]
def bossbar_update_cmds(bar_id, name_comp=None, value=None, max_v=None, color=None) -> list[str]
def bossbar_remove_cmd(bar_id) -> str
def playsound_cmd(player, sound, source="master", volume=1.0, pitch=1.0) -> str  # execute at ... run
def particle_cmd(player, particle, pos="~ ~ ~", delta=(0,0,0), speed=0.0, count=1, mode="normal") -> str
def text_display_summon_cmd(pos, tags, comp, scale=1.0, billboard="center", background=1342177280) -> str
def text_display_update_cmd(tag, comp) -> str
def block_center(x, y, z) -> tuple[float, float, float]      # (x+0.5, y, z+0.5)

# twin/motion_controller.py
@dataclass
class Waypoint: x: float; y: float; z: float; kind: str = "walk"; pitch: float = 0.0; hop_height: float = 0.0
class MotionController:
    def __init__(self, rcon, settings: dict)
    position: tuple[float, float, float]         # 현재 tp 좌표 (checkpoint)
    def teleport(self, wp: Waypoint)
    def move_path(self, path: list[Waypoint], step_interval: float | None = None, sound: str = "stone")
    @staticmethod
    def interpolate(a: Waypoint, b: Waypoint, step_len: float, hop_steps: int) -> list[tuple]   # 순수, 테스트 대상

# twin/course_builder.py
class CourseBuilder:
    def __init__(self, rcon, settings: dict)
    @staticmethod
    def palette_pick(x, y, z, palette: list) -> str
    @staticmethod
    def split_fill(frm, to, max_blocks=32768) -> list[tuple]    # 순수, 테스트 대상
    def prepare_terrain(self); def build_safety_nets(self); def build_plaza(self)
    def build_cliff(self); def build_valley(self); def build_wall(self); def build_vault(self)
    def build_all(self, reset: bool = True)      # §9 순서, forceload 포함
    def cliff_segment_cmds(self, k: int) -> list[str]          # 순수
    def cliff_segment_path(self, k: int) -> list[Waypoint]
    def bridge_segment_cmds(self, i: int) -> list[str]
    def bridge_segment_target(self, i: int) -> Waypoint
    def wall_rep_cmds(self, rep: int) -> list[str]
    def wall_rep_target(self, rep: int) -> Waypoint
    def control_panel_cmds(self) -> list[str]                  # clear_box 정리 → 기둥 → 버튼 4개
    def vault_add_cmds(self, kind: str, index: int, total: int) -> list[str]   # 블록 적재 + 상자 갱신
    def treasure_counter_cmd(self, rewards: dict) -> str
    def fireworks_cmds(self) -> list[str]

# twin/game_engine.py  (순수)
@dataclass
class Effect: kind: str; data: dict   # kind ∈ build_segment, move_segment, give,
                                      # vault_add, hud_valid, hud_invalid, hud_hint,
                                      # stage_clear, transition, course_clear, status
class GameEngine:
    def __init__(self, settings: dict)
    stage: str; progress: float; goal: float; segment_index: int
    rewards: dict[str, int]; difficulty: str; tolerance_deg: float
    def start(self) -> list[Effect]              # 초기 보스바/광장 복귀/status
    def handle_event(self, payload: dict, ri: str | None = None) -> list[Effect]
    def snapshot(self) -> dict                   # §5.5 status payload

# twin/mobius_twin.py
def parse_con(con) -> dict
class MobiusHttp:
    def ensure_container(self, rn: str) -> bool
    def recreate_subscription(self) -> bool
    def post_status(self, status: dict) -> bool
    def get_latest(self, path: str) -> dict | None
class EffectExecutor:                            # Effect → course_builder/motion/hud/rcon 호출
    def execute(self, effects: list[Effect])
class TwinApp:
    def run(self)                                # MQTT loop + worker + panel poller
def main(argv=None) -> int                       # --config --rebuild --no-build --dry-rcon
```

### 13.4 `tools/mock_exercise_sender.py`

```text
python tools/mock_exercise_sender.py --mode http|tas --scenario <name> [--interval 1.0]
  --mode http : PC에서 Mobius /exercise에 직접 CIN POST (Pi 없이 트윈 검증)
  --mode tas  : Pi에서 &Cube TAS(3105)로 송신 (&Cube 경로 검증)
scenarios:
  full            스쿼트 5 → 플랭크 tick 12 → 푸시업 5 (stage_sync 없이 순서대로)
  plank_sag       스쿼트 5 (계곡 진입) → 플랭크 tick 3 → PLANK_SAG 3회
  mismatch        cliff 단계에서 pushup 이벤트 (무시 확인)
  string_con      con을 JSON 문자열로 송신 (파서 호환 확인)
```

---

## 14. 테스트 계획

PC에서 `pytest -q` (MediaPipe·RCON 서버·Mobius 불필요).

| 파일 | 케이스 |
|---|---|
| `tests/test_pose_analyzer.py` | 각도 공식(직각=90°, 일직선=180°) / 중앙값 필터가 1프레임 튐 제거 / EMA 수렴 / 측면 선택 + 히스테리시스 / 하강 중 측면 잠금 / 필수 관절 가림 = NO_POSE / 스쿼트 정상(170→90→170 = valid, duration) / 스쿼트 얕음(170→120→170 = SQUAT_DEPTH) / 흔들림(170→140→170 = 이벤트 없음) / `min_rep_sec` 미만 폐기(스쿼트 0.6초, 푸시업 0.8초) / 연속 확인 프레임·쿨다운으로 푸시업 이중 카운트 방지 / tolerance 5°면 104° 유효 / 푸시업 정상 / 몸통 155°=BODY_LINE / 팔꿈치 110°=INCOMPLETE_REP / BODY_LINE 우선순위 / 서있는 팔굽힘 무시(incline) / 플랭크 2초마다 tick, hold_sec 누적 / 붕괴 1.5초 → PLANK_SAG, 3초마다 반복 / 서 있으면 누적 안 함 / payload 스키마 키·타입 일치 / 피드백 문구 정확 렌더링 |
| `tests/test_game_engine.py` | 스테이지 진행 cliff→valley→wall→cleared / 보상 합계(석탄5, 다이아2, 철5) / 다이아는 12초·24초에만 / 느린 반복·연속 불인정에도 목표 유지 / 운동 불일치 무시 / ri 중복 무시 / snapshot이 §5.5 스키마와 일치 / parse_con(dict, 문자열, 이중 문자열, bytes, 잘못된 값) |
| `tests/test_snbt_and_rcon.py` | `component()` 출력에 `"text":` 패턴 없음, `{text:"…"` 형태 / 따옴표·역슬래시·개행·한글 이스케이프(`\uD53C` 등) / `title_cmds` 순서 = times, subtitle, title / playsound·particle이 `execute at GuiltyDagger run`으로 시작 / `block_center(119,64,100) == (119.5,64,100.5)` / 웨이포인트 보간 첫·끝점과 포물선 최고점(+h) / `split_fill` 각 조각 ≤ 32768, 합집합 = 원 부피 / `palette_pick` 결정성 / RCON encode/decode 왕복 / 로컬 가짜 RCON 서버 스레드로 로그인 성공·실패(−1)·명령 응답 / `resolve_password`: env 설정 시 env, 미설정 시 `fitquest1234` / 1400바이트 초과 거부 / cliff 세그먼트 k=0 명령에 `stone_brick_stairs[facing=east,half=bottom]`, `ladder[facing=west]` 포함 |

통합 리허설: `python -m twin.mobius_twin --dry-rcon` + `tools/mock_exercise_sender.py --mode http --scenario full` → 생성된 명령 로그와 `/exercise_status` CIN 흐름 확인.

---

## 15. 실행 절차 (Runbook)

```mermaid
flowchart TD
    A["PC: MySQL + Mobius 실행 (7579)"] --> B["PC: Mosquitto 실행 (1883)"]
    B --> C["PC: Spigot 26.3 실행, GuiltyDagger 접속"]
    C --> D["PC: scripts/start_pc_stack.ps1 -Rebuild · (컨테이너·구독·코스 빌드·초기 status)"]
    D --> E["Pi: cd nCube-Thyme-Nodejs-2.3.3; node thyme.js · 'TCP Server ... for TAS is listening on port 3105'"]
    E --> F["Pi: .venv/bin/python -m device.exercise_device"]
    F --> G["운동 시작: 스테이지 자동 동기화 (AUTO)"]
```

1. **최초 1회** PC에서 `scripts/deploy_to_pi.ps1` 실행(코드·설정 배포, venv, 모델).
2. PC: Mobius·Mosquitto·Spigot을 강의 절차대로 실행하고 게임 클라이언트로 `localhost` 접속(F5로 3인칭 권장).
3. PC: `$env:FIT_RCON_PASSWORD` 설정 후 `scripts/start_pc_stack.ps1 -Rebuild`. 로그 `[SUB] created`, `[BUILD] done`, `[STATUS] cliff/squat` 확인.
4. Pi: `node thyme.js`(AE `SOPHIE_DEMO` 등록, 컨테이너 생성) → `python -m device.exercise_device`.
5. 카메라를 **몸 측면**에 두고 전신이 보이게 선다. 스쿼트 → 플랭크 → 푸시업 순으로 진행(자동 전환).
6. 종료: Pi `q`, PC `Ctrl+C`(MQTT 해제, 보스바 제거).

---

## 16. 오류 처리·보안·한계

### 16.1 오류 처리

| 상황 | 대응 |
|---|---|
| &Cube 미실행 | TasClient 큐 적재(최대 100), 백오프 재연결, 오버레이 `TAS OFFLINE` |
| Mobius 일시 불통 | 트윈 상태 POST 실패 로그 후 다음 이벤트에서 최신 스냅샷 재전송(상태는 누적값이므로 유실 영향 없음); stage_sync는 마지막 값 유지 |
| MQTT 단절 | paho 자동 재연결(1~30초) + `/exercise/la` 폴링 대체, `ri` 디듀프 |
| 알림 `con` 형식 불일치 | `parse_con` 실패 시 폐기 + 원문 로그 |
| RCON 인증 실패 | 즉시 종료하고 환경변수/서버 비밀번호 확인 메시지 |
| RCON 끊김 | 5회 재연결 후 실패 시 이벤트 처리 일시 중단, 큐 보존 |
| 플레이어 오프라인 | 이동 생략, checkpoint 유지, 재접속 시 복귀 tp |
| 미로드 청크 | forceload로 예방, 응답 `That position is not loaded` 시 forceload 재실행 후 재시도 |
| gamerule 이름 불일치 | `gamerule_fallbacks`로 재시도 |
| 세계 지형(바다·산) | 지형 준비 단계에서 영역 전체를 비우고 기초를 다시 깔기 때문에 무관. 영역 바깥 물이 흘러드는 경우를 피하려면 평지 근처를 권장 |

### 16.2 보안

- RCON 비밀번호는 **`FIT_RCON_PASSWORD` 환경변수가 최우선**이며, settings.json의 `fitquest1234`는 로컬 실습용 기본값일 뿐이다. 실제 비밀번호를 settings에 커밋하지 않고 환경변수로 덮어쓰는 구조를 유지한다.
- RCON은 `127.0.0.1`에서만 사용(트윈과 서버가 같은 PC). 25575 포트를 외부에 개방하지 않는다.
- Mobius는 실습 환경상 인증이 없으므로 LAN(192.168.75.0/24) 안에서만 운용한다.

### 16.3 한계 (계획서 기재 사항 포함)

- 측면 전신 촬영이 필요하며 조명·가림에 따라 인식률이 떨어진다. 1인만 인식한다.
- 고정 각도 임계값을 쓰므로 체형에 따라 오판할 수 있다(`tolerance_deg`로 완화 가능). 전문가 자세 평가를 대신하지 못한다.
- Pi → &Cube → Mobius → MQTT → RCON 경로로 동작과 화면 반영 사이에 짧은(수백 ms) 지연이 있고, 이동 연출(세그먼트당 약 1~2초)이 추가된다.
- 텔레포트 기반 이동이므로 클라이언트 화면이 미세하게 끊겨 보일 수 있다(0.06s 간격으로 완화).
- RaspberryJuice는 최신 블록 상태를 지원하지 않을 수 있어 보조 헬스체크로만 쓴다.

---

## 17. 부록: 명령 예시 모음

```text
# 지형 준비 (분할 예시: x 26칸씩)
fill 96 64 88 121 110 112 minecraft:air
fill 122 64 88 147 110 112 minecraft:air
fill 148 64 88 173 110 112 minecraft:air
fill 174 64 88 199 110 112 minecraft:air
fill 96 55 88 199 62 112 minecraft:stone
fill 96 63 88 199 63 112 minecraft:grass_block
fill 96 54 88 199 54 112 minecraft:barrier
fill 120 64 91 191 83 109 minecraft:deepslate_bricks
fill 144 56 92 167 83 108 minecraft:air
fill 144 82 99 167 82 101 minecraft:barrier

# 절벽 세그먼트 k=0 (xs=120, F=64)
fill 120 65 98 120 83 102 minecraft:air
fill 121 66 98 121 83 102 minecraft:air
fill 122 66 98 122 83 102 minecraft:air
fill 123 68 98 123 83 102 minecraft:air
fill 120 64 99 120 64 101 minecraft:stone_brick_stairs[facing=east,half=bottom]
fill 121 65 99 121 65 101 minecraft:stone_brick_stairs[facing=east,half=bottom]
fill 122 65 99 122 65 101 minecraft:polished_deepslate
setblock 120 65 98 minecraft:cobblestone_wall[east=low,west=low,up=true]
setblock 120 65 102 minecraft:cobblestone_wall[east=low,west=low,up=true]
setblock 121 66 98 minecraft:cobblestone_wall[east=low,west=low,up=true]
setblock 121 66 102 minecraft:cobblestone_wall[east=low,west=low,up=true]
setblock 122 66 98 minecraft:cobblestone_wall[east=low,west=low,up=true]
setblock 122 66 102 minecraft:cobblestone_wall[east=low,west=low,up=true]
setblock 123 68 98 minecraft:cobblestone_wall[east=low,west=low,up=true]
setblock 123 68 102 minecraft:cobblestone_wall[east=low,west=low,up=true]
setblock 122 66 100 minecraft:ladder[facing=west]
setblock 122 67 100 minecraft:ladder[facing=west]
setblock 122 66 99 minecraft:vine[east=true]
setblock 122 67 99 minecraft:vine[east=true]
setblock 122 66 101 minecraft:vine[east=true]
setblock 122 67 101 minecraft:vine[east=true]
setblock 122 67 98 minecraft:lantern[hanging=false]
setblock 122 67 102 minecraft:lantern[hanging=false]
give GuiltyDagger minecraft:coal 1
setblock 180 84 95 minecraft:coal_block
item replace block 186 84 95 container.0 with minecraft:coal 1

# 이동 (W0 → W1 일부)
tp GuiltyDagger 119.500 64.000 100.500 -90.0 0.0
tp GuiltyDagger 119.667 64.167 100.500 -90.0 -1.7
execute at GuiltyDagger run playsound minecraft:block.stone.step player GuiltyDagger ~ ~ ~ 0.6 1.0

# 다리 tick i=6 (a=154, b=155, 랜턴 기둥 + 다이아)
fill 154 83 98 155 83 98 minecraft:stripped_spruce_log[axis=x]
fill 154 83 102 155 83 102 minecraft:stripped_spruce_log[axis=x]
fill 154 84 99 155 84 101 minecraft:oak_slab[type=bottom]
fill 154 84 98 155 84 98 minecraft:spruce_fence[east=true,west=true]
fill 154 84 102 155 84 102 minecraft:spruce_fence[east=true,west=true]
setblock 155 85 98 minecraft:spruce_fence
setblock 155 86 98 minecraft:lantern[hanging=false]
setblock 155 82 98 minecraft:soul_lantern[hanging=true]
give GuiltyDagger minecraft:diamond 1
setblock 188 85 99 minecraft:diamond_block

# 돌벽 rep 1
setblock 174 84 100 minecraft:air
setblock 174 85 100 minecraft:air
setblock 174 86 100 minecraft:air
fill 174 84 99 174 86 99 minecraft:cracked_stone_bricks
fill 174 84 101 174 86 101 minecraft:cracked_stone_bricks
execute at GuiltyDagger run particle minecraft:block{block_state:{Name:"minecraft:stone_bricks"}} 174.5 85.5 100.5 0.3 0.6 0.3 0.15 40 force
execute at GuiltyDagger run playsound minecraft:block.stone.break block GuiltyDagger ~ ~ ~ 1.0 0.9
give GuiltyDagger minecraft:iron_ingot 1

# 아이템 액자 / 폭죽
summon minecraft:item_frame 190 87 98 {Facing:4b,Fixed:1b,Invulnerable:1b,Tags:["eat","eat_frame"],Item:{id:"minecraft:coal",count:1}}
summon minecraft:firework_rocket 184.5 94 100.5 {LifeTime:30,FireworksItem:{id:"minecraft:firework_rocket",count:1,components:{"minecraft:fireworks":{flight_duration:1b,explosions:[{shape:"large_ball",colors:[I;16766720,5636095],fade_colors:[I;16777215],has_trail:true,has_twinkle:true}]}}}}
```

> [!NOTE]
> 위 예시의 한글은 가독성을 위해 원문으로 적었다. 실제 전송 시 `rcon.escape_non_ascii=true`이면 `snbt_hud`가 SNBT 문자열 안의 비ASCII 문자를 `\uXXXX`로 바꾼다.
