#requires -Version 7.0
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'contract-common.ps1')
. (Join-Path $Root 'ai-common.ps1')
. (Join-Path $Root 'installer/installer-common.ps1')
. (Join-Path $Root 'installer/recovery.ps1')

$script:Pass = 0
$script:Fail = 0
$script:Failures = [System.Collections.Generic.List[string]]::new()

function Assert-Equal {
  param([string]$Case, $Expected, $Actual)
  if ("$Expected" -ceq "$Actual") { $script:Pass++; return }
  $script:Fail++
  $script:Failures.Add("$Case`n        expected: '$Expected'`n        actual:   '$Actual'")
}

function Assert-True {
  param([string]$Case, $Condition, [string]$Detail = '')
  Assert-Equal -Case $Case -Expected True -Actual ([bool]$Condition)
  if (-not $Condition -and $Detail) { $script:Failures[-1] += "`n        detail:   $Detail" }
}

Write-Host '-- recovery mapping' -ForegroundColor Cyan
$expected = [ordered]@{
  'PREFLIGHT-READY'                       = @('retry',                    $false, $true)
  'PREFLIGHT-UNSUPPORTED-PLATFORM'        = @('support-guidance',         $false, $false)
  'PREFLIGHT-UNKNOWN'                     = @('support-guidance',         $false, $false)
  'PREFLIGHT-FIRMWARE-VIRT-DISABLED'      = @('firmware-guidance',        $false, $false)
  'PREFLIGHT-WINDOWS-FEATURE-MISSING'     = @('install-wsl',              $true,  $true)
  'PREFLIGHT-WINDOWS-REBOOT-REQUIRED'     = @('restart-windows',          $true,  $false)
  'PREFLIGHT-HYPERVISOR-NOT-RUNNING'      = @('restart-windows',          $true,  $false)
  'PREFLIGHT-WSL-NOT-INSTALLED'           = @('install-wsl',              $true,  $true)
  'PREFLIGHT-WSL-UPDATE-REQUIRED'         = @('update-wsl',               $true,  $true)
  'PREFLIGHT-WSL-UNHEALTHY'               = @('update-wsl',               $true,  $true)
  'PREFLIGHT-DOCKER-REMOTE-CONTEXT'       = @('docker-context-guidance',  $false, $false)
  'PREFLIGHT-DOCKER-LINUX-ENGINE-REQUIRED'= @('docker-linux-guidance',    $false, $false)
  'PREFLIGHT-DOCKER-VERSION-UNSUPPORTED'  = @('update-docker',            $false, $true)
  'PREFLIGHT-DOCKER-NOT-INSTALLED'        = @('install-docker',           $false, $true)
  'PREFLIGHT-DOCKER-STARTING'             = @('retry',                    $false, $true)
  'PREFLIGHT-DOCKER-NOT-RUNNING'          = @('start-docker',             $false, $true)
}

foreach ($code in $expected.Keys) {
  $actual = Get-PreflightRecovery -Code $code
  Assert-Equal "$code action" $expected[$code][0] $actual.ActionId
  Assert-Equal "$code elevation" $expected[$code][1] $actual.RequiresElevation
  Assert-Equal "$code automatic flag" $expected[$code][2] $actual.Automatic
  Assert-True "$code has a user label" (-not [string]::IsNullOrWhiteSpace($actual.Label))
  Assert-True "$code explains the action" (-not [string]::IsNullOrWhiteSpace($actual.Explanation))
}

$unknownThrew = $false
try { [void](Get-PreflightRecovery -Code 'PREFLIGHT-NOT-A-REAL-CODE') } catch { $unknownThrew = $true }
Assert-True 'unknown reason codes fail closed' $unknownThrew

Write-Host '-- exact command allowlist' -ForegroundColor Cyan
$programFiles = 'C:\Program Files'
$commands = [ordered]@{
  'install-wsl'     = @('wsl.exe', '--install --no-distribution')
  'update-wsl'      = @('wsl.exe', '--update')
  'install-docker'  = @('winget.exe', 'install --id Docker.DockerDesktop --exact --source winget --accept-package-agreements --accept-source-agreements --disable-interactivity')
  'update-docker'   = @('winget.exe', 'upgrade --id Docker.DockerDesktop --exact --source winget --accept-package-agreements --accept-source-agreements --disable-interactivity')
  'start-docker'    = @((Join-Path $programFiles 'Docker\Docker\Docker Desktop.exe'), '')
  'restart-windows' = @('shutdown.exe', '/r /t 0 /d p:2:4 /c AFK LocalAI prerequisite setup')
}
foreach ($action in $commands.Keys) {
  $command = Get-RecoveryCommand -ActionId $action -ProgramFilesRoot $programFiles
  Assert-Equal "$action executable" $commands[$action][0] $command.FilePath
  Assert-Equal "$action arguments" $commands[$action][1] ($command.Arguments -join ' ')
}
Assert-Equal 'retry never starts a process' $null (Get-RecoveryCommand -ActionId retry -ProgramFilesRoot $programFiles)

