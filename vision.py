"""Train and run a visual submission-threat baseline on supplied fight footage."""

import argparse
import csv
from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys

import numpy as np
from PIL import Image

from bot import append_records, nonnegative, now, positive, write_json
from engine import SIGNAL_FIELDS, Signal, rows, timestamp

CLASSES = ("blue", "none", "red")
WIDTH, HEIGHT = 64, 48
FEATURE_COUNT = 8 * 12 * (3 + 2)


def crop_box(value):
    parts = tuple(float(part) for part in value.split(","))
    if len(parts) != 4 or not (
        0 <= parts[0] < parts[2] <= 1 and 0 <= parts[1] < parts[3] <= 1
    ):
        raise ValueError("Crop uses four fractions left,top,right,bottom between 0 and 1.")
    return parts


def features(image, crop):
    image = image.convert("RGB").resize((WIDTH, HEIGHT), Image.Resampling.BILINEAR)
    width, height = image.size
    box = tuple(round(fraction * extent) for fraction, extent in
                zip(crop, (width, height, width, height)))
    rgb = np.asarray(image.crop(box).resize((48, 32), Image.Resampling.BILINEAR),
                     dtype=np.float64) / 255
    gray = rgb.mean(axis=2)
    horizontal = np.abs(np.diff(gray, axis=1, prepend=gray[:, :1]))
    vertical = np.abs(np.diff(gray, axis=0, prepend=gray[:1, :]))
    channels = np.dstack((rgb, horizontal, vertical))
    return channels.reshape(8, 4, 12, 4, 5).mean(axis=(1, 3)).ravel()


def read_image(parent, file, crop):
    with Image.open(parent / file) as image:
        return features(image, crop)


def train(args):
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import balanced_accuracy_score, confusion_matrix, f1_score
    from sklearn.preprocessing import StandardScaler

    manifest = rows(args.labels, ("file", "fight_id", "event_time", "label"), lambda row: row)
    cutoff = timestamp(args.train_before)
    crop = crop_box(args.crop)
    train_rows, test_rows = [], []
    files = set()
    for row in manifest:
        image_path = (args.labels.parent / row["file"]).resolve()
        if not row["fight_id"] or row["label"] not in CLASSES or image_path in files:
            raise ValueError("Each image needs a unique file, fight ID, and label blue, none, or red.")
        files.add(image_path)
        records = train_rows if timestamp(row["event_time"]) < cutoff else test_rows
        records.append(row)
    train_fights = {row["fight_id"] for row in train_rows}
    test_fights = {row["fight_id"] for row in test_rows}
    if len(train_fights) < 2 or not test_fights or train_fights & test_fights:
        raise ValueError("Use at least two training fights and a later holdout. Keep entire fights on one side.")
    if any({row["label"] for row in split} != set(CLASSES) for split in (train_rows, test_rows)):
        raise ValueError("Training and holdout each need examples of blue, none, and red.")

    train_x = np.stack([read_image(args.labels.parent, row["file"], crop) for row in train_rows])
    test_x = np.stack([read_image(args.labels.parent, row["file"], crop) for row in test_rows])
    train_y = [row["label"] for row in train_rows]
    test_y = [row["label"] for row in test_rows]
    scaler = StandardScaler().fit(train_x)
    model = LogisticRegression(max_iter=1500, class_weight="balanced")
    model.fit(scaler.transform(train_x), train_y)
    if tuple(model.classes_) != CLASSES or np.max(model.n_iter_) >= model.max_iter:
        raise ValueError("The visual classifier did not finish training.")
    predictions = model.predict(scaler.transform(test_x))
    report = {
        "train_before": args.train_before, "train_frames": len(train_rows), "holdout_frames": len(test_rows),
        "train_fights": sorted(train_fights), "holdout_fights": sorted(test_fights),
        "balanced_accuracy": float(balanced_accuracy_score(test_y, predictions)),
        "macro_f1": float(f1_score(test_y, predictions, labels=CLASSES, average="macro")),
        "class_order": list(CLASSES),
        "confusion_actual_rows_predicted_columns": confusion_matrix(test_y, predictions, labels=CLASSES).tolist(),
    }
    write_json(args.model, {
        "version": 1, "crop": crop, "classes": list(CLASSES), "weights": model.coef_.tolist(),
        "intercept": model.intercept_.tolist(), "mean": scaler.mean_.tolist(),
        "scale": scaler.scale_.tolist(), "evaluation": report,
    })
    print(json.dumps(report, indent=2))


class Classifier:
    def __init__(self, path):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] != 1 or tuple(data["classes"]) != CLASSES:
            raise ValueError("Unrecognized visual model format.")
        self.crop = crop_box(",".join(str(value) for value in data["crop"]))
        shapes = {"weights": (3, FEATURE_COUNT), "intercept": (3,),
                  "mean": (FEATURE_COUNT,), "scale": (FEATURE_COUNT,)}
        for field, dims in shapes.items():
            values = np.asarray(data[field], dtype=np.float64)
            if values.shape != dims or not np.isfinite(values).all():
                raise ValueError(f"Invalid model parameter: {field}")
            setattr(self, field, values)
        if (self.scale <= 0).any():
            raise ValueError("Model scales must be positive.")

    def score(self, values):
        logits = self.weights @ ((values - self.mean) / self.scale) + self.intercept
        weights = np.exp(logits - logits.max())
        probabilities = weights / weights.sum()
        return Decimal(f"{probabilities[2]:.6f}"), Decimal(f"{probabilities[0]:.6f}")


