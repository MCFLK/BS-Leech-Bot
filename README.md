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

## Film search (filesearch.py)
Anything posted/forwarded to `BIN_CHANNEL` (the bot must be admin) is indexed. Type a name in PM or a group to search.
Result buttons open `https://t.me/<bot>?start=f_<id>` -> force-join check -> file is sent to PM and deleted after `DELETE_AFTER` s.

| name | default | meaning |
|---|---|---|
| MONGO_URI | required | MongoDB connection string (Atlas free tier works) |
| MONGO_DB | filmbot | database name |
| FORCE_SUB | - | comma-separated channel ids users must join, e.g. `-1001234,-1005678` (bot must be admin there) |
| FORCE_SUB_LINKS | - | optional invite links, same order as FORCE_SUB |
| JOIN_IMAGE | - | optional https image URL shown on the join screen |
| DELETE_AFTER | 120 | seconds before delivered files are deleted |
| PAGE_SIZE | 10 | results per page |
| ANTHROPIC_API_KEY | - | optional: Claude helps with badly misspelled searches |
| ANTHROPIC_MODEL | claude-haiku-5-5 | model used for that |

In groups, disable the bot's privacy mode in @BotFather (`/setprivacy` -> Disable) so it can read search messages.

| SYNC_EVERY | 30 | seconds between automatic channel syncs (indexing is automatic; `/indexall` = manual full rescan, `/count` = total) |
| BRAND | CineLK | name shown in /start, /stats and About |
| UPDATES_URL | first force-join link | link for the Updates button |
| CHUNK_CACHE_MB | 128 | shared stream cache - viewers of the same film share one Telegram fetch |
| STREAM_MEM_MB | 160 | RAM budget for in-flight stream chunks (per-stream window shrinks as viewers grow) |

Commands: `/start`, `/stats` (everyone) - `/broadcast`, `/count`, `/indexall` (admins).
Linking the file channel: forward any file from it to the bot once (admin). The bot saves the channel access in MongoDB.
| OWNER_ID | - | your Telegram id (comma separated for several admins; `OWNER_IDS` also works). Only admins can use admin commands |
| INDEX_RAM_PCT | 50 | indexing never uses more than this % of the RAM limit (it pauses and frees memory instead) |
| INDEX_BATCH | 100 | messages scanned per step while indexing |
| INDEX_PAUSE | 0.3 | seconds the indexer rests between steps so the bot never freezes |

Admin commands (OWNER_ID only): `/admin` panel, `/index` (forward a file from a channel the bot administers, reply `/index`),
`/deldb` (delete all movies from the database, asks for confirmation), `/broadcast`, `/count`, `/indexall`.

Inline search: enable it once in @BotFather -> `/setinline` -> choose your bot -> set a placeholder such as `Search films...`.
Then the Search button in /start (and `@yourbot film name` in any chat) lists films; tapping a result shares a card whose
"Get file" button opens the bot (force-join + auto-delete still apply).
