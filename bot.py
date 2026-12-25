#!/usr/bin/env python3
"""Gửi bài mới từ RSS của tuyencongchuc.vn lên kênh Telegram.

Mỗi lần chạy: đọc RSS -> lọc bài chưa gửi -> gửi -> ghi nhớ vào state.json.
Lịch 30 phút/lần do GitHub Actions, Task Scheduler hoặc cron đảm nhiệm.

  python bot.py          chạy thật
  python bot.py --xem    chỉ in ra bài sẽ gửi, không gửi, không ghi nhớ
  python bot.py --test   gửi một tin thử để kiểm tra token và kênh

Chỉ dùng thư viện chuẩn, cần Python 3.9 trở lên.
"""
import html
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
VN = timezone(timedelta(hours=7))
STATE_FILE = HERE / "state.json"
MAX_PAGES = 5        # số trang RSS tối đa đọc thêm khi có nhiều bài mới
MAX_REMEMBERED = 2000


class FatalError(Exception):
    """Lỗi cấu hình hoặc kết nối: dừng lần chạy này."""


def load_env():
    """Đọc file .env cạnh bot.py (nếu có); biến môi trường có sẵn được ưu tiên."""
    path = HERE / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def setting(name, default=""):
    return os.environ.get(name, "").strip() or default


# ---------- Đọc RSS ----------

def fetch(url):
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; RSS-to-Telegram/1.0)",
        "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
    })
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None          # hết trang RSS
            error = e
        except OSError as e:
            error = e
        if attempt < 2:
            time.sleep(5 * (attempt + 1))
    raise FatalError(f"Không đọc được RSS: {error}")


def read_page(feed_url, page):
    if page > 1:
        feed_url += ("&" if "?" in feed_url else "?") + f"paged={page}"
    raw = fetch(feed_url)
    if raw is None:
        if page == 1:
            raise FatalError("Địa chỉ RSS không tồn tại (404).")
        return []
    try:
        root = ET.fromstring(raw.strip())
    except ET.ParseError as e:
        raise FatalError(f"Trang không trả về RSS hợp lệ (có thể đang chặn bot): {e}")

    posts = []
    for item in root.iter("item"):
        title = html.unescape((item.findtext("title") or "").strip())
        link = (item.findtext("link") or "").strip()
        if not title or not link:
            continue
        try:
            date = parsedate_to_datetime(item.findtext("pubDate") or "")
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            date = datetime.now(timezone.utc)
        posts.append({
            "id": (item.findtext("guid") or link).strip(),
            "title": title, "link": link, "date": date,
        })
    return posts


def find_new_posts(feed_url, state):
    """Bài chưa gửi, xếp từ cũ đến mới."""
    seen = set(state["seen"])
    since = datetime.fromisoformat(state["since"])
    new = {}
    for page in range(1, MAX_PAGES + 1):
        posts = read_page(feed_url, page)
        # Mốc 'since' chặn bài cũ trồi lại lên RSS khi trang xóa bớt bài.
        fresh = [p for p in posts if p["id"] not in seen and p["date"] >= since]
        new.update((p["id"], p) for p in fresh)
        if not posts or len(fresh) < len(posts):
            break                    # đã gặp bài cũ, không cần đọc thêm
        time.sleep(1)
    return sorted(new.values(), key=lambda p: p["date"])


# ---------- Ghi nhớ bài đã gửi ----------

def load_state():
    if not STATE_FILE.exists():
        return None
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        datetime.fromisoformat(state["since"])
        list(state["seen"])
        return state
    except (ValueError, KeyError, TypeError) as e:
        raise FatalError(f"state.json bị hỏng ({e!r}). Xóa file này để khởi tạo lại.")


def save_state(state):
    state["seen"] = state["seen"][-MAX_REMEMBERED:]
    temp = STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temp, STATE_FILE)


# ---------- Telegram ----------

