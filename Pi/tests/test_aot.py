"""AOT compiler/runtime: build flags and PR.md A1-A6.

The AOT path had no test at all (3A/3B), so these tests compile and run real
native binaries.  ``-std=gnu99`` is exercised implicitly: with the old
``-std=c99`` the runtime does not compile on POSIX (usleep/setenv undeclared),
and on Windows the flag is accepted by clang as well.

T1.4 item 4 checks A1-A6 *parity* with the C++ runtime: the same safe-artifact
rule (including NUL/``:``), HELLO schema/stream validation, frame-length
validation before allocation, and single-pass request serialisation in
``pi_call``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from conftest import PI_ROOT, REPO_ROOT, fake_worker, require_toolchain, run_pi

PROTO = """protocol F {
  op ping : () → Shard
  errors : { 10001: "unknown_op" }
  purity : Pure
}
"""

FAKE_PROGRAM = PROTO + """
program Main() = scope {
  w → Pool("__WORKER__", 1).recruit(1)
  v → await call(w, "ping")
  emit("ping", v)
}
"""


def _exe(tmp_path: Path, name: str) -> Path:
    return tmp_path / (name + (".exe" if os.name == "nt" else ""))


def _compile(tmp_path: Path, name: str, text: str, *extra: str) -> Path:
    path = tmp_path / (name + ".pi")
    path.write_text(text, encoding="utf-8", newline="\n")
    exe = _exe(tmp_path, name)
    proc = run_pi("aot", str(path), "-o", str(exe), *extra, timeout=240)
    assert proc.returncode == 0, proc.stderr
    return exe


def _run(exe: Path, *, cwd: Path | None = None, env: dict | None = None,
         timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run([str(exe)], capture_output=True, timeout=timeout,
                          cwd=str(cwd) if cwd else None, env=env)


def test_aot_builds_its_own_runtime_and_runs_without_out_dir(tmp_path):
    """A1: no ``--out`` must print a summary instead of writing '/'+name.csv."""
    require_toolchain()
    src = PI_ROOT / "examples" / "report_demo.pi"
    exe = _exe(tmp_path, "report_demo")
    proc = run_pi("aot", str(src), "-o", str(exe), timeout=240)
    assert proc.returncode == 0, proc.stderr
    run = _run(exe, cwd=tmp_path)
    assert run.returncode == 0, run.stderr
    assert b"series index: 128 points" in run.stdout
    assert list(tmp_path.glob("*.csv")) == []
    assert not (tmp_path / "index.csv").exists()


def test_aot_out_dir_writes_artifacts(tmp_path):
    require_toolchain()
    src = PI_ROOT / "examples" / "report_demo.pi"
    exe = _exe(tmp_path, "report_out")
    data = tmp_path / "data"
    proc = run_pi("aot", str(src), "-o", str(exe), "--out", str(data), timeout=240)
    assert proc.returncode == 0, proc.stderr
    run = _run(exe, cwd=tmp_path)
    assert run.returncode == 0, run.stderr
    assert (data / "index.csv").is_file()
    assert (data / "index.csv").read_text(encoding="utf-8").startswith("x,y")


def test_aot_rejects_unsafe_artifact_labels(tmp_path):
    """A2: ``../`` labels must not escape the output directory."""
    require_toolchain()
    data = tmp_path / "data"
    exe = _compile(tmp_path, "escape", """program Main() = scope {
  xs → payload(range(0, 10))
  emit_series("../ESCAPED_aot", xs)
}
""", "--out", str(data))
    run = _run(exe, cwd=tmp_path)
    assert run.returncode != 0
    assert b"unsafe artifact name" in run.stderr
    assert not (tmp_path / "ESCAPED_aot.csv").exists()
    assert not (data / "ESCAPED_aot.csv").exists()
    assert not Path(os.path.abspath(os.sep) + "ESCAPED_aot.csv").exists()


def test_aot_preserves_nul_and_control_characters_in_strings(tmp_path):
    """A5: strings carry a length; printf("%s")-style truncation is gone."""
    require_toolchain()
    path = tmp_path / "nultext.pi"
    path.write_text(
        'program Main() = scope {\n  emit_text("note", "a\x00b")\n}\n',
        encoding="utf-8", newline="\n")
    exe = _exe(tmp_path, "nultext")
    proc = run_pi("aot", str(path), "-o", str(exe), timeout=240)
    assert proc.returncode == 0, proc.stderr
    run = _run(exe)
    assert run.returncode == 0, run.stderr
    assert b"a\x00b" in run.stdout


def test_aot_rejects_worker_with_wrong_schema(tmp_path):
    """A3: the AOT runtime verifies the worker's HELLO schema hash."""
    require_toolchain()
    worker = tmp_path / "fake_worker.exe"
    shutil.copy2(fake_worker(), worker)
    exe = _compile(tmp_path, "schema", FAKE_PROGRAM.replace("__WORKER__", worker.name))
    env = {**os.environ, "PI_FAKE_MODE": "bad_schema"}
    env.pop("PI_FAKE_SCHEMA", None)
    run = _run(exe, env=env)
    assert run.returncode != 0
    assert b"schema mismatch" in run.stderr


