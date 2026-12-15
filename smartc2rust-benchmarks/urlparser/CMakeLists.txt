cmake_minimum_required(VERSION 3.10)
project(url_test C)

add_executable(url_test test.c)
target_compile_options(url_test PRIVATE -std=c99)
target_include_directories(url_test PRIVATE .)
