"""One-time job: bring already-published episodes up to -16 LUFS on archive.org.

Works from feed.xml, newest first. For each episode it measures the audio and replaces it
only if it's off target and has never been replaced before. archive.org keeps the previous
version in the item's history folder. File names don't change, so the feed isn't touched.
Safe to run again: finished episodes are skipped.
"""
import html
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

import publish_episodes as pub

CLOSE_ENOUGH = 1.5           # LUFS either side of -16; not worth another mp3 re-encode
TIME_BUDGET = 5 * 3600       # stop tidily before GitHub's 6 hour limit
GIVE_UP_AFTER = 5            # failures in a row, e.g. archive.org is down


def parse_day(text, fallback):
    digits = re.sub(r"\D", "", text or "") or fallback
    try:
        return datetime.strptime(digits, "%Y%m%d").date()
    except ValueError:
        raise pub.Problem(f"Date should look like 20260609, not {text}")


def episodes(since, only=()):
    """[(date, item id, mp3 name)], newest first, each audio file once. only: exact dates."""
    seen, out = set(), []
    for day, _, _, raw, _ in pub.feed_items(pub.read_feed()):
        m = re.search(r'<enclosure url="https://archive\.org/download/([^/"]+)/([^"]+\.mp3)"', raw)
        if day < since or (only and day not in only):
            continue
        if not m:
            print(f"::warning::{day}: audio link in the feed isn't an archive.org mp3, skipped")
            continue
        key = (m[1], unquote(html.unescape(m[2])))
        if key not in seen:
            seen.add(key)
            out.append((day, *key))
    return sorted(out, reverse=True)


def duration(path):
    return float(json.loads(pub.run("ffprobe", "-v", "error", "-show_entries", "format=duration",
                                    "-of", "json", str(path)))["format"]["duration"])


def process(identifier, name, dry):
    """Returns "fine", "done before", "normalized" or "would normalize"."""
    item = pub.ia_item(identifier)
    if not item.exists:
        raise pub.Problem("not found on archive.org")
    if item.metadata.get("uploader", "").lower() != os.environ["IA_EMAIL"].strip().lower():
        raise pub.Problem("item isn't yours")
    nfc = lambda s: unicodedata.normalize("NFC", s)
    files = {nfc(f["name"]): f["name"] for f in item.files if f.get("source", "original") == "original"}
    remote = files.get(nfc(name))
    if not remote:
        raise pub.Problem(f"{name} isn't in the item")
    replaced = any(n.startswith(f"history/files/{nfc(name)}.~") for n in files)

    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "audio.mp3"
        item.get_file(remote).download(file_path=src.name, destdir=tmp, retries=3)
        before = pub.loudness(src)
        if abs(before - pub.TARGET_LUFS) <= CLOSE_ENOUGH:
            print(f"  {before:.1f} LUFS, fine as is")
            return "fine"
        if replaced:
            print(f"  {before:.1f} LUFS, but already replaced once, left alone")
            return "done before"
        if dry:
            print(f"  {before:.1f} LUFS, would normalize")
            return "would normalize"
        out = pub.normalize(src)
        after = pub.loudness(out)
        if abs(duration(out) - duration(src)) > 1 or abs(after - pub.TARGET_LUFS) > 3:
            raise pub.Problem(f"result looked wrong ({after:.1f} LUFS), nothing uploaded")
        responses = item.upload({remote: str(out)}, queue_derive=False, retries=6, retries_sleep=30,
                                headers={"x-archive-keep-old-version": "1"})
        if not responses or any(r.status_code != 200 for r in responses):
            raise pub.Problem(f"upload refused: {[r.status_code for r in responses]}")
        return "normalized"


def main():
    dry = os.environ.get("DRY_RUN", "true").lower() != "false"
    # One date means "from then on"; several with commas means just those days.
    dates = [parse_day(x, "20260609") for x in os.environ.get("SINCE", "").split(",")]
    since, only = min(dates), set(dates) if len(dates) > 1 else ()
    limit = os.environ.get("LIMIT", "").strip()
    todo = episodes(since, only)
    total = len(todo)
    if limit:
        if not limit.isdigit():
            raise pub.Problem(f"Limit should be a number, not {limit}")
        todo = todo[:int(limit)]
    print(f"{total} episodes {'on the dates given' if only else f'since {since}'}, checking {len(todo)}{' (DRY RUN)' if dry else ''}")
    start, counts, failed, streak = time.time(), {}, [], 0
    for n, (day, identifier, name) in enumerate(todo, 1):
        if time.time() - start > TIME_BUDGET:
            print("Out of time. Run it again to carry on.")
            break
        print(f"[{n}/{len(todo)}] {name}", flush=True)
        try:
            result = process(identifier, name, dry)
            streak = 0
        except Exception as err:
            print(f"  FAILED: {err}")
            failed.append(name)
            result, streak = "failed", streak + 1
        counts[result] = counts.get(result, 0) + 1
        if streak >= GIVE_UP_AFTER:
            raise pub.Problem(f"{streak} failures in a row, stopping. Totals so far: {counts}")
    print("\nTotals:", ", ".join(f"{v} {k}" for k, v in counts.items()) or "nothing to do")
    if dry:
        print("DRY RUN: nothing was changed.")
    if failed:
        raise pub.Problem(f"{len(failed)} failed: {', '.join(failed)}")


if __name__ == "__main__":
    try:
        main()
    except pub.Problem as p:
        print(f"::error::{p}")
        sys.exit(1)
