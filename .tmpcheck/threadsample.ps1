param([string]$Repo = "C:\Users\mumuj\Documents\lambda")
$python = Join-Path $Repo ".venv\Scripts\python.exe"
Push-Location $Repo
$exe = Join-Path $Repo ".tmpcheck\sample_probe.exe"
& $python lambda.py tests/programs/nth_prime_parallel.lambda -o $exe 2>$null | Out-Null
Pop-Location
$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $exe
$psi.UseShellExecute = $false
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$p = [System.Diagnostics.Process]::Start($psi)
for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Milliseconds 250
    try { $p.Refresh(); if ($p.HasExited) { break } } catch { break }
    $states = @{}
    foreach ($t in $p.Threads) {
        $key = "{0}/{1}" -f $t.ThreadState, $t.WaitReason
        if ($states.ContainsKey($key)) { $states[$key]++ } else { $states[$key] = 1 }
    }
    $stateStr = ($states.GetEnumerator() | Sort-Object Name | ForEach-Object { "{0}x{1}" -f $_.Value, $_.Name }) -join ", "
    Write-Host ("{0,6:N2}s cpu={1:N2} threads={2} [{3}]" -f $sw.Elapsed.TotalSeconds, $p.TotalProcessorTime.TotalSeconds, $p.Threads.Count, $stateStr)
}
$out = $p.StandardOutput.ReadToEnd()
$p.WaitForExit()
$sw.Stop()
Write-Host ("TOTAL {0:N2}s out={1}" -f $sw.Elapsed.TotalSeconds, $out.Trim())
