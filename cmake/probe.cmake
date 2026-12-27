# The Kvasir-debug-probe side of an image whose board is on one (KVASIR_DEBUG_PROBE, kvasir.cmake): flash_<target> and
# the tree's reset and connect targets, in place of the JLinkExe ones (jlink.cmake). They run uc_log's host tools - the
# printer that serves the target when one answers, else uc_log_probe_tool (uc_log/tools/uc_log_probe_target.py) - with
# the target's <target>.printer_args, which target_add_uc_log_rtt_jlink writes with the probe in it.

# debug_probe_arguments(<out> <value>): the keywords of target_add_uc_log_rtt_jlink that reach the probe a
# KVASIR_DEBUG_PROBE value names - `BACKEND probe` and the one that says where it is. A value that is none of the forms
# stops the configure.
function(debug_probe_arguments out value)
    set(_forms
        "usb (the one on USB), usb:<serial> (on USB, its serial number: 8 hexadecimal digits), net (the only one a search on the network finds), net:<name or serial> (the one a search finds by that), host:<address>[:<port>] (at that address)"
    )
    if(value STREQUAL "usb")
        set(_r BACKEND probe USB_PROBE any)
    elseif(value MATCHES
           "^usb:([0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f])$")
        set(_r BACKEND probe USB_PROBE ${CMAKE_MATCH_1})
    elseif(value STREQUAL "net")
        set(_r BACKEND probe)
    elseif(value MATCHES "^net:(.+)$")
        set(_r BACKEND probe JLINK_PROBE "${CMAKE_MATCH_1}")
    elseif(value MATCHES "^host:([^ ]+)$")
        set(_r BACKEND probe JLINK_IP "${CMAKE_MATCH_1}")
    else()
        message(FATAL_ERROR "KVASIR_DEBUG_PROBE \"${value}\" names no Kvasir debug probe. It is one of: ${_forms}. "
                            "Empty: the board is on a J-Link (JLINK_IP / JLINK_PROBE)")
    endif()
    set(${out}
        "${_r}"
        PARENT_SCOPE)
endfunction()

