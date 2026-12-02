import os
import re
import html
import logging
import tempfile
from threading import Thread
from http.server import HTTPServer, BaseHTTPRequestHandler

import aiohttp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ================= CONFIGURATION =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
YT_API_KEY = os.getenv("YT_API_KEY", "").strip()
WORKER_API = "https://mp3.aaryansah954.workers.dev/?url="

MAX_DURATION_SECONDS = 30 * 60  # Max 30 minutes (1800s)
SONGS_PER_PAGE = 10            # Page 1 = 10 songs, Page 2 = 10 songs

MUSIC_LABELS = [
    "t-series", "tseries", "sony music", "zeemusiccompany", "zee music",
    "tips official", "tips", "saregama", "yrf", "yash raj films",
    "speed records", "white hill music", "venkateshwar", "aditya music",
    "lahari music", "anand audio", "junglee music", "eros now",
    "times music", "shemaroo", "saavn", "gaana", "vevo", "universal music",
    "warner music", "columbia records", "atlantic records", "republic records",
    "def jam", "island records", "bmg", "sony soundtracks", "punjabi hits",
    "desi melodies", "jjust music", "vyrl", "dmf", "hitz music", "kaka",
]

MOVIE_BLOCK_KEYWORDS = [
    "full movie", "hindi movie", "full hd movie", "movie hd", "south movie",
    "dubbed movie", "4k movie", "camrip", "web-dl", "bluray", "part 1",
    "part 2", "complete film", "full film", "1 hour", "2 hours", "3 hours",
    "nonstop", "non-stop", "jukebox", "mashup", "megamix", "compilation",
]

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Caches
VIDEO_CACHE: dict[str, dict] = {}
TRENDING_CACHE: list[dict] = []
MAX_CACHE_SIZE = 1000

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.snapy.app/",
}


# ================= RENDER HEALTH CHECK SERVER =================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Music Bot is running!")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


# ================= HELPER FUNCTIONS =================
def cache_video(info: dict):
    if len(VIDEO_CACHE) >= MAX_CACHE_SIZE:
        VIDEO_CACHE.pop(next(iter(VIDEO_CACHE)))
    VIDEO_CACHE[info["id"]] = info


def parse_iso_duration(iso_duration: str) -> tuple[str, int]:
    """Converts ISO 8601 duration (e.g., PT3M45S) to ('3:45', 225)."""
    match = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso_duration or "")
    if not match:
        return "0:00", 0
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    total_sec = hours * 3600 + minutes * 60 + seconds
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}", total_sec
    return f"{minutes}:{seconds:02d}", total_sec


def is_music_label_channel(channel_name: str, title: str = "") -> bool:
    """Checks if the track belongs to a recognized music label / official music channel."""
    ch = (channel_name or "").lower()
    t = (title or "").lower()

    if any(label in ch for label in MUSIC_LABELS):
        return True
    if "official video" in t or "official audio" in t or "lyric video" in t:
        return True
    if "music" in ch or "records" in ch or "vevo" in ch:
        return True
    return False


def is_movie_or_blocked(title: str, channel: str, duration_sec: int) -> bool:
    """Blocks movies, long compilations, and videos over 30 minutes."""
    if duration_sec <= 0 or duration_sec > MAX_DURATION_SECONDS:
        return True

    combined = f"{title} {channel}".lower()
    if any(bad in combined for bad in MOVIE_BLOCK_KEYWORDS):
        return True

    # Block very long videos (> 15 min) unless clearly a short/normal song
    if duration_sec > 15 * 60:
        return True

    return False


def label_priority_score(item: dict) -> int:
    """Higher score = appears higher in search results (Music labels first)."""
    score = 0
    if item.get("is_label"):
        score += 100
    ch = item.get("channel", "").lower()
    if any(main_lbl in ch for main_lbl in ("t-series", "sony music", "zee music", "tips", "saregama", "yrf", "vevo")):
        score += 50
    dur = item.get("duration_sec", 0)
    if 60 <= dur <= 480:  # Ideal song length: 1 min to 8 min
        score += 20
    return score


