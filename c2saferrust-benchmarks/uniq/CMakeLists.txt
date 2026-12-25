cmake_minimum_required(VERSION 3.10)
project(uniq C)

# C sources from C2SaferRust e8d5c3a.
add_executable(uniq
    argmatch.c
    c-ctype.c
    c-strcasecmp.c
    c32isblank.c
    c32isprint.c
    close-stream.c
    closeout.c
    exitfail.c
    fadvise.c
    fclose.c
    fflush.c
    fpurge.c
    freopen-safer.c
    fseeko.c
    hard-locale.c
    ialloc.c
    linebuffer.c
    localcharset.c
    mbrtoc32.c
    mbszero.c
    mcel.c
    memcasecmp.c
    posixver.c
    progname.c
    propername-lite.c
    quotearg.c
    setlocale_null-unlocked.c
    setlocale_null.c
    skipchars.c
    uniq.c
    version-etc-fsf.c
    version-etc.c
    version.c
    xalloc-die.c
    xmalloc.c
    xstrtoimax.c
)
target_include_directories(uniq PRIVATE compat include)
