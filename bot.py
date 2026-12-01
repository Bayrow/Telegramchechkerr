import os
import re
import html
import json
import time
import asyncio
import logging
import contextlib
from typing import Optional
from urllib.parse import urlparse, unquote

import aiohttp
from aiohttp import web
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

try:  # SOCKS desteği için (opsiyonel): pip install aiohttp-socks
    from aiohttp_socks import ProxyConnector
except ImportError:
    ProxyConnector = None

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

# --- AYARLAR ---
TOKEN = os.getenv("BOT_TOKEN")
MY_CHAT_ID = int(os.getenv("MY_CHAT_ID", "0"))
PORT = int(os.getenv("PORT", "10000"))
CHECK_INTERVAL = 180        # 3 dakikada bir kontrol
CONFIRMATIONS = 2           # Açılma bildirimi için üst üste kaç kez AÇIK görülmeli
BAN_CONFIRMATIONS = 2       # Ban bildirimi için üst üste kaç kez KAPALI görülmeli
AUTO_TRACK_AFTER_BAN = True # Ban tespit edilince hesap otomatik 'açılış takibine' alınsın mı?
MAX_PROXY_TRIES = 3         # Bir kontrol için en fazla kaç farklı proxy denensin
DATA_FILE = "tracked_accounts.json"
PROXY_FILE = "proxies.json"
# Render gibi servislerde dosyalar silinebilir. Kalıcı olması için PROXIES ortam
# değişkenine boşluk veya virgülle ayrılmış proxy listesi de yazabilirsiniz.
ENV_PROXIES = os.getenv("PROXIES", "")

ACTIVE = "active"
BANNED = "banned"
UNKNOWN = "unknown"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

ALLOWED_SCHEMES = ("http", "https", "socks4", "socks5", "socks5h")

tracked_accounts = {"instagram": set(), "tiktok": set()}   # Banlı hesaplar: açılınca haber ver
ban_watch = {"instagram": set(), "tiktok": set()}          # Açık hesaplar: banlanınca haber ver
active_streak: dict = {}
ban_streak: dict = {}

proxy_list: list = []          # normalize edilmiş proxy URL'leri
proxy_stats: dict = {}         # proxy -> {"ok": int, "fail": int}
_rr_index = 0                  # round-robin sayacı


# =====================================================================
#  KAYIT / YÜKLEME
# =====================================================================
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
        watch = data.get("ban_watch", {})
        if isinstance(watch, dict):
            for platform in ("instagram", "tiktok"):
                items = watch.get(platform, [])
                if isinstance(items, list):
                    ban_watch[platform] = {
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
            "ban_watch": {
                "instagram": sorted(ban_watch["instagram"]),
                "tiktok": sorted(ban_watch["tiktok"]),
            },
        }
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Takip listesi kaydedilemedi: {e}")


