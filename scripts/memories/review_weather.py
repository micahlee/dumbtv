"""Home forecast and point alerts. Export display fields only."""
import datetime as dt
import json
import math
import subprocess
import time
import uuid

from axon_dedup import invoke
from argparse import Namespace

ERRORS = (RuntimeError, ValueError, KeyError, TypeError, AttributeError, OSError,
          OverflowError, subprocess.TimeoutExpired)


def read_home(settings):
    cli = Namespace(axon=settings["axon"], home=settings["home"])
    status = invoke(cli, "get", "Service/tv-daily-review")["status"]
    if not status.get("ready"):
        raise RuntimeError("review_worker_unavailable")
    worker = status["process"]
    call = {"contract": "axon.service-call/v1", "service": "weather", "capability": "query-forecast",
            "arguments": {"placeID": "home"}, "timeoutMs": 10000,
            "idempotencyKey": "tv-home:" + str(uuid.uuid4())}
    receipt = invoke(cli, "services", "call", "--worker", worker, value=call)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        result = invoke(cli, "services", "result", receipt["callId"], "--worker", worker)
        if result["status"] == "succeeded":
            return json.loads(result["result"]["projectionJSON"])
        if result["status"] in ("failed", "cancelled"):
            break
        time.sleep(.25)
    raise RuntimeError("home_forecast_unavailable")


def number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def home_forecast(report, now, zone):
    from daily_review import epoch, text
    blend = report["unified"]
    until = epoch(blend["validUntil"])
    checked = epoch(report["lastCheckedAt"])
    if (report["placeID"] != "home" or blend["locationMode"] != "home" or report["timeZone"] != zone
            or report["guidanceOutdated"] is not False or not 0 < checked <= now + 60000
            or until <= now or not 1 <= len(blend["hours"]) <= 48):
        raise ValueError("home_forecast_invalid")

    def period(p):
        start, end = epoch(p["start"]), epoch(p["end"])
        if end <= start or p["temperatureUnit"] != "F" or not number(p["temperature"], -150, 150):
            raise ValueError("period_invalid")
        rain = p.get("precipitationProbabilityPercent")
        return dict(start=start, end=end, temperature=p["temperature"], day=p["isDaytime"],
                    condition=text(p["summary"], 100), rain=rain if number(rain, 0, 100) else None,
                    wind=(text(p.get("windSpeed"), 40) + " " + text(p.get("windDirection"), 10)).strip())

    days = [period(p) for day in report["days"][:8] for p in day["periods"][:4]]
    hours = [period(p) for p in report["hours"][:168]]
    by_time = {(h["start"], h["end"]): h for h in hours}
    # Detailed wind periods can end after three hours. The unified feed
    # carries its own NWS summary and probability across the longer horizon.
    for row in blend["hours"]:
        start, end = epoch(row["start"]), epoch(row["end"])
        h = by_time.get((start, end))
        t = row.get("temperatureC")
        if end-start != 3600000:
            continue
        if h is None:
            nws = row.get("nwsTemperatureC")
            if not t and not number(nws, -100, 65):
                continue
            day = next((p for p in days if p["start"] <= start < p["end"]), None)
            if day is None:
                continue
            rain = row.get("nwsProbabilityPercent")
            h = dict(start=start, end=end, day=day["day"], wind="",
                     condition=text(row.get("summary"), 100),
                     rain=rain if number(rain, 0, 100) else None)
            if not t:
                h["temperature"] = round(nws*1.8+32)
            by_time[start, end] = h
        if not t:
            continue
        count = t["sources"]
        if (type(count) is not int or not 1 <= count <= 3
                or not all(number(t[k], -100, 65) for k in ("min", "mean", "max"))
                or not t["min"] <= t["mean"] <= t["max"]):
            raise ValueError("range_invalid")
        h.update(temperature=round(t["mean"]*1.8+32), sources=count,
                 minimum=round(t["min"]*1.8+32), maximum=round(t["max"]*1.8+32))
    hours = [by_time[key] for key in sorted(by_time)]
    if not any(h["start"] <= now < h["end"] for h in hours):
        raise ValueError("home_forecast_gap")
    return dict(label="Home", source="Axon", daily=days, hourly=hours, validUntil=until,
                reduced=blend["coverage"] == "reduced", fetchedAt=checked, error="",
                hourlyIssuedAt=epoch(report["hourlySource"]["sourceUpdatedAt"]),
                dailyIssuedAt=epoch(report["dailySource"]["sourceUpdatedAt"]))


