#Requires -Version 5.1
<#
.SYNOPSIS
  Run one task folder on two profiles and write a comparison report.

.DESCRIPTION
  Holds the machine awake, then asks python -m local_agent ab-compare to
  run the tasks. On Windows the Python command restarts llama-server between
  profiles by calling this script with -RestartOnly, which stops the current
  server and starts the next profile through scripts\start-server.ps1.

  Each profile is checked out on a fresh ab/<profile>-<time> branch from
  -BaseCommit. Passing tasks are not merged into the project's branches.
  The branch you had checked out is restored when the comparison finishes.

  The report is runtime\logs\ab-<time>\ab-compare.md and ab-compare.json.
  It lists, per task, pass or fail, attempts, fix rounds, step_fail, replan,
  api_autolookup hits, the review verdict, and wall time.

.PARAMETER BaseCommit
  Commit both profiles start from. A branch name is resolved once, to the
  commit it points at when the comparison starts.

.PARAMETER Profiles
  Two or more profile names. The default is quality and distill.

.PARAMETER RestartOnly
  Stop llama-server and start -Profile. Used by the Python command between
  profiles. Do not combine it with -TaskDir.

.PARAMETER StopOnFailure
  Stop a profile's queue when a task fails. The default runs every task so
  the other profile still has a pair.

.EXAMPLE
  .\scripts\ab-compare.ps1 -TaskDir C:\src\my-app\tasks -Project C:\src\my-app -BaseCommit abc123 -Profiles quality,distill
#>
[CmdletBinding(DefaultParameterSetName = 'Compare')]
param(
    [Parameter(ParameterSetName = 'Compare', Mandatory = $true)]
    [string]$TaskDir,
    [Parameter(ParameterSetName = 'Compare', Mandatory = $true)]
    [string]$Project,
    [Parameter(ParameterSetName = 'Compare', Mandatory = $true)]
    [string]$BaseCommit,
    [Parameter(ParameterSetName = 'RestartOnly', Mandatory = $true)]
    [switch]$RestartOnly,
    [Parameter(ParameterSetName = 'RestartOnly', Mandatory = $true)]
    [string]$Profile,
    [string[]]$Profiles = @('quality', 'distill'),
    [string]$InstallDir = '',
    [double]$MaxHoursPerTask = 8,
    [int]$MaxIterations = 6,
    [int]$Retries = 1,
    [int]$Port = 0,
    [switch]$TestFirst,
    [switch]$NoTestFirst,
    [switch]$NoStrict,
    [switch]$StopOnFailure,
    [switch]$NoStartServer,
    [switch]$NoStayAwake,
    [switch]$SkipPerformancePlan
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'lib.ps1')

function Get-ProfilePortNumber {
    param(
        [Parameter(Mandatory = $true)][string]$Python,
        [Parameter(Mandatory = $true)][string]$Name
    )
    if ($Name -notmatch '^[A-Za-z0-9_-]+$') {
        throw "Invalid profile name: $Name"
    }
    $py = "from local_agent.config import get_profile; p = get_profile('" + $Name + "'); print(p.port)"
    $raw = ((& $Python -c $py) | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $raw) {
        throw "Could not read the port for profile $Name."
    }
    return [int]$raw
}

function Get-ProfileListenUrl {
    param(
        [Parameter(Mandatory = $true)][string]$Python,
        [Parameter(Mandatory = $true)][string]$Name,
        [int]$ListenPort
    )
    if ($Name -notmatch '^[A-Za-z0-9_-]+$') {
        throw "Invalid profile name: $Name"
    }
    if ($ListenPort -gt 0) {
        return "http://127.0.0.1:$ListenPort"
    }
    $py = "from local_agent.config import get_profile; p = get_profile('" + $Name + "'); print('http://%s:%s' % (p.host, p.port))"
    $raw = ((& $Python -c $py) | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $raw) {
        throw "Could not read the listen address for profile $Name."
    }
    return $raw
}

function Test-PortListening {
    param([Parameter(Mandatory = $true)][int]$ListenPort)
    $pattern = ':' + $ListenPort + '\s+.*LISTENING'
    $lines = @(netstat -ano | Select-String -Pattern $pattern)
    return ($lines.Count -gt 0)
}

