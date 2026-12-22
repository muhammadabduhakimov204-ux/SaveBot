import asyncio
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatAction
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

URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
SUPPORTED_DOMAINS = (
    "instagram.com",
    "instagr.am",
    "youtube.com",
    "youtu.be",
    "facebook.com",
    "fb.watch",
    "fb.com",
)

router = Router()


def extract_supported_url(text: str) -> str | None:
    """Return the first supported Instagram, YouTube, or Facebook URL in text."""
    for match in URL_REGEX.findall(text):
        url = match.rstrip(").,!?")
        host = (urlparse(url).hostname or "").lower()
        if any(host == domain or host.endswith(f".{domain}") for domain in SUPPORTED_DOMAINS):
            return url
    return None


def _build_ydl_options(output_dir: str) -> dict[str, Any]:
    """Build yt-dlp options tuned for Telegram's 50 MB video limit."""
    has_ffmpeg = shutil.which("ffmpeg") is not None
    if has_ffmpeg:
        format_selector = (
            "bestvideo[ext=mp4][filesize<45M]+bestaudio[ext=m4a]/"
            "best[ext=mp4][filesize<49M]/"
            "best[filesize<49M]/"
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
        )
    else:
        format_selector = (
            "best[ext=mp4][filesize<49M]/"
            "best[filesize<49M]/"
            "best[ext=mp4]/best"
        )

    opts: dict[str, Any] = {
        "format": format_selector,
        "outtmpl": os.path.join(output_dir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 2,
        "max_filesize": MAX_TELEGRAM_FILE_BYTES,
    }
    if has_ffmpeg:
        opts["merge_output_format"] = "mp4"
    return opts


def _download_sync(url: str, output_dir: str) -> dict[str, Any]:
    """Download video synchronously using yt-dlp (called inside a worker thread)."""
    opts = _build_ydl_options(output_dir)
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
                    if not f.endswith(".part")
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


@router.message(CommandStart())
async def handle_start(message: Message) -> None:
    await message.answer(
        "Assalomu alaykum! 👋\n\n"
        "Menga **Instagram**, **YouTube** yoki **Facebook** video havolasini (ssilkasini) yuboring — "
        "men uni sizga video ko'rinishida yuklab beraman.\n\n"
        "ℹ️ Telegram botlari orqali maksimal **50 MB** gacha bo'lgan videolarni yuborish mumkin.",
        parse_mode="Markdown",
    )


@router.message(Command("help"))
async def handle_help(message: Message) -> None:
    await message.answer(
        "📌 Qanday foydalaniladi:\n"
        "1. Instagram (Reels, Post), YouTube (Video, Shorts) yoki Facebook'dan video havolasini nusxalang.\n"
        "2. Havolani shu botga yuboring.\n"
        "3. Biroz kuting — video tayyor bo'lgach yuboriladi."
    )


@router.message(F.text)
async def handle_text(message: Message, bot: Bot) -> None:
    url = extract_supported_url(message.text or "")
    if not url:
        await message.reply(
            "Iltimos, **Instagram**, **YouTube** yoki **Facebook** video havolasini yuboring.",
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
        err_text = str(exc)
        if "File is larger than max-filesize" in err_text or "Requested format is not available" in err_text:
            await status_msg.edit_text(
                "❌ Video hajmi 50 MB dan katta yoki yuklab olish uchun mos format topilmadi."
            )
        else:
            await status_msg.edit_text(
                "❌ Videoni yuklab bo'lmadi. Havola to'g'ri va video ochiq (private emas) ekanligini tekshiring."
            )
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

    bot = Bot(token=BOT_TOKEN)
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
