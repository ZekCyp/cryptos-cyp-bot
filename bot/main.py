"""@Cryptos.cyp otomatik piyasa istihbaratı paylaşım botu.

Kullanım:
  python -m bot.main prepare            # haberi seç, yaz, doğrula, kartı üret
  python -m bot.main publish URL        # hazırlanan içeriği Instagram'da yayınla
  python -m bot.main demo               # ağ bağlantısı olmadan örnek kart üret
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import card, config, sources, validate, writer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("bot")
TZ = ZoneInfo("Europe/Istanbul")


# ------------------------------------------------------------------ Geçmiş
def load_history() -> list[dict]:
    if config.HISTORY_FILE.exists():
        return json.loads(config.HISTORY_FILE.read_text(encoding="utf-8"))
    return []


def save_history(history: list[dict]) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    history = [h for h in history if h["ts"] >= cutoff]
    config.STATE_DIR.mkdir(exist_ok=True)
    config.HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"\w+", s.lower()) if len(w) > 3}


def is_repeat(item: sources.NewsItem, history: list[dict]) -> bool:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=config.HISTORY_DAYS)).isoformat()
    tw = _words(item.title)
    for h in history:
        if h["ts"] < cutoff:
            continue
        if item.link and item.link == h.get("link"):
            return True
        hw = _words(h.get("title", ""))
        if tw and hw and len(tw & hw) / len(tw | hw) > 0.5:
            return True
    return False


# ---------------------------------------------------------- Biçim düzeltmeleri
_STRAY = "'\"`’‘“”´"
_PCT_AFTER = re.compile(r"^([+\-−]?)\s*(\d[\d.,]*)\s*%\s*(\+?)$")      # -0,7%  -> −%0,7
_PCT_BEFORE = re.compile(r"^([+\-−]?)\s*%\s*([+\-−]?)\s*(\d[\d.,]*)\s*(\+?)$")  # %-0.7 -> −%0,7


def format_value(v: str) -> str:
    """Metrik değerini kart için temizler: fazladan işaretleri atar, yüzdeyi Türkçe biçime getirir."""
    v = card.strip_emoji(v)
    v = "".join(ch for ch in v if ch not in _STRAY).strip()
    m = _PCT_AFTER.match(v)
    if m:
        sign, num, plus = m.groups()
    else:
        m = _PCT_BEFORE.match(v)
        if not m:
            return "−" + v[1:] if v.startswith("-") else v
        sign, sign2, num, plus = m.groups()
        sign = sign or sign2
    if re.fullmatch(r"\d+\.\d{1,2}", num):     # 0.7 -> 0,7 (binlik ayırıcı değil, ondalık)
        num = num.replace(".", ",")
    sign = {"-": "−", "−": "−", "+": "+"}.get(sign, "")
    return f"{sign}%{num}{plus}"


TICKER_NAMES = {
    "NVDA": ["nvidia"], "TSM": ["tsmc", "taiwan semiconductor"], "ASML": ["asml"], "AMD": ["amd"],
    "INTC": ["intel"], "MU": ["micron"], "AVGO": ["broadcom"], "QCOM": ["qualcomm"], "ARM": ["arm holdings"],
    "MSFT": ["microsoft"], "GOOGL": ["alphabet", "google"], "AMZN": ["amazon"], "META": ["meta platforms"],
    "AAPL": ["apple"], "TSLA": ["tesla"], "ORCL": ["oracle"], "CRWV": ["coreweave"], "NBIS": ["nebius"],
    "IREN": ["iren"], "COIN": ["coinbase"], "MSTR": ["strategy", "microstrategy"], "HOOD": ["robinhood"],
    "IBIT": ["ibit", "ishares bitcoin"], "SOXL": ["soxl"], "BTC-USD": ["bitcoin", "btc"],
    "ETH-USD": ["ethereum", "ether", "eth"], "SOL-USD": ["solana"], "XRP-USD": ["xrp", "ripple"],
}


_GENERIC_NAME_WORDS = {"the", "inc", "corp", "corporation", "company", "holdings", "group", "technology",
                       "technologies", "international", "global", "limited", "ltd", "plc", "co", "and", "trust",
                       "fund", "etf", "shares", "class", "systems", "semiconductor", "platforms"}


def company_keywords(name: str) -> list[str]:
    """'Marvell Technology, Inc.' -> ['marvell']: şirket adının ayırt edici ilk kelimesi."""
    words = [w for w in re.findall(r"[a-z0-9]+", (name or "").lower())
             if len(w) >= 3 and w not in _GENERIC_NAME_WORDS]
    return words[:1]


def ticker_is_relevant(ticker: str, text: str, company_name: str = "") -> bool:
    """Etiket yalnızca şirket/varlık haberin başlığında veya metninde geçiyorsa gösterilir."""
    t = (ticker or "").strip().upper()
    if not t:
        return False
    low = text.lower()
    names = TICKER_NAMES.get(t, []) + [t.removesuffix("-USD").lower()] + company_keywords(company_name)
    return any(re.search(rf"(?<![\w]){re.escape(n)}(?![\w])", low) for n in names)


# --------------------------------------------------------------- Metin çıktısı
_TAG_RE = re.compile(r"^#[0-9A-Za-zÇĞİÖŞÜçğıöşü]{2,24}$")
_BANNED_TAGS = {"#keşfet", "#kesfet", "#explore", "#takip", "#follow", "#fyp", "#reels", "#instagood"}


def _category_key(category: str) -> str:
    c = (category or "").upper()
    for key, words in (("TURKEY", ["TURK", "TÜRK", "BIST", "TCMB"]), ("ETF", ["ETF", "FLOWS"]), ("SEMICONDUCTOR", ["SEMICONDUCTOR", "AI"]),
                       ("REGULATION", ["REGULATION", "POLICY", "LEGAL"]), ("GEOPOLITICS", ["GEOPOLITIC"]),
                       ("MACRO", ["MACRO", "CENTRAL", "GLOBAL MARKETS"]), ("CRYPTO", ["CRYPTO", "WEB3"])):
        if any(w in c for w in words):
            return key
    return ""


def build_hashtags(post: dict) -> str:
    """Marka etiketi + en fazla 4 geçerli konu etiketi (Instagram sınırı: 5)."""
    tags, seen = [config.BRAND_TAG], {config.BRAND_TAG.lower()}
    proposed = [t if str(t).startswith("#") else f"#{t}" for t in (post.get("hashtags") or [])]
    for t in proposed + config.DEFAULT_TOPIC_TAGS[_category_key(post.get("category", ""))]:
        t = str(t).strip()
        if _TAG_RE.match(t) and t.lower() not in seen and t.lower() not in _BANNED_TAGS:
            tags.append(t)
            seen.add(t.lower())
        if len(tags) >= config.MAX_HASHTAGS:
            break
    return " ".join(tags)


def build_caption(post: dict) -> str:
    imp = post["impacts"]
    lines = [
        post["hook"].strip(), "",
        post["context"].strip(), "",
    ]
    turkey = (post.get("turkey_impact") or "").strip()
    if turkey:
        lines += ["🇹🇷 TÜRK YATIRIMCI İÇİN NE ANLAMA GELİYOR?", turkey, ""]
    lines += [
        "PİYASA ETKİSİ",
        f"1. Kurumsal Oyuncular ve Likidite: {imp['institutional'].strip()}",
        f"2. Fiyat / Trend Dinamikleri: {imp['price'].strip()}",
        f"3. Küçük Yatırımcı İçin Risk/Fırsat Çerçevesi: {imp['retail'].strip()}", "",
        post["cta"].strip(), "",
        f"Kaynak: {post['source_name']}",
        config.DISCLAIMER,
    ]
    from . import voice
    if post.get("voiced") and (config.ELEVENLABS_ATTRIBUTION or voice.FREE_FALLBACK
                               or voice.voice_id() == config.ELEVENLABS_FREE_VOICE_ID):
        lines.append(config.ATTRIBUTION_LINE)
    lines += ["", build_hashtags(post)]
    return "\n".join(lines)


def build_markdown(post: dict) -> str:
    """Sayfanın orijinal iki bloklu formatı (arşiv ve kontrol için)."""
    return f"""[BLOK 1: GÖRSEL KART BİLGİLERİ]
