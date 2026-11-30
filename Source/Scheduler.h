#pragma once
#include <JuceHeader.h>
#include "Arranger.h"
#include <atomic>
#include <cstdint>
#include <vector>

class SoundFontSynth;

class Scheduler {
public:
    Scheduler();
    void setSampleRate(double sr);
    void setTempo(double bpm);
    double getTempo() const { return bpm.load(std::memory_order_acquire); }
    void applyBeatPhaseCorrectionMs(int phaseMs);
    void setDensity(float d);
    float getDensity() const { return density.load(std::memory_order_acquire); }
    void setTrackMuted(const juce::String& instrument, bool muted);
    bool isTrackMuted(const juce::String& instrument) const;
    void startMetronome();
    void stopMetronome();
    bool isRunning() const { return running.load(std::memory_order_acquire); }
    int64_t getClockMs() const { return clockMs.load(std::memory_order_acquire); }
    int64_t getBufferedUntilMs() const;
    void enqueueAccompanimentWindows(const std::vector<ScheduledAccompanimentWindow>& wins);
    void processBlockStereo(float* left, float* right, int numSamples, SoundFontSynth& synth);

private:
    struct NoteJob {
        int channel = 0;
        int pitch = 60;
        int64_t onsetMs = 0;
        int64_t offMs = 0;
        float velocity = 0.8f;
        bool started = false;
        bool finished = false;
    };

    int channelForInstrument(const juce::String& inst) const;

    double sampleRate = 48000.0;
    std::atomic<bool> running { false };
    std::atomic<double> bpm { 120.0 };
    std::atomic<int64_t> clockMs { 0 };
    std::atomic<float> density { 0.7f };
    int64_t nextClickMs = 0;
    int64_t activeClickOffMs = -1;
    int64_t phaseOffsetMs = 0;

    mutable juce::CriticalSection lock;
    std::vector<ScheduledAccompanimentWindow> lookaheadBuffer;
    std::vector<NoteJob> scheduledNotes;
    bool muteBass = false;
    bool muteDrums = false;
    bool muteChords = false;
};
