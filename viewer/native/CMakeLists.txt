cmake_minimum_required(VERSION 4.4.3)
project(ethercat_viewer LANGUAGES C CXX)

if(NOT MSVC OR NOT WIN32 OR NOT CMAKE_SIZEOF_VOID_P EQUAL 8)
  message(FATAL_ERROR "Use viewer/native/build.py with MSVC x64 on Windows")
endif()
file(READ "${CMAKE_CURRENT_SOURCE_DIR}/dependencies.json" lock_data)
string(JSON fixed_compiler GET "${lock_data}" toolchain msvc)
string(JSON fixed_tools GET "${lock_data}" toolchain vc_tools)
string(JSON fixed_sdk GET "${lock_data}" toolchain windows_sdk)
string(JSON fixed_vs GET "${lock_data}" toolchain visual_studio)
if(NOT CMAKE_VS_WINDOWS_TARGET_PLATFORM_VERSION STREQUAL fixed_sdk OR NOT CMAKE_VS_VERSION_BUILD_NUMBER STREQUAL fixed_vs)
  message(FATAL_ERROR "Expected Build Tools ${fixed_vs} and Windows SDK ${fixed_sdk}")
endif()
if(NOT CMAKE_CXX_COMPILER_VERSION VERSION_EQUAL fixed_compiler OR NOT CMAKE_C_COMPILER_VERSION VERSION_EQUAL fixed_compiler)
  message(FATAL_ERROR "Expected MSVC ${fixed_compiler} (Build Tools ${fixed_tools}), found ${CMAKE_CXX_COMPILER_VERSION}")
endif()
set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
get_filename_component(viewer_root "${CMAKE_CURRENT_SOURCE_DIR}/../.." ABSOLUTE)
file(TO_NATIVE_PATH "${viewer_root}" viewer_root_windows)
# MSVC assigns names to anonymous namespaces from each source file's path.
# Normalize the checkout prefix so independent checkouts link identical names.
add_compile_options(/utf-8 /Brepro /experimental:deterministic "/pathmap:${viewer_root_windows}=.")
add_link_options(/Brepro)
add_compile_definitions(NOMINMAX _WIN32_WINNT=0x0A00)

set(deps "${CMAKE_BINARY_DIR}/_deps")
set(sdist "${deps}/pysoem-1.1.13")
set(soem "${sdist}/soem")
set(wpcap "${soem}/oshw/win32/wpcap")
set(soem_patch_headers "${deps}/soem-patch-headers")
add_library(soem_fixed STATIC
  ${soem}/osal/win32/osal.c ${soem}/oshw/win32/oshw.c ${soem}/oshw/win32/nicdrv.c
  ${soem}/soem/ethercatbase.c ${soem}/soem/ethercatcoe.c ${soem}/soem/ethercatconfig.c
  ${soem}/soem/ethercatdc.c ${soem}/soem/ethercatfoe.c ${soem}/soem/ethercatmain.c
  ${soem}/soem/ethercatprint.c ${soem}/soem/ethercatsoe.c ${sdist}/src/soem/soem_config.c)
target_include_directories(soem_fixed PUBLIC "${soem_patch_headers}"
  ${wpcap}/Include ${soem}/oshw/win32 ${soem}/osal/win32
  ${soem}/oshw ${soem}/osal ${soem}/soem ${sdist}/src/soem)
target_compile_definitions(soem_fixed PUBLIC WIN32 _CRT_SECURE_NO_WARNINGS EC_VER2 USE_SOEM_CONFIG_H)
target_link_libraries(soem_fixed PUBLIC "${wpcap}/Lib/x64/wpcap.lib" "${wpcap}/Lib/x64/Packet.lib" Ws2_32 Winmm)

add_library(native_support STATIC src/ipc.cpp src/sample.cpp)
target_include_directories(native_support PUBLIC "${soem_patch_headers}" include "${deps}")
target_link_libraries(native_support PRIVATE bcrypt)
add_library(viewer-atomic SHARED src/atomic_exports.cpp)
add_library(native_model STATIC src/module_codec.cpp src/control.cpp)
target_link_libraries(native_model PUBLIC native_support)
add_library(native_hardware STATIC src/hardware.cpp)
target_link_libraries(native_hardware PUBLIC soem_fixed native_model)
add_library(native_engine STATIC src/engine.cpp src/trace.cpp)
target_link_libraries(native_engine PUBLIC native_model)
add_executable(ethercat-core src/main.cpp)
target_link_libraries(ethercat-core PRIVATE native_engine native_hardware)

enable_testing()
add_executable(test_control tests/test_control.cpp)
target_link_libraries(test_control PRIVATE native_model)
add_test(NAME native_control COMMAND test_control)
add_executable(test_hardware tests/test_hardware.cpp)
target_link_libraries(test_hardware PRIVATE native_hardware)
add_test(NAME native_hardware COMMAND test_hardware)
add_executable(test_soem_pdo_trace tests/test_soem_pdo_trace.c)
target_link_libraries(test_soem_pdo_trace PRIVATE soem_fixed)
add_test(NAME native_soem_pdo_trace COMMAND test_soem_pdo_trace)
add_executable(test_engine tests/test_engine.cpp)
target_link_libraries(test_engine PRIVATE native_engine)
add_test(NAME native_engine_model COMMAND test_engine)
add_executable(test_ipc tests/test_ipc.cpp)
target_link_libraries(test_ipc PRIVATE native_support)
add_test(NAME native_ipc COMMAND test_ipc)
add_executable(transport_fixture tests/transport_fixture.cpp)
target_link_libraries(transport_fixture PRIVATE native_support)
find_package(Python3 3.12 EXACT REQUIRED COMPONENTS Interpreter)
add_test(NAME native_transport COMMAND "${CMAKE_COMMAND}" -E env
  "ETHERCAT_VIEWER_TRANSPORT_FIXTURE=$<TARGET_FILE:transport_fixture>"
  "ETHERCAT_VIEWER_ENGINE_FIXTURE=$<TARGET_FILE:test_engine>"
  "ETHERCAT_VIEWER_ATOMIC_DLL=$<TARGET_FILE:viewer-atomic>"
  "${Python3_EXECUTABLE}" -X utf8 -m unittest discover -s tests -p test_native_transport.py)
set_tests_properties(native_transport PROPERTIES WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/../..")
add_test(NAME native_ipc_process COMMAND "${Python3_EXECUTABLE}" -P -X utf8
  "${CMAKE_CURRENT_SOURCE_DIR}/tests/ipc_process.py" "$<TARGET_FILE:test_ipc>" "$<TARGET_FILE:viewer-atomic>")
