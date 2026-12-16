<#
.SYNOPSIS
  device/, config/settings.json, 자세 판정 테스트를 Raspberry Pi 5 로 전송하고 원격에서 테스트한다.
.DESCRIPTION
  유선 IPv6(network.pi_eth_ipv6)로 SSH 연결을 시험하고, 실패하면 Wi-Fi(network.pi_ip)를 쓴다.
  파일은 Python tarfile 로 메모리에서 묶어 ssh 표준 입력으로 보낸다. PowerShell 파이프는 바이너리를
  손상시키고 scp 는 한글 경로에서 실패할 수 있기 때문이다.
  SSH 키가 없으면 비밀번호를 단계마다 묻는다.
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\deploy_to_pi.ps1
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\deploy_to_pi.ps1 -PiHost 192.168.75.9 -SkipTest
#>
[CmdletBinding()]
param(
    [string]$PiHost,      # 지정하면 이 주소만 사용한다
    [switch]$SkipTest     # 원격 단위 테스트를 생략한다
)

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$configPath = Join-Path $root 'config\settings.json'
$cfg = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
$piUser = $cfg.network.pi_ssh_user
$piRoot = $cfg.paths.pi_root
$piVenv = $cfg.paths.pi_venv

$ssh = (Get-Command ssh -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
$python = (Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (-not $ssh -or -not $python) {
    Write-Host 'ssh 와 python 이 PATH 에 있어야 합니다.' -ForegroundColor Red
    exit 2
}
# 5.1 은 출력이 리디렉션되면 네이티브 stderr(로그)를 오류로 취급해 중단하므로 종료 코드로만 판단한다
$ErrorActionPreference = 'Continue'
$sshOptions = @('-o', 'ConnectTimeout=5', '-o', 'StrictHostKeyChecking=accept-new')

function Test-Ssh([string]$Address) {
    # 키 인증이 안 되어도 'Permission denied' 가 오면 SSH 서버에는 닿은 것이다.
    $output = & $ssh @sshOptions -o BatchMode=yes "$piUser@$Address" 'echo eat-ssh-ok' 2>&1 |
        ForEach-Object { "$_" } | Out-String
    if ($output -match 'eat-ssh-ok' -or $output -match 'Permission denied') { return $true }
    Write-Host "       $($output.Trim())" -ForegroundColor DarkGray
    return $false
}

# ---- 1. 연결 경로 선택 ----
if ($PiHost) {
    $candidates = @(@{ Address = $PiHost; Label = '지정한 주소' })
} else {
    $candidates = @(
        @{ Address = $cfg.network.pi_eth_ipv6; Label = '유선 IPv6 1 Gbps LAN' },
        @{ Address = $cfg.network.pi_ip; Label = 'Wi-Fi' })
}
$target = $null
foreach ($c in $candidates) {
    Write-Host "[1/3] SSH 연결 시험: $($c.Label) $($c.Address)" -ForegroundColor Cyan
    if (Test-Ssh $c.Address) {
        $target = "$piUser@$($c.Address)"
        Write-Host "       연결됨: $($c.Label)" -ForegroundColor Green
        break
    }
    Write-Host "       연결 실패: $($c.Label)" -ForegroundColor Yellow
}
if (-not $target) {
    Write-Host 'Pi 에 SSH 로 연결할 수 없습니다. 전원, 케이블/Wi-Fi, sshd 상태를 확인하세요.' -ForegroundColor Red
    exit 1
}

# ---- 2. 전송 (로컬 경로는 Python 안에서만 다루므로 한글이 ssh 로 넘어가지 않는다) ----
$packer = @'
import io, subprocess, sys, tarfile
from pathlib import Path

root, remote_root, ssh_cmd = Path(sys.argv[1]), sys.argv[2], sys.argv[3:]
files = [p for p in sorted((root / "device").rglob("*"))
         if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"]
files += [root / "config/settings.json", root / "tests/__init__.py",
          root / "tests/test_pose_analyzer.py"]

buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w:gz") as tar:
    for path in files:
        info = tar.gettarinfo(str(path), arcname=path.relative_to(root).as_posix())
        info.mode, info.uid, info.gid, info.uname, info.gname = 0o644, 0, 0, "", ""
        with open(path, "rb") as fp:
            tar.addfile(info, fp)
        print("       +", info.name)
data = buf.getvalue()
print("       %d files, %d bytes" % (len(files), len(data)), flush=True)
remote = "set -e; mkdir -p '{0}/models' '{0}/logs'; tar -xzf - --no-same-owner -C '{0}'".format(
    remote_root)
sys.exit(subprocess.run(ssh_cmd + [remote], input=data).returncode)
'@
Write-Host "[2/3] 전송: ${target}:$piRoot" -ForegroundColor Cyan
$packerPath = Join-Path ([IO.Path]::GetTempPath()) ("eat_pack_{0}.py" -f [Guid]::NewGuid().ToString('N'))
try {
    [IO.File]::WriteAllText($packerPath, $packer)
    & $python $packerPath $root $piRoot $ssh @sshOptions $target
    $code = $LASTEXITCODE
} finally {
    Remove-Item -LiteralPath $packerPath -Force -ErrorAction SilentlyContinue
}
if ($code -ne 0) {
    Write-Host "전송 실패 (종료 코드 $code)" -ForegroundColor Red
    exit 1
}

# ---- 3. 원격 확인과 단위 테스트 ----
$setup = @"
python3.11 -m venv $piVenv
$piVenv/bin/pip install -r $piRoot/device/requirements.txt
"@
$modelPath = "$piRoot/$($cfg.paths.pose_model)"
$testFailed = $false
if (-not $SkipTest) {
    Write-Host '[3/3] 원격 단위 테스트' -ForegroundColor Cyan
    # 종료 코드: 3 = venv 없음, 그 외 0 이 아니면 테스트 실패 또는 ssh 오류
    $remoteTest = "test -x '$piVenv/bin/python' || exit 3; " +
        "test -f '$modelPath' || echo '[!] pose model not found: $modelPath'; " +
        "cd '$piRoot' || exit 4; '$piVenv/bin/python' -m unittest discover -s tests -v"
    & $ssh @sshOptions $target $remoteTest
    $code = $LASTEXITCODE
    if ($code -eq 3) {
        $testFailed = $true
        Write-Host "Pi 에 venv 가 없습니다. Pi 에서 먼저 실행하세요:" -ForegroundColor Yellow
        Write-Host $setup
    } elseif ($code -ne 0) {
        $testFailed = $true
        Write-Host "원격 테스트 실패 (종료 코드 $code)" -ForegroundColor Red
    } else {
        Write-Host '원격 테스트 통과' -ForegroundColor Green
    }
}

Write-Host ''
Write-Host '=== Pi 에서 실행할 명령 ===' -ForegroundColor Cyan
Write-Host @"
ssh $target

# 모델이 없을 때 한 번만
curl -L -o $modelPath $($cfg.paths.pose_model_url)

# 터미널 1: &Cube
cd $($cfg.paths.ncube_dir_pi); node thyme.js

# 터미널 2: 자세 인식
cd $piRoot
$piVenv/bin/python -m unittest discover -s tests -v
$piVenv/bin/python -m device.exercise_device --headless --web-preview 8080

# 브라우저 프리뷰: http://$($cfg.network.pi_ip):8080
"@
if ($testFailed) { exit 1 }
exit 0