def format_song_button(item: dict, max_len: int = 40) -> str:
    """Clean button label with duration, label badge, and song title."""
    badge = "🏷️" if item.get("is_label") else "🎵"
    clean_title = html.unescape(item["title"]).strip()
    if len(clean_title) > max_len:
        clean_title = clean_title[:max_len].rstrip() + "..."
    return f"{badge} {item['duration_str']} • {clean_title}"


async def normalize_or_correct_query(session: aiohttp.ClientSession, raw_query: str) -> str:
    """Uses Google Search suggestion API to fix typos/spellings automatically."""
    cleaned = re.sub(r"\s+", " ", raw_query).strip()
    suggest_url = "https://suggestqueries.google.com/complete/search"
    params = {"client": "firefox", "ds": "yt", "q": f"{cleaned} song"}
    try:
        async with session.get(suggest_url, params=params, timeout=8) as resp:
            if resp.status == 200:
                data = await resp.json(content_type=None)
                if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list) and data[1]:
                    suggestion = str(data[1][0])
                    # Remove trailing 'song' if user didn't type it
                    if not cleaned.lower().endswith("song") and suggestion.lower().endswith(" song"):
                        suggestion = suggestion[:-5].strip()
                    return suggestion or cleaned
    except Exception:
        pass
    return cleaned