function Stop-LlamaServer {
    param([Parameter(Mandatory = $true)][int]$ListenPort)
    $servers = @(Get-Process -Name 'llama-server' -ErrorAction SilentlyContinue)
    foreach ($proc in $servers) {
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
    }
    $hosts = @(Get-CimInstance -ClassName Win32_Process -Filter "Name = 'powershell.exe'" -ErrorAction SilentlyContinue)
    foreach ($proc in $hosts) {
        $cmd = ''
        if ($null -ne $proc.CommandLine) {
            $cmd = [string]$proc.CommandLine
        }
        if ($cmd -like '*start-server.ps1*') {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }
    $deadline = (Get-Date).AddSeconds(60)
    while ((Get-Date) -lt $deadline) {
        if (-not (Test-PortListening -ListenPort $ListenPort)) {
            return
        }
        Start-Sleep -Seconds 1
    }
    throw "Port $ListenPort is still in use after stopping llama-server. Close the process that is listening, then run the comparison again."
}

function Start-ProfileServer {
    param(
        [Parameter(Mandatory = $true)][string]$Python,
        [Parameter(Mandatory = $true)][string]$ProfileName,
        [string]$RuntimeDir,
        [int]$ListenPort
    )
    $url = Get-ProfileListenUrl -Python $Python -Name $ProfileName -ListenPort $ListenPort
    $boundPort = $ListenPort
    if ($boundPort -le 0) {
        $boundPort = Get-ProfilePortNumber -Python $Python -Name $ProfileName
    }
    Write-Host "Stopping any llama-server on port $boundPort before loading $ProfileName."
    Stop-LlamaServer -ListenPort $boundPort
    $starter = Join-Path $PSScriptRoot 'start-server.ps1'
    $startArgs = @{
        Profile = $ProfileName
        Background = $true
    }
    if ($RuntimeDir) {
        $startArgs['InstallDir'] = $RuntimeDir
    }
    if ($ListenPort -gt 0) {
        $startArgs['Port'] = $ListenPort
    }
    & $starter @startArgs
    $deadline = (Get-Date).AddMinutes(20)
    while ((Get-Date) -lt $deadline) {
        if (Test-ServerHealthy $url) {
            Write-Host "llama-server is healthy at $url ($ProfileName)."
            return
        }
        Start-Sleep -Seconds 5
    }
    throw "llama-server did not answer $url/health within 20 minutes for profile $ProfileName. Read the server window."
}

Assert-NativeWindows
$InstallDir = Get-InstallDir $InstallDir

if ($PSCmdlet.ParameterSetName -eq 'RestartOnly') {
    $python = Get-VenvPython $InstallDir
    Start-ProfileServer -Python $python -ProfileName $Profile -RuntimeDir $InstallDir -ListenPort $Port
    exit 0
}

if ($TestFirst -and $NoTestFirst) {
    throw '-TestFirst and -NoTestFirst cannot be used together.'
}
if ($Profiles.Count -eq 1 -and $Profiles[0] -match ',') {
    $Profiles = @($Profiles[0].Split(',') | ForEach-Object { $_.Trim() } | Where-Object { $_ })
}
if ($Profiles.Count -lt 2) {
    throw 'A/B comparison needs two profiles. Example: -Profiles quality,distill'
}

$python = Get-VenvPython $InstallDir
$taskPath = (Resolve-Path -LiteralPath $TaskDir).Path
$projectPath = (Resolve-Path -LiteralPath $Project).Path

$logDir = Join-Path $InstallDir 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = Join-Path $logDir ('ab-{0}.log' -f (Get-Date -Format 'yyyyMMdd-HHmmss'))

$previousScheme = $null
if (-not $SkipPerformancePlan) {
    $active = powercfg /getactivescheme | Out-String
    $match = [regex]::Match($active, '[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')
    if ($match.Success) {
        $previousScheme = $match.Value
    }
    $high = '8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c'
    & powercfg /setactive $high
    if ($LASTEXITCODE -ne 0) {
        Write-Warning 'Could not switch to the High performance power scheme. Continuing with the current scheme.'
        $previousScheme = $null
    } else {
        Write-Host "Power scheme set to High performance (was $previousScheme)."
    }
}

if (-not $NoStayAwake) {
    Enable-StayAwake
    Write-Host 'Sleep is suspended until this comparison exits. The screen may still turn off.'
}

$code = 1
try {
    Start-Transcript -LiteralPath $log -Force | Out-Null
    Write-Host "Tasks:    $taskPath"
    Write-Host "Project:  $projectPath"
    Write-Host "Base:     $BaseCommit"
    Write-Host "Profiles: $($Profiles -join ', ')"
    Write-Host "Log:      $log"
    Write-Host 'Passing tasks are not merged into the project branches.'

    $agentArgs = @(
        '-m', 'local_agent', 'ab-compare',
        '--task-dir', $taskPath,
        '--project', $projectPath,
        '--base', $BaseCommit,
        '--profiles', ($Profiles -join ','),
        '--max-hours-per-task', "$MaxHoursPerTask",
        '--max-iterations', "$MaxIterations",
        '--retries', "$Retries",
        '--install-dir', $InstallDir
    )
    if ($Port -gt 0) {
        $agentArgs += @('--port', "$Port")
    }
    if ($NoStartServer) {
        $agentArgs += '--no-start-server'
    }
    if ($NoStrict) {
        $agentArgs += '--no-strict'
    }
    if ($TestFirst) {
        $agentArgs += '--test-first'
    }
    if ($NoTestFirst) {
        $agentArgs += '--no-test-first'
    }
    if ($StopOnFailure) {
        $agentArgs += '--stop-on-failure'
    }
    & $python @agentArgs
    $code = $LASTEXITCODE
} finally {
    try { Stop-Transcript | Out-Null } catch { }
    if (-not $NoStayAwake) {
        Disable-StayAwake
    }
    if ($previousScheme) {
        & powercfg /setactive $previousScheme
        Write-Host "Restored power scheme $previousScheme."
    }
}

if ($code -ne 0) {
    Write-Host "A/B comparison failed (exit $code). See $log."
    exit $code
}
Write-Host 'A/B comparison finished. The report path is the json path printed above. Nothing was merged into the project branches.'
exit 0
