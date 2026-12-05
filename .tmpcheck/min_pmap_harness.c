#include "runtime.h"

static Value *fn1(void *env, Value *arg) {
    (void)env;
    double x = (double)arg->i + 0.5;
    lambda_release(arg);
    return lambda_box_float(x);
}

int main(int argc, char **argv) {
    int64_t n = argc > 1 ? (int64_t)atoi(argv[1]) : 1000;
    lambda_runtime_init();
    Value *f = lambda_make_closure((void *)fn1, NULL);
    Value *out = lambda_arrayf_pmap(f, n);
    if (!out || out->tag != TAG_ARRAYF || out->i != n) return 2;
    if (lambda_arrayf_get(out, 7) != 7.5) return 3;
    lambda_release(out);
    fprintf(stderr, "live=%lld\n", (long long)live_values);
    lambda_flush();
    printf("ok\n");
    return 0;
}
