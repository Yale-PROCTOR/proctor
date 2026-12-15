#define _GNU_SOURCE
#include <fcntl.h>
#include <unistd.h>

/* Cando2 waits for exit before draining stdout. Allow the full 70,424-byte
 * report to fit in the pipe for the direct invocation. */
__attribute__((constructor)) static void size_output_pipe(void)
{
    if (fcntl(STDOUT_FILENO, F_GETPIPE_SZ) < 70424 &&
        fcntl(STDOUT_FILENO, F_SETPIPE_SZ, 131072) == -1)
        _exit(2);
}
