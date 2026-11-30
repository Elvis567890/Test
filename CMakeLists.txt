cmake_minimum_required(VERSION 3.22)
project(AILiveBand VERSION 0.5.0 LANGUAGES C CXX)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POLICY_VERSION_MINIMUM 3.5)

if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/JUCE/CMakeLists.txt")
  add_subdirectory(JUCE)
endif()

include(FetchContent)
FetchContent_Declare(
  ixwebsocket
  GIT_REPOSITORY https://github.com/machinezone/IXWebSocket.git
  GIT_TAG        v11.4.4
)
set(USE_TLS ON CACHE BOOL "" FORCE)
set(USE_ZLIB OFF CACHE BOOL "" FORCE)
set(USE_TEST OFF CACHE BOOL "" FORCE)
set(USE_WS OFF CACHE BOOL "" FORCE)
set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
FetchContent_MakeAvailable(ixwebsocket)

if(COMMAND juce_add_binary_data)
  juce_add_binary_data(BinaryData SOURCES Source/SoundFont.sf2)
  juce_add_gui_app(AILiveBand
    PRODUCT_NAME "AI Live Band"
    COMPANY_NAME "AILiveBand"
    VERSION "0.5.0"
    MICROPHONE_PERMISSION_ENABLED TRUE
    MICROPHONE_PERMISSION_TEXT "AI Live Band needs microphone access."
  )
  juce_generate_juce_header(AILiveBand)
  target_sources(AILiveBand PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/Source/Main.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/Source/MainComponent.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/Source/Scheduler.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/Source/Arranger.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/Source/SoundFontSynth.cpp
  )
  target_compile_definitions(AILiveBand PRIVATE JUCE_WEB_BROWSER=0 JUCE_USE_CURL=0)
  target_link_libraries(AILiveBand
    PRIVATE BinaryData
      juce::juce_audio_utils juce::juce_audio_devices juce::juce_dsp
      juce::juce_gui_extra juce::juce_events ixwebsocket
    PUBLIC
      juce::juce_recommended_config_flags juce::juce_recommended_warning_flags
  )
endif()
