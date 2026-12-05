#ifndef LAMBDA_RUNTIME_H
#define LAMBDA_RUNTIME_H

/* Every modular C source includes this header first, and runtime.py prepends
   this header to the concatenated bundle, so the feature-test macros below are
   always defined before the first system header.  The runtime uses POSIX-only
   declarations (fileno, sigaltstack, pthread_attr_getstack, dlopen, fork, ...)
   that a strict ``-std=c11`` would otherwise hide behind ISO C: defining the
   standard feature-test macros keeps the modular sources compilable both
   standalone and as a single translation unit without GNU extensions. */
#ifndef _WIN32
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#ifndef _DEFAULT_SOURCE
#define _DEFAULT_SOURCE 1
#endif
#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE 1
#endif
#endif

#ifndef _CRT_SECURE_NO_WARNINGS
#define _CRT_SECURE_NO_WARNINGS
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif

#include <errno.h>
#include <stddef.h>
#include <inttypes.h>
#include <limits.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>

#ifdef _WIN32
#include <windows.h>
#include <fcntl.h>
#include <io.h>
#else
#include <pthread.h>
#include <unistd.h>
#endif

typedef struct Value Value;
typedef struct EnvHeader EnvHeader;
typedef Value *(*Code)(void *env, Value *arg);
typedef Value *(*UnaryFn)(Value *);

/* Keep this layout in sync with %Value in the generated IR. */
struct Value {
    int32_t tag;
    int32_t rc;      /* -1 == immortal */
    int64_t i;       /* int/bool payload, env pointer, or cons head */
    void   *p;       /* string bytes, code pointer, or cons tail */
};

/* The generated IR hard-codes %Value = { i32, i32, i64, i8* } and dereferences
   tag/rc/i/p at fixed offsets.  Catch accidental struct edits at compile time
   instead of letting them corrupt every compiled program. */
#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L
_Static_assert(sizeof(Value) == 24, "Value layout must match %Value in the IR");
_Static_assert(offsetof(Value, tag) == 0, "Value.tag offset changed");
_Static_assert(offsetof(Value, rc) == 4, "Value.rc offset changed");
_Static_assert(offsetof(Value, i) == 8, "Value.i offset changed");
_Static_assert(offsetof(Value, p) == 16, "Value.p offset changed");
#endif

/* Lazily-built codepoint index for a UTF-8 String.  The first codepoint
   access is O(n); every later s[i] / str-codepoint-length is O(1).  Keeping
   the cache in an extended String allocation leaves ordinary Value memory
   unchanged and allocates the index only when the program asks for it. */
typedef struct StringIndex {
    int64_t count;
    int64_t offsets[];  /* count + 1 byte offsets; last is byte length */
} StringIndex;

typedef struct StringValue {
    Value base;
    StringIndex *index;
} StringValue;

struct EnvHeader {
    void (*dtor)(void *);
};

enum {
    TAG_INT = 0,
    TAG_BOOL = 1,
    TAG_CLOSURE = 2,
    TAG_STRING = 3,
    TAG_CONS = 4,
    TAG_NIL = 5,
    TAG_FLOAT = 6,
    TAG_ARRAYF = 7,
    TAG_ARRAYI = 8,
    TAG_ARRAYB = 9,
    TAG_ARRAYG = 10   /* boxed generic Array<T>: slots are owned %Value* */
};

#ifdef LAMBDA_ATOMIC_RC
#define STAT_ADD(x, n) __atomic_add_fetch(&(x), (n), __ATOMIC_RELAXED)
#define STAT_LOAD(x) __atomic_load_n(&(x), __ATOMIC_RELAXED)
#else
#define STAT_ADD(x, n) ((x) += (n))
#define STAT_LOAD(x) (x)
#endif

/* Layout note: the first 15 fields are mirrored by %AdtArena in the generated
   IR (compiler.py).  The inline constructor fast path reads `cap` (slot 0),
   `count` (1), `words` (3), `rcs` (7) and `free_head` (8) directly, so do not
   reorder those fields or change their C types. */
typedef struct AdtArena {
    int64_t cap;
    int64_t count;
    int64_t width;
    uint64_t *words;
    int64_t edge_cap;
    int64_t edge_count;
    uint64_t *edges;
    int64_t *rcs;             /* one refcount per row; 0 == row is free */
    int64_t free_head;        /* head row id of the free list, or -1 */
    int64_t free_count;
    int64_t peak_count;       /* high-water mark of `count` */
    int64_t alloc_count;      /* rows handed out (fresh + reused) */
    int64_t fresh_count;      /* rows handed out by bumping `count` */
    int64_t reuse_count;      /* rows handed out from the free list */
    int64_t frame_limit;      /* rows larger than this are not recycled */
    int64_t reclaim_count;
    int64_t dropped_rows;     /* reclaimed but not recycled (over frame limit) */
    int64_t retired_words_count, retired_words_cap;
    uint64_t **retired_words;
    int64_t retired_edges_count, retired_edges_cap;
    uint64_t **retired_edges;
    int arena_lock;
} AdtArena;

#define LAMBDA_MAX_THREADS 64

/* Shared runtime globals */
extern int64_t value_allocs;
extern int64_t value_frees;
extern int64_t env_allocs;
extern int64_t env_frees;
extern int64_t live_values;
extern int64_t immortal_values;
extern int64_t lambda_arena_row_limit;
extern int64_t lambda_argc;

/* Internal cross-module runtime helpers (non-static so modular csrc files
   and the concatenated runtime bundle share identical linkage).  Helpers that
   are only used inside a single csrc file are declared static there and are
   deliberately absent from this list. */
void *xmalloc(size_t n);
void pool_init(void);
void *pool_take(size_t n, size_t *capacity);
void pool_put(void *p, size_t n);
Value *value_alloc(int32_t tag);
int32_t value_rc_load(Value *v);
void int_cache_ensure(int64_t n);
Value *int_immortal(int64_t x);
const char *tag_name(int32_t tag);
void fail(const char *msg);
void fail_type(const char *expected, Value *got);
int64_t as_int(Value *v);
double as_float(Value *v);
int both(Value *a, Value *b, int32_t tag);
Value *apply_borrowed(Value *fn, Value *arg);
Value *apply_owned(Value *fn, Value *arg);
int format_double(char *buf, size_t cap, double x);
#ifdef _WIN32
void lambda_gui_show_native(Value *pxv, int64_t w, int64_t h);
#endif

/* Public runtime ABI */
void *lambda_alloc_env(int64_t size);
void lambda_free_env(void *p);
void lambda_retain(Value *v);
void lambda_release_zero(Value *v);
void lambda_release(Value *v);
Value *lambda_box_int(int64_t x);
Value *lambda_box_bool(int64_t x);
Value *lambda_box_float(double x);
double lambda_get_float(Value *v);
Value *lambda_nil(void);
Value *lambda_make_closure(void *code, void *env);
Value *lambda_cons(Value *head, Value *tail);
Value *lambda_string_new_len(const char *bytes, int64_t len);
Value *lambda_string_new(const char *bytes);
void lambda_check_function(Value *v);
void lambda_bad_enum(void);
int64_t lambda_get_int(Value *v);
int64_t lambda_get_bool(Value *v);
int64_t lambda_truthy(Value *v);
Value *lambda_op_and(Value *a, Value *b);
Value *lambda_op_or(Value *a, Value *b);
int64_t lambda_div_i64(int64_t a, int64_t b);
int64_t lambda_ftoi(double x);
int64_t lambda_mod_i64(int64_t a, int64_t b);
void lambda_enable_binary_stdout(void);
int64_t lambda_op_write_bytes(Value *v);
int64_t lambda_op_write_f64s(Value *v);
int64_t lambda_op_write_i64s(Value *v);
void lambda_print_ln(Value *v);
void lambda_print_i64(int64_t x);
void lambda_print_bool(int64_t x);
void lambda_print_float(double x);
void lambda_flush(void);
void lambda_stats(void);

void lambda_array_bounds_fail(void);
Value *lambda_arrayf_new(int64_t n, double init);
Value *lambda_arrayf_new_uninit(int64_t n);
Value *lambda_arrayi_new_uninit(int64_t n);
double lambda_arrayf_get_unchecked(Value *a, int64_t idx);
double lambda_arrayf_get(Value *a, int64_t idx);
void lambda_arrayf_set(Value *a, int64_t idx, double value);
int64_t lambda_arrayf_length(Value *a);
Value *lambda_arrayf_clone(Value *a);
Value *lambda_arrayi_new(int64_t n, int64_t init);
int64_t lambda_arrayi_get(Value *a, int64_t idx);
void lambda_arrayi_set(Value *a, int64_t idx, int64_t value);
int64_t lambda_arrayi_length(Value *a);
Value *lambda_arrayi_clone(Value *a);
Value *lambda_arrayb_new(int64_t n, int64_t init);
int64_t lambda_arrayb_get(Value *a, int64_t idx);
void lambda_arrayb_set(Value *a, int64_t idx, int64_t value);
int64_t lambda_arrayb_length(Value *a);
Value *lambda_arrayb_clone(Value *a);
Value *lambda_arrayg_of(Value *list);
Value *lambda_arrayg_new(int64_t n, Value *init);
int64_t lambda_arrayg_length(Value *a);
Value *lambda_arrayg_get(Value *a, int64_t idx);
Value *lambda_arrayg_clone(Value *a);
Value *lambda_arrayg_set(Value *a, int64_t idx, Value *v);
int64_t lambda_arrayi_sum(Value *a);
double lambda_arrayf_sum(Value *a);
Value *lambda_arrayf_of(Value *list);
Value *lambda_arrayi_of(Value *list);
Value *lambda_arrayb_of(Value *list);
Value *lambda_op_arrayf_of(Value *list);
Value *lambda_op_arrayi_of(Value *list);
Value *lambda_op_arrayb_of(Value *list);
Value *lambda_op_arrayf_new(Value *n, Value *init);
Value *lambda_op_arrayf_get(Value *a, Value *idx);
Value *lambda_op_arrayf_set(Value *a, Value *idx, Value *value);
Value *lambda_op_arrayf_length(Value *a);
Value *lambda_op_arrayf_clone(Value *a);
Value *lambda_op_arrayi_new(Value *n, Value *init);
Value *lambda_op_arrayi_get(Value *a, Value *idx);
Value *lambda_op_arrayi_set(Value *a, Value *idx, Value *value);
Value *lambda_op_arrayi_length(Value *a);
Value *lambda_op_arrayi_clone(Value *a);
Value *lambda_op_arrayb_new(Value *n, Value *init);
Value *lambda_op_arrayb_get(Value *a, Value *idx);
Value *lambda_op_arrayb_set(Value *a, Value *idx, Value *value);
Value *lambda_op_arrayb_length(Value *a);
Value *lambda_op_arrayb_clone(Value *a);
Value *lambda_op_world_new(Value *n);
Value *lambda_op_world_get(Value *w, Value *idx);
Value *lambda_op_world_set(Value *w, Value *idx, Value *v);
Value *lambda_op_world_length(Value *w);
Value *lambda_op_world_clone(Value *w);
Value *lambda_op_arrayg_new(Value *n, Value *init);
Value *lambda_op_arrayg_get(Value *a, Value *idx);
Value *lambda_op_arrayg_set(Value *a, Value *idx, Value *v);
Value *lambda_op_arrayg_length(Value *a);
Value *lambda_op_arrayg_clone(Value *a);
Value *lambda_op_arrayf_sum(Value *a);
Value *lambda_op_arrayi_sum(Value *a);
Value *lambda_op_arrayf_get_unchecked(Value *a, Value *idx);
Value *lambda_op_arrayf_pmap_into(Value *f, Value *dst, Value *n);
Value *lambda_box_record_bytes(const void *data, int64_t n);
void *lambda_record_bytes(Value *v);

AdtArena *lambda_arena_new(int64_t width);
int64_t lambda_arena_alloc(AdtArena *a, int64_t tag);
void lambda_arena_retain(AdtArena *a, int64_t id);
void lambda_arena_make_immortal(AdtArena *a, int64_t id);
int64_t lambda_arena_dec(AdtArena *a, int64_t id);
void lambda_arena_reclaim(AdtArena *a, int64_t id);
void lambda_arena_set(AdtArena *a, int64_t id, int64_t slot, uint64_t value);
int64_t lambda_arena_mark(AdtArena *a);
int64_t lambda_arena_mark_edges(AdtArena *a);
void lambda_arena_reset(AdtArena *a, int64_t rows, int64_t edges);
int64_t lambda_arena_alloc1(AdtArena *a, int64_t tag, uint64_t v0);
int64_t lambda_arena_alloc2(AdtArena *a, int64_t tag, uint64_t v0, uint64_t v1);
int64_t lambda_arena_alloc3(AdtArena *a, int64_t tag, uint64_t v0, uint64_t v1, uint64_t v2);
int64_t lambda_arena_alloc4(AdtArena *a, int64_t tag, uint64_t v0, uint64_t v1, uint64_t v2, uint64_t v3);
uint64_t lambda_arena_get(AdtArena *a, int64_t id, int64_t slot);
uint64_t *lambda_arena_row(AdtArena *a, int64_t id);
int64_t lambda_arena_tag(AdtArena *a, int64_t id);
void lambda_arena_enqueue_drop(AdtArena *a, void *step_raw, int64_t id);
void lambda_arena_drop(AdtArena *a, void *step_raw, int64_t id);
int64_t lambda_arena_attach_list(AdtArena *a, Value *list);
Value *lambda_arena_get_list(AdtArena *a, int64_t start);
void lambda_arena_free(AdtArena *a);
int64_t lambda_adt_tag(Value *v);
Value *lambda_adt_field(Value *v, int64_t index);

Value *lambda_op_cons(Value *a, Value *b);
Value *lambda_op_head(Value *lst);
Value *lambda_op_tail(Value *lst);
Value *lambda_op_empty(Value *lst);
Value *lambda_op_not(Value *v);
Value *lambda_op_add(Value *a, Value *b);
Value *lambda_op_sub(Value *a, Value *b);
Value *lambda_op_mul(Value *a, Value *b);
Value *lambda_op_div(Value *a, Value *b);
Value *lambda_op_mod(Value *a, Value *b);
Value *lambda_op_eq(Value *a, Value *b);
Value *lambda_op_lt(Value *a, Value *b);
Value *lambda_op_le(Value *a, Value *b);
Value *lambda_op_gt(Value *a, Value *b);
Value *lambda_op_ge(Value *a, Value *b);
Value *lambda_op_int_to_str(Value *v);

int64_t lambda_str_byte_length(Value *s);
int64_t lambda_str_byte_at(Value *s, int64_t i);
int64_t lambda_str_utf8_at(Value *s, int64_t byte_off);
int64_t lambda_str_codepoint_at(Value *s, int64_t index);
int64_t lambda_str_codepoint_length(Value *s);
int64_t lambda_str_valid_utf8(Value *s);
Value *lambda_str_to_utf16le(Value *s);
Value *lambda_utf16le_to_str(Value *v);
Value *lambda_str_to_utf16le_bytes(Value *s);
Value *lambda_utf16le_bytes_to_str(Value *b);
Value *lambda_op_str_to_utf16le_bytes(Value *s);
Value *lambda_op_utf16le_bytes_to_str(Value *b);
Value *lambda_read_file_bytes_raw(Value *pathv);
Value *lambda_read_file_io(Value *pathv);
Value *lambda_op_str_byte_at(Value *s, Value *i);
Value *lambda_op_str_utf8_at(Value *s, Value *i);
Value *lambda_op_str_codepoint_at(Value *s, Value *i);
Value *lambda_op_str_byte_length(Value *s);
Value *lambda_op_str_codepoint_length(Value *s);
Value *lambda_op_str_valid_utf8(Value *s);
Value *lambda_op_str_to_utf16le(Value *s);
Value *lambda_op_utf16le_to_str(Value *v);
Value *lambda_op_read_file_bytes(Value *path);
Value *lambda_op_str_to_int(Value *v);
Value *lambda_op_str_to_list(Value *v);
Value *lambda_op_str_len(Value *v);
Value *lambda_op_str_append(Value *a, Value *b);
Value *lambda_op_read_file(Value *pathv);
Value *lambda_op_str_to_arrayb(Value *v);
Value *lambda_op_arrayb_to_str(Value *v);

