cmake_minimum_required(VERSION 3.10)
project(mcrcon C)

add_executable(mcrcon mcrcon.c)
target_compile_options(mcrcon PRIVATE -std=gnu99 -Os -fstack-protector-strong)
