cmake_minimum_required(VERSION 3.10)
project(c4 C)

add_executable(c4 c4.c)
target_compile_options(c4 PRIVATE -ffreestanding -O2 -Wno-main -Wno-format -Wno-parentheses)
