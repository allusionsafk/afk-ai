#requires -Version 5.1
<#
  tests/Test-InstallerFirewall.ps1 - the firewall rule is part of setup's security
  invariant, and setup must prove it on Windows PowerShell 5.1.

  Independent review of PR #24 reproduced: setup binds Ollama to 0.0.0.0, runs on
  inbox Windows PowerShell 5.1, and skipped the firewall step whenever pwsh.exe
  was absent - then told the user the services were "loopback-only". These cases
  pin the corrected behaviour:

  - the firewall tool and setup's scripts parse on Windows PowerShell 5.1;
  - the rule is judged from what Windows reports, field by field;
  - the secure phase runs the tool on the current (5.1) host, reads the rule
    back, and fails when it cannot be verified - whatever the tool's exit code;
  - no unverified "loopback-only" / "no LAN exposure" claim remains.

  Fixture-only: nothing here reads or changes this PC's firewall.
  Invoke-Checks runs this file with powershell.exe, not pwsh.

  Exit code 0 = all cases passed; 1 = at least one failed.
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$script:Pass = 0
$script:Fail = 0
$script:Failures = New-Object System.Collections.Generic.List[string]

function Assert-True {
  param([Parameter(Mandatory)][string]$Case, $Condition, [string]$Detail = '')
  if ([bool]$Condition) { $script:Pass++; return }
  $script:Fail++
  if ($Detail) { $script:Failures.Add("$Case`n        $Detail") } else { $script:Failures.Add($Case) }
}

function Read-Text([string]$Relative) {
  return [IO.File]::ReadAllText((Join-Path $Root $Relative))
}

Assert-True 'this suite runs on Windows PowerShell 5.1 (Desktop), not PowerShell 7' (
  $PSVersionTable.PSEdition -eq 'Desktop' -and $PSVersionTable.PSVersion.Major -eq 5) "edition $($PSVersionTable.PSEdition) $($PSVersionTable.PSVersion)"

# --------------------------------------------------------------- 5.1 parse
Write-Host '-- Windows PowerShell 5.1 parse' -ForegroundColor Cyan
foreach ($relative in @('ai-firewall.ps1', 'ai-common.ps1', 'installer/installer-common.ps1', 'installer/Install-LocalAI.ps1')) {
  $tokens = $null
  $errors = $null
  [void][System.Management.Automation.Language.Parser]::ParseFile((Join-Path $Root $relative), [ref]$tokens, [ref]$errors)
  Assert-True "$relative parses on Windows PowerShell 5.1" (-not $errors) (($errors | ForEach-Object { $_.Message }) -join '; ')
}
$firewallText = Read-Text 'ai-firewall.ps1'
Assert-True 'ai-firewall.ps1 no longer requires PowerShell 7' ($firewallText -match '^#requires -Version 5\.1\r?\n')

. (Join-Path $Root 'ai-common.ps1')
. (Join-Path $Root 'installer/installer-common.ps1')

# ------------------------------------------------ rule values mirror the tool
Write-Host '-- rule identity mirrors ai-firewall.ps1' -ForegroundColor Cyan
$toolRuleId = [regex]::Match($firewallText, "(?m)^\`$PhysicalBlockRuleId = '([^']+)'").Groups[1].Value
$toolPorts = [regex]::Match($firewallText, '(?m)^\$LocalAIPorts = @\(([^)]+)\)').Groups[1].Value -split '\s*,\s*' | ForEach-Object { [int]$_ }
Assert-True 'rule id matches the tool' ($toolRuleId -and $toolRuleId -eq $script:AfkBlockRuleId) "tool '$toolRuleId' vs '$script:AfkBlockRuleId'"
Assert-True 'blocked ports match the tool' ((@($toolPorts) -join ',') -eq (@($script:AfkBlockedPorts) -join ',')) "tool '$(@($toolPorts) -join ',')'"
Assert-True 'blocked ports include Ollama 11434' (@($script:AfkBlockedPorts) -contains 11434)
Assert-True 'adapter filter matches the tool' ($firewallText.Contains("-notmatch '$script:AfkNonPhysicalAdapterPattern'"))

