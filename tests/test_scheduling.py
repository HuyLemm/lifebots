"""Scheduling behaviour: news queue released ~7 per 2 h, weather only inside its report hours."""

import time
from datetime import datetime

import httpx

from shared.core import State


class TG:
    dry, chat_id, name = False, "1", "news"

    def __init__(self, fail_after: int | None = None):
        self.sent: list[str] = []
        self.fail_after = fail_after

    def send(self, text, buttons=None, photo=None):
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise httpx.HTTPError("telegram down")
        self.sent.append(text)

    def safe_send(self, text):
        pass


class Args:
    now = False


def _word(n: int) -> str:
    return "".join(chr(97 + (n // 26**k) % 26) for k in range(4))


def _stories(n, prefix="Story", src="F"):
    """Stories whose titles share no words, so the duplicate detector keeps every one."""
    return [
        {
            "title": " ".join(_word(1000 + i * 6 + j) for j in range(6)),
            "link": f"https://x/{prefix}/{i}",
            "text": "",
            "published": None,
            "image": None,
            "src": src,
        }
        for i in range(n)
    ]


def _news_setup(monkeypatch, tmp_path):
    from news import bot as news

    feed = {"items": []}
    monkeypatch.setattr(
        news, "fetch_feed", lambda f, ok: (ok.add(f["name"]), list(feed["items"]))[1]
    )
    cfg = {
        "feeds": [{"name": "F", "url": "u", "topic": "tech", "priority": 1}],
        "release_per_2h": 7,
        "max_per_run": 30,
    }
    st = State(tmp_path)
    news.check_feeds(TG(), st, Args(), cfg)  # first run: seeding
    return news, feed, cfg, st


def test_release_quota_scales_with_elapsed_time():
    from news.bot import release_quota

    assert release_quota(None, 1000.0, 7, 30, False) == 7  # first release
    assert release_quota(1000.0 - 7200, 1000.0, 7, 30, False) == 7  # 2-hourly trigger
    assert release_quota(1000.0 - 900, 1000.0, 7, 30, False) == 1  # 15-minute trigger
    assert release_quota(1000.0 - 20 * 3600, 1000.0, 7, 30, False) == 14  # long gap: capped at 4 h
    assert release_quota(1000.0 - 60, 1000.0, 7, 30, True) == 7  # /now: a full portion
    assert release_quota(None, 1000.0, 7, 5, False) == 5  # never above max_per_run


def test_news_burst_goes_to_a_queue_and_is_released_gradually(tmp_path, monkeypatch):
    news, feed, cfg, st = _news_setup(monkeypatch, tmp_path)
    feed["items"] = _stories(20)
    tg = TG()
    news.check_feeds(tg, st, Args(), cfg)
    assert len(tg.sent) == 7  # only one portion now
    assert len(st.data["queue"]) == 13  # the rest waits

    feed["items"] = []  # the feed window moved on: the waiting stories are no longer listed
    st.data["last_release"] -= 7200  # two hours later
    tg2 = TG()
    news.check_feeds(tg2, st, Args(), cfg)
    assert len(tg2.sent) == 7 and len(st.data["queue"]) == 6
    st.data["last_release"] -= 7200
    tg3 = TG()
    news.check_feeds(tg3, st, Args(), cfg)
    assert len(tg3.sent) == 6 and st.data["queue"] == []
    everything = tg.sent + tg2.sent + tg3.sent
    assert len(everything) == 20 and len(set(everything)) == 20  # none lost, none twice


def test_failed_send_keeps_the_story_in_the_queue(tmp_path, monkeypatch):
    news, feed, cfg, st = _news_setup(monkeypatch, tmp_path)
    feed["items"] = _stories(4)
    tg = TG(fail_after=1)
    try:
        news.check_feeds(tg, st, Args(), cfg)
    except httpx.HTTPError:
        pass
    assert len(tg.sent) == 1 and len(st.data["queue"]) == 3  # nothing lost
    tg2 = TG()
    news.check_feeds(tg2, st, Args(), cfg)
    assert len(tg2.sent) == 3 and st.data["queue"] == []


def test_priority_words_jump_the_queue(tmp_path, monkeypatch):
    news, feed, cfg, st = _news_setup(monkeypatch, tmp_path)
    st.data["prio_words"] = ["bitcoin"]
    items = _stories(9)
    items.append(
        {
            "title": "Bitcoin vọt lên đỉnh mới trong phiên hôm nay",
            "link": "https://x/btc",
            "text": "",
            "published": None,
            "image": None,
            "src": "F",
        }
    )
    feed["items"] = items
    tg = TG()
    news.check_feeds(tg, st, Args(), cfg)
    assert "Bitcoin" in tg.sent[0] and "🔥" in tg.sent[0]  # first, although it came last


def test_old_queue_entries_expire(tmp_path, monkeypatch):
    news, feed, cfg, st = _news_setup(monkeypatch, tmp_path)
    old = news.to_row((1, "tech", "F", _stories(1)[0]), time.time() - 40 * 3600)
    st.data["queue"] = [old]
    tg = TG()
    news.check_feeds(tg, st, Args(), cfg)
    assert tg.sent == [] and st.data["queue"] == []  # 40 h old: stale, dropped


# ---------- weather: only inside the report hours ----------


def test_due_slot_is_strict_with_late_minutes():
    from weather.bot import due_slot

    hours = [0, 8, 12, 16, 20]
    assert due_slot(datetime(2026, 11, 30, 8, 1), hours, None, 59) == "2026-11-30-8"
    assert due_slot(datetime(2026, 11, 30, 8, 58), hours, None, 59) == "2026-11-30-8"
    assert due_slot(datetime(2026, 11, 30, 10, 1), hours, None, 59) is None  # trigger at 10h
    assert due_slot(datetime(2026, 11, 30, 2, 1), hours, None, 59) is None  # 2h: nothing
    assert due_slot(datetime(2026, 11, 30, 16, 5), hours, "2026-11-30-16", 59) is None  # done
    # old behaviour (no limit) still catches up late
    assert due_slot(datetime(2026, 11, 30, 10, 1), hours, None) == "2026-11-30-8"


def _day():
    return {"code": 95, "tmax": 33, "tmin": 25, "feels_max": 40, "yesterday_max": 33,
            "rain_day_prob": 90, "rain_day_mm": 40, "uv": 9, "wind": 10, "hours_prob": [90] * 24,
            "hours_mm": [3] * 24, "hours_time": ["2026-11-30T10:00"] * 24, "aqi": 160, "pm25": 80,
            "now": 36, "feels": 40, "now_code": 95, "now_mm": 2}  # fmt: skip


def test_weather_is_silent_outside_its_hours_but_reports_inside():
    from weather import bot

    cfg = {
        "report_hours": [0, 8, 12, 16, 20],
        "slot_late_minutes": 59,
        "alerts_outside_slots": False,
    }
    sent: list[str] = []

    class W(TG):
        def send(self, text, buttons=None, photo=None):
            sent.append(text)

    store: dict = {}
    place = {"name": "HCM"}

    def run(hour, minute, conf=cfg, st=store):
        now = datetime(2026, 11, 30, hour, minute)
        bot.check_place(W(), st, Args(), conf, place, _day(), now, 3, False)

    run(10, 1)  # a trigger between slots, with a storm and heat going on: nothing at all
    assert sent == []
    run(12, 1)  # the 12h report, carrying the alerts
    assert len(sent) == 1 and "Thời tiết" in sent[0] and "°C" in sent[0]
    run(12, 30)  # same slot again: nothing
    assert len(sent) == 1
    sent.clear()  # compatibility: with the old defaults alerts may still come at any time
    run(10, 1, conf={"report_hours": []}, st={})
    assert len(sent) == 1 and "Cảnh báo" in sent[0]


def test_stale_threshold_follows_the_env(monkeypatch):
    import importlib

    from shared import health

    monkeypatch.setenv("LIFEBOTS_CI", "1")
    monkeypatch.setenv("LIFEBOTS_STALE_SECONDS", "14400")
    importlib.reload(health)
    assert health.STALE_SECONDS == 14400 and health._limit("price") >= 14400
    monkeypatch.delenv("LIFEBOTS_CI")
    monkeypatch.delenv("LIFEBOTS_STALE_SECONDS")
    importlib.reload(health)