void lambda_set_args(int64_t argc, char **argv);
int64_t lambda_op_argc(void);
Value *lambda_op_argc_prim(void);
Value *lambda_op_argv(Value *v);
int64_t lambda_op_write_file(Value *pathv, Value *data);
Value *lambda_op_read_line(Value *prompt);
Value *lambda_op_read_int(Value *prompt);
Value *lambda_op_read_float(Value *prompt);
Value *lambda_op_print(Value *v);
Value *lambda_op_println(Value *v);
Value *lambda_cycle(Value *v);
void lambda_profile_report(void);

Value *lambda_op_int_to_float(Value *v);
Value *lambda_op_float_to_int(Value *v);
Value *lambda_op_str_to_float(Value *v);
Value *lambda_op_float_to_str(Value *v);
Value *lambda_op_abs(Value *v);
Value *lambda_op_sqrt(Value *v);
Value *lambda_op_sin(Value *v);
Value *lambda_op_cos(Value *v);
Value *lambda_op_tan(Value *v);
Value *lambda_op_asin(Value *v);
Value *lambda_op_acos(Value *v);
Value *lambda_op_atan(Value *v);
Value *lambda_op_exp(Value *v);
Value *lambda_op_ln(Value *v);
Value *lambda_op_log10(Value *v);
Value *lambda_op_log2(Value *v);
Value *lambda_op_floor(Value *v);
Value *lambda_op_ceil(Value *v);
Value *lambda_op_round(Value *v);
Value *lambda_op_trunc(Value *v);
Value *lambda_op_pow(Value *a, Value *b);
Value *lambda_op_atan2(Value *a, Value *b);
Value *lambda_op_bit_and(Value *a, Value *b);
Value *lambda_op_bit_or(Value *a, Value *b);
Value *lambda_op_bit_xor(Value *a, Value *b);
Value *lambda_op_bit_not(Value *v);
Value *lambda_op_shl(Value *a, Value *b);
Value *lambda_op_shr(Value *a, Value *b);
Value *lambda_op_popcount(Value *v);

int64_t lambda_sum_i64(Value *list);
double lambda_sum_f64(Value *list);
int64_t lambda_product_i64(Value *list);
double lambda_product_f64(Value *list);
Value *lambda_op_sum(Value *list);
Value *lambda_op_product(Value *list);
Value *lambda_range(int64_t lo, int64_t hi);
Value *lambda_op_range(Value *lo, Value *hi);
Value *lambda_op_immortalize(Value *v);
Value *lambda_op_map(Value *f, Value *list);
Value *lambda_op_pmap(Value *f, Value *list);
Value *lambda_arrayi_pmap(Value *f, int64_t n);
Value *lambda_arrayf_require_len(Value *a, int64_t n);
Value *lambda_arrayf_pmap_into(Value *f, Value *dst, int64_t n);
typedef void (*RawLoopFn)(void *, double *, int64_t, int64_t);
Value *lambda_arrayf_pmap_raw_loop(void *env, RawLoopFn fn, int64_t n);
Value *lambda_arrayf_map(Value *f, int64_t n);
Value *lambda_arrayf_pmap(Value *f, int64_t n);
Value *lambda_gpu_arrayf_pmap(Value *f, int64_t n, const char *source);
Value *lambda_gpu_arrayf_pmap1(Value *f, int64_t n, const char *source, Value *in0);
Value *lambda_op_arrayf_pmap(Value *f, Value *nv);
Value *lambda_op_arrayi_pmap(Value *f, Value *nv);
Value *lambda_arrayi_pmap_chunk(Value *f, int64_t n, int64_t chunk);
Value *lambda_op_arrayi_pmap_chunk(Value *f, Value *nv, Value *cv);

Value *lambda_fix(Value *f);
void lambda_runtime_init(void);
void lambda_stack_guard(void);
void lambda_stack_guard_thread(void);
void lambda_gui_show(Value *gui);

#endif /* LAMBDA_RUNTIME_H */

/* ---- bundled runtime source: csrc/rc.c ---- */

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

/* ---- bundled runtime source: csrc/array.c ---- */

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

/* ---- bundled runtime source: csrc/arena.c ---- */

#ifdef LAMBDA_ATOMIC_RC
static void arena_lock(AdtArena *a) {
    while (__atomic_exchange_n(&a->arena_lock, 1, __ATOMIC_ACQUIRE)) {
        while (__atomic_load_n(&a->arena_lock, __ATOMIC_RELAXED)) {
        }
    }
}
static void arena_unlock(AdtArena *a) {
    __atomic_store_n(&a->arena_lock, 0, __ATOMIC_RELEASE);
}
#else
static void arena_lock(AdtArena *a) { (void)a; }
static void arena_unlock(AdtArena *a) { (void)a; }
#endif

#define LAMBDA_ARENA_INITIAL_ROWS 1024
#define LAMBDA_ARENA_INITIAL_EDGES 1024
#define LAMBDA_ARENA_FRAME_LIMIT_DEFAULT 4096

int64_t lambda_arena_row_limit = 0;

#ifdef LAMBDA_ATOMIC_RC
static void arena_retire(uint64_t ***list, int64_t *count, int64_t *cap,
                         uint64_t *old) {
    if (!old) return;
    if (*count == *cap) {
        int64_t ncap = *cap ? *cap * 2 : 4;
        if ((uint64_t)ncap > (uint64_t)SIZE_MAX / sizeof(uint64_t *))
            fail("out of memory growing the ADT arena retired list");
        uint64_t **grown = (uint64_t **)realloc(
            *list, (size_t)ncap * sizeof(uint64_t *));
        if (!grown) fail("out of memory growing the ADT arena retired list");
        *list = grown;
        *cap = ncap;
    }
    (*list)[(*count)++] = old;
}
#endif

static int64_t arena_row_limit(void) {
    static int initialized = 0;
    static int64_t limit = 0;
    if (initialized) return limit;
    initialized = 1;
    const char *raw = getenv("LAMBDA_ARENA_MAX_ROWS");
    if (!raw || !*raw) return limit;
    char *end = NULL;
    long long parsed = strtoll(raw, &end, 10);
    if (end == raw || (end && *end != '\0') || parsed < 0) {
        fail("LAMBDA_ARENA_MAX_ROWS must be a non-negative integer");
    }
    limit = (int64_t)parsed;
    return limit;
}

static int64_t arena_frame_limit(void) {
    static int initialized = 0;
    static int64_t limit = LAMBDA_ARENA_FRAME_LIMIT_DEFAULT;
    if (initialized) return limit;
    initialized = 1;
    const char *raw = getenv("LAMBDA_ARENA_FRAME_LIMIT");
    if (!raw || !*raw) return limit;
    char *end = NULL;
    long long parsed = strtoll(raw, &end, 10);
    if (end == raw || (end && *end != '\0') || parsed < 0) {
        fail("LAMBDA_ARENA_FRAME_LIMIT must be a non-negative integer");
    }
    limit = (int64_t)parsed;
    return limit;
}

AdtArena *lambda_arena_new(int64_t width) {
    if (width < 0 || width > 64) fail("ADT arena width out of range");
    lambda_arena_row_limit = arena_row_limit();
    AdtArena *a = (AdtArena *)xmalloc(sizeof(AdtArena));
    memset(a, 0, sizeof(AdtArena));
    a->cap = LAMBDA_ARENA_INITIAL_ROWS;
    if (lambda_arena_row_limit > 0 && lambda_arena_row_limit < a->cap)
        a->cap = lambda_arena_row_limit;
    a->width = width;
    a->words = (uint64_t *)xmalloc((size_t)a->cap * (size_t)(width + 1) * sizeof(uint64_t));
    a->rcs = (int64_t *)xmalloc((size_t)a->cap * sizeof(int64_t));
    a->edge_cap = LAMBDA_ARENA_INITIAL_EDGES;
    a->edges = (uint64_t *)xmalloc((size_t)a->edge_cap * sizeof(uint64_t));
    a->free_head = -1;
    a->frame_limit = arena_frame_limit();
    return a;
}

static void arena_resize(AdtArena *a, int64_t cap) {
    if (cap <= a->cap || cap > INT64_MAX / 2) fail("invalid ADT arena resize");
    size_t row_words = (size_t)(a->width + 1);
    if ((uint64_t)cap > (uint64_t)SIZE_MAX / (row_words * sizeof(uint64_t)))
        fail("out of memory growing ADT arena");
#ifdef LAMBDA_ATOMIC_RC
    uint64_t *fresh_words = (uint64_t *)xmalloc(
        (size_t)cap * row_words * sizeof(uint64_t));
    memcpy(fresh_words, a->words,
           (size_t)a->cap * row_words * sizeof(uint64_t));
    arena_retire(&a->retired_words, &a->retired_words_count,
                 &a->retired_words_cap, a->words);
    a->words = fresh_words;
#else
    uint64_t *words = (uint64_t *)realloc(
        a->words, (size_t)cap * row_words * sizeof(uint64_t));
    if (!words) fail("out of memory growing ADT arena");
    a->words = words;
#endif
    int64_t *rcs = (int64_t *)xmalloc((size_t)cap * sizeof(int64_t));
    memcpy(rcs, a->rcs, (size_t)a->cap * sizeof(int64_t));
    free(a->rcs);
    a->rcs = rcs;
    a->cap = cap;
}

static void arena_grow(AdtArena *a) {
    if (a->cap > INT64_MAX / 2) fail("ADT arena is too large");
    arena_resize(a, a->cap * 2);
}

static int64_t arena_reserve_locked(AdtArena *a, int64_t tag) {
    int64_t limit = arena_row_limit();
    if (a->free_head >= 0) {
        int64_t id = a->free_head;
        uint64_t *row = a->words + (size_t)id * (size_t)(a->width + 1);
        a->free_head = (int64_t)row[0];
        a->free_count--;
        a->rcs[id] = 1;
        row[0] = (uint64_t)tag;
        a->alloc_count++;
        a->reuse_count++;
        return id;
    }
    int64_t id;
    if (limit > 0 && a->count >= limit) {
        arena_unlock(a);
        fail("ADT arena row limit exceeded (LAMBDA_ARENA_MAX_ROWS); "
             "the live data set did not fit in the configured cap");
    }
    if (a->count >= a->cap) {
        if (limit > 0) {
            int64_t target = a->cap * 2;
            if (target > limit) target = limit;
            if (target <= a->cap) {
                arena_unlock(a);
                fail("ADT arena row limit exceeded (LAMBDA_ARENA_MAX_ROWS)");
            }
            arena_resize(a, target);
        } else {
            arena_grow(a);
        }
    }
    id = a->count++;
    uint64_t *row = a->words + (size_t)id * (size_t)(a->width + 1);
    row[0] = (uint64_t)tag;
    a->rcs[id] = 1;
    a->alloc_count++;
    a->fresh_count++;
    if (a->count > a->peak_count) a->peak_count = a->count;
    return id;
}

int64_t lambda_arena_alloc(AdtArena *a, int64_t tag) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    int64_t id = arena_reserve_locked(a, tag);
    arena_unlock(a);
    return id;
}

static int64_t arena_alloc_fields(AdtArena *a, int64_t tag,
                                  int count, const uint64_t *vals) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    int64_t id = arena_reserve_locked(a, tag);
    uint64_t *row = a->words + (size_t)id * (size_t)(a->width + 1);
    for (int i = 0; i < count; i++) row[i + 1] = vals[i];
    arena_unlock(a);
    return id;
}

void lambda_arena_retain(AdtArena *a, int64_t id) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count) {
        arena_unlock(a);
        fail("ADT arena retain out of bounds");
    }
    if (a->rcs[id] < 0) {
        arena_unlock(a);
        return;
    }
    if (a->rcs[id] == 0) {
        arena_unlock(a);
        fail("ADT arena row retained after it was freed");
    }
    a->rcs[id]++;
    arena_unlock(a);
}

void lambda_arena_make_immortal(AdtArena *a, int64_t id) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count) {
        arena_unlock(a);
        fail("ADT arena immortal id out of bounds");
    }
    a->rcs[id] = -1;
    arena_unlock(a);
}

int64_t lambda_arena_dec(AdtArena *a, int64_t id) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count) {
        arena_unlock(a);
        fail("ADT arena release out of bounds");
    }
    if (a->rcs[id] < 0) {
        arena_unlock(a);
        return 0;
    }
    if (a->rcs[id] == 0) {
        arena_unlock(a);
        fail("ADT arena row released after it was freed");
    }
    a->rcs[id]--;
    int64_t zero = a->rcs[id] == 0;
    arena_unlock(a);
    return zero;
}

void lambda_arena_reclaim(AdtArena *a, int64_t id) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    int64_t row_bytes = (a->width + 2) * (int64_t)sizeof(uint64_t);
    a->reclaim_count++;
    if (a->frame_limit > 0 && row_bytes > a->frame_limit) {
        a->dropped_rows++;
    } else {
        uint64_t *row = a->words + (size_t)id * (size_t)(a->width + 1);
        row[0] = (uint64_t)a->free_head;
        a->free_head = id;
        a->free_count++;
    }
    a->rcs[id] = 0;
    arena_unlock(a);
}

int64_t lambda_arena_mark(AdtArena *a) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    int64_t count = a->count;
    arena_unlock(a);
    return count;
}

int64_t lambda_arena_mark_edges(AdtArena *a) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    int64_t count = a->edge_count;
    arena_unlock(a);
    return count;
}

void lambda_arena_reset(AdtArena *a, int64_t rows, int64_t edges) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (rows < 0 || rows > a->count || edges < 0 || edges > a->edge_count) {
        arena_unlock(a);
        fail("invalid ADT arena reset mark");
    }
    if (a->count > a->peak_count) a->peak_count = a->count;
    if (a->free_head >= 0) {
        int64_t kept_head = -1;
        int64_t kept = 0;
        int64_t id = a->free_head;
        while (id >= 0) {
            uint64_t *row = a->words + (size_t)id * (size_t)(a->width + 1);
            int64_t next = (int64_t)row[0];
            if (id < rows) {
                row[0] = (uint64_t)kept_head;
                kept_head = id;
                kept++;
            }
            id = next;
        }
        a->free_head = kept_head;
        a->free_count = kept;
    }
    a->count = rows;
    a->edge_count = edges;
    arena_unlock(a);
}

