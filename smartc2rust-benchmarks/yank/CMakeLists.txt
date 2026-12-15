cmake_minimum_required(VERSION 3.10)
project(yank C)

add_executable(yank yank.c)
target_compile_definitions(yank PRIVATE VERSION=\"1.3.0\" YANKCMD=\"xsel\")
