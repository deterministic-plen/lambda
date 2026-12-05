#include "runtime.h"

int64_t value_allocs = 0;
int64_t value_frees = 0;
int64_t env_allocs = 0;
int64_t env_frees = 0;
int64_t live_values = 0;
/* Values made immortal by `immortalize`.  They are excluded from live_values
   (they are intentionally never freed), which used to make a leak of an
   immortalised allocation invisible to the harness; the separate counter
   keeps that leak visible without turning intentional immortalisation into a
   test failure. */
int64_t immortal_values = 0;

static Value NIL_VALUE = { TAG_NIL, -1, 0, NULL };

/* ------------------------------------------------------------------ */
/* allocation                                                          */
/* ------------------------------------------------------------------ */
void *xmalloc(size_t n) {
    void *p = malloc(n ? n : 1);
    if (!p) {
        fflush(stdout);
        fprintf(stderr, "lambda: out of memory\n");
        exit(1);
    }
    return p;
}

/* Bounded array-data pool.  Bigint fast doubling creates hundreds of
   thousands of small limb arrays; recycling their data blocks avoids most
   malloc/free traffic while keeping the RC Value headers normal. */
#define POOL_CLASSES 32
#define POOL_PER_CLASS 16
#define POOL_MAX_BYTES (1u << 20)
static void *pool_data[POOL_CLASSES][POOL_PER_CLASS];
static int pool_count[POOL_CLASSES];
static int pool_ready = 0;
#ifdef _WIN32
static CRITICAL_SECTION pool_lock;
#else
static pthread_mutex_t pool_lock;
#endif

void pool_init(void) {
    if (pool_ready) return;
#ifdef _WIN32
    InitializeCriticalSection(&pool_lock);
#else
    pthread_mutex_init(&pool_lock, NULL);
#endif
    pool_ready = 1;
}

static void pool_enter(void) {
#ifdef LAMBDA_ATOMIC_RC
#ifdef _WIN32
    EnterCriticalSection(&pool_lock);
#else
    pthread_mutex_lock(&pool_lock);
#endif
#endif
}

static void pool_leave(void) {
#ifdef LAMBDA_ATOMIC_RC
#ifdef _WIN32
    LeaveCriticalSection(&pool_lock);
#else
    pthread_mutex_unlock(&pool_lock);
#endif
#endif
}

static int pool_class(size_t n) {
    int c = 0;
    size_t s = 1;
    while (s < n && c < POOL_CLASSES - 1) { s <<= 1; ++c; }
    return c;
}

void *pool_take(size_t n, size_t *capacity) {
    int c = pool_class(n);
    if (n > POOL_MAX_BYTES) {
        *capacity = n;
        return xmalloc(n);
    }
    pool_enter();
    void *p = NULL;
    if (pool_count[c] > 0) {
        p = pool_data[c][--pool_count[c]];
    }
    pool_leave();
    *capacity = (size_t)1 << c;
    if (p) return p;
    return xmalloc(*capacity);
}

void pool_put(void *p, size_t n) {
    if (!p) return;
    if (n > POOL_MAX_BYTES) { free(p); return; }
    int c = pool_class(n);
    pool_enter();
    if (pool_count[c] < POOL_PER_CLASS) {
        pool_data[c][pool_count[c]++] = p;
        p = NULL;
    }
    pool_leave();
    if (p) free(p);
}

Value *value_alloc(int32_t tag) {
    Value *v;
    if (tag == TAG_STRING) {
        StringValue *sv = (StringValue *)xmalloc(sizeof(StringValue));
        sv->index = NULL;
        v = &sv->base;
    } else {
        v = (Value *)xmalloc(sizeof(Value));
    }
    v->tag = tag;
    v->rc = 1;
    v->i = 0;
    v->p = NULL;
    STAT_ADD(value_allocs, 1);
    STAT_ADD(live_values, 1);
    return v;
}

static Value *value_alloc_immortal(int32_t tag) {
    Value *v = (Value *)xmalloc(sizeof(Value));
    v->tag = tag;
    v->rc = -1;
    v->i = 0;
    v->p = NULL;
    return v;
}

int32_t value_rc_load(Value *v) {
#ifdef LAMBDA_ATOMIC_RC
    return __atomic_load_n(&v->rc, __ATOMIC_RELAXED);
#else
    return v->rc;
#endif
}

void *lambda_alloc_env(int64_t size) {
    void *p = xmalloc((size_t)size);
    STAT_ADD(env_allocs, 1);
    return p;
}

void lambda_free_env(void *p) {
    if (p) {
        STAT_ADD(env_frees, 1);
        free(p);
    }
}

void lambda_retain(Value *v) {
    if (!v) return;
#ifdef LAMBDA_ATOMIC_RC
    int32_t rc = __atomic_load_n(&v->rc, __ATOMIC_RELAXED);
    if (rc > 0) __atomic_add_fetch(&v->rc, 1, __ATOMIC_RELAXED);
#else
    if (v->rc > 0) v->rc++;
#endif
}

/* Return 1 when this call dropped the last reference. */
static int rc_release_once(Value *v) {
#ifdef LAMBDA_ATOMIC_RC
    int32_t old = __atomic_load_n(&v->rc, __ATOMIC_RELAXED);
    while (old > 0) {
        if (__atomic_compare_exchange_n(&v->rc, &old, old - 1, 0,
                                        __ATOMIC_ACQ_REL, __ATOMIC_RELAXED)) {
            return old == 1;
        }
    }
    return 0;
#else
    if (v->rc < 0) return 0;
    return --v->rc == 0;
#endif
}

