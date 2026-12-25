cmake_minimum_required(VERSION 3.10)
project(head C)

# C sources from C2SaferRust e8d5c3a.
add_executable(head
    binary-io.c
    c-ctype.c
    c-strcasecmp.c
    c32isprint.c
    close-stream.c
    closeout.c
    exitfail.c
    fclose.c
    fflush.c
    fpurge.c
    fseeko.c
    full-read.c
    hard-locale.c
    head.c
    ialloc.c
    localcharset.c
    mbrtoc32.c
    mbszero.c
    offtostr.c
    progname.c
    propername-lite.c
    quotearg.c
    safe-read.c
    setlocale_null-unlocked.c
    setlocale_null.c
    umaxtostr.c
    version-etc-fsf.c
    version-etc.c
    version.c
    xalloc-die.c
    xbinary-io.c
    xdectoumax.c
    xmalloc.c
    xstrtoumax.c
)
target_include_directories(head PRIVATE compat include)
