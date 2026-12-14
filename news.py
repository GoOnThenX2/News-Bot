import os
import json
import time
import traceback
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests

# Configuration
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID")
FF_CALENDAR_URL = os.environ.get(
    "FF_CALENDAR_URL",
    "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
).strip()
FALLBACK_CALENDAR_URL = os.environ.get("FALLBACK_CALENDAR_URL", "").strip()
WAT_TZ = ZoneInfo("Africa/Lagos")

SUBSCRIBERS_FILE = "subscribers.json"
STATE_FILE = "state.json"
CACHED_EVENTS_FILE = "cached_events.json"

RATE_LIMIT_BACKOFF_SECONDS = 900  # 15 mins on HTTP 429
ERROR_BACKOFF_SECONDS = 300       # 5 mins on other errors


def load_json_file(filepath, default_value):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Error reading {filepath}: {e}")
            return default_value
    return default_value


def save_json_file(filepath, data):
    try:
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
    except Exception as e:
        print(f"Error saving {filepath}: {e}")


def get_subscribers(state):
    file_subs = load_json_file(SUBSCRIBERS_FILE, [])
    state_subs = state.get("subscribers", [])
    targets = set(file_subs) | set(state_subs)
    if ADMIN_CHAT_ID:
        try:
            targets.add(int(ADMIN_CHAT_ID))
        except ValueError:
            targets.add(ADMIN_CHAT_ID)
    return targets


def send_telegram_message(chat_id, text):
    if not TELEGRAM_BOT_TOKEN:
        print("Error: TELEGRAM_BOT_TOKEN is not set.")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "Markdown",
    }
    try:
        response = requests.post(url, json=payload, timeout=10)
        return response.status_code == 200
    except Exception as e:
        print(f"Error sending message to {chat_id}: {e}")
        return False


def broadcast_to_all(text, state):
    for chat_id in get_subscribers(state):
        send_telegram_message(chat_id, text)


def fetch_calendar_json(url):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "application/json,text/plain,*/*",
    }
    try:
        response = requests.get(url, headers=headers, timeout=12)
    except Exception as e:
        print(f"Network error fetching {url}: {e}")
        return None, False

    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After")
        backoff = RATE_LIMIT_BACKOFF_SECONDS
        if retry_after and retry_after.isdigit():
            backoff = max(int(retry_after), 60)
        print(f"Rate limited (429) on {url}. Backing off for {backoff}s.")
        return None, True

    if response.status_code != 200:
        print(f"Failed to fetch calendar feed ({url}), status code: {response.status_code}")
        return None, False

    try:
        data = response.json()
    except Exception as e:
        print(f"Invalid JSON from {url}: {e}")
        return None, False

    if not isinstance(data, list):
        print(f"Unexpected JSON format from {url} (expected list).")
        return None, False

    return data, False


def get_calendar_events(state, now_ts):
    cached_events = load_json_file(CACHED_EVENTS_FILE, [])
    if not isinstance(cached_events, list):
        cached_events = []

    next_allowed = float(state.get("next_allowed_fetch_at", 0.0))
    if now_ts < next_allowed and cached_events:
        print("Using cached calendar events during backoff/cooldown window.")
        return cached_events

    events, rate_limited = fetch_calendar_json(FF_CALENDAR_URL)
    if not events and FALLBACK_CALENDAR_URL:
        events, _ = fetch_calendar_json(FALLBACK_CALENDAR_URL)

    if events:
        save_json_file(CACHED_EVENTS_FILE, events)
        state["last_fetched_at"] = now_ts
        state["next_allowed_fetch_at"] = now_ts + 1800  # Refresh every 30 mins
        print(f"Fetched {len(events)} calendar events.")
        return events

    state["next_allowed_fetch_at"] = now_ts + (
        RATE_LIMIT_BACKOFF_SECONDS if rate_limited else ERROR_BACKOFF_SECONDS
    )
    if cached_events:
        print(f"Using {len(cached_events)} saved fallback events.")
        return cached_events

    return []


