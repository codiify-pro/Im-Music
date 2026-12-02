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

MAX_DURATION_SECONDS = 30 * 60    # Max 30 minutes (1800s)
MIN_SONG_SECONDS = 90             # At least 1:30 (blocks 5s-60s shorts/clips)
MAX_SONG_SECONDS = 10 * 60        # Up to 10:00 (blocks long compilations/movies)
SONGS_PER_PAGE = 10               # Page 1 = 10 songs, Page 2 = 10 songs

MUSIC_LABELS = [
    "t-series", "tseries", "sony music", "zeemusiccompany", "zee music",
    "tips official", "tips", "saregama", "yrf", "yash raj films",
    "speed records", "white hill music", "venkateshwar", "aditya music",
    "lahari music", "anand audio", "junglee music", "eros now",
    "times music", "shemaroo", "saavn", "gaana", "vevo", "universal music",
    "warner music", "columbia records", "atlantic records", "republic records",
    "def jam", "island records", "bmg", "sony soundtracks", "punjabi hits",
    "desi melodies", "jjust music", "vyrl", "dmf", "hitz music",
]

BLOCKED_KEYWORDS = [
    "full movie", "hindi movie", "full hd movie", "movie hd", "south movie",
    "dubbed movie", "4k movie", "movie explained", "explained in", "trailer",
    "teaser", "analysis", "review", "reaction", "podcast", "interview",
    "camrip", "web-dl", "bluray", "part 1", "part 2", "complete film",
    "full film", "1 hour", "2 hours", "3 hours", "nonstop", "non-stop",
    "jukebox", "mashup", "megamix", "compilation", "shorts", "#shorts",
    "#trend", "#trending", "#viral", "#dance", "ranking", "best of",
    "moments", "transition", "generation", "tries", "remembers",
]

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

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


# ================= RENDER HEALTH SERVER =================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"i'm Music Bot is running!")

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
    clean_title = html.unescape(title).strip()
    clean_channel = html.unescape(channel).strip()

    feat_match = re.search(
        r"(?:ft\.?|feat\.?|singer\s*:?|by)\s*([A-Za-z0-9\s,&.]+)",
        clean_title,
        re.I,
    )
    if feat_match:
        singer = feat_match.group(1).split("|")[0].split("-")[0].split("(")[0].strip()
        if 2 <= len(singer) <= 45:
            return singer

    if " - " in clean_title:
        after_dash = clean_title.split(" - ", 1)[1].split("|")[0].split("(")[0].strip()
        if 2 <= len(after_dash) <= 45 and not any(
            w in after_dash.lower() for w in ("official", "video", "audio", "lyrical", "lyrics")
        ):
            return after_dash

    return clean_channel


def is_music_label_channel(channel_name: str, title: str = "") -> bool:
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
    if duration_sec <= 0 or duration_sec > MAX_DURATION_SECONDS:
        return False

    if strict_song_length:
        if duration_sec < MIN_SONG_SECONDS or duration_sec > MAX_SONG_SECONDS:
            return False

    t_low = (title or "").lower()
    ch_low = (channel or "").lower()
    combined = f"{t_low} {ch_low}"

    if "#" in t_low:
        return False
    if any(bad in combined for bad in BLOCKED_KEYWORDS):
        return False

    return True


def label_priority_score(item: dict) -> int:
    score = 0
    if item.get("is_label"):
        score += 100
    ch = item.get("channel", "").lower()
    if any(
        main_lbl in ch
        for main_lbl in ("t-series", "sony music", "zee music", "tips", "saregama", "yrf", "vevo")
    ):
        score += 50
    dur = item.get("duration_sec", 0)
    if 120 <= dur <= 420:
        score += 20
    return score


def format_song_button(item: dict, max_len: int = 38) -> str:
    badge = "💿" if item.get("is_label") else "🎶"
    clean_title = html.unescape(item["title"]).strip()
    if len(clean_title) > max_len:
        clean_title = clean_title[:max_len].rstrip() + "..."
    return f"{badge} {item['duration_str']} │ {clean_title}"


