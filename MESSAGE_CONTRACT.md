# AI Live Band — Frozen WebSocket Message Contract

Transport: `wss://` (TLS required in production; no secrets in app binary).
Endpoint: `/ws/session`
Field names are frozen. Do not rename any field.

## 1. Binary Audio Frame (Client -> Server, 20 ms Hop)
`[4 bytes BE uint32 header_len][N bytes UTF-8 JSON header][M bytes PCM s16le 48kHz mono 20ms payload]`

Header JSON:
`{"type":"audio_chunk","session_id":"uuid","seq":1042,"t_ms":20840,"codec":"pcm_s16le","sample_rate":48000,"channels":1,"consent":true,"contribute_to_training":false}`

## 2. Server -> Client `musical_state` (Text JSON)
`{"type":"musical_state","session_id":"uuid","t_ms":21000,"tempo":{"bpm":120.0,"confidence":0.0,"beat_phase_ms":0},"key":{"tonic":"C","mode":"major","confidence":0.0},"chords":[{"bar":0,"beat":1,"symbol":"?","confidence":0.0}],"style":{"label":"unknown","confidence":0.0,"fallback":"unknown"},"energy":0.0,"phrase_boundary_at_ms":22000,"notes":[{"pitch":60,"onset_ms":20980,"dur_ms":240,"vel":0.71}]}`

## 3. Server -> Client `accompaniment` (Text JSON)
`{"type":"accompaniment","session_id":"uuid","format":"midi_events","valid_from_ms":22000,"valid_until_ms":24000,"tracks":[{"instrument":"bass","notes":[{"pitch":36,"onset_ms":22000,"dur_ms":450,"vel":0.8}]},{"instrument":"drums","notes":[{"pitch":36,"onset_ms":22000,"dur_ms":120,"vel":0.9}]}]}`

## 4. Control Messages (Text JSON)
- `session_start`
- `session_end`
- `resync_request`
- `resync_response`
- `error`