def check_spread_reminder(state):
    now_wat = datetime.now(WAT_TZ)
    today_str = now_wat.strftime("%Y-%m-%d")

    # Monday to Friday (weekday < 5) at 10:45 PM WAT (22:45 - 22:55 window)
    if now_wat.weekday() < 5 and now_wat.hour == 22 and 45 <= now_wat.minute <= 55:
        spread_dates = state.get("spread_dates", [])
        if today_str not in spread_dates:
            print(f"Triggering daily spread reminder for {today_str}")
            msg = (
                "⏰ *DAILY SPREAD REMINDER* ⏰\n\n"
                "For Spread: Comot Your SL oo!!"
            )
            broadcast_to_all(msg, state)
            spread_dates.append(today_str)
            cutoff = (now_wat - timedelta(days=30)).strftime("%Y-%m-%d")
            state["spread_dates"] = [d for d in spread_dates if d >= cutoff]


def check_sunday_weekly_digest(events, state):
    now_wat = datetime.now(WAT_TZ)
    today_str = now_wat.strftime("%Y-%m-%d")

    if now_wat.weekday() == 6 and now_wat.hour == 13 and 0 <= now_wat.minute <= 30:
        sunday_digests = state.get("sunday_digests", [])
        if today_str not in sunday_digests:
            print(f"Triggering Sunday weekly digest for {today_str}")
            high_impact_events = []

            for event in events:
                if event.get("impact") == "High":
                    event_iso = event.get("date")
                    title = event.get("title") or event.get("name") or event.get("event") or "High Impact News"
                    country = event.get("country") or "N/A"
                    if not event_iso:
                        continue

                    try:
                        dt = datetime.fromisoformat(event_iso)
                        event_wat = dt.astimezone(WAT_TZ)
                        day_str = event_wat.strftime("%a, %b %d")
                        time_str = event_wat.strftime("%I:%M %p")
                        high_impact_events.append(f"• *{day_str} @ {time_str} WAT* | `{country}` - {title}")
                    except Exception as ex:
                        print(f"Error parsing event date {event_iso}: {ex}")
                        continue

            if high_impact_events:
                digest_msg = (
                    "📅 *WEEKLY RED FOLDER SCHEDULE* 📅\n\n"
                    "Here are the high-impact economic events scheduled for this week:\n\n"
                    + "\n".join(high_impact_events)
                )
            else:
                digest_msg = "📅 *WEEKLY RED FOLDER SCHEDULE* 📅\n\nNo high-impact Red Folder events scheduled for this week."

            broadcast_to_all(digest_msg, state)
            sunday_digests.append(today_str)
            state["sunday_digests"] = sunday_digests[-10:]


def main():
    state = load_json_file(
        STATE_FILE,
        {
            "sent_events": [],
            "spread_dates": [],
            "sunday_digests": [],
            "subscribers": [],
            "next_allowed_fetch_at": 0.0,
        },
    )

    check_spread_reminder(state)

    now_wat = datetime.now(WAT_TZ)
    now_ts = time.time()

    events = get_calendar_events(state, now_ts)
    if events:
        check_sunday_weekly_digest(events, state)

        alert_thresholds = [60, 30, 15, 5]
        sent_events = set(state.get("sent_events", []))

        for event in events:
            if event.get("impact") == "High":
                event_iso = event.get("date")
                title = event.get("title") or event.get("name") or event.get("event") or "High Impact News"
                country = event.get("country") or "USD"
                if not event_iso:
                    continue

                try:
                    dt = datetime.fromisoformat(event_iso)
                    event_wat = dt.astimezone(WAT_TZ)
                except Exception as ex:
                    print(f"Error parsing high-impact event date '{event_iso}': {ex}")
                    continue

                minutes_left = (event_wat - now_wat).total_seconds() / 60.0

                for target_min in alert_thresholds:
                    unique_key = f"{country}-{title}-{event_wat.strftime('%Y%m%d%H%M')}-{target_min}m"
                    if (target_min - 2.0) <= minutes_left <= (target_min + 1.0):
                        if unique_key not in sent_events:
                            time_str = event_wat.strftime("%I:%M %p")
                            msg = (
                                f"🚨 *RED FOLDER ALERT ({target_min} MINS)* 🚨\n\n"
                                f"• *Currency:* `{country}`\n"
                                f"• *Event:* {title}\n"
                                f"• *Release Time:* {time_str} WAT\n"
                                f"• *Forecast:* `{event.get('forecast') or 'N/A'}` | *Previous:* `{event.get('previous') or 'N/A'}`"
                            )
                            print(f"Sending alert for {country} - {title} ({target_min} mins left)")
                            broadcast_to_all(msg, state)
                            sent_events.add(unique_key)

        state["sent_events"] = list(sent_events)[-500:]

    save_json_file(STATE_FILE, state)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"Fatal error in main: {e}")
        traceback.print_exc()
        raise
