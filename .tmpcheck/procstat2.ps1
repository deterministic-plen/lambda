param([string]$Repo = "C:\Users\mumuj\Documents\lambda", [string]$Threads = "")
$python = Join-Path $Repo ".venv\Scripts\python.exe"
$exe = Join-Path $Repo ".tmpcheck\procstat_probe.exe"
Push-Location $Repo
& $python lambda.py tests/programs/nth_prime_parallel.lambda -o $exe 2>$null | Out-Null
Pop-Location
foreach ($round in 1..3) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $exe
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    if ($Threads -ne "") {
        $psi.EnvironmentVariables["LAMBDA_THREADS"] = $Threads
    }
    # Reset to the same warm/cold state each round by re-copying the image.
    $copy = Join-Path $Repo ".tmpcheck\procstat_probe_run$round.exe"
    Copy-Item -Force $exe $copy
    $psi.FileName = $copy
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $p = [System.Diagnostics.Process]::Start($psi)
    $out = $p.StandardOutput.ReadToEnd()
    $err = $p.StandardError.ReadToEnd()
    $p.WaitForExit()
    $sw.Stop()
    Write-Host ("threads={0} round={1} wall={2:N3}s cpu={3:N3}s out={4}" -f $Threads, $round, $sw.Elapsed.TotalSeconds, $p.TotalProcessorTime.TotalSeconds, $out.Trim())
}