typedef struct ReleaseWork {
    Value **items;
    size_t count;
    size_t cap;
    int busy;
} ReleaseWork;

#ifdef LAMBDA_ATOMIC_RC
#ifdef _WIN32
static ReleaseWork *release_work_slot(void) {
    static volatile LONG key = -1;
    if (key == -1) {
        DWORD fresh = TlsAlloc();
        if (fresh == TLS_OUT_OF_INDEXES) fail("out of memory: TLS slot");
        if (InterlockedCompareExchange(&key, (LONG)fresh, -1) != -1) {
            TlsFree(fresh); /* another thread installed first */
        }
    }
    ReleaseWork *w = (ReleaseWork *)TlsGetValue((DWORD)key);
    if (!w) {
        w = (ReleaseWork *)calloc(1, sizeof(ReleaseWork));
        if (!w) fail("out of memory: release worklist");
        TlsSetValue((DWORD)key, w);
    }
    return w;
}
#else
static pthread_key_t release_work_key;
static pthread_once_t release_work_once = PTHREAD_ONCE_INIT;
static void release_work_destroy(void *raw) {
    ReleaseWork *w = (ReleaseWork *)raw;
    if (!w) return;
    free(w->items);
    free(w);
}
static void release_work_make(void) {
    if (pthread_key_create(&release_work_key, release_work_destroy) != 0)
        fail("out of memory: release worklist key");
}
static ReleaseWork *release_work_slot(void) {
    pthread_once(&release_work_once, release_work_make);
    ReleaseWork *w = (ReleaseWork *)pthread_getspecific(release_work_key);
    if (!w) {
        w = (ReleaseWork *)calloc(1, sizeof(ReleaseWork));
        if (!w) fail("out of memory: release worklist");
        pthread_setspecific(release_work_key, w);
    }
    return w;
}
#endif
#else
static ReleaseWork g_release_work;
static ReleaseWork *release_work_slot(void) {
    return &g_release_work;
}
#endif

static void release_push(Value *v) {
    ReleaseWork *w = release_work_slot();
    if (w->count == w->cap) {
        size_t cap = w->cap ? w->cap * 2 : 32;
        Value **items = (Value **)realloc(w->items, cap * sizeof(Value *));
        if (!items) fail("out of memory growing the release worklist");
        w->items = items;
        w->cap = cap;
    }
    w->items[w->count++] = v;
}

/* Tear down one value whose reference count is already zero. */
static void release_teardown(Value *v) {
    switch (v->tag) {
    case TAG_CONS: {
        Value *head = (Value *)(intptr_t)v->i;
        Value *tail = (Value *)v->p;
        free(v);
        STAT_ADD(value_frees, 1);
        STAT_ADD(live_values, -1);
        lambda_release(tail);
        lambda_release(head);
        return;
    }
    case TAG_CLOSURE:
        if (v->i) {
            EnvHeader *env = (EnvHeader *)(intptr_t)v->i;
            if (env->dtor) env->dtor(env);
        }
        break;
    case TAG_STRING: {
        StringValue *sv = (StringValue *)v;
        free(sv->index);
        sv->index = NULL;
        free(v->p);
        break;
    }
    case TAG_ARRAYF:
    case TAG_ARRAYI:
        pool_put(v->p, v->i > 0 ? sizeof(double) * (size_t)v->i : 1);
        v->p = NULL;
        break;
    case TAG_ARRAYB:
        pool_put(v->p, v->i > 0 ? (size_t)v->i : 1);
        v->p = NULL;
        break;
    case TAG_ARRAYG:
        if (v->p) {
            Value **slots = (Value **)v->p;
            int64_t n = v->i;
            for (int64_t i = 0; i < n; i++) lambda_release(slots[i]);
            pool_put(v->p, n > 0 ? sizeof(Value *) * (size_t)n : 1);
            v->p = NULL;
        }
        break;
    default:
        break;
    }
    free(v);
    STAT_ADD(value_frees, 1);
    STAT_ADD(live_values, -1);
}

static void release_drain(void) {
    ReleaseWork *w = release_work_slot();
    if (w->busy) return;
    w->busy = 1;
    while (w->count) {
        Value *v = w->items[--w->count];
        release_teardown(v);
    }
    w->busy = 0;
}

void lambda_release_zero(Value *v) {
    if (!v) return;
    release_push(v);
    release_drain();
}

void lambda_release(Value *v) {
    if (!v) return;
    if (!rc_release_once(v)) return;
    lambda_release_zero(v);
}

/* ------------------------------------------------------------------ */
/* constructors                                                        */
/* ------------------------------------------------------------------ */
Value *lambda_box_int(int64_t x) {
    Value *v = value_alloc(TAG_INT);
    v->i = x;
    return v;
}

#define LAMBDA_INT_CACHE_MAX ((int64_t)1 << 20)
static Value **g_int_cache = NULL;
static int64_t g_int_cache_n = 0;

void int_cache_ensure(int64_t n) {
    if (n <= g_int_cache_n) return;
    if (n > LAMBDA_INT_CACHE_MAX) return;
    int64_t old = g_int_cache_n;
    Value **p = (Value **)realloc(g_int_cache, (size_t)n * sizeof(Value *));
    if (!p) return;
    g_int_cache = p;
    for (int64_t i = old; i < n; i++) {
        Value *v = value_alloc_immortal(TAG_INT);
        v->i = i;
        g_int_cache[i] = v;
    }
    g_int_cache_n = n;
}

