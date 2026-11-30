#include "Scheduler.h"
#include "SoundFontSynth.h"
#include <algorithm>
#include <cmath>

Scheduler::Scheduler() {
    clockMs.store((juce::int64)juce::Time::currentTimeMillis(), std::memory_order_release);
}

void Scheduler::setSampleRate(double sr) {
    sampleRate = juce::jmax(8000.0, sr);
}

void Scheduler::setTempo(double newBpm) {
    bpm.store(juce::jlimit(40.0, 240.0, newBpm), std::memory_order_release);
}

void Scheduler::applyBeatPhaseCorrectionMs(int phaseMs) {
    const juce::ScopedLock sl(lock);
    phaseOffsetMs = juce::jlimit(-250, 250, phaseMs);
}

void Scheduler::setDensity(float d) {
    density.store(juce::jlimit(0.0f, 1.0f, d), std::memory_order_release);
}

void Scheduler::setTrackMuted(const juce::String& instrument, bool muted) {
    const juce::ScopedLock sl(lock);
    const auto k = instrument.trim().toLowerCase();
    if (k == "bass") muteBass = muted;
    else if (k == "drums") muteDrums = muted;
    else if (k == "chords") muteChords = muted;
}

bool Scheduler::isTrackMuted(const juce::String& instrument) const {
    const juce::ScopedLock sl(lock);
    const auto k = instrument.trim().toLowerCase();
    if (k == "bass") return muteBass;
    if (k == "drums") return muteDrums;
    if (k == "chords") return muteChords;
    return false;
}

int Scheduler::channelForInstrument(const juce::String& inst) const {
    if (inst == "drums") return 9;
    if (inst == "bass") return 1;
    return 2;
}

void Scheduler::startMetronome() {
    const int64_t now = (int64_t)juce::Time::currentTimeMillis();
    {
        const juce::ScopedLock sl(lock);
        lookaheadBuffer.clear();
        scheduledNotes.clear();
        phaseOffsetMs = 0;
    }
    clockMs.store(now, std::memory_order_release);
    nextClickMs = now;
    activeClickOffMs = -1;
    running.store(true, std::memory_order_release);
}

void Scheduler::stopMetronome() {
    running.store(false, std::memory_order_release);
    const juce::ScopedLock sl(lock);
    lookaheadBuffer.clear();
    scheduledNotes.clear();
}

int64_t Scheduler::getBufferedUntilMs() const {
    const juce::ScopedLock sl(lock);
    int64_t maxUntil = clockMs.load(std::memory_order_acquire);
    for (const auto& w : lookaheadBuffer) {
        if (w.validUntilMs > maxUntil) maxUntil = w.validUntilMs;
    }
    return maxUntil;
}

void Scheduler::enqueueAccompanimentWindows(const std::vector<ScheduledAccompanimentWindow>& wins) {
    if (wins.empty()) return;
    const double beatMs = 60000.0 / bpm.load(std::memory_order_acquire);
    const int64_t barMs = (int64_t)(beatMs * 4.0);
    const int64_t now = clockMs.load(std::memory_order_acquire);
    const float dens = density.load(std::memory_order_acquire);

    const juce::ScopedLock sl(lock);
    for (const auto& w : wins) {
        if (w.validFromMs < now) continue;
        if (w.validFromMs > now + barMs * 4) continue;
        lookaheadBuffer.push_back(w);
        for (const auto& tr : w.tracks) {
            const int ch = channelForInstrument(tr.instrument);
            for (size_t i = 0; i < tr.notes.size(); ++i) {
                const auto& n = tr.notes[i];
                if (n.onsetMs < w.validFromMs) continue;
                if (tr.instrument == "drums" && n.pitch == 42 && dens < 0.35f) continue;
                NoteJob job;
                job.channel = ch;
                job.pitch = juce::jlimit(0, 127, n.pitch);
                job.onsetMs = n.onsetMs;
                job.offMs = n.onsetMs + juce::jmax(40, n.durMs);
                job.velocity = juce::jlimit(0.05f, 1.0f, n.velocity * (0.4f + 0.6f * dens));
                scheduledNotes.push_back(job);
            }
        }
    }
}

void Scheduler::processBlockStereo(float* left, float* right, int numSamples, SoundFontSynth& synth) {
    if (!running.load(std::memory_order_acquire)) {
        if (left) synth.renderSlice(left, right, 0, numSamples);
        return;
    }
    const double blockMs = (double)numSamples * 1000.0 / sampleRate;
    const double beatMs = 60000.0 / bpm.load(std::memory_order_acquire);
    const int64_t barMs = (int64_t)(beatMs * 4.0);

    int64_t corr = 0;
    {
        const juce::ScopedLock sl(lock);
        corr = phaseOffsetMs;
        phaseOffsetMs = 0;
    }

    const int64_t startMs = clockMs.load(std::memory_order_acquire) + corr;
    const int64_t endMs = startMs + (int64_t)std::llround(blockMs);
    clockMs.store(endMs, std::memory_order_release);

    if (activeClickOffMs >= 0 && startMs >= activeClickOffMs) {
        synth.noteOff(9, 76);
        activeClickOffMs = -1;
    }
    if (startMs >= nextClickMs) {
        synth.noteOff(9, 76);
        synth.noteOn(9, 76, 0.55f);
        activeClickOffMs = nextClickMs + 45;
        while (nextClickMs <= startMs) {
            nextClickMs += (int64_t)std::llround(beatMs);
        }
    }

    const juce::ScopedLock sl(lock);
    lookaheadBuffer.erase(
        std::remove_if(lookaheadBuffer.begin(), lookaheadBuffer.end(),
                       [startMs](const ScheduledAccompanimentWindow& w) { return w.validUntilMs < startMs; }),
        lookaheadBuffer.end());

    for (auto& job : scheduledNotes) {
        if (!job.started && startMs >= job.onsetMs && (startMs - job.onsetMs) < barMs) {
            bool muted = (job.channel == 1 && muteBass) || (job.channel == 9 && muteDrums) || (job.channel == 2 && muteChords);
            if (!muted) {
                synth.noteOn(job.channel, job.pitch, job.velocity);
            }
            job.started = true;
        }
        if (job.started && !job.finished && startMs >= job.offMs) {
            synth.noteOff(job.channel, job.pitch);
            job.finished = true;
        }
    }
    scheduledNotes.erase(
        std::remove_if(scheduledNotes.begin(), scheduledNotes.end(),
                       [](const NoteJob& j) { return j.finished; }),
        scheduledNotes.end());

    if (left) synth.renderSlice(left, right, 0, numSamples);
}
