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

MAX_DURATION_SECONDS = 30 * 60   # Max 30 minutes (1800s)
MIN_SONG_SECONDS = 75            # Filter out 5s-60s YouTube Shorts/clips
MAX_IDEAL_SONG_SECONDS = 12 * 60 # Normal songs are usually under 12 mins
SONGS_PER_PAGE = 10              # Page 1 = 10 songs, Page 2 = 10 songs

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

BLOCKED_KEYWORDS = [
    "full movie", "hindi movie", "full hd movie", "movie hd", "south movie",
    "dubbed movie", "4k movie", "movie explained", "explained in", "trailer",
    "teaser", "analysis", "review", "reaction", "podcast", "interview",
    "camrip", "web-dl", "bluray", "part 1", "part 2", "complete film",
    "full film", "1 hour", "2 hours", "3 hours", "nonstop", "non-stop",
    "jukebox", "mashup", "megamix", "compilation", "shorts", "#shorts",
    "#trend", "#trending", "ranking", "best of", "moments", "transition",
]

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Caches & shared HTTP session
VIDEO_CACHE: dict[str, dict] = {}
TRENDING_CACHE: list[dict] = []
MAX_CACHE_SIZE = 1500
HTTP_SESSION: aiohttp.ClientSession | None = None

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


async def get_http_session() -> aiohttp.ClientSession:
    global HTTP_SESSION
    if HTTP_SESSION is None or HTTP_SESSION.closed:
        HTTP_SESSION = aiohttp.ClientSession(
            headers=HEADERS,
            timeout=aiohttp.ClientTimeout(total=120, connect=15),
        )
    return HTTP_SESSION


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


def extract_singer_name(title: str, channel: str) -> str:
    """Extracts clean singer/artist name from song title or channel."""
    clean_title = html.unescape(title).strip()
    clean_channel = html.unescape(channel).strip()

    # Common patterns like: "Song Name - Singer Name | Label" or "Song Name | Singer"
    feat_match = re.search(r"(?:ft\.?|feat\.?|singer\s*:?|voice\s*:?)\s*([A-Za-z0-9\s,&.]+)", clean_title, re.I)
    if feat_match:
        singer = feat_match.group(1).split("|")[0].split("-")[0].split("(")[0].strip()
        if 2 <= len(singer) <= 45:
            return singer

    # If title has " - ", second part often has artist/movie info
    if " - " in clean_title:
        parts = clean_title.split(" - ", 1)
        after_dash = parts[1].split("|")[0].split("(")[0].strip()
        # Check if channel is a label; if so, use artist part or channel
        if any(lbl in clean_channel.lower() for lbl in MUSIC_LABELS):
            return after_dash[:45] if len(after_dash) <= 45 else clean_channel

    return clean_channel


def is_music_label_channel(channel_name: str, title: str = "") -> bool:
    """Checks if track belongs to a recognized music label / official music channel."""
    ch = (channel_name or "").lower()
    t = (title or "").lower()

    if any(label in ch for label in MUSIC_LABELS):
        return True
    if any(tag in t for tag in ("official video", "official audio", "lyric video", "lyrical", "audio")):
        return True
    if any(word in ch for word in ("music", "records", "vevo", "audio")):
        return True
    return False


def is_actual_song(title: str, channel: str, duration_sec: int, strict_song_length: bool = True) -> bool:
    """Allows only actual songs (blocks movies, shorts, memes, compilations, >30 min)."""
    if duration_sec <= 0 or duration_sec > MAX_DURATION_SECONDS:
        return False

    if strict_song_length:
        if duration_sec < MIN_SONG_SECONDS or duration_sec > MAX_IDEAL_SONG_SECONDS:
            return False

    t_low = (title or "").lower()
    ch_low = (channel or "").lower()
    combined = f"{t_low} {ch_low}"

    # Block hashtags/shorts/non-song keywords
    if "#" in t_low:
        return False
    if any(bad in combined for bad in BLOCKED_KEYWORDS):
        return False

    return True


