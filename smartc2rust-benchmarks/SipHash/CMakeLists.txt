cmake_minimum_required(VERSION 3.10)
project(siphash_test C)

add_executable(siphash_test
    siphash.c
    halfsiphash.c
    test.c
    testmain.c
)
target_compile_definitions(siphash_test PRIVATE GETVECTORS)
target_compile_options(siphash_test PRIVATE -std=c99)
