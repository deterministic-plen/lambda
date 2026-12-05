#include "runtime.h"

/* ------------------------------------------------------------------ */
/* flat arrays (one RC header, contiguous unboxed element storage)     */
/* ------------------------------------------------------------------ */
static int64_t array_index(Value *a, int32_t tag, int64_t idx) {
    if (!a || a->tag != tag) fail_type(tag_name(tag), a);
    if (idx < 0 || idx >= a->i) fail("array index out of bounds");
    return idx;
}

void lambda_array_bounds_fail(void) {
    fail("array index out of bounds");
}

static size_t checked_array_bytes(int64_t n, size_t elem) {
    if (n < 0) fail("array size must be non-negative");
    if ((uint64_t)n > (uint64_t)(SIZE_MAX / elem))
        fail("array size is too large");
    size_t bytes = (size_t)n * elem;
    return bytes ? bytes : 1;
}

Value *lambda_arrayf_new(int64_t n, double init) {
    Value *a = value_alloc(TAG_ARRAYF);
    a->i = n;
    size_t cap = 0;
    a->p = pool_take(checked_array_bytes(n, sizeof(double)), &cap);
    double *d = (double *)a->p;
    for (int64_t i = 0; i < n; ++i) d[i] = init;
    return a;
}

/* pmap fully overwrites every element, so skip the zero fill. */
Value *lambda_arrayf_new_uninit(int64_t n) {
    Value *a = value_alloc(TAG_ARRAYF);
    a->i = n;
    size_t cap = 0;
    a->p = pool_take(checked_array_bytes(n, sizeof(double)), &cap);
    return a;
}

Value *lambda_arrayi_new_uninit(int64_t n) {
    Value *a = value_alloc(TAG_ARRAYI);
    a->i = n;
    size_t cap = 0;
    a->p = pool_take(checked_array_bytes(n, sizeof(int64_t)), &cap);
    return a;
}

double lambda_arrayf_get_unchecked(Value *a, int64_t idx) {
    if (!a || a->tag != TAG_ARRAYF) fail_type("ArrayF", a);
    return ((double *)a->p)[idx];
}

double lambda_arrayf_get(Value *a, int64_t idx) {
    idx = array_index(a, TAG_ARRAYF, idx);
    return ((double *)a->p)[idx];
}

void lambda_arrayf_set(Value *a, int64_t idx, double value) {
    idx = array_index(a, TAG_ARRAYF, idx);
    ((double *)a->p)[idx] = value;
}

int64_t lambda_arrayf_length(Value *a) {
    if (!a || a->tag != TAG_ARRAYF) fail_type("ArrayF", a);
    return a->i;
}

Value *lambda_arrayf_clone(Value *a) {
    if (!a || a->tag != TAG_ARRAYF) fail_type("ArrayF", a);
    Value *b = lambda_arrayf_new(a->i, 0.0);
    memcpy(b->p, a->p, sizeof(double) * (size_t)a->i);
    return b;
}

Value *lambda_arrayi_new(int64_t n, int64_t init) {
    Value *a = value_alloc(TAG_ARRAYI);
    a->i = n;
    size_t cap = 0;
    a->p = pool_take(checked_array_bytes(n, sizeof(int64_t)), &cap);
    int64_t *d = (int64_t *)a->p;
    for (int64_t i = 0; i < n; ++i) d[i] = init;
    return a;
}

int64_t lambda_arrayi_get(Value *a, int64_t idx) {
    idx = array_index(a, TAG_ARRAYI, idx);
    return ((int64_t *)a->p)[idx];
}

void lambda_arrayi_set(Value *a, int64_t idx, int64_t value) {
    idx = array_index(a, TAG_ARRAYI, idx);
    ((int64_t *)a->p)[idx] = value;
}

int64_t lambda_arrayi_length(Value *a) {
    if (!a || a->tag != TAG_ARRAYI) fail_type("ArrayI", a);
    return a->i;
}

Value *lambda_arrayi_clone(Value *a) {
    if (!a || a->tag != TAG_ARRAYI) fail_type("ArrayI", a);
    Value *b = lambda_arrayi_new(a->i, 0);
    memcpy(b->p, a->p, sizeof(int64_t) * (size_t)a->i);
    return b;
}

static int64_t byte_value(int64_t x) {
    if (x < 0 || x > 255) fail("byte value must be in 0..255");
    return x;
}

