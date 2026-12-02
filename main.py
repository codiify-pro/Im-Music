import os
import re
import html
import asyncio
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

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# In-memory cache for video metadata (video_id -> dict)
VIDEO_CACHE: dict[str, dict] = {}
MAX_CACHE_SIZE = 500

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
        self.wfile.write(b"Bot is running!")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


# ================= HELPER FUNCTIONS =================
def parse_iso_duration(iso_duration: str) -> tuple[str, int]:
    """Converts ISO 8601 duration (e.g., PT2M53S) to ('2:53', 173)."""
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


def format_button_text(duration_str: str, title: str, max_len: int = 44) -> str:
    """Formats button label like: • 2:53 • Kesariya - Brahmāstra..."""
    clean_title = html.unescape(title).strip()
    if len(clean_title) > max_len:
        clean_title = clean_title[:max_len].rstrip() + "..."
    return f"• {duration_str} • {clean_title}"


async def search_youtube(query: str, max_results: int = 10) -> list[dict]:
    """Searches YouTube via Data API v3 and fetches exact video durations."""
    search_url = "https://www.googleapis.com/youtube/v3/search"
    search_params = {
        "part": "snippet",
        "q": query,
        "type": "video",
        "maxResults": max_results,
        "key": YT_API_KEY,
    }

    async with aiohttp.ClientSession() as session:
        async with session.get(search_url, params=search_params, timeout=15) as resp:
            if resp.status != 200:
                err_text = await resp.text()
                logger.error(f"YouTube Search Error ({resp.status}): {err_text}")
                return []
            search_data = await resp.json()

        items = search_data.get("items", [])
        video_ids = [
            item["id"]["videoId"]
            for item in items
            if item.get("id", {}).get("videoId")
        ]
        if not video_ids:
            return []

        # Fetch durations & channel details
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

    results = []
    for v in videos_data.get("items", []):
        vid = v["id"]
        snippet = v.get("snippet", {})
        content = v.get("contentDetails", {})

        title = html.unescape(snippet.get("title", "Unknown Title"))
        channel = html.unescape(snippet.get("channelTitle", "YouTube"))
        dur_str, dur_sec = parse_iso_duration(content.get("duration", ""))
        thumb_url = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"

        info = {
            "id": vid,
            "title": title,
            "channel": channel,
            "duration_str": dur_str,
            "duration_sec": dur_sec,
            "thumb_url": thumb_url,
        }
        results.append(info)

        if len(VIDEO_CACHE) >= MAX_CACHE_SIZE:
            VIDEO_CACHE.pop(next(iter(VIDEO_CACHE)))
        VIDEO_CACHE[vid] = info

    return results


def extract_320kbps_url(api_json) -> str | None:
    """Extracts the 320kbps audio-only download link from Worker JSON."""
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

    audio_formats = [
        f for f in formats
        if isinstance(f, dict) and str(f.get("kind", "")).lower() == "audio-only" and f.get("download")
    ]

    # 1. Priority: MP3-320kbps
    for item in audio_formats:
        label = str(item.get("label", "")).lower()
        if "320" in label:
            return item["download"]

    # 2. Fallback: 192kbps or any other audio-only format
    for item in audio_formats:
        label = str(item.get("label", "")).lower()
        if "192" in label:
            return item["download"]

    if audio_formats:
        return audio_formats[0]["download"]

    return None


# ================= BOT HANDLERS =================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome_text = (
        "🎵 **Welcome to Music Bot!**\n\n"
        "Kisi bhi song ka naam likh kar bhejo — main YouTube se search karke "
        "**320kbps MP3** download karke bhej dunga! 🎧"
    )
    await update.message.reply_text(welcome_text, parse_mode="Markdown")


async def handle_song_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    query = update.message.text.strip()
    if not query:
        return

    status_msg = await update.message.reply_text("🔍 Searching...")

    results = await search_youtube(query, max_results=10)
    if not results:
        await status_msg.edit_text("❌ Koi song nahi mila. Doosra naam try karein.")
        return

    keyboard = []
    for item in results:
        btn_text = format_button_text(item["duration_str"], item["title"])
        keyboard.append([
            InlineKeyboardButton(text=btn_text, callback_data=f"dl|{item['id']}")
        ])

    reply_markup = InlineKeyboardMarkup(keyboard)
    await status_msg.delete()
    await update.message.reply_text(
        f"🎶 Results for: **{query}**",
        reply_markup=reply_markup,
        parse_mode="Markdown",
        reply_to_message_id=update.message.message_id,
    )


async def handle_download_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data or ""
    if not data.startswith("dl|"):
        return

    video_id = data.split("|", 1)[1]
    yt_link = f"https://youtu.be/{video_id}"
    meta = VIDEO_CACHE.get(video_id, {
        "title": "Audio Track",
        "channel": "YouTube",
        "duration_sec": 0,
        "thumb_url": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
    })

    status_msg = await query.message.reply_text("⏳ Fetching 320kbps MP3 link...")

    mp3_path = None
    thumb_path = None

    try:
        timeout = aiohttp.ClientTimeout(total=120)
        async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
            # Step 1: Call Worker API
            api_endpoint = f"{WORKER_API}{yt_link}"
            async with session.get(api_endpoint) as resp:
                if resp.status != 200:
                    await status_msg.edit_text(f"❌ Worker API Error: HTTP {resp.status}")
                    return
                api_json = await resp.json(content_type=None)

            dl_url = extract_320kbps_url(api_json)
            if not dl_url:
                await status_msg.edit_text("❌ 320kbps audio link is video ke liye available nahi hai.")
                return

            await status_msg.edit_text("⬇️ Downloading 320kbps MP3...")

            # Step 2: Download MP3 stream to temp file
            with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp_mp3:
                mp3_path = tmp_mp3.name

            async with session.get(dl_url, allow_redirects=True) as audio_resp:
                if audio_resp.status != 200:
                    await status_msg.edit_text(f"❌ Failed to download MP3 stream ({audio_resp.status})")
                    return

                content_type = audio_resp.headers.get("Content-Type", "").lower()
                if "text/html" in content_type:
                    await status_msg.edit_text("❌ Invalid audio stream received from server.")
                    return

                with open(mp3_path, "wb") as f:
                    async for chunk in audio_resp.content.iter_chunked(65536):
                        if chunk:
                            f.write(chunk)

            if os.path.getsize(mp3_path) < 10240:
                await status_msg.edit_text("❌ Downloaded file corrupt/empty hai.")
                return

            # Step 3: Download Thumbnail (optional)
            try:
                async with session.get(meta["thumb_url"]) as t_resp:
                    if t_resp.status == 200:
                        with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as tmp_thumb:
                            thumb_path = tmp_thumb.name
                            tmp_thumb.write(await t_resp.read())
            except Exception:
                thumb_path = None

        await status_msg.edit_text("📤 Uploading to Telegram...")

        # Step 4: Send Audio to User
        with open(mp3_path, "rb") as audio_file:
            thumb_file = open(thumb_path, "rb") if thumb_path else None
            try:
                await context.bot.send_audio(
                    chat_id=query.message.chat_id,
                    audio=audio_file,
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
        logger.exception("Download/Send failed")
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

    # Start background health server for Render Web Service
    Thread(target=start_health_server, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_song_query))
    app.add_handler(CallbackQueryHandler(handle_download_callback))

    logger.info("Bot started successfully...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