def alerts(feed, now):
    from daily_review import epoch, text
    if feed["type"] != "FeatureCollection" or not isinstance(feed["features"], list) or feed.get("pagination"):
        raise ValueError("incomplete_alerts")
    rows = []
    for feature in feed["features"]:
        p = feature["properties"]
        if p["status"] != "Actual" or p["messageType"] not in ("Alert", "Update"):
            continue
        expires = epoch(p["expires"])
        if p.get("ends"):
            expires = min(expires, epoch(p["ends"]))
        event = text(p["event"], 80)
        if not event or expires <= now:
            continue
        rank = (0 if event == "Tornado Warning" else 1 if event.endswith(" Warning")
                else 2 if event.endswith(" Watch") else 3)
        rows.append(dict(event=event, expires=expires, effective=epoch(p["effective"]), rank=rank))
    return sorted(rows, key=lambda a: (a["rank"], a["expires"]))[:12]


def impact_days(report, now, zone):
    """Use only Axon Weather's dated station designation, never summary text."""
    from daily_review import text
    if (report.get("placeID") != "home" or report.get("timeZone") != zone
            or report["unified"].get("locationMode") != "home"):
        return []
    result = []
    for day in report["days"][:8]:
        mark = day.get("wyffImpact")
        if not isinstance(mark, dict) or type(mark.get("until")) is not int or mark["until"] <= now:
            continue
        try:
            date = dt.date.fromisoformat(day["date"]).isoformat()
        except (ValueError, TypeError, KeyError):
            continue
        result.append(dict(date=date, until=mark["until"], scope=text(mark.get("scope"), 40),
                           detail=text(mark.get("detail"), 90)))
    return result


def update(config, old, now, zone, fallback, fetch):
    from daily_review import text
    ms = int(now.timestamp()*1000)
    try:
        report = read_home(config["home_forecast"])
        impacts = impact_days(report, ms, zone)
    except ERRORS:
        report, impacts = None, None
    try:
        if report is None:
            raise ValueError("home_unavailable")
        result = home_forecast(report, ms, zone)
    except ERRORS:
        try:
            result = fallback(config, now)
        except ERRORS:
            result = dict(old, error="Weather refresh unavailable; showing saved forecast")
    # A successful replacement edition can withdraw a designation. Never
    # extend its original expiry if an independent read fails.
    if config.get("home_forecast"):
        result["wyffDays"] = impacts if impacts is not None else [
            d for d in old.get("wyffDays", []) if d.get("until", 0) > ms]
        result["wyffSaved"] = impacts is None
    else:
        result.pop("wyffDays", None)
        result.pop("wyffSaved", None)
    if config.get("alerts"):
        try:
            lat, lon = config["latitude"], config["longitude"]
            if not number(lat, -90, 90) or not number(lon, -180, 180):
                raise ValueError("invalid_point")
            feed = fetch("https://api.weather.gov/alerts/active?point=%.4f,%.4f" % (lat, lon))
            result.update(alerts=alerts(feed, ms), alertsCheckedAt=ms, alertsError=False)
        except ERRORS:
            result.update(alerts=old.get("alerts", []), alertsCheckedAt=old.get("alertsCheckedAt", 0),
                          alertsError=True)
        result["alertArea"] = text(config.get("label"), 40) or "Local"
    return result
