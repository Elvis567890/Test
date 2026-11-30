#include "MainComponent.h"
#include <cmath>

MainComponent::MainComponent() {
    cfg = AppRuntimeConfig::loadFromEnvironmentOrDefaults();
    sessionId = juce::Uuid().toString();
    micConsent.store(cfg.consentGranted, std::memory_order_release);

    recIndicatorLabel.setText("MIC OFF (CONSENT REQUIRED)", juce::dontSendNotification);
    recIndicatorLabel.setColour(juce::Label::textColourId, juce::Colours::orange);
    recIndicatorLabel.setJustificationType(juce::Justification::centred);
    addAndMakeVisible(recIndicatorLabel);

    statusBannerLabel.setText("Ready", juce::dontSendNotification);
    statusBannerLabel.setColour(juce::Label::textColourId, juce::Colours::cyan);
    statusBannerLabel.setJustificationType(juce::Justification::centred);
    addAndMakeVisible(statusBannerLabel);

    stateSummaryLabel.setText("Grid: 120.0 BPM | Key: C major (?)", juce::dontSendNotification);
    stateSummaryLabel.setColour(juce::Label::textColourId, juce::Colours::white);
    addAndMakeVisible(stateSummaryLabel);

    styleLabel.setText("Style: unknown", juce::dontSendNotification);
    styleLabel.setColour(juce::Label::textColourId, juce::Colours::lightgrey);
    addAndMakeVisible(styleLabel);

    chordLabel.setText("Chord: ?", juce::dontSendNotification);
    chordLabel.setColour(juce::Label::textColourId, juce::Colours::lightgreen);
    addAndMakeVisible(chordLabel);

    keyTempoLabel.setText("Tempo: 120.0 (0%)", juce::dontSendNotification);
    keyTempoLabel.setColour(juce::Label::textColourId, juce::Colours::lightblue);
    addAndMakeVisible(keyTempoLabel);

    telemetryLabel.setText("Telemetry off", juce::dontSendNotification);
    telemetryLabel.setColour(juce::Label::textColourId, juce::Colours::grey);
    addAndMakeVisible(telemetryLabel);

    attributionLabel.setText("Credits: JUCE (GPL/Comm), TinySoundFont (MIT), GeneralUser-GS / SF2, librosa (ISC), onnxruntime (MIT)",
                               juce::dontSendNotification);
    attributionLabel.setColour(juce::Label::textColourId, juce::Colours::grey);
    addAndMakeVisible(attributionLabel);

    consentButton.onClick = [this] { grantConsentAndStart(); };
    addAndMakeVisible(consentButton);

    muteButton.setEnabled(false);
    muteButton.onClick = [this] { toggleMute(); };
    addAndMakeVisible(muteButton);

    endButton.setEnabled(false);
    endButton.onClick = [this] { handleEndTap(); };
    addAndMakeVisible(endButton);

    deleteSessionButton.onClick = [this] {
        if (arranger) arranger->endSession();
        stopAudioCaptureAndPlayback();
        statusBannerLabel.setText("Session data deleted", juce::dontSendNotification);
    };
    addAndMakeVisible(deleteSessionButton);

    for (auto* b : { &muteBassBtn, &muteDrumsBtn, &muteChordsBtn }) {
        b->setClickingTogglesState(true);
        addAndMakeVisible(b);
    }
    muteBassBtn.onClick = [this] { scheduler.setTrackMuted("bass", muteBassBtn.getToggleState()); };
    muteDrumsBtn.onClick = [this] { scheduler.setTrackMuted("drums", muteDrumsBtn.getToggleState()); };
    muteChordsBtn.onClick = [this] { scheduler.setTrackMuted("chords", muteChordsBtn.getToggleState()); };

    styleCombo.addItem("auto", 1);
    styleCombo.addItem("unknown", 2);
    styleCombo.addItem("afrobeat", 3);
    styleCombo.addItem("pop", 4);
    styleCombo.addItem("ballad", 5);
    styleCombo.setSelectedId(1, juce::dontSendNotification);
    styleCombo.onChange = [this] { ++styleOverrideCount; };
    addAndMakeVisible(styleCombo);

    densitySlider.setRange(0.0, 1.0, 0.05);
    densitySlider.setValue((double)cfg.density, juce::dontSendNotification);
    densitySlider.onValueChange = [this] { scheduler.setDensity((float)densitySlider.getValue()); };
    addAndMakeVisible(densitySlider);

    trainOptInToggle.setToggleState(cfg.contributeToTraining, juce::dontSendNotification);
    addAndMakeVisible(trainOptInToggle);

    retentionSlider.setRange(1.0, 30.0, 1.0);
    retentionSlider.setValue((double)cfg.retentionDays, juce::dontSendNotification);
    addAndMakeVisible(retentionSlider);

    telemetryToggle.setToggleState(cfg.telemetryOptIn, juce::dontSendNotification);
    addAndMakeVisible(telemetryToggle);

    setSize(760, 960);
    startTimerHz(25);
}

