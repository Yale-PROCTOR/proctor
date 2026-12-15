cmake_minimum_required(VERSION 3.10)
project(httpd C)

add_executable(httpd httpd.c)
target_compile_options(httpd PRIVATE -Wno-implicit-function-declaration)
target_link_libraries(httpd PRIVATE pthread)
