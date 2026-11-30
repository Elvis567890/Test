#include "Arranger.h"
#include <ixwebsocket/IXNetSystem.h>
#include <ixwebsocket/IXWebSocket.h>
#include <cstring>

namespace {
bool hasProp(juce::DynamicObject* o, const juce::Identifier& id) {
    if (!o || !o->hasProperty(id)) return false;
    const auto v = o->getProperty(id);
    return !v.isVoid() && !v.isUndefined();
}
} // namespace

Arranger::Arranger() {
    ix::initNetSystem();
    ws = std::make_unique<ix::WebSocket>();
}

Arranger::~Arranger() {
    endSession();
    ws.reset();
    ix::uninitNetSystem();
}

void Arranger::configure(const juce::String& wssUrl, const juce::String& authToken,
                         const juce::String& sessionId, bool consent,
                         bool contributeToTraining, int retentionDaysIn,
                         const juce::String& preferredStyle, float density, bool telemetry) {
    const juce::ScopedLock sl(lock);
    url = wssUrl.trim();
    token = authToken.trim();
    sid = sessionId.isNotEmpty() ? sessionId : sid;
    consentGranted = consent;
    trainOptIn = contributeToTraining && consent;
    retentionDays = juce::jlimit(1, 30, retentionDaysIn);
    stylePref = preferredStyle.isNotEmpty() ? preferredStyle : "auto";
    mixDensity = juce::jlimit(0.0f, 1.0f, density);
    telemetryOptIn = telemetry;
}

void Arranger::startSession() {
    if (!ws) return;
    bool expected = false;
    if (!active.compare_exchange_strong(expected, true)) return;

    seqCounter.store(0, std::memory_order_release);
    audioMuted.store(false, std::memory_order_release);
    connState.store(ConnState::Connecting, std::memory_order_release);

    ix::WebSocketHttpHeaders headers;
    if (token.isNotEmpty()) {
        headers["Authorization"] = ("Bearer " + token).toStdString();
    }
    ws->setExtraHeaders(headers);
    ws->setUrl(url.toStdString());
    ws->setPingInterval(15);
    ws->enableAutomaticReconnection();
    ws->setMinWaitBetweenReconnectionRetries(500);
    ws->setMaxWaitBetweenReconnectionRetries(4000);

    ws->setOnMessageCallback([this](const ix::WebSocketMessagePtr& msg) {
        if (!active.load(std::memory_order_acquire)) return;
        if (msg->type == ix::WebSocketMessageType::Open) {
            connState.store(ConnState::Connected, std::memory_order_release);
            juce::var startObj(new juce::DynamicObject());
            auto* o = startObj.getDynamicObject();
            o->setProperty("type", "session_start");
            o->setProperty("session_id", sid);
            o->setProperty("t_ms", (juce::int64)juce::Time::currentTimeMillis());
            o->setProperty("consent", consentGranted);
            o->setProperty("contribute_to_training", trainOptIn);
            o->setProperty("retention_days", retentionDays);
            o->setProperty("codec", "pcm_s16le");
            o->setProperty("sample_rate", 48000);
            o->setProperty("channels", 1);
            o->setProperty("preferred_style", stylePref);
            o->setProperty("density", (double)mixDensity);
            o->setProperty("telemetry_opt_in", telemetryOptIn);
            sendJson(startObj);
            sendResyncRequest((juce::int64)juce::Time::currentTimeMillis(), 0, 0);
        } else if (msg->type == ix::WebSocketMessageType::Close || msg->type == ix::WebSocketMessageType::Error) {
            if (active.load(std::memory_order_acquire)) {
                connState.store(ConnState::Connecting, std::memory_order_release);
            }
            const juce::ScopedLock sl(lock);
            lastError = msg->type == ix::WebSocketMessageType::Error
                ? juce::String(msg->errorInfo.reason)
                : juce::String(msg->closeInfo.reason);
        } else if (msg->type == ix::WebSocketMessageType::Message) {
            handleTextMessage(msg->str);
        }
    });

    ws->start();
}

void Arranger::setMuted(bool muted) {
    audioMuted.store(muted, std::memory_order_release);
}

void Arranger::endSession() {
    if (!active.exchange(false, std::memory_order_acq_rel)) {
        connState.store(ConnState::Offline, std::memory_order_release);
        return;
    }
    if (ws && connState.load(std::memory_order_acquire) == ConnState::Connected) {
        juce::var endObj(new juce::DynamicObject());
        auto* o = endObj.getDynamicObject();
        o->setProperty("type", "session_end");
        o->setProperty("session_id", sid);
        o->setProperty("t_ms", (juce::int64)juce::Time::currentTimeMillis());
        o->setProperty("reason", "user_end_confirmed");
        o->setProperty("purge_requested", true);
        sendJson(endObj);
    }
    if (ws) {
        ws->disableAutomaticReconnection();
        ws->stop();
    }
    connState.store(ConnState::Offline, std::memory_order_release);
}

