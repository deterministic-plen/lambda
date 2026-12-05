$exe = $args[0]
$p = Start-Process -FilePath $exe -PassThru -NoNewWindow -RedirectStandardOutput "$exe.out" -RedirectStandardError "$exe.err"
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$lastCpu = 0.0
$samples = @()
while (-not $p.HasExited) {
    Start-Sleep -Milliseconds 500
    try { $p.Refresh(); $cpu = $p.TotalProcessorTime.TotalSeconds } catch { $cpu = -1 }
    $samples += "$([math]::Round($sw.Elapsed.TotalSeconds,1))s cpu=$([math]::Round($cpu,2))"
    if ($samples.Count -ge 40) { $p.Kill(); $samples += "KILLED"; break }
}
$p.WaitForExit()
$sw.Stop()
Write-Host ("wall={0:N2}s exit={1} cpu={2:N2}s" -f $sw.Elapsed.TotalSeconds, $p.ExitCode, $p.TotalProcessorTime.TotalSeconds)
Write-Host ("samples: " + ($samples -join ' | '))
Write-Host ("stdout=" + (Get-Content "$exe.out" -Raw))
Write-Host ("stderr=" + (Get-Content "$exe.err" -Raw))