Value *lambda_arrayb_new(int64_t n, int64_t init) {
    Value *a = value_alloc(TAG_ARRAYB);
    a->i = n;
    size_t cap = 0;
    a->p = pool_take(checked_array_bytes(n, 1), &cap);
    uint8_t *d = (uint8_t *)a->p;
    uint8_t b = (uint8_t)byte_value(init);
    for (int64_t i = 0; i < n; ++i) d[i] = b;
    return a;
}

int64_t lambda_arrayb_get(Value *a, int64_t idx) {
    idx = array_index(a, TAG_ARRAYB, idx);
    return (int64_t)((uint8_t *)a->p)[idx];
}

void lambda_arrayb_set(Value *a, int64_t idx, int64_t value) {
    idx = array_index(a, TAG_ARRAYB, idx);
    ((uint8_t *)a->p)[idx] = (uint8_t)byte_value(value);
}

int64_t lambda_arrayb_length(Value *a) {
    if (!a || a->tag != TAG_ARRAYB) fail_type("ArrayB", a);
    return a->i;
}

Value *lambda_arrayb_clone(Value *a) {
    if (!a || a->tag != TAG_ARRAYB) fail_type("ArrayB", a);
    Value *b = lambda_arrayb_new(a->i, 0);
    memcpy(b->p, a->p, (size_t)a->i);
    return b;
}

/* ------------------------------------------------------------------ */
/* boxed generic arrays (Array<T>)                                     */
/* ------------------------------------------------------------------ */
Value *lambda_arrayg_of(Value *list) {
    if (!list) fail("array of null");
    int64_t n = 0;
    Value *cur = list;
    while (cur && cur->tag == TAG_CONS) {
        n++;
        cur = (Value *)cur->p;
    }
    if (!cur || cur->tag != TAG_NIL) fail_type("List", cur);
    Value *a = value_alloc(TAG_ARRAYG);
    a->i = n;
    size_t cap = 0;
    a->p = pool_take(checked_array_bytes(n, sizeof(Value *)), &cap);
    Value **slots = (Value **)a->p;
    cur = list;
    for (int64_t i = 0; i < n; i++) {
        slots[i] = (Value *)(intptr_t)cur->i;
        Value *next = (Value *)cur->p;
        free(cur);
        STAT_ADD(value_frees, 1);
        STAT_ADD(live_values, -1);
        cur = next;
    }
    return a;
}

Value *lambda_arrayg_new(int64_t n, Value *init) {
    if (n < 0) fail("array size must be non-negative");
    Value *a = value_alloc(TAG_ARRAYG);
    a->i = n;
    size_t cap = 0;
    a->p = pool_take(checked_array_bytes(n, sizeof(Value *)), &cap);
    Value **slots = (Value **)a->p;
    for (int64_t i = 0; i < n; i++) {
        lambda_retain(init);
        slots[i] = init;
    }
    return a;
}

int64_t lambda_arrayg_length(Value *a) {
    if (!a || a->tag != TAG_ARRAYG) fail_type("Array", a);
    return a->i;
}

Value *lambda_arrayg_get(Value *a, int64_t idx) {
    idx = array_index(a, TAG_ARRAYG, idx);
    Value *e = ((Value **)a->p)[idx];
    lambda_retain(e);
    return e;
}

Value *lambda_arrayg_clone(Value *a) {
    if (!a || a->tag != TAG_ARRAYG) fail_type("Array", a);
    Value *b = value_alloc(TAG_ARRAYG);
    b->i = a->i;
    size_t cap = 0;
    b->p = pool_take(checked_array_bytes(a->i, sizeof(Value *)), &cap);
    Value **src = (Value **)a->p;
    Value **dst = (Value **)b->p;
    for (int64_t i = 0; i < a->i; i++) {
        lambda_retain(src[i]);
        dst[i] = src[i];
    }
    return b;
}

Value *lambda_arrayg_set(Value *a, int64_t idx, Value *v) {
    idx = array_index(a, TAG_ARRAYG, idx);
    if (value_rc_load(a) > 1) {
        Value *b = lambda_arrayg_clone(a);
        lambda_release(a);
        Value **slots = (Value **)b->p;
        lambda_release(slots[idx]);
        slots[idx] = v;
        return b;
    }
    Value **slots = (Value **)a->p;
    lambda_release(slots[idx]);
    slots[idx] = v;
    return a;
}

int64_t lambda_arrayi_sum(Value *a) {
    if (!a || a->tag != TAG_ARRAYI) fail_type("ArrayI", a);
    const int64_t *restrict p = (const int64_t *)a->p;
    int64_t n = a->i;
    uint64_t s = 0;
#pragma clang loop vectorize(enable) interleave(enable)
    for (int64_t i = 0; i < n; ++i) s += (uint64_t)p[i];
    return (int64_t)s;
}