def infer_frames(args):
    model = Classifier(args.model)
    manifest = rows(args.frames, ("file", "fight_id", "event_time", "available_time"), lambda row: row)
    signals = []
    seen = set()
    holdout = set(json.loads(args.model.read_text(encoding="utf-8"))["evaluation"]["holdout_fights"])
    for row in manifest:
        event, available = timestamp(row["event_time"]), timestamp(row["available_time"])
        key = (row["fight_id"], event)
        if key in seen or available < event or not row["fight_id"]:
            raise ValueError("Each frame must identify one unique fight time with valid availability.")
        if args.holdout_only and row["fight_id"] not in holdout:
            raise ValueError(f"{row['fight_id']} is outside the model's holdout fight list.")
        seen.add(key)
        visual = read_image(args.frames.parent, row["file"], model.crop)
        red, blue = model.score(visual)
        signals.append(Signal(event, available, row["fight_id"], red, blue))
    if args.signals.exists():
        raise ValueError("Use a new output CSV for a frame manifest.")
    if not signals:
        raise ValueError("Frame manifest is empty.")
    append_records(args.signals, SIGNAL_FIELDS, signals)
    print(f"Wrote {len(signals)} observations.")


def video(args):
    model = Classifier(args.model)
    start = timestamp(args.start) if args.start else None
    if start is not None and args.signals.exists():
        raise ValueError("Use a new output CSV for a prerecorded video.")
    delay = timedelta(seconds=args.feed_delay)
    interval = timedelta(milliseconds=args.interval_ms)
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", args.source,
        "-map", "0:v:0", "-an", "-sn", "-vf",
        f"fps=1000/{args.interval_ms}:start_time=0:round=up,scale={WIDTH}:{HEIGHT}",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ]
    frame_size = WIDTH * HEIGHT * 3
    batch = []
    count = 0
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        try:
            while not args.frames or count < args.frames:
                frame = process.stdout.read(frame_size)
                if not frame:
                    break
                if len(frame) != frame_size:
                    raise ValueError("FFmpeg returned a truncated frame.")
                observed = now()
                image = Image.frombytes("RGB", (WIDTH, HEIGHT), frame)
                red, blue = model.score(features(image, model.crop))
                if start is None:
                    event, available = observed - delay, now()
                else:
                    event = start + interval * count
                    available = event + delay + interval
                batch.append(Signal(event, available, args.fight_id, red, blue))
                count += 1
                if start is None or len(batch) >= 128:
                    append_records(args.signals, SIGNAL_FIELDS, batch)
                    batch.clear()
            if args.frames and count == args.frames and process.poll() is None:
                process.terminate()
            elif process.wait():
                raise ValueError("FFmpeg could not read the video source.")
        finally:
            if process.poll() is None:
                process.terminate()
            append_records(args.signals, SIGNAL_FIELDS, batch)
    if not count:
        raise ValueError("The input produced no video frames.")
    print(f"Wrote {count} observations.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    fit = commands.add_parser("train")
    fit.add_argument("--labels", type=Path, required=True)
    fit.add_argument("--train-before", required=True, help="Chronological cutoff with UTC offset.")
    fit.add_argument("--crop", default="0,0,1,0.82", help="Frame fractions left,top,right,bottom.")
    fit.add_argument("--model", type=Path, required=True)
    fit.set_defaults(handler=train)

    infer = commands.add_parser("frames")
    infer.add_argument("--frames", type=Path, required=True, help="CSV manifest with explicit timestamps.")
    infer.add_argument("--model", type=Path, required=True)
    infer.add_argument("--signals", type=Path, required=True)
    infer.add_argument("--holdout-only", action="store_true")
    infer.set_defaults(handler=infer_frames)

    camera = commands.add_parser("video")
    camera.add_argument("--source", required=True, help="FFmpeg-readable authorized recording or live input.")
    camera.add_argument("--model", type=Path, required=True)
    camera.add_argument("--fight-id", required=True)
    camera.add_argument("--signals", type=Path, required=True)
    clock = camera.add_mutually_exclusive_group(required=True)
    clock.add_argument("--start", help="UTC event time at source time zero for continuous recordings.")
    clock.add_argument("--live", action="store_true", help="Timestamp frames on arrival from a paced source.")
    camera.add_argument("--interval-ms", type=positive, default=500)
    camera.add_argument("--feed-delay", type=nonnegative, default=0)
    camera.add_argument("--frames", type=positive)
    camera.set_defaults(handler=video)

    args = parser.parse_args()
    try:
        args.handler(args)
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError, csv.Error) as error:
        parser.exit(2, f"Error: {error}\n")


if __name__ == "__main__":
    main()
