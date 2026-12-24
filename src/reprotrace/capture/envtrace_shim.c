/*
 * ReproTrace --trace-env shim, loaded into the traced command with LD_PRELOAD.
 *
 * strace cannot see getenv(): it reads process memory, not the kernel. This library wraps
 * getenv() and secure_getenv() and reports each name as a harmless system call that strace
 * does record:
 *
 *     faccessat(AT_FDCWD, "/.reprotrace-env/<NAME>", F_OK) = -1 ENOENT
 *
 * so every read lands in the trace itself, in order, under the right process, with no
 * second log file. The name "=loaded" ('=' never occurs in a variable name) marks that the
 * shim is active in a process; processes without it were not covered (for example
 * statically linked programs, which ignore LD_PRELOAD).
 *
 * Calls that glibc makes internally (TZ in tzset, LANG and LC_* in setlocale, PATH in
 * execvp) do not go through these symbols and stay invisible; ReproTrace knows this.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <string.h>
#include <sys/syscall.h>
#include <unistd.h>

#define PREFIX "/.reprotrace-env/"

typedef char *(*getenv_fn)(const char *);

static getenv_fn real_getenv;
static getenv_fn real_secure_getenv;
/* Guards against re-entry if dlsym itself reads the environment. */
static __thread int busy;

static void resolve(void)
{
    if (!real_getenv)
        real_getenv = (getenv_fn)dlsym(RTLD_NEXT, "getenv");
    if (!real_secure_getenv)
        real_secure_getenv = (getenv_fn)dlsym(RTLD_NEXT, "secure_getenv");
}

/* '/' and '%' are percent-encoded so the name stays one path component. */
static void report(const char *name)
{
    static const char hex[] = "0123456789ABCDEF";
    char path[512];
    size_t n = sizeof(PREFIX) - 1;
    memcpy(path, PREFIX, n);
    for (const char *p = name; *p && n < sizeof(path) - 4; p++) {
        unsigned char c = (unsigned char)*p;
        if (c == '/' || c == '%') {
            path[n++] = '%';
            path[n++] = hex[c >> 4];
            path[n++] = hex[c & 15];
        } else {
            path[n++] = (char)c;
        }
    }
    path[n] = '\0';
    /* A raw system call: no libc wrapper that might read the environment again. */
    syscall(SYS_faccessat, AT_FDCWD, path, F_OK);
}

__attribute__((constructor)) static void reprotrace_envtrace_loaded(void)
{
    busy = 1;
    resolve();
    busy = 0;
    report("=loaded");
}

static char *wrapped(getenv_fn *real, const char *symbol, const char *name)
{
    if (busy)
        return *real ? (*real)(name) : NULL;
    busy = 1;
    if (!*real)
        *real = (getenv_fn)dlsym(RTLD_NEXT, symbol);
    if (name)
        report(name);
    busy = 0;
    return *real ? (*real)(name) : NULL;
}

char *getenv(const char *name)
{
    return wrapped(&real_getenv, "getenv", name);
}

char *secure_getenv(const char *name)
{
    return wrapped(&real_secure_getenv, "secure_getenv", name);
}
