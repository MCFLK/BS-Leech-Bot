# BS-Leech-Bot (fast links)

Links made by `/genlink`:
- `/dl/...`     direct download (parallel fetch from Telegram, resumable)
- `/stream/...` progressive stream (same engine, inline)
- `/watch/...`  player page: Turbo (HLS), Browser, Plyr, Video.js, ArtPlayer, "Open in app" buttons
- `/hls/<id>/index.m3u8?h=...`  HLS playlist (mp4/m4v/mov, H.264 + AAC) - also works in VLC / MX Player

Optional env vars
| name | default | meaning |
|---|---|---|
| HLS | 1 | set 0 to disable HLS |
| HLS_SEGMENT | 30 | steady-state segment length in seconds (6-120). First segments are 4/8/16 s for a fast start |
| PER_DC_SESSIONS | 4 | Telegram connections per datacenter |
| STREAM_WINDOW / DL_WINDOW | 4 / 8 | max parallel 1 MB fetches per stream / download connection |
| MAX_INFLIGHT | 64 | global cap on simultaneous Telegram requests |
| EXTRA_BOT_TOKENS | - | comma-separated helper bot tokens (each must be admin of BIN_CHANNEL) |
| DATA_SAVER | 0 | 1 = enable server-side 480p/360p/240p re-encode (needs CPU) |
| DATA_SAVER_MAX | 1 | simultaneous transcodes |