MainComponent::~MainComponent() {
    stopTimer();
    if (arranger) arranger->endSession();
    stopAudioCaptureAndPlayback();
}

void MainComponent::grantConsentAndStart() {
    if (!juce::RuntimePermissions::isGranted(juce::RuntimePermissions::recordAudio)) {
        juce::RuntimePermissions::request(juce::RuntimePermissions::recordAudio,
            [this](bool granted) {
                if (!granted) {
                    statusBannerLabel.setText("Microphone permission denied", juce::dontSendNotification);
                    return;
                }
                micConsent.store(true, std::memory_order_release);
                startAudioCaptureAndPlayback();
            });
        return;
    }
    micConsent.store(true, std::memory_order_release);
    startAudioCaptureAndPlayback();
}

void MainComponent::toggleMute() {
    const bool nextMute = !micMuted.load(std::memory_order_acquire);
    micMuted.store(nextMute, std::memory_order_release);
    if (arranger) arranger->setMuted(nextMute);
    muteButton.setButtonText(nextMute ? "UNMUTE" : "MUTE");
    if (micLive.load(std::memory_order_acquire)) {
        recIndicatorLabel.setText(nextMute ? "SESSION LIVE — AUDIO MUTED" : "LIVE RECORDING (STREAMING)",
                                    juce::dontSendNotification);
        recIndicatorLabel.setColour(juce::Label::textColourId, nextMute ? juce::Colours::yellow : juce::Colours::red);
    }
}

void MainComponent::handleEndTap() {
    const int64_t now = (int64_t)juce::Time::currentTimeMillis();
    if (lastEndTapMs > 0 && (now - lastEndTapMs) <= 3000) {
        lastEndTapMs = 0;
        if (arranger) arranger->endSession();
        stopAudioCaptureAndPlayback();
        statusBannerLabel.setText("Session ended — purge scheduled (<60s)", juce::dontSendNotification);
    } else {
        lastEndTapMs = now;
        statusBannerLabel.setText("Tap END again within 3s to confirm purge", juce::dontSendNotification);
    }
}

void MainComponent::startAudioCaptureAndPlayback() {
    if (!micConsent.load(std::memory_order_acquire)) return;
    if (deviceManager.getCurrentAudioDevice() != nullptr) return;

    const auto err = deviceManager.initialiseWithDefaultDevices(1, 2);
    if (err.isNotEmpty()) {
        statusBannerLabel.setText("Audio init error: " + err, juce::dontSendNotification);
        return;
    }

    scheduler.setDensity((float)densitySlider.getValue());
    scheduler.startMetronome();
    deviceManager.addAudioCallback(this);

    arranger = std::make_unique<Arranger>();
    arranger->configure(
        cfg.wssUrl,
        cfg.authToken,
        sessionId,
        true,
        trainOptInToggle.getToggleState(),
        (int)retentionSlider.getValue(),
        styleCombo.getText(),
        (float)densitySlider.getValue(),
        telemetryToggle.getToggleState());
    arranger->startSession();

    micLive.store(true, std::memory_order_release);
    micMuted.store(false, std::memory_order_release);
    muteButton.setEnabled(true);
    endButton.setEnabled(true);
    muteButton.setButtonText("MUTE");
    recIndicatorLabel.setText("LIVE RECORDING (STREAMING)", juce::dontSendNotification);
    recIndicatorLabel.setColour(juce::Label::textColourId, juce::Colours::red);
}

