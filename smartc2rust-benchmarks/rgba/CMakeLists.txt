cmake_minimum_required(VERSION 3.10)
project(rgba_test C)

add_executable(rgba_test src/rgba.c test.c)
target_compile_options(rgba_test PRIVATE -std=c99)
target_include_directories(rgba_test PRIVATE src)
