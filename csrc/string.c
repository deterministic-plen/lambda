#include "runtime.h"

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