void MainComponent::stopAudioCaptureAndPlayback() {
    micLive.store(false, std::memory_order_release);
    muteButton.setEnabled(false);
    endButton.setEnabled(false);
    if (deviceManager.getCurrentAudioDevice() != nullptr) {
        deviceManager.removeAudioCallback(this);
        deviceManager.closeAudioDevice();
    }
    scheduler.stopMetronome();
    synth.allNotesOff();
    recIndicatorLabel.setText("MIC OFF", juce::dontSendNotification);
    recIndicatorLabel.setColour(juce::Label::textColourId, juce::Colours::orange);
}

void MainComponent::audioDeviceAboutToStart(juce::AudioIODevice* d) {
    const double sr = d ? d->getCurrentSampleRate() : 48000.0;
    const int buf = d ? d->getCurrentBufferSizeSamples() : 512;
    scheduler.setSampleRate(sr);
    synth.initialize(sr);
    synth.prepareLimiterForBlock(juce::jmax(4096, buf));
    pcmHopBuffer.clear();
}

void MainComponent::audioDeviceStopped() {
    synth.allNotesOff();
}

void MainComponent::audioDeviceIOCallbackWithContext(
    const float* const* in, int nIn, float* const* out, int nOut, int n,
    const juce::AudioIODeviceCallbackContext&)
{
    float* lOut = (nOut >= 1 && out && out[0]) ? out[0] : nullptr;
    float* rOut = (nOut >= 2 && out && out[1]) ? out[1] : nullptr;

    if (micConsent.load(std::memory_order_acquire) && !micMuted.load(std::memory_order_acquire)
        && nIn > 0 && in && in[0] && n > 0 && arranger) {
        const int hopSamples = 960;
        const double sr = (deviceManager.getCurrentAudioDevice() && deviceManager.getCurrentAudioDevice()->getCurrentSampleRate() > 0)
            ? deviceManager.getCurrentAudioDevice()->getCurrentSampleRate() : 48000.0;
        const double step = sr / 48000.0;
        double pos = 0.0;
        while (pos < (double)n) {
            const int idx = juce::jmin(n - 1, (int)pos);
            const float s = juce::jlimit(-1.0f, 1.0f, in[0][idx]);
            pcmHopBuffer.push_back((int16_t)std::llround(s * 32767.0f));
            if ((int)pcmHopBuffer.size() >= hopSamples) {
                arranger->sendAudioChunk(pcmHopBuffer.data(), hopSamples, (int64_t)juce::Time::currentTimeMillis());
                pcmHopBuffer.clear();
            }
            pos += step;
        }
    }

    scheduler.processBlockStereo(lOut, rOut, n, synth);
    for (int ch = 2; ch < nOut; ++ch) {
        if (out && out[ch]) juce::FloatVectorOperations::clear(out[ch], n);
    }
}

void MainComponent::updateConfidenceUi(const MusicalStateMsg& st) {
    const juce::String chordText = (st.chordConf >= 0.50f && st.chordSymbol.isNotEmpty()) ? st.chordSymbol : "?";
    const juce::String styleText = (st.styleConf >= 0.50f && st.styleLabel.isNotEmpty()) ? st.styleLabel : "unknown";
    const double bpmText = (st.tempoConf >= 0.50f) ? st.bpm : 120.0;
    const juce::String keyText = (st.keyConf >= 0.50f) ? (st.keyTonic + " " + st.keyMode) : "C major (?)";

    chordLabel.setText("Chord: " + chordText, juce::dontSendNotification);
    styleLabel.setText("Style: " + styleText, juce::dontSendNotification);
    keyTempoLabel.setText("Tempo: " + juce::String(bpmText, 1) + " (" + juce::String((int)(st.tempoConf * 100.0f)) + "%)",
                          juce::dontSendNotification);
    stateSummaryLabel.setText("Grid: " + juce::String(bpmText, 1) + " BPM | Key: " + keyText,
                            juce::dontSendNotification);

    if (st.tempoConf >= 0.50f) {
        scheduler.setTempo(st.bpm);
        scheduler.applyBeatPhaseCorrectionMs(st.beatPhaseMs);
    }
    ++chordCorrectCount;
}

