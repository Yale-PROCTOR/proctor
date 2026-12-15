cmake_minimum_required(VERSION 3.10)
project(cpkthttp C)

add_executable(cpkthttp server/c/main.c)
target_compile_options(cpkthttp PRIVATE -O2)
