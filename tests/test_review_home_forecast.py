"""Synthetic home, fallback, alert and delivery boundaries."""
import datetime as dt
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/memories"))
import daily_review
import review_weather as weather

NOW = dt.datetime(2026, 11, 3, 12, tzinfo=dt.timezone.utc)
MS = int(NOW.timestamp()*1000)
START = NOW.isoformat()
END = (NOW+dt.timedelta(hours=1)).isoformat()


def report():
    hour = dict(start=START, end=END, temperature=32, temperatureUnit="F",
                summary="Sunny", isDaytime=True, precipitationProbabilityPercent=None)
    source = dict(sourceUpdatedAt=START)
    row = dict(start=START, end=END, temperatureC=dict(min=0, mean=5, max=10, sources=2),
               precipitationMM=dict(mean=5))
    return dict(placeID="home", timeZone="UTC", guidanceOutdated=False, lastCheckedAt=START,
                hourlySource=source, dailySource=source, days=[dict(periods=[hour])], hours=[hour],
                unified=dict(locationMode="home", coverage="reduced", validUntil=END, hours=[row]))


class ReviewWeatherTest(unittest.TestCase):
    def test_mean_range_and_no_invented_probability_or_private_data(self):
        raw = report()
        raw["unified"]["discussion"] = "private"
        result = weather.home_forecast(raw, MS, "UTC")
        self.assertNotIn("private", json.dumps(result))
        h = result["hourly"][0]
        self.assertEqual((h["minimum"], h["temperature"], h["maximum"], h["rain"]), (32, 41, 50, None))
        self.assertTrue(result["reduced"])
        self.assertEqual(result["daily"][0]["temperature"], 32)

    def test_short_detail_feed_does_not_truncate_the_blend(self):
        raw = report()
        later = (NOW + dt.timedelta(hours=10)).isoformat()
        after = (NOW + dt.timedelta(hours=11)).isoformat()
        end = (NOW + dt.timedelta(hours=12)).isoformat()
        raw["days"][0]["periods"].append(dict(raw["hours"][0], start=later, end=end, isDaytime=False))
        rows = raw["unified"]["hours"]
        rows.extend([dict(start=after, end=end, nwsTemperatureC=0, summary="Cloudy"),
                     dict(rows[0], start=later, end=after, summary="Clear", nwsProbabilityPercent=0)])
        hours = weather.home_forecast(raw, MS, "UTC")["hourly"]
        self.assertEqual(len(hours), 3)
        self.assertEqual((hours[1]["temperature"], hours[1]["sources"], hours[1]["condition"]), (41, 2, "Clear"))
        self.assertFalse(hours[1]["day"])
        self.assertEqual(hours[1]["rain"], 0)
        self.assertEqual(hours[2]["temperature"], 32)
        self.assertIsNone(hours[2]["rain"])
        self.assertNotIn("sources", hours[2])

    def test_freshness_location_and_bounds(self):
        for key, value in [("locationMode", "current"), ("validUntil", START)]:
            raw = report()
            raw["unified"][key] = value
            with self.assertRaises(ValueError):
                weather.home_forecast(raw, MS, "UTC")
        raw = report()
        raw["unified"]["hours"][0]["temperatureC"]["mean"] = float("nan")
        with self.assertRaises(ValueError):
            weather.home_forecast(raw, MS, "UTC")
        raw["unified"]["hours"][0]["start"] = END
        self.assertEqual(weather.home_forecast(raw, MS, "UTC")["hourly"][0]["temperature"], 32)

    def test_impact_dates_survive_short_forecasts_but_expire_and_clear(self):
        raw = report()
        config = dict(home_forecast=dict(home="fixture"))
        mark = dict(scope="UPSTATE", detail="Rain", until=MS+60000)
        raw["days"] = [dict(date=date, wyffImpact=mark) for date in ("2026-11-03", "2026-11-04")]
        raw["guidanceOutdated"] = True
        def refresh(old):
            return weather.update(config, old, NOW, "UTC", lambda *_: dict(source="NWS"), None)
        with patch.object(weather, "read_home", return_value=raw):
            result = refresh({})
            self.assertEqual([d["date"] for d in result["wyffDays"]], ["2026-11-03", "2026-11-04"])
            self.assertFalse(result["wyffSaved"])
            self.assertEqual(weather.impact_days(raw, MS+60000, "UTC"), [])
            self.assertEqual(weather.impact_days(raw, MS, "America/New_York"), [])
            raw["days"] = [dict(date="2026-11-03", summary="Impact Day")]
            self.assertEqual(refresh(result)["wyffDays"], [])
        with patch.object(weather, "read_home", side_effect=RuntimeError("offline")):
            cached = refresh(result)
            self.assertTrue(cached["wyffSaved"])
            self.assertEqual(cached["wyffDays"], result["wyffDays"])

    def test_alert_priority_cancellations_and_early_end(self):
        def event(name, **kw):
            p = dict(event=name, effective=START, expires=END, status="Actual", messageType="Alert")
            p.update(kw)
            return dict(properties=p)
        items = [event("Flood Watch"), event("Flood Warning"), event("Tornado Warning", messageType="Update"),
                 event("Heat Advisory"), event("Cancelled", messageType="Cancel"),
                 event("Drill", status="Test"), event("Expired", ends=START)]
        rows = weather.alerts(dict(type="FeatureCollection", features=items), MS)
        self.assertEqual([r["event"] for r in rows],
                         ["Tornado Warning", "Flood Warning", "Flood Watch", "Heat Advisory"])

    def test_denied_read_and_failed_alerts_retain_original_clock(self):
        config = dict(home_forecast={}, alerts=True, latitude=0, longitude=0)
        old = dict(alertsCheckedAt=123, alerts=[dict(event="Warning")])
        with patch.object(weather, "read_home", side_effect=RuntimeError("denied")):
            result = weather.update(config, old, NOW, "UTC", lambda *_: dict(source="NWS"), lambda _: {})
        self.assertEqual(result["source"], "NWS")
        self.assertTrue(result["alertsError"])
        self.assertEqual(result["alertsCheckedAt"], 123)
        self.assertEqual(result["alerts"], old["alerts"])

    def test_weather_only_preserves_calendar(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/"review/review.json"
            calendar = dict(checkedAt=123, sources=[])
            daily_review.private_json(path, dict(calendar=calendar, timezone="UTC"))
            owner = dict(owner_host=socket.gethostname(), state_dir=root,
                         daily_review=dict(timezone="UTC", weather=dict(home_forecast={})))
            with patch.object(weather, "read_home", return_value=report()), patch.object(daily_review, "calendars") as read:
                daily_review.refresh(owner, prepare_only=True, weather_only=True, now=NOW)
                read.assert_not_called()
            result = json.loads(path.read_text())
            self.assertEqual(result["calendar"], calendar)
            self.assertEqual(result["weather"]["source"], "Axon")
