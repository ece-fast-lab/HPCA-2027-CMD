cmake_minimum_required(VERSION 3.16)
project(cmdp_llvm LANGUAGES C CXX)

find_package(LLVM 14 REQUIRED CONFIG)

list(APPEND CMAKE_MODULE_PATH "${LLVM_CMAKE_DIR}")
include(AddLLVM)

add_llvm_pass_plugin(CmdPPass pass/CmdPPass.cpp)
target_include_directories(CmdPPass PRIVATE ${LLVM_INCLUDE_DIRS})
target_compile_definitions(CmdPPass PRIVATE ${LLVM_DEFINITIONS})
target_compile_features(CmdPPass PRIVATE cxx_std_17)

add_library(cmdp_runtime STATIC runtime/cmdp_runtime.cpp)
target_include_directories(cmdp_runtime PUBLIC "${CMAKE_CURRENT_SOURCE_DIR}/include")
target_compile_features(cmdp_runtime PUBLIC cxx_std_17)

enable_testing()
find_package(Python3 COMPONENTS Interpreter REQUIRED)
add_test(
    NAME cmdp_analysis_regressions
    COMMAND
        "${Python3_EXECUTABLE}"
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/run_analysis_tests.py"
        --plugin "$<TARGET_FILE:CmdPPass>"
        --include "${CMAKE_CURRENT_SOURCE_DIR}/include"
        --work-dir "${CMAKE_CURRENT_BINARY_DIR}/analysis-tests")

add_test(
    NAME cmdp_runtime_regressions
    COMMAND
        "${Python3_EXECUTABLE}"
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/run_runtime_tests.py"
        --plugin "$<TARGET_FILE:CmdPPass>"
        --runtime "$<TARGET_FILE:cmdp_runtime>"
        --include "${CMAKE_CURRENT_SOURCE_DIR}/include"
        --work-dir "${CMAKE_CURRENT_BINARY_DIR}/runtime-tests")

if(CMAKE_SYSTEM_PROCESSOR MATCHES "x86_64|AMD64")
    add_test(NAME cmdp_device_regressions
        COMMAND bash "${CMAKE_CURRENT_SOURCE_DIR}/tests/device.sh"
            "$<TARGET_FILE:CmdPPass>" "${CMAKE_CURRENT_BINARY_DIR}/device-tests")
    set_tests_properties(cmdp_device_regressions PROPERTIES SKIP_RETURN_CODE 77)
endif()
