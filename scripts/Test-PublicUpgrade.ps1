#requires -Version 7.0
<#
  Upgrades the installer people actually downloaded to the exact candidate file.
  Test-LifecycleUpgrade.ps1 compiles both of its installers itself, so it proves the
  setup logic but not these bytes. This uses the production identity and therefore
  runs only where AFK LocalAI has never been installed, such as a hosted runner.
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory)][string]$PublicInstaller,
  [Parameter(Mandatory)][string]$InstallerPath,
  [Parameter(Mandatory)][string]$ExpectedSha256,
  [Parameter(Mandatory)][string]$ReportPath
)

$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $PSScriptRoot 'lifecycle-common.ps1')

# v0.2.0-rc1 as published: https://github.com/allusionsafk/afk-ai/releases/tag/v0.2.0-rc1
$publicVersion = '0.2.0-rc1'
$publicSha256 = 'E380AA5C70BC4820DF9F6C93E9D0602A3E9D0DF501586090FACB67C4F7C7447A'
$public = (Resolve-Path -LiteralPath $PublicInstaller).Path
$candidate = (Resolve-Path -LiteralPath $InstallerPath).Path
[void](Assert-ExpectedDigest -Path $public -ExpectedSha256 $publicSha256)
$hash = Assert-ExpectedDigest -Path $candidate -ExpectedSha256 $ExpectedSha256
$version = Get-Content -LiteralPath (Join-Path $Root 'installer/version.json') -Raw | ConvertFrom-Json
if ("$($version.display_version)" -eq $publicVersion) { throw "The candidate still carries the published version '$publicVersion'." }

$installRoot = Join-Path $env:LOCALAPPDATA 'Programs/AFK LocalAI'
$userData = Join-Path $env:LOCALAPPDATA 'AFK LocalAI'
$uninstallKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{8A8A2D4D-CE75-4A2D-A39B-56B4206F93D0}_is1'
foreach ($path in $installRoot, $userData, $uninstallKey) {
  if (Test-Path -LiteralPath $path) { throw "AFK LocalAI has already been used here ('$path'). This test refuses to touch it." }
}
[void](New-Item -ItemType Directory -Path (Split-Path -Parent ([IO.Path]::GetFullPath($ReportPath))) -Force)

$evidence = [ordered]@{
  digest_verified = $true
  installer_exit_zero = $false
  executable_present = $false
  version_matches = $false
  self_test_passed = $false
  owned_runtime_verified = $false
  published_version_was_installed = $false
  shipped_files_replaced = $false
  uninstall_entry_present = $false
  start_menu_present = $false
  uninstaller_exit_zero = $false
  program_files_removed = $false
  state_preserved = $false
}
$silent = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/NOCANCEL', '/TASKS=')
$uninstaller = Join-Path $installRoot 'unins000.exe'
$sentinel = Join-Path $userData 'State/kept-by-the-person.txt'
$failure = $null
try {
  $first = Invoke-BoundedProcess -FilePath $public -Arguments $silent -TimeoutSeconds 900
  if ($first.ExitCode -ne 0) { throw "The published installer exited $($first.ExitCode)." }
  $evidence.published_version_was_installed = "$((Get-ItemProperty -LiteralPath $uninstallKey).DisplayVersion)" -eq $publicVersion

  [void](New-Item -ItemType Directory -Path (Split-Path -Parent $sentinel) -Force)
  [IO.File]::WriteAllText($sentinel, 'mine')
  # A module only the older program folder has must not stay importable.
  $stale = Join-Path $installRoot 'src/localai/left_by_rc1.py'
  [IO.File]::WriteAllText($stale, 'raise SystemExit(1)')

  $upgrade = Invoke-BoundedProcess -FilePath $candidate -Arguments $silent -TimeoutSeconds 900
  $evidence.installer_exit_zero = $upgrade.ExitCode -eq 0
  $registration = Get-ItemProperty -LiteralPath $uninstallKey -ErrorAction Stop
  $exe = Join-Path $installRoot 'AFKLocalAI.exe'
  $evidence.executable_present = Test-Path -LiteralPath $exe -PathType Leaf
  $evidence.version_matches = "$($registration.DisplayVersion)" -eq "$($version.display_version)" -and
    ([Diagnostics.FileVersionInfo]::GetVersionInfo($exe)).FileVersion -eq "$($version.file_version)"
  $evidence.uninstall_entry_present = -not [string]::IsNullOrWhiteSpace($registration.UninstallString)
  $evidence.start_menu_present = Test-Path -LiteralPath (Join-Path $env:APPDATA 'Microsoft/Windows/Start Menu/Programs/AFK LocalAI/AFK LocalAI.lnk') -PathType Leaf
  $evidence.shipped_files_replaced = -not (Test-Path -LiteralPath $stale)

  $scratch = Join-Path ([IO.Path]::GetTempPath()) ('afk-public-upgrade-' + [guid]::NewGuid().ToString('n'))
  [void](New-Item -ItemType Directory -Path $scratch)
  $selfTest = Invoke-BoundedProcess -FilePath $exe -Arguments @('--self-test', '--data-root', $scratch) -TimeoutSeconds 120 -CaptureOutput
  $evidence.self_test_passed = $selfTest.ExitCode -eq 0 -and [bool]($selfTest.StandardOutput | ConvertFrom-Json).success
  $evidence.owned_runtime_verified = Test-OwnedRuntime -InstallRoot $installRoot -DataRoot $scratch

  $removal = Invoke-BoundedProcess -FilePath $uninstaller -Arguments @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART') -TimeoutSeconds 600
  $evidence.uninstaller_exit_zero = $removal.ExitCode -eq 0
  $evidence.program_files_removed = Wait-PathAbsent -Path $installRoot -TimeoutSeconds 30
  $evidence.state_preserved = (Test-Path -LiteralPath $sentinel -PathType Leaf) -and [IO.File]::ReadAllText($sentinel) -eq 'mine'
} catch {
  $failure = $_.Exception.Message
}

$certified = $false
try { $certified = Assert-LifecycleEvidence -Evidence $evidence } catch { if (-not $failure) { $failure = $_.Exception.Message } }
$result = [ordered]@{
  schema_version = 1
  test_kind = 'published-release-upgrade'
  predecessor_version = $publicVersion
  predecessor_sha256 = $publicSha256
  candidate_version = $version.display_version
  candidate_sha256 = $hash
  certified = [bool]$certified
  evidence = $evidence
  failure = $failure
}
$result | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $ReportPath -Encoding utf8
if (-not $certified) { throw "Published-release upgrade failed: $failure" }
$result