int64_t lambda_arena_alloc1(AdtArena *a, int64_t tag, uint64_t v0) {
    uint64_t vals[1] = { v0 };
    return arena_alloc_fields(a, tag, 1, vals);
}
int64_t lambda_arena_alloc2(AdtArena *a, int64_t tag, uint64_t v0, uint64_t v1) {
    uint64_t vals[2] = { v0, v1 };
    return arena_alloc_fields(a, tag, 2, vals);
}
int64_t lambda_arena_alloc3(AdtArena *a, int64_t tag, uint64_t v0, uint64_t v1, uint64_t v2) {
    uint64_t vals[3] = { v0, v1, v2 };
    return arena_alloc_fields(a, tag, 3, vals);
}
int64_t lambda_arena_alloc4(AdtArena *a, int64_t tag, uint64_t v0, uint64_t v1, uint64_t v2, uint64_t v3) {
    uint64_t vals[4] = { v0, v1, v2, v3 };
    return arena_alloc_fields(a, tag, 4, vals);
}

void lambda_arena_set(AdtArena *a, int64_t id, int64_t slot, uint64_t value) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count || slot < 0 || slot >= a->width) {
        arena_unlock(a);
        fail("ADT arena set out of bounds");
    }
    a->words[(size_t)id * (size_t)(a->width + 1) + (size_t)slot + 1] = value;
    arena_unlock(a);
}

uint64_t lambda_arena_get(AdtArena *a, int64_t id, int64_t slot) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count || slot < 0 || slot >= a->width) {
        arena_unlock(a);
        fail("ADT arena get out of bounds");
    }
    uint64_t value = a->words[(size_t)id * (size_t)(a->width + 1) + (size_t)slot + 1];
    arena_unlock(a);
    return value;
}

uint64_t *lambda_arena_row(AdtArena *a, int64_t id) {
    if (!a || id < 0 || id >= a->count) fail("ADT arena row out of bounds");
    return a->words + (size_t)id * (size_t)(a->width + 1) + 1;
}

int64_t lambda_arena_tag(AdtArena *a, int64_t id) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (id < 0 || id >= a->count) {
        arena_unlock(a);
        fail("ADT arena tag out of bounds");
    }
    int64_t tag = (int64_t)a->words[(size_t)id * (size_t)(a->width + 1)];
    arena_unlock(a);
    return tag;
}

typedef void (*ArenaFreeStep)(AdtArena *, int64_t);

typedef struct ArenaDropItem {
    AdtArena *arena;
    ArenaFreeStep step;
    int64_t id;
} ArenaDropItem;

typedef struct ArenaDropWork {
    ArenaDropItem *items;
    size_t count;
    size_t cap;
    int busy;
} ArenaDropWork;

#ifdef LAMBDA_ATOMIC_RC
#ifdef _WIN32
static ArenaDropWork *arena_drop_work_slot(void) {
    static volatile LONG key = -1;
    if (key == -1) {
        DWORD fresh = TlsAlloc();
        if (fresh == TLS_OUT_OF_INDEXES) fail("out of memory: arena TLS slot");
        if (InterlockedCompareExchange(&key, (LONG)fresh, -1) != -1) {
            TlsFree(fresh);
        }
    }
    ArenaDropWork *w = (ArenaDropWork *)TlsGetValue((DWORD)key);
    if (!w) {
        w = (ArenaDropWork *)calloc(1, sizeof(ArenaDropWork));
        if (!w) fail("out of memory: arena drop worklist");
        TlsSetValue((DWORD)key, w);
    }
    return w;
}
#else
static pthread_key_t arena_drop_work_key;
static pthread_once_t arena_drop_work_once = PTHREAD_ONCE_INIT;
static void arena_drop_work_destroy(void *raw) {
    ArenaDropWork *w = (ArenaDropWork *)raw;
    if (!w) return;
    free(w->items);
    free(w);
}
static void arena_drop_work_make(void) {
    if (pthread_key_create(&arena_drop_work_key, arena_drop_work_destroy) != 0)
        fail("out of memory: arena drop worklist key");
}
static ArenaDropWork *arena_drop_work_slot(void) {
    pthread_once(&arena_drop_work_once, arena_drop_work_make);
    ArenaDropWork *w = (ArenaDropWork *)pthread_getspecific(arena_drop_work_key);
    if (!w) {
        w = (ArenaDropWork *)calloc(1, sizeof(ArenaDropWork));
        if (!w) fail("out of memory: arena drop worklist");
        pthread_setspecific(arena_drop_work_key, w);
    }
    return w;
}
#endif
#else
static ArenaDropWork g_arena_drop_work;
static ArenaDropWork *arena_drop_work_slot(void) {
    return &g_arena_drop_work;
}
#endif

static void arena_drop_push(AdtArena *a, ArenaFreeStep step, int64_t id) {
    ArenaDropWork *w = arena_drop_work_slot();
    if (w->count == w->cap) {
        size_t cap = w->cap ? w->cap * 2 : 32;
        ArenaDropItem *items = (ArenaDropItem *)realloc(
            w->items, cap * sizeof(ArenaDropItem));
        if (!items) fail("out of memory growing the arena drop worklist");
        w->items = items;
        w->cap = cap;
    }
    w->items[w->count].arena = a;
    w->items[w->count].step = step;
    w->items[w->count].id = id;
    w->count++;
}

void lambda_arena_enqueue_drop(AdtArena *a, void *step_raw, int64_t id) {
    if (!a) fail("null ADT arena");
    arena_drop_push(a, (ArenaFreeStep)step_raw, id);
}

void lambda_arena_drop(AdtArena *a, void *step_raw, int64_t id) {
    if (!a) return;
    ArenaFreeStep step = (ArenaFreeStep)step_raw;
    ArenaDropWork *w = arena_drop_work_slot();
    if (w->busy) {
        arena_drop_push(a, step, id);
        return;
    }
    w->busy = 1;
    arena_drop_push(a, step, id);
    while (w->count) {
        ArenaDropItem item = w->items[--w->count];
        item.step(item.arena, item.id);
    }
    w->busy = 0;
}

static void arena_edge_grow(AdtArena *a) {
    if (a->edge_cap > INT64_MAX / 2) fail("ADT edge arena is too large");
    int64_t cap = a->edge_cap * 2;
    if ((uint64_t)cap > (uint64_t)SIZE_MAX / sizeof(uint64_t))
        fail("out of memory growing ADT edge arena");
#ifdef LAMBDA_ATOMIC_RC
    uint64_t *fresh = (uint64_t *)xmalloc((size_t)cap * sizeof(uint64_t));
    memcpy(fresh, a->edges, (size_t)a->edge_cap * sizeof(uint64_t));
    arena_retire(&a->retired_edges, &a->retired_edges_count,
                 &a->retired_edges_cap, a->edges);
    a->edges = fresh;
#else
    uint64_t *edges = (uint64_t *)realloc(a->edges, (size_t)cap * sizeof(uint64_t));
    if (!edges) fail("out of memory growing ADT edge arena");
    a->edges = edges;
#endif
    a->edge_cap = cap;
}

int64_t lambda_arena_attach_list(AdtArena *a, Value *list) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    int64_t count = 0;
    Value *cur = list;
    while (cur && cur->tag == TAG_CONS) {
        count++;
        cur = (Value *)cur->p;
    }
    if (cur && cur->tag != TAG_NIL) {
        arena_unlock(a);
        fail("ADT child list is not a proper list");
    }
    if (a->edge_count + count + 1 > a->edge_cap) {
        while (a->edge_count + count + 1 > a->edge_cap) arena_edge_grow(a);
    }
    int64_t start = a->edge_count;
    a->edges[start] = (uint64_t)count;
    a->edge_count += count + 1;
    cur = list;
    for (int64_t i = 0; i < count; i++) {
        if (!cur || cur->tag != TAG_CONS) {
            arena_unlock(a);
            fail("ADT child list changed during attach");
        }
        Value *head = (Value *)(intptr_t)cur->i;
        Value *tail = (Value *)cur->p;
        a->edges[start + 1 + i] = (uint64_t)lambda_get_int(head);
        cur = tail;
    }
    arena_unlock(a);
    lambda_release(list);
    return start;
}

Value *lambda_arena_get_list(AdtArena *a, int64_t start) {
    if (!a) fail("null ADT arena");
    arena_lock(a);
    if (start < 0 || start >= a->edge_count) {
        arena_unlock(a);
        fail("ADT child list out of bounds");
    }
    int64_t count = (int64_t)a->edges[start];
    Value *out = lambda_nil();
    for (int64_t i = count - 1; i >= 0; i--) {
        out = lambda_cons(lambda_box_int((int64_t)a->edges[start + 1 + i]), out);
    }
    arena_unlock(a);
    return out;
}

void lambda_arena_free(AdtArena *a) {
    if (!a) return;
    if (getenv("LAMBDA_ARENA_STATS")) {
        int64_t peak = a->peak_count > a->count ? a->peak_count : a->count;
        fprintf(stderr,
                "arena rows: %lld peak=%lld allocs=%lld fresh=%lld "
                "reclaims=%lld reused=%lld free=%lld dropped=%lld "
                "limit=%lld frame_limit=%lld\n",
                (long long)a->count, (long long)peak,
                (long long)a->alloc_count, (long long)a->fresh_count,
                (long long)a->reclaim_count, (long long)a->reuse_count,
                (long long)a->free_count, (long long)a->dropped_rows,
                (long long)lambda_arena_row_limit, (long long)a->frame_limit);
    }
    for (int64_t i = 0; i < a->retired_words_count; i++)
        free(a->retired_words[i]);
    free(a->retired_words);
    for (int64_t i = 0; i < a->retired_edges_count; i++)
        free(a->retired_edges[i]);
    free(a->retired_edges);
    free(a->rcs);
    free(a->words);
    free(a->edges);
    free(a);
}

int64_t lambda_adt_tag(Value *v) {
    if (!v || v->tag != TAG_CONS) fail_type("ADT", v);
    Value *tag = (Value *)(intptr_t)v->i;
    return lambda_get_int(tag);
}

Value *lambda_adt_field(Value *v, int64_t index) {
    if (index < 0) fail("ADT field index must be non-negative");
    Value *cur = v;
    lambda_retain(cur);
    for (int64_t i = 0; i <= index; i++) {
        if (!cur || cur->tag != TAG_CONS) {
            lambda_release(cur);
            fail("ADT field index out of bounds");
        }
        Value *tail = (Value *)cur->p;
        lambda_retain(tail);
        lambda_release(cur);
        cur = tail;
    }
    Value *field = (Value *)(intptr_t)cur->i;
    lambda_retain(field);
    lambda_release(cur);
    return field;
}

/* ---- bundled runtime source: csrc/string.c ---- */

static const char *string_data(Value *v) {
    if (!v || v->tag != TAG_STRING) fail_type("String", v);
    return (const char *)v->p;
}

Value *lambda_op_int_to_str(Value *v) {
    int64_t x = as_int(v);
    lambda_release(v);
    char tmp[32];
    int n = snprintf(tmp, sizeof(tmp), "%" PRId64, x);
    return lambda_string_new_len(tmp, n);
}

Value *lambda_op_str_to_float(Value *v) {
    const char *s = string_data(v);
    char *end = NULL;
    double x = strtod(s, &end);
    if (end == s) x = 0.0;
    lambda_release(v);
    return lambda_box_float(x);
}

Value *lambda_op_float_to_str(Value *v) {
    double x = as_float(v);
    lambda_release(v);
    char tmp[64];
    int n = format_double(tmp, sizeof(tmp), x);
    return lambda_string_new_len(tmp, n);
}

/* ------------------------------------------------------------------ */
/* lossless / Unicode string inspection                                */
/* ------------------------------------------------------------------ */
static int64_t utf8_decode_one(const unsigned char *s, int64_t len,
                               int64_t off, int64_t *next) {
    if (off < 0 || off >= len) { if (next) *next = off + 1; return -1; }
    unsigned char b0 = s[off];
    if (b0 < 0x80) { if (next) *next = off + 1; return b0; }
    if (b0 >= 0xC2 && b0 <= 0xDF) {
        if (off + 1 >= len || (s[off+1] & 0xC0) != 0x80) {
            if (next) *next = off + 1; return -1;
        }
        if (next) *next = off + 2;
        return ((int64_t)(b0 & 0x1F) << 6) | (s[off+1] & 0x3F);
    }
    if (b0 >= 0xE0 && b0 <= 0xEF) {
        if (off + 2 >= len) { if (next) *next = off + 1; return -1; }
        unsigned char b1 = s[off+1], b2 = s[off+2];
        if ((b1 & 0xC0) != 0x80 || (b2 & 0xC0) != 0x80) {
            if (next) *next = off + 1; return -1;
        }
        if ((b0 == 0xE0 && b1 < 0xA0) || (b0 == 0xED && b1 >= 0xA0)) {
            if (next) *next = off + 1; return -1;
        }
        if (next) *next = off + 3;
        return ((int64_t)(b0 & 0x0F) << 12) |
               ((int64_t)(b1 & 0x3F) << 6) | (b2 & 0x3F);
    }
    if (b0 >= 0xF0 && b0 <= 0xF4) {
        if (off + 3 >= len) { if (next) *next = off + 1; return -1; }
        unsigned char b1 = s[off+1], b2 = s[off+2], b3 = s[off+3];
        if ((b1 & 0xC0) != 0x80 || (b2 & 0xC0) != 0x80 ||
            (b3 & 0xC0) != 0x80) {
            if (next) *next = off + 1; return -1;
        }
        if ((b0 == 0xF0 && b1 < 0x90) || (b0 == 0xF4 && b1 >= 0x90)) {
            if (next) *next = off + 1; return -1;
        }
        if (next) *next = off + 4;
        return ((int64_t)(b0 & 0x07) << 18) |
               ((int64_t)(b1 & 0x3F) << 12) |
               ((int64_t)(b2 & 0x3F) << 6) | (b3 & 0x3F);
    }
    if (next) *next = off + 1;
    return -1;
}

int64_t lambda_str_byte_length(Value *s) {
    if (!s || s->tag != TAG_STRING) fail_type("String", s);
    return s->i;
}

int64_t lambda_str_byte_at(Value *s, int64_t i) {
    if (!s || s->tag != TAG_STRING) fail_type("String", s);
    if (i < 0 || i >= s->i) return -1;
    return ((const unsigned char *)s->p)[i];
}

int64_t lambda_str_utf8_at(Value *s, int64_t byte_off) {
    if (!s || s->tag != TAG_STRING) fail_type("String", s);
    int64_t next = 0;
    return utf8_decode_one((const unsigned char *)s->p, s->i, byte_off, &next);
}

typedef struct StringIndexNode {
    Value *s;
    StringIndex *index;
    struct StringIndexNode *next;
} StringIndexNode;

static StringIndexNode *g_string_indexes = NULL;

static StringIndex *build_string_index(Value *s) {
    const unsigned char *bytes = (const unsigned char *)s->p;
    int64_t count = 0, off = 0;
    while (off < s->i) {
        int64_t next = 0;
        (void)utf8_decode_one(bytes, s->i, off, &next);
        count++;
        off = next > off ? next : off + 1;
    }
    StringIndex *fresh = (StringIndex *)xmalloc(
        sizeof(StringIndex) + (size_t)(count + 1) * sizeof(int64_t));
    fresh->count = count;
    off = 0;
    for (int64_t i = 0; i < count; i++) {
        fresh->offsets[i] = off;
        int64_t next = 0;
        (void)utf8_decode_one(bytes, s->i, off, &next);
        off = next > off ? next : off + 1;
    }
    fresh->offsets[count] = s->i;
    return fresh;
}

