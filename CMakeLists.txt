# The following five lines of boilerplate have to be in your project's
# CMakeLists in this exact order for cmake to work correctly
cmake_minimum_required(VERSION 3.5)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)

if(${IDF_VERSION_MAJOR} LESS 5)
    message(FATAL_ERROR "ESP-IDF v${IDF_VERSION_MAJOR}.${IDF_VERSION_MINOR} is not supported! "
        "Please use v5.0 or newer.")
endif()

# The full baseline tag plus distance exceeds the app descriptor's 31 bytes.
# Keep the source revision visible on the serial console for every test pair.
if(NOT DEFINED PROJECT_VER)
    git_describe(revision "${CMAKE_CURRENT_SOURCE_DIR}" "--exclude=*" "--abbrev=10")
    if(revision AND NOT revision MATCHES "NOTFOUND")
        set(PROJECT_VER "dap-v2-${revision}")
    else()
        set(PROJECT_VER "dap-v2-local")
    endif()
endif()
project(bridge)
