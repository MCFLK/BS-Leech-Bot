# Updated Bot Package — WebApp + 20-Min Auto-Delete + File AI

## What changed
1. **20-minute auto-delete for the movie search results page (`filesearch.py`)**:
   - Search result messages and "Did you mean...?" suggestion messages are now scheduled in `DB.deletes` for `RESULTS_DELETE_AFTER` seconds (default `1200` = **20 minutes**).
   - Tapping **Close** removes the message and cancels its scheduled deletion.
   - Delivered files in PM still auto-delete after `DELETE_AFTER` (default `120` = 2 minutes).
2. **Telegram Mini App (`/app`) & `/start` button (`webapp.py`, `webapp/index.html`, `filesearch.py`)**:
   - Adds an **Open Web App** button right inside `/start` (and `/app` or `/web` commands).
   - Clicking any file card in the WebApp triggers `https://t.me/<BOT_USERNAME>?start=f_<id>` using `Telegram.WebApp.openTelegramLink`, so your existing **force-join check** and PM auto-delete delivery work automatically.
3. **TMDB API + File AI (`file_ai.py`, `webapp.py`)**:
   - Automatically parses every indexed filename into `resolution`, `encoding`, `quality_type`, `encoder`, `audio`, `language`, `year`, `season`, and `episode`.
   - Fetches every matching release file for any TMDB movie/TV title using punctuation-insensitive + compact + fuzzy matching (plus optional Gemini or Anthropic refinement if a key is provided).
   - Provides live 4-way filtering (`All Resolutions`, `All Encodings`, `All Quality Types`, `All Encoders`) and pagination.

## New environment variables (Koyeb / Docker)
| Variable | Default | Meaning |
|---|---|---|
| `RESULTS_DELETE_AFTER` | `1200` | Seconds before movie search result pages are deleted (20 min) |
| `WEBAPP_URL` | `<BASE_URL>/app` | HTTPS URL of the Telegram Mini App |
| `TMDB_API_KEY` | - | Your TMDB v3 API key from themoviedb.org |
| `TMDB_READ_TOKEN` | - | Optional TMDB v4 Bearer Read Access Token |
| `SET_MENU_BUTTON` | `1` | Set Telegram chat Menu Button to open the WebApp |
| `GEMINI_API_KEY` | - | Optional: Gemini AI refinement for hard/ambiguous file matches |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Gemini model used for matching |

## Deploy
Replace/add `file_ai.py`, `webapp.py`, `webapp/index.html`, `filesearch.py`, and `bot.py` in your bot repo, set `TMDB_API_KEY` and `BASE_URL` (HTTPS), and redeploy. No extra pip packages are required.
