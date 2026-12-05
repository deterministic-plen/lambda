#include "runtime.h"

/* Minimal runtime smoke harness: links the concatenated csrc bundle into a
   real executable so duplicate definitions or missing symbols fail the check
   (a plain -c compile cannot detect either). */
int main(void) {
    lambda_runtime_init();
    Value *v = lambda_box_int(42);
    if (lambda_get_int(v) != 42) return 2;
    lambda_release(v);
    Value *arr = lambda_arrayf_new(4, 1.5);
    if (lambda_arrayf_length(arr) != 4) return 3;
    if (lambda_arrayf_get(arr, 3) != 1.5) return 4;
    lambda_release(arr);
    lambda_flush();
    return 0;
}
