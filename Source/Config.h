#pragma once
#include <JuceHeader.h>

namespace AppRuntimeConfig {
struct Config {
    juce::String wssUrl { "wss://localhost:8765/ws/session" };
    juce::String authToken;
    bool consentGranted { false };
    bool contributeToTraining { false };
    int retentionDays { 7 };
    bool telemetryOptIn { false };
    float density { 0.7f };
};

inline Config loadFromEnvironmentOrDefaults() {
    Config cfg;
    auto envUrl = juce::SystemStats::getEnvironmentVariable("AI_LIVE_BAND_WSS_URL", "");
    if (envUrl.isNotEmpty()) cfg.wssUrl = envUrl.trim();
    auto envTok = juce::SystemStats::getEnvironmentVariable("AI_LIVE_BAND_TOKEN", "");
    if (envTok.isNotEmpty()) cfg.authToken = envTok.trim();
    return cfg;
}
} // namespace AppRuntimeConfig
