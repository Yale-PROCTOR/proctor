cmake_minimum_required(VERSION 3.10)
project(cat C)

# C sources from C2SaferRust e8d5c3a.
add_executable(cat
    alignalloc.c
    binary-io.c
    c-ctype.c
    c-strcasecmp.c
    c32isprint.c
    cat.c
    close-stream.c
    closeout.c
    copy-file-range.c
    exitfail.c
    fadvise.c
    fclose.c
    fcntl.c
    fflush.c
    fpurge.c
    fseeko.c
    full-write.c
    hard-locale.c
    ialloc.c
    localcharset.c
    mbrtoc32.c
    mbszero.c
    progname.c
    propername-lite.c
    quotearg.c
    safe-read.c
    safe-write.c
    setlocale_null-unlocked.c
    setlocale_null.c
    stdbit.c
    stdc_leading_zeros.c
    version-etc-fsf.c
    version-etc.c
    version.c
    xalignalloc.c
    xalloc-die.c
    xbinary-io.c
    xmalloc.c
)
target_include_directories(cat PRIVATE compat include)