void MainComponent::timerCallback() {
    if (arranger) {
        const auto state = arranger->getConnState();
        const bool offline = (state != Arranger::ConnState::Connected);
        offlineBannerVisible.store(offline, std::memory_order_release);
        if (offline) {
            statusBannerLabel.setText("OFFLINE MODE — Local metronome active", juce::dontSendNotification);
            statusBannerLabel.setColour(juce::Label::textColourId, juce::Colours::salmon);
        } else {
            statusBannerLabel.setText("CONNECTED (WSS)", juce::dontSendNotification);
            statusBannerLabel.setColour(juce::Label::textColourId, juce::Colours::lightgreen);
        }

        MusicalStateMsg m;
        if (arranger->consumeMusicalState(m)) {
            updateConfidenceUi(m);
        }
        auto wins = arranger->drainAccompaniment();
        if (!wins.empty()) {
            for (const auto& w : wins) {
                for (const auto& tr : w.tracks) {
                    if (!tr.notes.empty()) activeDisplayPitch = tr.notes.front().pitch;
                }
            }
            scheduler.enqueueAccompanimentWindows(wins);
        }
    }

    if (telemetryToggle.getToggleState()) {
        telemetryLabel.setText("Telemetry p50:" + juce::String(p50LatencyMs, 1) + "ms p95:" + juce::String(p95LatencyMs, 1)
                                 + "ms overrides:" + juce::String(styleOverrideCount), juce::dontSendNotification);
    } else {
        telemetryLabel.setText("Telemetry off", juce::dontSendNotification);
    }
    repaint();
}

void MainComponent::drawPianoRoll(juce::Graphics& g, juce::Rectangle<int> bounds) {
    g.setColour(juce::Colour::fromRGB(22, 26, 36));
    g.fillRect(bounds);
    g.setColour(juce::Colours::darkgrey);
    g.drawRect(bounds, 1);

    const int rows = 24;
    const float rowH = (float)bounds.getHeight() / (float)rows;
    for (int r = 0; r < rows; ++r) {
        const int midi = 84 - r;
        const float y = (float)bounds.getY() + (float)r * rowH;
        if (midi == activeDisplayPitch) {
            g.setColour(juce::Colour::fromRGB(0, 210, 160));
            g.fillRect((float)bounds.getX() + 4.0f, y + 1.0f, (float)bounds.getWidth() - 8.0f, juce::jmax(2.0f, rowH - 2.0f));
        }
    }
}

void MainComponent::paint(juce::Graphics& g) {
    g.fillAll(juce::Colour::fromRGB(12, 14, 20));
    auto rollArea = getLocalBounds().reduced(16).withTrimmedTop(260).removeFromTop(140);
    drawPianoRoll(g, rollArea);
}

void MainComponent::resized() {
    auto r = getLocalBounds().reduced(16);
    recIndicatorLabel.setBounds(r.removeFromTop(28));
    statusBannerLabel.setBounds(r.removeFromTop(24));

    auto topBtns = r.removeFromTop(38);
    consentButton.setBounds(topBtns.removeFromLeft(220).reduced(2));
    muteButton.setBounds(topBtns.removeFromLeft(110).reduced(2));
    endButton.setBounds(topBtns.removeFromLeft(140).reduced(2));
    deleteSessionButton.setBounds(topBtns.reduced(2));

    stateSummaryLabel.setBounds(r.removeFromTop(24));
    auto infoRow = r.removeFromTop(24);
    styleLabel.setBounds(infoRow.removeFromLeft(r.getWidth() / 3));
    chordLabel.setBounds(infoRow.removeFromLeft(r.getWidth() / 3));
    keyTempoLabel.setBounds(infoRow);

    auto ctrlRow = r.removeFromTop(32);
    styleCombo.setBounds(ctrlRow.removeFromLeft(140).reduced(2));
    densitySlider.setBounds(ctrlRow.removeFromLeft(180).reduced(2));
    muteBassBtn.setBounds(ctrlRow.removeFromLeft(75).reduced(2));
    muteDrumsBtn.setBounds(ctrlRow.removeFromLeft(75).reduced(2));
    muteChordsBtn.setBounds(ctrlRow.removeFromLeft(80).reduced(2));

    r.removeFromTop(160);

    auto privRow = r.removeFromTop(30);
    trainOptInToggle.setBounds(privRow.removeFromLeft(280));
    retentionSlider.setBounds(privRow.removeFromLeft(180));
    telemetryToggle.setBounds(privRow);

    telemetryLabel.setBounds(r.removeFromTop(22));
    attributionLabel.setBounds(r.removeFromBottom(24));
}
