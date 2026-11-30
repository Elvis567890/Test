#pragma once
#include <JuceHeader.h>
#include "Config.h"
#include "Arranger.h"
#include "Scheduler.h"
#include "SoundFontSynth.h"
#include <atomic>
#include <cstdint>
#include <memory>
#include <vector>

class MainComponent : public juce::Component,
                      public juce::AudioIODeviceCallback,
                      private juce::Timer {
public:
    MainComponent();
    ~MainComponent() override;

    void paint(juce::Graphics&) override;
    void resized() override;
    void audioDeviceIOCallbackWithContext(const float* const*, int, float* const*, int, int,
        const juce::AudioIODeviceCallbackContext&) override;
    void audioDeviceAboutToStart(juce::AudioIODevice*) override;
    void audioDeviceStopped() override;

private:
    void timerCallback() override;
    void grantConsentAndStart();
    void toggleMute();
    void handleEndTap();
    void startAudioCaptureAndPlayback();
    void stopAudioCaptureAndPlayback();
    void updateConfidenceUi(const MusicalStateMsg& st);
    void drawPianoRoll(juce::Graphics& g, juce::Rectangle<int> bounds);

    AppRuntimeConfig::Config cfg;
    juce::AudioDeviceManager deviceManager;
    SoundFontSynth synth;
    Scheduler scheduler;
    std::unique_ptr<Arranger> arranger;

    juce::String sessionId;
    std::atomic<bool> micConsent { false };
    std::atomic<bool> micLive { false };
    std::atomic<bool> micMuted { false };
    std::atomic<bool> offlineBannerVisible { false };
    int64_t lastEndTapMs { 0 };
    std::vector<int16_t> pcmHopBuffer;

    juce::Label recIndicatorLabel;
    juce::Label statusBannerLabel;
    juce::Label stateSummaryLabel;
    juce::Label styleLabel;
    juce::Label chordLabel;
    juce::Label keyTempoLabel;
    juce::Label telemetryLabel;
    juce::Label attributionLabel;

    juce::TextButton consentButton { "I Consent — Enable Mic" };
    juce::TextButton muteButton { "MUTE" };
    juce::TextButton endButton { "END (Tap 2x)" };
    juce::TextButton deleteSessionButton { "Delete Session Data" };
    juce::TextButton muteBassBtn { "Bass" };
    juce::TextButton muteDrumsBtn { "Drums" };
    juce::TextButton muteChordsBtn { "Chords" };

    juce::ComboBox styleCombo;
    juce::Slider densitySlider;
    juce::ToggleButton trainOptInToggle { "Contribute to training (encrypted)" };
    juce::Slider retentionSlider;
    juce::ToggleButton telemetryToggle { "Anonymized telemetry" };

    double p50LatencyMs { 0.0 };
    double p95LatencyMs { 0.0 };
    int chordCorrectCount { 0 };
    int styleOverrideCount { 0 };
    int activeDisplayPitch { 60 };
};