void Arranger::sendAudioChunk(const int16_t* pcmSamples, int numSamples, int64_t tMs) {
    if (!active.load(std::memory_order_acquire)) return;
    if (audioMuted.load(std::memory_order_acquire)) return;
    if (connState.load(std::memory_order_acquire) != ConnState::Connected) return;
    if (!consentGranted || !pcmSamples || numSamples <= 0 || !ws) return;

    const int64_t seq = seqCounter.fetch_add(1, std::memory_order_acq_rel) + 1;
    juce::var hdrObj(new juce::DynamicObject());
    auto* h = hdrObj.getDynamicObject();
    h->setProperty("type", "audio_chunk");
    h->setProperty("session_id", sid);
    h->setProperty("seq", (juce::int64)seq);
    h->setProperty("t_ms", (juce::int64)tMs);
    h->setProperty("codec", "pcm_s16le");
    h->setProperty("sample_rate", 48000);
    h->setProperty("channels", 1);
    h->setProperty("consent", true);
    h->setProperty("contribute_to_training", trainOptIn);

    const std::string hdrJson = juce::JSON::toString(hdrObj, false).toStdString();
    const uint32_t hdrLen = (uint32_t)hdrJson.size();
    const size_t pcmBytes = (size_t)numSamples * sizeof(int16_t);

    ix::IXWebSocketSendData packet(4 + hdrJson.size() + pcmBytes);
    uint8_t* dst = reinterpret_cast<uint8_t*>(packet.data());
    dst[0] = (uint8_t)((hdrLen >> 24) & 0xFF);
    dst[1] = (uint8_t)((hdrLen >> 16) & 0xFF);
    dst[2] = (uint8_t)((hdrLen >> 8) & 0xFF);
    dst[3] = (uint8_t)(hdrLen & 0xFF);
    std::memcpy(dst + 4, hdrJson.data(), hdrJson.size());
    std::memcpy(dst + 4 + hdrJson.size(), pcmSamples, pcmBytes);
    ws->sendBinary(packet);
}

void Arranger::sendResyncRequest(int64_t tMs, int64_t clientBeatMs, int64_t bufferedUntilMs) {
    if (!active.load(std::memory_order_acquire) || connState.load(std::memory_order_acquire) != ConnState::Connected) return;
    juce::var req(new juce::DynamicObject());
    auto* o = req.getDynamicObject();
    o->setProperty("type", "resync_request");
    o->setProperty("session_id", sid);
    o->setProperty("t_ms", (juce::int64)tMs);
    o->setProperty("last_seq", (juce::int64)lastRxSeq.load(std::memory_order_acquire));
    o->setProperty("client_beat_ms", (juce::int64)clientBeatMs);
    o->setProperty("buffered_until_ms", (juce::int64)bufferedUntilMs);
    sendJson(req);
}

void Arranger::sendJson(const juce::var& obj) {
    if (!ws) return;
    ws->send(juce::JSON::toString(obj, false).toStdString());
}

juce::String Arranger::getLastError() const {
    const juce::ScopedLock sl(lock);
    return lastError;
}

bool Arranger::consumeMusicalState(MusicalStateMsg& out) {
    const juce::ScopedLock sl(lock);
    if (!hasMusicalState) return false;
    out = latestState;
    hasMusicalState = false;
    return true;
}

std::vector<ScheduledAccompanimentWindow> Arranger::drainAccompaniment() {
    const juce::ScopedLock sl(lock);
    auto out = std::move(pendingWindows);
    pendingWindows.clear();
    return out;
}