Value *int_immortal(int64_t x) {
    if (x >= 0 && x < g_int_cache_n) return g_int_cache[x];
    return lambda_box_int(x);
}

Value *lambda_box_bool(int64_t x) {
    Value *v = value_alloc(TAG_BOOL);
    v->i = x ? 1 : 0;
    return v;
}

Value *lambda_box_float(double x) {
    Value *v = value_alloc(TAG_FLOAT);
    memcpy(&v->i, &x, sizeof(double));
    return v;
}

double lambda_get_float(Value *v) {
    if (!v || v->tag != TAG_FLOAT) fail_type("Float", v);
    double x;
    memcpy(&x, &v->i, sizeof(double));
    return x;
}

Value *lambda_nil(void) { return &NIL_VALUE; }

Value *lambda_make_closure(void *code, void *env) {
    Value *v = value_alloc(TAG_CLOSURE);
    v->i = (int64_t)(intptr_t)env;
    v->p = code;
    return v;
}

static Value *make_immortal_closure(void *code, void *env) {
    Value *v = value_alloc_immortal(TAG_CLOSURE);
    v->i = (int64_t)(intptr_t)env;
    v->p = code;
    return v;
}

Value *lambda_cons(Value *head, Value *tail) {
    Value *v = value_alloc(TAG_CONS);
    v->i = (int64_t)(intptr_t)head;
    v->p = tail;
    return v;
}

Value *lambda_string_new_len(const char *bytes, int64_t len) {
    Value *v = value_alloc(TAG_STRING);
    char *buf = (char *)xmalloc((size_t)len + 1);
    if (len) memcpy(buf, bytes, (size_t)len);
    buf[len] = 0;
    v->i = len;
    v->p = buf;
    return v;
}

Value *lambda_string_new(const char *bytes) {
    return lambda_string_new_len(bytes, (int64_t)strlen(bytes));
}

/* ------------------------------------------------------------------ */
/* inspection / errors                                                 */
/* ------------------------------------------------------------------ */
const char *tag_name(int32_t tag) {
    switch (tag) {
    case TAG_INT: return "Int";
    case TAG_BOOL: return "Bool";
    case TAG_CLOSURE: return "Function";
    case TAG_STRING: return "String";
    case TAG_CONS: return "List";
    case TAG_NIL: return "List";
    case TAG_FLOAT: return "Float";
    case TAG_ARRAYF: return "ArrayF";
    case TAG_ARRAYI: return "ArrayI";
    case TAG_ARRAYB: return "ArrayB";
    case TAG_ARRAYG: return "Array";
    default: return "?";
    }
}

void fail(const char *msg) {
    fflush(stdout);
    fprintf(stderr, "lambda: runtime error: %s\n", msg);
    exit(1);
}

void fail_type(const char *expected, Value *got) {
    char buf[160];
    snprintf(buf, sizeof(buf), "expected %s, got %s", expected,
             got ? tag_name(got->tag) : "null");
    fail(buf);
}

void lambda_check_function(Value *v) {
    if (!v || v->tag != TAG_CLOSURE) fail_type("Function", v);
}

void lambda_bad_enum(void) {
    fail("invalid enum tag");
}

int64_t lambda_get_int(Value *v) {
    if (!v || v->tag != TAG_INT) fail_type("Int", v);
    return v->i;
}

Value *lambda_op_and(Value *a, Value *b) {
    if (lambda_truthy(a)) { lambda_release(a); return b; }
    lambda_release(b); return a;
}

Value *lambda_op_or(Value *a, Value *b) {
    if (lambda_truthy(a)) { lambda_release(b); return a; }
    lambda_release(a); return b;
}

int64_t lambda_get_bool(Value *v) {
    if (!v || v->tag != TAG_BOOL) fail_type("Bool", v);
    return v->i ? 1 : 0;
}

int64_t lambda_truthy(Value *v) {
    if (!v) return 0;
    switch (v->tag) {
    case TAG_BOOL:
    case TAG_INT: return v->i != 0;
    case TAG_FLOAT: {
        double x;
        memcpy(&x, &v->i, sizeof(double));
        return x != 0.0;
    }
    case TAG_NIL: return 0;
    default: return 1;
    }
}

int64_t lambda_div_i64(int64_t a, int64_t b) {
    if (b == 0) fail("division by zero");
    if (b == -1 && a == INT64_MIN) return INT64_MIN;
    return a / b;
}

int64_t lambda_ftoi(double x) {
    if (isnan(x)) return 0;
    if (x >= 9223372036854775807.0) return INT64_MAX;
    if (x <= -9223372036854775808.0) return INT64_MIN;
    return (int64_t)x;
}

int64_t lambda_mod_i64(int64_t a, int64_t b) {
    if (b == 0) fail("division by zero");
    if (b == -1) return 0;
    return a % b;
}

/* ------------------------------------------------------------------ */
/* structural equality                                                 */
/* ------------------------------------------------------------------ */
static int value_equal(Value *a, Value *b) {
    while (1) {
        if (!a || !b) return 0;
        if (a == b) {
            if (a->tag == TAG_FLOAT) {
                double x;
                memcpy(&x, &a->i, sizeof(double));
                return x == x;
            }
            return 1;
        }
        if (a->tag != b->tag) return 0;
        switch (a->tag) {
        case TAG_INT:
        case TAG_BOOL: return a->i == b->i;
        case TAG_FLOAT: {
            double x, y;
            memcpy(&x, &a->i, sizeof(double));
            memcpy(&y, &b->i, sizeof(double));
            return x == y;
        }
        case TAG_STRING:
            return a->i == b->i &&
                   memcmp(a->p, b->p, (size_t)a->i) == 0;
        case TAG_NIL: return 1;
        case TAG_CLOSURE: return a->p == b->p && a->i == b->i;
        case TAG_ARRAYF:
        case TAG_ARRAYI:
        case TAG_ARRAYB:
        case TAG_ARRAYG:
            return a == b;
        case TAG_CONS:
            if (!value_equal((Value *)(intptr_t)a->i,
                             (Value *)(intptr_t)b->i)) return 0;
            a = (Value *)a->p;
            b = (Value *)b->p;
            continue;
        default: return 0;
        }
    }
}

