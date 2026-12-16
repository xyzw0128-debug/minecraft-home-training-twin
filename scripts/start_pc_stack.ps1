<#
.SYNOPSIS
  PC 서버 스택(MySQL, Mosquitto, Mobius, Spigot)을 점검하고 디지털 트윈을 실행한다.
.DESCRIPTION
  서버 프로세스를 직접 띄우지는 않는다. 꺼져 있는 서비스가 있으면 실행 명령을 안내하고 종료한다.
  -ResetOnly 는 Spigot 만, -DryRcon 은 Spigot 을 뺀 나머지만 필요하다.
  RCON 비밀번호는 환경변수 FIT_RCON_PASSWORD 가 settings.json 보다 우선한다.
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\start_pc_stack.ps1 -Rebuild
#>
[CmdletBinding()]
param(
    [switch]$Rebuild,         # 코스를 처음부터 다시 짓는다
    [switch]$NoBuild,         # 코스 건설·초기화를 생략한다
    [switch]$ResetOnly,       # 월드·코스만 초기화하고 종료한다
    [switch]$DryRcon,         # RCON 전송 대신 명령을 파일로 기록한다
    [switch]$SkipPlayerWait   # 플레이어 접속을 기다리지 않는다
)

$ErrorActionPreference = 'Stop'

if ($NoBuild -and ($Rebuild -or $ResetOnly)) {
    Write-Host '-NoBuild 는 -Rebuild, -ResetOnly 와 함께 쓸 수 없습니다.' -ForegroundColor Red
    exit 2
}

$root = Split-Path -Parent $PSScriptRoot
$configPath = Join-Path $root 'config\settings.json'
$cfg = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json

function Test-Port([string]$HostName, [int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $pending = $client.BeginConnect($HostName, $Port, $null, $null)
        return ($pending.AsyncWaitHandle.WaitOne(1500) -and $client.Connected)
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

$needMobius = -not $ResetOnly
$services = @(
    @{ Name = 'MySQL'; Host = '127.0.0.1'; Port = 3306; Required = $needMobius
       Help = @('Start-Service MySQL80          (관리자 PowerShell)') },
    @{ Name = 'Mosquitto'; Host = $cfg.mqtt.host; Port = $cfg.mqtt.port; Required = $needMobius
       Help = @('Start-Service mosquitto        (관리자 PowerShell)',
                '또는: & "C:\Program Files\mosquitto\mosquitto.exe" -v') },
    @{ Name = 'Mobius'; Host = $cfg.mobius.pc_host; Port = $cfg.mobius.http_port; Required = $needMobius
       Help = @('MySQL 과 Mosquitto 를 먼저 켠 뒤 새 창에서:',
                'cd "C:\Projects\school\Mobius\Mobius-master"; node mobius.js') },
    @{ Name = 'Spigot RCON'; Host = $cfg.rcon.host; Port = $cfg.rcon.port; Required = (-not $DryRcon)
       Help = @('새 창에서:', ('cd "{0}"; .\start.bat' -f $cfg.paths.minecraft_server_dir),
                'server.properties 의 enable-rcon=true, rcon.port, rcon.password 도 확인하세요.') }
)

Write-Host '=== PC 서버 스택 점검 ===' -ForegroundColor Cyan
$missing = 0
foreach ($svc in $services) {
    $label = '{0,-12} {1}:{2}' -f $svc.Name, $svc.Host, $svc.Port
    if (Test-Port $svc.Host $svc.Port) {
        Write-Host "[ OK ] $label" -ForegroundColor Green
    } elseif (-not $svc.Required) {
        Write-Host "[생략] $label (이번 실행에는 필요 없음)" -ForegroundColor DarkGray
    } else {
        $missing++
        Write-Host "[꺼짐] $label" -ForegroundColor Yellow
        foreach ($line in $svc.Help) { Write-Host "         $line" }
    }
}
if ($missing -gt 0) {
    Write-Host "서비스 $missing 개가 꺼져 있습니다. 위 명령으로 실행한 뒤 다시 시도하세요." -ForegroundColor Red
    exit 1
}

if (-not $DryRcon -and -not $env:FIT_RCON_PASSWORD) {
    Write-Host 'FIT_RCON_PASSWORD 가 없어 settings.json 의 기본 RCON 비밀번호를 사용합니다.' -ForegroundColor DarkGray
}

$python = 'python'
foreach ($dir in '.venv', 'venv') {
    $candidate = Join-Path $root "$dir\Scripts\python.exe"
    if (Test-Path -LiteralPath $candidate) { $python = $candidate; break }
}

$twinArgs = @('-m', 'twin.mobius_twin', '--config', 'config/settings.json')
if ($Rebuild)        { $twinArgs += '--rebuild' }
if ($NoBuild)        { $twinArgs += '--no-build' }
if ($ResetOnly)      { $twinArgs += '--reset-only' }
if ($DryRcon)        { $twinArgs += '--dry-rcon' }
if ($SkipPlayerWait) { $twinArgs += '--skip-player-wait' }

Write-Host "=== 실행: $python $($twinArgs -join ' ') ===" -ForegroundColor Cyan
Push-Location -LiteralPath $root
# 5.1 은 출력이 리디렉션되면 네이티브 stderr(로그)를 오류로 취급해 중단하므로 종료 코드로만 판단한다
$ErrorActionPreference = 'Continue'
try {
    & $python @twinArgs
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $code
