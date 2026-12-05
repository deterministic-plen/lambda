"""C++ runtime behaviour: crash recovery, deadlines, bounded par-for, limits.

Covers PR.md P1, P2, P3, P4, P5, P6, P7, the artifact-name NUL/':' fix and
T1.4 (cancellation/deadline supervision + restart-replay ring epochs).
Each test builds real Lambda workers and runs ``pi cpp``; the build cache is
shared between tests (``conftest.cache_dir``).
"""

from __future__ import annotations

import os
import shutil
import time

from conftest import (fake_worker, require_toolchain, run_pi,
                      wait_process_gone)

SLOW_WORKER = """include "pi_worker.lambda"
include "pi_schema_Slow.lambda"

slow-loop → (λz.
  hd → (pi-next-call 0)
  corr → (arrayi-get hd 0)
  if (< corr 0) then 0
  else
    op → (arrayi-get hd 1)
    nargs → (arrayi-get hd 2)
    a → (pi-read-floats (arrayf nargs 0.0) 0 nargs)
    if (== op op-ping)
    then
      w → (pi-reply-ok corr (pi-vals1 7.0))
      (slow-loop 0)
    else
      ; block forever waiting for input that Pi will never send
      (str->int (read-line "")))

hello → (pi-hello schema-hi schema-lo 2)
(slow-loop 0)
"""

CRASH_WORKER = """include "pi_worker.lambda"
include "pi_schema_Crash.lambda"

crash-loop → (λz.
  hd → (pi-next-call 0)
  corr → (arrayi-get hd 0)
  if (< corr 0) then 0
  else
    op → (arrayi-get hd 1)
    nargs → (arrayi-get hd 2)
    a → (pi-read-floats (arrayf nargs 0.0) 0 nargs)
    if (== op op-ping)
    then
      w → (pi-reply-ok corr (pi-vals1 42.0))
      (crash-loop 0)
    else
      ; fatal Lambda runtime error: the worker process dies mid-call
      (arrayi-get (arrayi 1 0) 5))

hello → (pi-hello schema-hi schema-lo 2)
(crash-loop 0)
"""

SLOW_PROTOCOL = """protocol Slow {
  op hang : () → Shard
  op ping : () → Shard
  errors : { 10001: "unknown_op" }
  purity : Pure
}
"""

CRASH_PROTOCOL = """protocol Crash {
  op ping : () → Shard
  op crash : () → Shard
  errors : { 10001: "unknown_op" }
  purity : Pure
}
"""