/* ------------------------------------------------------------------ */
/* boxed operations (ownership: arguments are consumed)                */
/* ------------------------------------------------------------------ */
int64_t as_int(Value *v) {
    if (!v || v->tag != TAG_INT) fail_type("Int", v);
    return v->i;
}

double as_float(Value *v) {
    if (!v || v->tag != TAG_FLOAT) fail_type("Float", v);
    double x;
    memcpy(&x, &v->i, sizeof(double));
    return x;
}

int both(Value *a, Value *b, int32_t tag) {
    return a && b && a->tag == tag && b->tag == tag;
}

Value *lambda_op_add(Value *a, Value *b) {
    if (both(a, b, TAG_INT)) {
        int64_t x = a->i, y = b->i;
        lambda_release(a); lambda_release(b);
        return lambda_box_int((int64_t)((uint64_t)x + (uint64_t)y));
    }
    if (both(a, b, TAG_FLOAT)) {
        double x = as_float(a), y = as_float(b);
        lambda_release(a); lambda_release(b);
        return lambda_box_float(x + y);
    }
    fail("+ expects two Ints or two Floats");
    return NULL;
}

Value *lambda_op_sub(Value *a, Value *b) {
    if (both(a, b, TAG_INT)) {
        int64_t x = a->i, y = b->i;
        lambda_release(a); lambda_release(b);
        return lambda_box_int((int64_t)((uint64_t)x - (uint64_t)y));
    }
    if (both(a, b, TAG_FLOAT)) {
        double x = as_float(a), y = as_float(b);
        lambda_release(a); lambda_release(b);
        return lambda_box_float(x - y);
    }
    fail("- expects two Ints or two Floats");
    return NULL;
}

Value *lambda_op_mul(Value *a, Value *b) {
    if (both(a, b, TAG_INT)) {
        int64_t x = a->i, y = b->i;
        lambda_release(a); lambda_release(b);
        return lambda_box_int((int64_t)((uint64_t)x * (uint64_t)y));
    }
    if (both(a, b, TAG_FLOAT)) {
        double x = as_float(a), y = as_float(b);
        lambda_release(a); lambda_release(b);
        return lambda_box_float(x * y);
    }
    fail("* expects two Ints or two Floats");
    return NULL;
}

Value *lambda_op_div(Value *a, Value *b) {
    if (both(a, b, TAG_INT)) {
        int64_t x = a->i, y = b->i;
        lambda_release(a); lambda_release(b);
        return lambda_box_int(lambda_div_i64(x, y));
    }
    if (both(a, b, TAG_FLOAT)) {
        double x = as_float(a), y = as_float(b);
        lambda_release(a); lambda_release(b);
        return lambda_box_float(x / y);
    }
    fail("/ expects two Ints or two Floats");
    return NULL;
}

Value *lambda_op_mod(Value *a, Value *b) {
    if (both(a, b, TAG_INT)) {
        int64_t x = a->i, y = b->i;
        lambda_release(a); lambda_release(b);
        return lambda_box_int(lambda_mod_i64(x, y));
    }
    if (both(a, b, TAG_FLOAT)) {
        double x = as_float(a), y = as_float(b);
        lambda_release(a); lambda_release(b);
        return lambda_box_float(fmod(x, y));
    }
    fail("% expects two Ints or two Floats");
    return NULL;
}

Value *lambda_op_eq(Value *a, Value *b) {
    int r = value_equal(a, b);
    lambda_release(a); lambda_release(b);
    return lambda_box_bool(r);
}

#define CMP_OP(NAME, OP)                                                   \
    Value *lambda_op_##NAME(Value *a, Value *b) {                          \
        if (both(a, b, TAG_INT)) {                                         \
            int64_t x = a->i, y = b->i;                                    \
            lambda_release(a); lambda_release(b);                          \
            return lambda_box_bool(x OP y);                                \
        }                                                                  \
        if (both(a, b, TAG_FLOAT)) {                                       \
            double x = as_float(a), y = as_float(b);                       \
            lambda_release(a); lambda_release(b);                          \
            return lambda_box_bool(x OP y);                                \
        }                                                                  \
        fail("comparison expects two Ints or two Floats");                 \
        return NULL;                                                       \
    }

CMP_OP(lt, <)
CMP_OP(le, <=)
CMP_OP(gt, >)
CMP_OP(ge, >=)

Value *lambda_op_cons(Value *a, Value *b) { return lambda_cons(a, b); }

Value *lambda_op_head(Value *lst) {
    if (!lst || lst->tag != TAG_CONS) {
        lambda_release(lst);
        fail("head of empty list");
    }
    Value *head = (Value *)(intptr_t)lst->i;
    lambda_retain(head);
    lambda_release(lst);
    return head;
}

