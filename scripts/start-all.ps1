#requires -Version 5.1
<#
一键拉起本机服务：Redis -> PostgreSQL -> Adapter -> Gateway。
Router 由 gateway 按需拉起，不需要常驻启动。

用法：
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\start-all.ps1
或双击 scripts\start-all.cmd。

依赖路径默认来自本机现有部署：
  Redis      .runtime\redis\*\redis-server.exe
  PostgreSQL .runtime\pgdata + 当前 conda 环境的 Library\bin\pg_ctl.exe
可用环境变量覆盖：REDIS_HOME / PG_BIN / PGDATA。
#>

[CmdletBinding()]
param(
    [int]$RedisPort = 6379,
    [int]$PgPort = 5432,
    [int]$AdapterPort = 8765
)

$ErrorActionPreference = 'Stop'
$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$LogDir = Join-Path $ProjectDir 'logs'
New-Item -ItemType Directory -Path $LogDir -Force | Out-Null

function Say([string]$Message) {
    Write-Host "[start-all] $Message"
}

function Fail([string]$Message) {
    Write-Host "[start-all] 失败：$Message" -ForegroundColor Red
    exit 1
}

function Test-TcpPort([int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne(1000)) { return $false }
        $client.EndConnect($iar)
        return $true
    }
    catch {
        return $false
    }
    finally {
        try { $client.Close() } catch {}
    }
}

function Resolve-PythonExe([string]$ProjectRoot) {
    # 1. .env WORKER_PYTHON
    try {
        $out = & python -c "import sys; sys.path.insert(0, r'$ProjectRoot'); from config import settings; print(settings.worker_python or '')" 2>$null
        if ($LASTEXITCODE -eq 0 -and $out -and $out.Trim()) { return $out.Trim() }
    }
    catch {}

    # 2. 常见 conda 环境
    $probeDirs = @(
        "$env:USERPROFILE\miniconda3\envs\feishu\python.exe",
        "$env:USERPROFILE\anaconda3\envs\feishu\python.exe",
        "$env:USERPROFILE\miniconda3\envs\assistant\python.exe",
        "$env:USERPROFILE\anaconda3\envs\assistant\python.exe"
    )
    foreach ($candidate in $probeDirs) {
        if (-not (Test-Path $candidate)) { continue }
        & $candidate -c "import fastapi" 2>$null
        if ($LASTEXITCODE -eq 0) { return $candidate }
    }

    # 3. PATH
    $candidate = (Get-Command python -ErrorAction SilentlyContinue).Source
    if ($candidate) { return $candidate }
    throw '找不到 Python。请在 .env 设置 WORKER_PYTHON，或把 conda 的 python 加到 PATH。'
}

function Start-Detached {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$ArgumentList,
        [Parameter(Mandatory = $true)][string]$WorkingDirectory
    )
    $quotedArgs = $ArgumentList | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }
    $commandLine = '"' + $FilePath + '" ' + ($quotedArgs -join ' ')
    $result = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine      = $commandLine
        CurrentDirectory = $WorkingDirectory
    }
    if ($result.ReturnValue -ne 0) {
        throw ("Win32_Process.Create 失败，ReturnValue={0}, CommandLine={1}" -f $result.ReturnValue, $commandLine)
    }
    return [int]$result.ProcessId
}

function Find-Redis {
    $candidates = @()
    if ($env:REDIS_HOME) {
        $candidates += (Join-Path $env:REDIS_HOME 'redis-server.exe')
    }
    $redisRuntime = Join-Path $ProjectDir '.runtime\redis'
    if (Test-Path $redisRuntime) {
        $candidates += @(Get-ChildItem -Path $redisRuntime -Recurse -Filter 'redis-server.exe' -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending | ForEach-Object { $_.FullName })
    }
    $cmd = Get-Command redis-server.exe -ErrorAction SilentlyContinue
    if ($cmd) { $candidates += $cmd.Source }
    foreach ($candidate in $candidates) {
        if (Test-Path $candidate) { return $candidate }
    }
    return $null
}

