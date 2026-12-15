cmake_minimum_required(VERSION 3.10)
project(bst C)

add_executable(bst bst.c)
target_compile_options(bst PRIVATE -std=c99)