async def _yt_search_raw(session: aiohttp.ClientSession, query: str, max_results: int = 20) -> list[dict]:
    """Queries YouTube Data API v3 for music videos and fetches metadata/durations."""
    search_url = "https://www.googleapis.com/youtube/v3/search"
    search_params = {
        "part": "snippet",
        "q": f"{query} official song",
        "type": "video",
        "videoCategoryId": "10",  # Music category
        "maxResults": max_results,
        "key": YT_API_KEY,
    }

    async with session.get(search_url, params=search_params, timeout=15) as resp:
        if resp.status != 200:
            logger.error(f"YouTube Search Error ({resp.status}): {await resp.text()}")
            return []
        search_data = await resp.json()

    video_ids = [
        item["id"]["videoId"]
        for item in search_data.get("items", [])
        if item.get("id", {}).get("videoId")
    ]
    if not video_ids:
        return []

    videos_url = "https://www.googleapis.com/youtube/v3/videos"
    videos_params = {
        "part": "contentDetails,snippet",
        "id": ",".join(video_ids),
        "key": YT_API_KEY,
    }
    async with session.get(videos_url, params=videos_params, timeout=15) as v_resp:
        if v_resp.status != 200:
            return []
        videos_data = await v_resp.json()

    parsed = []
    for v in videos_data.get("items", []):
        vid = v["id"]
        snippet = v.get("snippet", {})
        content = v.get("contentDetails", {})

        title = html.unescape(snippet.get("title", "Unknown Song"))
        channel = html.unescape(snippet.get("channelTitle", "Unknown Artist"))
        dur_str, dur_sec = parse_iso_duration(content.get("duration", ""))

        if is_movie_or_blocked(title, channel, dur_sec):
            continue

        is_label = is_music_label_channel(channel, title)
        info = {
            "id": vid,
            "title": title,
            "channel": channel,
            "duration_str": dur_str,
            "duration_sec": dur_sec,
            "is_label": is_label,
            "thumb_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        }
        parsed.append(info)

    # Sort so Music Label songs appear at the top
    parsed.sort(key=label_priority_score, reverse=True)
    for item in parsed:
        cache_video(item)

    return parsed


async def search_songs(raw_query: str) -> tuple[list[dict], str]:
    """Searches songs with automatic spelling correction & music label prioritization."""
    async with aiohttp.ClientSession(headers=HEADERS) as session:
        corrected_query = await normalize_or_correct_query(session, raw_query)
        results = await _yt_search_raw(session, corrected_query, max_results=20)

        # Fallback to raw query if corrected query yielded nothing
        if not results and corrected_query.lower() != raw_query.lower():
            results = await _yt_search_raw(session, raw_query, max_results=20)
            used_query = raw_query
        else:
            used_query = corrected_query

        # Prefer music label tracks if available
        label_tracks = [r for r in results if r.get("is_label")]
        final_list = label_tracks if len(label_tracks) >= 3 else results
        return final_list[:10], used_query


async def fetch_india_music_trending() -> list[dict]:
    """Fetches YouTube India Music trending songs (<= 30 mins, no movies)."""
    global TRENDING_CACHE
    url = "https://www.googleapis.com/youtube/v3/videos"
    params = {
        "part": "snippet,contentDetails",
        "chart": "mostPopular",
        "regionCode": "IN",
        "videoCategoryId": "10",  # Music
        "maxResults": 30,
        "key": YT_API_KEY,
    }

    async with aiohttp.ClientSession(headers=HEADERS, timeout=aiohttp.ClientTimeout(total=15)) as session:
        async with session.get(url, params=params) as resp:
            if resp.status != 200:
                logger.error(f"Trending API error ({resp.status}): {await resp.text()}")
                return TRENDING_CACHE
            data = await resp.json()

    songs = []
    for v in data.get("items", []):
        vid = v["id"]
        snippet = v.get("snippet", {})
        content = v.get("contentDetails", {})

        title = html.unescape(snippet.get("title", "Unknown Song"))
        channel = html.unescape(snippet.get("channelTitle", "YouTube Music"))
        dur_str, dur_sec = parse_iso_duration(content.get("duration", ""))

        if is_movie_or_blocked(title, channel, dur_sec):
            continue

        info = {
            "id": vid,
            "title": title,
            "channel": channel,
            "duration_str": dur_str,
            "duration_sec": dur_sec,
            "is_label": is_music_label_channel(channel, title),
            "thumb_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        }
        songs.append(info)
        cache_video(info)

    if songs:
        TRENDING_CACHE = songs
    return TRENDING_CACHE


def build_trending_page_keyboard(songs: list[dict], page: int) -> tuple[str, InlineKeyboardMarkup]:
    """Builds page text and buttons for 10 songs per page."""
    total_pages = max(1, (len(songs) + SONGS_PER_PAGE - 1) // SONGS_PER_PAGE)
    page = max(1, min(page, total_pages))

    start_idx = (page - 1) * SONGS_PER_PAGE
    end_idx = start_idx + SONGS_PER_PAGE
    page_songs = songs[start_idx:end_idx]

    lines = [
        f"🇮🇳 **YouTube India — Top Music Trending**",
        f"📄 **Page {page} of {total_pages}** • *10 Songs per Page*\n",
    ]
    keyboard = []

    for idx, song in enumerate(page_songs, start=start_idx + 1):
        lines.append(f"`{idx:02d}.` **{song['title']}** — *{song['channel']}* (`{song['duration_str']}`)")
        keyboard.append([
            InlineKeyboardButton(
                text=format_song_button(song),
                callback_data=f"dl|{song['id']}",
            )
        ])

    nav_row = []
    if page > 1:
        nav_row.append(InlineKeyboardButton("◀️ Prev Page", callback_data=f"trend|{page - 1}"))
    nav_row.append(InlineKeyboardButton(f"📃 {page}/{total_pages}", callback_data="noop"))
    if page < total_pages:
        nav_row.append(InlineKeyboardButton("Next Page ▶️", callback_data=f"trend|{page + 1}"))

    keyboard.append(nav_row)
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def extract_320kbps_url(api_json) -> str | None:
    """Extracts 320kbps audio-only download link from Worker JSON."""
    formats = []
    if isinstance(api_json, list):
        formats = api_json
    elif isinstance(api_json, dict):
        for key in ("formats", "data", "links", "medias", "result"):
            if isinstance(api_json.get(key), list):
                formats = api_json[key]
                break
        if not formats:
            for val in api_json.values():
                if isinstance(val, list):
                    formats = val
                    break

    audio_only = [
        f for f in formats
        if isinstance(f, dict) and str(f.get("kind", "")).lower() == "audio-only" and f.get("download")
    ]

    for item in audio_only:
        if "320" in str(item.get("label", "")).lower():
            return item["download"]

    for item in audio_only:
        if "192" in str(item.get("label", "")).lower():
            return item["download"]

    return audio_only[0]["download"] if audio_only else None


# ================= BOT HANDLERS =================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    first_name = html.escape(user.first_name or "Music Lover")

    welcome_msg = (
        f"✨ **Namaste, {first_name}!** ✨\n"
        f"🎧 **Welcome to Studio 320 Music Bot**\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎶 **Kya Kar Sakta Hai Ye Bot:**\n"
        f"• 🔎 **Smart Song Search**: Spelling galat ho toh bhi auto-fix karke songs dhoondhta hai\n"
        f"• 🏷️ **Music Label Only**: Verified music labels & official tracks ko priority\n"
        f"• ⏱️ **Max 30 Min Limit**: Sirf songs (30 min tak) — movies & long videos blocked\n"
        f"• 💎 **320kbps HQ MP3**: Crystal-clear audio-only MP3 direct aapke chat mein\n"
        f"• 🔥 **India Trending**: `/trending` se India ke trending songs page-by-page dekhein\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"✍️ *Bas kisi song ka naam type karke send karein!*"
    )
    await update.message.reply_text(welcome_msg, parse_mode="Markdown")


async def trending_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    status = await update.message.reply_text("🔥 Fetching YouTube India Trending Music...")
    songs = await fetch_india_music_trending()

    if not songs:
        await status.edit_text("❌ Trending music list abhi load nahi ho paayi. Thodi der baad try karein.")
        return

    text, markup = build_trending_page_keyboard(songs, page=1)
    await status.delete()
    await update.message.reply_text(text, reply_markup=markup, parse_mode="Markdown")


async def handle_song_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    raw_query = update.message.text.strip()
    if not raw_query:
        return

    status_msg = await update.message.reply_text("🎧 Searching verified music tracks...")
    results, matched_query = await search_songs(raw_query)

    if not results:
        await status_msg.edit_text(
            "⚠️ Koi valid music-label song (≤ 30 min) nahi mila.\n"
            "Kripya song ka naam aur artist likh kar try karein."
        )
        return

    keyboard = [
        [InlineKeyboardButton(text=format_song_button(item), callback_data=f"dl|{item['id']}")]
        for item in results
    ]

    note = ""
    if matched_query.lower() != raw_query.lower():
        note = f"\n✅ *Auto-corrected:* `{matched_query}`"

    header = (
        f"🎶 **Search Results:** `{raw_query}`{note}\n"
        f"🏷️ *Music Label Songs • Max 30 Min*"
    )

    await status_msg.delete()
    await update.message.reply_text(
        header,
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown",
        reply_to_message_id=update.message.message_id,
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    data = query.data or ""
    if data == "noop":
        await query.answer()
        return

    # Pagination for /trending
    if data.startswith("trend|"):
        await query.answer()
        target_page = int(data.split("|", 1)[1])
        songs = TRENDING_CACHE or await fetch_india_music_trending()
        if not songs:
            await query.message.reply_text("❌ Trending list expired. Send `/trending` again.", parse_mode="Markdown")
            return
        text, markup = build_trending_page_keyboard(songs, page=target_page)
        await query.edit_message_text(text=text, reply_markup=markup, parse_mode="Markdown")
        return

    # Download 320kbps MP3
    if not data.startswith("dl|"):
        await query.answer()
        return

    await query.answer("⏳ Preparing 320kbps MP3...")
    video_id = data.split("|", 1)[1]
    meta = VIDEO_CACHE.get(video_id)

    if not meta:
        await query.message.reply_text("⚠️ Session expired. Kripya song dobara search karein.")
        return

    # Enforce 30-minute max & Music Label rule before conversion
    if meta["duration_sec"] > MAX_DURATION_SECONDS or is_movie_or_blocked(
        meta["title"], meta["channel"], meta["duration_sec"]
    ):
        await query.message.reply_text("⛔ Conversion blocked: Sirf 30 min tak ke songs allowed hain.")
        return

    if not meta.get("is_label"):
        await query.message.reply_text(
            "⛔ **Conversion Blocked:** Sirf verified **Music Label** songs ka conversion allowed hai.",
            parse_mode="Markdown",
        )
        return

    yt_link = f"https://youtu.be/{video_id}"
    status_msg = await query.message.reply_text(
        f"⚡ **Processing 320kbps MP3**\n🎵 *{meta['title']}*",
        parse_mode="Markdown",
    )

    mp3_path = None
    thumb_path = None

    try:
        timeout = aiohttp.ClientTimeout(total=120)
        async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
            # 1. Fetch formats from Worker API
            async with session.get(f"{WORKER_API}{yt_link}") as resp:
                if resp.status != 200:
                    await status_msg.edit_text(f"❌ Worker API Error (HTTP {resp.status}).")
                    return
                api_json = await resp.json(content_type=None)

            dl_url = extract_320kbps_url(api_json)
            if not dl_url:
                await status_msg.edit_text("❌ Is track ke liye 320kbps audio-only link nahi mila.")
                return

            await status_msg.edit_text(
                f"⬇️ **Downloading 320kbps Audio...**\n🎵 *{meta['title']}*",
                parse_mode="Markdown",
            )

            # 2. Download MP3 file
            with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp_mp3:
                mp3_path = tmp_mp3.name

            async with session.get(dl_url, allow_redirects=True) as audio_resp:
                if audio_resp.status != 200:
                    await status_msg.edit_text(f"❌ Audio download failed (HTTP {audio_resp.status}).")
                    return

                if "text/html" in audio_resp.headers.get("Content-Type", "").lower():
                    await status_msg.edit_text("❌ Invalid audio stream received.")
                    return

                with open(mp3_path, "wb") as f:
                    async for chunk in audio_resp.content.iter_chunked(65536):
                        if chunk:
                            f.write(chunk)

            if os.path.getsize(mp3_path) < 10240:
                await status_msg.edit_text("❌ Downloaded MP3 file empty/corrupt hai.")
                return

            # 3. Download thumbnail
            try:
                async with session.get(meta["thumb_url"]) as t_resp:
                    if t_resp.status == 200:
                        with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as tmp_thumb:
                            thumb_path = tmp_thumb.name
                            tmp_thumb.write(await t_resp.read())
            except Exception:
                thumb_path = None

        await status_msg.edit_text(
            f"📤 **Uploading to Telegram...**\n🎵 *{meta['title']}*",
            parse_mode="Markdown",
        )

        caption = (
            f"🎵 **{meta['title']}**\n"
            f"🏷️ **Label:** {meta['channel']}\n"
            f"⏱️ **Duration:** `{meta['duration_str']}` • **Quality:** `320kbps`"
        )

        with open(mp3_path, "rb") as audio_file:
            thumb_file = open(thumb_path, "rb") if thumb_path else None
            try:
                await context.bot.send_audio(
                    chat_id=query.message.chat_id,
                    audio=audio_file,
                    caption=caption,
                    parse_mode="Markdown",
                    title=meta["title"],
                    performer=meta["channel"],
                    duration=meta["duration_sec"] or None,
                    thumbnail=thumb_file,
                )
            finally:
                if thumb_file:
                    thumb_file.close()

        await status_msg.delete()

    except Exception as e:
        logger.exception("Error during MP3 download/upload")
        await status_msg.edit_text(f"❌ Error: {str(e)}")

    finally:
        for path in (mp3_path, thumb_path):
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass


def main():
    if not BOT_TOKEN or not YT_API_KEY:
        raise ValueError("BOT_TOKEN aur YT_API_KEY environment variables set karna zaroori hai!")

    Thread(target=start_health_server, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("trending", trending_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_song_query))
    app.add_handler(CallbackQueryHandler(handle_callback))

    logger.info("Studio 320 Music Bot is live...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
