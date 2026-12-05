#include "runtime.h"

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