static StringIndex *immortal_string_index(Value *s) {
#ifdef LAMBDA_ATOMIC_RC
    StringIndexNode *node = __atomic_load_n(&g_string_indexes, __ATOMIC_ACQUIRE);
#else
    StringIndexNode *node = g_string_indexes;
#endif
    for (; node; node = node->next) {
        if (node->s == s) return node->index;
    }
    StringIndex *index = build_string_index(s);
    StringIndexNode *fresh = (StringIndexNode *)xmalloc(sizeof(StringIndexNode));
    fresh->s = s;
    fresh->index = index;
#ifdef LAMBDA_ATOMIC_RC
    StringIndexNode *old = __atomic_load_n(&g_string_indexes, __ATOMIC_RELAXED);
    do {
        fresh->next = old;
    } while (!__atomic_compare_exchange_n(&g_string_indexes, &old, fresh, 0,
                                         __ATOMIC_RELEASE, __ATOMIC_RELAXED));
#else
    fresh->next = g_string_indexes;
    g_string_indexes = fresh;
#endif
    return index;
}

static StringIndex *string_index(Value *s) {
    if (s->rc < 0) return immortal_string_index(s);
    StringValue *sv = (StringValue *)s;
#ifdef LAMBDA_ATOMIC_RC
    StringIndex *cached = __atomic_load_n(&sv->index, __ATOMIC_ACQUIRE);
#else
    StringIndex *cached = sv->index;
#endif
    if (cached) return cached;
    StringIndex *fresh = build_string_index(s);
#ifdef LAMBDA_ATOMIC_RC
    StringIndex *expected = NULL;
    if (!__atomic_compare_exchange_n(&sv->index, &expected, fresh, 0,
                                     __ATOMIC_RELEASE, __ATOMIC_ACQUIRE)) {
        free(fresh);
        return expected;
    }
    return fresh;
#else
    sv->index = fresh;
    return fresh;
#endif
}

int64_t lambda_str_codepoint_at(Value *s, int64_t index) {
    if (!s || s->tag != TAG_STRING) fail_type("String", s);
    if (index < 0) return -1;
    StringIndex *idx = string_index(s);
    if (index >= idx->count) return -1;
    int64_t next = 0;
    return utf8_decode_one((const unsigned char *)s->p, s->i,
                           idx->offsets[index], &next);
}

int64_t lambda_str_codepoint_length(Value *s) {
    if (!s || s->tag != TAG_STRING) fail_type("String", s);
    return string_index(s)->count;
}

int64_t lambda_str_valid_utf8(Value *s) {
    if (!s || s->tag != TAG_STRING) fail_type("String", s);
    int64_t off = 0;
    while (off < s->i) {
        int64_t next = 0;
        int64_t cp = utf8_decode_one((const unsigned char *)s->p, s->i, off, &next);
        if (cp < 0) return 0;
        off = next > off ? next : off + 1;
    }
    return 1;
}

Value *lambda_str_to_utf16le(Value *s) {
    if (!s || s->tag != TAG_STRING) fail_type("String", s);
    int64_t units = 0, off = 0;
    while (off < s->i) {
        int64_t next = 0;
        int64_t cp = utf8_decode_one((const unsigned char *)s->p, s->i, off, &next);
        if (cp < 0) cp = 0xFFFD;
        units += cp > 0xFFFF ? 2 : 1;
        off = next > off ? next : off + 1;
    }
    Value *out = lambda_arrayi_new(units, 0);
    int64_t *d = (int64_t *)out->p, k = 0;
    off = 0;
    while (off < s->i) {
        int64_t next = 0;
        int64_t cp = utf8_decode_one((const unsigned char *)s->p, s->i, off, &next);
        if (cp < 0) cp = 0xFFFD;
        if (cp > 0xFFFF) {
            cp -= 0x10000;
            d[k++] = 0xD800 + (cp >> 10);
            d[k++] = 0xDC00 + (cp & 0x3FF);
        } else {
            d[k++] = cp;
        }
        off = next > off ? next : off + 1;
    }
    return out;
}

Value *lambda_utf16le_to_str(Value *v) {
    if (!v || v->tag != TAG_ARRAYI) fail_type("ArrayI", v);
    int64_t *u = (int64_t *)v->p, n = v->i;
    char *buf = (char *)xmalloc((size_t)n * 4 + 1);
    int64_t out = 0;
    for (int64_t i = 0; i < n; i++) {
        int64_t unit = u[i] & 0xFFFF;
        int64_t cp;
        if (unit >= 0xD800 && unit <= 0xDBFF && i + 1 < n) {
            int64_t lo = u[i+1] & 0xFFFF;
            if (lo >= 0xDC00 && lo <= 0xDFFF) {
                cp = 0x10000 + ((unit - 0xD800) << 10) + (lo - 0xDC00);
                i++;
            } else cp = 0xFFFD;
        } else if (unit >= 0xD800 && unit <= 0xDFFF) cp = 0xFFFD;
        else cp = unit;
        if (cp <= 0x7F) buf[out++] = (char)cp;
        else if (cp <= 0x7FF) {
            buf[out++] = (char)(0xC0 | (cp >> 6));
            buf[out++] = (char)(0x80 | (cp & 0x3F));
        } else if (cp <= 0xFFFF) {
            buf[out++] = (char)(0xE0 | (cp >> 12));
            buf[out++] = (char)(0x80 | ((cp >> 6) & 0x3F));
            buf[out++] = (char)(0x80 | (cp & 0x3F));
        } else {
            buf[out++] = (char)(0xF0 | (cp >> 18));
            buf[out++] = (char)(0x80 | ((cp >> 12) & 0x3F));
            buf[out++] = (char)(0x80 | ((cp >> 6) & 0x3F));
            buf[out++] = (char)(0x80 | (cp & 0x3F));
        }
    }
    Value *r = lambda_string_new_len(buf, out);
    free(buf);
    lambda_release(v);
    return r;
}

Value *lambda_str_to_utf16le_bytes(Value *s) {
    Value *u = lambda_str_to_utf16le(s);
    Value *b = lambda_arrayb_new(u->i * 2, 0);
    unsigned char *d = (unsigned char *)b->p;
    int64_t *units = (int64_t *)u->p;
    for (int64_t i = 0; i < u->i; i++) {
        d[2*i] = (unsigned char)(units[i] & 0xFF);
        d[2*i+1] = (unsigned char)((units[i] >> 8) & 0xFF);
    }
    lambda_release(u);
    return b;
}

Value *lambda_utf16le_bytes_to_str(Value *b) {
    if (!b || b->tag != TAG_ARRAYB) fail_type("ArrayB", b);
    int64_t n = b->i / 2;
    Value *u = lambda_arrayi_new(n, 0);
    int64_t *units = (int64_t *)u->p;
    const unsigned char *d = (const unsigned char *)b->p;
    for (int64_t i = 0; i < n; i++) units[i] = (int64_t)d[2*i] | ((int64_t)d[2*i+1] << 8);
    lambda_release(b);
    return lambda_utf16le_to_str(u);
}

Value *lambda_op_str_to_utf16le_bytes(Value *s) {
    Value *b = lambda_str_to_utf16le_bytes(s);
    lambda_release(s);
    return b;
}

Value *lambda_op_utf16le_bytes_to_str(Value *b) {
    return lambda_utf16le_bytes_to_str(b);
}

Value *lambda_op_str_byte_at(Value *s, Value *i) {
    int64_t x = lambda_str_byte_at(s, as_int(i));
    lambda_release(s); lambda_release(i);
    return lambda_box_int(x);
}
Value *lambda_op_str_utf8_at(Value *s, Value *i) {
    int64_t x = lambda_str_utf8_at(s, as_int(i));
    lambda_release(s); lambda_release(i);
    return lambda_box_int(x);
}
Value *lambda_op_str_codepoint_at(Value *s, Value *i) {
    int64_t x = lambda_str_codepoint_at(s, as_int(i));
    lambda_release(s); lambda_release(i);
    return lambda_box_int(x);
}
Value *lambda_op_str_byte_length(Value *s) {
    int64_t x = lambda_str_byte_length(s);
    lambda_release(s);
    return lambda_box_int(x);
}
Value *lambda_op_str_codepoint_length(Value *s) {
    int64_t x = lambda_str_codepoint_length(s);
    lambda_release(s);
    return lambda_box_int(x);
}
Value *lambda_op_str_valid_utf8(Value *s) {
    int64_t x = lambda_str_valid_utf8(s);
    lambda_release(s);
    return lambda_box_bool(x);
}
Value *lambda_op_str_to_utf16le(Value *s) {
    Value *r = lambda_str_to_utf16le(s);
    lambda_release(s);
    return r;
}
Value *lambda_op_utf16le_to_str(Value *v) {
    return lambda_utf16le_to_str(v);
}

Value *lambda_op_str_to_int(Value *v) {
    const char *s = string_data(v);
    errno = 0;
    char *end = NULL;
    long long x = strtoll(s, &end, 10);
    if (end == s) x = 0;
    lambda_release(v);
    return lambda_box_int((int64_t)x);
}

Value *lambda_op_str_to_list(Value *v) {
    if (!v || v->tag != TAG_STRING) fail_type("String", v);
    int64_t len = v->i;
    const unsigned char *s = (const unsigned char *)v->p;
    Value *list = lambda_nil();
    for (int64_t k = len - 1; k >= 0; k--) {
        list = lambda_cons(lambda_box_int((int64_t)s[k]), list);
    }
    lambda_release(v);
    return list;
}

Value *lambda_op_str_len(Value *v) {
    int64_t len = lambda_str_byte_length(v);
    lambda_release(v);
    return lambda_box_int(len);
}

Value *lambda_op_str_append(Value *a, Value *b) {
    if (!a || a->tag != TAG_STRING) fail_type("String", a);
    if (!b || b->tag != TAG_STRING) fail_type("String", b);
    int64_t la = a->i, lb = b->i;
    char *buf = (char *)xmalloc((size_t)(la + lb) + 1);
    memcpy(buf, a->p, (size_t)la);
    memcpy(buf + la, b->p, (size_t)lb);
    buf[la + lb] = 0;
    Value *r = value_alloc(TAG_STRING);
    r->i = la + lb;
    r->p = buf;
    lambda_release(a); lambda_release(b);
    return r;
}

Value *lambda_op_str_to_arrayb(Value *v) {
    if (!v || v->tag != TAG_STRING) fail_type("String", v);
    int64_t len = v->i;
    Value *arr = lambda_arrayb_new(len, 0);
    if (len > 0) memcpy(arr->p, v->p, (size_t)len);
    lambda_release(v);
    return arr;
}

Value *lambda_op_arrayb_to_str(Value *v) {
    if (!v || v->tag != TAG_ARRAYB) fail_type("ArrayB", v);
    Value *r = lambda_string_new_len((const char *)v->p, v->i);
    lambda_release(v);
    return r;
}

/* ---- bundled runtime source: csrc/pmap.c ---- */

typedef struct PMapJob {
    Value *f;
    Value **items;
    Value **results;
    int64_t n;
    int64_t next;
} PMapJob;

static int64_t pmap_default_threads(void) {
#ifdef _WIN32
    SYSTEM_INFO si;
    GetSystemInfo(&si);
    return si.dwNumberOfProcessors > 0 ? (int64_t)si.dwNumberOfProcessors : 1;
#else
    long n = sysconf(_SC_NPROCESSORS_ONLN);
    return n > 0 ? (int64_t)n : 1;
#endif
}

static int64_t pmap_requested_threads(void) {
    const char *s = getenv("LAMBDA_THREADS");
    if (s && *s) {
        char *end = NULL;
        long long n = strtoll(s, &end, 10);
        if (end != s && n > 0) return (int64_t)n;
    }
    return pmap_default_threads();
}

static void pmap_run_range(PMapJob *job) {
    for (;;) {
        int64_t i = __atomic_fetch_add(&job->next, 1, __ATOMIC_RELAXED);
        if (i >= job->n) break;
        job->results[i] = apply_owned(job->f, job->items[i]);
    }
}

#ifdef _WIN32
static DWORD WINAPI pmap_thread_main(LPVOID p) {
    pmap_run_range((PMapJob *)p);
    return 0;
}
#else
static void *pmap_thread_main(void *p) {
    lambda_stack_guard_thread();
    pmap_run_range((PMapJob *)p);
    return NULL;
}
#endif

Value *lambda_op_pmap(Value *f, Value *list) {
    int64_t n = 0;
    Value *cur = list;
    while (cur && cur->tag == TAG_CONS) {
        n++;
        cur = (Value *)cur->p;
    }
    int64_t threads = pmap_requested_threads();
    if (threads > LAMBDA_MAX_THREADS) threads = LAMBDA_MAX_THREADS;
    if (n <= 1 || threads <= 1) {
        return lambda_op_map(f, list);
    }
    if (threads > n) threads = n;

    Value **items = (Value **)xmalloc(sizeof(Value *) * (size_t)n);
    Value **results = (Value **)xmalloc(sizeof(Value *) * (size_t)n);
    cur = list;
    for (int64_t i = 0; i < n; i++) {
        Value *elem = (Value *)(intptr_t)cur->i;
        lambda_retain(elem);
        items[i] = elem;
        results[i] = NULL;
        cur = (Value *)cur->p;
    }

    PMapJob job;
    job.f = f;
    job.items = items;
    job.results = results;
    job.n = n;
    job.next = 0;

#ifdef _WIN32
    HANDLE handles[LAMBDA_MAX_THREADS];
    int created = 0;
    for (int64_t i = 1; i < threads; i++) {
        HANDLE h = CreateThread(NULL, 0, pmap_thread_main, &job, 0, NULL);
        if (h) handles[created++] = h;
    }
    pmap_run_range(&job);
    if (created > 0) WaitForMultipleObjects((DWORD)created, handles, TRUE, INFINITE);
    for (int i = 0; i < created; i++) CloseHandle(handles[i]);
#else
    pthread_t th[LAMBDA_MAX_THREADS];
    int created = 0;
    for (int64_t i = 1; i < threads; i++) {
        if (pthread_create(&th[created], NULL, pmap_thread_main, &job) == 0) {
            created++;
        }
    }
    pmap_run_range(&job);
    for (int i = 0; i < created; i++) pthread_join(th[i], NULL);
#endif

    Value *head = NULL;
    Value *last = NULL;
    for (int64_t i = 0; i < n; i++) {
        Value *cell = lambda_cons(results[i], lambda_nil());
        if (head == NULL) head = cell;
        else last->p = cell;
        last = cell;
    }
    lambda_release(list);
    lambda_release(f);
    free(items);
    free(results);
    return head ? head : lambda_nil();
}

typedef struct ArrayPMapJob {
    Value *f;
    Value *out;
    int64_t n;
    int64_t next;
} ArrayPMapJob;

static void array_pmap_run(ArrayPMapJob *job) {
    int64_t *data = (int64_t *)job->out->p;
    for (;;) {
        int64_t i = __atomic_fetch_add(&job->next, 1, __ATOMIC_RELAXED);
        if (i >= job->n) break;
        Value *arg = int_immortal(i);
        Value *r = apply_owned(job->f, arg);
        int64_t value = lambda_get_int(r);
        lambda_release(r);
        data[i] = value;
    }
}

#ifdef _WIN32
static DWORD WINAPI array_pmap_thread_main(LPVOID p) {
    array_pmap_run((ArrayPMapJob *)p);
    return 0;
}
#else
static void *array_pmap_thread_main(void *p) {
    lambda_stack_guard_thread();
    array_pmap_run((ArrayPMapJob *)p);
    return NULL;
}
#endif

