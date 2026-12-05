"""PR-17: the per-arena refcount/free-list layer is thread safe.

The Lambda front end still rejects `data` allocation inside ``pmap``
(``check_pmap_function``: the arena was not thread safe before PR-17), so a
language-level parallel program cannot exercise arena allocation on several
threads yet.  This test drives the runtime directly instead: a C harness links
the real runtime (``RUNTIME_C``) compiled in the atomic-RC variant, then eight
threads allocate, retain, drop and recycle rows of one shared arena under
``LAMBDA_ARENA_MAX_ROWS``.

Expected observable behaviour (the point of Appendix F.5's thread test):

* no crash / heap corruption and no "released after it was freed" diagnostic;
* the shared free list really is shared: the arena high-water mark stays near
  the number of threads instead of growing with the total allocation count;
* every row is reclaimed and recycled (``reused`` is close to ``allocs``).

The per-arena lock is the documented choice (see the ``AdtArena`` comment in
runtime.py): one atomic spinlock under ``LAMBDA_ATOMIC_RC``, a no-op in the
single-threaded runtime.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

HARNESS = r"""
#ifdef _WIN32
#include <windows.h>
#endif

typedef struct { AdtArena *a; int64_t iterations; int64_t failures; } Worker;

static void free_row(AdtArena *ar, int64_t id) {
    if (lambda_arena_dec(ar, id)) lambda_arena_reclaim(ar, id);
}

#ifdef _WIN32
static DWORD WINAPI run_worker(LPVOID raw) {
#else
static void *run_worker(void *raw) {
#endif
    Worker *w = (Worker *)raw;
    for (int64_t i = 0; i < w->iterations; i++) {
        int64_t id = lambda_arena_alloc2(w->a, 1, (uint64_t)i, 0);
        /* A retained row survives the first drop and dies on the second. */
        lambda_arena_retain(w->a, id);
        lambda_arena_drop(w->a, (void *)free_row, id);
        lambda_arena_drop(w->a, (void *)free_row, id);
        int64_t id2 = lambda_arena_alloc1(w->a, 0, (uint64_t)i);
        lambda_arena_drop(w->a, (void *)free_row, id2);
    }
#ifdef _WIN32
    return 0;
#else
    return NULL;
#endif
}

int main(int argc, char **argv) {
    int threads = argc > 1 ? atoi(argv[1]) : 8;
    int64_t iterations = argc > 2 ? atoll(argv[2]) : 5000;
    AdtArena *a = lambda_arena_new(2);
    Worker workers[32];
    memset(workers, 0, sizeof(workers));
#ifdef _WIN32
    HANDLE hs[32];
    for (int i = 0; i < threads; i++) {
        workers[i].a = a;
        workers[i].iterations = iterations;
        hs[i] = CreateThread(NULL, 0, run_worker, &workers[i], 0, NULL);
    }
    for (int i = 0; i < threads; i++) {
        WaitForSingleObject(hs[i], INFINITE);
        CloseHandle(hs[i]);
    }
#else
    pthread_t th[32];
    for (int i = 0; i < threads; i++) {
        workers[i].a = a;
        workers[i].iterations = iterations;
        pthread_create(&th[i], NULL, run_worker, &workers[i]);
    }
    for (int i = 0; i < threads; i++) pthread_join(th[i], NULL);
#endif
    int64_t failures = 0;
    for (int i = 0; i < threads; i++) failures += workers[i].failures;
    printf("threads=%d iterations=%lld failures=%lld\n", threads,
           (long long)iterations, (long long)failures);
    lambda_arena_free(a);
    return failures == 0 ? 0 : 1;
}
"""

STAT_RE = re.compile(
    r"arena rows: (\d+) peak=(\d+) allocs=(\d+) fresh=(\d+) "
    r"reclaims=(\d+) reused=(\d+) free=(\d+) dropped=(\d+)")


def _cache_dir() -> Path | None:
    """Per-user cache directory (same convention as lambda.py's runtime cache).

    The harness executable is cached by content hash: a freshly written
    Windows executable pays a one-time virus-scanner cost on first launch, so
    keeping one stable path makes repeated test runs cheap.
    """
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
            os.path.expanduser("~"), ".cache")
    path = Path(base) / "lambda"
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        return path
    except OSError:
        return None


def test_per_arena_free_list_is_thread_safe(tmp_path: Path) -> None:
    clang = shutil.which("clang")
    if clang is None:
        pytest.skip("clang is required for the arena runtime harness")
    sys.path.insert(0, str(ROOT))
    from runtime import RUNTIME_C  # collection stays cheap
    from runtime_ext import RUNTIME_EXTRA_C

    src = tmp_path / "arena_threads.c"
    src.write_text(RUNTIME_C + RUNTIME_EXTRA_C + HARNESS, encoding="utf-8")
    suffix = ".exe" if os.name == "nt" else ""
    cache = _cache_dir()
    if cache is None:
        exe = tmp_path / f"arena_threads{suffix}"
        cached = False
    else:
        key = hashlib.sha256(
            (RUNTIME_C + RUNTIME_EXTRA_C + HARNESS + clang + sys.platform).encode("utf-8")
        ).hexdigest()[:20]
        exe = cache / f"arena-threads-{key}{suffix}"
        cached = exe.is_file()
    if not cached:
        out = exe
        if cache is not None:
            import tempfile
            fd, tmp_out = tempfile.mkstemp(dir=cache, prefix="arena-threads-",
                                           suffix=".tmp")
            os.close(fd)
            out = Path(tmp_out)
        cmd = [clang, "-O2", "-DLAMBDA_ATOMIC_RC=1", str(src), "-o", str(out)]
        if os.name == "nt":
            cmd += ["-luser32", "-lgdi32"]
        else:
            cmd += ["-lm", "-pthread"]
        built = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if out != exe:
            if built.returncode == 0:
                try:
                    os.replace(out, exe)
                except OSError:  # another pytest process installed it first
                    try:
                        out.unlink()
                    except OSError:
                        pass
            else:
                try:
                    out.unlink()
                except OSError:
                    pass
        assert built.returncode == 0, built.stderr[-4000:]

    threads, iterations = 8, 2000
    env = dict(os.environ)
    env["LAMBDA_ARENA_MAX_ROWS"] = "100000"
    env["LAMBDA_ARENA_STATS"] = "1"
    run = subprocess.run([str(exe), str(threads), str(iterations)],
                         capture_output=True, text=True, env=env, timeout=300)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "failures=0" in run.stdout
    match = STAT_RE.search(run.stderr)
    assert match, run.stderr
    rows, peak, allocs, _fresh, reclaims, reused, _free, _dropped = (
        int(value) for value in match.groups())
    assert allocs == threads * iterations * 2, match.group(0)
    assert reclaims == allocs, match.group(0)
    assert reused >= allocs - threads, match.group(0)
    # Shared free list: the row high-water mark is bounded by concurrent
    # owners, not by the total allocation count.
    assert peak <= threads * 2, match.group(0)
    assert rows <= threads * 2, match.group(0)