$invalidActionThrew = $false
try { [void](Get-RecoveryCommand -ActionId 'docker-context-use' -ProgramFilesRoot $programFiles) } catch { $invalidActionThrew = $true }
Assert-True 'non-allowlisted recovery actions fail closed' $invalidActionThrew

$modulePath = Join-Path $Root 'installer/recovery.ps1'
$module = Get-ContractText -Path $modulePath
foreach ($forbidden in @('bcdedit', 'docker\s+context\s+use', 'SwitchDaemon', 'Enable-WindowsOptionalFeature',
    'Disable-WindowsOptionalFeature', 'Set-VMProcessor', 'Set-MpPreference')) {
  Assert-True "recovery never contains forbidden mutation $forbidden" ($module -notmatch $forbidden)
}

Write-Host '-- recovery state and events' -ForegroundColor Cyan
$fixturePowerShell = (Get-Process -Id $PID).Path
function New-RecoveryFixture {
  param([string]$Script, [int]$TimeoutSec)
  $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($Script))
  [pscustomobject]@{
    FilePath = $fixturePowerShell
    Arguments = @('-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand', $encoded)
    Gui = $false
    TimeoutSec = $TimeoutSec
  }
}
$dir = Join-Path ([System.IO.Path]::GetTempPath()) ('afkai-recovery-test-' + [guid]::NewGuid().ToString('n'))
try {
  [void](New-Item -ItemType Directory -Path $dir -Force)
  $path = Get-InstallerStatePath -Root $dir
  $state = New-InstallerState
  $state.preflight = [pscustomobject]@{ overall = 'READY'; code = 'PREFLIGHT-READY' }
  Save-InstallerState -State $state -Path $path

  $events = @(Invoke-RecoveryAction -ActionId retry -DataRoot $dir -EventStream)
  $after = Import-InstallerState -Path $path
  Assert-Equal 'recovery invalidates the prior live-preflight checkpoint' $null $after.preflight
  Assert-Equal 'recovery records the action id' retry $after.recovery.action_id
  Assert-Equal 'recovery records a completed attempt' success $after.recovery.status
  Assert-Equal 'recovery increments an attempt counter' 1 $after.recovery.attempt

  $eventLines = @($events | Where-Object { "$_" -like 'AFK-EVENT:*' })
  Assert-True 'recovery emits structured events when requested' ($eventLines.Count -ge 2) ($events -join ' | ')
  foreach ($line in $eventLines) {
    $parsedEvent = "$line".Substring('AFK-EVENT:'.Length) | ConvertFrom-Json
    Assert-Equal 'event schema is versioned' 1 $parsedEvent.schema_version
    Assert-Equal 'event identifies the recovery phase' recovery $parsedEvent.phase
    Assert-True 'event contains a UTC timestamp' ("$line" -match '"timestamp_utc":"[^"]+Z"')
  }

  # Fill a real stderr pipe while stdout is still open. The child watchdog makes
  # an incorrect sequential reader fail the test instead of hanging the suite.
  $verbose = New-RecoveryFixture -TimeoutSec 15 -Script @'
$bytes = [Text.Encoding]::ASCII.GetBytes('x' * 262144)
$write = [Console]::OpenStandardError().WriteAsync($bytes, 0, $bytes.Length)
if (-not $write.Wait(4000)) { [Environment]::Exit(77) }
[Console]::Out.WriteLine('continued')
exit 0
'@
  $verboseExit = $null
  try { $verboseExit = Invoke-RecoveryProcess -Command $verbose } catch {}
  Assert-Equal 'recovery drains child stdout and stderr concurrently' 0 $verboseExit
  $reboot = New-RecoveryFixture -TimeoutSec 15 -Script 'exit 3010'
  Assert-Equal 'Windows reboot exit code is retained' 3010 (Invoke-RecoveryProcess -Command $reboot)

  $after.preflight = [pscustomobject]@{ overall = 'READY'; code = 'PREFLIGHT-READY' }
  Save-InstallerState -State $after -Path $path
  $slow = New-RecoveryFixture -TimeoutSec 2 -Script 'Start-Sleep -Seconds 9'
  $timedOut = $false
  try {
    Invoke-RecoveryAction -ActionId update-wsl -DataRoot $dir -ProcessInvoker {
      Invoke-RecoveryProcess -Command $slow
    }
  } catch {
    $timedOut = $_.Exception -is [TimeoutException]
  }
  $failed = Import-InstallerState -Path $path
  Assert-True 'a stalled recovery returns a timeout' $timedOut
  Assert-Equal 'timed-out recovery records a distinct outcome' timed-out $failed.recovery.status
  Assert-True 'timed-out recovery records its completion time' ([bool]$failed.recovery.completed_at)
  Assert-True 'timed-out recovery tells the user to check again' ($failed.recovery.error -match 'Check again')
  Assert-Equal 'timed-out recovery leaves live prerequisite status unproved' $null $failed.preflight

  # Exercise the real shell entry point with only the OS command stubbed out.
  $fixtureInstaller = New-Item -ItemType Directory -Path (Join-Path $dir 'installer')
  foreach ($file in @('Invoke-Recovery.ps1', 'installer-common.ps1', 'recovery.ps1')) {
    Copy-Item -LiteralPath (Join-Path $Root "installer/$file") -Destination $fixtureInstaller.FullName
  }
  Set-Content -LiteralPath (Join-Path $dir 'ai-common.ps1') -Value @'
function Invoke-AiProcess {
  param($FilePath, $ArgumentList, $TimeoutSec, [switch]$TerminateProcessOnly)
  if ($ArgumentList[0] -eq 'install') {
    return [pscustomobject]@{ Code = 124; TimedOut = $true; Text = 'fixture timeout' }
  }
  return [pscustomobject]@{ Code = 1; TimedOut = $false; Text = 'fixture failure' }
}
'@
  $fixtureEntry = Join-Path $fixtureInstaller.FullName 'Invoke-Recovery.ps1'
  $timeoutEvents = @(& $fixturePowerShell -NoProfile -NonInteractive -File $fixtureEntry -ActionId install-docker -DataRoot $dir -EventStream)
  Assert-Equal 'the desktop receives a distinct exit code on timeout' 21 $LASTEXITCODE
  Assert-True 'timeout events carry the timed-out outcome' ($timeoutEvents -match '"status":"timed-out"')
  & $fixturePowerShell -NoProfile -NonInteractive -File $fixtureEntry -ActionId update-docker -DataRoot $dir -EventStream | Out-Null
  Assert-Equal 'ordinary recovery failure keeps the existing exit code' 1 $LASTEXITCODE
  Assert-Equal 'ordinary recovery failure keeps its persisted status' failure (Import-InstallerState -Path $path).recovery.status
  & $fixturePowerShell -NoProfile -NonInteractive -File $fixtureEntry -ActionId retry -DataRoot $dir -EventStream | Out-Null
  Assert-Equal 'read-only retry keeps the existing exit code' 0 $LASTEXITCODE
} finally {
  Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
}

