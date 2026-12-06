<#
.SYNOPSIS
  Azella installer for Windows (native Python or Docker Desktop).
.EXAMPLE
  .\install.ps1 -Profile Automation
  .\install.ps1 -Profile Full -Mode docker
  .\install.ps1 -Profile Custom -Modules telegram,automation,knowledge
.NOTES
  For an always-on server WSL2 (./install.sh inside Ubuntu) is recommended: systemd
  services, log rotation and OCR packages are simpler there.
#>
[CmdletBinding()]
param(
  [ValidateSet('Minimal','Telegram','Discord','Bots','Automation','Studio','Home-Server','Distributed','Full','Custom')]
  [string]$Profile = 'Automation',
  [string]$Modules = '',
  [ValidateSet('native','docker','auto')]
  [string]$Mode = 'native',
  [string]$AzellaHome = "$env:USERPROFILE\.azella",
  [ValidateSet('','public','private','worker')]
  [string]$Role = '',
  [switch]$DryRun,
  [switch]$CheckOnly,
  [switch]$Start,
  [switch]$Yes
)
$ErrorActionPreference = 'Stop'
$Source = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not (Test-Path "$Source\installer\azella_cli\__main__.py")) { throw 'Run install.ps1 from an Azella checkout.' }

function Find-Python {
  foreach ($candidate in @(@('py','-3.12'), @('py','-3.13'), @('python'))) {
    try {
      $exe = $candidate[0]; $rest = @($candidate | Select-Object -Skip 1)
      & $exe @rest -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" 2>$null
      if ($LASTEXITCODE -eq 0) { return ,$candidate }
    } catch { }
  }
  return $null
}
$py = Find-Python
if (-not $py) { throw 'Python 3.12+ is required: winget install Python.Python.3.12 (then open a new terminal).' }
$pyExe = $py[0]; $pyArgs = @($py | Select-Object -Skip 1)

$argsList = @('-m','azella_cli','--home',$AzellaHome,'setup','--source',$Source,'--profile',$Profile.ToLower(),'--mode',$Mode,'--no-systemd')
if ($Modules) { $argsList += @('--modules', $Modules) }
if ($Role) { $argsList += @('--role', $Role) }
if ($DryRun) { $argsList += '--dry-run' }
if ($CheckOnly) { $argsList += '--check-only' }
if ($Start) { $argsList += '--start' }
if ($Yes) { $argsList += '--yes' }
$env:PYTHONPATH = "$Source\installer"
& $pyExe @pyArgs @argsList
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$cli = Join-Path $AzellaHome 'venv\Scripts\azella.exe'
if (Test-Path $cli) { Write-Host "Done. Run: & '$cli' status   (or add $AzellaHome\venv\Scripts to PATH)" }
