set(dependencies
    "esp_wifi"
    "esp_netif"
    "esp_event"
    "nvs_flash"
    "esp_timer"
    "esp_system"
    "esp_hw_support"
)

if("${IDF_VERSION_MAJOR}.${IDF_VERSION_MINOR}" VERSION_GREATER_EQUAL "5.3")
    list(APPEND dependencies "esp_driver_gpio")
else()
    list(APPEND dependencies "driver")
endif()

idf_component_register(SRCS "wireless_link.c"
                       INCLUDE_DIRS "include"
                       REQUIRES ${dependencies}
                      )

if(NOT CMAKE_BUILD_EARLY_EXPANSION AND NOT CONFIG_BRIDGE_ROLE_WIRED)
    idf_build_get_property(project_dir PROJECT_DIR)
    idf_build_get_property(python PYTHON)
    execute_process(COMMAND "${python}" "${project_dir}/tools/pair_key.py"
                    RESULT_VARIABLE pair_status)
    if(NOT pair_status EQUAL 0)
        message(FATAL_ERROR "Could not prepare local ESP-NOW pairing material")
    endif()
    target_include_directories(${COMPONENT_LIB} PRIVATE "${project_dir}/.local")
endif()