Value *lambda_arrayi_pmap(Value *f, int64_t n) {
    if (n < 0) fail("array size must be non-negative");
    int_cache_ensure(n);
    Value *out = lambda_arrayi_new(n, 0);
    int64_t threads = pmap_requested_threads();
    if (threads > LAMBDA_MAX_THREADS) threads = LAMBDA_MAX_THREADS;
    if (threads > n) threads = n;
    if (threads <= 1 || n <= 1) {
        int64_t *data = (int64_t *)out->p;
        for (int64_t i = 0; i < n; i++) {
            Value *r = apply_owned(f, int_immortal(i));
            data[i] = lambda_get_int(r);
            lambda_release(r);
        }
        lambda_release(f);
        return out;
    }

    ArrayPMapJob job;
    job.f = f;
    job.out = out;
    job.n = n;
    job.next = 0;

#ifdef _WIN32
    HANDLE handles[LAMBDA_MAX_THREADS];
    int created = 0;
    for (int64_t i = 1; i < threads; i++) {
        HANDLE h = CreateThread(NULL, 0, array_pmap_thread_main, &job, 0, NULL);
        if (h) handles[created++] = h;
    }
    array_pmap_run(&job);
    if (created > 0) WaitForMultipleObjects((DWORD)created, handles, TRUE, INFINITE);
    for (int i = 0; i < created; i++) CloseHandle(handles[i]);
#else
    pthread_t th[LAMBDA_MAX_THREADS];
    int created = 0;
    for (int64_t i = 1; i < threads; i++) {
        if (pthread_create(&th[created], NULL, array_pmap_thread_main, &job) == 0) {
            created++;
        }
    }
    array_pmap_run(&job);
    for (int i = 0; i < created; i++) pthread_join(th[i], NULL);
#endif
    lambda_release(f);
    return out;
}

Value *lambda_arrayf_require_len(Value *a, int64_t n) {
    if (!a || a->tag != TAG_ARRAYF) fail_type("ArrayF", a);
    if (a->i < n) fail("arrayf-pmap-into destination is too short");
    return a;
}

Value *lambda_arrayf_pmap_into(Value *f, Value *dst, int64_t n) {
    if (n < 0) fail("array size must be non-negative");
    if (!dst || dst->tag != TAG_ARRAYF) fail_type("ArrayF", dst);
    if (dst->i < n) fail("arrayf-pmap-into destination is too short");
    int_cache_ensure(n);
    double *data = (double *)dst->p;
    for (int64_t i = 0; i < n; i++) {
        Value *r = apply_owned(f, int_immortal(i));
        data[i] = lambda_get_float(r);
        lambda_release(r);
    }
    lambda_release(f);
    return dst;
}

typedef struct ArrayFPMapJob {
    Value *f;
    Value *out;
    int64_t n;
    int64_t next;
} ArrayFPMapJob;

static void arrayf_pmap_run(ArrayFPMapJob *job) {
    double *data = (double *)job->out->p;
    for (;;) {
        int64_t i = __atomic_fetch_add(&job->next, 1, __ATOMIC_RELAXED);
        if (i >= job->n) break;
        Value *r = apply_owned(job->f, int_immortal(i));
        data[i] = lambda_get_float(r);
        lambda_release(r);
    }
}

#ifdef _WIN32
static DWORD WINAPI arrayf_pmap_thread_main(LPVOID p) {
    arrayf_pmap_run((ArrayFPMapJob *)p);
    return 0;
}
#else
static void *arrayf_pmap_thread_main(void *p) {
    lambda_stack_guard_thread();
    arrayf_pmap_run((ArrayFPMapJob *)p);
    return NULL;
}
#endif

typedef struct RawLoopArg {
    RawLoopFn fn;
    void *env;
    double *data;
} RawLoopArg;

static void rawloop_run(RawLoopArg *a, int64_t lo, int64_t hi) {
    if (hi > lo) a->fn(a->env, a->data, lo, hi);
}

#ifdef _WIN32
typedef struct RawLoopWin { RawLoopArg *a; int64_t lo, hi; } RawLoopWin;
static DWORD WINAPI rawloop_thread_main(LPVOID p) {
    RawLoopWin *w = (RawLoopWin *)p;
    rawloop_run(w->a, w->lo, w->hi);
    return 0;
}
#else
typedef struct RawLoopPosix { RawLoopArg *a; int64_t lo, hi; } RawLoopPosix;
static void *rawloop_thread_main(void *p) {
    RawLoopPosix *w = (RawLoopPosix *)p;
    lambda_stack_guard_thread();
    rawloop_run(w->a, w->lo, w->hi);
    return NULL;
}
#endif

Value *lambda_arrayf_pmap_raw_loop(void *env, RawLoopFn fn, int64_t n) {
    if (n < 0) fail("array size must be non-negative");
    Value *out = lambda_arrayf_new(n, 0.0);
    RawLoopArg arg;
    arg.fn = fn;
    arg.env = env;
    arg.data = (double *)out->p;
    int64_t threads = pmap_requested_threads();
    if (threads > LAMBDA_MAX_THREADS) threads = LAMBDA_MAX_THREADS;
    if (threads > n) threads = n;
    if (threads < 1) threads = 1;
    if (threads > 1 && n > 1) {
#ifdef _WIN32
        HANDLE handles[LAMBDA_MAX_THREADS];
        RawLoopWin args[LAMBDA_MAX_THREADS];
        int created = 0;
        for (int64_t t = 1; t < threads; t++) {
            args[t].a = &arg;
            args[t].lo = t * n / threads;
            args[t].hi = (t + 1) * n / threads;
            HANDLE h = CreateThread(NULL, 0, rawloop_thread_main, &args[t], 0, NULL);
            if (h) {
                handles[created++] = h;
            } else {
                rawloop_run(&arg, args[t].lo, args[t].hi);
            }
        }
        rawloop_run(&arg, 0, n / threads);
        if (created > 0) WaitForMultipleObjects((DWORD)created, handles, TRUE, INFINITE);
        for (int i = 0; i < created; i++) CloseHandle(handles[i]);
#else
        pthread_t th[LAMBDA_MAX_THREADS];
        RawLoopPosix args[LAMBDA_MAX_THREADS];
        int created = 0;
        for (int64_t t = 1; t < threads; t++) {
            args[t].a = &arg;
            args[t].lo = t * n / threads;
            args[t].hi = (t + 1) * n / threads;
            if (pthread_create(&th[created], NULL, rawloop_thread_main, &args[t]) == 0) {
                created++;
            } else {
                rawloop_run(&arg, args[t].lo, args[t].hi);
            }
        }
        rawloop_run(&arg, 0, n / threads);
        for (int i = 0; i < created; i++) pthread_join(th[i], NULL);
#endif
    } else {
        rawloop_run(&arg, 0, n);
    }
    EnvHeader *h = (EnvHeader *)env;
    if (h) {
        if (h->dtor) h->dtor(env);
        else lambda_free_env(env);
    }
    return out;
}

Value *lambda_arrayf_map(Value *f, int64_t n) {
    if (n < 0) fail("array size must be non-negative");
    int_cache_ensure(n);
    Value *out = lambda_arrayf_new(n, 0.0);
    double *data = (double *)out->p;
    for (int64_t i = 0; i < n; i++) {
        Value *r = apply_owned(f, int_immortal(i));
        data[i] = lambda_get_float(r);
        lambda_release(r);
    }
    lambda_release(f);
    return out;
}

Value *lambda_arrayf_pmap(Value *f, int64_t n) {
    if (n < 0) fail("array size must be non-negative");
    int_cache_ensure(n);
    Value *out = lambda_arrayf_new(n, 0.0);
    int64_t threads = pmap_requested_threads();
    if (threads > LAMBDA_MAX_THREADS) threads = LAMBDA_MAX_THREADS;
    if (threads > n) threads = n;
    if (threads <= 1 || n <= 1) {
        double *data = (double *)out->p;
        for (int64_t i = 0; i < n; i++) {
            Value *r = apply_owned(f, int_immortal(i));
            data[i] = lambda_get_float(r);
            lambda_release(r);
        }
        lambda_release(f);
        return out;
    }
    ArrayFPMapJob job;
    job.f = f;
    job.out = out;
    job.n = n;
    job.next = 0;
#ifdef _WIN32
    HANDLE handles[LAMBDA_MAX_THREADS];
    int created = 0;
    for (int64_t i = 1; i < threads; i++) {
        HANDLE h = CreateThread(NULL, 0, arrayf_pmap_thread_main, &job, 0, NULL);
        if (h) handles[created++] = h;
    }
    arrayf_pmap_run(&job);
    if (created > 0) WaitForMultipleObjects((DWORD)created, handles, TRUE, INFINITE);
    for (int i = 0; i < created; i++) CloseHandle(handles[i]);
#else
    pthread_t th[LAMBDA_MAX_THREADS];
    int created = 0;
    for (int64_t i = 1; i < threads; i++) {
        if (pthread_create(&th[created], NULL, arrayf_pmap_thread_main, &job) == 0) created++;
    }
    arrayf_pmap_run(&job);
    for (int i = 0; i < created; i++) pthread_join(th[i], NULL);
#endif
    lambda_release(f);
    return out;
}

Value *lambda_op_arrayf_pmap(Value *f, Value *nv) {
    int64_t n = as_int(nv);
    lambda_release(nv);
    return lambda_arrayf_pmap(f, n);
}

Value *lambda_op_arrayi_pmap(Value *f, Value *nv) {
    int64_t n = as_int(nv);
    lambda_release(nv);
    return lambda_arrayi_pmap(f, n);
}

Value *lambda_arrayi_pmap_chunk(Value *f, int64_t n, int64_t chunk) {
    if (n < 0) fail("array size must be non-negative");
    if (chunk <= 0) fail("arrayi-pmap-chunk chunk size must be positive");
    int64_t chunks = (n + chunk - 1) / chunk;
    Value *out = lambda_arrayi_new(chunks, 0);
    int64_t threads = pmap_requested_threads();
    if (threads > LAMBDA_MAX_THREADS) threads = LAMBDA_MAX_THREADS;
    if (threads > chunks) threads = chunks;
    if (threads <= 1 || chunks <= 1) {
        int64_t *data = (int64_t *)out->p;
        for (int64_t i = 0; i < chunks; i++) {
            Value *r = apply_owned(f, lambda_box_int(i));
            data[i] = lambda_get_int(r);
            lambda_release(r);
        }
        lambda_release(f);
        return out;
    }

    ArrayPMapJob job;
    job.f = f;
    job.out = out;
    job.n = chunks;
    job.next = 0;

#ifdef _WIN32
    HANDLE handles[LAMBDA_MAX_THREADS];
    int created = 0;
    for (int64_t i = 1; i < threads; i++) {
        HANDLE h = CreateThread(NULL, 0, array_pmap_thread_main, &job, 0, NULL);
        if (h) handles[created++] = h;
    }
    array_pmap_run(&job);
    if (created > 0) WaitForMultipleObjects((DWORD)created, handles, TRUE, INFINITE);
    for (int i = 0; i < created; i++) CloseHandle(handles[i]);
#else
    pthread_t th[LAMBDA_MAX_THREADS];
    int created = 0;
    for (int64_t i = 1; i < threads; i++) {
        if (pthread_create(&th[created], NULL, array_pmap_thread_main, &job) == 0) {
            created++;
        }
    }
    array_pmap_run(&job);
    for (int i = 0; i < created; i++) pthread_join(th[i], NULL);
#endif
    lambda_release(f);
    return out;
}

Value *lambda_op_arrayi_pmap_chunk(Value *f, Value *nv, Value *cv) {
    int64_t n = as_int(nv);
    int64_t chunk = as_int(cv);
    lambda_release(nv);
    lambda_release(cv);
    return lambda_arrayi_pmap_chunk(f, n, chunk);
}

/* ---- bundled runtime source: csrc/io.c ---- */

/* ------------------------------------------------------------------ */
/* output                                                              */
/* ------------------------------------------------------------------ */
static char out_buf[65536];
static size_t out_len = 0;
static int data_mode = 0;

static void out_flush(void) {
    if (out_len) {
        fwrite(out_buf, 1, out_len, data_mode ? stderr : stdout);
        out_len = 0;
    }
}

static void out_write(const char *s, size_t n) {
    while (n) {
        size_t room = sizeof(out_buf) - out_len;
        if (room == 0) { out_flush(); room = sizeof(out_buf); }
        size_t take = n < room ? n : room;
        memcpy(out_buf + out_len, s, take);
        out_len += take;
        s += take;
        n -= take;
    }
}

static void out_puts(const char *s) { out_write(s, strlen(s)); }
static void out_ch(char c) { out_write(&c, 1); }

void lambda_enable_binary_stdout(void) {
    out_flush();
    data_mode = 1;
#ifdef _WIN32
    _setmode(_fileno(stdout), _O_BINARY);
#endif
}

static int64_t write_raw(const void *data, size_t n) {
    out_flush();
    if (n && fwrite(data, 1, n, stdout) != n) {
        fail("write failed");
    }
    fflush(stdout);
    return (int64_t)n;
}

int64_t lambda_op_write_bytes(Value *v) {
    if (!v || v->tag != TAG_ARRAYB) fail_type("ArrayB", v);
    return write_raw(v->p, (size_t)v->i);
}

int64_t lambda_op_write_f64s(Value *v) {
    if (!v || v->tag != TAG_ARRAYF) fail_type("ArrayF", v);
    return write_raw(v->p, (size_t)v->i * sizeof(double));
}

int64_t lambda_op_write_i64s(Value *v) {
    if (!v || v->tag != TAG_ARRAYI) fail_type("ArrayI", v);
    return write_raw(v->p, (size_t)v->i * sizeof(int64_t));
}

static void print_string(Value *v, int quoted) {
    const char *s = (const char *)v->p;
    int64_t len = v->i;
    if (!quoted) {
        out_write(s, (size_t)len);
        return;
    }
    out_ch('"');
    for (int64_t k = 0; k < len; k++) {
        unsigned char c = (unsigned char)s[k];
        switch (c) {
        case '\\': out_puts("\\\\"); break;
        case '"': out_puts("\\\""); break;
        case '\n': out_puts("\\n"); break;
        case '\t': out_puts("\\t"); break;
        case '\r': out_puts("\\r"); break;
        default:
            if (c < 32) {
                char tmp[8];
                snprintf(tmp, sizeof(tmp), "\\x%02x", c);
                out_puts(tmp);
            } else {
                out_ch((char)c);
            }
        }
    }
    out_ch('"');
}

static void print_int(int64_t x) {
    char tmp[32];
    int n = snprintf(tmp, sizeof(tmp), "%" PRId64, x);
    out_write(tmp, (size_t)n);
}