def test_aot_validates_reply_frame_lengths(tmp_path):
    """A4: a negative stats count must not under-read the frame buffer."""
    require_toolchain()
    from pilang.parser import parse
    from pilang.worker import schema_hex

    proto = parse(PROTO).protocols["F"]
    hash_hex = schema_hex(proto)
    worker = tmp_path / "fake_worker.exe"
    shutil.copy2(fake_worker(), worker)
    exe = _compile(tmp_path, "badframe", FAKE_PROGRAM.replace("__WORKER__", worker.name))
    env = {**os.environ, "PI_FAKE_MODE": "stats_negative", "PI_FAKE_SCHEMA": hash_hex}
    run = _run(exe, env=env)
    # A clean pi-aot error (exit 1), not a crash from the huge/negative length.
    assert run.returncode == 1
    assert b"stats length" in run.stderr


def test_aot_checked_integer_conversion(tmp_path):
    """P7: the AOT ``pi_as_int`` is range-checked too."""
    require_toolchain()
    exe = _compile(tmp_path, "largeint", """program Main() = scope {
  xs → payload(range(0, 1e30))
}
""")
    run = _run(exe)
    assert run.returncode == 1
    assert b"integer out of range" in run.stderr


# ---------------------------------------------------------------------------
# T1.4 item 4: A1-A6 hardening parity
# ---------------------------------------------------------------------------

ECHO_PROTO = """protocol Echo {
  op echo : (Shard) → Shard
  errors : { 10001: "unknown_op" }
  purity : Pure
}
"""


def _proto_hash(proto_text: str) -> str:
    from pilang.parser import parse
    from pilang.worker import schema_hex

    mod = parse(proto_text, "<schema>")
    return schema_hex(next(iter(mod.protocols.values())))


def test_aot_rejects_unsafe_nul_and_colon_artifact_labels(tmp_path):
    """A2 parity: the C++ runtime rejects NUL and ``:``; the AOT runtime must too."""
    require_toolchain()
    data = tmp_path / "data"
    colon = _compile(tmp_path, "colon_label", """program Main() = scope {
  xs → payload(range(0, 10))
  emit_series("a:b", xs)
}
""", "--out", str(data))
    run = _run(colon, cwd=tmp_path)
    assert run.returncode != 0
    assert b"unsafe artifact name" in run.stderr
    assert not (data / "a:b.csv").exists()

    nul_src = tmp_path / "nul_label.pi"
    nul_src.write_text(
        'program Main() = scope {\n  xs → payload(range(0, 10))\n'
        '  emit_series("a\x00b", xs)\n}\n',
        encoding="utf-8", newline="\n")
    exe = _exe(tmp_path, "nul_label")
    proc = run_pi("aot", str(nul_src), "-o", str(exe), "--out", str(data), timeout=240)
    assert proc.returncode == 0, proc.stderr
    run = _run(exe, cwd=tmp_path)
    assert run.returncode != 0
    assert b"unsafe artifact name" in run.stderr


