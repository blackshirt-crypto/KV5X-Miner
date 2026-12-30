
cmake_minimum_required(VERSION 3.16)

project(kv5x_cli VERSION 1.0.4 LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release)
endif()

set(BUILD_SHARED_LIBS OFF CACHE BOOL "Static RandomX" FORCE)
set(ARCH default CACHE STRING "Portable RandomX architecture")

find_package(Threads REQUIRED)
find_package(OpenSSL REQUIRED)
find_package(Boost REQUIRED)
find_package(nlohmann_json REQUIRED)

set(RX_SOURCE "${CMAKE_CURRENT_SOURCE_DIR}/randomx-kv5-v2")

file(STRINGS
    "${RX_SOURCE}/src/configuration.h"
    KV5_RANDOMX_SALT
    REGEX "^#define[ \t]+RANDOMX_ARGON_SALT[ \t]+\"Kvanta5-RandomX-v2\""
)

if(NOT KV5_RANDOMX_SALT)
    message(FATAL_ERROR "Incorrect Kvanta5 RandomX configuration")
endif()

add_subdirectory(
    "${RX_SOURCE}"
    randomx-build
    EXCLUDE_FROM_ALL
)

get_target_property(RANDOMX_TYPE randomx TYPE)

if(NOT RANDOMX_TYPE STREQUAL "STATIC_LIBRARY")
    message(FATAL_ERROR "RandomX must be compiled statically")
endif()

add_executable(kv5x-cli miner.cpp)

target_include_directories(
    kv5x-cli PRIVATE
    "${RX_SOURCE}/src"
    ${Boost_INCLUDE_DIRS}
)

target_link_libraries(
    kv5x-cli PRIVATE
    randomx
    Threads::Threads
    OpenSSL::Crypto
    nlohmann_json::nlohmann_json
)

if(WIN32)
    target_link_libraries(kv5x-cli PRIVATE ws2_32)
endif()

if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_link_options(kv5x-cli PRIVATE -Wl,-z,noexecstack)
endif()

if(CMAKE_CXX_COMPILER_ID MATCHES "GNU|Clang")
    target_compile_options(
        kv5x-cli PRIVATE
        -Wall -Wextra -Wpedantic
    )
endif()

enable_testing()

add_test(
    NAME miner_selftest
    COMMAND kv5x-cli --self-test
)

