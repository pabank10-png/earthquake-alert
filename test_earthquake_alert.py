import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import Mock, patch

import earthquake_alert


class TmdPublicationWindowTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)

    def is_recent(self, event):
        self.assertTrue(
            hasattr(earthquake_alert, "is_recent_tmd_publication"),
            "TMD pubDate window filter is not implemented",
        )
        return earthquake_alert.is_recent_tmd_publication(event, self.now)

    def test_accepts_pubdate_within_15_minutes(self):
        event = {"available_at": self.now - timedelta(minutes=15)}
        self.assertTrue(self.is_recent(event))

    def test_rejects_pubdate_older_than_15_minutes(self):
        event = {"available_at": self.now - timedelta(minutes=15, seconds=1)}
        self.assertFalse(self.is_recent(event))

    def test_rejects_missing_or_invalid_pubdate(self):
        self.assertFalse(self.is_recent({"available_at": None}))

    def test_rejects_future_pubdate(self):
        event = {"available_at": self.now + timedelta(seconds=1)}
        self.assertFalse(self.is_recent(event))

    @patch("earthquake_alert.requests.get")
    def test_missing_pubdate_is_not_replaced_with_event_time(self, mock_get):
        response = Mock()
        response.content = b"""<?xml version="1.0"?>
        <rss xmlns:geo="http://www.w3.org/2003/01/geo/"
             xmlns:tmd="http://www.earthquake.tmd.go.th">
          <channel><item>
            <title>Test Region</title>
            <link>https://earthquake.tmd.go.th/inside-info.html?earthquake=123</link>
            <tmd:time>2026-07-22 11:55:00 UTC</tmd:time>
            <tmd:magnitude>5.2</tmd:magnitude>
            <tmd:depth>10</tmd:depth>
            <geo:lat>13.0</geo:lat><geo:long>100.0</geo:long>
          </item></channel>
        </rss>"""
        mock_get.return_value = response

        events = earthquake_alert.fetch_tmd_earthquakes()

        self.assertIsNone(events[0]["available_at"])


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("builtins.print"))

    @patch("time.sleep")
    @patch("earthquake_alert.requests.get")
    def test_transient_outage_recovers(self, get, sleep):
        get.side_effect = [earthquake_alert.requests.Timeout(), Mock(status_code=204)]
        self.assertEqual(earthquake_alert.read_source("EMSC", earthquake_alert.fetch_earthquakes), [])
        self.assertEqual(get.call_count, 2)

    def test_source_outage(self):
        for bad in ("fetch_earthquakes", "fetch_tmd_earthquakes"):
            with patch.object(earthquake_alert, "fetch_earthquakes", return_value=[]), \
                 patch.object(earthquake_alert, "fetch_tmd_earthquakes", return_value=[]), \
                 patch("time.sleep"):
                failed = getattr(earthquake_alert, bad)
                failed.side_effect = earthquake_alert.requests.Timeout()
                self.assertEqual(earthquake_alert.collect(), ([], []))
                self.assertEqual(failed.call_count, 3)

    @patch("time.sleep")
    @patch("earthquake_alert.requests.get", side_effect=earthquake_alert.requests.Timeout())
    def test_total_outage(self, get, sleep):
        with self.assertRaises(RuntimeError):
            earthquake_alert.collect()

    @patch("earthquake_alert.requests.get")
    def test_invalid_response(self, get):
        get.return_value.text = "<html>maintenance</html>"
        get.return_value.json.side_effect = ValueError()
        with self.assertRaises(ValueError):
            earthquake_alert.fetch_earthquakes()

    def test_separate_aftershocks(self):
        a = dict(source="EMSC", source_id="1", event_dt_utc=datetime.now(timezone.utc),
                 lat=12, lon=100, mag=5.5)
        self.assertFalse(earthquake_alert.same_event(a, dict(a, source_id="2")))
        self.assertTrue(earthquake_alert.same_event(a, dict(a, source="TMD", source_id="3")))

    @patch("earthquake_alert.EMAIL_RECEIVERS", ["test@example.org"])
    @patch("earthquake_alert.LINE_GROUP_IDS", ["a", "b"])
    @patch("earthquake_alert.send_email", return_value=True)
    @patch("earthquake_alert.send_line", side_effect=[earthquake_alert.requests.Timeout(), True, True])
    def test_only_retry_failed_group(self, line, mail):
        event = dict(source="TMD", source_id="1", id="1", event_dt_utc=datetime.now(timezone.utc),
                     lat=12, lon=100, mag=5.5)
        history = []
        self.assertFalse(earthquake_alert.deliver([event], history))
        self.assertTrue(earthquake_alert.deliver([event], history))
        self.assertTrue(earthquake_alert.deliver([event], history))
        self.assertEqual(line.call_count, 3)
        mail.assert_called_once()


if __name__ == "__main__":
    unittest.main()
