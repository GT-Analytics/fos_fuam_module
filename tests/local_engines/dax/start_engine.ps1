param(
    [int]$Port = 52731,
    [string]$InstanceDir = (Join-Path $env:TEMP 'fos-dax-engine'),
    [string]$Engine = 'C:\Program Files\Microsoft Power BI Desktop\bin\msmdsrv.exe',
    [string]$IniTemplate = 'C:\Program Files\Microsoft Power BI Report Server\PBIRS\ASEngine\msmdsrv.ini',
    [int]$WaitSeconds = 14
)

# Starts a private local Analysis Services engine (the engine of Power BI Desktop) for dax_run.py.
# Unsupported local procedure: the engine is started with the msmdsrv.ini of a Power BI Report Server installation,
# adapted to a private process with its own folders. Stop it with Stop-Process -Id <PID> when you are done.
$ErrorActionPreference = 'Stop'
foreach ($path in $Engine, $IniTemplate) {
    if (-not (Test-Path $path)) { throw "Not found: $path (pass -Engine / -IniTemplate)" }
}

if (Test-Path $InstanceDir) { Remove-Item $InstanceDir -Recurse -Force }
foreach ($d in 'Data', 'Temp', 'Log', 'Backup') { New-Item -ItemType Directory -Path (Join-Path $InstanceDir $d) -Force | Out-Null }

$ini = Get-Content $IniTemplate -Raw
$ini = $ini -replace '<DataDir></DataDir>', "<DataDir>$InstanceDir\Data</DataDir>"
$ini = $ini -replace '<TempDir></TempDir>', "<TempDir>$InstanceDir\Temp</TempDir>"
$ini = $ini -replace '<LogDir></LogDir>', "<LogDir>$InstanceDir\Log</LogDir>"
$ini = $ini -replace '<BackupDir></BackupDir>', "<BackupDir>$InstanceDir\Backup</BackupDir>"
$ini = $ini -replace '<Port></Port>', "<Port>$Port</Port>"
$ini = $ini -replace '<CrashReportsFolder></CrashReportsFolder>', "<CrashReportsFolder>$InstanceDir\Log</CrashReportsFolder>"
$ini = $ini -replace '<PBIRSManifestFileName>.*?</PBIRSManifestFileName>', ''
$ini = $ini -replace '<PrivateProcess>0</PrivateProcess>', '<PrivateProcess>1</PrivateProcess>'
Set-Content -Path (Join-Path $InstanceDir 'msmdsrv.ini') -Value $ini -Encoding UTF8

$console = Join-Path $InstanceDir 'console.txt'
$process = Start-Process -FilePath $Engine -ArgumentList @('-c', '-n', 'FosDaxEngine', '-s', "`"$InstanceDir`"") `
    -RedirectStandardOutput $console -PassThru -WindowStyle Hidden
Start-Sleep -Seconds $WaitSeconds

$listening = [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
if ($process.HasExited -or -not $listening) {
    (Get-Content $console | Select-Object -Last 5) -join "`n"
    throw "The engine is not listening on port $Port"
}

"Engine listening on localhost:$Port (PID $($process.Id)). Stop it with: Stop-Process -Id $($process.Id)"
