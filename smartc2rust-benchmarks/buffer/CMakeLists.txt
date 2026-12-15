cmake_minimum_required(VERSION 3.10)
project(buffer_test C)

add_executable(buffer_test buffer.c test.c)
target_compile_options(buffer_test PRIVATE -std=c99)
