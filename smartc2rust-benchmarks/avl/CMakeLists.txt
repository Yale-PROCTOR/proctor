cmake_minimum_required(VERSION 3.10)
project(avl C)

add_executable(avl avl.c)
target_compile_options(avl PRIVATE -std=c99)
