#include "runtime.h"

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