Value *lambda_op_tail(Value *lst) {
    if (!lst || lst->tag != TAG_CONS) {
        lambda_release(lst);
        fail("tail of empty list");
    }
    Value *tail = (Value *)lst->p;
    lambda_retain(tail);
    lambda_release(lst);
    return tail;
}

Value *lambda_op_empty(Value *lst) {
    if (!lst) fail("empty? of null");
    int r = (lst->tag == TAG_NIL);
    lambda_release(lst);
    return lambda_box_bool(r);
}

Value *lambda_op_not(Value *v) {
    if (!v || v->tag != TAG_BOOL) fail_type("Bool", v);
    int64_t x = v->i;
    lambda_release(v);
    return lambda_box_bool(!x);
}

/* ------------------------------------------------------------------ */
/* float conversions and mathematics                                   */
/* ------------------------------------------------------------------ */
Value *lambda_op_int_to_float(Value *v) {
    int64_t x = as_int(v);
    lambda_release(v);
    return lambda_box_float((double)x);
}

Value *lambda_op_float_to_int(Value *v) {
    double x = as_float(v);
    lambda_release(v);
    int64_t r;
    if (isnan(x)) r = 0;
    else if (x >= 9223372036854775807.0) r = INT64_MAX;
    else if (x <= -9223372036854775808.0) r = INT64_MIN;
    else r = (int64_t)x;
    return lambda_box_int(r);
}

Value *lambda_op_abs(Value *v) {
    if (!v) fail_type("number", v);
    if (v->tag == TAG_INT) {
        int64_t x = v->i;
        lambda_release(v);
        if (x == INT64_MIN) return lambda_box_int(INT64_MIN);
        return lambda_box_int(x < 0 ? -x : x);
    }
    if (v->tag == TAG_FLOAT) {
        double x = as_float(v);
        lambda_release(v);
        return lambda_box_float(fabs(x));
    }
    fail_type("number", v);
    return NULL;
}

static Value *float_unary(Value *v, double (*fn)(double)) {
    double x = as_float(v);
    lambda_release(v);
    return lambda_box_float(fn(x));
}

Value *lambda_op_sqrt(Value *v) { return float_unary(v, sqrt); }
Value *lambda_op_sin(Value *v) { return float_unary(v, sin); }
Value *lambda_op_cos(Value *v) { return float_unary(v, cos); }
Value *lambda_op_tan(Value *v) { return float_unary(v, tan); }
Value *lambda_op_asin(Value *v) { return float_unary(v, asin); }
Value *lambda_op_acos(Value *v) { return float_unary(v, acos); }
Value *lambda_op_atan(Value *v) { return float_unary(v, atan); }
Value *lambda_op_exp(Value *v) { return float_unary(v, exp); }
Value *lambda_op_ln(Value *v) { return float_unary(v, log); }
Value *lambda_op_log10(Value *v) { return float_unary(v, log10); }
Value *lambda_op_log2(Value *v) { return float_unary(v, log2); }
Value *lambda_op_floor(Value *v) { return float_unary(v, floor); }
Value *lambda_op_ceil(Value *v) { return float_unary(v, ceil); }
Value *lambda_op_round(Value *v) { return float_unary(v, round); }
Value *lambda_op_trunc(Value *v) { return float_unary(v, trunc); }

Value *lambda_op_pow(Value *a, Value *b) {
    double x = as_float(a), y = as_float(b);
    lambda_release(a); lambda_release(b);
    return lambda_box_float(pow(x, y));
}

Value *lambda_op_atan2(Value *a, Value *b) {
    double x = as_float(a), y = as_float(b);
    lambda_release(a); lambda_release(b);
    return lambda_box_float(atan2(x, y));
}

/* ------------------------------------------------------------------ */
/* bit-level integer operations                                        */
/* ------------------------------------------------------------------ */
Value *lambda_op_bit_and(Value *a, Value *b) {
    int64_t x = as_int(a), y = as_int(b);
    lambda_release(a); lambda_release(b);
    return lambda_box_int(x & y);
}

Value *lambda_op_bit_or(Value *a, Value *b) {
    int64_t x = as_int(a), y = as_int(b);
    lambda_release(a); lambda_release(b);
    return lambda_box_int(x | y);
}

Value *lambda_op_bit_xor(Value *a, Value *b) {
    int64_t x = as_int(a), y = as_int(b);
    lambda_release(a); lambda_release(b);
    return lambda_box_int(x ^ y);
}

Value *lambda_op_bit_not(Value *v) {
    int64_t x = as_int(v);
    lambda_release(v);
    return lambda_box_int(~x);
}

Value *lambda_op_shl(Value *a, Value *b) {
    int64_t x = as_int(a), y = as_int(b);
    lambda_release(a); lambda_release(b);
    return lambda_box_int((int64_t)((uint64_t)x << (y & 63)));
}

Value *lambda_op_shr(Value *a, Value *b) {
    int64_t x = as_int(a), y = as_int(b);
    lambda_release(a); lambda_release(b);
    return lambda_box_int((int64_t)((uint64_t)x >> (y & 63)));
}

Value *lambda_op_popcount(Value *v) {
    int64_t x = as_int(v);
    lambda_release(v);
    return lambda_box_int((int64_t)__builtin_popcountll((unsigned long long)x));
}

/* ------------------------------------------------------------------ */
/* Boxed product values (Array<T> element support for sums/records)    */
/* ------------------------------------------------------------------ */
Value *lambda_box_record_bytes(const void *data, int64_t n) {
    if (n < 0) fail("product size must be non-negative");
    Value *v = lambda_arrayb_new(n, 0);
    if (n > 0) {
        memcpy(v->p, data, (size_t)n);
    }
    return v;
}

