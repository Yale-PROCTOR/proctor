#include "exit_nomem.h"

#include <stdio.h>
#include <stdlib.h>

void exit_nomem(void) {
    fprintf(stderr, "out of memory\n");
    exit(1);
}
