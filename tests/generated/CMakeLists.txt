# Code generated from examples/ is compiled with the project warnings, analysed by every gate and
# exercised by hand-written tests. Requires the Python package (pip install -e .).
find_package(Python3 COMPONENTS Interpreter)
set(WIREFORGE_PYTHON_OK FALSE)
if(Python3_Interpreter_FOUND)
  execute_process(
    COMMAND ${CMAKE_COMMAND} -E env PYTHONPATH=${PROJECT_SOURCE_DIR}/codegen
            ${Python3_EXECUTABLE} -c "import ruamel.yaml, jsonschema, referencing"
    RESULT_VARIABLE wireforge_python_result OUTPUT_QUIET ERROR_QUIET)
  if(wireforge_python_result EQUAL 0)
    set(WIREFORGE_PYTHON_OK TRUE)
  endif()
endif()
if(NOT WIREFORGE_PYTHON_OK)
  message(STATUS "WireForge: Python dependencies missing, generated-code tests are skipped")
  return()
endif()

set(WIREFORGE_GENERATED_DIR ${CMAKE_CURRENT_BINARY_DIR}/include)
file(GLOB WIREFORGE_GENERATOR_SOURCES CONFIGURE_DEPENDS ${PROJECT_SOURCE_DIR}/codegen/wireforge/*.py)

# wireforge_generate(<target> <example dir> <project name> <extra outputs...> [PLUGINS <file>])
# Generates the C++ code and the GoogleTest project generated_tests/ of an example.
function(wireforge_generate target example project)
  cmake_parse_arguments(PARSE_ARGV 3 arg "" "PLUGINS" "")
  file(GLOB_RECURSE model_files CONFIGURE_DEPENDS ${PROJECT_SOURCE_DIR}/examples/${example}/*.yaml)
  set(tests_dir ${WIREFORGE_GENERATED_DIR}/${project}/generated_tests)
  set(outputs ${WIREFORGE_GENERATED_DIR}/${project}/model.hpp
              ${WIREFORGE_GENERATED_DIR}/${project}/user_prelude.hpp ${arg_UNPARSED_ARGUMENTS}
              ${tests_dir}/golden_test.cpp ${tests_dir}/message_test.cpp
              ${tests_dir}/interface_test.cpp ${tests_dir}/handlers.hpp
              ${tests_dir}/test_support.hpp ${tests_dir}/wire_support.hpp
              ${tests_dir}/diff_harness.cpp ${tests_dir}/fuzz_target.cpp ${tests_dir}/selftest.cpp
              ${tests_dir}/CMakeLists.txt)
  set(plugins "")
  if(arg_PLUGINS)
    set(plugins --plugins ${arg_PLUGINS})
  endif()
  add_custom_command(
    OUTPUT ${outputs}
    COMMAND ${CMAKE_COMMAND} -E env PYTHONPATH=${PROJECT_SOURCE_DIR}/codegen
            ${Python3_EXECUTABLE} -m wireforge.generate ${PROJECT_SOURCE_DIR}/examples/${example}
            -o ${WIREFORGE_GENERATED_DIR} --tests ${plugins}
    DEPENDS ${model_files} ${WIREFORGE_GENERATOR_SOURCES} ${arg_PLUGINS}
    COMMENT "Generating C++ and tests for ${example}"
    VERBATIM)
  add_custom_target(${target} DEPENDS ${outputs})
endfunction()

set(gen ${WIREFORGE_GENERATED_DIR})
wireforge_generate(generate_basic_telemetry 01_basic_telemetry basic_telemetry
                   ${gen}/basic_telemetry/interfaces/sensor_to_us.hpp)
wireforge_generate(generate_avionics_demo 02_multi_interface_avionics avionics_demo
                   ${gen}/avionics_demo/interfaces/nodeB_to_our.hpp
                   ${gen}/avionics_demo/interfaces/our_to_nodeA.hpp
                   ${gen}/avionics_demo/interfaces/our_to_nodeC.hpp
                   PLUGINS ${PROJECT_SOURCE_DIR}/examples/02_multi_interface_avionics/plugins/vendor_sum.py)
wireforge_generate(generate_edge_cases 03_edge_cases edge_cases
                   ${gen}/edge_cases/interfaces/loopback.hpp)

wireforge_generate(generate_payload_limits ../tests/models/payload_limits payload_limits
                   ${gen}/payload_limits/interfaces/bare.hpp
                   ${gen}/payload_limits/interfaces/uart.hpp
                   ${gen}/payload_limits/interfaces/strict.hpp)

# The generated C code of the same model, with the C test project, in a directory of its own.
set(limits_c_dir ${CMAKE_CURRENT_BINARY_DIR}/include_c)
set(limits_c_sources ${limits_c_dir}/payload_limits/model.c)
foreach(interface uart wide open trimmed strict bare)
  list(APPEND limits_c_sources ${limits_c_dir}/payload_limits/interfaces/${interface}.c)
endforeach()
add_custom_command(
  OUTPUT ${limits_c_sources} ${limits_c_dir}/payload_limits/generated_tests/handlers.hpp
  COMMAND ${CMAKE_COMMAND} -E env PYTHONPATH=${PROJECT_SOURCE_DIR}/codegen
          ${Python3_EXECUTABLE} -m wireforge.generate
          ${PROJECT_SOURCE_DIR}/tests/models/payload_limits -o ${limits_c_dir} --tests --language c
  DEPENDS ${PROJECT_SOURCE_DIR}/tests/models/payload_limits/project.yaml
          ${WIREFORGE_GENERATOR_SOURCES}
  COMMENT "Generating C for payload_limits"
  VERBATIM)

set(WIREFORGE_AVIONICS_INCLUDE ${PROJECT_SOURCE_DIR}/examples/02_multi_interface_avionics/app/include)
set(WIREFORGE_PROFILE_A PLATFORM_A=1 MAX_TRACKS=3 CHANNELS=3 WIREFORGE_PROFILE_platformA)
set(WIREFORGE_PROFILE_B PLATFORM_B=1 MAX_TRACKS=5 CHANNELS=5 WIREFORGE_PROFILE_platformB)

# Every generated header as its own translation unit, analysed like runtime code, per profile.
set(check_dir ${CMAKE_CURRENT_BINARY_DIR}/header_check)
set(check_sources "")
foreach(header basic_telemetry/model.hpp basic_telemetry/interfaces/sensor_to_us.hpp
        avionics_demo/model.hpp avionics_demo/interfaces/nodeB_to_our.hpp
        avionics_demo/interfaces/our_to_nodeA.hpp avionics_demo/interfaces/our_to_nodeC.hpp
        edge_cases/model.hpp edge_cases/interfaces/loopback.hpp)
  string(MAKE_C_IDENTIFIER "${header}" header_id)
  file(CONFIGURE OUTPUT ${check_dir}/${header_id}.cpp CONTENT "#include \"${header}\"\n")
  list(APPEND check_sources ${check_dir}/${header_id}.cpp)
endforeach()
foreach(profile A B)
  set(check wireforge_generated_check_${profile})
  add_library(${check} OBJECT ${check_sources})
  add_dependencies(${check} generate_basic_telemetry generate_avionics_demo generate_edge_cases)
  target_include_directories(${check} PRIVATE ${WIREFORGE_GENERATED_DIR}
                             ${WIREFORGE_AVIONICS_INCLUDE})
  target_compile_definitions(${check} PRIVATE ${WIREFORGE_PROFILE_${profile}})
  target_link_libraries(${check} PRIVATE wireforge::runtime wireforge_warnings
                        wireforge_gcc_analyzer wireforge_instrumentation wireforge_no_exceptions
                        wireforge_everything)
endforeach()

# Framework-free self-tests (golden vectors, decode cases): built without exceptions and RTTI,
# they also run on cross targets (big-endian, 32-bit) under an emulator.
if(WIREFORGE_BUILD_SELFTESTS)
  # wireforge_selftest(<name> <project> <generate target> <definitions...>)
  function(wireforge_selftest name project generator)
    set(tests_dir ${WIREFORGE_GENERATED_DIR}/${project}/generated_tests)
    add_executable(${name} ${tests_dir}/selftest.cpp)
    add_dependencies(${name} ${generator})
    target_include_directories(${name} PRIVATE ${tests_dir} ${WIREFORGE_GENERATED_DIR}
                               ${WIREFORGE_AVIONICS_INCLUDE})
    target_compile_definitions(${name} PRIVATE ${ARGN})
    target_link_libraries(${name} PRIVATE wireforge::runtime wireforge_warnings
                          wireforge_instrumentation wireforge_no_exceptions wireforge_everything)
    add_test(NAME ${name} COMMAND ${name})
  endfunction()
  wireforge_selftest(selftest_basic_telemetry basic_telemetry generate_basic_telemetry)
  wireforge_selftest(selftest_edge_cases edge_cases generate_edge_cases)
  wireforge_selftest(selftest_avionics_a avionics_demo generate_avionics_demo ${WIREFORGE_PROFILE_A})
  wireforge_selftest(selftest_avionics_b avionics_demo generate_avionics_demo ${WIREFORGE_PROFILE_B})
endif()

if(NOT WIREFORGE_BUILD_TESTS)
  return()
endif()

# wireforge_generated_test(<name> <source> <generate target> <definitions...>)
function(wireforge_generated_test name source generator)
  wireforge_add_test(${name} ${source})
  add_dependencies(${name} ${generator})
  target_include_directories(${name} PRIVATE ${WIREFORGE_GENERATED_DIR} ${WIREFORGE_AVIONICS_INCLUDE})
  target_compile_definitions(${name} PRIVATE ${ARGN})
endfunction()

wireforge_generated_test(generated_basic_telemetry_test basic_telemetry_test.cpp
                         generate_basic_telemetry)
wireforge_generated_test(generated_edge_cases_test edge_cases_test.cpp generate_edge_cases)
wireforge_generated_test(generated_avionics_a_test avionics_test.cpp generate_avionics_demo
                         ${WIREFORGE_PROFILE_A} EXPECTED_TRACKS=3)
wireforge_generated_test(generated_avionics_b_test avionics_test.cpp generate_avionics_demo
                         ${WIREFORGE_PROFILE_B} EXPECTED_TRACKS=5)

# The generated GoogleTest project of every example, built with the repository's quality gates.
# The standalone build of these projects (with their coverage target) is
# quality/run_generated_tests.sh.
# wireforge_generated_suite(<name> <project> <generate target> <definitions...>)
function(wireforge_generated_suite name project generator)
  set(tests_dir ${WIREFORGE_GENERATED_DIR}/${project}/generated_tests)
  wireforge_add_test(${name} ${tests_dir}/golden_test.cpp ${tests_dir}/message_test.cpp
                     ${tests_dir}/interface_test.cpp)
  add_dependencies(${name} ${generator})
  target_include_directories(${name} PRIVATE ${tests_dir} ${WIREFORGE_GENERATED_DIR}
                             ${WIREFORGE_AVIONICS_INCLUDE})
  target_compile_definitions(${name} PRIVATE ${ARGN})
  # Differential harness and fuzz target: compiled and analysed here; the harness is run by
  # quality/run_generated_tests.sh and quality/run_fuzz.sh.
  add_executable(${name}_diff ${tests_dir}/diff_harness.cpp)
  add_library(${name}_fuzz OBJECT ${tests_dir}/fuzz_target.cpp)
  # The fuzz target also runs here with deterministic inputs.
  wireforge_add_test(${name}_replay ${PROJECT_SOURCE_DIR}/tests/support/fuzz_replay.cpp
                     $<TARGET_OBJECTS:${name}_fuzz>)
  foreach(target ${name}_diff ${name}_fuzz ${name}_replay)
    add_dependencies(${target} ${generator})
    target_include_directories(${target} PRIVATE ${tests_dir} ${WIREFORGE_GENERATED_DIR}
                               ${WIREFORGE_AVIONICS_INCLUDE})
    target_compile_definitions(${target} PRIVATE ${ARGN})
    target_link_libraries(${target} PRIVATE wireforge::runtime wireforge_warnings
                          wireforge_instrumentation)
  endforeach()
endfunction()

# Runs the differential harness of a suite against the reference codec (random, boundary and stored
# inputs), so that the code of the harness is executed and measured too.
# wireforge_differential_test(<suite> <example dir> <regressions dir> [PROFILE <name>] [PLUGINS <file>])
function(wireforge_differential_test suite example regressions)
  cmake_parse_arguments(PARSE_ARGV 3 arg "" "PROFILE;PLUGINS" "")
  set(options "")
  if(arg_PROFILE)
    list(APPEND options --profile ${arg_PROFILE})
  endif()
  if(arg_PLUGINS)
    list(APPEND options --plugins ${arg_PLUGINS})
  endif()
  # The golden inputs of the project, mutated, are the input of the replay of the fuzz target.
  set(seeds ${CMAKE_CURRENT_BINARY_DIR}/seeds/${suite})
  add_custom_command(
    OUTPUT ${seeds}.done
    COMMAND ${CMAKE_COMMAND} -E env PYTHONPATH=${PROJECT_SOURCE_DIR}/codegen
            ${Python3_EXECUTABLE} -m wireforge.differential
            ${PROJECT_SOURCE_DIR}/examples/${example} --fuzz-seeds ${seeds} ${options}
    COMMAND ${CMAKE_COMMAND} -E touch ${seeds}.done
    DEPENDS ${WIREFORGE_GENERATOR_SOURCES} ${arg_PLUGINS}
    VERBATIM)
  add_custom_target(${suite}_seeds DEPENDS ${seeds}.done)
  add_dependencies(${suite}_replay ${suite}_seeds)
  target_compile_definitions(${suite}_replay PRIVATE WIREFORGE_FUZZ_SEEDS_DIR="${seeds}")
  if(CMAKE_CROSSCOMPILING)
    return() # the harness would have to run under the emulator, which the Python driver cannot do
  endif()
  add_test(NAME ${suite}_differential
           COMMAND ${CMAKE_COMMAND} -E env PYTHONPATH=${PROJECT_SOURCE_DIR}/codegen
                   ${Python3_EXECUTABLE} -m wireforge.differential
                   ${PROJECT_SOURCE_DIR}/examples/${example} --harness $<TARGET_FILE:${suite}_diff>
                   --values 20 --mutations 4 --frames 10
                   --regressions ${PROJECT_SOURCE_DIR}/tests/regressions/${regressions} ${options})
  set_tests_properties(${suite}_differential PROPERTIES TIMEOUT 300)
endfunction()

wireforge_generated_suite(generated_suite_basic_telemetry basic_telemetry generate_basic_telemetry)
wireforge_generated_suite(generated_suite_edge_cases edge_cases generate_edge_cases)
wireforge_generated_suite(generated_suite_avionics_a avionics_demo generate_avionics_demo
                          ${WIREFORGE_PROFILE_A})
wireforge_generated_suite(generated_suite_avionics_b avionics_demo generate_avionics_demo
                          ${WIREFORGE_PROFILE_B})

set(avionics_plugins ${PROJECT_SOURCE_DIR}/examples/02_multi_interface_avionics/plugins/vendor_sum.py)
wireforge_differential_test(generated_suite_basic_telemetry 01_basic_telemetry basic_telemetry/default)
wireforge_differential_test(generated_suite_edge_cases 03_edge_cases edge_cases/default)
wireforge_differential_test(generated_suite_avionics_a 02_multi_interface_avionics avionics_demo/platformA
                            PROFILE platformA PLUGINS ${avionics_plugins})
wireforge_differential_test(generated_suite_avionics_b 02_multi_interface_avionics avionics_demo/platformB
                            PROFILE platformB PLUGINS ${avionics_plugins})

# The length check by message id: the generated C++ and C receivers of one model side by side, and
# both against the reference receiver.
add_library(payload_limits_c STATIC ${limits_c_sources})
target_include_directories(payload_limits_c PUBLIC ${limits_c_dir})
# Checked with the warnings of C code, but not by clang-tidy, which reads its files from the
# compilation database. It would report readability-redundant-casting in the .c file of every
# interface with a checksum: the encoder casts the checksum, already a uint64_t, to uint64_t.
set_target_properties(payload_limits_c PROPERTIES EXPORT_COMPILE_COMMANDS OFF)
target_link_libraries(payload_limits_c PUBLIC wireforge::runtime_c
                      PRIVATE wireforge_c_warnings wireforge_instrumentation)
wireforge_generated_test(payload_limits_test payload_limits_test.cpp generate_payload_limits)
target_link_libraries(payload_limits_test PRIVATE payload_limits_c)
# The C headers have C casts; their warnings are those of C code (payload_limits_c).
target_include_directories(payload_limits_test SYSTEM PRIVATE ${PROJECT_SOURCE_DIR}/runtime/include
                           ${limits_c_dir})
wireforge_generated_suite(generated_suite_payload_limits payload_limits generate_payload_limits)
wireforge_differential_test(generated_suite_payload_limits ../tests/models/payload_limits
                            payload_limits/default)
add_executable(payload_limits_c_harness payload_limits_c_harness.cpp
               ${limits_c_dir}/payload_limits/generated_tests/handlers.hpp)
target_include_directories(payload_limits_c_harness SYSTEM PRIVATE
                           ${PROJECT_SOURCE_DIR}/runtime/include ${limits_c_dir}
                           ${limits_c_dir}/payload_limits/generated_tests)
target_link_libraries(payload_limits_c_harness PRIVATE payload_limits_c GTest::gtest
                      Threads::Threads wireforge_warnings wireforge_instrumentation)
if(NOT CMAKE_CROSSCOMPILING)
  add_test(NAME payload_limits_c_differential
           COMMAND ${CMAKE_COMMAND} -E env PYTHONPATH=${PROJECT_SOURCE_DIR}/codegen
                   ${Python3_EXECUTABLE} -m wireforge.differential
                   ${PROJECT_SOURCE_DIR}/tests/models/payload_limits
                   --harness $<TARGET_FILE:payload_limits_c_harness> --kinds FS --frames 40)
  set_tests_properties(payload_limits_c_differential PROPERTIES TIMEOUT 300)
endif()