void *lambda_record_bytes(Value *v) {
    if (!v || v->tag != TAG_ARRAYB) {
        fail_type("product", v);
    }
    return v->p;
}

/* ------------------------------------------------------------------ */
/* curried primitive closures & call-by-value fixed-point combinator   */
/* ------------------------------------------------------------------ */
typedef Value *(*BinFn)(Value *, Value *);

typedef struct BinRoot {
    EnvHeader hdr; /* dtor = NULL */
    BinFn fn;
} BinRoot;

typedef struct BinPartial {
    EnvHeader hdr; /* dtor = partial_dtor */
    BinFn fn;
    Value *a;
} BinPartial;

static void partial_dtor(void *p) {
    BinPartial *part = (BinPartial *)p;
    lambda_release(part->a);
    lambda_free_env(part);
}

static Value *bin_stage2(void *env, Value *b);

static Value *bin_stage1(void *env, Value *a) {
    BinRoot *root = (BinRoot *)env;
    BinPartial *part = (BinPartial *)lambda_alloc_env(sizeof(BinPartial));
    part->hdr.dtor = partial_dtor;
    part->fn = root->fn;
    part->a = a;
    return lambda_make_closure((void *)bin_stage2, part);
}

static Value *bin_stage2(void *env, Value *b) {
    BinPartial *part = (BinPartial *)env;
    Value *a = part->a;
    lambda_retain(a);
    return part->fn(a, b);
}

static Value *unary_stage(void *env, Value *a) {
    UnaryFn fn = (UnaryFn)env;
    return fn(a);
}

typedef Value *(*LogicBinFn)(Value *, Value *);

typedef struct LogicRoot {
    EnvHeader hdr; /* dtor = NULL */
    LogicBinFn fn;
} LogicRoot;

typedef struct LogicHeld {
    EnvHeader hdr; /* dtor = logic_dtor */
    LogicBinFn fn;
    Value *a;
} LogicHeld;

static void logic_dtor(void *p) {
    LogicHeld *held = (LogicHeld *)p;
    lambda_release(held->a);
    lambda_free_env(held);
}

static Value *logic_stage2(void *env, Value *b) {
    LogicHeld *held = (LogicHeld *)env;
    Value *a = held->a;
    lambda_retain(a);
    return held->fn(a, b);
}

static Value *logic_stage1(void *env, Value *a) {
    LogicRoot *root = (LogicRoot *)env;
    LogicHeld *held = (LogicHeld *)lambda_alloc_env(sizeof(LogicHeld));
    held->hdr.dtor = logic_dtor;
    held->fn = root->fn;
    held->a = a;
    return lambda_make_closure((void *)logic_stage2, held);
}

typedef struct FixPartial {
    EnvHeader hdr;
    Value *f;
} FixPartial;

static void fix_partial_dtor(void *p) {
    FixPartial *part = (FixPartial *)p;
    lambda_release(part->f);
    lambda_free_env(part);
}

Value *apply_borrowed(Value *fn, Value *arg) {
    if (!fn || fn->tag != TAG_CLOSURE) fail_type("Function", fn);
    Code code = (Code)fn->p;
    EnvHeader *env = (EnvHeader *)(intptr_t)fn->i;
    lambda_retain(arg);
    return code(env, arg);
}

Value *apply_owned(Value *fn, Value *arg) {
    if (!fn || fn->tag != TAG_CLOSURE) fail_type("Function", fn);
    Code code = (Code)fn->p;
    EnvHeader *env = (EnvHeader *)(intptr_t)fn->i;
    return code(env, arg);
}

static Value *fix_apply(void *env, Value *x);

Value *lambda_fix(Value *f) {
    FixPartial *part = (FixPartial *)lambda_alloc_env(sizeof(FixPartial));
    part->hdr.dtor = fix_partial_dtor;
    part->f = f;
    return lambda_make_closure((void *)fix_apply, part);
}

static Value *fix_apply(void *env, Value *x) {
    FixPartial *part = (FixPartial *)env;
    FixPartial *rp = (FixPartial *)lambda_alloc_env(sizeof(FixPartial));
    rp->hdr.dtor = fix_partial_dtor;
    rp->f = part->f;
    lambda_retain(rp->f);
    Value *rec = lambda_make_closure((void *)fix_apply, rp);
    Value *g = apply_borrowed(part->f, rec);
    Value *res = apply_borrowed(g, x);
    lambda_release(g);
    lambda_release(rec);
    lambda_release(x);
    return res;
}

static Value *fix_stage(void *env, Value *f) {
    (void)env;
    return lambda_fix(f);
}