int format_double(char *buf, size_t cap, double x) {
    if (isnan(x)) {
        if (cap < 4) return snprintf(buf, cap, "%g", x);
        memcpy(buf, "nan", 4);
        return 3;
    }
    if (isinf(x)) {
        const char *s = x < 0 ? "-inf" : "inf";
        size_t n = strlen(s);
        if (n + 1 > cap) return snprintf(buf, cap, "%g", x);
        memcpy(buf, s, n + 1);
        return (int)n;
    }
    char cand[64];
    int precision;
    for (precision = 1; precision <= 17; precision++) {
        snprintf(cand, sizeof(cand), "%.*e", precision - 1, x);
        if (strtod(cand, NULL) == x) break;
    }
    if (precision > 17) precision = 17;
    const char *p = cand;
    int neg = 0;
    if (*p == '-') { neg = 1; p++; }
    char digits[32];
    size_t nd = 0;
    int exp10 = 0;
    for (; *p && *p != 'e' && *p != 'E'; p++) {
        if (*p == '.' || *p == '+') continue;
        if (nd < sizeof(digits) - 1) digits[nd++] = *p;
    }
    if (*p == 'e' || *p == 'E') exp10 = atoi(p + 1);
    while (nd > 1 && digits[nd - 1] == '0') nd--;
    digits[nd] = 0;
    int decpt = exp10 + 1;
    size_t o = 0;
#define FD_PUT(ch) do { if (o + 1 < cap) buf[o] = (char)(ch); o++; } while (0)
    if (neg) FD_PUT('-');
    if (decpt > -4 && decpt <= 16) {
        if (decpt <= 0) {
            FD_PUT('0'); FD_PUT('.');
            for (int i = 0; i < -decpt; i++) FD_PUT('0');
            for (size_t i = 0; i < nd; i++) FD_PUT(digits[i]);
        } else if ((size_t)decpt >= nd) {
            for (size_t i = 0; i < nd; i++) FD_PUT(digits[i]);
            for (size_t i = nd; i < (size_t)decpt; i++) FD_PUT('0');
            FD_PUT('.'); FD_PUT('0');
        } else {
            for (int i = 0; i < decpt; i++) FD_PUT(digits[i]);
            FD_PUT('.');
            for (size_t i = (size_t)decpt; i < nd; i++) FD_PUT(digits[i]);
        }
    } else {
        FD_PUT(digits[0]);
        if (nd > 1) {
            FD_PUT('.');
            for (size_t i = 1; i < nd; i++) FD_PUT(digits[i]);
        }
        FD_PUT('e');
        int e = decpt - 1;
        FD_PUT(e < 0 ? '-' : '+');
        if (e < 0) e = -e;
        char ebuf[8];
        int en = snprintf(ebuf, sizeof(ebuf), "%d", e);
        if (en < 2) FD_PUT('0');
        for (int i = 0; i < en; i++) FD_PUT(ebuf[i]);
    }
#undef FD_PUT
    if (o + 1 > cap) return snprintf(buf, cap, "%.17g", x);
    buf[o] = 0;
    return (int)o;
}

static void print_double(double x) {
    char tmp[64];
    int n = format_double(tmp, sizeof(tmp), x);
    out_write(tmp, (size_t)n);
}

static void print_value_inner(Value *v, int nested) {
    if (!v) { out_puts("<null>"); return; }
    switch (v->tag) {
    case TAG_INT: print_int(v->i); break;
    case TAG_BOOL: out_puts(v->i ? "true" : "false"); break;
    case TAG_FLOAT: {
        double x;
        memcpy(&x, &v->i, sizeof(double));
        print_double(x);
        break;
    }
    case TAG_STRING: print_string(v, nested); break;
    case TAG_CLOSURE: out_puts("<function>"); break;
    case TAG_NIL: out_puts("[]"); break;
    case TAG_ARRAYF:
    case TAG_ARRAYI:
    case TAG_ARRAYB: {
        char buf[80];
        const char *kind = v->tag == TAG_ARRAYF ? "arrayf"
                         : v->tag == TAG_ARRAYI ? "arrayi" : "arrayb";
        snprintf(buf, sizeof(buf), "[%s %lld]", kind, (long long)v->i);
        out_puts(buf);
        break;
    }
    case TAG_ARRAYG: {
        Value **slots = (Value **)v->p;
        out_ch('[');
        for (int64_t i = 0; i < v->i; i++) {
            if (i) out_puts(", ");
            print_value_inner(slots[i], 1);
        }
        out_ch(']');
        break;
    }
    case TAG_CONS: {
        Value *cur = v;
        out_ch('[');
        int first = 1;
        while (cur && cur->tag == TAG_CONS) {
            if (!first) out_puts(", ");
            first = 0;
            print_value_inner((Value *)(intptr_t)cur->i, 1);
            cur = (Value *)cur->p;
        }
        if (cur && cur->tag != TAG_NIL) {
            out_puts(" . ");
            print_value_inner(cur, 1);
        }
        out_ch(']');
        break;
    }
    default: out_puts("<?>"); break;
    }
}

void lambda_print_ln(Value *v) { print_value_inner(v, 0); out_ch('\n'); }
void lambda_print_i64(int64_t x) { print_int(x); out_ch('\n'); }
void lambda_print_bool(int64_t x) { out_puts(x ? "true\n" : "false\n"); }
void lambda_print_float(double x) { print_double(x); out_ch('\n'); }
void lambda_flush(void) { out_flush(); }

void lambda_stats(void) {
    if (!getenv("LAMBDA_STATS")) return;
    out_flush();
    fprintf(stderr,
            "lambda-stats: value_allocs=%" PRId64 " value_frees=%" PRId64
            " env_allocs=%" PRId64 " env_frees=%" PRId64 " live=%" PRId64
            " immortal=%" PRId64 "\n",
            STAT_LOAD(value_allocs), STAT_LOAD(value_frees),
            STAT_LOAD(env_allocs), STAT_LOAD(env_frees), STAT_LOAD(live_values),
            STAT_LOAD(immortal_values));
}

/* ------------------------------------------------------------------ */
/* File I/O & CLI arguments                                            */
/* ------------------------------------------------------------------ */
static char *read_regular_file(const char *path, size_t *out_len) {
    *out_len = 0;
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
#ifdef _WIN32
    struct _stat st;
    int regular = _fstat(_fileno(f), &st) == 0 && (st.st_mode & _S_IFREG) != 0;
#else
    struct stat st;
    int regular = fstat(fileno(f), &st) == 0 && S_ISREG(st.st_mode);
#endif
    if (!regular) {
        fclose(f);
        return NULL;
    }
    size_t cap = 4096;
    {
        int64_t want = (int64_t)st.st_size;
        if (want > 0 && (uint64_t)want <= (uint64_t)(1u << 20)) cap = (size_t)want;
    }
    char *buf = (char *)xmalloc(cap + 1);
    size_t len = 0;
    for (;;) {
        if (len == cap) {
            if (cap > SIZE_MAX / 2) { free(buf); fclose(f); return NULL; }
            cap *= 2;
            char *nb = (char *)realloc(buf, cap + 1);
            if (!nb) { free(buf); fclose(f); return NULL; }
            buf = nb;
        }
        size_t n = fread(buf + len, 1, cap - len, f);
        len += n;
        if (n == 0) break;
    }
    int read_error = ferror(f);
    if (fclose(f) != 0 || read_error) {
        free(buf);
        return NULL;
    }
    buf[len] = 0;
    *out_len = len;
    return buf;
}

Value *lambda_read_file_bytes_raw(Value *pathv) {
    if (!pathv || pathv->tag != TAG_STRING) fail_type("String", pathv);
    const char *path = (const char *)pathv->p;
    if (memchr(path, 0, (size_t)pathv->i) != NULL) {
        lambda_release(pathv);
        return lambda_arrayb_new(0, 0);
    }
    size_t len = 0;
    char *buf = read_regular_file(path, &len);
    lambda_release(pathv);
    if (!buf) return lambda_arrayb_new(0, 0);
    Value *a = lambda_arrayb_new((int64_t)len, 0);
    if (len) memcpy(a->p, buf, len);
    free(buf);
    return a;
}

Value *lambda_op_read_file_bytes(Value *path) {
    return lambda_read_file_bytes_raw(path);
}

Value *lambda_op_read_file(Value *pathv) {
    if (!pathv || pathv->tag != TAG_STRING) fail_type("String", pathv);
    const char *path = (const char *)pathv->p;
    if (memchr(path, 0, (size_t)pathv->i) != NULL) {
        lambda_release(pathv);
        return lambda_string_new_len("", 0);
    }
    size_t len = 0;
    char *buf = read_regular_file(path, &len);
    lambda_release(pathv);
    if (!buf) return lambda_string_new_len("", 0);
    Value *r = value_alloc(TAG_STRING);
    r->i = (int64_t)len;
    r->p = buf;
    return r;
}

Value *lambda_read_file_io(Value *pathv) {
    if (!pathv || pathv->tag != TAG_STRING) fail_type("String", pathv);
    const char *path = (const char *)pathv->p;
    if (memchr(path, 0, (size_t)pathv->i) != NULL) {
        lambda_release(pathv);
        return lambda_cons(lambda_box_int(1), lambda_cons(lambda_box_int(1), lambda_nil()));
    }
    size_t len = 0;
    char *buf = read_regular_file(path, &len);
    lambda_release(pathv);
    if (!buf) {
        return lambda_cons(lambda_box_int(1), lambda_cons(lambda_box_int(1), lambda_nil()));
    }
    Value *content = lambda_string_new_len(buf, (int64_t)len);
    free(buf);
    return lambda_cons(lambda_box_int(0), lambda_cons(content, lambda_nil()));
}

int64_t lambda_argc = 0;
static char **lambda_argv = NULL;

void lambda_set_args(int64_t argc, char **argv) {
    lambda_argc = argc;
    lambda_argv = argv;
}

int64_t lambda_op_argc(void) {
    return lambda_argc;
}

Value *lambda_op_argc_prim(void) {
    return lambda_box_int(lambda_argc);
}

Value *lambda_op_argv(Value *v) {
    if (!v || v->tag != TAG_INT) fail_type("Int", v);
    int64_t idx = v->i;
    lambda_release(v);
    if (!lambda_argv || idx < 0 || idx >= lambda_argc) {
        return lambda_string_new_len("", 0);
    }
    return lambda_string_new_len(lambda_argv[idx], (int64_t)strlen(lambda_argv[idx]));
}

int64_t lambda_op_write_file(Value *pathv, Value *data) {
    if (!pathv || pathv->tag != TAG_STRING) fail_type("String", pathv);
    if (!data || data->tag != TAG_ARRAYB) fail_type("ArrayB", data);
    if (memchr(pathv->p, 0, (size_t)pathv->i) != NULL) {
        lambda_release(pathv);
        lambda_release(data);
        return -1;
    }
    FILE *f = fopen((const char *)pathv->p, "wb");
    if (!f) {
        lambda_release(pathv);
        lambda_release(data);
        return -1;
    }
    size_t n = fwrite(data->p, 1, (size_t)data->i, f);
    int64_t ok = (n == (size_t)data->i) ? (int64_t)n : -1;
    if (fclose(f) != 0) ok = -1;
    lambda_release(pathv);
    lambda_release(data);
    return ok;
}

/* ------------------------------------------------------------------ */
/* optional terminal input (compiled only with --input)                */
/* ------------------------------------------------------------------ */
static char *read_prompt_line(Value *prompt, size_t *len_out) {
    *len_out = 0;
    if (prompt) {
        if (prompt->tag != TAG_STRING) fail_type("String", prompt);
        out_write((const char *)prompt->p, (size_t)prompt->i);
    }
    lambda_release(prompt);
    out_flush();
    size_t cap = 128, len = 0;
    char *buf = (char *)xmalloc(cap + 1);
    int c = EOF;
    while ((c = fgetc(stdin)) != EOF) {
        if (c == '\n') break;
        if (len == cap) {
            if (cap > SIZE_MAX / 2) {
                free(buf);
                fail("input line is too long");
            }
            cap *= 2;
            char *nb = (char *)realloc(buf, cap + 1);
            if (!nb) {
                free(buf);
                fail("out of memory reading input");
            }
            buf = nb;
        }
        buf[len++] = (char)c;
    }
    if (c == EOF && len == 0) {
        free(buf);
        return NULL;
    }
    while (len > 0 && buf[len - 1] == '\r') len--;
    buf[len] = 0;
    *len_out = len;
    return buf;
}

Value *lambda_op_read_line(Value *prompt) {
    size_t len = 0;
    char *line = read_prompt_line(prompt, &len);
    if (!line) return lambda_string_new_len("", 0);
    Value *r = lambda_string_new_len(line, (int64_t)len);
    free(line);
    return r;
}

Value *lambda_op_read_int(Value *prompt) {
    size_t len = 0;
    char *line = read_prompt_line(prompt, &len);
    if (!line) fail("read-int: end of input");
    char *end = NULL;
    errno = 0;
    long long x = strtoll(line, &end, 10);
    if (errno == ERANGE) {
        free(line);
        fail("read-int: integer out of range");
    }
    while (end && *end && (*end == ' ' || *end == '\t')) end++;
    if (end == line || (end && (size_t)(end - line) != len)) {
        free(line);
        fail("read-int: invalid integer");
    }
    free(line);
    return lambda_box_int((int64_t)x);
}

Value *lambda_op_read_float(Value *prompt) {
    size_t len = 0;
    char *line = read_prompt_line(prompt, &len);
    if (!line) fail("read-float: end of input");
    char *end = NULL;
    double x = strtod(line, &end);
    while (end && *end && (*end == ' ' || *end == '\t')) end++;
    if (end == line || (end && (size_t)(end - line) != len)) {
        free(line);
        fail("read-float: invalid number");
    }
    free(line);
    return lambda_box_float(x);
}

Value *lambda_op_print(Value *v) {
    print_value_inner(v, 0);
    return v;
}

Value *lambda_op_println(Value *v) {
    print_value_inner(v, 0);
    out_ch('\n');
    return v;
}

/* ------------------------------------------------------------------ */
/* State-cycle debugger / profiler                                     */
/* ------------------------------------------------------------------ */
static int64_t g_cycle_count = 0;
static clock_t g_cycle_start = (clock_t)-1;

Value *lambda_cycle(Value *v) {
    if (g_cycle_count == 0) {
        g_cycle_start = clock();
    }
    g_cycle_count++;
    if (getenv("LAMBDA_TRACE")) {
        char buf[64];
        snprintf(buf, sizeof(buf), "cycle %lld: ", (long long)g_cycle_count);
        out_puts(buf);
        print_value_inner(v, 1);
        out_ch('\n');
        out_flush();
    }
    return v;
}

void lambda_profile_report(void) {
    if (!getenv("LAMBDA_PROFILE") || g_cycle_count == 0) {
        return;
    }
    double elapsed = 0.0;
    if (g_cycle_start != (clock_t)-1) {
        elapsed = (double)(clock() - g_cycle_start) / (double)CLOCKS_PER_SEC;
    }
    char buf[128];
    snprintf(buf, sizeof(buf),
             "lambda-profile: cycles=%lld cpu=%.3fs\n",
             (long long)g_cycle_count, elapsed);
    fputs(buf, stderr);
    fflush(stderr);
}

/* ---- bundled runtime source: csrc/signals.c ---- */

/* ------------------------------------------------------------------ */
/* Native stack-overflow diagnostic                                    */
/*                                                                     */
/* A runaway recursion must fail deterministically with exit code 70   */
/* and a one-line diagnostic instead of a raw crash, on every platform */
/* that ships a native executable.  Both implementations install their */
/* handler from the generated program's main (compiler.py emits        */
/* `call void @lambda_stack_guard()`) and from every runtime worker     */
/* thread (pmap.c calls lambda_stack_guard_thread()).                  */
/* ------------------------------------------------------------------ */
#ifndef _WIN32

#include <signal.h>
#include <unistd.h>

/* Alternate signal stack so the SIGSEGV handler can run after the normal
   stack has been exhausted.  Per-thread: each pmap worker that installs the
   guard gets its own stack. */
static _Thread_local char g_altstack[65536];
static _Thread_local uintptr_t g_stack_lo = 0;
static _Thread_local uintptr_t g_stack_hi = 0;