async def normalize_or_correct_query(raw_query: str) -> str:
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
    session = await get_http_session()
    q_text = f"{query} official song" if add_song_suffix and "song" not in query.lower() else query

    search_url = "https://www.googleapis.com/youtube/v3/search"
    search_params = {
        "part": "snippet",
        "q": q_text,
        "type": "video",
        "videoCategoryId": "10",
        "regionCode": "IN",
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
        info = {
            "id": vid,
            "title": title,
            "singer": extract_singer_name(title, channel),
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
    """Fetches ONLY real songs trending in India (10 songs per page)."""
    global TRENDING_CACHE
    session = await get_http_session()

    url = "https://www.googleapis.com/youtube/v3/videos"
    params = {
        "part": "snippet,contentDetails",
        "chart": "mostPopular",
        "regionCode": "IN",
        "videoCategoryId": "10",
        "maxResults": 40,
        "key": YT_API_KEY,
    }

    songs: list[dict] = []
    seen_ids: set[str] = set()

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
                if not is_music_label_channel(channel, title):
                    continue

                seen_ids.add(vid)
                info = {
                    "id": vid,
                    "title": title,
                    "singer": extract_singer_name(title, channel),
                    "channel": channel,
                    "duration_str": dur_str,
                    "duration_sec": dur_sec,
                    "is_label": True,
                    "thumb_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                }
                songs.append(info)
                cache_video(info)

    # Top up with verified India music label songs so Page 1 & Page 2 always have 10 pure songs each
    if len(songs) < 20:
        for q in ("latest hindi songs official", "latest punjabi songs official"):
            extra = await _yt_search_raw(q, max_results=20, add_song_suffix=False)
            for item in extra:
                if item["id"] not in seen_ids and item.get("is_label"):
                    seen_ids.add(item["id"])
                    songs.append(item)
                    if len(songs) >= 25:
                        break
            if len(songs) >= 25:
                break

    if songs:
        TRENDING_CACHE = songs
    return TRENDING_CACHE


def build_trending_page(songs: list[dict], page: int) -> tuple[str, InlineKeyboardMarkup]:
    total_pages = max(1, (len(songs) + SONGS_PER_PAGE - 1) // SONGS_PER_PAGE)
    page = max(1, min(page, total_pages))

    start_idx = (page - 1) * SONGS_PER_PAGE
    end_idx = start_idx + SONGS_PER_PAGE
    page_songs = songs[start_idx:end_idx]

    lines = [
        "🇮🇳 <b>YouTube India • Trending Songs</b>",
        f"📄 <b>Page {page} of {total_pages}</b>  •  <i>10 Songs / Page</i>",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    keyboard = []

    for idx, song in enumerate(page_songs, start=start_idx + 1):
        lines.append(
            f"<b>{idx:02d}.</b> {html.escape(song['title'])}\n"
            f"     🎤 <i>{html.escape(song['singer'])}</i>  •  <code>{song['duration_str']}</code>"
        )
        keyboard.append([
            InlineKeyboardButton(
                text=format_song_button(song),
                callback_data=f"dl|{song['id']}",
            )
        ])

    nav_row = []
    if page > 1:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"trend|{page - 1}"))
    nav_row.append(InlineKeyboardButton(f"✨ {page}/{total_pages}", callback_data="noop"))
    if page < total_pages:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"trend|{page + 1}"))

    keyboard.append(nav_row)
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def extract_320kbps_url(api_json) -> str | None:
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
        f"✨ <b>Namaste, {first_name}!</b> ✨\n"
        f"🎧 <b>Welcome to i'm Music Bot</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎶 <b>What You Get Here:</b>\n"
        f"• 🔍 <b>Smart Song Search:</b> Auto spelling fix &amp; clean song results\n"
        f"• 💿 <b>Music Label Only:</b> Verified music labels &amp; official tracks\n"
        f"• ⏱️ <b>Max 30 Min Limit:</b> Movies, shorts &amp; long videos blocked\n"
        f"• 🔊 <b>320kbps Studio Audio:</b> Fast high-quality MP3 in your chat\n"
        f"• 🔥 <b>India Trending:</b> Use <code>/trending</code> (10 songs per page)\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"✍️ <i>Send any song name to begin!</i>"
    )
    await update.message.reply_text(welcome_msg, parse_mode="HTML")


async def trending_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    status = await update.message.reply_text("🔥 Loading India trending songs...")
    songs = await fetch_india_music_trending()

    if not songs:
        await status.edit_text("❌ Trending songs abhi load nahi ho paaye. Thodi der baad try karein.")
        return

    text, markup = build_trending_page(songs, page=1)
    await status.delete()
    await update.message.reply_text(text, reply_markup=markup, parse_mode="HTML")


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
        note = f"\n✅ <i>Auto-corrected:</i> <code>{html.escape(matched_query)}</code>"

    header = (
        f"🎶 <b>Search Results:</b> <code>{html.escape(raw_query)}</code>{note}\n"
        f"💿 <i>Music Label Songs • Max 30 Min</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━"
    )

    await status_msg.delete()
    await update.message.reply_text(
        header,
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML",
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
            await query.message.reply_text("❌ Trending list expired. Send <code>/trending</code> again.", parse_mode="HTML")
            return
        text, markup = build_trending_page(songs, page=target_page)
        await query.edit_message_text(text=text, reply_markup=markup, parse_mode="HTML")
        return

    if not data.startswith("dl|"):
        await query.answer()
        return

    await query.answer("⚡ Preparing 320kbps MP3...")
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
            "⛔ <b>Conversion Blocked:</b> Sirf verified <b>Music Label</b> songs ka conversion allowed hai.",
            parse_mode="HTML",
        )
        return

    yt_link = f"https://youtu.be/{video_id}"
    status_msg = await query.message.reply_text(
        f"⏳ <b>Fetching 320kbps MP3...</b>\n🎵 <i>{html.escape(meta['title'])}</i>",
        parse_mode="HTML",
    )

    mp3_path = None
    thumb_path = None

    try:
        session = await get_http_session()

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
            f"⬇️ <b>Downloading 320kbps Audio...</b>\n🎵 <i>{html.escape(meta['title'])}</i>",
            parse_mode="HTML",
        )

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

        try:
            async with session.get(meta["thumb_url"], timeout=10) as t_resp:
                if t_resp.status == 200:
                    with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as tmp_thumb:
                        thumb_path = tmp_thumb.name
                        tmp_thumb.write(await t_resp.read())
        except Exception:
            thumb_path = None

        bot_username = (context.bot.username or "").lstrip("@")
        bot_link = f"https://t.me/{bot_username}" if bot_username else "https://t.me"

        caption = (
            f"<b>Title:</b> {html.escape(meta['title'])}\n"
            f"<b>Singer:</b> {html.escape(meta['singer'])}\n\n"
            f"<a href=\"{bot_link}\">i'm Music</a> | <a href=\"{yt_link}\">info</a>"
        )

        with open(mp3_path, "rb") as audio_file:
            thumb_file = open(thumb_path, "rb") if thumb_path else None
            try:
                await context.bot.send_audio(
                    chat_id=query.message.chat_id,
                    audio=audio_file,
                    caption=caption,
                    parse_mode="HTML",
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
        await status_msg.edit_text(f"❌ Error: {html.escape(str(e))}", parse_mode="HTML")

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
