import os
import re
import json
import asyncio
import logging
import aiohttp
from aiohttp import web
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

# Log ayarları
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

# --- AYARLAR ---
TOKEN = os.getenv("BOT_TOKEN")
MY_CHAT_ID = int(os.getenv("MY_CHAT_ID", "0"))
PORT = int(os.getenv("PORT", "10000"))
CHECK_INTERVAL = 180  # 3 dakikada bir kontrol (180 saniye)
DATA_FILE = "tracked_accounts.json"

tracked_accounts = {
    "instagram": set(),
    "tiktok": set(),
}


def load_tracked_accounts() -> None:
    if not os.path.exists(DATA_FILE):
        return
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for platform in ("instagram", "tiktok"):
            items = data.get(platform, [])
            if isinstance(items, list):
                tracked_accounts[platform] = {
                    str(u).strip().lstrip("@").lower()
                    for u in items
                    if str(u).strip()
                }
    except Exception as e:
        logging.error(f"Takip listesi okunamadı: {e}")


def save_tracked_accounts() -> None:
    try:
        payload = {
            "instagram": sorted(tracked_accounts["instagram"]),
            "tiktok": sorted(tracked_accounts["tiktok"]),
        }
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Takip listesi kaydedilemedi: {e}")


# --- INSTAGRAM KESİN DOĞRULAMA ---
async def check_instagram_active(session: aiohttp.ClientSession, username: str) -> bool:
    username = username.strip().lstrip("@").lower()

    # 1. Yöntem: Instagram Web Profile Info uç noktası
    api_url = f"https://www.instagram.com/api/v1/users/web_profile_info/?username={username}"
    api_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "X-IG-App-ID": "936619743392459",
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"https://www.instagram.com/{username}/",
    }

    try:
        async with session.get(api_url, headers=api_headers, allow_redirects=False) as resp:
            if resp.status == 404:
                logging.info(f"[IG @{username}] API 404 -> Kapalı/Yok")
                return False

            if resp.status == 200:
                text = await resp.text()
                try:
                    payload = json.loads(text)
                    user_data = (payload.get("data") or {}).get("user")
                    if isinstance(user_data, dict) and user_data.get("id"):
                        found_user = str(user_data.get("username", "")).lower()
                        if found_user == username:
                            logging.info(f"[IG @{username}] API doğrulandı -> AÇIK (id={user_data.get('id')})")
                            return True
                    if payload.get("data") is not None and user_data is None:
                        logging.info(f"[IG @{username}] API user=null -> Kapalı")
                        return False
                except json.JSONDecodeError:
                    pass
    except Exception as e:
        logging.warning(f"[IG @{username}] API kontrol hatası: {e}")

    # 2. Yöntem (Yedek): Profil HTML sayfasındaki Meta Etiketleri ve Başlık kontrolü
    page_url = f"https://www.instagram.com/{username}/"
    page_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    try:
        async with session.get(page_url, headers=page_headers, allow_redirects=True) as resp:
            final_url = str(resp.url).lower()
            if resp.status != 200 or "/accounts/login" in final_url or "/challenge/" in final_url:
                logging.info(f"[IG @{username}] HTML status={resp.status}, url={final_url} -> Kapalı veya Login duvarı")
                return False

            html = await resp.text()
            html_lower = html.lower()

            error_phrases = [
                "sorry, this page isn't available",
                "the link you followed may be broken",
                "bu sayfaya ulaşılamıyor",
                "girdiğiniz bağlantı bozuk",
                "user not found",
            ]
            if any(p in html_lower for p in error_phrases):
                logging.info(f"[IG @{username}] HTML hata mesajı yakalandı -> Kapalı")
                return False

            # Açık profillerde <title> veya og:title mutlaka "(@username)" veya "on Instagram" içerir.
            # Kapalı profillerde <title> sadece "Instagram" olur.
            title_match = re.search(r"<title>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
            title_text = title_match.group(1).strip().lower() if title_match else ""

            has_og_desc = 'property="og:description"' in html_lower or "property='og:description'" in html_lower
            has_user_in_title = (f"@{username}" in title_text) or (username in title_text and "instagram" in title_text and title_text != "instagram")

            if has_user_in_title and has_og_desc:
                logging.info(f"[IG @{username}] HTML Title + OG Meta doğrulandı -> AÇIK")
                return True

            logging.info(f"[IG @{username}] Kesin profil izi yok (title='{title_text[:50]}') -> Beklemede")
            return False
    except Exception as e:
        logging.error(f"[IG @{username}] HTML kontrol hatası: {e}")
        return False


# --- TIKTOK KESİN DOĞRULAMA ---
async def check_tiktok_active(session: aiohttp.ClientSession, username: str) -> bool:
    username = username.strip().lstrip("@").lower()
    url = f"https://www.tiktok.com/@{username}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    try:
        async with session.get(url, headers=headers, allow_redirects=True) as resp:
            if resp.status != 200:
                logging.info(f"[TT @{username}] HTTP {resp.status} -> Kapalı")
                return False

            html = await resp.text()
            html_lower = html.lower()

            error_phrases = [
                "couldn't find this account",
                "account suspended",
                "kullanıcı bulunamadı",
                "hesap askıya alındı",
                "this account is banned",
                '"statuscode":10202',  # TikTok user doesn't exist kodu
                '"statuscode":10221',  # TikTok user banned/suspended kodu
            ]
            if any(p in html_lower for p in error_phrases):
                logging.info(f"[TT @{username}] Hata kodu/metni yakalandı -> Kapalı")
                return False

            # Açık TikTok hesaplarında JSON state içinde uniqueId ve kullanıcı id'si yer alır
            has_unique_id = f'"uniqueid":"{username}"' in html_lower
            has_user_id = '"userinfo":{"user":{"id":"' in html_lower.replace(" ", "")

            if has_unique_id and has_user_id:
                logging.info(f"[TT @{username}] JSON userInfo doğrulandı -> AÇIK")
                return True

            logging.info(f"[TT @{username}] Kesin profil verisi bulunamadı -> Beklemede")
            return False
    except Exception as e:
        logging.error(f"[TT @{username}] Kontrol hatası: {e}")
        return False


async def is_account_active(platform: str, username: str) -> bool:
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        if platform == "instagram":
            return await check_instagram_active(session, username)
        elif platform == "tiktok":
            return await check_tiktok_active(session, username)
        return False


# --- ARKA PLAN DÖNGÜSÜ (3 DAKİKADA BİR) ---
async def monitor_accounts(app) -> None:
    # Bot başladıktan 10 saniye sonra ilk kontrolü yap, ardından her 3 dakikada bir tekrar et
    await asyncio.sleep(10)

    while True:
        for platform in list(tracked_accounts.keys()):
            for username in list(tracked_accounts[platform]):
                try:
                    active = await is_account_active(platform, username)
                    if active:
                        msg = (
                            f"🎉 **MÜJDE! HESAP AÇILDI** 🎉\n\n"
                            f"Platform: **{platform.upper()}**\n"
                            f"Kullanıcı Adı: `@{username}`\n\n"
                            f"Hesap tekrar aktif duruma geldi!"
                        )
                        await app.bot.send_message(
                            chat_id=MY_CHAT_ID,
                            text=msg,
                            parse_mode="Markdown",
                        )
                        tracked_accounts[platform].discard(username)
                        save_tracked_accounts()
                except Exception as e:
                    logging.error(f"Döngü hatası ({platform} @{username}): {e}")

                # Platformları ardışık isteklerle boğmamak için hesaplar arası kısa bekleme
                await asyncio.sleep(2)

        await asyncio.sleep(CHECK_INTERVAL)


# --- TELEGRAM KOMUTLARI ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != MY_CHAT_ID:
        await update.message.reply_text("⛔ Bu bot özeldir, sadece sahibi kullanabilir.")
        return

    await update.message.reply_text(
        "👋 **Yasaklı Hesap Takip Botuna Hoş Geldiniz!**\n\n"
        "⏱️ Kontroller otomatik olarak **3 dakikada bir** yapılır.\n\n"
        "Komutlar:\n"
        "`/ekle instagram kullanıcı_adı` - IG hesabı takibe alır.\n"
        "`/ekle tiktok kullanıcı_adı` - TikTok hesabı takibe alır.\n"
        "`/sil instagram kullanıcı_adı` - Hesabı takipten çıkarır.\n"
        "`/liste` - Takip edilen hesapları gösterir.",
        parse_mode="Markdown",
    )


async def add_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != MY_CHAT_ID:
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "Kullanım: `/ekle instagram kullanıcı_adı`",
            parse_mode="Markdown",
        )
        return

    platform = context.args[0].lower().strip()
    username = context.args[1].replace("@", "").strip().lower()

    if platform not in ("instagram", "tiktok") or not username:
        await update.message.reply_text(
            "Lütfen platform olarak sadece `instagram` veya `tiktok` ve geçerli kullanıcı adı belirtin.",
            parse_mode="Markdown",
        )
        return

    tracked_accounts[platform].add(username)
    save_tracked_accounts()
    await update.message.reply_text(
        f"✅ **{platform.capitalize()}** hesabı `@{username}` takip listesine eklendi. (3 dakikada bir kontrol edilecek)",
        parse_mode="Markdown",
    )


