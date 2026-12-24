cmake_minimum_required(VERSION 3.16)
project(ocgcore_shared LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

set(OCGCORE_DIR "${CMAKE_CURRENT_SOURCE_DIR}/vendor/ygopro-core" CACHE PATH "Path to ygopro-core")
set(LUA_DIR "${CMAKE_CURRENT_SOURCE_DIR}/vendor/lua" CACHE PATH "Path to Lua 5.3 sources")

file(GLOB OCGCORE_SOURCES "${OCGCORE_DIR}/*.cpp")
file(GLOB LUA_SOURCES "${LUA_DIR}/src/*.c")
list(FILTER LUA_SOURCES EXCLUDE REGEX "(lua|luac)\\.c$")

# Compile Lua as C++ to match Fluorohydride/ygopro-core symbol linkage
set_source_files_properties(${LUA_SOURCES} PROPERTIES LANGUAGE CXX)

add_library(ocgcore SHARED ${OCGCORE_SOURCES} ${LUA_SOURCES} bridge_helper.cpp)
target_include_directories(ocgcore PUBLIC "${OCGCORE_DIR}" "${LUA_DIR}/src")
if(WIN32)
  target_compile_definitions(ocgcore PRIVATE OCGCORE_EXPORT_FUNCTIONS)
else()
  target_compile_options(ocgcore PRIVATE -O2 -fPIC)
  target_link_libraries(ocgcore PRIVATE m)
endif()

set_target_properties(ocgcore PROPERTIES
  RUNTIME_OUTPUT_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/bin"
  LIBRARY_OUTPUT_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/bin"
)