Value *lambda_prim_add = NULL;
Value *lambda_prim_sub = NULL;
Value *lambda_prim_mul = NULL;
Value *lambda_prim_div = NULL;
Value *lambda_prim_mod = NULL;
Value *lambda_prim_eq = NULL;
Value *lambda_prim_lt = NULL;
Value *lambda_prim_le = NULL;
Value *lambda_prim_gt = NULL;
Value *lambda_prim_ge = NULL;
Value *lambda_prim_cons = NULL;
Value *lambda_prim_head = NULL;
Value *lambda_prim_tail = NULL;
Value *lambda_prim_empty = NULL;
Value *lambda_prim_not = NULL;
Value *lambda_prim_and = NULL;
Value *lambda_prim_or = NULL;
Value *lambda_prim_str_to_int = NULL;
Value *lambda_prim_int_to_str = NULL;
Value *lambda_prim_str_to_list = NULL;
Value *lambda_prim_str_to_arrayb = NULL;
Value *lambda_prim_arrayb_to_str = NULL;
Value *lambda_prim_argv = NULL;
Value *lambda_prim_str_len = NULL;
Value *lambda_prim_str_append = NULL;
Value *lambda_prim_read_file = NULL;
Value *lambda_prim_print = NULL;
Value *lambda_prim_println = NULL;
Value *lambda_prim_fix = NULL;
Value *lambda_prim_int_to_float = NULL;
Value *lambda_prim_float_to_int = NULL;
Value *lambda_prim_str_to_float = NULL;
Value *lambda_prim_float_to_str = NULL;
Value *lambda_prim_sqrt = NULL;
Value *lambda_prim_sin = NULL;
Value *lambda_prim_cos = NULL;
Value *lambda_prim_tan = NULL;
Value *lambda_prim_asin = NULL;
Value *lambda_prim_acos = NULL;
Value *lambda_prim_atan = NULL;
Value *lambda_prim_atan2 = NULL;
Value *lambda_prim_exp = NULL;
Value *lambda_prim_ln = NULL;
Value *lambda_prim_log10 = NULL;
Value *lambda_prim_log2 = NULL;
Value *lambda_prim_floor = NULL;
Value *lambda_prim_ceil = NULL;
Value *lambda_prim_round = NULL;
Value *lambda_prim_trunc = NULL;
Value *lambda_prim_pow = NULL;
Value *lambda_prim_abs = NULL;
Value *lambda_prim_sum = NULL;
Value *lambda_prim_product = NULL;
Value *lambda_prim_bit_and = NULL;
Value *lambda_prim_bit_or = NULL;
Value *lambda_prim_bit_xor = NULL;
Value *lambda_prim_bit_not = NULL;
Value *lambda_prim_shl = NULL;
Value *lambda_prim_shr = NULL;
Value *lambda_prim_popcount = NULL;
Value *lambda_prim_range = NULL;
Value *lambda_prim_map = NULL;
Value *lambda_prim_pmap = NULL;
Value *lambda_prim_immortalize = NULL;
Value *lambda_prim_read_line = NULL;
Value *lambda_prim_read_int = NULL;
Value *lambda_prim_read_float = NULL;

static BinRoot root_add = { { NULL }, lambda_op_add };
static BinRoot root_sub = { { NULL }, lambda_op_sub };
static BinRoot root_mul = { { NULL }, lambda_op_mul };
static BinRoot root_div = { { NULL }, lambda_op_div };
static BinRoot root_mod = { { NULL }, lambda_op_mod };
static BinRoot root_eq = { { NULL }, lambda_op_eq };
static BinRoot root_lt = { { NULL }, lambda_op_lt };
static BinRoot root_le = { { NULL }, lambda_op_le };
static BinRoot root_gt = { { NULL }, lambda_op_gt };
static BinRoot root_ge = { { NULL }, lambda_op_ge };
static BinRoot root_cons = { { NULL }, lambda_op_cons };
static BinRoot root_str_append = { { NULL }, lambda_op_str_append };
static BinRoot root_pow = { { NULL }, lambda_op_pow };
static BinRoot root_atan2 = { { NULL }, lambda_op_atan2 };
static BinRoot root_bit_and = { { NULL }, lambda_op_bit_and };
static LogicRoot root_and = { { NULL }, lambda_op_and };
static LogicRoot root_or = { { NULL }, lambda_op_or };
static BinRoot root_bit_or = { { NULL }, lambda_op_bit_or };
static BinRoot root_bit_xor = { { NULL }, lambda_op_bit_xor };
static BinRoot root_shl = { { NULL }, lambda_op_shl };
static BinRoot root_shr = { { NULL }, lambda_op_shr };
static BinRoot root_range = { { NULL }, lambda_op_range };
static BinRoot root_map = { { NULL }, lambda_op_map };
static BinRoot root_pmap = { { NULL }, lambda_op_pmap };

