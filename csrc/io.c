#include "runtime.h"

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
