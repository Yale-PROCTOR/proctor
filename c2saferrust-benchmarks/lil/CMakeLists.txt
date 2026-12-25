cmake_minimum_required(VERSION 3.10)
project(lil C)

# C sources from C2SaferRust e8d5c3a.
add_executable(lil lil.c main.c)
target_compile_options(lil PRIVATE -std=c99)
target_link_libraries(lil PRIVATE m)
