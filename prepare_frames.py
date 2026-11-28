"""Map frames in authorized footage to independently timed venue events."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from bot import nonnegative, positive
from collect_data import write_csv
from engine import iso, number, timestamp

FRAME_FIELDS = ("file", "fight_id", "event_time", "available_time")
FRAME_LOG = re.compile(r"Parsed_showinfo_.*?\bn:\s*(\d+)\s+pts:\s*-?\d+\s+pts_time:([\d.eE+-]+)")


@dataclass(frozen=True)
class Segment:
    fight_id: str
    video: Path
    video_start: Decimal
    video_end: Decimal
    venue_start: datetime
    venue_end: datetime
    clock_error_ms: Decimal

    def venue_time(self, playback_time):
        if not self.video_start <= playback_time <= self.video_end:
            raise ValueError("A frame lies outside its verified clock anchors.")
        fraction = float((playback_time - self.video_start) / (self.video_end - self.video_start))
        return self.venue_start + (self.venue_end - self.venue_start) * fraction


def segments(path):
    source = json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
    segments, last_end = [], {}
    for item in sorted(source["segments"], key=lambda row: (row["fight_id"], timestamp(row["venue_start"]))):
        fight_id = item["fight_id"]
        if not isinstance(fight_id, str) or not fight_id.strip():
            raise ValueError("Every video segment needs a fight ID.")
        video = (path.parent / item["video"]).resolve()
        if not video.is_file():
            raise ValueError(f"Missing local video for {fight_id}.")
        start, end = number(item["video_start_seconds"]), number(item["video_end_seconds"])
        begin, finish = timestamp(item["venue_start"]), timestamp(item["venue_end"])
        uncertainty = number(item["clock_error_ms"])
        if end <= start or finish <= begin or uncertainty > 1000:
            raise ValueError("Each segment needs increasing anchors and at most 1000 ms clock uncertainty.")
        difference = abs(float(end - start) - (finish - begin).total_seconds())
        if difference > max(0.25, 0.005 * float(end - start)):
            raise ValueError(f"The video and venue clocks disagree in {fight_id}. Check for edits or speed changes.")
        if fight_id in last_end and begin <= last_end[fight_id]:
            raise ValueError(f"Overlapping venue segments for {fight_id}.")
        last_end[fight_id] = finish
        segments.append(Segment(fight_id, video, start, end, begin, finish, uncertainty))
    if not segments:
        raise ValueError("No video segments were supplied.")
    return segments


def extract(segment, output, interval_ms, compute_ms):
    step = Decimal(interval_ms) / 1000
    expression = (f"select='between(t,{segment.video_start:f},{segment.video_end:f})"
                  f"*(isnan(prev_selected_t)+gte(t-prev_selected_t,{step:f}))',showinfo")
    command = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info", "-copyts", "-start_at_zero",
        "-ss", f"{segment.video_start:f}", "-to", f"{segment.video_end + step:f}",
        "-i", str(segment.video), "-map", "0:v:0", "-an", "-sn",
        "-vf", expression, "-fps_mode", "passthrough", "-start_number", "0", "-q:v", "4",
        str(output / "%08d.jpg"),
    ]
    output.mkdir()
    with TemporaryDirectory(prefix="ufc-frame-clock-") as scratch:
        log = Path(scratch) / "ffmpeg.log"
        with log.open("w", encoding="utf-8") as stream:
            result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=stream, check=False)
        if result.returncode:
            lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
            raise ValueError(f"FFmpeg frame extraction failed: {lines[-1] if lines else result.returncode}")
        with log.open(encoding="utf-8", errors="replace") as stream:
            matches = [hit.groups() for line in stream if (hit := FRAME_LOG.search(line))]
    pictures = sorted(output.glob("*.jpg"))
    if not matches or len(matches) != len(pictures):
        raise ValueError("Could not match each extracted image to a decoder presentation timestamp.")

    rows = []
    last_event = None
    delay = timedelta(milliseconds=float(segment.clock_error_ms) + compute_ms)
    for index, ((frame_number, pts_time), picture) in enumerate(zip(matches, pictures)):
        if int(frame_number) != index or picture.name != f"{index:08d}.jpg":
            raise ValueError("Frame indices and timestamps are out of sequence.")
        event = segment.venue_time(number(pts_time))
        if last_event is not None and event <= last_event:
            raise ValueError("Non-increasing venue times in the frame sequence.")
        last_event = event
        rows.append({"file": f"{output.name}/{picture.name}", "fight_id": segment.fight_id,
                     "event_time": iso(event), "available_time": iso(event + delay)})
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--anchors", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--interval-ms", type=positive, default=500)
    parser.add_argument("--compute-ms", type=nonnegative, default=250)
    args = parser.parse_args()
    try:
        calibrated = segments(args.anchors)
        if args.out.exists():
            raise ValueError("Use a new output directory.")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".ufc-frames-", dir=args.out.parent) as temp:
            output = Path(temp) / "frames"
            output.mkdir()
            records = []
            for i, segment in enumerate(calibrated):
                records.extend(extract(segment, output / f"segment-{i:04d}", args.interval_ms, args.compute_ms))
            write_csv(output / "frames.csv", FRAME_FIELDS, records)
            output.rename(args.out)
        print(f"Wrote {len(records)} aligned frames to {args.out / 'frames.csv'}.")
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f"Footage error: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