double lambda_arrayf_sum(Value *a) {
    if (!a || a->tag != TAG_ARRAYF) fail_type("ArrayF", a);
    const double *restrict p = (const double *)a->p;
    int64_t n = a->i;
    double s = 0.0;
#pragma clang loop vectorize(enable) interleave(enable)
    for (int64_t i = 0; i < n; ++i) s += p[i];
    return s;
}

static int64_t list_length(Value *list) {
    int64_t n = 0;
    Value *cur = list;
    while (cur && cur->tag == TAG_CONS) { n++; cur = (Value *)cur->p; }
    if (!cur || cur->tag != TAG_NIL) fail_type("List", list);
    return n;
}

Value *lambda_arrayf_of(Value *list) {
    int64_t n = list_length(list);
    Value *a = lambda_arrayf_new(n, 0.0);
    double *d = (double *)a->p;
    Value *cur = list;
    for (int64_t i = 0; i < n; ++i) {
        Value *head = (Value *)(intptr_t)cur->i;
        if (!head || head->tag != TAG_FLOAT) fail_type("Float", head);
        double x; memcpy(&x, &head->i, sizeof(double));
        d[i] = x;
        cur = (Value *)cur->p;
    }
    lambda_release(list);
    return a;
}

Value *lambda_arrayi_of(Value *list) {
    int64_t n = list_length(list);
    Value *a = lambda_arrayi_new(n, 0);
    int64_t *d = (int64_t *)a->p;
    Value *cur = list;
    for (int64_t i = 0; i < n; ++i) {
        Value *head = (Value *)(intptr_t)cur->i;
        if (!head || head->tag != TAG_INT) fail_type("Int", head);
        d[i] = head->i;
        cur = (Value *)cur->p;
    }
    lambda_release(list);
    return a;
}

Value *lambda_arrayb_of(Value *list) {
    int64_t n = list_length(list);
    Value *a = lambda_arrayb_new(n, 0);
    uint8_t *d = (uint8_t *)a->p;
    Value *cur = list;
    for (int64_t i = 0; i < n; ++i) {
        Value *head = (Value *)(intptr_t)cur->i;
        if (!head || head->tag != TAG_INT) fail_type("Int", head);
        d[i] = (uint8_t)byte_value(head->i);
        cur = (Value *)cur->p;
    }
    lambda_release(list);
    return a;
}

Value *lambda_op_arrayf_of(Value *list) { return lambda_arrayf_of(list); }
Value *lambda_op_arrayi_of(Value *list) { return lambda_arrayi_of(list); }
Value *lambda_op_arrayb_of(Value *list) { return lambda_arrayb_of(list); }

Value *lambda_op_arrayf_new(Value *n, Value *init) {
    int64_t len = as_int(n);
    double x = as_float(init);
    lambda_release(n);
    lambda_release(init);
    return lambda_arrayf_new(len, x);
}

Value *lambda_op_arrayf_get(Value *a, Value *idx) {
    int64_t i = as_int(idx);
    double x = lambda_arrayf_get(a, i);
    lambda_release(idx);
    lambda_release(a);
    return lambda_box_float(x);
}

Value *lambda_op_arrayf_set(Value *a, Value *idx, Value *value) {
    int64_t i = as_int(idx);
    double x = as_float(value);
    lambda_arrayf_set(a, i, x);
    lambda_release(idx);
    lambda_release(value);
    return a;
}

Value *lambda_op_arrayf_length(Value *a) {
    int64_t n = lambda_arrayf_length(a);
    lambda_release(a);
    return lambda_box_int(n);
}

Value *lambda_op_arrayf_clone(Value *a) {
    Value *b = lambda_arrayf_clone(a);
    lambda_release(a);
    return b;
}

Value *lambda_op_arrayi_new(Value *n, Value *init) {
    int64_t len = as_int(n);
    int64_t x = as_int(init);
    lambda_release(n);
    lambda_release(init);
    return lambda_arrayi_new(len, x);
}

Value *lambda_op_arrayi_get(Value *a, Value *idx) {
    int64_t i = as_int(idx);
    int64_t x = lambda_arrayi_get(a, i);
    lambda_release(idx);
    lambda_release(a);
    return lambda_box_int(x);
}

Value *lambda_op_arrayi_set(Value *a, Value *idx, Value *value) {
    int64_t i = as_int(idx);
    int64_t x = as_int(value);
    lambda_arrayi_set(a, i, x);
    lambda_release(idx);
    lambda_release(value);
    return a;
}