# target_add_probe_targets(<target> TARGET_MPU <device> KVASIR_DEBUG_PROBE <value> [SWD_SPEED <kHz>] [DEBUG_KEY_FILE
# <file>] [CONNECT_COMMANDS <w4 line>...]): flash_<target> - the image through the printer of rtt_log/<target>, else
# through uc_log_probe_tool with <target>.printer_args (a RAM image is loaded and started: the file says so) - and, with
# the first image, the tree's reset (through a printer of the tree, else the tool) and connect (the tool's attach: the
# probe and the target's ids, nothing on the target changes). reset and connect take the chip and the probe from
# debug_probe.args, written here: no image's files, so a reset is a reset whatever the first image is.
function(target_add_probe_targets target)
    cmake_parse_arguments(PARSE_ARGV 1 A "" "TARGET_MPU;SWD_SPEED;KVASIR_DEBUG_PROBE;DEBUG_KEY_FILE" "CONNECT_COMMANDS")
    if(A_UNPARSED_ARGUMENTS)
        message(FATAL_ERROR "target_add_probe_targets: unknown argument ${A_UNPARSED_ARGUMENTS}")
    endif()
    if(NOT A_TARGET_MPU OR NOT A_KVASIR_DEBUG_PROBE)
        message(FATAL_ERROR "target_add_probe_targets: needs TARGET_MPU and KVASIR_DEBUG_PROBE")
    endif()
    if(NOT TARGET uc_log_probe_tool)
        message(
            FATAL_ERROR
                "KVASIR_DEBUG_PROBE=${A_KVASIR_DEBUG_PROBE}: uc_log's host tools are not part of this tree (UC_LOG_BUILD_PRINTER is "
                "off), and flash_${target}, reset and connect run uc_log_probe_tool")
    endif()
    # in a firmware tree the tool is built in uc_log's host build (cmake_helpers configure_host_build)
    get_target_property(_tool uc_log_probe_tool HOST_EXECUTABLE_PATH)
    if(NOT _tool)
        set(_tool $<TARGET_FILE:uc_log_probe_tool>)
    endif()
    set(_script ${CMAKE_CURRENT_FUNCTION_LIST_DIR}/../uc_log/tools/uc_log_probe_target.py)
    cmake_path(NORMAL_PATH _script)
    set(_run ${Python3_EXECUTABLE} -B ${_script})
    set(_log_root ${CMAKE_CURRENT_BINARY_DIR}/rtt_log)

    add_custom_target(
        flash_${target}
        COMMAND ${_run} flash --log-dir ${_log_root}/${target} --tool ${_tool} --args-file
                ${CMAKE_CURRENT_BINARY_DIR}/${target}.printer_args
        WORKING_DIRECTORY ${CMAKE_CURRENT_BINARY_DIR}
        DEPENDS ${target}
        COMMENT "flash ${target} through the Kvasir probe (${A_KVASIR_DEBUG_PROBE})"
        USES_TERMINAL VERBATIM)
    add_dependencies(flash_${target} uc_log_probe_tool)

    if(TARGET reset)
        return()
    endif()
    if(NOT A_SWD_SPEED)
        if(NOT DEFINED UC_LOG_SWD_DEFAULT_KHZ)
            message(FATAL_ERROR "target_add_probe_targets: no SWD_SPEED and no UC_LOG_SWD_DEFAULT_KHZ (uc_log first)")
        endif()
        set(A_SWD_SPEED ${UC_LOG_SWD_DEFAULT_KHZ})
    endif()
    # the tree's chip and probe as printer arguments, one a line (uc_log_probe_tool --args_file)
    debug_probe_arguments(_where "${A_KVASIR_DEBUG_PROBE}")
    set(_lines --device ${A_TARGET_MPU} --speed ${A_SWD_SPEED})
    cmake_parse_arguments(_w "" "BACKEND;USB_PROBE;JLINK_IP;JLINK_PROBE" "" ${_where})
    if(_w_JLINK_IP)
        list(APPEND _lines --host "${_w_JLINK_IP}")
    endif()
    if(_w_JLINK_PROBE)
        list(APPEND _lines --probe "${_w_JLINK_PROBE}")
    endif()
    list(APPEND _lines --backend probe)
    if(_w_USB_PROBE)
        list(APPEND _lines --usb_probe ${_w_USB_PROBE})
    endif()
    if(A_DEBUG_KEY_FILE)
        list(APPEND _lines --debug_key_file "${A_DEBUG_KEY_FILE}")
    endif()
    foreach(_command IN LISTS A_CONNECT_COMMANDS)
        list(APPEND _lines --pre_reset_command "${_command}")
    endforeach()
    list(JOIN _lines "\n" _text)
    set(_tree_args ${CMAKE_CURRENT_BINARY_DIR}/debug_probe.args)
    file(
        GENERATE
        OUTPUT ${_tree_args}
        CONTENT "${_text}\n")

    add_custom_target(
        reset
        COMMAND ${_run} reset --log-root ${_log_root} --tool ${_tool} --args-file ${_tree_args}
        WORKING_DIRECTORY ${CMAKE_CURRENT_BINARY_DIR}
        COMMENT "reset the target through the Kvasir probe (${A_KVASIR_DEBUG_PROBE})"
        USES_TERMINAL VERBATIM)
    add_custom_target(
        connect
        COMMAND ${_tool} attach --args_file ${_tree_args}
        WORKING_DIRECTORY ${CMAKE_CURRENT_BINARY_DIR}
        COMMENT "attach the target through the Kvasir probe (${A_KVASIR_DEBUG_PROBE})"
        USES_TERMINAL VERBATIM)
    add_dependencies(reset uc_log_probe_tool)
    add_dependencies(connect uc_log_probe_tool)
endfunction()