# ------------------------------------------------------- rule validation
Write-Host '-- rule validation' -ForegroundColor Cyan
$adapters = @('Ethernet', 'Wi-Fi')
function New-Rule([hashtable]$Override = @{}) {
  $rule = [ordered]@{
    Enabled = 'True'; Direction = 'Inbound'; Action = 'Block'; Protocol = 'TCP'
    LocalPort = @('3000', '8888', '11434', '8080', '8880', '8188')
    InterfaceAlias = @('Ethernet', 'Wi-Fi'); RemoteAddress = @('Any'); Program = 'Any'
  }
  foreach ($key in $Override.Keys) { $rule[$key] = $Override[$key] }
  return [pscustomobject]$rule
}
function Get-Problems($Rule, [string[]]$Physical = $adapters) {
  return @(Get-AfkFirewallRuleProblems -Rule $Rule -PhysicalAdapters $Physical)
}

$ok = Get-Problems (New-Rule)
Assert-True 'a conforming rule has no problems' ($ok.Count -eq 0) ($ok -join '; ')
Assert-True 'a single port range covering every port is accepted' ((Get-Problems (New-Rule @{ LocalPort = @('3000-12000') })).Count -eq 0)
Assert-True 'Protocol Any is accepted' ((Get-Problems (New-Rule @{ Protocol = 'Any' })).Count -eq 0)

$cases = [ordered]@{
  'a missing rule'                        = @{ Rule = $null; Expect = 'does not exist' }
  'a disabled rule'                       = @{ Rule = (New-Rule @{ Enabled = 'False' }); Expect = 'not enabled' }
  'an outbound rule'                      = @{ Rule = (New-Rule @{ Direction = 'Outbound' }); Expect = 'not inbound' }
  'an allow rule'                         = @{ Rule = (New-Rule @{ Action = 'Allow' }); Expect = 'does not block' }
  'a UDP rule'                            = @{ Rule = (New-Rule @{ Protocol = 'UDP' }); Expect = 'TCP' }
  'a rule without Ollama 11434'           = @{ Rule = (New-Rule @{ LocalPort = @('3000', '8888', '8080', '8880', '8188') }); Expect = '11434' }
  'a rule with no ports'                  = @{ Rule = (New-Rule @{ LocalPort = @() }); Expect = '11434' }
  'a rule limited to some remote hosts'   = @{ Rule = (New-Rule @{ RemoteAddress = @('10.0.0.0/255.0.0.0') }); Expect = 'remote addresses' }
  'a rule limited to one program'         = @{ Rule = (New-Rule @{ Program = 'C:\Tools\other.exe' }); Expect = 'one program' }
  'a rule on every interface'             = @{ Rule = (New-Rule @{ InterfaceAlias = @('Any') }); Expect = 'not scoped to physical' }
  'a rule with no interface scope'        = @{ Rule = (New-Rule @{ InterfaceAlias = @() }); Expect = 'not scoped to physical' }
  'a rule that also covers WSL'           = @{ Rule = (New-Rule @{ InterfaceAlias = @('Ethernet', 'Wi-Fi', 'vEthernet (WSL)') }); Expect = 'virtual adapter' }
  'a rule missing a physical adapter'     = @{ Rule = (New-Rule @{ InterfaceAlias = @('Ethernet') }); Expect = 'physical network adapter' }
}
foreach ($case in $cases.GetEnumerator()) {
  $problems = Get-Problems $case.Value.Rule
  Assert-True "$($case.Key) is not verified" ($problems.Count -gt 0 -and ($problems -join '; ') -match [regex]::Escape($case.Value.Expect)) ($problems -join '; ')
}
$noAdapters = Get-Problems (New-Rule) @()
Assert-True 'no physical adapters to check against is not verified' ($noAdapters.Count -gt 0)

