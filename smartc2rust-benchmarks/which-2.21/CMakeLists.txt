cmake_minimum_required(VERSION 3.10)
project(which C)

add_executable(which
    which.c
    bash.c
    getopt.c
    getopt1.c
    tilde/shell.c
    tilde/tilde.c
)
target_compile_definitions(which PRIVATE HAVE_CONFIG_H)
target_include_directories(which PRIVATE . tilde)
