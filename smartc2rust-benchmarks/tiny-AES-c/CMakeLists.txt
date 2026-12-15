cmake_minimum_required(VERSION 3.10)
project(aes_test C)

add_executable(aes_test aes.c test.c)
target_compile_definitions(aes_test PRIVATE AES256=1)
target_compile_options(aes_test PRIVATE -Os)
