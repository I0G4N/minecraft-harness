/*
 * prctl_guard: post-execve PR_SET_DUMPABLE=0 constructor for the Pi CLI child.
 *
 * Linux resets dumpable to 1 across execve(2). Preloading this shared object
 * clears dumpable before Node/Pi main() runs so same-UID bash children cannot
 * inspect /proc/<pi>/environ or ptrace Pi. Peer identity on the local model
 * proxy and tool bridge is enforced by the kernel via AF_UNIX SO_PEERCRED.
 */
#include <errno.h>
#include <sys/prctl.h>

__attribute__((constructor))
static void prctl_guard_constructor(void) {
    int saved_errno = errno;
    (void)prctl(PR_SET_DUMPABLE, 0, 0, 0, 0);
    errno = saved_errno;
}
