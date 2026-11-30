#pragma once
#include <JuceHeader.h>
#include <atomic>
#include <cstdint>
#include <memory>
#include <vector>

namespace ix { class WebSocket; }

struct ScheduledMidiNote {
    int pitch = 60;
    int64_t onsetMs = 0;
    int durMs = 200;
    float velocity = 0.8f;
};

struct AccompanimentTrack {
    juce::String instrument;
    std::vector<ScheduledMidiNote> notes;
};

struct ScheduledAccompanimentWindow {
    int64_t validFromMs = 0;
    int64_t validUntilMs = 0;
    std::vector<AccompanimentTrack> tracks;
};

struct MusicalStateMsg {
    juce::String sessionId;
    int64_t tMs = 0;
    double bpm = 120.0;
    float tempoConf = 0.0f;
    int beatPhaseMs = 0;
    juce::String keyTonic = "C";
    juce::String keyMode = "major";
    float keyConf = 0.0f;
    juce::String chordSymbol = "?";
    float chordConf = 0.0f;
    juce::String styleLabel = "unknown";
    float styleConf = 0.0f;
    float energy = 0.0f;
    int64_t phraseBoundaryMs = 0;
};

class Arranger {
public:
    enum class ConnState { Offline, Connecting, Connected };

    Arranger();
    ~Arranger();

    void configure(const juce::String& wssUrl, const juce::String& authToken,
                   const juce::String& sessionId, bool consent,
                   bool contributeToTraining, int retentionDays,
                   const juce::String& preferredStyle, float density, bool telemetryOptIn);
    void startSession();
    void setMuted(bool muted);
    bool isMuted() const { return audioMuted.load(std::memory_order_acquire); }
    void endSession();
    void sendAudioChunk(const int16_t* pcmSamples, int numSamples, int64_t tMs);
    void sendResyncRequest(int64_t tMs, int64_t clientBeatMs, int64_t bufferedUntilMs);

    ConnState getConnState() const { return connState.load(std::memory_order_acquire); }
    juce::String getLastError() const;
    bool consumeMusicalState(MusicalStateMsg& out);
    std::vector<ScheduledAccompanimentWindow> drainAccompaniment();

private:
    void sendJson(const juce::var& obj);
    void handleTextMessage(const std::string& text);

    std::unique_ptr<ix::WebSocket> ws;
    std::atomic<ConnState> connState { ConnState::Offline };
    std::atomic<bool> active { false };
    std::atomic<bool> audioMuted { false };
    std::atomic<int64_t> seqCounter { 0 };
    std::atomic<int64_t> lastRxSeq { 0 };

    juce::String url;
    juce::String token;
    juce::String sid { "00000000-0000-0000-0000-000000000000" };
    bool consentGranted { false };
    bool trainOptIn { false };
    int retentionDays { 7 };
    juce::String stylePref { "auto" };
    float mixDensity { 0.7f };
    bool telemetryOptIn { false };

    mutable juce::CriticalSection lock;
    juce::String lastError;
    bool hasMusicalState { false };
    MusicalStateMsg latestState;
    std::vector<ScheduledAccompanimentWindow> pendingWindows;
};