# ------------------------------------------- self-elevation command quoting
# Delta review of PR #24 reproduced: ai-firewall.ps1 put the script and log paths
# inside single-quoted literals of the elevated -Command unescaped, so a path with
# an apostrophe (a profile folder named O'Brien) broke the command, the rule was never applied,
# and setup - which requires a verified rule - could never finish. The child is
# launched here exactly as Invoke-SelfElevatedApply launches it, minus -Verb RunAs,
# and runs a harmless stub in place of the firewall tool.
Write-Host '-- self-elevation quoting (paths with apostrophes)' -ForegroundColor Cyan
$firewallAst = [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $Root 'ai-firewall.ps1'), [ref]$null, [ref]$null)
$argumentsAst = $firewallAst.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-SelfElevatedApplyArguments' }, $true)
$elevateAst = $firewallAst.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Invoke-SelfElevatedApply' }, $true)
Assert-True 'the elevated command is built by Get-SelfElevatedApplyArguments' $argumentsAst
Assert-True 'elevation launches exactly those arguments' (
  $elevateAst -and
  $elevateAst.Extent.Text -match '\$cmdArgs = Get-SelfElevatedApplyArguments -ScriptPath \$PSCommandPath -LogPath \$logPath' -and
  $elevateAst.Extent.Text -match 'Start-Process -FilePath \$hostExe -Verb RunAs -ArgumentList \$cmdArgs')
