import os
import re
import html
import json
import asyncio
import logging
import aiohttp
from aiohttp import web
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

# --- AYARLAR ---
TOKEN = os.getenv("BOT_TOKEN")
MY_CHAT_ID = int(os.getenv("MY_CHAT_ID", "0"))
PORT = int(os.getenv("PORT", "10000"))
CHECK_INTERVAL = 180      # 3 dakikada bir kontrol
CONFIRMATIONS = 2         # Bildirim için üst üste kaç kez AÇIK görülmeli (yanlış alarmı önler)
DATA_FILE = "tracked_accounts.json"

# Durumlar
ACTIVE = "active"     # Hesap kesin olarak açık
BANNED = "banned"     # Hesap kesin olarak kapalı / yok
UNKNOWN = "unknown"   # Belirlenemedi (login duvarı, rate limit, ağ hatası vb.)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

tracked_accounts = {
    "instagram": set(),
    "tiktok": set(),
}
# (platform, username) -> üst üste AÇIK görülme sayısı
active_streak: dict = {}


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


# --- INSTAGRAM ---
async def check_instagram(session: aiohttp.ClientSession, username: str) -> str:
    username = username.strip().lstrip("@").lower()

    # 1. Yöntem: web_profile_info API
    api_url = f"https://www.instagram.com/api/v1/users/web_profile_info/?username={username}"
    api_headers = {
        "User-Agent": UA,
        "X-IG-App-ID": "936619743392459",
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"https://www.instagram.com/{username}/",
    }
    try:
        async with session.get(api_url, headers=api_headers, allow_redirects=False) as resp:
            if resp.status == 404:
                logging.info(f"[IG @{username}] API 404 -> KAPALI")
                return BANNED
            if resp.status == 200:
                try:
                    payload = json.loads(await resp.text())
                except json.JSONDecodeError:
                    payload = None
                if isinstance(payload, dict):
                    data = payload.get("data")
                    user = data.get("user") if isinstance(data, dict) else None
                    if isinstance(user, dict) and user.get("id"):
                        if str(user.get("username", "")).lower() == username:
                            logging.info(f"[IG @{username}] API -> AÇIK")
                            return ACTIVE
                    elif isinstance(data, dict) and "user" in data and user is None:
                        logging.info(f"[IG @{username}] API user=null -> KAPALI")
                        return BANNED
            else:
                logging.info(f"[IG @{username}] API status={resp.status} (belirsiz), HTML'e geçiliyor")
    except Exception as e:
        logging.warning(f"[IG @{username}] API hatası: {e}")

    # 2. Yöntem (yedek): HTML sayfası
    page_url = f"https://www.instagram.com/{username}/"
    page_headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        async with session.get(page_url, headers=page_headers, allow_redirects=True) as resp:
            final_url = str(resp.url).lower()
            if resp.status == 404:
                logging.info(f"[IG @{username}] HTML 404 -> KAPALI")
                return BANNED
            if resp.status != 200 or "/accounts/login" in final_url or "/challenge/" in final_url:
                logging.info(f"[IG @{username}] HTML status={resp.status} url={final_url} -> BELİRSİZ")
                return UNKNOWN

            page = await resp.text()
            page_lower = page.lower()

            # Açık profilin og:title değeri: "Ad (@kullanici) • Instagram ..."
            m = re.search(
                r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']*)["\']',
                page,
                re.IGNORECASE,
            )
            og_title = html.unescape(m.group(1)).lower() if m else ""
            if f"(@{username})" in og_title:
                logging.info(f"[IG @{username}] og:title doğrulandı -> AÇIK")
                return ACTIVE

            error_phrases = [
                "sorry, this page isn't available",
                "the link you followed may be broken",
                "bu sayfaya ulaşılamıyor",
                "girdiğiniz bağlantı bozuk",
            ]
            if any(p in page_lower for p in error_phrases):
                logging.info(f"[IG @{username}] Hata sayfası -> KAPALI")
                return BANNED

            logging.info(f"[IG @{username}] Kesin sonuç yok -> BELİRSİZ")
            return UNKNOWN
    except Exception as e:
        logging.error(f"[IG @{username}] HTML hatası: {e}")
        return UNKNOWN


