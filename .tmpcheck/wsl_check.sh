#!/usr/bin/env bash
# One-off WSL strict-warning check for the csrc runtime bundle.
set -u
cd /mnt/c/Users/mumuj/Documents/lambda || exit 99
FLAGS="-std=c11 -Wall -Wextra -Wunused-function -Wunused-variable -Wmissing-prototypes -Wstrict-prototypes -Werror"
fail=0
echo "--- bundle CPU"
clang $FLAGS -c .tmpcheck/bundle_linux_cpu.c -o /tmp/bundle_cpu.o || fail=1
echo "--- bundle GPU"
clang $FLAGS -DLAMBDA_ENABLE_EXPERIMENTAL_GPU=1 -c .tmpcheck/bundle_linux_cpu.c -o /tmp/bundle_gpu.o || fail=1
echo "--- standalone CPU+GPU"
for f in csrc/*.c; do
    base=$(basename "$f" .c)
    if clang $FLAGS -I csrc -c "$f" -o "/tmp/${base}_cpu.o"; then
        echo "OK   $f cpu"
    else
        echo "FAIL $f cpu"; fail=1
    fi
    if clang $FLAGS -DLAMBDA_ENABLE_EXPERIMENTAL_GPU=1 -I csrc -c "$f" -o "/tmp/${base}_gpu.o"; then
        echo "OK   $f gpu"
    else
        echo "FAIL $f gpu"; fail=1
    fi
done
echo "--- unreachable-code probe (bundle)"
clang $FLAGS -Wunreachable-code -c .tmpcheck/bundle_linux_cpu.c -o /tmp/bundle_unreach.o || fail=1
echo "wsl failures: $fail"
exit $fail
