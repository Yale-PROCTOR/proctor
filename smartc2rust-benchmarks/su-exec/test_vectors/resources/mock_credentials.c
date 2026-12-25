#include <errno.h>
#include <grp.h>
#include <stdio.h>
#include <unistd.h>

/* Record the requested credentials on fd 9 before exec replaces the process. */
int setgroups(size_t count, const gid_t *groups)
{
    dprintf(9, "setgroups");
    for (size_t i = 0; i < count; i++)
        dprintf(9, " %u", groups[i]);
    dprintf(9, "\n");
    return 0;
}

int setgid(gid_t gid)
{
    dprintf(9, "setgid %u\n", gid);
    return 0;
}

int setuid(uid_t uid)
{
    dprintf(9, "setuid %u\n", uid);
    if (uid == (uid_t)-1) {
        errno = EINVAL;
        return -1;
    }
    return 0;
}
