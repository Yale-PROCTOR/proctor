cmake_minimum_required(VERSION 3.10)
project(truncate C)

# C sources from C2SaferRust e8d5c3a.
add_executable(truncate
    c-ctype.c
    c-strcasecmp.c
    c32isprint.c
    close-stream.c
    closeout.c
    exitfail.c
    fclose.c
    fflush.c
    fseeko.c
    hard-locale.c
    ialloc.c
    localcharset.c
    mbrtoc32.c
    mbszero.c
    progname.c
    propername-lite.c
    quotearg.c
    setlocale_null-unlocked.c
    setlocale_null.c
    truncate.c
    version-etc-fsf.c
    version-etc.c
    version.c
    xalloc-die.c
    xdectoimax.c
    xmalloc.c
    xstrtoimax.c
)
target_include_directories(truncate PRIVATE compat include)