def label_priority_score(item: dict) -> int:
    """Higher score = appears higher in search results (Music labels first)."""
    score = 0
    if item.get("is_label"):
        score += 100
    ch = item.get("channel", "").lower()
    if any(main_lbl in ch for main_lbl in ("t-series", "sony music", "zee music", "tips", "saregama", "yrf", "vevo")):
        score += 50
    dur = item.get("duration_sec", 0)
    if 90 <= dur <= 480:
        score += 20
    return score


def format_song_button(item: dict, max_len: int = 40) -> str:
    """Clean button label with duration, badge, and song title."""
    badge = "🏷️" if item.get("is_label") else "🎵"
    clean_title = html.unescape(item["title"]).strip()
    if len(clean_title) > max_len:
        clean_title = clean_title[:max_len].rstrip() + "..."
    return f"{badge} {item['duration_str']} • {clean_title}"


async def normalize_or_correct_query(raw_query: str) -> str:
    """Auto-corrects spelling typos using YouTube/Google query suggestions."""
    cleaned = re.sub(r"\s+", " ", raw_query).strip()
    session = await get_http_session()
    suggest_url = "https://suggestqueries.google.com/complete/search"
    params = {"client": "firefox", "ds": "yt", "q": f"{cleaned} song"}
    try:
        async with session.get(suggest_url, params=params, timeout=6) as resp:
            if resp.status == 200:
                data = await resp.json(content_type=None)
                if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list) and data[1]:
                    suggestion = str(data[1][0])
                    if not cleaned.lower().endswith("song") and suggestion.lower().endswith(" song"):
                        suggestion = suggestion[:-5].strip()
                    return suggestion or cleaned
    except Exception:
        pass
    return cleaned