if ($argumentsAst) {
  . ([scriptblock]::Create($argumentsAst.Extent.Text))
  $rsquo = [string][char]0x2019
  $eUmlaut = [string][char]0x00EB
  $pathCases = [ordered]@{
    'an ordinary path'          = 'Ordinary'
    'an ASCII apostrophe'       = "O'Brien"
    'a typographic apostrophe'  = "O${rsquo}Brien"
    'spaces and an apostrophe'  = "Mary O'Brien Smith\AFK LocalAI"
    'non-ASCII and apostrophes' = "Zo${eUmlaut} O'Brien-O${rsquo}Neil"
  }
  # Elevation prefers pwsh.exe when present and falls back to powershell.exe;
  # the child parses the command, so prove both hosts that can be chosen.
  $childHosts = @((Get-Process -Id $PID).Path)
  $pwshHost = Get-Command 'pwsh.exe' -ErrorAction SilentlyContinue
  if ($pwshHost) { $childHosts += $pwshHost.Source }
  $probeRoot = Join-Path ([IO.Path]::GetTempPath()) ('afk-elevation-' + [guid]::NewGuid().ToString('n'))
  $previousProbe = $env:AFK_ELEVATION_PROBE
  try {
    foreach ($childHost in $childHosts) {
      $hostName = [IO.Path]::GetFileName($childHost)
      foreach ($case in $pathCases.GetEnumerator()) {
        $caseRoot = Join-Path (Join-Path $probeRoot ([guid]::NewGuid().ToString('n'))) $case.Value
        $scriptPath = Join-Path $caseRoot 'ai-firewall.ps1'
        $logPath = Join-Path (Join-Path $caseRoot 'logs') 'firewall-apply.log'
        $record = Join-Path $probeRoot ([guid]::NewGuid().ToString('n') + '.txt')
        [void](New-Item -ItemType Directory -Path (Split-Path -Parent $logPath) -Force)
        [IO.File]::WriteAllText($scriptPath, (@(
          'param([switch]$Apply, [switch]$NoSelfElevate)',
          '[IO.File]::WriteAllText($env:AFK_ELEVATION_PROBE, ("{0}|{1}|{2}" -f $PSCommandPath, $Apply, $NoSelfElevate), [Text.Encoding]::UTF8)',
          "Write-Output 'elevated-child-reached'",
          'exit 0') -join "`r`n"), [Text.Encoding]::ASCII)
        $env:AFK_ELEVATION_PROBE = $record
        $child = Start-Process -FilePath $childHost -ArgumentList (Get-SelfElevatedApplyArguments -ScriptPath $scriptPath -LogPath $logPath) `
          -Wait -PassThru -WindowStyle Hidden
        $label = "$hostName, $($case.Key)"
        Assert-True "elevated child is reached ($label)" ($child.ExitCode -eq 0 -and (Test-Path -LiteralPath $record)) "exit $($child.ExitCode)"
        $seen = if (Test-Path -LiteralPath $record) { [IO.File]::ReadAllText($record, [Text.Encoding]::UTF8) } else { '' }
        Assert-True "script path arrives intact with -Apply -NoSelfElevate ($label)" ($seen -ceq "$scriptPath|True|True") "saw '$seen'"
        $logged = if (Test-Path -LiteralPath $logPath) { Get-Content -LiteralPath $logPath -Raw } else { '' }
        Assert-True "log path arrives intact ($label)" ("$logged" -match 'elevated-child-reached') "log at expected path: $(Test-Path -LiteralPath $logPath)"
      }
    }
  } finally {
    $env:AFK_ELEVATION_PROBE = $previousProbe
    if (Test-Path -LiteralPath $probeRoot) { Remove-Item -LiteralPath $probeRoot -Recurse -Force -ErrorAction SilentlyContinue }
  }
}

# ------------------------------------------------------------ the secure phase
Write-Host '-- secure phase (extracted from Install-LocalAI.ps1)' -ForegroundColor Cyan
$installer = Join-Path $Root 'installer/Install-LocalAI.ps1'
$ast = [System.Management.Automation.Language.Parser]::ParseFile($installer, [ref]$null, [ref]$null)
$secureAst = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Invoke-PhaseSecure' }, $true)
Assert-True 'Invoke-PhaseSecure exists' $secureAst
. ([scriptblock]::Create($secureAst.Extent.Text))

$RepoRoot = $Root
$script:Calls = New-Object System.Collections.Generic.List[object]
$script:ToolExit = 0
$script:RuleFixture = $null
function Write-Card { param($Title, $Lines) $script:Cards += @($Lines) }
function Write-Host { param([Parameter(ValueFromRemainingArguments)]$Rest) $script:Printed += @("$($Rest | Select-Object -First 1)") }
function Invoke-AiProcess {
  param([string]$FilePath, [string[]]$ArgumentList, [int]$TimeoutSec, [string]$WorkingDirectory)
  $script:Calls.Add([pscustomobject]@{ FilePath = $FilePath; ArgumentList = @($ArgumentList) })
  if ($FilePath -eq 'netsh') { return [pscustomobject]@{ Code = 0; Text = '' } }
  return [pscustomobject]@{ Code = $script:ToolExit; Text = '' }
}
function Get-AfkFirewallRuleEvidence { return $script:RuleFixture }
function Get-AfkPhysicalAdapterAliases { return @('Ethernet', 'Wi-Fi') }

function Invoke-Secure([int]$ToolExit, $Rule, [switch]$WhatIf) {
  $script:Calls.Clear()
  $script:Cards = @()
  $script:Printed = @()
  $script:ToolExit = $ToolExit
  $script:RuleFixture = $Rule
  try {
    if ($WhatIf) { Invoke-PhaseSecure -WhatIf } else { Invoke-PhaseSecure }
    return $null
  } catch {
    return $_.Exception.Message
  }
}

$missing = Invoke-Secure -ToolExit 0 -Rule $null
Assert-True 'a missing rule fails setup even when the tool exits 0' ($missing) 'no failure'
Assert-True 'the failure names the exposed model runtime port' ("$missing" -match '11434')
Assert-True 'the failure states the exposure plainly' ("$missing" -match 'may be able to reach the model runtime')
Assert-True 'a missing rule is never reported as verified' (-not (@($script:Printed) -match 'verified'))

$declined = Invoke-Secure -ToolExit 2 -Rule $null
Assert-True 'a declined or failed apply fails setup' ($declined)
$stale = Invoke-Secure -ToolExit 2 -Rule (New-Rule)
Assert-True 'a failed apply cannot rely on old evidence' ($stale)
$disabled = Invoke-Secure -ToolExit 0 -Rule (New-Rule @{ Enabled = 'False' })
Assert-True 'a rule that exists but is disabled fails setup' ("$disabled" -match 'not enabled')

$verified = Invoke-Secure -ToolExit 1 -Rule (New-Rule)
Assert-True 'a verified rule lets setup continue' ($null -eq $verified) "$verified"
Assert-True 'a verified rule is reported as verified' (@($script:Printed) -match 'rule verified')
$toolCall = @($script:Calls | Where-Object { @($_.ArgumentList) -contains '-Apply' }) | Select-Object -First 1
Assert-True 'the firewall tool is applied' ($toolCall -and (@($toolCall.ArgumentList) -match 'ai-firewall\.ps1$'))
Assert-True 'the firewall tool runs on the current PowerShell host, not pwsh' (
  $toolCall -and $toolCall.FilePath -eq (Get-Process -Id $PID).Path -and $toolCall.FilePath -notmatch 'pwsh') "$($toolCall.FilePath)"

$dryRun = Invoke-Secure -ToolExit 0 -Rule $null -WhatIf
Assert-True 'a dry run changes no firewall and claims nothing' ($null -eq $dryRun -and -not @($script:Calls | Where-Object { @($_.ArgumentList) -contains '-Apply' }).Count)

# ------------------------------------------------------------- false copy
$plan = [IO.File]::ReadAllText($installer).Split([string[]]@('$Phases = @('), [StringSplitOptions]::None)[1]
Assert-True 'protection precedes runtime setup' ($plan -match "(?s)Name = 'secure'.*Name = 'runtime'.*Name = 'ollama-docker'.*Name = 'pulls'")
Assert-True 'resume never trusts a previous protection check' ($script:InstallerAlwaysRunPhases -contains 'secure')

# Exercise the real decision twice. Only the adapter inventory changes between
# secure and provisioning. Never launch the installer or persist host settings.
$ollamaAst = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Invoke-PhaseOllamaDocker' }, $true)
function Test-BindingGate([bool]$AddAdapter) {
  . ([scriptblock]::Create($ollamaAst.Extent.Text))
  $State = @{ intent = @() }
  $fixture = @{ Aliases = @('Ethernet', 'Wi-Fi'); Binds = 0 }
  function Get-AfkPhysicalAdapterAliases { return $fixture.Aliases }
  function Install-WithWinget { param($Id) }
  function Set-OllamaHostEnv { $fixture.Binds++ }
  function Add-OllamaUserOrigin { throw 'Unexpected web setup' }
  function Get-Command { param($Name, $ErrorAction) return ($Name -eq 'docker.exe') }
  function Assert-EnvironmentReady { throw 'Unexpected environment preflight' }

  $failure = Invoke-Secure -ToolExit 0 -Rule (New-Rule)
  Assert-True "secure succeeds before provisioning (add adapter: $AddAdapter)" ($null -eq $failure) "$failure"
  if ($AddAdapter) { $fixture.Aliases += 'USB Ethernet' }
  $failure = $null
  try { Invoke-PhaseOllamaDocker } catch { $failure = $_.Exception.Message }
  if ($AddAdapter) {
    Assert-True 'uncovered adapter requires Repair' ($failure -like 'Network protection changed.*Repair*') "$failure"
    Assert-True 'uncovered adapter prevents any binding' ($fixture.Binds -eq 0) "calls: $($fixture.Binds)"
  } else {
    Assert-True 'unchanged adapters allow exactly one binding' ($null -eq $failure -and $fixture.Binds -eq 1) "$failure"
  }
}
Test-BindingGate -AddAdapter $false
Test-BindingGate -AddAdapter $true
Write-Host '-- no unverified security claims' -ForegroundColor Cyan
$setupText = [IO.File]::ReadAllText($installer)
foreach ($claim in @('loopback[- ]only', 'no LAN exposure', 'bind to loopback', 'firewall hardening skipped', 'pwsh\.exe')) {
  Assert-True "setup does not say '$claim'" ($setupText -notmatch "(?i)$claim")
}
Assert-True 'the secure phase fails on unverified evidence' (
  $secureAst.Extent.Text -match 'Get-AfkFirewallRuleProblems' -and $secureAst.Extent.Text -match '\bthrow\b')

Write-Host ''
if ($script:Fail -gt 0) {
  Write-Host "FAILURES ($script:Fail):" -ForegroundColor Red
  foreach ($failure in $script:Failures) { Microsoft.PowerShell.Utility\Write-Host "  - $failure" -ForegroundColor Red }
  Microsoft.PowerShell.Utility\Write-Host "FIREWALL TESTS FAILED: $script:Pass passed, $script:Fail failed."
  exit 1
}
Microsoft.PowerShell.Utility\Write-Host "FIREWALL TESTS PASSED: $script:Pass passed, 0 failed."
exit 0
