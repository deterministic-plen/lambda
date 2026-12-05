#include "runtime.h"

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
