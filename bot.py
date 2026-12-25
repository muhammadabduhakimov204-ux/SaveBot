import asyncio
import base64
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatAction, ChatType
from aiogram.filters import Command, CommandStart
from aiogram.types import FSInputFile, Message
from dotenv import load_dotenv
import yt_dlp

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("savebot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "8080"))
MAX_TELEGRAM_FILE_BYTES = 49 * 1024 * 1024  # 49 MB safe limit under Telegram's 50 MB cap
DOWNLOAD_SEMAPHORE = asyncio.Semaphore(3)
RATE_LIMIT_RETRY_DELAYS = (5, 15)  # seconds to wait before retrying after HTTP 429

URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
SUPPORTED_DOMAINS = (
    "instagram.com",
    "instagr.am",
    "youtube.com",
    "youtu.be",
    "facebook.com",
    "fb.watch",
    "fb.com",
    "tiktok.com",
)

router = Router()


def extract_supported_url(text: str) -> str | None:
    """Return the first supported Instagram, YouTube, Facebook, or TikTok URL in text."""
    for match in URL_REGEX.findall(text):
        url = match.rstrip(").,!?")
        host = (urlparse(url).hostname or "").lower()
        if any(host == domain or host.endswith(f".{domain}") for domain in SUPPORTED_DOMAINS):
            return url
    return None


def is_youtube_url(url: str) -> bool:
    """Return True if the URL points to YouTube."""
    host = (urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith(f".{domain}") for domain in ("youtube.com", "youtu.be"))


def is_instagram_url(url: str) -> bool:
    """Return True if the URL points to Instagram."""
    host = (urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith(f".{domain}") for domain in ("instagram.com", "instagr.am"))


def is_tiktok_url(url: str) -> bool:
    """Return True if the URL points to TikTok (including vm./vt. short links)."""
    host = (urlparse(url).hostname or "").lower()
    return host == "tiktok.com" or host.endswith(".tiktok.com")


class _YdlLogger:
    """Forward yt-dlp warnings and errors to the application logger."""

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            logger.debug(msg)

    def warning(self, msg: str) -> None:
        logger.warning("yt-dlp: %s", msg)

    def error(self, msg: str) -> None:
        logger.error("yt-dlp: %s", msg)


def _resolve_cookiefile(output_dir: str, env_name: str) -> str | None:
    """Return path to a Netscape cookies file if configured via file or the given env variable."""
    cookies_path = os.getenv("COOKIES_FILE", "").strip()
    if cookies_path and os.path.isfile(cookies_path):
        return cookies_path

    default_cookies = Path("cookies.txt")
    if default_cookies.is_file():
        return str(default_cookies)

    raw_cookies = os.getenv(env_name, "").strip()
    if not raw_cookies:
        return None

    # Support either raw Netscape cookies text or base64-encoded cookies.txt
    if "\t" not in raw_cookies and "Netscape" not in raw_cookies:
        try:
            raw_cookies = base64.b64decode(raw_cookies).decode("utf-8")
        except Exception:
            logger.warning("%s is not valid base64 or Netscape cookie text.", env_name)
            return None

    target = Path(output_dir) / "cookies.txt"
    target.write_text(raw_cookies.replace("\\n", "\n"), encoding="utf-8")
    return str(target)


def _build_ydl_options(
    output_dir: str,
    cookiefile: str | None = None,
    player_clients: list[str] | None = None,
    prefer_h264: bool = False,
) -> dict[str, Any]:
    """Build yt-dlp options tuned for Telegram's 50 MB video limit."""
    has_ffmpeg = shutil.which("ffmpeg") is not None
    if has_ffmpeg:
        format_selector = (
            "bestvideo[ext=mp4][filesize<45M]+bestaudio[ext=m4a]/"
            "bestvideo[ext=mp4][filesize_approx<45M]+bestaudio[ext=m4a]/"
            "best[ext=mp4][filesize<49M]/"
            "best[ext=mp4][filesize_approx<49M]/"
            "best[filesize<49M]/"
            "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
            "best[height<=720][ext=mp4]/"
            "best[ext=mp4]/best"
        )
    else:
        format_selector = (
            "best[ext=mp4][filesize<49M]/"
            "best[ext=mp4][filesize_approx<49M]/"
            "best[filesize<49M]/"
            "best[height<=720][ext=mp4]/"
            "best[ext=mp4]/best"
        )

    opts: dict[str, Any] = {
        "format": format_selector,
        "outtmpl": os.path.join(output_dir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "logger": _YdlLogger(),
        "socket_timeout": 30,
        "retries": 2,
        "max_filesize": MAX_TELEGRAM_FILE_BYTES,
    }
    if prefer_h264:
        opts["format_sort"] = ["vcodec:h264"]
    if has_ffmpeg:
        opts["merge_output_format"] = "mp4"
    if cookiefile:
        opts["cookiefile"] = cookiefile
    if player_clients:
        opts["extractor_args"] = {"youtube": {"player_client": player_clients}}
    return opts


def _extract_with_ydl(url: str, output_dir: str, opts: dict[str, Any]) -> dict[str, Any]:
    """Run yt-dlp extraction and locate the downloaded file."""
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if info is None:
            raise RuntimeError("Video ma'lumotlarini olib bo'lmadi.")

        if "entries" in info and info["entries"]:
            info = info["entries"][0]

        file_path = ydl.prepare_filename(info)
        if not os.path.exists(file_path):
            # If ffmpeg merged into .mp4, find the resulting file in output_dir
            mp4_candidate = os.path.splitext(file_path)[0] + ".mp4"
            if os.path.exists(mp4_candidate):
                file_path = mp4_candidate
            else:
                files = [
                    os.path.join(output_dir, f)
                    for f in os.listdir(output_dir)
                    if not f.endswith(".part") and os.path.basename(f) != "cookies.txt"
                ]
                if not files:
                    raise FileNotFoundError("Yuklangan video fayli topilmadi.")
                file_path = files[0]

        return {
            "path": file_path,
            "title": info.get("title") or "Video",
            "duration": int(info["duration"]) if info.get("duration") else None,
            "width": int(info["width"]) if info.get("width") else None,
            "height": int(info["height"]) if info.get("height") else None,
        }


def _is_rate_limited(err_text: str) -> bool:
    """Return True if the site answered with HTTP 429 (too many requests)."""
    err_lower = err_text.lower()
    return "http error 429" in err_lower or "too many requests" in err_lower


def _download_sync(url: str, output_dir: str) -> dict[str, Any]:
    """Download video synchronously using yt-dlp (called inside a worker thread)."""
    cookiefile = _resolve_cookiefile(output_dir, "YOUTUBE_COOKIES") if is_youtube_url(url) else None

    if is_youtube_url(url):
        attempts: list[tuple[str | None, list[str] | None]] = []
        if cookiefile:
            attempts.append((cookiefile, ["web", "mweb", "android"]))
        else:
            attempts.append((None, None))
        # Fallback clients if default YouTube extraction hits bot check or missing JS challenge
        attempts.append((None, ["android_vr", "tv", "mweb"]))

        last_exc: Exception | None = None
        for idx, (attempt_cookies, clients) in enumerate(attempts):
            opts = _build_ydl_options(output_dir, cookiefile=attempt_cookies, player_clients=clients)
            try:
                return _extract_with_ydl(url, output_dir, opts)
            except yt_dlp.utils.DownloadError as exc:
                last_exc = exc
                err_lower = str(exc).lower()
                # Do not retry if the video itself is private, removed, or too large
                if any(
                    marker in err_lower
                    for marker in ("private video", "video unavailable", "has been removed", "max-filesize")
                ):
                    raise
                if idx + 1 < len(attempts):
                    logger.info("Retrying YouTube download with fallback clients for %s", url)
        assert last_exc is not None
        raise last_exc

    if is_instagram_url(url):
        instagram_cookies = _resolve_cookiefile(output_dir, "INSTAGRAM_COOKIES")
        if instagram_cookies:
            try:
                return _extract_with_ydl(url, output_dir, _build_ydl_options(output_dir, cookiefile=instagram_cookies))
            except yt_dlp.utils.DownloadError as exc:
                # Expired or malformed cookies must not break links that work anonymously
                logger.warning("Instagram download with cookies failed, retrying without them: %s", exc)

    # TikTok also serves H.265, which some Telegram clients cannot play
    prefer_h264 = is_tiktok_url(url)

    # Instagram/Facebook/TikTok often rate-limit shared cloud IPs temporarily (HTTP 429)
    for delay in RATE_LIMIT_RETRY_DELAYS:
        try:
            return _extract_with_ydl(url, output_dir, _build_ydl_options(output_dir, prefer_h264=prefer_h264))
        except yt_dlp.utils.DownloadError as exc:
            if not _is_rate_limited(str(exc)):
                raise
            logger.info("Rate limited (429), retrying in %ss: %s", delay, url)
            time.sleep(delay)
    return _extract_with_ydl(url, output_dir, _build_ydl_options(output_dir, prefer_h264=prefer_h264))


def _format_download_error(err_text: str) -> str:
    """Map yt-dlp DownloadError text to a clear Uzbek error message."""
    err_lower = err_text.lower()
    if _is_rate_limited(err_text):
        return (
            "⏳ Sayt bot serverini vaqtincha chekladi (juda ko'p so'rov). "
            "Havolangizda xato yo'q — birozdan keyin qayta yuboring."
        )
    if "file is larger than max-filesize" in err_lower or "requested format is not available" in err_lower:
        return "❌ Video hajmi 50 MB dan katta yoki yuklab olish uchun mos format topilmadi."
    if "not a bot" in err_lower or "sign in to confirm" in err_lower:
        return (
            "❌ YouTube server IP-manzilini chekladi (bot tekshiruvi). "
            "Serverga YOUTUBE_COOKIES qo'shish kerak."
        )
    if "private video" in err_lower or "this video is private" in err_lower:
        return "❌ Bu video yopiq (private). Faqat ochiq videolarni yuklab olish mumkin."
    if "video unavailable" in err_lower or "has been removed" in err_lower:
        return "❌ Video topilmadi yoki o'chirilgan."
    if "confirm your age" in err_lower or "age-restricted" in err_lower:
        return "❌ Bu video yosh chekloviga (18+) ega."
    return "❌ Videoni yuklab bo'lmadi. Havola to'g'ri va video ochiq (private emas) ekanligini tekshiring."


@router.message(CommandStart())
async def handle_start(message: Message) -> None:
    await message.answer(
        "Assalomu alaykum! 👋\n\n"
        "Menga **Instagram**, **YouTube**, **Facebook** yoki **TikTok** video havolasini (ssilkasini) yuboring — "
        "men uni sizga video ko'rinishida yuklab beraman.\n\n"
        "ℹ️ Telegram botlari orqali maksimal **50 MB** gacha bo'lgan videolarni yuborish mumkin.",
        parse_mode="Markdown",
    )


@router.message(Command("help"))
async def handle_help(message: Message) -> None:
    await message.answer(
        "📌 Qanday foydalaniladi:\n"
        "1. Instagram (Reels, Post), YouTube (Video, Shorts), Facebook yoki TikTok'dan video havolasini nusxalang.\n"
        "2. Havolani shu botga yuboring.\n"
        "3. Biroz kuting — video tayyor bo'lgach yuboriladi."
    )


@router.message(F.text)
async def handle_text(message: Message, bot: Bot) -> None:
    url = extract_supported_url(message.text or "")
    if not url:
        # In groups, stay silent on ordinary conversation
        if message.chat.type != ChatType.PRIVATE:
            return
        await message.reply(
            "Iltimos, **Instagram**, **YouTube**, **Facebook** yoki **TikTok** video havolasini yuboring.",
            parse_mode="Markdown",
        )
        return

    status_msg = await message.reply("⏳ Video yuklanmoqda, biroz kuting...")

    try:
        async with DOWNLOAD_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="savebot_") as temp_dir:
                result = await asyncio.to_thread(_download_sync, url, temp_dir)
                video_path = Path(result["path"])
                file_size = video_path.stat().st_size

                if file_size > 50 * 1024 * 1024:
                    await status_msg.edit_text(
                        "❌ Kechirasiz, bu video hajmi 50 MB dan katta. "
                        "Telegram botlari 50 MB dan katta videolarni yubora olmaydi."
                    )
                    return

                await bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.UPLOAD_VIDEO)
                caption = result["title"][:200]
                await message.answer_video(
                    video=FSInputFile(video_path),
                    caption=caption,
                    duration=result["duration"],
                    width=result["width"],
                    height=result["height"],
                    supports_streaming=True,
                )
        await status_msg.delete()
    except yt_dlp.utils.DownloadError as exc:
        logger.warning("Download failed for %s: %s", url, exc)
        await status_msg.edit_text(_format_download_error(str(exc)))
    except Exception as exc:
        logger.exception("Unexpected error while processing %s: %s", url, exc)
        await status_msg.edit_text("❌ Xatolik yuz berdi. Keyinroq qayta urinib ko'ring.")


async def start_health_server() -> web.AppRunner:
    """Run a minimal HTTP server so free PaaS hosts (Render/Koyeb/HF) see an open port."""
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="SaveBot is running")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Health server listening on 0.0.0.0:%s", PORT)
    return runner


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is not set.")

    # Allow up to 5 minutes for uploading larger videos (up to 50 MB) on slower PaaS networks
    session = AiohttpSession(timeout=300)
    bot = Bot(token=BOT_TOKEN, session=session)
    dp = Dispatcher()
    dp.include_router(router)

    health_runner = await start_health_server()
    try:
        logger.info("Starting SaveBot polling...")
        await dp.start_polling(bot)
    finally:
        await health_runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