static void lambda_stack_fault(int sig, siginfo_t *info, void *context) {
    (void)sig;
    (void)context;
    uintptr_t addr = (uintptr_t)(info ? info->si_addr : NULL);
    int is_overflow = g_stack_lo != 0 && addr >= g_stack_lo - 4096 && addr < g_stack_hi;
    const char *msg;
    if (is_overflow) {
        msg = "lambda: stack overflow (recursion too deep)\n";
        ssize_t ignored = write(2, msg, strlen(msg));
        (void)ignored;
        _exit(70);
    }
    msg = "lambda: invalid memory access\n";
    ssize_t ignored = write(2, msg, strlen(msg));
    (void)ignored;
    _exit(71);
}

static void lambda_refresh_stack_bounds(void) {
#if defined(__linux__)
    pthread_attr_t attr;
    if (pthread_getattr_np(pthread_self(), &attr) == 0) {
        void *base = NULL;
        size_t size = 0;
        if (pthread_attr_getstack(&attr, &base, &size) == 0 && size > 0) {
            g_stack_lo = (uintptr_t)base;
            g_stack_hi = (uintptr_t)base + size;
        }
        pthread_attr_destroy(&attr);
    }
#endif
}

static void lambda_install_stack_guard(void) {
    lambda_refresh_stack_bounds();
    stack_t ss;
    ss.ss_sp = g_altstack;
    ss.ss_size = sizeof(g_altstack);
    ss.ss_flags = 0;
    if (sigaltstack(&ss, NULL) != 0) return;
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = lambda_stack_fault;
    sa.sa_flags = SA_ONSTACK | SA_SIGINFO;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGSEGV, &sa, NULL);
    sigaction(SIGBUS, &sa, NULL);
}

void lambda_stack_guard(void) {
    lambda_install_stack_guard();
}

void lambda_stack_guard_thread(void) {
    lambda_install_stack_guard();
}

#else /* _WIN32 */

/* Windows delivers a stack overflow as a structured exception.  Vectored
   exception handlers run before SEH frames and, unlike POSIX sigaltstack,
   Windows has no per-handler alternate stack: instead SetThreadStackGuarantee
   reserves committed stack that the handler may use after the guard page is
   hit.  The guarantee is armed per thread (main + every pmap worker), while
   the handler itself is process-wide and installed exactly once. */

#define LAMBDA_WIN_STACK_GUARANTEE (128 * 1024)

static LONG CALLBACK lambda_win_stack_fault(EXCEPTION_POINTERS *info) {
    if (info == NULL || info->ExceptionRecord == NULL ||
        info->ExceptionRecord->ExceptionCode != EXCEPTION_STACK_OVERFLOW) {
        return EXCEPTION_CONTINUE_SEARCH;
    }
    /* Avoid CRT/stdio: after the guard page is hit this must stay simple. */
    static const char msg[] = "lambda: stack overflow (recursion too deep)\n";
    HANDLE err = GetStdHandle(STD_ERROR_HANDLE);
    if (err != NULL && err != INVALID_HANDLE_VALUE) {
        DWORD written = 0;
        WriteFile(err, msg, (DWORD)(sizeof(msg) - 1), &written, NULL);
    }
    ExitProcess(70);
    return EXCEPTION_CONTINUE_SEARCH; /* not reached */
}

static void lambda_win_arm_stack_guarantee(void) {
    ULONG guarantee = LAMBDA_WIN_STACK_GUARANTEE;
    SetThreadStackGuarantee(&guarantee);
}

void lambda_stack_guard(void) {
    static LONG volatile installed = 0;
    lambda_win_arm_stack_guarantee();
    if (InterlockedExchange((LONG volatile *)&installed, 1) == 0) {
        AddVectoredExceptionHandler(1 /* first chance */, lambda_win_stack_fault);
    }
}

/* pmap workers: the process-wide handler is already installed by main, only
   the per-thread stack guarantee needs to be armed. */
void lambda_stack_guard_thread(void) {
    lambda_win_arm_stack_guarantee();
}

#endif /* _WIN32 */

/* ---- bundled runtime source: csrc/gui_win32.c ---- */

#ifdef _WIN32
static unsigned char *g_gui_pixels;
static int g_gui_w, g_gui_h;

static LRESULT CALLBACK lambda_gui_wndproc(HWND hwnd, UINT msg,
                                           WPARAM wp, LPARAM lp) {
    switch (msg) {
    case WM_PAINT: {
        PAINTSTRUCT ps;
        HDC dc = BeginPaint(hwnd, &ps);
        BITMAPINFO bi;
        memset(&bi, 0, sizeof(bi));
        bi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        bi.bmiHeader.biWidth = g_gui_w;
        bi.bmiHeader.biHeight = -g_gui_h;
        bi.bmiHeader.biPlanes = 1;
        bi.bmiHeader.biBitCount = 24;
        bi.bmiHeader.biCompression = BI_RGB;
        StretchDIBits(dc, 0, 0, g_gui_w, g_gui_h, 0, 0, g_gui_w, g_gui_h,
                      g_gui_pixels, &bi, DIB_RGB_COLORS, SRCCOPY);
        EndPaint(hwnd, &ps);
        return 0;
    }
    case WM_KEYDOWN:
        if (wp == VK_ESCAPE) PostQuitMessage(0);
        return 0;
    case WM_DESTROY:
        PostQuitMessage(0);
        return 0;
    default:
        (void)wp; (void)lp;
        return DefWindowProcA(hwnd, msg, wp, lp);
    }
}

