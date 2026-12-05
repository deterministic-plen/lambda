#include "runtime.h"

/* Direct C harness for the experimental GPU entry points: with no GPU (or no
   NVRTC, or a kernel that fails to compile) they must fall back to the CPU
   implementation, return correct values, and leave no live Values behind. */
static Value *gpu_test_fn(void *env, Value *arg) {
    (void)env;
    double x = (double)arg->i + 0.5;
    lambda_release(arg); /* pmap passes an owned argument */
    return lambda_box_float(x);
}

int main(void) {
    lambda_runtime_init();
    const int64_t n = 2000000; /* above the GPU dispatch threshold */
    const char *bad_cuda = "this is not valid cuda source;";
    Value *f = lambda_make_closure((void *)gpu_test_fn, NULL);
    Value *out = lambda_gpu_arrayf_pmap(f, n, bad_cuda);
    if (!out || out->tag != TAG_ARRAYF || out->i != n) return 2;
    if (lambda_arrayf_get(out, 7) != 7.5) return 3;
    lambda_release(out);
    Value *in0 = lambda_arrayf_new(n, 3.0);
    Value *f2 = lambda_make_closure((void *)gpu_test_fn, NULL);
    Value *out2 = lambda_gpu_arrayf_pmap1(f2, n, bad_cuda, in0);
    if (!out2 || out2->tag != TAG_ARRAYF || out2->i != n) return 4;
    if (lambda_arrayf_get(out2, 7) != 7.5) return 5;
    lambda_release(out2);
    lambda_release(in0);
    if (live_values != 0) {
        fprintf(stderr, "gpu fallback leaked: live=%lld\n",
                (long long)live_values);
        return 6;
    }
    lambda_flush();
    printf("gpu fallback ok\n");
    return 0;
}
