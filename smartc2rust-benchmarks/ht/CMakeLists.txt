cmake_minimum_required(VERSION 3.12)
project(ht C)

add_library(ht_core STATIC ht.c samples/exit_nomem.c)

add_executable(lsearch samples/lsearch.c)
add_executable(bsearch samples/bsearch.c)
add_executable(ht samples/demo.c)
add_executable(dump samples/dump.c)
add_executable(stats samples/stats.c)

foreach(name ht dump stats)
    target_link_libraries(${name} PRIVATE ht_core)
endforeach()
