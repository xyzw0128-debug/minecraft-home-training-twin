# 운동으로 길을 여는 마인크래프트 어드벤처

웹캠으로 스쿼트·플랭크·푸시업 자세를 판정하고, 인정된 동작만큼 마인크래프트 코스가 지어지고 캐릭터가 전진하는 홈트레이닝 디지털 트윈입니다.

- **과목:** 한신대학교 2026학년도 2학기 자율지능 IoT 시스템 기말 프로젝트
- **작성자:** 장성원
- **데모 영상:** 업로드 후 링크 추가 예정

![시작 광장, 스쿼트로 오르는 절벽, 플랭크로 놓는 다리, 완주 후 보물 창고](docs/images/demo_stages.jpg)

*왼쪽 위부터 시작 광장, 1단계 절벽, 2단계 계곡, 완주 후 보물 창고 (난이도: 쉬움)*

| 단계 | 운동 | 기본 목표 | 보상 |
|---|---|---|---|
| 1단계 절벽 | 스쿼트 | 5회 | 1회마다 석탄 1 |
| 2단계 계곡 | 플랭크 | 24초 (2초마다 다리 2칸) | 12초마다 다이아 1 |
| 3단계 돌벽 | 푸시업 | 5회 | 1회마다 철 1 |

```text
웹캠 → Raspberry Pi 5 (device/) → &Cube TAS :3105 → Mobius :7579 → MQTT :1883
     → PC 트윈 (twin/) → RCON :25575 → Spigot 26.3
트윈 → Mobius /exercise_status → Pi가 1초마다 읽어 다음 운동으로 자동 전환
```

<details>
<summary>시스템 구성도 보기</summary>

![Raspberry Pi 5, oneM2M IoT 서버, 디지털 트윈의 3계층 구성도](docs/images/architecture.png)

</details>

상세 설계는 [docs/architecture.md](docs/architecture.md)에 있습니다.

## 빠른 시작

마인크래프트, 서버, 카메라 없이 PC 한 대로 동작을 확인하는 방법입니다.

