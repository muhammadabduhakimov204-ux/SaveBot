# SaveBot — Instagram, YouTube, Facebook & TikTok Video Downloader

Telegram bot that downloads videos from **Instagram**, **YouTube**, **Facebook**, and **TikTok** links and sends them back as playable Telegram videos.

## Mahalliy (kompyuterda) ishga tushirish

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python bot.py
```

`.env` faylida `BOT_TOKEN` bo'lishi kerak (namuna: `.env.example`).

## Tekin serverga joylashtirish (24/7 ishlashi uchun)

> ⚠️ **Muhim xavfsizlik eslatmasi:** `.env` faylini GitHub'ga yuklamang (`.gitignore` uni yashiradi). `BOT_TOKEN` ni faqat serverning **Environment Variables** bo'limiga kiriting. Agar token ochiq chatda yuborilgan bo'lsa, `@BotFather` orqali `/revoke` qilib yangi token olish tavsiya etiladi.

### 1-usul: Koyeb (Tekin, Docker qo'llab-quvvatlaydi)
1. Loyihani GitHub'ga yuklang (`.env` siz).
2. [Koyeb](https://www.koyeb.com/) da ro'yxatdan o'ting va **Create Web Service** → **GitHub** ni tanlang.
3. Builder sifatida **Dockerfile** ni tanlang, instance turini **Free** qiling.
4. **Environment variables** bo'limida `BOT_TOKEN` ni qo'shing va **Deploy** bosing.

### 2-usul: Render (Tekin + UptimeRobot)
1. Loyihani GitHub'ga yuklang.
2. [Render](https://render.com/) da **New +** → **Blueprint** (yoki **Web Service** → **Docker**) ni tanlang (`render.yaml` tayyor).
3. `BOT_TOKEN` ni Environment Variable sifatida kiriting.
4. Render Free rejimi 15 daqiqa harakatsizlikdan keyin uxlab qolmasligi uchun [UptimeRobot](https://uptimerobot.com/) da har 5 daqiqada `https://<sizning-app>.onrender.com/health` manzilini ping qiladigan tekin monitor qo'shing.

## Instagram cookies (ixtiyoriy)

Instagram bulut serverlarini ko'pincha `429 Too Many Requests` bilan cheklaydi. Bot akkaunt cookies'i bilan yuklashi uchun:

1. Asosiy emas, **alohida** Instagram akkaunt oching (Instagram uni bloklashi mumkin) va brauzerda unga kiring.
2. `instagram.com` cookies'ini Netscape formatidagi `cookies.txt` fayliga eksport qiling.
3. Faylni base64 ga o'girib, nusxalang (PowerShell):
   ```powershell
   [Convert]::ToBase64String([IO.File]::ReadAllBytes("$HOME\Downloads\cookies.txt")) | Set-Clipboard
   ```
4. Render → **savebot** → **Environment** bo'limida `INSTAGRAM_COOKIES` nomi bilan saqlang.

> ⚠️ Cookies parol kabi maxfiy: GitHub'ga yuklamang va hech kimga yubormang.
