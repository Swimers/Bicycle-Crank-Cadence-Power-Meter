cmake_minimum_required(VERSION 3.20.0)
list(APPEND BOARD_ROOT ${CMAKE_CURRENT_SOURCE_DIR})
list(APPEND DTS_ROOT ${CMAKE_CURRENT_SOURCE_DIR})
if(NOT DEFINED BOARD)
  set(BOARD bccpm/nrf52832 CACHE STRING "Target board")
endif()

# Match the ANT add-on used by the existing nRF52832 project. Override the
# path through the environment or CMake cache when installed elsewhere.
set(CADENCE_ANT_MODULE_DIR "D:/ncs/ant-v2.1.1/ant" CACHE PATH "sdk-ant v2.1.1 module")
if(DEFINED ENV{CADENCE_ANT_MODULE_DIR})
  set(CADENCE_ANT_MODULE_DIR "$ENV{CADENCE_ANT_MODULE_DIR}" CACHE PATH "sdk-ant v2.1.1 module" FORCE)
endif()
if(NOT EXISTS "${CADENCE_ANT_MODULE_DIR}/zephyr/module.yml")
  message(FATAL_ERROR "ANT add-on missing: set CADENCE_ANT_MODULE_DIR to the sdk-ant v2.1.1 ant directory")
endif()
list(APPEND ZEPHYR_EXTRA_MODULES "${CADENCE_ANT_MODULE_DIR}")
find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
file(STRINGS "${ZEPHYR_NRF_MODULE_DIR}/VERSION" ncs_version LIMIT_COUNT 1)
if(NOT ncs_version STREQUAL "3.2.4")
  message(FATAL_ERROR "This project requires NCS 3.2.4 with sdk-ant v2.1.1")
endif()

project(nRF52832_BCCPM_V1.3.5)

target_include_directories(app PRIVATE src)
target_sources(app PRIVATE
    src/main.c
    src/drivers/ads1220.c
    src/drivers/battery_adc.c
    src/app/power.c
    src/app/board_io.c
    src/app/ble_dfu.c
)

if(CONFIG_BCCPM_STRAIN_ONLY_MODE)
    target_sources(app PRIVATE
        src/app/ble_strain.c
        src/app/strain_acq.c
    )
else()
    target_sources(app PRIVATE
        src/drivers/lsm6dsr.c
        src/app/imu.c
        src/app/bridge_adc.c
    )
endif()