void Arranger::handleTextMessage(const std::string& text) {
    auto parsed = juce::JSON::parse(juce::String::fromUTF8(text.data(), (int)text.size()));
    auto* obj = parsed.getDynamicObject();
    if (!obj || !hasProp(obj, "type")) return;
    const juce::String type = obj->getProperty("type").toString();

    if (type == "musical_state") {
        MusicalStateMsg m;
        m.sessionId = hasProp(obj, "session_id") ? obj->getProperty("session_id").toString() : sid;
        m.tMs = hasProp(obj, "t_ms") ? (int64_t)(juce::int64)obj->getProperty("t_ms") : 0;
        m.energy = hasProp(obj, "energy") ? (float)(double)obj->getProperty("energy") : 0.0f;
        m.phraseBoundaryMs = hasProp(obj, "phrase_boundary_at_ms") ? (int64_t)(juce::int64)obj->getProperty("phrase_boundary_at_ms") : 0;

        if (hasProp(obj, "tempo")) {
            if (auto* t = obj->getProperty("tempo").getDynamicObject()) {
                m.bpm = hasProp(t, "bpm") ? (double)t->getProperty("bpm") : 120.0;
                m.tempoConf = hasProp(t, "confidence") ? (float)(double)t->getProperty("confidence") : 0.0f;
                m.beatPhaseMs = hasProp(t, "beat_phase_ms") ? (int)t->getProperty("beat_phase_ms") : 0;
            }
        }
        if (hasProp(obj, "key")) {
            if (auto* k = obj->getProperty("key").getDynamicObject()) {
                m.keyTonic = hasProp(k, "tonic") ? k->getProperty("tonic").toString() : "C";
                m.keyMode = hasProp(k, "mode") ? k->getProperty("mode").toString() : "major";
                m.keyConf = hasProp(k, "confidence") ? (float)(double)k->getProperty("confidence") : 0.0f;
            }
        }
        if (hasProp(obj, "chords")) {
            if (auto* arr = obj->getProperty("chords").getArray()) {
                if (!arr->isEmpty()) {
                    if (auto* c0 = arr->getReference(0).getDynamicObject()) {
                        m.chordSymbol = hasProp(c0, "symbol") ? c0->getProperty("symbol").toString() : "?";
                        m.chordConf = hasProp(c0, "confidence") ? (float)(double)c0->getProperty("confidence") : 0.0f;
                    }
                }
            }
        }
        if (hasProp(obj, "style")) {
            if (auto* st = obj->getProperty("style").getDynamicObject()) {
                m.styleLabel = hasProp(st, "label") ? st->getProperty("label").toString() : "unknown";
                m.styleConf = hasProp(st, "confidence") ? (float)(double)st->getProperty("confidence") : 0.0f;
            }
        }
        const juce::ScopedLock sl(lock);
        latestState = m;
        hasMusicalState = true;
    } else if (type == "accompaniment") {
        ScheduledAccompanimentWindow win;
        win.validFromMs = hasProp(obj, "valid_from_ms") ? (int64_t)(juce::int64)obj->getProperty("valid_from_ms") : 0;
        win.validUntilMs = hasProp(obj, "valid_until_ms") ? (int64_t)(juce::int64)obj->getProperty("valid_until_ms") : 0;
        if (hasProp(obj, "tracks")) {
            if (auto* tArr = obj->getProperty("tracks").getArray()) {
                for (const auto& trVar : *tArr) {
                    auto* trObj = trVar.getDynamicObject();
                    if (!trObj) continue;
                    AccompanimentTrack tr;
                    tr.instrument = hasProp(trObj, "instrument") ? trObj->getProperty("instrument").toString().toLowerCase() : "chords";
                    if (hasProp(trObj, "notes")) {
                        if (auto* nArr = trObj->getProperty("notes").getArray()) {
                            for (const auto& nVar : *nArr) {
                                auto* nObj = nVar.getDynamicObject();
                                if (!nObj) continue;
                                ScheduledMidiNote n;
                                n.pitch = hasProp(nObj, "pitch") ? (int)nObj->getProperty("pitch") : 60;
                                n.onsetMs = hasProp(nObj, "onset_ms") ? (int64_t)(juce::int64)nObj->getProperty("onset_ms") : win.validFromMs;
                                n.durMs = hasProp(nObj, "dur_ms") ? (int)nObj->getProperty("dur_ms") : 200;
                                n.velocity = hasProp(nObj, "vel") ? (float)(double)nObj->getProperty("vel") : 0.8f;
                                tr.notes.push_back(n);
                            }
                        }
                    }
                    win.tracks.push_back(std::move(tr));
                }
            }
        }
        const juce::ScopedLock sl(lock);
        pendingWindows.push_back(std::move(win));
    } else if (type == "resync_response") {
        if (hasProp(obj, "accepted_seq")) {
            lastRxSeq.store((int64_t)(juce::int64)obj->getProperty("accepted_seq"), std::memory_order_release);
        }
    } else if (type == "error") {
        const juce::ScopedLock sl(lock);
        lastError = hasProp(obj, "message") ? obj->getProperty("message").toString() : juce::String("Server error");
    }
}