def send(text):
    """True nếu gửi được; False nếu riêng tin này bị từ chối."""
    token, chat = setting("TELEGRAM_BOT_TOKEN"), setting("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise FatalError("Thiếu TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID.")
    base = setting("TELEGRAM_API", "https://api.telegram.org")
    data = urllib.parse.urlencode(
        {"chat_id": chat, "text": text, "parse_mode": "HTML"}).encode()

    for attempt in range(4):
        try:
            with urllib.request.urlopen(f"{base}/bot{token}/sendMessage", data, timeout=30):
                return True
        except urllib.error.HTTPError as e:
            try:
                answer = json.loads(e.read())
            except ValueError:
                answer = {}
            reason = answer.get("description", f"HTTP {e.code}")
            if e.code == 429:
                time.sleep(answer.get("parameters", {}).get("retry_after", 10) + 1)
                continue
            if e.code in (401, 403, 404) or "chat not found" in reason.lower():
                raise FatalError(
                    f"Telegram từ chối: {reason}. Kiểm tra token, ID kênh và quyền "
                    "quản trị viên của bot trong kênh.")
            if e.code < 500:
                print(f"  Telegram không nhận tin này: {reason}")
                return False
        except OSError as e:
            reason = str(e)
        time.sleep(5 * (attempt + 1))
    raise FatalError(f"Không gửi được tới Telegram: {reason}")


def format_post(post):
    when = post["date"].astimezone(VN).strftime("%H:%M %d/%m/%Y")
    return (f"📢 <b>{html.escape(post['title'])}</b>\n\n"
            f"🕒 {when}\n"
            f"🔗 <a href=\"{html.escape(post['link'])}\">Xem chi tiết</a>\n\n"
            f"Nguồn: www.tuyencongchuc.vn")


# ---------- Chương trình chính ----------

def run(preview):
    feed_url = setting("FEED_URL", "https://tuyencongchuc.vn/feed/")
    keywords = [k.strip().casefold() for k in setting("KEYWORDS").split(",") if k.strip()]
    state = load_state()

    if state is None:
        # Lần đầu: chỉ gửi vài bài gần nhất, coi các bài còn lại là đã biết.
        posts = sorted(read_page(feed_url, 1), key=lambda p: p["date"])
        if not posts:
            raise FatalError("RSS không có bài nào.")
        count = int(setting("FIRST_RUN_POSTS", "3"))
        new = posts[len(posts) - min(count, len(posts)):]
        new_ids = {p["id"] for p in new}
        state = {"since": posts[0]["date"].isoformat(),
                 "seen": [p["id"] for p in posts if p["id"] not in new_ids]}
    else:
        new = find_new_posts(feed_url, state)

    sent = failed = 0
    try:
        for post in new:
            wanted = not keywords or any(k in post["title"].casefold() for k in keywords)
            if preview:
                print(("GỬI   " if wanted else "BỎ QUA"), post["title"], post["link"])
                continue
            if wanted:
                if not send(format_post(post)):
                    failed += 1
                    continue         # chưa ghi nhớ, lần sau thử lại
                sent += 1
                print("Đã gửi:", post["title"])
            state["seen"].append(post["id"])
            save_state(state)        # ghi ngay để không gửi trùng nếu bị ngắt
            if wanted:
                time.sleep(3)        # Telegram giới hạn khoảng 20 tin/phút mỗi kênh
    finally:
        if not preview:
            save_state(state)
    if not preview:
        print(f"Xong: {len(new)} bài mới, đã gửi {sent}, lỗi {failed}.")
    return 1 if failed else 0


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    load_env()
    try:
        if "--test" in sys.argv:
            ok = send("✅ Bot đã kết nối với kênh thành công.")
            print("Đã gửi tin thử." if ok else "Gửi tin thử thất bại.")
            return 0 if ok else 1
        return run(preview="--xem" in sys.argv)
    except FatalError as e:
        print("LỖI:", e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
