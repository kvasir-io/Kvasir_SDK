# cmake/probe.cmake alone: two images through target_add_probe_targets, driven by -D cache variables
# (tests/probe_targets/test_probe_targets.py). -DTEST_TOOL=... stands in for uc_log_probe_tool, which a firmware tree
# gets from uc_log's host build as a target that carries its program's path.
cmake_minimum_required(VERSION 3.25)
project(probe_targets NONE)

set(Python3_EXECUTABLE ${TEST_PYTHON})
# what uc_log's CMakeLists.txt sets before the SDK includes probe.cmake
set(UC_LOG_SWD_DEFAULT_KHZ 100000)
include(${KVASIR_SDK_DIR}/cmake/probe.cmake)

if(NOT TEST_NO_TOOL)
    add_custom_target(uc_log_probe_tool)
    set_target_properties(uc_log_probe_tool PROPERTIES HOST_EXECUTABLE_PATH ${TEST_TOOL})
endif()

debug_probe_arguments(arguments "${TEST_DEBUG_PROBE}")
file(WRITE ${CMAKE_BINARY_DIR}/arguments.txt "${arguments}")

set(more)
if(TEST_SWD_SPEED)
    list(APPEND more SWD_SPEED ${TEST_SWD_SPEED})
endif()
if(TEST_DEBUG_KEY_FILE)
    list(APPEND more DEBUG_KEY_FILE ${TEST_DEBUG_KEY_FILE})
endif()
if(TEST_CONNECT_COMMANDS)
    list(APPEND more CONNECT_COMMANDS ${TEST_CONNECT_COMMANDS})
endif()

foreach(image IN ITEMS img_a img_b)
    add_custom_target(${image})
    # what target_add_uc_log_rtt_jlink writes for the image
    file(WRITE ${CMAKE_BINARY_DIR}/${image}.printer_args "--device\n${TEST_MPU}\n--backend\nprobe\n")
    target_add_probe_targets(${image} TARGET_MPU ${TEST_MPU} KVASIR_DEBUG_PROBE "${TEST_DEBUG_PROBE}" ${more})
endforeach()
