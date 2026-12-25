cmake_minimum_required(VERSION 3.10)
project(genann C)

# C sources from C2SaferRust e8d5c3a.
add_executable(genann genann.c test.c)
target_link_libraries(genann PRIVATE m)
