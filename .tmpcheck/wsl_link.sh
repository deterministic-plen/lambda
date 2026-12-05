#!/usr/bin/env bash
# One-off WSL link/run check for the concatenated runtime bundle.
set -u
cd /mnt/c/Users/mumuj/Documents/lambda || exit 99
FLAGS="-std=c11 -Wall -Wextra -Werror"
fail=0
for mode in cpu gpu; do
    def=""
    extra=""
    if [ "$mode" = gpu ]; then
        def="-DLAMBDA_ENABLE_EXPERIMENTAL_GPU=1"
        extra="-ldl"
    fi
    echo "--- link+run $mode"
    if clang $FLAGS -I csrc $def .tmpcheck/link_harness.c .tmpcheck/bundle_linux_cpu.c \
        -o "/tmp/link_$mode" -lm -pthread $extra; then
        "/tmp/link_$mode" && echo "OK link/run $mode" || { echo "RUN FAIL $mode"; fail=1; }
    else
        echo "LINK FAIL $mode"; fail=1
    fi
done
exit $fail
