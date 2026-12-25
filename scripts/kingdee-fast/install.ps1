param(
  [ValidateSet('Check','PrepareBase','Extract','Setup','Patch','All')]
  [string]$Step = 'Check'
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$log = 'C:\ProgramData\KingdeeSetup\fast-install.log'

function Write-Log($msg) {
  New-Item -ItemType Directory -Force -Path 'C:\ProgramData\KingdeeSetup' | Out-Null
  $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
  Add-Content -Path $log -Value $line -Encoding UTF8
  Write-Output $line
}

function Test-Admin {
  $id = [Security.Principal.WindowsIdentity]::GetCurrent()
  $p = New-Object Security.Principal.WindowsPrincipal($id)
  return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Install-Base {
  $features = @(
    'Web-Server','Web-WebServer','Web-Common-Http','Web-Static-Content','Web-Default-Doc',
    'Web-Http-Errors','Web-App-Dev','Web-Asp-Net45','Web-Net-Ext45','Web-ISAPI-Ext','Web-ISAPI-Filter',
    'Web-Mgmt-Tools','Web-Mgmt-Console','Web-AppInit','Web-Mgmt-Compat','Web-Metabase',
    'NET-Framework-45-ASPNET','NET-Framework-Core','NET-WCF-HTTP-Activation45','WAS','WAS-Process-Model',
    'MSMQ-Server','MSMQ-Services','Web-Ftp-Server','Web-Ftp-Service'
  )
  $result = Install-WindowsFeature -Name $features -IncludeManagementTools
  if (-not $result.Success) { throw 'Windows feature install failed' }
  Write-Log 'features ready'
}

function Install-Sql2025 {
  $svc = Get-Service MSSQLSERVER -ErrorAction SilentlyContinue
  if ($svc) {
    Write-Log ('SQL already present status=' + $svc.Status)
    return
  }
  $work = 'C:\SQLServerSetup'
  $media = Join-Path $work 'media'
  $extract = Join-Path $work 'extract'
  $secretDir = 'C:\ProgramData\KingdeeSetup'
  $saFile = Join-Path $secretDir 'sql-sa.txt'
  New-Item -ItemType Directory -Force -Path $work, $media, $extract, $secretDir | Out-Null
  if (-not (Test-Path $saFile)) {
    $chars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789'
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $bytes = New-Object byte[] 18
    $rng.GetBytes($bytes)
    $tail = -join ($bytes | ForEach-Object { $chars[$_ % $chars.Length] })
    Set-Content -Path $saFile -Value ('Kd' + $tail + '9!') -Encoding ASCII
    icacls $secretDir /inheritance:r /grant:r 'Administrators:(OI)(CI)F' 'SYSTEM:(OI)(CI)F' | Out-Null
  }
  $saPwd = (Get-Content $saFile -Raw).Trim()
  $ssei = Join-Path $work 'SQL2025-SSEI-StdDev.exe'
  $url = 'https://download.microsoft.com/download/77dc60d3-0139-4dad-83c8-bb52ab22db01/SQL2025-SSEI-StdDev.exe'
  $expected = 'F2FDCEA621E29B2DD09E3802FD6FE7664A2037BED02349854CCAE96C4A03BBF1'
  if (-not (Test-Path $ssei)) { Invoke-WebRequest -Uri $url -OutFile $ssei -UseBasicParsing }
  $hash = (Get-FileHash $ssei -Algorithm SHA256).Hash
  if ($hash -ne $expected) { throw "SQL bootstrapper hash mismatch" }
  $dl = Start-Process -FilePath $ssei -ArgumentList @('/Q','/ACTION=Download',"/MEDIAPATH=$media",'/MEDIATYPE=CAB') -Wait -PassThru
  if ($dl.ExitCode -ne 0) { throw "SQL media download failed $($dl.ExitCode)" }
  $box = Get-ChildItem $media -Filter '*.exe' | Select-Object -First 1
  $ex = Start-Process -FilePath $box.FullName -ArgumentList @('/Q', "/X:$extract") -Wait -PassThru
  if ($ex.ExitCode -ne 0) { throw "SQL extract failed $($ex.ExitCode)" }
  $setup = Join-Path $extract 'setup.exe'
  if (-not (Test-Path $setup)) {
    $setup = (Get-ChildItem $extract -Filter setup.exe -Recurse | Select-Object -First 1).FullName
  }
  $ini = Join-Path $work 'ConfigurationFile.ini'
  @"
[OPTIONS]
ACTION="Install"
IACCEPTSQLSERVERLICENSETERMS="True"
ENU="True"
QUIET="True"
FEATURES=SQLENGINE
INSTANCENAME="MSSQLSERVER"
INSTANCEID="MSSQLSERVER"
SQLCOLLATION="Chinese_PRC_CI_AS"
SQLSVCACCOUNT="NT AUTHORITY\NETWORK SERVICE"
AGTSVCACCOUNT="NT AUTHORITY\NETWORK SERVICE"
SQLSYSADMINACCOUNTS="BUILTIN\Administrators"
SECURITYMODE="SQL"
TCPENABLED="1"
UPDATEENABLED="False"
"@ | Set-Content -Path $ini -Encoding ASCII
  $sp = Start-Process -FilePath $setup -ArgumentList @("/CONFIGURATIONFILE=`"$ini`"", "/SAPWD=`"$saPwd`"") -Wait -PassThru
  Remove-Item $ini -Force -ErrorAction SilentlyContinue
  if ($sp.ExitCode -ne 0 -and $sp.ExitCode -ne 3010) { throw "SQL setup failed $($sp.ExitCode)" }
  Write-Log 'SQL ready'
}

function Extract-Dvd {
  $zip = 'C:\KingdeeSetup\download\K3Cloud_V9.2_DVD.zip'
  if (-not (Test-Path $zip)) { throw "missing $zip" }
  $dest = 'C:\KingdeeSetup\extract'
  if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
  & python (Join-Path $root 'extract_dvd.py') --zip $zip --dest $dest
  if ($LASTEXITCODE -ne 0) { throw 'DVD extract failed' }
  Write-Log 'DVD extracted with GBK names'
}

if (-not (Test-Admin) -and $Step -ne 'Check') { throw 'Run elevated' }

switch ($Step) {
  'Check' {
    $sql = Get-Service MSSQLSERVER -ErrorAction SilentlyContinue
    $k3 = Test-Path 'C:\Program Files (x86)\Kingdee\K3Cloud\WebSite'
    $zip = Test-Path 'C:\KingdeeSetup\download\K3Cloud_V9.2_DVD.zip'
    Write-Output ("sql=" + [bool]$sql + " kingdee=" + $k3 + " dvd=" + $zip)
  }
  'PrepareBase' {
    Write-Log 'START PrepareBase'
    Install-Base
    Install-Sql2025
    Write-Log 'DONE PrepareBase'
  }
  'Extract' { Extract-Dvd }
  'Setup' {
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root 'drive-setup.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'Kingdee setup failed' }
  }
  'Patch' {
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root 'apply-patches.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'patch failed' }
  }
  'All' {
    Write-Log 'START All'
    Install-Base
    Install-Sql2025
    Extract-Dvd
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root 'drive-setup.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'Kingdee setup failed' }
    Write-Log 'DONE All; create management center and data center next'
  }
}