async def remove_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != MY_CHAT_ID:
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "Kullanım: `/sil instagram kullanıcı_adı`",
            parse_mode="Markdown",
        )
        return

    platform = context.args[0].lower().strip()
    username = context.args[1].replace("@", "").strip().lower()

    if platform not in ("instagram", "tiktok"):
        await update.message.reply_text(
            "Lütfen platform olarak sadece `instagram` veya `tiktok` belirtin.",
            parse_mode="Markdown",
        )
        return

    tracked_accounts[platform].discard(username)
    save_tracked_accounts()
    await update.message.reply_text(
        f"🗑️ **{platform.capitalize()}** hesabı `@{username}` takip listesinden çıkarıldı.",
        parse_mode="Markdown",
    )


async def list_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != MY_CHAT_ID:
        return

    ig_list = (
        ", ".join(sorted(tracked_accounts["instagram"]))
        if tracked_accounts["instagram"]
        else "Yok"
    )
    tt_list = (
        ", ".join(sorted(tracked_accounts["tiktok"]))
        if tracked_accounts["tiktok"]
        else "Yok"
    )

    msg = (
        "📋 **Takip Edilen Yasaklı Hesaplar (3 Dk Periyot):**\n\n"
        f"📸 **Instagram:** {ig_list}\n"
        f"🎵 **TikTok:** {tt_list}"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


# --- UPTIMEROBOT WEB SUNUCUSU ---
async def handle_ping(request):
    return web.Response(text="Telegram Bot is active and running!")


# --- ANA ÇALIŞTIRMA ---
async def main() -> None:
    if not TOKEN or not MY_CHAT_ID:
        logging.error("HATA: BOT_TOKEN veya MY_CHAT_ID çevre değişkenleri eksik!")
        return

    load_tracked_accounts()

    web_app = web.Application()
    web_app.router.add_get("/", handle_ping)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"Web sunucusu {PORT} portunda çalışıyor...")

    application = ApplicationBuilder().token(TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("ekle", add_account))
    application.add_handler(CommandHandler("sil", remove_account))
    application.add_handler(CommandHandler("liste", list_accounts))

    await application.initialize()
    await application.start()
    await application.updater.start_polling()
    logging.info("Bot çalışıyor (3 dakikalık takip aktif)...")

    try:
        await monitor_accounts(application)
    finally:
        await application.updater.stop()
        await application.stop()
        await application.shutdown()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