def _write(path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


def _prepare_slow(tmp_path):
    _write(tmp_path / "slow.lambda", SLOW_WORKER)
    _write(tmp_path / "slow.pi", SLOW_PROTOCOL + """
program Main() = scope {
  w → Pool("slow.lambda", 1).recruit(1)
}
""")
    return tmp_path / "slow.pi"


def test_worker_crash_raises_worker_died_and_restart_recovers(tmp_path):
    """P1: a real crash must reach on_error as WorkerDied, not kill the runtime."""
    require_toolchain()
    _write(tmp_path / "crash.lambda", CRASH_WORKER)
    program = tmp_path / "crash.pi"
    _write(program, CRASH_PROTOCOL + """
program Main() = scope {
  w → Pool("crash.lambda", 1).recruit(1)
  a → await call(w, "ping")
  emit("a", a[0])
  on_error(await call(w, "crash")) {
    | WorkerDied ⇒ restart(max = 2)
    | _ ⇒ escalate
  }
  b → await call(w, "ping")
  emit("b", b[0])
}
""")
    proc = run_pi("cpp", str(program), timeout=180)
    assert proc.returncode == 0, proc.stderr
    assert "a 42" in proc.stdout and "b 42" in proc.stdout
    assert "pi-cpp: done" in proc.stdout


def test_timeout_deadline_caught_exits_zero(tmp_path):
    """P2(a): a handled Deadline no longer leaves a detached thread that exits 1."""
    require_toolchain()
    _prepare_slow(tmp_path)
    program = tmp_path / "timeout_stop.pi"
    _write(program, SLOW_PROTOCOL + """
program Main() = scope {
  w → Pool("slow.lambda", 1).recruit(1)
  on_error(timeout(0.3s) { await call(w, "hang") }) {
    | Deadline ⇒ resume
    | _ ⇒ escalate
  }
  emit("done")
}
""")
    proc = run_pi("cpp", str(program), timeout=180)
    assert proc.returncode == 0, proc.stderr
    assert "done" in proc.stdout and "pi-cpp: done" in proc.stdout
    # The abandoned branch used to die on the worker pipe during shutdown.
    assert "worker read" not in proc.stderr


def test_timeout_deadline_restart_recovers_worker(tmp_path):
    """P2(b): ``| Deadline ⇒ restart`` releases the hung worker instead of hanging."""
    require_toolchain()
    _prepare_slow(tmp_path)
    program = tmp_path / "timeout_restart.pi"
    _write(program, SLOW_PROTOCOL + """
program Main() = scope {
  w → Pool("slow.lambda", 1).recruit(1)
  on_error(timeout(0.3s) { await call(w, "hang") }) {
    | Deadline ⇒ restart(max = 1)
    | _ ⇒ escalate
  }
  b → await call(w, "ping")
  emit("b", b[0])
}
""")
    proc = run_pi("cpp", str(program), timeout=180)
    assert proc.returncode == 0, proc.stderr
    assert "b 7" in proc.stdout
    assert "pi-cpp: done" in proc.stdout


def test_par_for_uses_a_bounded_pool(tmp_path):
    """P3: 100,000 ``par for`` elements used to abort with std::terminate."""
    require_toolchain()
    program = tmp_path / "parfor.pi"
    _write(program, """program Main() = scope {
  xs → par for i in payload(range(1, 100001)) {
  }
  emit("parfor done", 1)
}
""")
    proc = run_pi("cpp", str(program), timeout=180)
    assert proc.returncode == 0, proc.stderr
    assert "parfor done 1" in proc.stdout
    assert "terminate" not in proc.stderr


def test_large_flat_program_runs(tmp_path):
    """P5: a 1,000-term flat expression used to fail on the frontend/JSON caps."""
    require_toolchain()
    chain = " + ".join(["1"] * 1000)
    program = tmp_path / "chain.pi"
    _write(program, f"program Main() = scope {{\n  x → {chain}\n  emit(\"x\", x)\n}}\n")
    proc = run_pi("cpp", str(program), timeout=180)
    assert proc.returncode == 0, proc.stderr
    assert "x 1000" in proc.stdout


def test_checked_integer_conversion_reports_a_runtime_error(tmp_path):
    """P7: ``chan(1e30)``-style conversions must fail cleanly, not be UB."""
    require_toolchain()
    program = tmp_path / "largeint.pi"
    _write(program, """program Main() = scope {
  xs → payload(range(0, 1e30))
}
""")
    proc = run_pi("cpp", str(program), timeout=120)
    assert proc.returncode == 1
    assert "integer out of range" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_plan_json_decodes_unicode_escapes(tmp_path):
    """P4: Python's json writes control characters as \\uXXXX; decode them."""
    require_toolchain()
    program = tmp_path / "ctrl.pi"
    program.write_text(
        'program Main() = scope {\n  emit_text("note", "a\x01b")\n}\n',
        encoding="utf-8", newline="\n")
    proc = run_pi("cpp", str(program), timeout=120, bytes_stdout=True)
    assert proc.returncode == 0, proc.stderr
    assert b"a\x01b" in proc.stdout
    assert b"au0001b" not in proc.stdout


def test_plan_json_decodes_non_ascii_text(tmp_path):
    require_toolchain()
    program = tmp_path / "unicode.pi"
    _write(program, 'program Main() = scope {\n  emit_text("note", "café λ")\n}\n')
    proc = run_pi("cpp", str(program), timeout=120, bytes_stdout=True)
    assert proc.returncode == 0, proc.stderr
    assert "café λ".encode("utf-8") in proc.stdout


def test_safe_artifact_name_rejects_colon_and_nul(tmp_path):
    require_toolchain()
    colon = tmp_path / "colon.pi"
    _write(colon, """program Main() = scope {
  xs → payload(range(0, 10))
  emit_series("a:b", xs)
}
""")
    proc = run_pi("cpp", str(colon), outdir=str(tmp_path / "out"), timeout=120)
    assert proc.returncode == 1
    assert "unsafe artifact name" in proc.stderr
    assert not (tmp_path / "out" / "a:b.csv").exists()

    nul = tmp_path / "nul.pi"
    nul.write_text(
        'program Main() = scope {\n  xs → payload(range(0, 10))\n'
        '  emit_series("a\x00b", xs)\n}\n',
        encoding="utf-8", newline="\n")
    proc = run_pi("cpp", str(nul), outdir=str(tmp_path / "out"), timeout=120)
    assert proc.returncode == 1
    assert "unsafe artifact name" in proc.stderr


def test_runtime_failure_inside_background_branch_is_reported_by_main(tmp_path):
    """P6: errors raised in timeout/par-for threads must not exit() the process.

    ``main`` still runs the report/finish path and prints the failure marker,
    which the old ``die()``-from-any-thread did not.
    """
    require_toolchain()
    timeout_prog = tmp_path / "fatal_timeout.pi"
    _write(timeout_prog, """program Main() = scope {
  timeout(2s) { xs → payload(range(0, 1e30)) }
}
""")
    proc = run_pi("cpp", str(timeout_prog), timeout=120)
    assert proc.returncode == 1
    assert "integer out of range" in proc.stderr
    assert "pi-cpp: failed" in proc.stdout

    parfor_prog = tmp_path / "fatal_parfor.pi"
    _write(parfor_prog, """program Main() = scope {
  xs → par for i in payload(range(0, 64)) {
    y → payload(range(0, 1e30))
  }
}
""")
    proc = run_pi("cpp", str(parfor_prog), timeout=120)
    assert proc.returncode == 1
    assert "integer out of range" in proc.stderr
    assert "pi-cpp: failed" in proc.stdout


# ---------------------------------------------------------------------------
# T1.4: cancellation, supervision and restart-replay safety
# ---------------------------------------------------------------------------

WRITE_PROTOCOL = """protocol WriteProbe {
  op echo : (Shard) → Shard
  errors : { 10001: "unknown_op" }
  purity : Pure
}
"""

RING_PROTOCOL = """protocol Ring {
  op ping : () → Shard
  errors : { 10001: "unknown_op" }
  purity : Pure
}
"""

RING_WORKER = """include "pi_worker.lambda"
include "pi_schema_Ring.lambda"

loop → (λz.
  hd → (pi-next-call 0)
  corr → (arrayi-get hd 0)
  if (< corr 0) then 0
  else
    op → (arrayi-get hd 1)
    nargs → (arrayi-get hd 2)
    a → (pi-read-floats (arrayf nargs 0.0) 0 nargs)
    if (== op op-ping)
    then
      w → (pi-reply-ok corr (pi-vals1 42.0))
      (loop 0)
    else 0)

hello → (pi-hello schema-hi schema-lo 2)
(loop 0)
"""

#: Elem used by the replay tests.  Sends into its Ring[2] ports, then either
#: runs a worker call that can die (prologue variant) or just a ping, and
#: finally drains both in-ports.  With couple_ring_block(1) both out-ports loop
#: back into this instance's own in-ports, so a failed attempt can leave the
#: one-slot ring buffers full: exactly the stale-ring replay deadlock.
RING_ELEM = """
elem RingElem() {
  in  tick      : Chan[()]
  in  halos_in  : Ring[2]
  out halos_out : Ring[2]
  worker w      : Worker⟨Ring⟩

  ctrl loop =
    send(halos_out[0], empty())
    send(halos_out[1], empty())
    serve(tick) { _ ⇒
      await call(w, "ping")
      recv(halos_in[0])
      recv(halos_in[1])
      send(halos_out[0], empty())
      send(halos_out[1], empty())
    }

  on_failure {
    | WorkerDied ⇒ restart(max = 6)
    | _         ⇒ escalate
  }

  contract { terminates_on = close(tick) }
}
"""


def _schema_hex(module_text: str) -> str:
    """Protocol schema hash used for a fake C worker's HELLO frame."""
    from pilang.parser import parse
    from pilang.worker import schema_hex

    mod = parse(module_text, "<schema>")
    return schema_hex(next(iter(mod.protocols.values())))


def _warm_runtime(tmp_path) -> None:
    """Run one trivial program so the C++ runtime binary is already built.

    The first ``pi cpp`` of a session compiles ``pi_runtime.cpp`` (~seconds);
    timing assertions measure warm runs only.
    """
    warm = tmp_path / "warm.pi"
    _write(warm, """program Main() = scope {
  emit("warm")
}
""")
    proc = run_pi("cpp", str(warm), timeout=240)
    assert proc.returncode == 0, proc.stderr


def test_timeout_cancels_pending_worker_write(tmp_path):
    """T1.4: a branch blocked in a worker *write* observes its deadline.

    A worker that never drains stdin fills the worker pipe while Pi is inside
    its write.  The cancellation token has to interrupt that write (POSIX:
    non-blocking pipe + poll; Windows: CancelSynchronousIo from the supervisor),
    terminate/reap the worker and deliver ``Deadline`` promptly.  Before the
    fix this took the 10 s supervisor fallback (~28 s end to end).
    """
    require_toolchain()
    _warm_runtime(tmp_path)
    worker = tmp_path / ("write_probe_worker.exe" if os.name == "nt"
                         else "write_probe_worker")
    shutil.copy2(fake_worker(), worker)
    program = tmp_path / "write_deadline.pi"
    _write(program, WRITE_PROTOCOL + """
program Main() = scope {
  w → Pool("@@WORKER@@", 1).recruit(1)
  xs → payload(range(0, 100000))
  on_error(timeout(0.5s) { await call(w, "echo", xs) }) {
    | Deadline ⇒ resume
    | _ ⇒ escalate
  }
  emit("write cancelled")
}
""".replace("@@WORKER@@", worker.name))
    # Warm the copied worker executable once: the first execution of a new
    # binary can be delayed by OS/AV scanning, which is not what we measure.
    warm_proc = run_pi("cpp", str(program), timeout=180,
                       PI_FAKE_MODE="no_read", PI_FAKE_SCHEMA=_schema_hex(WRITE_PROTOCOL))
    assert warm_proc.returncode == 0, warm_proc.stderr
    start = time.monotonic()
    proc = run_pi("cpp", str(program), timeout=120,
                  PI_FAKE_MODE="no_read", PI_FAKE_SCHEMA=_schema_hex(WRITE_PROTOCOL))
    elapsed = time.monotonic() - start
    assert proc.returncode == 0, proc.stderr
    assert "write cancelled" in proc.stdout
    assert "pi-cpp: done" in proc.stdout
    # 0.5 s deadline + generous process overhead; the old path needed ~28 s.
    assert elapsed < 5.0, f"write cancellation took {elapsed:.1f}s"
    # T1.4 acceptance: the blocked worker must be terminated and reaped.
    assert wait_process_gone("write_probe_worker", timeout=5.0), \
        "the hung worker process outlived the runtime"


def test_timeout_cancels_a_sleeping_branch(tmp_path):
    """T1.4: cancellation covers sleeps (``after``), so a Deadline is prompt."""
    require_toolchain()
    _warm_runtime(tmp_path)
    program = tmp_path / "sleep_deadline.pi"
    _write(program, """program Main() = scope {
  on_error(timeout(0.2s) { after(30s) { () } }) {
    | Deadline ⇒ resume
    | _ ⇒ escalate
  }
  emit("sleep cancelled")
}
""")
    start = time.monotonic()
    proc = run_pi("cpp", str(program), timeout=120)
    elapsed = time.monotonic() - start
    assert proc.returncode == 0, proc.stderr
    assert "sleep cancelled" in proc.stdout
    assert elapsed < 5.0, f"sleep cancellation took {elapsed:.1f}s (deadline 0.2s)"


def test_timeout_cancels_a_pending_system_push(tmp_path):
    """T1.4: a ``timeout`` around ``step()`` is bounded even if a controller wedges.

    The push waits for every controller iteration; that wait used to be a fixed
    30 s condition-variable wait, so the arm's deadline was observed late and a
    caught Deadline still took ~30 s.
    """
    require_toolchain()
    _warm_runtime(tmp_path)
    program = tmp_path / "push_deadline.pi"
    _write(program, """elem WaitElem() {
  in tick : Chan[()]

  ctrl loop =
    serve(tick) { _ ⇒ recv(tick) }

  on_failure { | _ ⇒ escalate }

  contract { terminates_on = close(tick) }
}

system WaitSystem() {
  instances { e[i] : WaitElem() for i in 0..2 }
  expose step = <push () into every e's tick channel>
}

program Main() = scope {
  g → WaitSystem()
  iterate(3) {
    on_error(timeout(0.3s) { g.step() }) {
      | Deadline ⇒ resume
      | _ ⇒ escalate
    }
  }
  emit("push cancelled")
  g.close()
}
""")
    start = time.monotonic()
    proc = run_pi("cpp", str(program), timeout=180)
    elapsed = time.monotonic() - start
    assert proc.returncode == 0, proc.stderr
    assert "push cancelled" in proc.stdout
    assert "pi-cpp: done" in proc.stdout
    # Three 0.3 s deadlines; the old code needed ~30 s for the first one.
    assert elapsed < 10.0, f"push cancellation took {elapsed:.1f}s"


def test_close_cancels_wedged_controllers_after_a_deadline(tmp_path):
    """T1.4: once a Deadline is caught, shutdown must not wait for controller work.

    Every controller is sleeping 30 s inside the tick it is playing.  After the
    caught ``Deadline`` the program closes the system; the close path cancels
    each controller's token so the join finishes immediately instead of waiting
    for the sleep (observed: ~33 s before the per-instance stop token).
    """
    require_toolchain()
    _warm_runtime(tmp_path)
    program = tmp_path / "sleepy_close.pi"
    _write(program, """elem Sleepy() {
  in tick : Chan[()]

  ctrl loop =
    serve(tick) { _ ⇒ after(30s) { () } }

  on_failure { | _ ⇒ escalate }

  contract { terminates_on = close(tick) }
}

system SleepySystem() {
  instances { e[i] : Sleepy() for i in 0..2 }
  expose step = <push () into every e's tick channel>
}

program Main() = scope {
  g → SleepySystem()
  on_error(timeout(0.3s) { g.step() }) {
    | Deadline ⇒ resume
    | _ ⇒ escalate
  }
  emit("deadline ok")
  g.close()
}
""")
    start = time.monotonic()
    proc = run_pi("cpp", str(program), timeout=120)
    elapsed = time.monotonic() - start
    assert proc.returncode == 0, proc.stderr
    assert "deadline ok" in proc.stdout
    assert "pi-cpp: done" in proc.stdout
    assert elapsed < 5.0, f"shutdown waited {elapsed:.1f}s for wedged controllers"


def test_deadline_terminates_hung_worker_within_budget_and_reaps_it(tmp_path):
    """T1.4 acceptance: termination within deadline+~100 ms, no leaked worker.

    A worker blocked reading stdin cannot be cancelled cooperatively; the
    runtime must cancel the branch (its read polls the token), kill and reap the
    worker process, and still let the program exit 0.
    """
    require_toolchain()
    _warm_runtime(tmp_path)
    _write(tmp_path / "hungprobe.lambda", SLOW_WORKER)
    baseline = tmp_path / "hang_baseline.pi"
    _write(baseline, SLOW_PROTOCOL + """
program Main() = scope {
  w → Pool("hungprobe.lambda", 1).recruit(1)
  v → await call(w, "ping")
  emit("ping", v[0])
}
""")
    timed = tmp_path / "hang_deadline.pi"
    _write(timed, SLOW_PROTOCOL + """
program Main() = scope {
  w → Pool("hungprobe.lambda", 1).recruit(1)
  on_error(timeout(0.5s) { await call(w, "hang") }) {
    | Deadline ⇒ resume
    | _ ⇒ escalate
  }
  emit("done")
}
""")
    # Warm the worker build once, then time a warm baseline and the deadline run.
    assert run_pi("cpp", str(baseline), timeout=240).returncode == 0
    start = time.monotonic()
    proc = run_pi("cpp", str(baseline), timeout=240)
    base_elapsed = time.monotonic() - start
    assert proc.returncode == 0, proc.stderr
    start = time.monotonic()
    proc = run_pi("cpp", str(timed), timeout=240)
    timed_elapsed = time.monotonic() - start
    assert proc.returncode == 0, proc.stderr
    assert "done" in proc.stdout and "pi-cpp: done" in proc.stdout
    # The deadline's extra cost over a normal round-trip is the budget plus the
    # restart/reap of the hung worker; the old detached-branch path missed it.
    delta = timed_elapsed - base_elapsed
    assert delta < 0.5 + 0.5, \
        f"deadline added {delta:.2f}s over a normal call (budget 0.5s)"
    assert wait_process_gone("hungprobe", timeout=5.0), \
        "the timed-out worker process was not reaped"


def test_restart_replay_drains_stale_ring_frames(tmp_path):
    """T1.4: restart replay must not deadlock on a full one-slot halo ring.

    Each iteration sends two frames into its own Ring[2] ring (self-coupled),
    then a worker call.  Killing the worker makes the attempt fail *after* the
    sends: the replay re-runs the controller body and would block forever on
    the full ring unless the stale-epoch frames are drained.  Before the epoch
    fix this exits 1 with PushTimeout after ~30 s.
    """
    require_toolchain()
    _warm_runtime(tmp_path)
    _write(tmp_path / "ringprobe.lambda", RING_WORKER)
    program = tmp_path / "ring_replay.pi"
    _write(program, RING_PROTOCOL + RING_ELEM + """
system RingSystem() {
  instances { e[i] : RingElem() for i in 0..1 using { w: "ringprobe.lambda" } }
  couple { couple_ring_block(1) }
  expose step = <push () into every e's tick channel>
}

program Main() = scope {
  g → RingSystem()
  iterate(3) {
    kill_worker(g.e[0].w)
    g.step()
  }
  s → await call(g.e[0].w, "ping")
  emit("ring replay ok", s[0])
  g.close()
}
""")
    start = time.monotonic()
    proc = run_pi("cpp", str(program), timeout=180)
    elapsed = time.monotonic() - start
    assert proc.returncode == 0, proc.stderr
    assert "ring replay ok 42" in proc.stdout
    assert "pi-cpp: done" in proc.stdout
    assert elapsed < 25.0, f"restart replay stalled for {elapsed:.1f}s"


def test_restart_replay_ring_stress_no_deadlock(tmp_path):
    """T1.4 stress: a 3-instance ring survives repeated kill+replay iterations.

    Exercises the epoch drain when the stale frames are addressed to *other*
    instances (only instance 0's worker dies each round) and checks that the
    replay stress terminates under the bounded restart budget instead of
    deadlocking.
    """
    require_toolchain()
    _warm_runtime(tmp_path)
    _write(tmp_path / "ringprobe3.lambda", RING_WORKER)
    elem = """
elem RingElem3() {
  in  tick      : Chan[()]
  in  halos_in  : Ring[2]
  out halos_out : Ring[2]
  worker w      : Worker⟨Ring⟩

  ctrl loop =
    serve(tick) { _ ⇒
      send(halos_out[0], empty())
      send(halos_out[1], empty())
      await call(w, "ping")
      recv(halos_in[0])
      recv(halos_in[1])
    }

  on_failure {
    | WorkerDied ⇒ restart(max = 12)
    | _         ⇒ escalate
  }

  contract { terminates_on = close(tick) }
}
"""
    program = tmp_path / "ring_stress.pi"
    _write(program, RING_PROTOCOL + elem + """
system RingSystem3() {
  instances { e[i] : RingElem3() for i in 0..3 using { w: "ringprobe3.lambda" } }
  couple { couple_ring_block(3) }
  expose step = <push () into every e's tick channel>
}

program Main() = scope {
  g → RingSystem3()
  iterate(5) {
    kill_worker(g.e[0].w)
    g.step()
  }
  s → await call(g.e[1].w, "ping")
  emit("ring3 replay ok", s[0])
  g.close()
}
""")
    start = time.monotonic()
    proc = run_pi("cpp", str(program), timeout=180)
    elapsed = time.monotonic() - start
    assert proc.returncode == 0, proc.stderr
    assert "ring3 replay ok 42" in proc.stdout
    assert "pi-cpp: done" in proc.stdout
    assert elapsed < 25.0, f"ring replay stress stalled for {elapsed:.1f}s"