void lambda_gui_show_native(Value *pxv, int64_t w, int64_t h) {
    g_gui_pixels = (unsigned char *)pxv->p;
    g_gui_w = (int)w;
    g_gui_h = (int)h;
    WNDCLASSA wc;
    memset(&wc, 0, sizeof(wc));
    wc.lpfnWndProc = lambda_gui_wndproc;
    wc.hInstance = GetModuleHandleA(NULL);
    wc.hCursor = LoadCursor(NULL, IDC_ARROW);
    wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
    wc.lpszClassName = "LambdaGUIWindow";
    if (!RegisterClassA(&wc) && GetLastError() != ERROR_CLASS_ALREADY_EXISTS) {
        fail("GUI: could not register window class");
    }
    RECT r = {0, 0, (LONG)w, (LONG)h};
    AdjustWindowRect(&r, WS_OVERLAPPEDWINDOW, FALSE);
    HWND hwnd = CreateWindowExA(0, "LambdaGUIWindow", "Lambda",
                                WS_OVERLAPPEDWINDOW, CW_USEDEFAULT,
                                CW_USEDEFAULT, r.right - r.left,
                                r.bottom - r.top, NULL, NULL,
                                GetModuleHandleA(NULL), NULL);
    if (!hwnd) fail("GUI: could not create window");
    ShowWindow(hwnd, SW_SHOW);
    UpdateWindow(hwnd);
    MSG msg;
    while (GetMessageA(&msg, NULL, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageA(&msg);
    }
}

#endif /* _WIN32 */

/* This translation unit intentionally defines nothing on non-Windows builds:
   gui_ppm.c only calls lambda_gui_show_native() there when _WIN32 is set, and
   the previous stub symbol was never referenced anywhere. */

/* ---- bundled runtime source: csrc/gui_ppm.c ---- */

static Value *gui_cons_head(Value *v) {
    if (!v || v->tag != TAG_CONS) fail("GUI: malformed value");
    return (Value *)(intptr_t)v->i;
}

static Value *gui_cons_tail(Value *v) {
    if (!v || v->tag != TAG_CONS) fail("GUI: malformed value");
    return (Value *)v->p;
}

static void lambda_gui_show_ppm(Value *pxv, int64_t w, int64_t h, int open_viewer) {
    const char *out = getenv("LAMBDA_GUI_OUT");
    if (!out || !*out) out = "gui.ppm";
    FILE *f = fopen(out, "wb");
    if (!f) fail("GUI: cannot open output PPM");
    fprintf(f, "P6\n%lld %lld\n255\n", (long long)w, (long long)h);
    unsigned char *p = (unsigned char *)pxv->p;
    for (int64_t i = 0; i < w * h; i++) {
        unsigned char bgr[3];
        bgr[0] = p[i * 3 + 2];
        bgr[1] = p[i * 3 + 1];
        bgr[2] = p[i * 3 + 0];
        fwrite(bgr, 1, 3, f);
    }
    fclose(f);
#ifndef _WIN32
    if (open_viewer) {
        pid_t pid = fork();
        if (pid == 0) {
            execlp("xdg-open", "xdg-open", out, (char *)NULL);
            execlp("open", "open", out, (char *)NULL);
            _exit(127);
        }
    }
#else
    (void)open_viewer;
#endif
    fprintf(stderr, "lambda-gui: wrote %s (%lldx%lld)\n", out,
            (long long)w, (long long)h);
    fflush(stderr);
}

void lambda_gui_show(Value *gui) {
    Value *tagv = gui_cons_head(gui);
    Value *rest = gui_cons_tail(gui);
    Value *wv = gui_cons_head(rest);
    rest = gui_cons_tail(rest);
    Value *hv = gui_cons_head(rest);
    rest = gui_cons_tail(rest);
    Value *pxv = gui_cons_head(rest);
    if (tagv->tag != TAG_INT || wv->tag != TAG_INT || hv->tag != TAG_INT
            || pxv->tag != TAG_ARRAYB) {
        fail("GUI: expected (GUI width height pixels) with an ArrayB buffer");
    }
    int64_t w = wv->i, h = hv->i;
    if (w <= 0 || h <= 0) fail("GUI: width and height must be positive");
    const int64_t GUI_MAX_DIM = 16384;
    if (w > GUI_MAX_DIM || h > GUI_MAX_DIM) {
        fail("GUI: width and height must be at most 16384");
    }
    int64_t pixels = 0, bytes = 0;
    if (__builtin_mul_overflow(w, h, &pixels)
            || __builtin_mul_overflow(pixels, (int64_t)3, &bytes)) {
        fail("GUI: width*height*3 overflows");
    }
    if (pxv->i != bytes) fail("GUI: pixel buffer must be width*height*3 bytes");

    const char *headless = getenv("LAMBDA_GUI_HEADLESS");
#ifdef _WIN32
    if (!headless) {
        lambda_gui_show_native(pxv, w, h);
        return;
    }
#endif
    lambda_gui_show_ppm(pxv, w, h, headless == NULL);
}

/* ---- bundled runtime source: csrc/gpu.c ---- */

/* ------------------------------------------------------------------ */
/* Experimental CUDA backend for arrayf-pmap (NVRTC + CUDA Driver API) */
/*                                                                     */
/* Status: experimental, quarantined, and inert unless explicitly      */
/* opted in.  Nothing in here is part of the stable runtime ABI; the   */
/* only public surface is lambda_gpu_arrayf_pmap()/                        */
/* lambda_gpu_arrayf_pmap1(), which always exist and fall back to the  */
/* CPU lambda_arrayf_pmap() path whenever anything is unavailable.     */
/*                                                                     */
/* Two independent gates must both be open for the GPU to be used:     */
/*   1. Build time: the runtime object must be compiled with           */
/*      -DLAMBDA_ENABLE_EXPERIMENTAL_GPU=1.  lambda.py adds that flag  */
/*      when the build runs with LAMBDA_ENABLE_EXPERIMENTAL_GPU=1 in   */
/*      its environment.  Without the define this file compiles to     */
/*      pass-through CPU stubs: no dlopen/LoadLibrary, no atexit, and  */
/*      no CUDA symbol is even referenced by a normal executable.      */
/*   2. Run time: the process environment must contain LAMBDA_GPU=1    */
/*      (set by the user or by Pi for a worker whose pool requested    */
/*      {gpus: 1}).  Without it gpu_init() returns immediately.        */
/*                                                                     */
/* Failure/lifetime contract:                                          */
/*   * Every failed init path calls gpu_shutdown(), which unloads any  */
/*     CUDA module and destroys the single context before closing the  */
/*     nvrtc/CUDA libraries, so a half-initialised backend holds no    */
/*     duplicated or dangling handles.                                 */
/*   * Every NVRTC program is destroyed on all compile/PTX/load        */
/*     failures; a kernel is cached only after its module and entry    */
/*     point were fully created.                                       */
/*   * atexit(gpu_shutdown) is registered exactly once, and only after */
/*     the context exists; gpu_shutdown() is idempotent, so explicit   */
/*     teardown and process exit cannot double-free.                   */
/*   * Device memory allocated for a launch is freed on every launch   */
/*     failure before falling back to the CPU implementation.          */
/*                                                                     */
/* Known limitations (why this stays experimental):                    */
/*   * Only CUDA device 0 is used and the PTX target is fixed at       */
/*     compute_80 (sm_80+); older GPUs fall back to the CPU path.      */
/*   * The kernel cache and driver calls assume a single program       */
/*     thread; the entry points are not meant to be called from pmap   */
/*     workers.  gpu_init()/teardown are single-threaded.              */
/*   * Kernels are compiled lazily and cached for the process lifetime;*/
/*     changing devices/architectures mid-process is unsupported.      */
/*   * Failures are silent by design (CPU fallback); set               */
/*     LAMBDA_GPU_DEBUG=1 to surface a one-line reason on stderr.      */
/* ------------------------------------------------------------------ */
#ifdef LAMBDA_ENABLE_EXPERIMENTAL_GPU

#ifdef _WIN32
#define GPU_LIB_HANDLE HMODULE
#else
#include <dlfcn.h>
#define GPU_LIB_HANDLE void *
#endif

typedef int gpu_result;
typedef void *gpu_program;
typedef int gpu_device;
typedef void *gpu_context;
typedef void *gpu_module;
typedef void *gpu_function;
typedef unsigned long long gpu_ptr;

typedef struct GpuKernel {
    char *source;
    char entry[32];
    gpu_module module;
    gpu_function fn;
    struct GpuKernel *next;
} GpuKernel;

static struct {
    int tried;
    int ok;
    int shutdown_registered;
    GPU_LIB_HANDLE nvrtc_lib;
    GPU_LIB_HANDLE cuda_lib;
    gpu_context ctx;
    GpuKernel *kernels;
    gpu_result (*cuInit)(unsigned int);
    gpu_result (*cuDeviceGet)(gpu_device *, int);
    gpu_result (*cuCtxCreate)(gpu_context *, unsigned int, gpu_device);
    gpu_result (*cuCtxDestroy)(gpu_context);
    gpu_result (*cuCtxSetCurrent)(gpu_context);
    gpu_result (*cuModuleLoadData)(gpu_module *, const void *);
    gpu_result (*cuModuleUnload)(gpu_module);
    gpu_result (*cuModuleGetFunction)(gpu_function *, gpu_module, const char *);
    gpu_result (*cuMemAlloc)(gpu_ptr *, size_t);
    gpu_result (*cuMemFree)(gpu_ptr);
    gpu_result (*cuMemcpyDtoH)(void *, gpu_ptr, size_t);
    gpu_result (*cuMemcpyHtoD)(gpu_ptr, const void *, size_t);
    gpu_result (*cuLaunchKernel)(gpu_function, unsigned, unsigned, unsigned,
                                 unsigned, unsigned, unsigned, unsigned,
                                 void *, void **, void **);
    gpu_result (*cuCtxSynchronize)(void);
} gpu;

typedef gpu_result (*nvrtc_create)(gpu_program *, const char *, const char *,
                                   int, const char **, const char **);
typedef gpu_result (*nvrtc_compile)(gpu_program, int, const char **);
typedef gpu_result (*nvrtc_ptx_size)(gpu_program, size_t *);
typedef gpu_result (*nvrtc_ptx)(gpu_program, char *);
typedef gpu_result (*nvrtc_destroy)(gpu_program *);

/* Print a reason only when the operator asks for it: GPU problems degrade to
   the CPU fallback, so silence is the default behaviour. */
static void gpu_note(const char *what) {
    const char *debug = getenv("LAMBDA_GPU_DEBUG");
    if (debug && strcmp(debug, "1") == 0) {
        fprintf(stderr, "lambda: experimental GPU unavailable: %s\n", what);
        fflush(stderr);
    }
}

static void *gpu_symbol(GPU_LIB_HANDLE lib, const char *name) {
#ifdef _WIN32
    return (void *)GetProcAddress(lib, name);
#else
    return dlsym(lib, name);
#endif
}

static GPU_LIB_HANDLE gpu_open(const char *name) {
#ifdef _WIN32
    return LoadLibraryA(name);
#else
    return dlopen(name, RTLD_NOW | RTLD_LOCAL);
#endif
}

static void gpu_close(GPU_LIB_HANDLE lib) {
    if (!lib) return;
#ifdef _WIN32
    FreeLibrary(lib);
#else
    dlclose(lib);
#endif
}

/* Release every handle exactly once.  Safe to call from both the failure
   paths in gpu_init() and the single atexit registration. */
static void gpu_shutdown(void) {
    GpuKernel *k = gpu.kernels;
    while (k) {
        GpuKernel *next = k->next;
        if (k->module && gpu.cuModuleUnload) {
            gpu.cuModuleUnload(k->module);
        }
        free(k->source);
        free(k);
        k = next;
    }
    gpu.kernels = NULL;
    if (gpu.ctx && gpu.cuCtxDestroy) {
        gpu.cuCtxDestroy(gpu.ctx);
    }
    gpu.ctx = NULL;
    /* Close the libraries last: the CUDA calls above need them loaded. */
    gpu_close(gpu.nvrtc_lib);
    gpu.nvrtc_lib = NULL;
    gpu_close(gpu.cuda_lib);
    gpu.cuda_lib = NULL;
    gpu.ok = 0;
}

static GPU_LIB_HANDLE gpu_open_nvrtc(void) {
    GPU_LIB_HANDLE nv;
    /* Newest first; names are probed rather than version-sniffed so a machine
       with only one CUDA toolkit installed still works. */
    nv = gpu_open("nvrtc64_140_0.dll");
    if (!nv) nv = gpu_open("nvrtc64_130_0.dll");
    if (!nv) nv = gpu_open("nvrtc64_120_0.dll");
    if (!nv) nv = gpu_open("nvrtc64_112_0.dll");
    if (!nv) nv = gpu_open("libnvrtc.so");
    if (!nv) nv = gpu_open("libnvrtc.so.12");
    if (!nv) nv = gpu_open("libnvrtc.so.11");
    return nv;
}

static GPU_LIB_HANDLE gpu_open_cuda(void) {
    GPU_LIB_HANDLE cu = gpu_open("nvcuda.dll");
    if (!cu) cu = gpu_open("libcuda.so.1");
    if (!cu) cu = gpu_open("libcuda.so");
    return cu;
}

/* Create the process-wide CUDA context once.  Returns 1 on success.  On any
   failure all partially-opened handles are released and the backend stays
   permanently disabled for the process. */
static int gpu_init(void) {
    if (gpu.tried) return gpu.ok;
    gpu.tried = 1;
    const char *src = getenv("LAMBDA_GPU");
    if (!src || strcmp(src, "1") != 0) return 0;
    GPU_LIB_HANDLE nv = gpu_open_nvrtc();
    if (!nv) {
        gpu_note("NVRTC library not found");
        return 0;
    }
    GPU_LIB_HANDLE cu = gpu_open_cuda();
    if (!cu) {
        gpu_close(nv);
        gpu_note("CUDA driver library not found");
        return 0;
    }
    gpu.nvrtc_lib = nv;
    gpu.cuda_lib = cu;
#define GPU_LOAD(field, lib, name) \
    gpu.field = (void *)gpu_symbol(lib, name); \
    if (!gpu.field) { gpu_note("missing CUDA symbol " name); goto fail; }
    GPU_LOAD(cuInit, cu, "cuInit");
    GPU_LOAD(cuDeviceGet, cu, "cuDeviceGet");
    gpu.cuCtxCreate = (void *)gpu_symbol(cu, "cuCtxCreate_v2");
    if (!gpu.cuCtxCreate) gpu.cuCtxCreate = (void *)gpu_symbol(cu, "cuCtxCreate");
    if (!gpu.cuCtxCreate) { gpu_note("missing CUDA symbol cuCtxCreate"); goto fail; }
    gpu.cuCtxDestroy = (void *)gpu_symbol(cu, "cuCtxDestroy_v2");
    if (!gpu.cuCtxDestroy) gpu.cuCtxDestroy = (void *)gpu_symbol(cu, "cuCtxDestroy");
    if (!gpu.cuCtxDestroy) { gpu_note("missing CUDA symbol cuCtxDestroy"); goto fail; }
    GPU_LOAD(cuCtxSetCurrent, cu, "cuCtxSetCurrent");
    GPU_LOAD(cuModuleLoadData, cu, "cuModuleLoadData");
    GPU_LOAD(cuModuleUnload, cu, "cuModuleUnload");
    GPU_LOAD(cuModuleGetFunction, cu, "cuModuleGetFunction");
    GPU_LOAD(cuMemAlloc, cu, "cuMemAlloc_v2");
    GPU_LOAD(cuMemFree, cu, "cuMemFree_v2");
    GPU_LOAD(cuMemcpyDtoH, cu, "cuMemcpyDtoH_v2");
    GPU_LOAD(cuMemcpyHtoD, cu, "cuMemcpyHtoD_v2");
    GPU_LOAD(cuLaunchKernel, cu, "cuLaunchKernel");
    GPU_LOAD(cuCtxSynchronize, cu, "cuCtxSynchronize");
#undef GPU_LOAD
    gpu_device dev;
    if (gpu.cuInit(0) != 0 || gpu.cuDeviceGet(&dev, 0) != 0) {
        gpu_note("no usable CUDA device");
        goto fail;
    }
    if (gpu.cuCtxCreate(&gpu.ctx, 0, dev) != 0) {
        gpu_note("cuCtxCreate failed");
        goto fail;
    }
    if (gpu.cuCtxSetCurrent(gpu.ctx) != 0) {
        gpu_note("cuCtxSetCurrent failed");
        goto fail;
    }
    if (!gpu.shutdown_registered) {
        gpu.shutdown_registered = 1;
        atexit(gpu_shutdown);
    }
    gpu.ok = 1;
    return 1;

fail:
    gpu_shutdown();
    return 0;
}

/* Return the cached kernel for (source, entry), compiling and loading it on
   first use.  Every failure path destroys the NVRTC program and frees the
   temporary PTX buffer; successful kernels own exactly one module handle and
   are released by gpu_shutdown(). */
static GpuKernel *gpu_kernel_named(const char *source, const char *entry) {
    for (GpuKernel *k = gpu.kernels; k; k = k->next) {
        if (strcmp(k->source, source) == 0 && strcmp(k->entry, entry) == 0) return k;
    }
    GPU_LIB_HANDLE nv = gpu.nvrtc_lib;
    if (!nv) return NULL;
    nvrtc_create create = (nvrtc_create)gpu_symbol(nv, "nvrtcCreateProgram");
    nvrtc_compile compile = (nvrtc_compile)gpu_symbol(nv, "nvrtcCompileProgram");
    nvrtc_ptx_size ptx_size = (nvrtc_ptx_size)gpu_symbol(nv, "nvrtcGetPTXSize");
    nvrtc_ptx ptx_get = (nvrtc_ptx)gpu_symbol(nv, "nvrtcGetPTX");
    nvrtc_destroy destroy = (nvrtc_destroy)gpu_symbol(nv, "nvrtcDestroyProgram");
    /* Without the destroy entry point a failed compile would leak the NVRTC
       program, so treat it as required rather than optional. */
    if (!create || !compile || !ptx_size || !ptx_get || !destroy) {
        gpu_note("missing NVRTC symbol");
        return NULL;
    }
    gpu_program prog = NULL;
    if (create(&prog, source, "lambda_pmap.cu", 0, NULL, NULL) != 0) {
        gpu_note("nvrtcCreateProgram failed");
        return NULL;
    }
    const char *opts[] = {"--gpu-architecture=compute_80", "--std=c++14"};
    if (compile(prog, 2, opts) != 0) {
        destroy(&prog);
        gpu_note("kernel does not compile for compute_80");
        return NULL;
    }
    size_t n = 0;
    if (ptx_size(prog, &n) != 0 || n < 2) {
        destroy(&prog);
        gpu_note("nvrtcGetPTXSize failed");
        return NULL;
    }
    char *ptx = (char *)malloc(n);
    if (!ptx) {
        destroy(&prog);
        return NULL;
    }
    if (ptx_get(prog, ptx) != 0) {
        free(ptx);
        destroy(&prog);
        gpu_note("nvrtcGetPTX failed");
        return NULL;
    }
    destroy(&prog);

    GpuKernel *k = (GpuKernel *)xmalloc(sizeof(GpuKernel));
    k->source = (char *)xmalloc(strlen(source) + 1);
    memcpy(k->source, source, strlen(source) + 1);
    strncpy(k->entry, entry, sizeof(k->entry) - 1);
    k->entry[sizeof(k->entry) - 1] = 0;
    k->module = NULL;
    k->fn = NULL;
    if (gpu.cuModuleLoadData(&k->module, ptx) != 0 ||
        gpu.cuModuleGetFunction(&k->fn, k->module, entry) != 0) {
        if (k->module) gpu.cuModuleUnload(k->module);
        free(k->source);
        free(k);
        free(ptx);
        gpu_note("cuModuleLoadData/cuModuleGetFunction failed");
        return NULL;
    }
    free(ptx);
    k->next = gpu.kernels;
    gpu.kernels = k;
    return k;
}

/* Bind the backend context to the calling thread; the entry points are not
   expected on pmap workers, but this keeps a stray call correct. */
static int gpu_make_current(void) {
    return gpu.cuCtxSetCurrent && gpu.cuCtxSetCurrent(gpu.ctx) == 0;
}

/* Number of launch blocks, or 0 when the request exceeds CUDA's grid limit
   (in which case the caller uses the CPU implementation). */
static int gpu_block_count(int64_t n, unsigned threads, unsigned *out) {
    if (n <= 0) return 0;
    if ((uint64_t)n > (uint64_t)(SIZE_MAX / sizeof(double))) return 0;
    unsigned long long blocks =
        ((unsigned long long)n + threads - 1ULL) / threads;
    if (blocks == 0 || blocks > 0x7fffffffULL) return 0;
    *out = (unsigned)blocks;
    return 1;
}

Value *lambda_gpu_arrayf_pmap(Value *f, int64_t n, const char *source) {
    if (n < 1000000 || !source || !gpu_init()) return lambda_arrayf_pmap(f, n);
    unsigned blocks = 0;
    if (!gpu_block_count(n, 256, &blocks)) return lambda_arrayf_pmap(f, n);
    GpuKernel *k = gpu_kernel_named(source, "pmap");
    if (!k || !k->fn) return lambda_arrayf_pmap(f, n);
    if (!gpu_make_current()) {
        gpu_note("CUDA context not usable on this thread");
        return lambda_arrayf_pmap(f, n);
    }
    size_t bytes = sizeof(double) * (size_t)n;
    Value *out = lambda_arrayf_new(n, 0.0);
    gpu_ptr dout = 0;
    if (gpu.cuMemAlloc(&dout, bytes) != 0) {
        lambda_release(out);
        gpu_note("cuMemAlloc failed");
        return lambda_arrayf_pmap(f, n);
    }
    long long nn = (long long)n;
    void *args[] = {&dout, &nn};
    gpu_result rc = gpu.cuLaunchKernel(k->fn, blocks, 1, 1, 256, 1, 1,
                                       0, NULL, args, NULL);
    if (rc == 0) rc = gpu.cuCtxSynchronize();
    if (rc == 0) rc = gpu.cuMemcpyDtoH(out->p, dout, bytes);
    gpu.cuMemFree(dout);
    if (rc != 0) {
        lambda_release(out);
        gpu_note("kernel launch failed");
        return lambda_arrayf_pmap(f, n);
    }
    lambda_release(f);
    return out;
}

Value *lambda_gpu_arrayf_pmap1(Value *f, int64_t n, const char *source,
                                  Value *in0) {
    if (n < 100000 || !source || !in0 || in0->tag != TAG_ARRAYF ||
        in0->i < n || in0->p == NULL || !gpu_init()) {
        return lambda_arrayf_pmap(f, n);
    }
    unsigned blocks = 0;
    if (!gpu_block_count(n, 256, &blocks)) return lambda_arrayf_pmap(f, n);
    GpuKernel *k = gpu_kernel_named(source, "pmap");
    if (!k || !k->fn) return lambda_arrayf_pmap(f, n);
    if (!gpu_make_current()) {
        gpu_note("CUDA context not usable on this thread");
        return lambda_arrayf_pmap(f, n);
    }
    size_t bytes = sizeof(double) * (size_t)n;
    gpu_ptr din = 0, dout = 0;
    if (gpu.cuMemAlloc(&din, bytes) != 0) {
        gpu_note("cuMemAlloc failed");
        return lambda_arrayf_pmap(f, n);
    }
    if (gpu.cuMemAlloc(&dout, bytes) != 0) {
        gpu.cuMemFree(din);
        gpu_note("cuMemAlloc failed");
        return lambda_arrayf_pmap(f, n);
    }
    gpu_result rc = gpu.cuMemcpyHtoD(din, in0->p, bytes);
    if (rc != 0) {
        gpu.cuMemFree(din);
        gpu.cuMemFree(dout);
        gpu_note("cuMemcpyHtoD failed");
        return lambda_arrayf_pmap(f, n);
    }
    Value *out = lambda_arrayf_new(n, 0.0);
    long long nn = (long long)n;
    void *args[] = {&dout, &din, &nn};
    rc = gpu.cuLaunchKernel(k->fn, blocks, 1, 1, 256, 1, 1, 0, NULL, args, NULL);
    if (rc == 0) rc = gpu.cuCtxSynchronize();
    if (rc == 0) rc = gpu.cuMemcpyDtoH(out->p, dout, bytes);
    gpu.cuMemFree(din);
    gpu.cuMemFree(dout);
    if (rc != 0) {
        lambda_release(out);
        gpu_note("kernel launch failed");
        return lambda_arrayf_pmap(f, n);
    }
    lambda_release(f);
    return out;
}

#else /* !LAMBDA_ENABLE_EXPERIMENTAL_GPU */

/* Normal builds compile only these pass-through stubs, so generated IR that
   mentions the GPU entry points still links and runs on the CPU path.  They
   deliberately do not reference any CUDA/dynamic-loading symbol. */
Value *lambda_gpu_arrayf_pmap(Value *f, int64_t n, const char *source) {
    (void)source;
    return lambda_arrayf_pmap(f, n);
}

Value *lambda_gpu_arrayf_pmap1(Value *f, int64_t n, const char *source,
                                  Value *in0) {
    (void)source;
    (void)in0;
    return lambda_arrayf_pmap(f, n);
}

#endif /* LAMBDA_ENABLE_EXPERIMENTAL_GPU */
