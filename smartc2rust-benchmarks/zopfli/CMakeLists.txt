cmake_minimum_required(VERSION 3.10)
project(zopfli C)

if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
    set(CMAKE_BUILD_TYPE Release)
endif()

add_executable(zopfli
    src/zopfli/blocksplitter.c
    src/zopfli/cache.c
    src/zopfli/deflate.c
    src/zopfli/gzip_container.c
    src/zopfli/hash.c
    src/zopfli/katajainen.c
    src/zopfli/lz77.c
    src/zopfli/squeeze.c
    src/zopfli/tree.c
    src/zopfli/util.c
    src/zopfli/zlib_container.c
    src/zopfli/zopfli_bin.c
    src/zopfli/zopfli_lib.c
)
target_include_directories(zopfli PRIVATE src/zopfli)
target_link_libraries(zopfli PRIVATE m)
