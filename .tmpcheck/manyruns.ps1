param([string]$Exe = "", [int]$Runs = 10, [string]$Arg = "")
if ($Exe -eq "") { Write-Host "need -Exe"; exit 1 }
$psi0 = New-Object System.Diagnostics.ProcessStartInfo
$psi0.FileName = $Exe
$psi0.UseShellExecute = $false
$psi0.RedirectStandardOutput = $true
$psi0.RedirectStandardError = $true
if ($Arg -ne "") { $psi0.Arguments = $Arg }
foreach ($i in 1..$Runs) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $psi0.FileName
    $psi.Arguments = $psi0.Arguments
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $p = [System.Diagnostics.Process]::Start($psi)
    $out = $p.StandardOutput.ReadToEnd()
    $p.StandardError.ReadToEnd() | Out-Null
    $p.WaitForExit()
    $sw.Stop()
    Write-Host ("run={0} wall={1:N3}s cpu={2:N3}s out={3}" -f $i, $sw.Elapsed.TotalSeconds, $p.TotalProcessorTime.TotalSeconds, $out.Trim())
}