Value *lambda_op_arrayi_length(Value *a) {
    int64_t n = lambda_arrayi_length(a);
    lambda_release(a);
    return lambda_box_int(n);
}

Value *lambda_op_arrayi_clone(Value *a) {
    Value *b = lambda_arrayi_clone(a);
    lambda_release(a);
    return b;
}

Value *lambda_op_arrayb_new(Value *n, Value *init) {
    int64_t len = as_int(n);
    int64_t x = as_int(init);
    lambda_release(n);
    lambda_release(init);
    return lambda_arrayb_new(len, x);
}

Value *lambda_op_arrayb_get(Value *a, Value *idx) {
    int64_t i = as_int(idx);
    int64_t x = lambda_arrayb_get(a, i);
    lambda_release(idx);
    lambda_release(a);
    return lambda_box_int(x);
}

Value *lambda_op_arrayb_set(Value *a, Value *idx, Value *value) {
    int64_t i = as_int(idx);
    int64_t x = as_int(value);
    lambda_arrayb_set(a, i, x);
    lambda_release(idx);
    lambda_release(value);
    return a;
}

Value *lambda_op_arrayb_length(Value *a) {
    int64_t n = lambda_arrayb_length(a);
    lambda_release(a);
    return lambda_box_int(n);
}

Value *lambda_op_arrayb_clone(Value *a) {
    Value *b = lambda_arrayb_clone(a);
    lambda_release(a);
    return b;
}

/* World values are represented as ArrayI in boxed mode. */
Value *lambda_op_world_new(Value *n) {
    int64_t count = lambda_get_int(n);
    lambda_release(n);
    return lambda_arrayi_new(count, 0);
}
Value *lambda_op_world_get(Value *w, Value *idx) {
    int64_t i = lambda_get_int(idx);
    int64_t r = lambda_arrayi_get(w, i);
    lambda_release(w);
    lambda_release(idx);
    return lambda_box_int(r);
}
Value *lambda_op_world_set(Value *w, Value *idx, Value *v) {
    int64_t i = lambda_get_int(idx);
    int64_t x = lambda_get_int(v);
    lambda_arrayi_set(w, i, x);
    lambda_release(idx);
    lambda_release(v);
    return w;
}
Value *lambda_op_world_length(Value *w) {
    int64_t n = lambda_arrayi_length(w);
    lambda_release(w);
    return lambda_box_int(n);
}
Value *lambda_op_world_clone(Value *w) {
    Value *c = lambda_arrayi_clone(w);
    lambda_release(w);
    return c;
}

/* Boxed entry points for generic Array<T>. */
Value *lambda_op_arrayg_new(Value *n, Value *init) {
    int64_t count = lambda_get_int(n);
    Value *r = lambda_arrayg_new(count, init);
    lambda_release(n);
    lambda_release(init);
    return r;
}
Value *lambda_op_arrayg_get(Value *a, Value *idx) {
    int64_t i = lambda_get_int(idx);
    Value *r = lambda_arrayg_get(a, i);
    lambda_release(a);
    lambda_release(idx);
    return r;
}
Value *lambda_op_arrayg_set(Value *a, Value *idx, Value *v) {
    int64_t i = lambda_get_int(idx);
    lambda_release(idx);
    return lambda_arrayg_set(a, i, v);
}
Value *lambda_op_arrayg_length(Value *a) {
    int64_t n = lambda_arrayg_length(a);
    lambda_release(a);
    return lambda_box_int(n);
}
Value *lambda_op_arrayg_clone(Value *a) {
    Value *c = lambda_arrayg_clone(a);
    lambda_release(a);
    return c;
}
Value *lambda_op_arrayf_sum(Value *a) {
    double s = lambda_arrayf_sum(a);
    lambda_release(a);
    return lambda_box_float(s);
}
Value *lambda_op_arrayi_sum(Value *a) {
    int64_t s = lambda_arrayi_sum(a);
    lambda_release(a);
    return lambda_box_int(s);
}
Value *lambda_op_arrayf_get_unchecked(Value *a, Value *idx) {
    int64_t i = lambda_get_int(idx);
    double x = lambda_arrayf_get(a, i);
    lambda_release(a);
    lambda_release(idx);
    return lambda_box_float(x);
}
Value *lambda_op_arrayf_pmap_into(Value *f, Value *dst, Value *n) {
    int64_t count = lambda_get_int(n);
    lambda_release(n);
    return lambda_arrayf_pmap_into(f, dst, count);
}

