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
