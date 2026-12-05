param([string]$Repo = "C:\Users\mumuj\Documents\lambda")
$python = Join-Path $Repo ".venv\Scripts\python.exe"
Push-Location $Repo
function Time-Exe([string]$exe) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $exe
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $p = [System.Diagnostics.Process]::Start($psi)
    $out = $p.StandardOutput.ReadToEnd()
    $p.StandardError.ReadToEnd() | Out-Null
    $p.WaitForExit()
    $sw.Stop()
    return $sw.Elapsed.TotalSeconds
}
$cases = @(
    @{ name = "no-delay";  sleep = 0 },
    @{ name = "sleep-2";   sleep = 2 },
    @{ name = "sleep-5";   sleep = 5 },
    @{ name = "sleep-15";  sleep = 15 }
)
foreach ($c in $cases) {
    $exe = Join-Path $Repo (".tmpcheck\delay_{0}.exe" -f $c.name)
    & $python lambda.py tests/programs/nth_prime_parallel.lambda -o $exe 2>$null | Out-Null
    if ($c.sleep -gt 0) { Start-Sleep -Seconds $c.sleep }
    $wall = Time-Exe $exe
    Write-Host ("{0}: first wall={1:N3}s" -f $c.name, $wall)
}
Pop-Location