/* ------------------------------------------------------------------ */
/* list reductions, ranges, map, immortalize                           */
/* ------------------------------------------------------------------ */
int64_t lambda_sum_i64(Value *list) {
    int64_t acc = 0;
    Value *cur = list;
    while (cur && cur->tag == TAG_CONS) {
        Value *h = (Value *)(intptr_t)cur->i;
        acc = (int64_t)((uint64_t)acc + (uint64_t)as_int(h));
        cur = (Value *)cur->p;
    }
    if (!cur || cur->tag != TAG_NIL) fail_type("List", cur);
    lambda_release(list);
    return acc;
}

double lambda_sum_f64(Value *list) {
    double acc = 0.0;
    Value *cur = list;
    while (cur && cur->tag == TAG_CONS) {
        Value *h = (Value *)(intptr_t)cur->i;
        acc += as_float(h);
        cur = (Value *)cur->p;
    }
    if (!cur || cur->tag != TAG_NIL) fail_type("List", cur);
    lambda_release(list);
    return acc;
}

int64_t lambda_product_i64(Value *list) {
    int64_t acc = 1;
    Value *cur = list;
    while (cur && cur->tag == TAG_CONS) {
        Value *h = (Value *)(intptr_t)cur->i;
        acc = (int64_t)((uint64_t)acc * (uint64_t)as_int(h));
        cur = (Value *)cur->p;
    }
    if (!cur || cur->tag != TAG_NIL) fail_type("List", cur);
    lambda_release(list);
    return acc;
}

double lambda_product_f64(Value *list) {
    double acc = 1.0;
    Value *cur = list;
    while (cur && cur->tag == TAG_CONS) {
        Value *h = (Value *)(intptr_t)cur->i;
        acc *= as_float(h);
        cur = (Value *)cur->p;
    }
    if (!cur || cur->tag != TAG_NIL) fail_type("List", cur);
    lambda_release(list);
    return acc;
}

Value *lambda_op_sum(Value *list) {
    if (!list) fail("sum of null");
    if (list->tag == TAG_NIL) {
        lambda_release(list);
        return lambda_box_int(0);
    }
    if (list->tag != TAG_CONS) {
        lambda_release(list);
        fail_type("List", list);
        return NULL;
    }
    Value *h = (Value *)(intptr_t)list->i;
    if (h && h->tag == TAG_FLOAT) return lambda_box_float(lambda_sum_f64(list));
    return lambda_box_int(lambda_sum_i64(list));
}

Value *lambda_op_product(Value *list) {
    if (!list) fail("product of null");
    if (list->tag == TAG_NIL) {
        lambda_release(list);
        return lambda_box_int(1);
    }
    if (list->tag != TAG_CONS) {
        lambda_release(list);
        fail_type("List", list);
        return NULL;
    }
    Value *h = (Value *)(intptr_t)list->i;
    if (h && h->tag == TAG_FLOAT) return lambda_box_float(lambda_product_f64(list));
    return lambda_box_int(lambda_product_i64(list));
}

Value *lambda_range(int64_t lo, int64_t hi) {
    if (hi <= lo) return lambda_nil();
    Value *head = NULL;
    Value *last = NULL;
    for (int64_t i = lo; i < hi; i++) {
        Value *cell = lambda_cons(lambda_box_int(i), lambda_nil());
        if (head == NULL) {
            head = cell;
        } else {
            last->p = cell;
        }
        last = cell;
    }
    return head;
}

Value *lambda_op_range(Value *lo, Value *hi) {
    int64_t a = as_int(lo), b = as_int(hi);
    lambda_release(lo); lambda_release(hi);
    return lambda_range(a, b);
}

static void immortalize_graph(Value *v) {
    while (v) {
        if (v->rc > 0) {
            STAT_ADD(live_values, -1);
            STAT_ADD(immortal_values, 1);
        }
        v->rc = -1;
        if (v->tag != TAG_CONS) return;
        immortalize_graph((Value *)(intptr_t)v->i);
        v = (Value *)v->p;
    }
}

Value *lambda_op_immortalize(Value *v) {
    immortalize_graph(v);
    return v;
}

Value *lambda_op_map(Value *f, Value *list) {
    Value *head = NULL;
    Value *last = NULL;
    Value *cur = list;
    while (cur && cur->tag == TAG_CONS) {
        Value *elem = (Value *)(intptr_t)cur->i;
        Value *r = apply_borrowed(f, elem);
        Value *cell = lambda_cons(r, lambda_nil());
        if (head == NULL) {
            head = cell;
        } else {
            last->p = cell;
        }
        last = cell;
        cur = (Value *)cur->p;
    }
    lambda_release(list);
    lambda_release(f);
    return head ? head : lambda_nil();
}
