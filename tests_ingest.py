from datetime import timedelta
from decimal import Decimal as D
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from engine import CLOSED, OPEN, timestamp
from ingest_depth import book_updates, timed_book_rows
from prepare_frames import extract, segments

TICKER = "KXUFCMOV-EXAMPLE-REDSUB"
FIGHT = "fight"
START = timestamp("2026-11-05T16:00:00Z")


def at(seconds):
    return START + timedelta(seconds=seconds)


def snap(seconds):
    return {"market_ticker": TICKER, "timestamp": None,
            "local_timestamp": at(seconds).replace(tzinfo=None), "event_type": "orderbook_snapshot",
            "yes_prices": [D("0.4")], "yes_sizes": [D("7.5")],
            "no_prices": [D("0.5")], "no_sizes": [D("3.0")]}


def delta(seconds, size, venue=None):
    return {"market_ticker": TICKER, "timestamp": at(venue) if venue is not None else None,
            "local_timestamp": at(seconds), "event_type": "orderbook_delta",
            "delta_side": "no", "delta_price": D("0.5"), "delta_size": D(size)}


class DepthTests(TestCase):
    def test_signed_deltas_and_exchange_receive_clock(self):
        output = list(book_updates([delta(-1, "5"), snap(0), delta(1, "-1", venue=2),
                                    delta(1.5, "-2")], TICKER))
        self.assertEqual([record[0] for record in output], [at(0), at(2), at(2)])
        self.assertEqual(output[0][1], (D(".4"), D(".5"), D("7.5"), D("3.0")))
        self.assertEqual(output[1][1][3], D("2"))
        self.assertIsNone(output[2][1][1])

    def test_halt_requires_fresh_book_and_terminal_close_blocks_future_quotes(self):
        messages = [snap(0), delta(1, "-1"), snap(3), delta(6, "2"),
                    snap(7), delta(8, "-2"), snap(10)]
        lifecycle = [(at(2), False), (at(5), True)]
        books = list(timed_book_rows(messages, lifecycle, TICKER, FIGHT, at(0), at(11), at(-10), at(8)))
        self.assertEqual([(book.time, book.status) for book in books],
                         [(at(0), OPEN), (at(1), OPEN), (at(2), CLOSED), (at(7), OPEN), (at(8), CLOSED)])
        self.assertEqual(books[3].ask_size, D("3"))

    def test_same_time_updates_do_not_expose_intermediate_price(self):
        messages = [snap(0), delta(1, "4"), delta(1, "-7")]
        books = list(timed_book_rows(messages, [], TICKER, FIGHT, at(0), at(10), at(-10), at(15)))
        self.assertEqual([book.time for book in books], [at(0), at(1)])
        self.assertIsNone(books[1].ask)


class FramesTests(TestCase):
    def make_segment(self, folder, venue_end):
        anchors = Path(folder) / "anchors.json"
        anchors.write_text(json.dumps({"segments": [{
            "fight_id": "fight", "video": "fixture.mp4", "video_start_seconds": 0.5,
            "video_end_seconds": 1.5, "venue_start": "2026-11-05T16:00:00Z",
            "venue_end": venue_end, "clock_error_ms": 200,
        }]}))
        return anchors

    def test_rejects_edits_with_large_clock_drift(self):
        with TemporaryDirectory() as folder:
            (Path(folder) / "fixture.mp4").touch()
            anchors = self.make_segment(folder, "2026-11-05T16:00:02Z")
            with self.assertRaisesRegex(ValueError, "clocks disagree"):
                segments(anchors)

    @skipUnless(shutil.which("ffmpeg"), "ffmpeg unavailable")
    def test_extracted_frame_indices_match_real_decoded_timestamps(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                "-f", "lavfi", "-i", "testsrc2=rate=20:size=160x128",
                "-t", "2", "-c:v", "mpeg4", str(directory / "fixture.mp4"),
            ], check=True)
            anchors = self.make_segment(folder, "2026-11-05T16:00:01Z")
            rows = extract(segments(anchors)[0], directory / "images", 500, 250)
            self.assertEqual([row["event_time"] for row in rows], [
                "2026-11-05T16:00:00Z", "2026-11-05T16:00:00.500000Z", "2026-11-05T16:00:01Z",
            ])
            self.assertEqual(rows[0]["available_time"], "2026-11-05T16:00:00.450000Z")
