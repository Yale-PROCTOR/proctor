cmake_minimum_required(VERSION 3.10)
project(mark_sweep C)

add_executable(mark_sweep main.c)
target_compile_options(mark_sweep PRIVATE -std=gnu99)
