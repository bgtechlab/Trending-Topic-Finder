"""
Trending Topic Finder — 7 Channels
====================================
Sirf Telegram Bot API + GitHub Actions se chalta hai. Koi paid/official
YouTube/Google/Reddit API key nahi chahiye — sab public endpoints /
yt-dlp scraping se kaam hota hai. (Gemini scoring optional hai, agar
GEMINI_API_KEY secret set hai to use hota hai, warna heuristic scoring
apne aap chal jaata hai.)

Features:
  - Multi-source trend detection: YouTube + Reddit + Google Trends
  - Duplicate topic filtering (history.json ke against)
  - Recency + view-count based smart sorting
  - Optional AI (Gemini) viral-potential scoring
  - Competitor channel watch
  - Telegram inline buttons: ✅ Use this / ❌ Skip (list track hoti hai)
  - Daily scheduled run + manual "/start" run dono support
  - Performance feedback loop (purani uploaded videos ke views check)

Auto-pipeline (topic -> video -> upload) is NOT included (user ne mana kiya).
"""

import os
import json
import time
import subprocess
import requests
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote_plus

# ---------------------------------------------------------------------
# CONFIG — 7 channels aur unki niche keywords
# ---------------------------------------------------------------------

CHANNELS = {
    "sg-news-automation": {
        "label": "SG News24 (Cricket & Sports)",
        "keywords": ["cricket news today", "cricket match highlights", "IPL news 2026", "sports news hindi"],
        "competitors": ["https://www.youtube.com/@SGNews18"],
    },
    "tech-review-bot": {
        "label": "BG Craters (Product Review)",
        "keywords": ["new phone launch 2026", "gadget review india", "amazon product review", "smartphone unboxing"],
        "competitors": ["https://www.youtube.com/@BGCraters"],
    },
    "bg-auto-job-bot": {
        "label": "BK GrowUp (Sarkari Naukri)",
        "keywords": ["railway vacancy 2026", "ssc cgl update", "banking job notification", "upsc exam update", "gk gs current affairs"],
        "competitors": ["https://www.youtube.com/@GrowUp1307"],
    },
    "history-facts-bot": {
        "label": "Hindi History Facts",
        "keywords": ["history facts hindi", "itihas rochak tathya", "world history hindi"],
        "competitors": [],
    },
    "reels-bot": {
        "label": "BG Reels Bot",
        "keywords": ["trending reel product", "viral gadget shorts", "amazon finds shorts"],
        "competitors": [],
    },
    "podcast-summary": {
        "label": "BG Podcast (Podcast Summary)",
        "keywords": ["hindi podcast", "raj shamani podcast", "business podcast hindi", "motivational podcast hindi"],
        "competitors": [],
        # Podcast bot ko lambi YouTube video ka link chahiye
        "long_only": True,
        "min_seconds": 20 * 60,
    },
    "documentary": {
        "label": "BG Documentary",
        "keywords": ["documentary in hindi", "mystery documentary hindi", "history documentary hindi", "science space documentary hindi"],
        "competitors": [],
        "long_only": True,
        "min_seconds": 5 * 60,
    },
}

# Sirf in channels ki list banti hai. Baaki band hain — chalu karne ke liye
# unki key yahan jod do.
ENABLED_CHANNELS = {"sg-news-automation"}

HISTORY_FILE = "history.json"
TOP_N = 5
SEEN_LIMIT = 2000  # competitor ke itne purane URL yaad rakhne hain
RECENCY_DAYS = 3  # kitne purane videos tak consider karna hai

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")  # optional
GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.6-flash"]

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"


# ---------------------------------------------------------------------
# 1) TREND FETCHING (multi-source)
# ---------------------------------------------------------------------