# --- TIKTOK ---
async def check_tiktok(session: aiohttp.ClientSession, username: str) -> str:
    username = username.strip().lstrip("@").lower()
    url = f"https://www.tiktok.com/@{username}"
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        async with session.get(url, headers=headers, allow_redirects=True) as resp:
            if resp.status == 404:
                logging.info(f"[TT @{username}] HTTP 404 -> KAPALI")
                return BANNED
            if resp.status != 200:
                logging.info(f"[TT @{username}] HTTP {resp.status} -> BELİRSİZ")
                return UNKNOWN

            page = await resp.text()
            m = re.search(
                r'<script[^>]+id=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
                page,
                re.DOTALL,
            )
            if not m:
                logging.info(f"[TT @{username}] Veri bloğu yok (bot koruması olabilir) -> BELİRSİZ")
                return UNKNOWN

            try:
                data = json.loads(m.group(1))
                detail = data["__DEFAULT_SCOPE__"]["webapp.user-detail"]
            except (json.JSONDecodeError, KeyError, TypeError):
                logging.info(f"[TT @{username}] Veri okunamadı -> BELİRSİZ")
                return UNKNOWN

            status_code = detail.get("statusCode")
            user = (detail.get("userInfo") or {}).get("user") or {}

            if status_code == 0 and str(user.get("uniqueId", "")).lower() == username:
                logging.info(f"[TT @{username}] statusCode=0 -> AÇIK")
                return ACTIVE
            if status_code == 10222:  # Gizli (private) hesap = hesap mevcut
                logging.info(f"[TT @{username}] statusCode=10222 (gizli hesap) -> AÇIK")
                return ACTIVE
            if status_code in (10202, 10221):  # bulunamadı / yasaklı
                logging.info(f"[TT @{username}] statusCode={status_code} -> KAPALI")
                return BANNED

            logging.info(f"[TT @{username}] statusCode={status_code} -> BELİRSİZ")
            return UNKNOWN
    except Exception as e:
        logging.error(f"[TT @{username}] Hata: {e}")
        return UNKNOWN


async def get_status(session: aiohttp.ClientSession, platform: str, username: str) -> str:
    if platform == "instagram":
        return await check_instagram(session, username)
    if platform == "tiktok":
        return await check_tiktok(session, username)
    return UNKNOWN


STATUS_TEXT = {
    ACTIVE: "🟢 AÇIK (aktif)",
    BANNED: "🔴 KAPALI / yasaklı",
    UNKNOWN: "🟡 Belirlenemedi (platform engellemiş olabilir)",
}


# --- ARKA PLAN DÖNGÜSÜ ---
async def monitor_accounts(app) -> None:
    await asyncio.sleep(10)

    timeout = aiohttp.ClientTimeout(total=20)
    while True:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for platform in list(tracked_accounts.keys()):
                for username in list(tracked_accounts[platform]):
                    key = (platform, username)
                    try:
                        status = await get_status(session, platform, username)

                        if status == ACTIVE:
                            active_streak[key] = active_streak.get(key, 0) + 1
                        elif status == BANNED:
                            active_streak[key] = 0
                        # UNKNOWN: sayacı değiştirme

                        if active_streak.get(key, 0) >= CONFIRMATIONS:
                            msg = (
                                "🎉 <b>MÜJDE! HESAP AÇILDI</b> 🎉\n\n"
                                f"Platform: <b>{html.escape(platform.upper())}</b>\n"
                                f"Kullanıcı Adı: <code>@{html.escape(username)}</code>\n\n"
                                "Hesap tekrar aktif duruma geldi!"
                            )
                            # Gönderim başarısız olursa hesap listeden SİLİNMEZ, tekrar denenir
                            await app.bot.send_message(
                                chat_id=MY_CHAT_ID,
                                text=msg,
                                parse_mode=ParseMode.HTML,
                            )
                            logging.info(f"Bildirim gönderildi: {platform} @{username}")
                            tracked_accounts[platform].discard(username)
                            active_streak.pop(key, None)
                            save_tracked_accounts()
                    except Exception as e:
                        logging.error(f"Döngü hatası ({platform} @{username}): {e}")

                    await asyncio.sleep(2)

        await asyncio.sleep(CHECK_INTERVAL)


