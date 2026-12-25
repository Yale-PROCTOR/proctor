cmake_minimum_required(VERSION 3.12)
project(gnu_time C)

add_compile_definitions(HAVE_CONFIG_H)
include_directories(.)

add_executable(time
    src/time.c
    src/resuse.c
    src/rusage-kb.c
    lib/basename-lgpl.c
    lib/dirname-lgpl.c
    lib/getprogname.c
    lib/localtime-buffer.c
    lib/progname.c
    lib/stripslash.c
    lib/unistd.c
    lib/version-etc.c
    lib/version-etc-fsf.c
)
target_include_directories(time PRIVATE lib src)

add_executable(time-aux tests/time-aux.c)