def test_aot_rejects_worker_hello_with_nonzero_stream_id(tmp_path):
    """A3 parity: the C++ runtime requires HELLO stream id 0; AOT must too."""
    require_toolchain()
    worker = tmp_path / "fake_worker.exe"
    shutil.copy2(fake_worker(), worker)
    exe = _compile(tmp_path, "bad_stream", FAKE_PROGRAM.replace("__WORKER__", worker.name))
    env = {**os.environ, "PI_FAKE_MODE": "bad_stream", "PI_FAKE_SCHEMA": _proto_hash(PROTO)}
    run = _run(exe, env=env)
    assert run.returncode != 0
    assert b"worker HELLO stream id" in run.stderr


def test_aot_rejects_oversized_reply_frame_before_reading_it(tmp_path):
    """A4 parity: a frame length past PI_MAX_FRAME is rejected up front."""
    require_toolchain()
    worker = tmp_path / "fake_worker.exe"
    shutil.copy2(fake_worker(), worker)
    exe = _compile(tmp_path, "huge_frame", FAKE_PROGRAM.replace("__WORKER__", worker.name))
    env = {**os.environ, "PI_FAKE_MODE": "huge_length",
           "PI_FAKE_SCHEMA": _proto_hash(PROTO)}
    run = _run(exe, env=env, timeout=60)
    assert run.returncode == 1
    assert b"reply BadFrame length" in run.stderr


def test_aot_rejects_the_long_max_rounding_edge(tmp_path):
    """A4/P7 parity: 2^63 is out of range even though ``(double)LONG_MAX`` rounds to it.

    The old check ``d > (double)LONG_MAX`` let exactly 2^63 through on LP64 and
    the raw double->long cast was then undefined behaviour.
    """
    require_toolchain()
    exe = _compile(tmp_path, "int_edge", """program Main() = scope {
  xs → payload(range(0, 9223372036854775808.0))
}
""")
    run = _run(exe)
    assert run.returncode == 1
    assert b"integer out of range" in run.stderr


def test_aot_counts_and_serialises_payload_arguments_once(tmp_path):
    """A6: count first, serialise once; a payload argument still flattens correctly.

    The fake worker replies with the number of argument lines it received, which
    is 1 (payload length line) + 5 (values) for ``call(w, "echo", range(0,5))``.
    """
    require_toolchain()
    worker = tmp_path / "fake_worker.exe"
    shutil.copy2(fake_worker(), worker)
    exe = _compile(tmp_path, "echo_args", ECHO_PROTO + """
program Main() = scope {
  w → Pool("fake_worker.exe", 1).recruit(1)
  xs → payload(range(0, 5))
  v → await call(w, "echo", xs)
  emit("args", v)
}
""")
    env = {**os.environ, "PI_FAKE_MODE": "echo_nargs",
           "PI_FAKE_SCHEMA": _proto_hash(ECHO_PROTO)}
    run = _run(exe, env=env)
    assert run.returncode == 0, run.stderr
    assert b"args [6]" in run.stdout


def test_aot_pi_call_has_a_single_serialisation_pass():
    """A6 (static guard): ``pi_call`` counts then formats/writes exactly once."""
    source = (PI_ROOT / "pilang" / "aot_runtime.c").read_text(encoding="utf-8")
    start = source.index("static PiVal pi_call(")
    end = source.index("static FILE *open_out", start)
    body = source[start:end]
    assert body.count("count_arg(&nargs,") == 1
    assert body.count("append_arg(&req,") == 1
    assert body.count("write_all(w, req.p, req.n)") == 1
    assert body.index("count_arg(&nargs,") < body.index("append_arg(&req,")