def fetch_youtube_trending(keyword, limit=10):
    """yt-dlp ke through YouTube search results nikalna — koi API key nahi.
    IMPORTANT: --flat-playlist use karte hain taaki yt-dlp har video ka
    poora page na khole (jo 'Sign in to confirm you're not a bot' wala
    error trigger karta hai GitHub Actions ke cloud IP par). Flat mode
    sirf search-result list nikalta hai, view_count/upload_date nahi
    milta — isliye position-based score fallback use karte hain."""
    try:
        cmd = [
            "yt-dlp",
            f"ytsearch{limit}:{keyword}",
            "--flat-playlist",
            "--dump-json",
            "--no-warnings",
            "--skip-download",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            print(f"[youtube] non-zero exit for '{keyword}': {result.stderr.strip()[:500]}")
        videos = []
        for rank, line in enumerate(result.stdout.strip().split("\n")):
            if not line:
                continue
            try:
                data = json.loads(line)
                videos.append({
                    "title": data.get("title", ""),
                    "url": f"https://www.youtube.com/watch?v={data.get('id')}",
                    "views": data.get("view_count") or 0,
                    "upload_date": data.get("upload_date"),
                    "rank": rank,
                    "source": "youtube",
                })
            except json.JSONDecodeError:
                continue
        print(f"[youtube] '{keyword}' -> {len(videos)} results")
        return videos
    except Exception as e:
        print(f"[youtube] error for '{keyword}': {e}")
        return []


def fetch_reddit_trending(keyword, limit=10):
    """Reddit ka RSS/Atom search feed — JSON endpoint (.json) datacenter
    IPs (GitHub Actions) ko aksar block kar deta hai, RSS zyada reliable
    rehta hai."""
    try:
        import xml.etree.ElementTree as ET
        url = f"https://www.reddit.com/search.rss?q={keyword}&sort=hot&limit={limit}"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code != 200:
            print(f"[reddit] '{keyword}' -> status {resp.status_code}, body: {resp.text[:200]}")
            return []
        root = ET.fromstring(resp.content)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        posts = []
        for rank, entry in enumerate(root.findall("atom:entry", ns)):
            title_el = entry.find("atom:title", ns)
            link_el = entry.find("atom:link", ns)
            updated_el = entry.find("atom:updated", ns)
            title = title_el.text if title_el is not None else ""
            link = link_el.get("href") if link_el is not None else ""
            upload_date = None
            if updated_el is not None and updated_el.text:
                upload_date = updated_el.text[:10].replace("-", "")
            posts.append({
                "title": title, "url": link, "views": 0,
                "upload_date": upload_date, "rank": rank, "source": "reddit",
            })
        print(f"[reddit] '{keyword}' -> {len(posts)} results")
        return posts
    except Exception as e:
        print(f"[reddit] error for '{keyword}': {e}")
        return []


def fetch_google_trends_related(keyword):
    """
    Google Trends ka unofficial 'related queries' endpoint scrape karna.
    Koi key nahi chahiye, lekin ye endpoint kabhi-kabhi format badal deta
    hai — isliye try/except ke saath best-effort hai.
    """
    try:
        url = (
            "https://trends.google.com/trends/api/dailytrends"
            "?hl=hi-IN&tz=-330&geo=IN"
        )
        resp = requests.get(url, timeout=15)
        if resp.status_code != 200:
            print(f"[google_trends] status {resp.status_code}, body: {resp.text[:200]}")
            return []
        raw = resp.text.replace(")]}',", "", 1)
        data = json.loads(raw)
        trends = []
        for day in data.get("default", {}).get("trendingSearchesDays", []):
            for item in day.get("trendingSearches", []):
                title = item.get("title", {}).get("query", "")
                if keyword.split()[0].lower() in title.lower():
                    trends.append({
                        "title": title,
                        "url": f"https://www.google.com/search?q={title.replace(' ', '+')}",
                        "views": item.get("formattedTraffic", "0"),
                        "upload_date": datetime.now(timezone.utc).strftime("%Y%m%d"),
                        "source": "google_trends",
                    })
        print(f"[google_trends] '{keyword}' -> {len(trends)} results")
        return trends
    except Exception as e:
        print(f"[google_trends] error: {e}")
        return []


def fetch_youtube_long(keyword, min_seconds, limit=15):
    """Sirf lambi YouTube videos. Pehle 'is hafte + 20 min se lambi' filter
    wala search, kuch na mile to normal search. Duration check dono par."""
    search_url = (
        "https://www.youtube.com/results?search_query="
        f"{quote_plus(keyword)}&sp=EgQIAxgC"
    )
    for query in (search_url, f"ytsearch{limit}:{keyword}"):
        try:
            cmd = [
                "yt-dlp", query, "--flat-playlist", "--dump-json",
                "--playlist-end", str(limit), "--no-warnings",
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if result.returncode != 0:
                print(f"[youtube-long] non-zero exit for '{keyword}': {result.stderr.strip()[:500]}")
            videos = []
            for rank, line in enumerate(result.stdout.strip().split("\n")):
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                duration = data.get("duration") or 0
                if duration < min_seconds or not data.get("id"):
                    continue
                videos.append({
                    "title": data.get("title") or "",
                    "url": f"https://www.youtube.com/watch?v={data['id']}",
                    "views": data.get("view_count") or 0,
                    "upload_date": data.get("upload_date"),
                    "duration": int(duration),
                    "rank": rank,
                    "source": "youtube",
                })
            print(f"[youtube-long] '{keyword}' -> {len(videos)} results")
            if videos:
                return videos
        except Exception as e:
            print(f"[youtube-long] error for '{keyword}': {e}")
    return []


def fetch_all_sources(keywords):
    combined = []
    for kw in keywords:
        combined += fetch_youtube_trending(kw)
        combined += fetch_reddit_trending(kw)
    # Google Trends sirf ek baar per channel (rate-limit friendly)
    combined += fetch_google_trends_related(keywords[0])
    return combined


# ---------------------------------------------------------------------
# 2) FILTERING — recency + duplicate removal
# ---------------------------------------------------------------------

def load_history():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_history(history):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def is_recent(upload_date_str, days=RECENCY_DAYS):
    if not upload_date_str:
        return True  # date na mile to reject mat karo
    try:
        d = datetime.strptime(upload_date_str, "%Y%m%d")
        return d >= datetime.now() - timedelta(days=days)
    except Exception:
        return True


def dedupe_and_filter(topics, used_titles):
    # Pichhli lists se sirf title match hota hai: title badla ho to video
    # dobara aa sakta hai. Ek hi list mein same URL do baar nahi.
    seen_titles = set()
    seen_urls = set()
    filtered = []
    for t in topics:
        title_key = t["title"].strip().lower()
        if title_key in seen_titles or title_key in used_titles or t["url"] in seen_urls:
            continue
        if not is_recent(t.get("upload_date")):
            continue
        seen_titles.add(title_key)
        seen_urls.add(t["url"])
        filtered.append(t)
    return filtered


# ---------------------------------------------------------------------
# 3) SCORING — heuristic (default) + optional Gemini boost
# ---------------------------------------------------------------------

def heuristic_score(topic):
    views = topic.get("views", 0)
    try:
        views = float(str(views).replace("K", "e3").replace("M", "e6")
                       .replace("+", "").replace(",", "") or 0)
        views = float(views)
    except Exception:
        views = 0
    if not views:
        # views na milne par (flat-playlist/RSS) result ki position use karo —
        # jitna upar result utna zyada relevant maana jaata hai
        rank = topic.get("rank", 5)
        views = max(0, 100 - (rank * 10))
    recency_bonus = 1.5 if topic.get("source") == "google_trends" else 1.0
    return views * recency_bonus


def gemini_scores(topics, niche_label):
    """Optional: GEMINI_API_KEY set hai to ek channel ke saare topics ko ek
    hi request mein 0-10 score deta hai. Return: {index: score}.
    Fail hone par khali dict, tab heuristic scoring chalti hai."""
    if not GEMINI_API_KEY or not topics:
        return {}
    listing = "\n".join(f"{i}. {t['title']}" for i, t in enumerate(topics))
    prompt = (
        f"Channel niche: {niche_label}\n"
        "Neeche har line ek video topic hai (number. title). Har topic ka viral "
        "potential is channel ke liye 0 se 10 ke beech do. Niche se bahar wale "
        "topic ko kam score do.\n"
        'Sirf JSON do, jaise {"0": 7, "1": 3}\n\n'
        f"{listing}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    for attempt, model in enumerate(GEMINI_MODELS):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            resp = requests.post(
                url, json=payload, timeout=90,
                headers={"x-goog-api-key": GEMINI_API_KEY},
            )
            if resp.status_code != 200:
                print(f"[gemini] {model} status {resp.status_code}: {resp.text[:300]}")
                if resp.status_code not in (404, 429, 500, 502, 503, 504):
                    return {}
            else:
                text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                scores = {
                    int(k): max(0.0, min(10.0, float(v)))
                    for k, v in json.loads(text).items()
                }
                print(f"[gemini] {niche_label} -> {len(scores)} topics scored ({model})")
                return scores
        except Exception as e:
            print(f"[gemini] {model} failed: {e}")
        if attempt < len(GEMINI_MODELS) - 1:
            time.sleep(5)
    return {}


def rank_topics(topics, niche_label):
    ai = gemini_scores(topics, niche_label)
    for i, t in enumerate(topics):
        h = heuristic_score(t)
        t["score"] = (h / 1000.0) + ai.get(i, 0) * 100  # dono scale ko mila diya
        t["score_type"] = "gemini_plus_heuristic" if i in ai else "views_or_search_rank_heuristic"
    topics.sort(key=lambda x: x["score"], reverse=True)
    return topics[:TOP_N]


# ---------------------------------------------------------------------
# 4) COMPETITOR WATCH
# ---------------------------------------------------------------------

def fetch_competitor_latest(channel_url, limit=3):
    try:
        cmd = [
            "yt-dlp", channel_url, "--flat-playlist", "--dump-json",
            "--playlist-end", str(limit), "--no-warnings",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        videos = []
        for line in result.stdout.strip().split("\n"):
            if not line:
                continue
            data = json.loads(line)
            videos.append({
                "title": data.get("title", ""),
                "url": f"https://www.youtube.com/watch?v={data.get('id')}",
            })
        return videos
    except Exception as e:
        print(f"[competitor] error: {e}")
        return []


# ---------------------------------------------------------------------
# 5) PERFORMANCE FEEDBACK LOOP
# ---------------------------------------------------------------------

def track_uploaded_video_performance(video_url):
    """Purani uploaded video ke current views nikalna (public page se)."""
    try:
        cmd = ["yt-dlp", video_url, "--dump-json", "--no-warnings", "--skip-download"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        data = json.loads(result.stdout.strip())
        return data.get("view_count", 0)
    except Exception:
        return None


def update_performance_log(history):
    """History mein saved purani uploaded videos ke views refresh karna,
    taaki pata chale kaunsi category best chal rahi hai."""
    for channel, entries in history.items():
        if channel not in ENABLED_CHANNELS:
            continue
        for entry in entries.get("uploaded", []):
            views = track_uploaded_video_performance(entry["url"])
            if views is not None:
                entry["latest_views"] = views
    return history


def best_performing_category(history):
    """Feedback loop: sabse zyada views wali category dhoondo taaki
    agli baar usko priority mil sake."""
    scores = {}
    for channel, entries in history.items():
        if channel not in ENABLED_CHANNELS:
            continue
        total = sum(e.get("latest_views", 0) for e in entries.get("uploaded", []))
        scores[channel] = total
    if not scores:
        return None
    return max(scores, key=scores.get)


# ---------------------------------------------------------------------
# 6) TELEGRAM MESSAGING
# ---------------------------------------------------------------------

def send_telegram_message(text, reply_markup=None):
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)
    requests.post(f"{TELEGRAM_API}/sendMessage", data=payload, timeout=15)


def build_topic_keyboard(channel_key, topics):
    buttons = []
    for i, t in enumerate(topics):
        buttons.append([
            {"text": "✅ Use", "callback_data": f"use|{channel_key}|{i}"},
            {"text": "❌ Skip", "callback_data": f"skip|{channel_key}|{i}"},
        ])
    return {"inline_keyboard": buttons}


def format_channel_message(channel_key, label, topics):
    lines = [f"<b>📺 {label}</b> — Top {len(topics)} Trending Topics\n"]
    for i, t in enumerate(topics, 1):
        extra = f", {t['duration'] // 60} min" if t.get("duration") else ""
        lines.append(f"{i}. {escape(t['title'])}\n   🔗 {escape(t['url'])}  (source: {t['source']}{extra})")
    return "\n".join(lines)


# ---------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------

def main():
    history = load_history()

    for channel_key, cfg in CHANNELS.items():
        if channel_key not in ENABLED_CHANNELS:
            continue
        used_titles = {
            e["title"].strip().lower()
            for e in history.get(channel_key, {}).get("suggested", [])
        }

        if cfg.get("long_only"):
            raw_topics = []
            for kw in cfg["keywords"]:
                raw_topics += fetch_youtube_long(kw, cfg["min_seconds"])
        else:
            raw_topics = fetch_all_sources(cfg["keywords"])
        filtered = dedupe_and_filter(raw_topics, used_titles)
        top_topics = rank_topics(filtered, cfg["label"])
        fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        source_counts = {}
        for item in raw_topics:
            source = item.get("source") or "unknown"
            source_counts[source] = source_counts.get(source, 0) + 1
        for item in top_topics:
            item["fetched_at"] = fetched_at
            item["source"] = item.get("source") or "unknown"

        # Keep current results separate from long-term duplicate history.
        history.setdefault(channel_key, {"suggested": [], "uploaded": []})
        history[channel_key]["latest"] = top_topics
        history[channel_key]["updated_at"] = fetched_at
        history[channel_key]["source_counts"] = source_counts

        if not top_topics:
            send_telegram_message(f"⚠️ {cfg['label']}: aaj koi naya trending topic nahi mila. Sources: {source_counts}")
            continue
        # Competitor watch — sirf wahi video bhejo jo pehle nahi bheje
        comp_seen = history[channel_key].get("competitor_seen", [])
        for comp_url in cfg.get("competitors", []):
            latest = [v for v in fetch_competitor_latest(comp_url) if v["url"] not in comp_seen]
            if latest:
                comp_seen += [v["url"] for v in latest]
                comp_text = "\n".join(f"- {v['title']}" for v in latest)
                send_telegram_message(f"👀 Competitor update ({cfg['label']}):\n{comp_text}")
        history[channel_key]["competitor_seen"] = comp_seen[-SEEN_LIMIT:]

        # Send main list with inline buttons
        msg = format_channel_message(channel_key, cfg["label"], top_topics)
        keyboard = build_topic_keyboard(channel_key, top_topics)
        send_telegram_message(msg, keyboard)

        # Save to history so it's not repeated tomorrow
        history[channel_key]["suggested"].extend(top_topics)
        # last 200 tak hi rakho, warna file badi ho jayegi
        history[channel_key]["suggested"] = history[channel_key]["suggested"][-200:]

        time.sleep(2)  # Telegram rate-limit se bachne ke liye

    # Feedback loop — purani videos ke views refresh
    history = update_performance_log(history)
    best = best_performing_category(history)
    if best:
        send_telegram_message(f"📊 Feedback: abhi tak sabse zyada views <b>{CHANNELS[best]['label']}</b> ki videos par aa rahe hain.")

    save_history(history)


if __name__ == "__main__":
    main()