function Find-PgBin {
    $candidates = @()
    if ($env:PG_BIN) { $candidates += $env:PG_BIN }
    $pythonDir = Split-Path $PythonExe -Parent
    $candidates += (Join-Path $pythonDir 'Library\bin')
    $candidates += "$env:USERPROFILE\anaconda3\envs\assistant\Library\bin"
    $candidates += "$env:USERPROFILE\anaconda3\envs\feishu\Library\bin"
    foreach ($candidate in $candidates) {
        if (Test-Path (Join-Path $candidate 'pg_ctl.exe')) { return $candidate }
    }
    $cmd = Get-Command pg_ctl.exe -ErrorAction SilentlyContinue
    if ($cmd) { return (Split-Path $cmd.Source -Parent) }
    return $null
}

function Wait-Until {
    param(
        [Parameter(Mandatory = $true)][scriptblock]$Check,
        [int]$TimeoutSeconds = 60,
        [string]$Label = '等待服务就绪'
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (& $Check) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

try {
    $PythonExe = Resolve-PythonExe -ProjectRoot $ProjectDir
    Say "项目目录：$ProjectDir"
    Say "Python：$PythonExe"

    # ---------------------------------------------------------------- Redis
    if (Test-TcpPort $RedisPort) {
        Say "Redis 已在监听 127.0.0.1:$RedisPort，跳过启动"
    }
    else {
        $redisExe = Find-Redis
        if (-not $redisExe) {
            Fail "找不到 redis-server.exe。可用 REDIS_HOME 指定 Redis 目录，或把它放到 PATH。"
        }
        $redisDir = Split-Path $redisExe -Parent
        $redisConf = Join-Path $redisDir 'redis.conf'
        $redisLog = (Join-Path $LogDir 'redis-live.log').Replace('\', '/')
        $args = @()
        if (Test-Path $redisConf) { $args += 'redis.conf' }
        $args += @('--port', $RedisPort, '--logfile', $redisLog)
        Say "启动 Redis：$redisExe"
        $redisPid = Start-Detached -FilePath $redisExe -ArgumentList $args -WorkingDirectory $redisDir
        Say "Redis 进程 pid=$redisPid"
        if (-not (Wait-Until -TimeoutSeconds 15 -Label 'Redis' -Check { Test-TcpPort $RedisPort })) {
            Fail "Redis 未在 15 秒内监听 $RedisPort。查看日志：$redisLog"
        }
    }

    # ----------------------------------------------------------- PostgreSQL
    $pgBin = Find-PgBin
    $pgCtl = if ($pgBin) { Join-Path $pgBin 'pg_ctl.exe' } else { $null }
    $pgIsReady = if ($pgBin) { Join-Path $pgBin 'pg_isready.exe' } else { $null }
    $isPgReady = {
        if ($pgIsReady -and (Test-Path $pgIsReady)) {
            & $pgIsReady -h 127.0.0.1 -p $PgPort *> $null
            return ($LASTEXITCODE -eq 0)
        }
        return (Test-TcpPort $PgPort)
    }

    if (& $isPgReady) {
        Say "PostgreSQL 已在 127.0.0.1:$PgPort 接受连接，跳过启动"
    }
    elseif (Test-TcpPort $PgPort) {
        Say "PostgreSQL 端口已监听但尚未就绪，等待其完成启动/恢复…"
        if (-not (Wait-Until -TimeoutSeconds 90 -Label 'PostgreSQL' -Check $isPgReady)) {
            Fail "PostgreSQL 端口 $PgPort 已被占用但未接受连接，可能仍在恢复或被其它程序占用。"
        }
    }
    else {
        if (-not $pgCtl -or -not (Test-Path $pgCtl)) {
            Fail "找不到 pg_ctl.exe。可用 PG_BIN 指定 PostgreSQL 的 bin 目录，或安装 PostgreSQL 并加入 PATH。"
        }
        $pgData = if ($env:PGDATA) { $env:PGDATA } else { Join-Path $ProjectDir '.runtime\pgdata' }
        if (-not (Test-Path (Join-Path $pgData 'PG_VERSION'))) {
            Fail "PostgreSQL 数据目录无效：$pgData（缺少 PG_VERSION）。可用 PGDATA 指定数据目录。"
        }
        $pgLog = Join-Path $LogDir 'postgres-live.log'
        Say "启动 PostgreSQL：$pgCtl -D $pgData"
        $pgPid = Start-Detached -FilePath $pgCtl -ArgumentList @('-D', $pgData, '-l', $pgLog, 'start') -WorkingDirectory $ProjectDir
        Say "pg_ctl 已提交 pid=$pgPid，等待 PostgreSQL 就绪…"
        if (-not (Wait-Until -TimeoutSeconds 90 -Label 'PostgreSQL' -Check $isPgReady)) {
            $tail = ''
            if (Test-Path $pgLog) { $tail = (Get-Content $pgLog -Tail 10 -Encoding UTF8 | Out-String) }
            Fail "PostgreSQL 未在 90 秒内就绪。日志：$pgLog`n$tail"
        }
    }

    # ------------------------------------------------------------- Adapter
    $adapterProcs = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like '*protocol_adapter.py*' -and $_.ExecutablePath -ieq $PythonExe })
    $statusUrl = "http://127.0.0.1:$AdapterPort/api/status"
    $getStatus = {
        try { return Invoke-RestMethod -Uri $statusUrl -TimeoutSec 3 } catch { return $null }
    }
    $status = & $getStatus
    if ($adapterProcs.Count -gt 0 -and $status -and $status.redis_ok -and $status.postgres_ok) {
        Say "Adapter 已运行且健康（pid=$($adapterProcs[0].ProcessId)），跳过启动"
    }
    elseif ($adapterProcs.Count -gt 0) {
        Say "Adapter 进程在但不健康，重启 Adapter…"
        & (Join-Path $PSScriptRoot 'adapter.ps1') -Action restart
        if ($LASTEXITCODE -ne 0) { Fail "adapter.ps1 restart 失败（exit=$LASTEXITCODE）" }
    }
    else {
        Say '启动 Adapter…'
        & (Join-Path $PSScriptRoot 'adapter.ps1') -Action start
        if ($LASTEXITCODE -ne 0) { Fail "adapter.ps1 start 失败（exit=$LASTEXITCODE）" }
    }
    $deadline = (Get-Date).AddSeconds(25)
    $status = $null
    while ((Get-Date) -lt $deadline) {
        $status = & $getStatus
        if ($status -and $status.redis_ok -and $status.postgres_ok) { break }
        Start-Sleep -Milliseconds 500
    }
    if (-not ($status -and $status.redis_ok -and $status.postgres_ok)) {
        Fail "Adapter 启动后健康检查失败。查看 logs\adapter-live.log。"
    }
    Say "Adapter 健康检查通过"

    # ------------------------------------------------------------- Gateway
    $gatewayProcs = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like '*main_gateway.py*' -and $_.ExecutablePath -ieq $PythonExe })
    if ($gatewayProcs.Count -gt 0) {
        Say "Gateway 已在运行（pid=$($gatewayProcs[0].ProcessId)），跳过启动"
    }
    else {
        Say '启动 Gateway（首次加载飞书 SDK 约 50 秒，请稍等）…'
        & (Join-Path $PSScriptRoot 'gateway.ps1') -Action start
        if ($LASTEXITCODE -ne 0) { Fail "gateway.ps1 start 失败（exit=$LASTEXITCODE）" }
    }
    $deadline = (Get-Date).AddSeconds(130)
    $status = $null
    while ((Get-Date) -lt $deadline) {
        $status = & $getStatus
        if ($status -and $status.gateway.alive) { break }
        Start-Sleep -Milliseconds 500
    }
    if (-not ($status -and $status.gateway.alive)) {
        Fail "Gateway 启动后未上线。查看 logs\gateway-live.log。"
    }
    Say 'Gateway 已上线'

    # ------------------------------------------------------------- Summary
    Write-Host ''
    Write-Host '================ 服务已启动 ================'
    Write-Host "Adapter   : http://127.0.0.1:$AdapterPort/"
    Write-Host "Router    : 按需启动（收到事件时由 gateway 拉起）"
    if ($status.router -and $status.router.alive) { Write-Host ("           当前正在运行（heartbeat={0}）" -f $status.router.heartbeat) }
    else { Write-Host '           当前空闲，未运行' }
    try {
        $s = & $getStatus
        Write-Host ("Redis     : ok={0}" -f $s.redis_ok)
        Write-Host ("PostgreSQL: ok={0}" -f $s.postgres_ok)
        Write-Host ("Gateway   : alive={0}" -f $s.gateway.alive)
    } catch {}
    Write-Host '==========================================='
    exit 0
}
catch {
    Write-Host ("[start-all] 发生异常：{0}" -f $_.Exception.Message) -ForegroundColor Red
    exit 1
}