def load_proxies() -> None:
    found = []
    if os.path.exists(PROXY_FILE):
        try:
            with open(PROXY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                found.extend(str(x) for x in data)
        except Exception as e:
            logging.error(f"Proxy listesi okunamadı: {e}")
    found.extend(re.split(r"[,\s]+", ENV_PROXIES.strip()) if ENV_PROXIES.strip() else [])

    for raw in found:
        p = normalize_proxy(raw)
        if p and p not in proxy_list:
            proxy_list.append(p)


def save_proxies() -> None:
    try:
        with open(PROXY_FILE, "w", encoding="utf-8") as f:
            json.dump(proxy_list, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Proxy listesi kaydedilemedi: {e}")


# =====================================================================
#  PROXY YARDIMCILARI
# =====================================================================
def normalize_proxy(raw: str) -> Optional[str]:
    """
    Kabul edilen biçimler:
      host:port
      host:port:kullanıcı:şifre
      kullanıcı:şifre@host:port
      http://... / https://... / socks5://... (yukarıdakilerden herhangi biriyle)
    """
    raw = (raw or "").strip()
    if not raw:
        return None

    if "://" in raw:
        scheme, rest = raw.split("://", 1)
        scheme = scheme.lower()
    else:
        scheme, rest = "http", raw
    if scheme not in ALLOWED_SCHEMES:
        return None

    userinfo = None
    if "@" in rest:
        userinfo, hostport = rest.rsplit("@", 1)
        if ":" not in hostport:
            return None
        host, port = hostport.rsplit(":", 1)
    else:
        parts = rest.split(":")
        if len(parts) == 2:
            host, port = parts
        elif len(parts) == 4:
            host, port, user, pw = parts
            userinfo = f"{user}:{pw}"
        else:
            return None

    if not host or not port.isdigit() or not (1 <= int(port) <= 65535):
        return None
    auth = f"{userinfo}@" if userinfo else ""
    return f"{scheme}://{auth}{host}:{port}"


def mask_proxy(proxy: str) -> str:
    p = urlparse(proxy)
    hostport = f"{p.hostname}:{p.port}"
    if p.username:
        return f"{p.scheme}://{unquote(p.username)}:***@{hostport}"
    return f"{p.scheme}://{hostport}"


def is_socks(proxy: Optional[str]) -> bool:
    return bool(proxy) and urlparse(proxy).scheme.startswith("socks")


class Fetcher:
    """aiohttp oturumunu proxy ayarıyla sarar; check fonksiyonları session.get gibi kullanır."""

    def __init__(self, session: aiohttp.ClientSession, proxy: Optional[str]):
        self.session = session
        self._kw = {}
        if proxy and not is_socks(proxy):
            p = urlparse(proxy)
            self._kw["proxy"] = f"http://{p.hostname}:{p.port}"
            if p.username:
                self._kw["proxy_auth"] = aiohttp.BasicAuth(
                    unquote(p.username), unquote(p.password or "")
                )

    def get(self, url: str, **kwargs):
        merged = {**self._kw, **kwargs}
        return self.session.get(url, **merged)


@contextlib.asynccontextmanager
async def open_fetcher(proxy: Optional[str] = None, total_timeout: int = 20):
    timeout = aiohttp.ClientTimeout(total=total_timeout)
    connector = None
    if proxy and is_socks(proxy):
        if ProxyConnector is None:
            raise RuntimeError("SOCKS proxy için 'aiohttp-socks' paketi gerekli (pip install aiohttp-socks)")
        connector = ProxyConnector.from_url(proxy)
    session = aiohttp.ClientSession(timeout=timeout, connector=connector)
    try:
        yield Fetcher(session, proxy)
    finally:
        await session.close()


# =====================================================================
#  INSTAGRAM
# =====================================================================
async def check_instagram(session, username: str) -> str:
    username = username.strip().lstrip("@").lower()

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


# =====================================================================
#  TIKTOK
# =====================================================================
async def check_tiktok(session, username: str) -> str:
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
            if status_code == 10222:  # gizli hesap = hesap mevcut
                logging.info(f"[TT @{username}] statusCode=10222 (gizli hesap) -> AÇIK")
                return ACTIVE
            if status_code in (10202, 10221):
                logging.info(f"[TT @{username}] statusCode={status_code} -> KAPALI")
                return BANNED

            logging.info(f"[TT @{username}] statusCode={status_code} -> BELİRSİZ")
            return UNKNOWN
    except Exception as e:
        logging.error(f"[TT @{username}] Hata: {e}")
        return UNKNOWN


async def get_status(fetcher, platform: str, username: str) -> str:
    if platform == "instagram":
        return await check_instagram(fetcher, username)
    if platform == "tiktok":
        return await check_tiktok(fetcher, username)
    return UNKNOWN


def _record(proxy: str, ok: bool) -> None:
    st = proxy_stats.setdefault(proxy, {"ok": 0, "fail": 0})
    st["ok" if ok else "fail"] += 1


async def check_with_rotation(platform: str, username: str) -> str:
    """
    Proxy varsa sırayla (round-robin) dener; sonuç BELİRSİZ ise sonraki proxy'ye geçer.
    Proxy yoksa doğrudan bağlanır.
    """
    global _rr_index

    proxies = list(proxy_list)
    if not proxies:
        async with open_fetcher(None) as f:
            return await get_status(f, platform, username)

    start = _rr_index
    _rr_index += 1
    tries = min(MAX_PROXY_TRIES, len(proxies))

    for i in range(tries):
        proxy = proxies[(start + i) % len(proxies)]
        try:
            async with open_fetcher(proxy) as f:
                status = await get_status(f, platform, username)
        except Exception as e:
            logging.warning(f"Proxy hatası {mask_proxy(proxy)}: {e}")
            status = UNKNOWN

        _record(proxy, status != UNKNOWN)
        if status != UNKNOWN:
            return status
        logging.info(f"{mask_proxy(proxy)} ile sonuç alınamadı, sıradaki proxy deneniyor")

    return UNKNOWN


STATUS_TEXT = {
    ACTIVE: "🟢 AÇIK (aktif)",
    BANNED: "🔴 KAPALI / yasaklı",
    UNKNOWN: "🟡 Belirlenemedi (platform engellemiş olabilir)",
}


# =====================================================================
#  PROXY TESTİ
# =====================================================================
async def test_proxy(proxy: Optional[str]) -> dict:
    """Bağlantı, çıkış IP'si, gecikme ve Instagram/TikTok erişimini test eder."""
    result = {"ok": False, "ip": None, "ms": None, "ig": None, "tt": None, "error": None}
    try:
        async with open_fetcher(proxy, total_timeout=25) as f:
            t0 = time.monotonic()
            try:
                async with f.get("https://api.ipify.org?format=json") as resp:
                    data = json.loads(await resp.text())
                    result["ip"] = data.get("ip")
            except Exception as e:
                result["error"] = f"Bağlanılamadı ({type(e).__name__})"
                return result
            result["ms"] = int((time.monotonic() - t0) * 1000)
            result["ok"] = True

            # Her zaman var olan hesaplarla platform erişimini ölç
            ig, tt = await asyncio.gather(
                check_instagram(f, "instagram"),
                check_tiktok(f, "tiktok"),
            )
            result["ig"], result["tt"] = ig, tt
    except Exception as e:
        result["error"] = str(e)[:80]
    return result


def platform_badge(status: Optional[str]) -> str:
    if status == ACTIVE:
        return "✅ çalışıyor"
    if status == UNKNOWN:
        return "🚫 engelli/yanıtsız"
    if status == BANNED:
        return "⚠️ şüpheli"
    return "—"


def format_test_line(label: str, res: Optional[dict]) -> str:
    if res is None:
        return f"⏳ <code>{html.escape(label)}</code>\n    test ediliyor..."
    if not res["ok"]:
        return f"🔴 <code>{html.escape(label)}</code>\n    {html.escape(res['error'] or 'Bağlanılamadı')}"
    return (
        f"🟢 <code>{html.escape(label)}</code>\n"
        f"    IP: {html.escape(str(res['ip']))} | {res['ms']} ms\n"
        f"    📸 Instagram: {platform_badge(res['ig'])}\n"
        f"    🎵 TikTok: {platform_badge(res['tt'])}"
    )


# =====================================================================
#  ARKA PLAN DÖNGÜSÜ
# =====================================================================
async def monitor_accounts(app) -> None:
    await asyncio.sleep(10)

    while True:
        for platform in ("instagram", "tiktok"):
            usernames = set(tracked_accounts[platform]) | set(ban_watch[platform])
            for username in sorted(usernames):
                key = (platform, username)
                try:
                    status = await check_with_rotation(platform, username)

                    # --- 1) AÇILMA TAKİBİ (banlı hesap tekrar açıldı mı?) ---
                    if username in tracked_accounts[platform]:
                        if status == ACTIVE:
                            active_streak[key] = active_streak.get(key, 0) + 1
                        elif status == BANNED:
                            active_streak[key] = 0

                        if active_streak.get(key, 0) >= CONFIRMATIONS:
                            msg = (
                                "🎉 <b>MÜJDE! HESAP AÇILDI</b> 🎉\n\n"
                                f"Platform: <b>{html.escape(platform.upper())}</b>\n"
                                f"Kullanıcı Adı: <code>@{html.escape(username)}</code>\n\n"
                                "Hesap tekrar aktif duruma geldi!"
                            )
                            await app.bot.send_message(
                                chat_id=MY_CHAT_ID, text=msg, parse_mode=ParseMode.HTML
                            )
                            logging.info(f"Açılma bildirimi gönderildi: {platform} @{username}")
                            tracked_accounts[platform].discard(username)
                            active_streak.pop(key, None)
                            save_tracked_accounts()

                    # --- 2) BAN TAKİBİ (açık hesap banlandı mı?) ---
                    if username in ban_watch[platform]:
                        if status == BANNED:
                            ban_streak[key] = ban_streak.get(key, 0) + 1
                        elif status == ACTIVE:
                            ban_streak[key] = 0

                        if ban_streak.get(key, 0) >= BAN_CONFIRMATIONS:
                            msg = (
                                "🚫 <b>HESAP BANLANDI!</b> 🚫\n\n"
                                f"Platform: <b>{html.escape(platform.upper())}</b>\n"
                                f"Kullanıcı Adı: <code>@{html.escape(username)}</code>\n\n"
                                "Bu hesap banlandı / erişilemez durumda."
                            )
                            if AUTO_TRACK_AFTER_BAN:
                                msg += "\n\n🔁 Hesap otomatik olarak <b>açılış takibine</b> alındı."
                            await app.bot.send_message(
                                chat_id=MY_CHAT_ID, text=msg, parse_mode=ParseMode.HTML
                            )
                            logging.info(f"Ban bildirimi gönderildi: {platform} @{username}")
                            ban_watch[platform].discard(username)
                            ban_streak.pop(key, None)
                            if AUTO_TRACK_AFTER_BAN:
                                tracked_accounts[platform].add(username)
                                active_streak.pop(key, None)
                            save_tracked_accounts()
                except Exception as e:
                    logging.error(f"Döngü hatası ({platform} @{username}): {e}")

                await asyncio.sleep(2)

        await asyncio.sleep(CHECK_INTERVAL)


# =====================================================================
#  TELEGRAM KOMUTLARI
# =====================================================================
def is_owner(update: Update) -> bool:
    return update.effective_user is not None and update.effective_user.id == MY_CHAT_ID


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await update.message.reply_text("⛔ Bu bot özeldir, sadece sahibi kullanabilir.")
        return

    await update.message.reply_text(
        "👋 <b>Yasaklı Hesap Takip Botuna Hoş Geldiniz!</b>\n\n"
        "⏱️ Kontroller <b>3 dakikada bir</b> yapılır. Hesap açıldığında bildirim gelir.\n\n"
        "<b>Hesap komutları</b>\n"
        "<code>/ekle instagram kullanıcı_adı</code>\n"
        "<code>/ekle tiktok kullanıcı_adı</code>\n"
        "<code>/sil instagram kullanıcı_adı</code>\n"
        "<code>/kontrol instagram kullanıcı_adı</code> - anlık durum\n"
        "<code>/liste</code> - takip listesi\n\n"
        "<b>Ban takibi (açık hesap banlanırsa haber verir)</b>\n"
        "<code>/banekle instagram kullanıcı_adı</code>\n"
        "<code>/banekle tiktok kullanıcı_adı</code>\n"
        "<code>/bansil instagram kullanıcı_adı</code>\n\n"
        "<b>Proxy komutları</b>\n"
        "<code>/proxyekle host:port</code>\n"
        "<code>/proxyekle host:port:kullanıcı:şifre</code>\n"
        "<code>/proxyekle socks5://kullanıcı:şifre@host:port</code>\n"
        "<code>/proxysil numara</code> veya <code>/proxysil hepsi</code>\n"
        "<code>/proxyliste</code> - proxy listesi ve istatistikler\n"
        "<code>/proxytest</code> - canlı proxy testi",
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
    ban_watch[platform].discard(username)
    ban_streak.pop((platform, username), None)
    active_streak.pop((platform, username), None)
    save_tracked_accounts()

    try:
        status = await check_with_rotation(platform, username)
        status_line = STATUS_TEXT[status]
    except Exception:
        status, status_line = UNKNOWN, STATUS_TEXT[UNKNOWN]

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

    status = await check_with_rotation(platform, username)
    await update.message.reply_text(
        f"🔎 <b>{html.escape(platform.capitalize())}</b> <code>@{html.escape(username)}</code>\n"
        f"Durum: {STATUS_TEXT[status]}",
        parse_mode=ParseMode.HTML,
    )


async def add_ban_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return

    platform, username = parse_args(context)
    if not platform:
        await update.message.reply_text(
            "Kullanım: <code>/banekle instagram kullanıcı_adı</code> veya "
            "<code>/banekle tiktok kullanıcı_adı</code>\n\n"
            "Hesap banlanırsa size bildirim gelir.",
            parse_mode=ParseMode.HTML,
        )
        return

    status = await check_with_rotation(platform, username)
    if status == BANNED:
        await update.message.reply_text(
            f"⚠️ <code>@{html.escape(username)}</code> şu an zaten kapalı/banlı görünüyor.\n"
            "Açılınca haber almak için <code>/ekle</code> komutunu kullanın.",
            parse_mode=ParseMode.HTML,
        )
        return

    key = (platform, username)
    ban_watch[platform].add(username)
    tracked_accounts[platform].discard(username)
    ban_streak.pop(key, None)
    active_streak.pop(key, None)
    save_tracked_accounts()

    extra = ""
    if status == UNKNOWN:
        extra = "\n\n⚠️ Hesabın şu anki durumu doğrulanamadı; takip yine de başladı."

    await update.message.reply_text(
        f"👁️ <b>{html.escape(platform.capitalize())}</b> hesabı <code>@{html.escape(username)}</code> "
        f"ban takibine alındı.\nŞu anki durum: {STATUS_TEXT[status]}{extra}",
        parse_mode=ParseMode.HTML,
    )


async def remove_ban_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return

    platform, username = parse_args(context)
    if not platform:
        await update.message.reply_text(
            "Kullanım: <code>/bansil instagram kullanıcı_adı</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    ban_watch[platform].discard(username)
    ban_streak.pop((platform, username), None)
    save_tracked_accounts()
    await update.message.reply_text(
        f"🗑️ <b>{html.escape(platform.capitalize())}</b> hesabı <code>@{html.escape(username)}</code> "
        "ban takibinden çıkarıldı.",
        parse_mode=ParseMode.HTML,
    )


async def list_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return

    ig_list = ", ".join(sorted(tracked_accounts["instagram"])) or "Yok"
    tt_list = ", ".join(sorted(tracked_accounts["tiktok"])) or "Yok"
    ig_ban = ", ".join(sorted(ban_watch["instagram"])) or "Yok"
    tt_ban = ", ".join(sorted(ban_watch["tiktok"])) or "Yok"
    proxy_info = f"{len(proxy_list)} adet" if proxy_list else "Yok (doğrudan bağlantı)"

    msg = (
        "📋 <b>Takip Edilen Yasaklı Hesaplar (3 Dk Periyot):</b>\n\n"
        f"📸 <b>Instagram:</b> {html.escape(ig_list)}\n"
        f"🎵 <b>TikTok:</b> {html.escape(tt_list)}\n\n"
        "👁️ <b>Ban Takibi (açık hesaplar):</b>\n"
        f"📸 <b>Instagram:</b> {html.escape(ig_ban)}\n"
        f"🎵 <b>TikTok:</b> {html.escape(tt_ban)}\n\n"
        f"🌐 <b>Proxy:</b> {proxy_info}"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


# --- PROXY KOMUTLARI ---
async def add_proxy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return

    if not context.args:
        await update.message.reply_text(
            "Kullanım:\n"
            "<code>/proxyekle host:port</code>\n"
            "<code>/proxyekle host:port:kullanıcı:şifre</code>\n"
            "<code>/proxyekle http://kullanıcı:şifre@host:port</code>\n"
            "<code>/proxyekle socks5://host:port</code>\n\n"
            "Birden fazla proxy'yi boşlukla veya alt alta yazarak tek seferde ekleyebilirsiniz.",
            parse_mode=ParseMode.HTML,
        )
        return

    added, duplicate, invalid, socks_warn = [], [], [], False
    for raw in context.args:
        p = normalize_proxy(raw)
        if not p:
            invalid.append(raw[:30])
        elif p in proxy_list:
            duplicate.append(mask_proxy(p))
        else:
            proxy_list.append(p)
            added.append(mask_proxy(p))
            if is_socks(p) and ProxyConnector is None:
                socks_warn = True
    save_proxies()

    # Şifre içeren mesajı sohbetten silmeyi dene
    try:
        await update.message.delete()
    except Exception:
        pass

    lines = []
    if added:
        lines.append("✅ <b>Eklendi:</b>\n" + "\n".join(f"• <code>{html.escape(a)}</code>" for a in added))
    if duplicate:
        lines.append("ℹ️ <b>Zaten listede:</b>\n" + "\n".join(f"• <code>{html.escape(d)}</code>" for d in duplicate))
    if invalid:
        lines.append("❌ <b>Geçersiz biçim:</b>\n" + "\n".join(f"• <code>{html.escape(i)}</code>" for i in invalid))
    if socks_warn:
        lines.append("⚠️ SOCKS proxy için sunucuya <code>aiohttp-socks</code> paketi kurulmalı.")
    lines.append(f"\nToplam proxy: <b>{len(proxy_list)}</b>. Test için: <code>/proxytest</code>")

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="\n\n".join(lines),
        parse_mode=ParseMode.HTML,
    )


async def remove_proxy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return

    if not context.args:
        await update.message.reply_text(
            "Kullanım: <code>/proxysil numara</code> veya <code>/proxysil hepsi</code>\n"
            "Numaraları görmek için: <code>/proxyliste</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    arg = context.args[0].strip().lower()
    if arg in ("hepsi", "all"):
        count = len(proxy_list)
        proxy_list.clear()
        proxy_stats.clear()
        save_proxies()
        await update.message.reply_text(f"🗑️ {count} proxy silindi. Artık doğrudan bağlantı kullanılacak.")
        return

    if arg.isdigit() and 1 <= int(arg) <= len(proxy_list):
        removed = proxy_list.pop(int(arg) - 1)
        proxy_stats.pop(removed, None)
        save_proxies()
        await update.message.reply_text(
            f"🗑️ Silindi: <code>{html.escape(mask_proxy(removed))}</code>\nKalan proxy: {len(proxy_list)}",
            parse_mode=ParseMode.HTML,
        )
        return

    await update.message.reply_text("Geçersiz numara. Listeyi görmek için /proxyliste yazın.")


async def list_proxies(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return

    if not proxy_list:
        await update.message.reply_text(
            "🌐 Proxy listesi boş. Bot doğrudan sunucu IP'siyle bağlanıyor.\n"
            "Eklemek için: /proxyekle host:port"
        )
        return

    lines = ["🌐 <b>Proxy Listesi</b>\n"]
    for i, p in enumerate(proxy_list, 1):
        st = proxy_stats.get(p, {"ok": 0, "fail": 0})
        lines.append(
            f"{i}) <code>{html.escape(mask_proxy(p))}</code>\n"
            f"    Başarılı: {st['ok']} | Başarısız: {st['fail']}"
        )
    lines.append("\nCanlı test için: <code>/proxytest</code>")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def proxy_test_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return

    # 0. satır: proxy'siz doğrudan bağlantı (sunucunun kendi IP'si)
    targets = [None] + list(proxy_list)
    labels = ["Doğrudan (proxy yok)"] + [mask_proxy(p) for p in proxy_list]
    results: list = [None] * len(targets)

    def render(done: bool) -> str:
        header = "✅ <b>Proxy testi tamamlandı</b>" if done else "🔄 <b>Proxy testi sürüyor...</b>"
        body = "\n\n".join(format_test_line(labels[i], results[i]) for i in range(len(targets)))
        legend = (
            "\n\n✅ çalışıyor | 🚫 engelli/yanıtsız (IP engellenmiş olabilir)"
            if done else ""
        )
        return f"{header}\n\n{body}{legend}"

    msg = await update.message.reply_text(render(False), parse_mode=ParseMode.HTML)
    lock = asyncio.Lock()

    async def run(i: int) -> None:
        res = await test_proxy(targets[i])
        results[i] = res
        if targets[i]:
            _record(targets[i], res["ok"] and res["ig"] != UNKNOWN)
        async with lock:
            try:
                await msg.edit_text(render(False), parse_mode=ParseMode.HTML)
            except Exception as e:
                logging.debug(f"Mesaj güncellenemedi: {e}")

    await asyncio.gather(*(run(i) for i in range(len(targets))))

    try:
        await msg.edit_text(render(True), parse_mode=ParseMode.HTML)
    except Exception as e:
        logging.debug(f"Son mesaj güncellenemedi: {e}")


# =====================================================================
#  WEB SUNUCUSU (UptimeRobot)
# =====================================================================
async def handle_ping(request):
    return web.Response(text="Telegram Bot is active and running!")


# =====================================================================
#  ANA ÇALIŞTIRMA
# =====================================================================
async def main() -> None:
    if not TOKEN or not MY_CHAT_ID:
        logging.error("HATA: BOT_TOKEN veya MY_CHAT_ID çevre değişkenleri eksik!")
        return

    load_tracked_accounts()
    load_proxies()
    logging.info(f"{len(proxy_list)} proxy yüklendi.")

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
    application.add_handler(CommandHandler("banekle", add_ban_watch))
    application.add_handler(CommandHandler("bansil", remove_ban_watch))
    application.add_handler(CommandHandler("proxyekle", add_proxy))
    application.add_handler(CommandHandler("proxysil", remove_proxy))
    application.add_handler(CommandHandler("proxyliste", list_proxies))
    application.add_handler(CommandHandler("proxytest", proxy_test_command))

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
