cmake_minimum_required(VERSION 3.10)
project(sds_test C)

add_executable(sds_test sds.c)
target_compile_definitions(sds_test PRIVATE SDS_TEST_MAIN)
target_compile_options(sds_test PRIVATE -std=c99 -O2)
