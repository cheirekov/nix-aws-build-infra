#define _GNU_SOURCE
#include <errno.h>
#include <sys/syscall.h>
#include <unistd.h>

/* QEMU's GLib can close descriptors in userspace if an older Docker filter
 * hides close_range. Preserve that fallback when the filter reports EPERM.
 * The syscall is still subject to the original container seccomp policy. */
int close_range(unsigned int first, unsigned int last, int flags)
{
    int result = syscall(SYS_close_range, first, last, flags);
    if (result == -1 && errno == EPERM) {
        errno = ENOSYS;
    }
    return result;
}
