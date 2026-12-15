#include <netinet/in.h>
#include <stdlib.h>
#include <sys/socket.h>

/* Hold the port for the lifetime of the direct bind-failure test. */
__attribute__((constructor)) static void occupy_port(void)
{
    struct sockaddr_in addr = {
        .sin_family = AF_INET,
        .sin_port = htons(4000),
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK),
    };
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    int on = 1;
    if (fd < 0 || setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &on, sizeof(on)) ||
        bind(fd, (struct sockaddr *)&addr, sizeof(addr)) || listen(fd, 1))
        _Exit(2);
}
