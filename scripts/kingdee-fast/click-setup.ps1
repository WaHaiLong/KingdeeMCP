param(
  [string]$AutomationId = '',
  [string]$Name = ''
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class K3Mouse {
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
  [DllImport("user32.dll")] public static extern void mouse_event(int dwFlags, int dx, int dy, int dwData, int dwExtraInfo);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
}
"@

function Find-SetupWindow {
  $root = [System.Windows.Automation.AutomationElement]::RootElement
  $cond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::NameProperty, 'KingdeeAIG Install')
  return $root.FindFirst([System.Windows.Automation.TreeScope]::Children, $cond)
}

function Click-Element($win, $el) {
  $hwnd = [IntPtr]$win.Current.NativeWindowHandle
  [K3Mouse]::ShowWindow($hwnd, 9) | Out-Null
  [K3Mouse]::SetForegroundWindow($hwnd) | Out-Null
  Start-Sleep -Milliseconds 200
  $rect = $el.Current.BoundingRectangle
  if ($rect.IsEmpty) { throw 'EMPTY_RECT' }
  $x = [int]($rect.X + $rect.Width / 2)
  $y = [int]($rect.Y + $rect.Height / 2)
  [K3Mouse]::SetCursorPos($x, $y) | Out-Null
  Start-Sleep -Milliseconds 80
  [K3Mouse]::mouse_event(0x02, 0, 0, 0, 0)
  Start-Sleep -Milliseconds 40
  [K3Mouse]::mouse_event(0x04, 0, 0, 0, 0)
}

$win = Find-SetupWindow
if (-not $win) { throw 'WINDOW_NOT_FOUND' }
$el = $null
if ($AutomationId) {
  $idCond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::AutomationIdProperty, $AutomationId)
  $el = $win.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $idCond)
} elseif ($Name) {
  $nameCond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::NameProperty, $Name)
  $el = $win.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $nameCond)
}
if (-not $el) { throw 'CONTROL_NOT_FOUND' }
if (-not $el.Current.IsEnabled) { throw 'CONTROL_DISABLED' }
Click-Element $win $el
Write-Output 'CLICKED'
