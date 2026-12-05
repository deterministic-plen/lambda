#include "runtime.h"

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