$entryPath = Join-Path $Root 'installer/Invoke-Recovery.ps1'
Assert-True 'shell-facing recovery entry point exists' (Test-Path -LiteralPath $entryPath -PathType Leaf)
if (Test-Path -LiteralPath $entryPath -PathType Leaf) {
  $entry = Get-ContractText -Path $entryPath
  foreach ($exitCode in @(0, 10, 20, 1)) {
    Assert-True "recovery entry point defines exit $exitCode" ($entry -match "exit\s+$exitCode\b")
  }
  Assert-True 'elevated recovery hides the Windows PowerShell window' ($entry -match 'WindowStyle.+Hidden')
}

$orchestrator = Get-ContractText -Path (Join-Path $Root 'installer/Install-LocalAI.ps1')
Assert-True 'orchestrator accepts EventStream' ($orchestrator -match '\[switch\]\$EventStream')
Assert-True 'orchestrator accepts LegacyInstallRoot' ($orchestrator -match '\[string\]\$LegacyInstallRoot')
foreach ($kind in @('phase-start', 'phase-success', 'phase-failure', 'checkpoint')) {
  Assert-True "orchestrator emits $kind events" ($orchestrator -match "Write-InstallerEvent[\s\S]{0,180}$kind")
}

Write-Host ''
if ($script:Fail -gt 0) {
  Write-Host "FAILURES ($script:Fail):" -ForegroundColor Red
  foreach ($failure in $script:Failures) { Write-Host "  - $failure" -ForegroundColor Red }
  Write-Host "RECOVERY TESTS FAILED: $script:Pass passed, $script:Fail failed." -ForegroundColor Red
  exit 1
}
Write-Host "RECOVERY TESTS PASSED: $script:Pass passed, 0 failed." -ForegroundColor Green
exit 0