# --- TELEGRAM KOMUTLARI ---
def is_owner(update: Update) -> bool:
    return update.effective_user is not None and update.effective_user.id == MY_CHAT_ID


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await update.message.reply_text("⛔ Bu bot özeldir, sadece sahibi kullanabilir.")
        return

    await update.message.reply_text(
        "👋 <b>Yasaklı Hesap Takip Botuna Hoş Geldiniz!</b>\n\n"
        "⏱️ Kontroller otomatik olarak <b>3 dakikada bir</b> yapılır. "
        "Hesap açıldığında size bildirim gelir.\n\n"
        "Komutlar:\n"
        "<code>/ekle instagram kullanıcı_adı</code> - Hesabı takibe alır.\n"
        "<code>/ekle tiktok kullanıcı_adı</code> - Hesabı takibe alır.\n"
        "<code>/sil instagram kullanıcı_adı</code> - Hesabı takipten çıkarır.\n"
        "<code>/kontrol instagram kullanıcı_adı</code> - Anlık durum sorgular.\n"
        "<code>/liste</code> - Takip edilen hesapları gösterir.",
        parse_mode=ParseMode.HTML,
    )


def parse_args(context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        return None, None
    platform = context.args[0].lower().strip()
    username = context.args[1].replace("@", "").strip().lower()
    if platform not in ("instagram", "tiktok") or not username:
        return None, None
    return platform, username


async def add_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return

    platform, username = parse_args(context)
    if not platform:
        await update.message.reply_text(
            "Kullanım: <code>/ekle instagram kullanıcı_adı</code> veya "
            "<code>/ekle tiktok kullanıcı_adı</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    tracked_accounts[platform].add(username)
    active_streak.pop((platform, username), None)
    save_tracked_accounts()

    # Şu anki durumu da göster
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            status = await get_status(session, platform, username)
        status_line = STATUS_TEXT[status]
    except Exception:
        status_line = STATUS_TEXT[UNKNOWN]

    extra = ""
    if status == ACTIVE:
        extra = "\n\n⚠️ Hesap şu an zaten açık görünüyor; kısa süre içinde 'açıldı' bildirimi gelecek."

    await update.message.reply_text(
        f"✅ <b>{html.escape(platform.capitalize())}</b> hesabı <code>@{html.escape(username)}</code> "
        f"takip listesine eklendi.\nŞu anki durum: {status_line}{extra}",
        parse_mode=ParseMode.HTML,
    )


async def remove_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return

    platform, username = parse_args(context)
    if not platform:
        await update.message.reply_text(
            "Kullanım: <code>/sil instagram kullanıcı_adı</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    tracked_accounts[platform].discard(username)
    active_streak.pop((platform, username), None)
    save_tracked_accounts()
    await update.message.reply_text(
        f"🗑️ <b>{html.escape(platform.capitalize())}</b> hesabı <code>@{html.escape(username)}</code> "
        "takip listesinden çıkarıldı.",
        parse_mode=ParseMode.HTML,
    )


async def check_now(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return

    platform, username = parse_args(context)
    if not platform:
        await update.message.reply_text(
            "Kullanım: <code>/kontrol instagram kullanıcı_adı</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        status = await get_status(session, platform, username)
    await update.message.reply_text(
        f"🔎 <b>{html.escape(platform.capitalize())}</b> <code>@{html.escape(username)}</code>\n"
        f"Durum: {STATUS_TEXT[status]}",
        parse_mode=ParseMode.HTML,
    )


async def list_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return

    ig_list = ", ".join(sorted(tracked_accounts["instagram"])) or "Yok"
    tt_list = ", ".join(sorted(tracked_accounts["tiktok"])) or "Yok"

    msg = (
        "📋 <b>Takip Edilen Yasaklı Hesaplar (3 Dk Periyot):</b>\n\n"
        f"📸 <b>Instagram:</b> {html.escape(ig_list)}\n"
        f"🎵 <b>TikTok:</b> {html.escape(tt_list)}"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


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
    application.add_handler(CommandHandler("kontrol", check_now))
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