void lambda_runtime_init(void) {
    pool_init();

    lambda_prim_add = make_immortal_closure((void *)bin_stage1, &root_add);
    lambda_prim_sub = make_immortal_closure((void *)bin_stage1, &root_sub);
    lambda_prim_mul = make_immortal_closure((void *)bin_stage1, &root_mul);
    lambda_prim_div = make_immortal_closure((void *)bin_stage1, &root_div);
    lambda_prim_mod = make_immortal_closure((void *)bin_stage1, &root_mod);
    lambda_prim_eq = make_immortal_closure((void *)bin_stage1, &root_eq);
    lambda_prim_lt = make_immortal_closure((void *)bin_stage1, &root_lt);
    lambda_prim_le = make_immortal_closure((void *)bin_stage1, &root_le);
    lambda_prim_gt = make_immortal_closure((void *)bin_stage1, &root_gt);
    lambda_prim_ge = make_immortal_closure((void *)bin_stage1, &root_ge);
    lambda_prim_cons = make_immortal_closure((void *)bin_stage1, &root_cons);
    lambda_prim_head = make_immortal_closure((void *)unary_stage, (void *)lambda_op_head);
    lambda_prim_tail = make_immortal_closure((void *)unary_stage, (void *)lambda_op_tail);
    lambda_prim_empty = make_immortal_closure((void *)unary_stage, (void *)lambda_op_empty);
    lambda_prim_not = make_immortal_closure((void *)unary_stage, (void *)lambda_op_not);
    lambda_prim_and = make_immortal_closure((void *)logic_stage1, (void *)&root_and);
    lambda_prim_or = make_immortal_closure((void *)logic_stage1, (void *)&root_or);
    lambda_prim_str_to_int = make_immortal_closure((void *)unary_stage, (void *)lambda_op_str_to_int);
    lambda_prim_int_to_str = make_immortal_closure((void *)unary_stage, (void *)lambda_op_int_to_str);
    lambda_prim_str_to_list = make_immortal_closure((void *)unary_stage, (void *)lambda_op_str_to_list);
    lambda_prim_str_len = make_immortal_closure((void *)unary_stage, (void *)lambda_op_str_len);
    lambda_prim_str_append = make_immortal_closure((void *)bin_stage1, &root_str_append);
    lambda_prim_str_to_arrayb = make_immortal_closure((void *)unary_stage, (void *)lambda_op_str_to_arrayb);
    lambda_prim_arrayb_to_str = make_immortal_closure((void *)unary_stage, (void *)lambda_op_arrayb_to_str);
    lambda_prim_argv = make_immortal_closure((void *)unary_stage, (void *)lambda_op_argv);
    lambda_prim_read_file = make_immortal_closure((void *)unary_stage, (void *)lambda_op_read_file);
    lambda_prim_print = make_immortal_closure((void *)unary_stage, (void *)lambda_op_print);
    lambda_prim_println = make_immortal_closure((void *)unary_stage, (void *)lambda_op_println);
    lambda_prim_fix = make_immortal_closure((void *)fix_stage, NULL);
    lambda_prim_int_to_float = make_immortal_closure((void *)unary_stage, (void *)lambda_op_int_to_float);
    lambda_prim_float_to_int = make_immortal_closure((void *)unary_stage, (void *)lambda_op_float_to_int);
    lambda_prim_str_to_float = make_immortal_closure((void *)unary_stage, (void *)lambda_op_str_to_float);
    lambda_prim_float_to_str = make_immortal_closure((void *)unary_stage, (void *)lambda_op_float_to_str);
    lambda_prim_sqrt = make_immortal_closure((void *)unary_stage, (void *)lambda_op_sqrt);
    lambda_prim_sin = make_immortal_closure((void *)unary_stage, (void *)lambda_op_sin);
    lambda_prim_cos = make_immortal_closure((void *)unary_stage, (void *)lambda_op_cos);
    lambda_prim_tan = make_immortal_closure((void *)unary_stage, (void *)lambda_op_tan);
    lambda_prim_asin = make_immortal_closure((void *)unary_stage, (void *)lambda_op_asin);
    lambda_prim_acos = make_immortal_closure((void *)unary_stage, (void *)lambda_op_acos);
    lambda_prim_atan = make_immortal_closure((void *)unary_stage, (void *)lambda_op_atan);
    lambda_prim_atan2 = make_immortal_closure((void *)bin_stage1, &root_atan2);
    lambda_prim_exp = make_immortal_closure((void *)unary_stage, (void *)lambda_op_exp);
    lambda_prim_ln = make_immortal_closure((void *)unary_stage, (void *)lambda_op_ln);
    lambda_prim_log10 = make_immortal_closure((void *)unary_stage, (void *)lambda_op_log10);
    lambda_prim_log2 = make_immortal_closure((void *)unary_stage, (void *)lambda_op_log2);
    lambda_prim_floor = make_immortal_closure((void *)unary_stage, (void *)lambda_op_floor);
    lambda_prim_ceil = make_immortal_closure((void *)unary_stage, (void *)lambda_op_ceil);
    lambda_prim_round = make_immortal_closure((void *)unary_stage, (void *)lambda_op_round);
    lambda_prim_trunc = make_immortal_closure((void *)unary_stage, (void *)lambda_op_trunc);
    lambda_prim_pow = make_immortal_closure((void *)bin_stage1, &root_pow);
    lambda_prim_abs = make_immortal_closure((void *)unary_stage, (void *)lambda_op_abs);
    lambda_prim_sum = make_immortal_closure((void *)unary_stage, (void *)lambda_op_sum);
    lambda_prim_product = make_immortal_closure((void *)unary_stage, (void *)lambda_op_product);
    lambda_prim_bit_and = make_immortal_closure((void *)bin_stage1, &root_bit_and);
    lambda_prim_bit_or = make_immortal_closure((void *)bin_stage1, &root_bit_or);
    lambda_prim_bit_xor = make_immortal_closure((void *)bin_stage1, &root_bit_xor);
    lambda_prim_bit_not = make_immortal_closure((void *)unary_stage, (void *)lambda_op_bit_not);
    lambda_prim_shl = make_immortal_closure((void *)bin_stage1, &root_shl);
    lambda_prim_shr = make_immortal_closure((void *)bin_stage1, &root_shr);
    lambda_prim_popcount = make_immortal_closure((void *)unary_stage, (void *)lambda_op_popcount);
    lambda_prim_range = make_immortal_closure((void *)bin_stage1, &root_range);
    lambda_prim_map = make_immortal_closure((void *)bin_stage1, &root_map);
    lambda_prim_pmap = make_immortal_closure((void *)bin_stage1, &root_pmap);
    lambda_prim_immortalize = make_immortal_closure((void *)unary_stage, (void *)lambda_op_immortalize);
    lambda_prim_read_line = make_immortal_closure((void *)unary_stage, (void *)lambda_op_read_line);
    lambda_prim_read_int = make_immortal_closure((void *)unary_stage, (void *)lambda_op_read_int);
    lambda_prim_read_float = make_immortal_closure((void *)unary_stage, (void *)lambda_op_read_float);
}
