$ErrorActionPreference = 'Stop'
$log = 'C:\ProgramData\KingdeeSetup\drive-setup.log'
$setupLog = Join-Path $env:TEMP 'K3Setup.log'
$setupExe = 'C:\KingdeeSetup\extract\K3Cloud_DVD_9.2_ENT\KDSetup\Kingdee.K3.Setup.exe'
$click = Join-Path $PSScriptRoot 'click-setup.ps1'

function Write-Log($msg) {
  $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
  Add-Content -Path $log -Value $line -Encoding UTF8
}

function Get-SetupWindow {
  Add-Type -AssemblyName UIAutomationClient
  Add-Type -AssemblyName UIAutomationTypes
  $root = [System.Windows.Automation.AutomationElement]::RootElement
  $cond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::NameProperty, 'KingdeeAIG Install')
  return $root.FindFirst([System.Windows.Automation.TreeScope]::Children, $cond)
}

function Find-ById($win, $id) {
  $idCond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::AutomationIdProperty, $id)
  return $win.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $idCond)
}

function Click-Id($id) {
  & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $click -AutomationId $id
  if ($LASTEXITCODE -ne 0) { throw "click failed $id" }
}

Add-Type @"
using System;
using System.Runtime.InteropServices;
public class K3MouseDlg {
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
  [DllImport("user32.dll")] public static extern void mouse_event(int dwFlags, int dx, int dy, int dwData, int dwExtraInfo);
}
"@

function Click-DialogOk {
  Add-Type -AssemblyName UIAutomationClient
  Add-Type -AssemblyName UIAutomationTypes
  $root = [System.Windows.Automation.AutomationElement]::RootElement
  $windows = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
  foreach ($w in $windows) {
    $name = $w.Current.Name
    if ($name -eq 'KingdeeAIG Install') { continue }
    foreach ($label in @('确定', 'OK', '是', 'Yes')) {
      $cond = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::NameProperty, $label)
      $btn = $w.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cond)
      if ($btn -and $btn.Current.IsEnabled) {
        $rect = $btn.Current.BoundingRectangle
        if ($rect.IsEmpty) { continue }
        $x = [int]($rect.X + $rect.Width / 2)
        $y = [int]($rect.Y + $rect.Height / 2)
        [K3MouseDlg]::SetCursorPos($x, $y) | Out-Null
        [K3MouseDlg]::mouse_event(0x02, 0, 0, 0, 0)
        Start-Sleep -Milliseconds 40
        [K3MouseDlg]::mouse_event(0x04, 0, 0, 0, 0)
        Write-Log ("dialog click " + $label + " on " + $name)
        return $true
      }
    }
  }
  return $false
}

function Set-ToggleByLabel($win, $label, $wantOn) {
  $cond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::NameProperty, $label)
  $text = $win.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cond)
  if (-not $text) { return }
  $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
  $box = $walker.GetParent($text)
  if (-not $box) { return }
  $pattern = $null
  if (-not $box.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$pattern)) { return }
  $isOn = $pattern.Current.ToggleState -eq [System.Windows.Automation.ToggleState]::On
  if ($isOn -ne $wantOn -and $box.Current.IsEnabled) {
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $click -Name $label
    Write-Log ("toggle " + $label + " wantOn=" + $wantOn)
  }
}

New-Item -ItemType Directory -Force -Path 'C:\ProgramData\KingdeeSetup' | Out-Null
if (Test-Path $log) { Remove-Item $log -Force }
if (-not (Test-Path $setupExe)) { throw "missing $setupExe" }

$image = 'C:\KingdeeSetup\extract\K3Cloud_DVD_9.2_ENT\KDSetup\Resources\安装图片_01.png'
if (-not (Test-Path -LiteralPath $image)) { throw 'GBK extract missing 安装图片_01.png' }

Write-Log 'START setup'
Start-Process -FilePath $setupExe -Verb RunAs | Out-Null

$deadline = (Get-Date).AddMinutes(45)
$started = $false
while ((Get-Date) -lt $deadline) {
  if ((Test-Path $setupLog) -and (Select-String -Path $setupLog -Pattern 'End Setup Session' -Quiet)) {
    Write-Log 'setup log ended'
    break
  }
  [void](Click-DialogOk)
  $win = Get-SetupWindow
  if (-not $win) {
    Start-Sleep -Seconds 2
    continue
  }
  $complete = Find-ById $win 'btnComplete'
  if ($complete -and $complete.Current.IsEnabled) {
    Click-Id 'btnComplete'
    Write-Log 'clicked finish'
    break
  }
  $setupBtn = Find-ById $win 'btnSetup'
  if (-not $started -and $setupBtn -and $setupBtn.Current.IsEnabled) {
    Click-Id 'btnSetup'
    $started = $true
    Write-Log 'clicked start'
    Start-Sleep -Seconds 1
    continue
  }
  Set-ToggleByLabel $win 'Retail transaction middleware' $false
  Set-ToggleByLabel $win 'BBC' $false
  $next = Find-ById $win 'btnNext'
  if ($next -and $next.Current.IsEnabled) {
    # EULA next stays disabled until the agreement box is checked.
    $checks = $win.FindAll(
      [System.Windows.Automation.TreeScope]::Descendants,
      (New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
        [System.Windows.Automation.ControlType]::CheckBox)))
    foreach ($box in $checks) {
      $pattern = $null
      if ($box.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$pattern)) {
        if ($pattern.Current.ToggleState -ne [System.Windows.Automation.ToggleState]::On -and $box.Current.IsEnabled) {
          $label = $box.Current.Name
          if ($label -match '阅读|接受|agree|Agree|协议') {
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $click -Name $label
            Write-Log ("checked " + $label)
          }
        }
      }
    }
    $next = Find-ById (Get-SetupWindow) 'btnNext'
    if ($next -and $next.Current.IsEnabled) {
      Click-Id 'btnNext'
      Write-Log 'clicked next'
    }
  }
  Start-Sleep -Seconds 2
}

if (-not ((Test-Path $setupLog) -and (Select-String -Path $setupLog -Pattern 'End Setup Session' -Quiet))) {
  Write-Log 'TIMEOUT'
  exit 1
}
Write-Log 'DONE'
exit 0
