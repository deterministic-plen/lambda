param([string]$Repo = "C:\Users\mumuj\Documents\lambda")
$python = Join-Path $Repo ".venv\Scripts\python.exe"
$exe = Join-Path $Repo ".tmpcheck\procstat_probe.exe"
Push-Location $Repo
& $python lambda.py tests/programs/nth_prime_parallel.lambda -o $exe 2>$null | Out-Null
Pop-Location
foreach ($round in 1..2) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $exe
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $p = [System.Diagnostics.Process]::Start($psi)
    $out = $p.StandardOutput.ReadToEnd()
    $err = $p.StandardError.ReadToEnd()
    $p.WaitForExit()
    $sw.Stop()
    Write-Host ("round={0} wall={1:N3}s cpu={2:N3}s out={3} err={4}" -f $round, $sw.Elapsed.TotalSeconds, $p.TotalProcessorTime.TotalSeconds, $out.Trim(), $err.Trim())
}