1. [설치와 단위 테스트](#설치와-단위-테스트-pc)를 따라 설치합니다.
2. 모의 운동으로 코스를 완주시킵니다. 마지막에 `단계=cleared`가 나오면 정상입니다.

```powershell
python tools/mock_exercise_sender.py --mode direct-twin --scenario full --fast --dry-rcon
```

실제 장비로 실행하려면 [내 환경에 맞게 바꿀 값](#내-환경에-맞게-바꿀-값) → [PC 서버 스택 기동](#pc-서버-스택-기동-순서) → [라즈베리파이 5 실행](#라즈베리파이-5-실행) 순서로 진행하세요. Pi가 없으면 마지막 단계 대신 [노트북 웹캠 단독 테스트](#노트북-웹캠-단독-테스트)를 씁니다.

## 시작 광장 제어판과 난이도

트윈을 켜면 캐릭터는 시작 광장에 머뭅니다. 첫 구간이 열릴 때 아치 게이트를 지나 절벽으로 걸어 들어갑니다. 광장 북쪽의 버튼으로 코스를 조작합니다.

| 버튼 | 동작 |
|---|---|
| ▶ 시연용 실행 | 현재 난이도의 목표만큼 운동 이벤트를 자동으로 넣어 완주까지 보여 줌 |
| ↺ 초기화 | 시연을 멈추고 코스를 처음으로 되돌림 |
| ✕ 인벤토리 제거 | 인벤토리를 비움 (트윈이 꺼져 있어도 동작) |
| ★ 난이도 변경 | 보통 → 어려움 → 쉬움 순으로 바꾸고 코스를 초기화 |
| ↺ 다시 도전 (보물 창고) | 인벤토리를 비우고 같은 난이도로 시작 광장에서 다시 시작 |

| 난이도 | 스쿼트 / 플랭크 / 푸시업 | 자세 허용 각도 |
|---|---|---|
| 쉬움 | 3회 / 12초 / 3회 | 10도 완화 |
| 보통 (기본) | 5회 / 24초 / 5회 | 0도 |
| 어려움 | 10회 / 36초 / 10회 | 0도 |

- `server.properties`에 `enable-command-block=true`가 있어야 합니다. 기존 코스에는 트윈을 다시 시작하면 제어판이 설치됩니다(`-Rebuild` 불필요).
- 시연 중에는 카메라에서 오는 운동 이벤트를 무시합니다. 다른 버튼을 누르면 시연이 바로 멈춥니다.
- 어려움에서는 길이 2회에 한 구간씩 열리므로 첫 스쿼트에는 캐릭터가 움직이지 않습니다.
- 허용 각도는 `AUTO` 모드의 자세 인식 장치에 약 1초 안에 반영됩니다. Pi에는 `deploy_to_pi.ps1`로 새 `device/`를 보내야 합니다.

## 폴더 구조

```text
config/settings.json            모든 설정 (주소, 판정 임계값, 게임 규칙, 코스 좌표)
device/                         자세 추정·이벤트 전송 (Pi 또는 노트북에서 실행)
device/ncube_conf.js            Raspberry Pi 5 &Cube-Thyme 설정 파일(참고용)
twin/                           게임 엔진·코스 건설·이동 연출·RCON (PC에서 실행)
tools/mock_exercise_sender.py   카메라 없이 이벤트를 만드는 시뮬레이터
tools/resource_browser_web.py   실시간 oneM2M Resource Browser & 콘솔 웹 UI (:8090)
scripts/start_pc_stack.ps1      PC 서버 점검 후 트윈 실행
scripts/deploy_to_pi.ps1        Pi로 코드 전송 및 원격 테스트
tests/                          단위 테스트
models/README.md                MediaPipe Pose Landmarker 모델 다운로드 안내
requirements.txt                PC/공용 Python 패키지 목록
docs/                           상세 설계 문서와 이미지
logs/                           실행 로그 (자동 생성)
```

## 설치와 단위 테스트 (PC)

Python 3.11 이상이 필요합니다.

```powershell
git clone https://github.com/xyzw0128-debug/minecraft-home-training-twin.git
cd minecraft-home-training-twin
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

웹캠으로 자세를 인식하려면 모델 파일(약 5.5 MB)도 받아야 합니다. 저장소에는 들어 있지 않습니다. 단위 테스트와 모의 시뮬레이터만 쓴다면 건너뛰어도 됩니다.

```powershell
curl.exe -fSL https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_lite/float16/1/pose_landmarker_lite.task -o models\pose_landmarker_lite.task
```

테스트에는 카메라, Mobius, 마인크래프트 서버가 필요 없습니다. `pytest -q`로도 실행할 수 있습니다(`pip install pytest`).

## 내 환경에 맞게 바꿀 값

저장소의 값은 개발 환경 기준입니다. 실제 장비로 실행하기 전에 바꾸세요. 따로 적지 않은 항목은 `config/settings.json`에 있습니다.

| 항목 | 위치 | 현재 값 |
|---|---|---|
| 마인크래프트 플레이어 이름 | `player.name`과 `init_commands`, `extra_init_commands` 안의 이름 | `GuiltyDagger` |
| PC의 LAN 주소 | `mobius.lan_host`, `network.pc_ip` | `192.168.75.25` |
| &Cube가 접속할 PC 주소 | Pi에 설치한 &Cube의 `conf.js` → `cse.host` | `192.168.75.25` |
| Pi 주소와 SSH 계정 | `network.pi_ip`, `network.pi_eth_ipv6`, `network.pi_ssh_user` | `192.168.75.9`, `lael` |
| Pi 설치 경로 | `paths.pi_root`, `paths.pi_venv`, `paths.ncube_dir_pi` | `/home/lael/Project/...` |
| 마인크래프트 서버 폴더 | `paths.minecraft_server_dir` | `C:\Projects\school\minecraft server` |
| RCON 비밀번호 | 환경변수 `FIT_RCON_PASSWORD` | 아래 참고 |

아래 명령 예시의 주소와 경로도 자신의 환경에 맞게 바꿔 실행하세요. 플레이어 이름을 바꾸면 `tests/test_key_motion.py`와 `tests/test_snbt_and_rcon.py`의 `PLAYER`도 같은 이름으로 바꿔야 단위 테스트가 통과합니다.

### 마인크래프트 서버 설정

Spigot 폴더의 `server.properties`에 다음 값이 필요합니다. 바꾼 뒤에는 서버를 재시작하세요.

```properties
enable-rcon=true
rcon.port=25575
rcon.password=<직접 정한 비밀번호>
enable-command-block=true
```

같은 비밀번호를 환경변수로 등록하고 PowerShell을 새로 엽니다.

```powershell
setx FIT_RCON_PASSWORD "<직접 정한 비밀번호>"
```

> `settings.json`의 기본 비밀번호는 공개된 값이므로 실제 서버에 쓰지 마세요. 새 비밀번호도 `settings.json`에 적어 커밋하지 말고, 25575 포트는 외부에 열지 마세요.

## 모의 시뮬레이터

Spigot만 켜고 `player.name`에 적은 계정(기본 `GuiltyDagger`)으로 `localhost`에 접속하면 Mobius, MySQL, Pi 없이 전체 코스를 볼 수 있습니다.

```powershell
python tools/mock_exercise_sender.py --mode direct-twin --scenario full
```

이 모드는 트윈 역할까지 직접 하므로 `start_pc_stack.ps1`로 띄운 트윈과 동시에 실행하지 마세요.

| 모드 | 용도 | 필요한 것 |
|---|---|---|
| `direct-twin` | 게임 연출 확인 | Spigot (`--dry-rcon`이면 아무것도 필요 없음) |
| `http` | Mobius → MQTT → 트윈 경로 확인 | PC 스택 전체와 실행 중인 트윈 |
| `tas` | &Cube 경로 확인 (Pi에서 실행) | 위 전부와 Pi의 `thyme.js` |

| 시나리오 | 내용 |
|---|---|
| `full` | 스쿼트 5 → 플랭크 24초 → 푸시업 5, 코스 완주 |
| `plank_sag` | 계곡까지 진행한 뒤 허리 처짐 3회. 교정 안내만 나오고 목표는 24초 그대로 |
| `mismatch` | 절벽에서 푸시업을 보내 무시되는지 확인 |
| `string_con` | `con`을 JSON 문자열로 보내 파서 호환 확인 |

```powershell
# 전체 경로 확인 (트윈을 먼저 실행해 절벽 단계에서 시작)
python tools/mock_exercise_sender.py --mode http --scenario full

# 빠르게 돌리기 / 마인크래프트 없이 명령만 logs/mock_dry_rcon_commands.log 에 기록
python tools/mock_exercise_sender.py --mode direct-twin --scenario full --fast
python tools/mock_exercise_sender.py --mode direct-twin --scenario full --fast --dry-rcon
```

그 밖의 옵션: `--interval 초`(기본 0.8, `--fast`면 0.05), `--skip-player-wait`(플레이어 접속을 기다리지 않음), `--motion-mode key_hybrid|tp_interp`(direct-twin 모드의 이동 방식), `--mobius-host 주소`(http 모드, 기본 127.0.0.1), `--config 경로`.

`tools/`는 배포 스크립트가 Pi로 보내지 않습니다. Pi에서 `tas` 모드를 쓰려면 `tools/mock_exercise_sender.py`를 Pi의 프로젝트 폴더 아래 `tools/`에 따로 복사하세요.

## 캐릭터 이동 방식

`config/settings.json`의 `motion.mode` 또는 트윈과 시뮬레이터의 `--motion-mode`로 고릅니다.

| 방식 | 동작 |
|---|---|
| `key_hybrid` (기본) | 마인크래프트 창이 맨 앞에 있으면 `W`·`Space`를 실제로 눌러 걷고, 계단과 사다리를 오르고, 점프합니다 |
| `tp_interp` | 항상 텔레포트 보간으로 이동합니다. 팔다리가 움직이지 않습니다 |

```powershell
python tools/mock_exercise_sender.py --mode direct-twin --scenario full --motion-mode key_hybrid
python -m twin.mobius_twin --config config/settings.json --motion-mode tp_interp
```

- 걷는 모습을 보려면 명령을 실행한 뒤 **마인크래프트 창을 클릭해 앞에 두세요**. 트윈과 마인크래프트는 같은 Windows PC에서 실행해야 하고, 전진은 `W`, 점프는 `Space`(기본값)여야 합니다.
- 다른 창으로 전환하거나 ESC 메뉴·장애물에 막히면 키를 모두 떼고 남은 길을 텔레포트로 마무리합니다. `--fast`를 쓰거나 이벤트가 밀린 경우에도 텔레포트를 씁니다.
- 창은 제목으로 찾습니다(`window_title_include`, `window_title_exclude`). 제목에 "Minecraft"가 들어간 브라우저 탭 등을 앞에 두면 그 창에 키가 입력될 수 있습니다.

## PC 서버 스택 기동 순서

아래 순서로 켭니다. 서비스 시작은 관리자 PowerShell이 필요합니다.

```powershell
# 1. MySQL
Start-Service MySQL80

# 2. Mosquitto
Start-Service mosquitto

# 3. Mobius (새 창)
cd "C:\Projects\school\Mobius\Mobius-master"; node mobius.js

# 4. Spigot (새 창), 켜진 뒤 게임에서 localhost 접속
cd "C:\Projects\school\minecraft server"; .\start.bat

# 5. 트윈 (새 창, 프로젝트 폴더에서)
#    FIT_RCON_PASSWORD를 setx로 등록하지 않았다면 이 줄도 실행
$env:FIT_RCON_PASSWORD = '<server.properties의 rcon.password>'
powershell -ExecutionPolicy Bypass -File scripts\start_pc_stack.ps1 -Rebuild
```

`start_pc_stack.ps1`은 포트 3306, 1883, 7579, 25575를 점검합니다. 필요한 서비스가 꺼져 있으면 실행 명령을 보여 주고 종료하며, 직접 켜지는 않습니다. `FIT_RCON_PASSWORD`를 설정하지 않으면 `settings.json`의 기본 비밀번호를 씁니다.

| 스위치 | 동작 |
|---|---|
| (없음) | 코스가 있으면 진행 영역만 초기화, 없으면 새로 건설 |
| `-Rebuild` | 코스를 처음부터 다시 건설. 첫 실행이나 코스가 망가졌을 때 |
| `-NoBuild` | 건설·초기화 생략 |
| `-ResetOnly` | 코스를 다시 짓고 종료 (Spigot만 필요) |
| `-DryRcon` | 명령을 `logs/dry_rcon_commands.log`에만 기록 (Spigot 불필요) |
| `-SkipPlayerWait` | 플레이어 접속을 기다리지 않음 |

> `-Rebuild`와 `-ResetOnly`는 코스 영역(대략 X 96~199, Y 54~112, Z 88~112)의 기존 블록을 모두 지웁니다.

AE가 없다는 404 경고(`[CNT] ... HTTP 404`)는 Pi의 &Cube나 `--direct-mobius`가 AE를 등록하면 트윈이 5초 간격 재시도로 스스로 해결합니다.

## 실시간 oneM2M 리소스 브라우저 웹 UI

Mobius의 `AE / CNT / SUB / 최신 CIN` 트리와 실시간 트윈 로그를 브라우저에서 모니터링할 때 실행합니다.

```powershell
python tools/resource_browser_web.py --config config/settings.json --port 8090
```

- oneM2M 리소스 브라우저: <http://127.0.0.1:8090/>
- Mobius · 트윈 실시간 콘솔: <http://127.0.0.1:8090/console>

## 노트북 웹캠 단독 테스트

Pi와 &Cube 없이 노트북 웹캠으로 전체 흐름을 확인합니다. [모델 파일](#설치와-단위-테스트-pc)을 받고 PC 스택과 트윈을 켠 뒤 실행하세요.

```powershell
python -m device.exercise_device --direct-mobius --mobius-host 127.0.0.1
```

서버 없이 자세 판정만 볼 때는 다음 명령을 씁니다. 이벤트는 콘솔에 출력됩니다.

```powershell
python -m device.exercise_device --dry-run --no-sync --mode squat
python -m device.exercise_device --dry-run --no-sync --mode squat --video squat.mp4
```

카메라가 여러 대면 `--camera 1`처럼 번호를 지정합니다.

| 키 | 동작 |
|---|---|
| `1` `2` `3` | 스쿼트 / 플랭크 / 푸시업 수동 선택 |
| `a` | 스테이지 자동 동기화 |
| `r` | 현재 운동 카운트 초기화 |
| `q` | 종료 |

## 라즈베리파이 5 실행

처음이라면 **① 첫 배포(`-SkipTest`) → ② Pi 최초 준비 → ③ 실행** 순서로 진행합니다. Pi에 가상환경이 생기기 전에는 원격 테스트를 할 수 없기 때문입니다.

### 배포 (PC에서 실행)

```powershell
# 첫 배포
powershell -ExecutionPolicy Bypass -File scripts\deploy_to_pi.ps1 -SkipTest

# 최초 준비를 마친 뒤: 전송하고 Pi에서 단위 테스트까지 실행
powershell -ExecutionPolicy Bypass -File scripts\deploy_to_pi.ps1
```

유선 IPv6(`network.pi_eth_ipv6`)로 먼저 접속하고, 안 되면 Wi-Fi(`network.pi_ip`)를 씁니다. 주소를 고르려면 `-PiHost 192.168.75.9`, `device/`, `config/settings.json`, 자세 판정 테스트만 전송합니다.

SSH 키가 없으면 비밀번호를 여러 번 묻습니다. IPv6 주소 끝의 `%8`은 이 PC의 이더넷 어댑터 번호이므로, 다른 PC에서는 `Get-NetAdapter`의 `ifIndex` 값으로 바꾸세요.

### Pi 최초 준비 (첫 배포 후 한 번만)

```bash
cd /home/lael/Project/exercise_adventure_twin
python3.11 -m venv venv
venv/bin/pip install -r device/requirements.txt
mkdir -p models
curl -L -o models/pose_landmarker_lite.task https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_lite/float16/1/pose_landmarker_lite.task
```

&Cube `conf.js`에는 PC 주소 `192.168.75.25`, AE `SOPHIE_DEMO`, 컨테이너 `exercise`와 `exercise_status`, TAS 포트 3105를 설정합니다(설계 문서 §5.2). PC 방화벽은 Pi에서 오는 7579와 1883 연결을 허용해야 합니다.

### 실행과 브라우저 프리뷰

```bash
# 터미널 1: &Cube
cd /home/lael/Project/nCube-Thyme-Nodejs-2.3.3
node thyme.js

# 터미널 2: 자세 인식
cd /home/lael/Project/exercise_adventure_twin
venv/bin/python -m device.exercise_device --headless --web-preview 8080
```

같은 네트워크의 브라우저에서 <http://192.168.75.9:8080>을 열면 골격, 각도, 카운트가 표시된 카메라 화면이 나옵니다. 인증이 없으므로 신뢰하는 LAN에서만 켜세요.

카메라는 **몸의 측면**에서 머리부터 발목까지 보이도록 둡니다. 종료는 Pi에서 `q`(`--headless`에서는 실행한 터미널에 입력) 또는 `Ctrl+C`, PC 트윈에서 `Ctrl+C`입니다.

## 자세 캘리브레이션

`config/settings.json`의 `exercise.tolerance_deg`(기본 0)는 판정을 느슨하게 하는 방향으로만 작용합니다. `AUTO` 모드에서는 이 값과 난이도의 허용 각도 중 큰 쪽을 씁니다(트윈의 설정 파일 기준).

| 판정 | 0도 | 5도 |
|---|---|---|
| 스쿼트 무릎 최저 각도 | 100도 이하 | 105도 이하 |
| 푸시업 팔꿈치 최저 각도 | 95도 이하 | 100도 이하 |
| 푸시업·플랭크 몸통 일직선 | 160도 이상 | 155도 이상 |

1. `--dry-run --no-sync --mode squat`으로 실행하고 올바른 자세로 5회 움직입니다.
2. 출력된 이벤트의 `angles`를 봅니다. 예를 들어 바른 스쿼트가 `SQUAT_DEPTH`로 거부되고 `knee`가 103도 안팎이면 5를 넣습니다.
3. 5도 단위로 올리고, 10도를 넘겨야 한다면 카메라 위치부터 다시 맞춥니다.
4. Pi를 쓰면 `deploy_to_pi.ps1`로 설정을 다시 보냅니다.

화면 안내 문구의 각도는 `tolerance_deg`와 무관하게 기본 기준(100도, 95도, 160도)으로 표시됩니다.

## 트러블슈팅

| 증상 | 확인할 것 |
|---|---|
| `RCON 인증 실패` | `FIT_RCON_PASSWORD`와 `server.properties`의 `rcon.password`가 같은지 |
| `RCON ... 접속 실패` | Spigot이 켜졌는지, `enable-rcon=true`인지 |
| 운동은 세는데 게임이 그대로 | 트윈 로그에 `[SUB] created`와 `[EVENT]`가 있는지. `[EVENT]`가 없으면 Mosquitto와 Mobius 확인 |
| `현재 스테이지는 ...입니다` 안내 | 현재 단계와 다른 운동. Pi 화면이 `AUTO`인지 확인하고 `a`를 누름 |
| Pi 화면에 `SYNC OFFLINE` | PC 주소(`mobius.lan_host`)와 방화벽 7579 |
| Pi 화면에 `TAS OFFLINE` | `node thyme.js` 실행 여부. 이벤트는 100건까지 보관했다가 재전송 |
| `NO POSE` 또는 각도가 `--` | 측면 전신이 보이는지, 조명이 충분한지 |
| 스쿼트가 세어지지 않음 | 완전히 편 자세(155도 초과)로 돌아왔는지, 동작이 0.6~10초 사이인지(푸시업은 0.8~10초) |
| 플랭크 시간이 멈춤 | 몸이 수평(35도 이하)이고 일직선인지. 누적 시간은 유지됨 |
| 푸시업 첫 회가 빠짐 | 팔을 편 준비 자세를 먼저 확인해야 셈 |
| 캐릭터가 걷지 않고 미끄러짐 | 마인크래프트 창이 맨 앞인지, `motion.mode`가 `key_hybrid`인지. 트윈 로그의 `키 이동 중단 (...)`에 이유가 나옴 |
| 제어판 버튼을 눌러도 반응이 없음 | `server.properties`의 `enable-command-block=true`(바꾼 뒤 서버 재시작), 트윈 실행 여부. 트윈 로그에 `[PANEL] ...`이 나와야 함 |
| 코스가 부서지거나 어긋남 | `start_pc_stack.ps1 -Rebuild` |
| `pose model not found` | `models/pose_landmarker_lite.task` 다운로드 |
| PowerShell 실행 정책 오류 | `powershell -ExecutionPolicy Bypass -File ...`로 실행 |