- KATEGORİ ROZETİ: {post['category']}
- MANŞET: {post['headline']}
- METRİK 1: 📊 {post['metric1']['label']}: {post['metric1']['value']}
- METRİK 2: 🔥 {post['metric2']['label']}: {post['metric2']['value']}
- ÖZET VE İÇGÖRÜ: {post['summary']}
- GÖRSEL ÜRETİM PROMPTU (İngilizce): {post['image_prompt']}
- İMZA: {config.SIGNATURE}

[BLOK 2: INSTAGRAM AÇIKLAMASI (CAPTION)]
{post['caption']}
"""


def normalize(post: dict, story: sources.NewsItem) -> dict:
    post["headline"] = card.tr_upper(card.strip_emoji(post["headline"]).strip().rstrip("."))
    post["category"] = card.strip_emoji(post["category"]).upper().strip()
    for k in ("metric1", "metric2"):
        post[k]["label"] = card.strip_emoji(post[k]["label"]).rstrip(":").strip()
        post[k]["value"] = format_value(post[k]["value"])
    post["source_name"] = story.source
    post["source_link"] = story.link
    post["source_title"] = story.title
    post["caption"] = build_caption(post)
    return post


# --------------------------------------------------------------------- Akış
def _set_output(key: str, value: str) -> None:
    gh = os.getenv("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def _save_outputs(post: dict, image, now: datetime, story_image=None, extra_images=None, video=None,
                  cover=None) -> None:
    stamp = now.strftime("%Y%m%d-%H%M")
    config.POSTS_DIR.mkdir(exist_ok=True)
    config.OUTPUT_DIR.mkdir(exist_ok=True)
    img_rel = f"posts/{stamp}.jpg"
    image.save(config.ROOT / img_rel, "JPEG", quality=config.JPEG_QUALITY, optimize=True)
    images = [img_rel]
    post["image_path"] = img_rel
    if story_image is not None:
        story_rel = f"posts/{stamp}-story.jpg"
        story_image.save(config.ROOT / story_rel, "JPEG", quality=config.JPEG_QUALITY, optimize=True)
        post["story_image_path"] = story_rel
        images.append(story_rel)
    if extra_images:
        post["carousel_paths"] = [img_rel]
        for i, extra in enumerate(extra_images, start=2):
            rel = f"posts/{stamp}-{i}.jpg"
            extra.save(config.ROOT / rel, "JPEG", quality=config.JPEG_QUALITY, optimize=True)
            post["carousel_paths"].append(rel)
            images.append(rel)
    if video is not None:
        post["video_path"] = str(Path(video).relative_to(config.ROOT)) if Path(video).is_absolute() else str(video)
        images.append(post["video_path"])
    if cover is not None:
        cover_rel = f"posts/{stamp}-cover.jpg"
        cover.save(config.ROOT / cover_rel, "JPEG", quality=config.JPEG_QUALITY, optimize=True)
        post["cover_path"] = cover_rel
        images.append(cover_rel)
    post["created_at"] = now.isoformat()
    (config.OUTPUT_DIR / "post.json").write_text(json.dumps(post, ensure_ascii=False, indent=2), encoding="utf-8")
    (config.OUTPUT_DIR / "caption.txt").write_text(post["caption"], encoding="utf-8")
    (config.OUTPUT_DIR / "images.txt").write_text("\n".join(images) + "\n", encoding="utf-8")
    if post.get("type") != "rates":
        (config.OUTPUT_DIR / "post.md").write_text(build_markdown(post), encoding="utf-8")
    _set_output("image_path", img_rel)
    log.info("Hazır: %s%s | %s", img_rel, " + hikâye" if story_image is not None else "", post["headline"])


def wants_rates(now: datetime) -> bool:
    """Günün ilk paylaşımı (09:00-09:59 TSİ) kur tablosudur. POST_MODE=kur/haber ile elle seçilebilir."""
    mode = os.getenv("POST_MODE", "").strip().lower()
    if mode in ("kur", "rates"):
        return True
    if mode in ("haber", "news"):
        return False
    return now.hour == 9


def prepare() -> int:
    """09:00: güncel kur HİKÂYESİ + (salı-cumartesi) dünün KAPANIŞ ÖZETİ gönderisi.
    Pazar/pazartesi sabahı ve diğer saatlerde gönderi olarak haber paylaşılır."""
    now = datetime.now(TZ)
    if config.END_DATE and now.date().isoformat() > config.END_DATE:
        log.info("Proje %s tarihinde sona erdi; paylaşım yapılmıyor.", config.END_DATE)
        _set_output("skip", "true")
        return 0
    story_image = None
    if wants_rates(now):
        from . import rates
        try:
            story_image = rates.build_story(now)
        except Exception as exc:
            log.warning("Kur hikâyesi üretilemedi: %s", exc)
        try:
            built = rates.build_close_post(now)
        except Exception as exc:
            log.warning("Kapanış özeti üretilemedi: %s", exc)
            built = None
        if built:
            post, image = built
            video = cover = None
            if config.CLOSE_REEL_ENABLED:   # salı-cumartesi kapanış özeti SESSİZ Reels (kredi harcamaz)
                try:
                    config.POSTS_DIR.mkdir(exist_ok=True)
                    made = rates.build_close_reel(post["rows"], date.fromisoformat(post["close_day"]), now,
                                                  config.POSTS_DIR / f"{now:%Y%m%d-%H%M}-close.mp4")
                except Exception as exc:
                    log.warning("Kapanış Reels'i üretilemedi, görsel gönderiyle devam: %s", exc)
                    made = None
                if made:
                    video, cover = made
            _save_outputs(post, image, now, story_image, video=video, cover=cover)
            print(post["caption"])
            return 0
        log.info("Bu sabah kapanış özeti yok; gönderi olarak haber paylaşılacak.")
    built = build_news_post()
    if not built:
        if story_image is not None:
            log.error("Haber üretilemedi; yalnızca hikâye paylaşılamaz (gönderi gerekli).")
        return 1
    post, image = built
    extras = []
    from . import slides
    if config.CAROUSEL_ENABLED:
        extras = slides.build_extra_slides(post, seed=int(now.timestamp()))
        log.info("Kaydırmalı gönderi: %d slayt.", 1 + len(extras))
    video = None
    from . import reels
    if reels.is_reel_slot(now) and card.LAST_BACKGROUND is not None:
        config.POSTS_DIR.mkdir(exist_ok=True)
        voiced = reels.is_voiced_slot(now) or os.getenv("POST_FORMAT") == "reels"
        video = reels.render_video(post, card.LAST_BACKGROUND, slides.LAST_CHART,
                                   config.POSTS_DIR / f"{now:%Y%m%d-%H%M}-reel.mp4", voiced=voiced)
        if video and voiced and reels.LAST_VOICED:
            post["voiced"] = True
            post["caption"] = build_caption(post)   # seslendirme atfı (ayar açıksa) açıklamaya eklenir
    if story_image is None and config.NEWS_STORY_ENABLED:
        try:
            story_image = slides.build_post_story(image, has_more=bool(extras))
        except Exception as exc:
            log.warning("Haber hikâyesi üretilemedi: %s", exc)
    _save_outputs(post, image, now, story_image, extras, video)
    print(build_markdown(post))
    return 0


def build_news_post():
    history = load_history()
    news = [n for n in sources.fetch_news() if not is_repeat(n, history)]
    if len(news) < 3:
        log.info("Son %d saatte yeterli yeni haber yok, pencere 48 saate genişletiliyor.", config.NEWS_WINDOW_HOURS)
        news = [n for n in sources.fetch_news(48) if not is_repeat(n, history)]
    if not news:
        log.error("Yeni haber bulunamadı; bu çalışmada paylaşım yapılmayacak.")
        return None
    news = news[:config.MAX_ITEMS_TO_MODEL]
    by_id = {n.id: n for n in news}
    market = sources.fetch_market_snapshot()
    recent = [h["headline"] for h in history if h.get("type") != "rates"][-8:]

    llm = writer.Gemini()
    post = None
    excluded: set[int] = set()
    for round_no in range(2):  # ilk seçimdeki haberlerin metni okunamazsa bir kez yeniden seçilir
        pool = [n for n in news if n.id not in excluded]
        if not pool:
            break
        sel = writer.select_story(llm, "\n".join(n.for_prompt() for n in pool), market, recent)
        log.info("Seçim %d: #%s (yedek #%s) — %s", round_no + 1, sel["selected_id"], sel["runner_up_id"],
                 sel["reason"])
        candidates = [by_id[i] for i in (sel["selected_id"], sel["runner_up_id"])
                      if i in by_id and i not in excluded]
        if not candidates:
            candidates = pool[:2]
        related_items = [by_id[i] for i in sel.get("related_ids", []) if i in by_id][:5]
        related = "\n".join(f"- ({r.source}) {r.title}: {r.summary[:400]}" for r in related_items)

        for story in candidates:
            excluded.add(story.id)
            article = sources.fetch_article_text(story.link)
            if len(article) < config.MIN_ARTICLE_CHARS:
                # Ücretli/kapalı içerik: model yalnızca başlığı görür, ana rakamlara ulaşamaz.
                log.warning("Haber metni okunamadı (%d karakter, muhtemelen ücretli içerik), atlanıyor: %s",
                            len(article), story.title)
                continue
            source_text = "\n".join([story.title, story.summary, article, related, market])
            feedback = None
            for attempt in range(3):
                draft = normalize(writer.write_post(llm, story, article, related, market, feedback), story)
                errors = validate.check_post(draft, source_text)
                if not errors:
                    post = draft
                    story_text = f"{story.title} {story.summary} {article}"
                    break
                log.warning("Taslak %d kontrolden geçemedi: %s", attempt + 1, " | ".join(errors))
                feedback = errors
            if post:
                break
            log.warning("Haber atlanıyor, yedek habere geçiliyor: %s", story.title)
        if post:
            break
    if not post:
        log.error("Doğrulamadan geçen içerik üretilemedi; yanlış veri yayınlamamak için paylaşım iptal.")
        return None

    ticker = post.get("ticker", "")
    quote = sources.fetch_quote(ticker) if ticker else None
    if quote and not ticker_is_relevant(ticker, story_text, quote.get("name", "")):
        log.info("Borsa kodu %s (%s) haber metninde geçmiyor, etiket gösterilmeyecek.", ticker, quote.get("name"))
        quote = None
    post["quote"] = quote
    if post["quote"]:
        log.info("Borsa kodu etiketi: %s %+.2f%%", post["quote"]["symbol"], post["quote"]["change"])

    now = datetime.now(TZ)
    image = card.build_card(post, seed=int(now.timestamp()), when=now)
    return post, image


def publish(url: str) -> int:
    """url: görsellerin herkese açık klasör adresi ('/' ile biter) ya da doğrudan gönderi görseli."""
    from . import instagram

    post = json.loads((config.OUTPUT_DIR / "post.json").read_text(encoding="utf-8"))
    if url.endswith("/"):
        feed_url = url + Path(post["image_path"]).name
        story_url = url + Path(post["story_image_path"]).name if post.get("story_image_path") else None
    else:
        feed_url, story_url = url, None
    if os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes"):
        log.info("DRY_RUN açık: Instagram'a gönderilmedi. Gönderi: %s | Hikâye: %s", feed_url, story_url)
        return 0
    story_done = False
    if url.endswith("/") and post.get("video_path") and post.get("type") != "rates":
        try:  # Reels günlerinde hikâyede de hareketli video gösterilir
            instagram.publish_video_story(url + Path(post["video_path"]).name)
            story_done = True
        except Exception as exc:
            log.warning("Video hikâye yayınlanamadı, görsel hikâyeye geçiliyor: %s", exc)
    if story_url and not story_done:
        try:
            instagram.publish_story(story_url)
        except Exception as exc:  # hikâye başarısız olsa da gönderi yayınlanır
            log.warning("Hikâye yayınlanamadı: %s", exc)
    media_id = None
    if url.endswith("/") and post.get("video_path"):
        try:
            cover_rel = post.get("cover_path") or post.get("story_image_path")
            cover = url + Path(cover_rel).name if cover_rel else None
            media_id = instagram.publish_reel(url + Path(post["video_path"]).name, post["caption"], cover)
        except Exception as exc:  # Reels başarısız olursa kaydırmalı gönderiyle devam
            log.warning("Reels yayınlanamadı, kaydırmalı gönderiyle devam ediliyor: %s", exc)
    if media_id is None and url.endswith("/") and len(post.get("carousel_paths") or []) > 1:
        try:
            media_id = instagram.publish_carousel([url + Path(p).name for p in post["carousel_paths"]],
                                                  post["caption"])
        except Exception as exc:  # kaydırmalı gönderi başarısız olursa tek görselle yayınla
            log.warning("Kaydırmalı gönderi yayınlanamadı, tek görselle devam ediliyor: %s", exc)
    if media_id is None:
        media_id = instagram.publish_image(feed_url, post["caption"])
    history = load_history()
    history.append({"ts": datetime.now(timezone.utc).isoformat(), "link": post["source_link"],
                    "title": post["source_title"], "headline": post["headline"],
                    "image": post["image_path"], "media_id": media_id, "type": post.get("type", "news"),
                    "format": "reels" if post.get("video_path") else "post"})
    save_history(history)
    return 0


def demo() -> int:
    """Ağsız örnek: kart tasarımını ve doğrulamayı yerelde görmek için."""
    story = sources.NewsItem(1, "CoinDesk", "Bitcoin ETFs snap four-day outflow streak with $523.4M inflows",
                             "US spot bitcoin ETFs recorded $523.4 million in net inflows on Thursday...",
                             "https://example.com", datetime.now(timezone.utc))
    post = {
        "category": "INSTITUTIONAL FLOWS & ETF",
        "headline": "Spot Bitcoin ETF'lerinde dört günlük çıkış serisi sona erdi",
        "metric1": {"label": "24 Saatlik Net Akış", "value": "+523,4 Milyon $"},
        "metric2": {"label": "Önceki 4 Günün Toplam Çıkışı", "value": "-1,18 Milyar $"},
        "summary": "IBIT öncülüğündeki girişler, dört seanslık çıkış baskısının ardından kurumsal talebin "
                   "yeniden güç kazandığına işaret ediyor. Akışların kalıcılığı, Fed beklentileri ve dolar "
                   "endeksindeki seyirle doğrudan ilişkili olacak.",
        "image_prompt": "abstract dark navy financial terminal, neon cyan data streams, no text",
        "hook": "Dört seans süren kurumsal çıkışın ardından ETF kanalında yön yeniden değişti.",
        "context": "ABD spot Bitcoin ETF'leri perşembe günü 523,4 milyon $ net giriş kaydetti. Önceki dört "
                   "seansta toplam çıkış 1,18 milyar $ seviyesindeydi.",
        "impacts": {"institutional": "Girişlerin büyük bölümü en likit fonlarda yoğunlaştı.",
                    "price": "Spot talep, kısa vadeli satış baskısını dengeleyen bir unsur olarak izleniyor.",
                    "retail": "Tek günlük akış veri trend teyidi değildir; serinin devamı izlenmeli."},
        "cta": "Sizce bu giriş kalıcı bir dönüşün başlangıcı mı, yoksa teknik bir tepki mi?",
    }
    post = normalize(post, story)
    print("Doğrulama:", validate.check_post(post, "523.4 million ... total outflows of $1.18 billion") or "geçti")
    now = datetime.now(TZ)
    config.OUTPUT_DIR.mkdir(exist_ok=True)
    img = card.render_card(post, card.background_procedural(42), now)
    img.save(config.OUTPUT_DIR / "demo_card.jpg", "JPEG", quality=config.JPEG_QUALITY)
    (config.OUTPUT_DIR / "demo_post.md").write_text(build_markdown(post), encoding="utf-8")
    print(build_markdown(post))
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "prepare"
    if cmd == "prepare":
        sys.exit(prepare())
    if cmd == "publish":
        sys.exit(publish(sys.argv[2]))
    if cmd == "demo":
        sys.exit(demo())
    print(__doc__)
    sys.exit(2)