async def _yt_search_raw(query: str, max_results: int = 25, add_song_suffix: bool = True) -> list[dict]:
    """Queries YouTube Data API v3 for music videos and fetches metadata/durations."""
    session = await get_http_session()
    q_text = f"{query} song" if add_song_suffix and "song" not in query.lower() else query

    search_url = "https://www.googleapis.com/youtube/v3/search"
    search_params = {
        "part": "snippet",
        "q": q_text,
        "type": "video",
        "videoCategoryId": "10",  # Music category
        "maxResults": max_results,
        "key": YT_API_KEY,
    }

    async with session.get(search_url, params=search_params, timeout=12) as resp:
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
    async with session.get(videos_url, params=videos_params, timeout=12) as v_resp:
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

        if not is_actual_song(title, channel, dur_sec, strict_song_length=True):
            continue

        is_label = is_music_label_channel(channel, title)
        singer = extract_singer_name(title, channel)
        info = {
            "id": vid,
            "title": title,
            "singer": singer,
            "channel": channel,
            "duration_str": dur_str,
            "duration_sec": dur_sec,
            "is_label": is_label,
            "thumb_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        }
        parsed.append(info)

    parsed.sort(key=label_priority_score, reverse=True)
    for item in parsed:
        cache_video(item)

    return parsed


async def search_songs(raw_query: str) -> tuple[list[dict], str]:
    """Searches songs with automatic spelling correction & music label priority."""
    corrected_query = await normalize_or_correct_query(raw_query)
    results = await _yt_search_raw(corrected_query, max_results=25, add_song_suffix=True)

    if not results and corrected_query.lower() != raw_query.lower():
        results = await _yt_search_raw(raw_query, max_results=25, add_song_suffix=True)
        used_query = raw_query
    else:
        used_query = corrected_query

    label_tracks = [r for r in results if r.get("is_label")]
    final_list = label_tracks if len(label_tracks) >= 3 else results
    return final_list[:10], used_query


async def fetch_india_music_trending() -> list[dict]:
    """Fetches ONLY actual songs trending in India (10 songs per page)."""
    global TRENDING_CACHE
    session = await get_http_session()

    url = "https://www.googleapis.com/youtube/v3/videos"
    params = {
        "part": "snippet,contentDetails",
        "chart": "mostPopular",
        "regionCode": "IN",
        "videoCategoryId": "10",  # Music
        "maxResults": 40,
        "key": YT_API_KEY,
    }

    songs = []
    seen_ids = set()

    async with session.get(url, params=params, timeout=12) as resp:
        if resp.status == 200:
            data = await resp.json()
            for v in data.get("items", []):
                vid = v["id"]
                if vid in seen_ids:
                    continue
                snippet = v.get("snippet", {})
                content = v.get("contentDetails", {})

                title = html.unescape(snippet.get("title", "Unknown Song"))
                channel = html.unescape(snippet.get("channelTitle", "YouTube Music"))
                dur_str, dur_sec = parse_iso_duration(content.get("duration", ""))

                if not is_actual_song(title, channel, dur_sec, strict_song_length=True):
                    continue

                seen_ids.add(vid)
                info = {
                    "id": vid,
                    "title": title,
                    "singer": extract_singer_name(title, channel),
                    "channel": channel,
                    "duration_str": dur_str,
                    "duration_sec": dur_sec,
                    "is_label": is_music_label_channel(channel, title),
                    "thumb_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                }
                songs.append(info)
                cache_video(info)

    # If chart returned fewer than 20 clean songs, top up with top India music songs
    if len(songs) < 20:
        extra = await _yt_search_raw("top hindi punjabi songs india", max_results=25, add_song_suffix=False)
        for item in extra:
            if item["id"] not in seen_ids:
                seen_ids.add(item["id"])
                songs.append(item)

    if songs:
        TRENDING_CACHE = songs
    return TRENDING_CACHE


def build_trending_page(songs: list[dict], page: int) -> tuple[str, InlineKeyboardMarkup]:
    """Builds page text and buttons with 10 songs per page."""
    total_pages = max(1, (len(songs) + SONGS_PER_PAGE - 1) // SONGS_PER_PAGE)
    page = max(1, min(page, total_pages))

    start_idx = (page - 1) * SONGS_PER_PAGE
    end_idx = start_idx + SONGS_PER_PAGE
    page_songs = songs[start_idx:end_idx]

    lines = [
        "🇮🇳 **YouTube India — Trending Songs**",
        f"📄 **Page {page} of {total_pages}** • *10 Songs per Page*\n",
    ]
    keyboard = []

    for idx, song in enumerate(page_songs, start=start_idx + 1):
        lines.append(f"`{idx:02d}.` **{song['title']}** — *{song['singer']}* (`{song['duration_str']}`)")
        keyboard.append([
            InlineKeyboardButton(
                text=format_song_button(song),
                callback_data=f"dl|{song['id']}",
            )
        ])

    nav_row = []
    if page > 1:
        nav_row.append(InlineKeyboardButton("◀️ Prev", callback_data=f"trend|{page - 1}"))
    nav_row.append(InlineKeyboardButton(f"Page {page}/{total_pages}", callback_data="noop"))
    if page < total_pages:
        nav_row.append(InlineKeyboardButton("Next ▶️", callback_data=f"trend|{page + 1}"))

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
        f"🎧 **Welcome to i'm Music Bot**\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎶 **Features:**\n"
        f"• 🔎 **Smart Search**: Spelling galat ho toh bhi auto-fix karke songs dhoondhta hai\n"
        f"• 🏷️ **Music Label Only**: Verified music labels & official tracks allowed\n"
        f"• ⏱️ **Max 30 Min Limit**: Sirf songs — movies, shorts & long videos blocked\n"
        f"• 💎 **320kbps HQ MP3**: Fast & high-quality audio direct chat mein\n"
        f"• 🔥 **India Trending**: `/trending` se India ke trending songs dekhein (10/page)\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"✍️ *Kisi bhi song ka naam likh kar send karein!*"
    )
    await update.message.reply_text(welcome_msg, parse_mode="Markdown")


async def trending_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    status = await update.message.reply_text("🔥 Loading India trending songs...")
    songs = await fetch_india_music_trending()

    if not songs:
        await status.edit_text("❌ Trending songs abhi load nahi ho paaye. Thodi der baad try karein.")
        return

    text, markup = build_trending_page(songs, page=1)
    await status.delete()
    await update.message.reply_text(text, reply_markup=markup, parse_mode="Markdown")


async def handle_song_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    raw_query = update.message.text.strip()
    if not raw_query:
        return

    status_msg = await update.message.reply_text("🎧 Searching songs...")
    results, matched_query = await search_songs(raw_query)

    if not results:
        await status_msg.edit_text(
            "⚠️ Koi valid music-label song (≤ 30 min) nahi mila.\n"
            "Kripya song ka naam likh kar dobara try karein."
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
        f"🎶 **Results for:** `{raw_query}`{note}\n"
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

    if data.startswith("trend|"):
        await query.answer()
        target_page = int(data.split("|", 1)[1])
        songs = TRENDING_CACHE or await fetch_india_music_trending()
        if not songs:
            await query.message.reply_text("❌ Trending list expired. Send `/trending` again.", parse_mode="Markdown")
            return
        text, markup = build_trending_page(songs, page=target_page)
        await query.edit_message_text(text=text, reply_markup=markup, parse_mode="Markdown")
        return

    if not data.startswith("dl|"):
        await query.answer()
        return

    await query.answer("⚡ Fetching 320kbps MP3...")
    video_id = data.split("|", 1)[1]
    meta = VIDEO_CACHE.get(video_id)

    if not meta:
        await query.message.reply_text("⚠️ Session expired. Kripya song dobara search karein.")
        return

    if meta["duration_sec"] > MAX_DURATION_SECONDS or not is_actual_song(
        meta["title"], meta["channel"], meta["duration_sec"], strict_song_length=False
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
        f"⏳ **Preparing 320kbps MP3**\n🎵 *{meta['title']}*",
        parse_mode="Markdown",
    )

    mp3_path = None
    thumb_path = None

    try:
        session = await get_http_session()

        # 1. Fetch formats from Worker API
        async with session.get(f"{WORKER_API}{yt_link}", timeout=45) as resp:
            if resp.status != 200:
                await status_msg.edit_text(f"❌ Worker API Error (HTTP {resp.status}).")
                return
            api_json = await resp.json(content_type=None)

        dl_url = extract_320kbps_url(api_json)
        if not dl_url:
            await status_msg.edit_text("❌ Is song ke liye 320kbps audio-only link available nahi hai.")
            return

        await status_msg.edit_text(
            f"⬇️ **Downloading 320kbps MP3...**\n🎵 *{meta['title']}*",
            parse_mode="Markdown",
        )

        # 2. Download MP3 stream quickly in 128KB chunks
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp_mp3:
            mp3_path = tmp_mp3.name

        async with session.get(dl_url, allow_redirects=True, timeout=90) as audio_resp:
            if audio_resp.status != 200:
                await status_msg.edit_text(f"❌ Download failed (HTTP {audio_resp.status}).")
                return

            if "text/html" in audio_resp.headers.get("Content-Type", "").lower():
                await status_msg.edit_text("❌ Invalid audio stream received.")
                return

            with open(mp3_path, "wb") as f:
                async for chunk in audio_resp.content.iter_chunked(131072):
                    if chunk:
                        f.write(chunk)

        if os.path.getsize(mp3_path) < 10240:
            await status_msg.edit_text("❌ Downloaded MP3 file empty/corrupt hai.")
            return

        # 3. Download thumbnail
        try:
            async with session.get(meta["thumb_url"], timeout=10) as t_resp:
                if t_resp.status == 200:
                    with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as tmp_thumb:
                        thumb_path = tmp_thumb.name
                        tmp_thumb.write(await t_resp.read())
        except Exception:
            thumb_path = None

        # Build exact requested caption
        bot_username = (context.bot.username or "").lstrip("@")
        bot_link = f"https://t.me/{bot_username}" if bot_username else "https://t.me"

        safe_title = meta["title"].replace("[", "").replace("]", "")
        safe_singer = meta["singer"].replace("[", "").replace("]", "")

        caption = (
            f"Title: {safe_title}\n"
            f"Singer: {safe_singer}\n\n"
            f"[i'm Music]({bot_link}) | [info]({yt_link})"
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
                    performer=meta["singer"],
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

    logger.info("i'm Music Bot is live...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
