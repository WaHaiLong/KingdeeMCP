$ErrorActionPreference = 'Stop'
$log = 'C:\ProgramData\KingdeeSetup\apply-patches.log'
function Write-Log($msg) {
  $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
  Add-Content -Path $log -Value $line -Encoding UTF8
}

function Stop-K3Locks {
  foreach ($svc in @('K3CloudJobProcess','K3CloudMQService','K3CloudGuardService','K3CloudTomcat')) {
    $s = Get-Service -Name $svc -ErrorAction SilentlyContinue
    if ($s -and $s.Status -ne 'Stopped') { Stop-Service -Name $svc -Force }
  }
  $appcmd = "$env:windir\system32\inetsrv\appcmd.exe"
  foreach ($pool in @('K3Cloud','K3CloudApp','ManageSite','K3CloudGuard','K3CloudMCP','K3CloudFileServer','K3CloudMobile','K3CloudMob','K3CloudMiniApp','SFSMessagePush')) {
    & $appcmd stop apppool /apppool.name:$pool | Out-Null
  }
  $deadline = (Get-Date).AddSeconds(45)
  while ((Get-Date) -lt $deadline -and @(Get-Process -Name w3wp -ErrorAction SilentlyContinue).Count -gt 0) {
    Start-Sleep -Seconds 2
  }
}

function Start-K3 {
  $appcmd = "$env:windir\system32\inetsrv\appcmd.exe"
  foreach ($pool in @('K3Cloud','K3CloudApp','ManageSite','K3CloudGuard','K3CloudMCP','K3CloudFileServer','K3CloudMobile','K3CloudMob','K3CloudMiniApp','SFSMessagePush')) {
    & $appcmd start apppool /apppool.name:$pool | Out-Null
  }
  foreach ($svc in @('W3SVC','K3CloudTomcat','K3CloudManager','K3CloudMQService','K3CloudJobProcess','K3CloudGuardService')) {
    Start-Service -Name $svc -ErrorAction Continue
  }
}

New-Item -ItemType Directory -Force -Path 'C:\ProgramData\KingdeeSetup','C:\KingdeeSetup\patches' | Out-Null
if (Test-Path $log) { Remove-Item $log -Force }
Write-Log 'START patches'

$bosSrc = Get-ChildItem 'C:\KingdeeSetup\download' -Filter '*BOS*.kdpkg' | Select-Object -First 1
$stdSrc = Get-ChildItem 'C:\KingdeeSetup\download' -Filter '*STD*.kdpkg' | Select-Object -First 1
if (-not $bosSrc -or -not $stdSrc) { throw 'BOS or STD patch package missing' }
Copy-Item -LiteralPath $bosSrc.FullName -Destination 'C:\KingdeeSetup\patches\bos.kdpkg' -Force
Copy-Item -LiteralPath $stdSrc.FullName -Destination 'C:\KingdeeSetup\patches\std.kdpkg' -Force

Stop-K3Locks
Write-Log 'locks stopped'
$exe = 'C:\Program Files (x86)\Kingdee\K3Cloud\Tools\PackageTool\Private\Kingdee.Tools.PackageTool.Shell.exe'
$site = 'C:\Program Files (x86)\Kingdee\K3Cloud'
foreach ($pkg in @('C:\KingdeeSetup\patches\bos.kdpkg','C:\KingdeeSetup\patches\std.kdpkg')) {
  $pkgLog = 'C:\ProgramData\KingdeeSetup\pkg-' + [IO.Path]::GetFileNameWithoutExtension($pkg) + '.log'
  Write-Log ("APPLY " + $pkg)
  & $exe $pkg ("/s=`"$site`"") ("/lf=`"$pkgLog`"") /i /q /h
  Write-Log ("exit=" + $LASTEXITCODE)
  if ($LASTEXITCODE -ne 0) { Start-K3; throw "patch failed $pkg" }
  $locked = @(Select-String -Path $pkgLog -Pattern 'BeLocked|Fail to install' -ErrorAction SilentlyContinue)
  if ($locked.Count -gt 0) { Start-K3; throw ("patch locked files: " + $locked.Count) }
}
Start-K3
Write-Log 'DONE'
exit 0
