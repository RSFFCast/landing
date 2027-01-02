"""Publish new "read stuff for friends" episodes: Google Drive -> archive.org -> feed.xml.

Drive layout this expects (same as always):
  Season 27 by Benjamin Gucciardi in Arguments/
      20270102_The_Key_to_the_Fields.mp3
      20270102_The_Key_to_the_Fields.JPG

Optional, when the folder name has the wrong poet or book: a text file or Google Doc
whose name starts with the same date (e.g. "20270102 info"), containing any of:
  title: ...
  author: ...
  book: ...
"""
import difflib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

FEED = Path("feed.xml")
FEED_URL = "https://rsffcast.github.io/landing/feed.xml"
TZ = ZoneInfo("America/Denver")
LOOKBACK_DAYS = 14     # never touch anything dated earlier than this
QUIET_DAYS = 4         # complain if nothing new has turned up for this long
TARGET_LUFS, TOLERANCE, TRUE_PEAK, LRA = -16.0, 0.5, -1.5, 11
WAIT_MINUTES = 30      # how long to wait for archive.org to make files public

FOLDER_RE = re.compile(r"^Season\s+(\d+)\s+by\s+(.+?)\s+in\s+(.+?)\s*$", re.I)
FILE_RE = re.compile(r"^(\d{8})[_ ](.+)\.([A-Za-z0-9]+)$")
ITEM_RE = re.compile(r"[ \t]*<item>.*?</item>", re.S)
GDOC = "application/vnd.google-apps.document"
GFOLDER = "application/vnd.google-apps.folder"


class Problem(Exception):
    """Something Ryan needs to look at. Its text is shown in the run."""


# ---------- names ----------

def ascii_only(text):
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def identifier_for(day, title):
    plain = ascii_only(re.sub(r"['’‘]", "", title)).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:80].strip("-")
    return f"{day:%Y%m%d}-{slug or 'episode'}"


def remote_stem(day, title):
    plain = re.sub(r"[^A-Za-z0-9 -]", "", ascii_only(title))
    return f"{day:%Y%m%d}_{'_'.join(plain.split()) or 'episode'}"


# ---------- Google Drive ----------

def drive_service():
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build
    creds = Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT"]),
        scopes=["https://www.googleapis.com/auth/drive.readonly"])
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def drive_list(svc, query):
    token = None
    while True:
        r = svc.files().list(q=query, pageSize=1000, pageToken=token,
                             fields="nextPageToken, files(id,name,mimeType)").execute()
        yield from r.get("files", [])
        token = r.get("nextPageToken")
        if not token:
            return


def drive_bytes(svc, f):
    if f["mimeType"] == GDOC:
        return svc.files().export(fileId=f["id"], mimeType="text/plain").execute()
    return svc.files().get_media(fileId=f["id"]).execute()


def find_days(svc):
    """{date: {"season","author","book","mp3":[],"photo":[],"info":[],"other":[]}}"""
    folders = [f for f in drive_list(svc, f"mimeType='{GFOLDER}' and trashed=false")
               if f["name"].lower().startswith("season")]
    if not folders:
        raise Problem("Can't see any Season folder in Drive. Share the current season's "
                      "folder with the service account's email address (Viewer).")
    days = {}
    for folder in folders:
        m = FOLDER_RE.match(folder["name"])
        for f in drive_list(svc, f"'{folder['id']}' in parents and trashed=false"):
            d = re.match(r"\d{8}", f["name"])
            try:
                day = datetime.strptime(d.group(), "%Y%m%d").date() if d else None
            except ValueError:
                day = None
            if day is None:
                continue
            e = days.setdefault(day, {"folders": set(), "mp3": [], "photo": [], "info": [], "other": []})
            e["folders"].add(folder["name"])
            if m:
                e["season"], e["author"], e["book"] = int(m[1]), m[2], m[3]
            ext = f["name"].rsplit(".", 1)[-1].lower()
            kind = ("info" if f["mimeType"] == GDOC or ext == "txt" else
                    "mp3" if ext == "mp3" else
                    "photo" if ext in ("jpg", "jpeg", "png") else "other")
            e[kind].append(f)
    return days


def read_info(svc, files):
    info = {}
    for f in files:
        for line in drive_bytes(svc, f).decode("utf-8-sig").splitlines():
            m = re.match(r"\s*(title|author|book)\s*:\s*(.+?)\s*$", line, re.I)
            if m:
                info[m[1].lower()] = m[2]
    return info


def build_episode(svc, day, e):
    names = ", ".join(f["name"] for k in ("mp3", "photo", "other") for f in e[k])
    if len(e["folders"]) > 1:
        raise Problem(f"{day}: files for this date are in more than one season folder.")
    if "season" not in e:
        raise Problem(f"{day}: folder \"{next(iter(e['folders']))}\" isn't named like "
                      "\"Season 27 by Poet in Book\".")
    if len(e["mp3"]) != 1 or len(e["photo"]) != 1:
        raise Problem(f"{day}: need exactly one mp3 and one jpg/png, found: {names or 'nothing'}")
    m = FILE_RE.match(e["mp3"][0]["name"])
    if not m:
        raise Problem(f"{day}: can't read a title from {e['mp3'][0]['name']}")
    info = read_info(svc, e["info"])
    title = info.get("title") or " ".join(m[2].replace("_", " ").split())
    title = unicodedata.normalize("NFC", title)
    stem = remote_stem(day, title)
    return {
        "day": day, "title": title, "season": e["season"],
        "author": info.get("author", e["author"]), "book": info.get("book", e["book"]),
        "id": identifier_for(day, title),
        "mp3": e["mp3"][0], "photo": e["photo"][0],
        "mp3_name": stem + ".mp3",
        "photo_name": stem + "." + e["photo"][0]["name"].rsplit(".", 1)[-1],
    }


# ---------- audio ----------

def run(*cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode:
        raise Problem(f"{cmd[0]} failed: {p.stderr.strip()[-800:]}")
    return p.stdout


def loudness(path):
    stats = json.loads(run("ffmpeg-normalize", str(path), "--print-stats", "-n", "-q"))
    return float(stats[0]["ebu_pass1"]["input_i"])


def normalize(path):
    before = loudness(path)
    if abs(before - TARGET_LUFS) <= TOLERANCE:
        print(f"  loudness {before:.1f} LUFS, already on target")
        return path
    probe = json.loads(run("ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                           "stream=sample_rate:format=bit_rate", "-of", "json", str(path)))
    rate = probe["streams"][0]["sample_rate"]
    kbps = max(64, round(int(probe["format"]["bit_rate"]) / 1000))
    out = path.with_name("normalized.mp3")
    run("ffmpeg-normalize", str(path), "-o", str(out), "-f", "-q", "-vn",
        "-t", str(TARGET_LUFS), "-tp", str(TRUE_PEAK), "-lrt", str(LRA),
        "-c:a", "libmp3lame", "-b:a", f"{kbps}k", "-ar", rate)
    print(f"  loudness {before:.1f} -> {loudness(out):.1f} LUFS at {kbps}k")
    return out


# ---------- archive.org ----------

def ia_item(identifier):
    import internetarchive
    return internetarchive.get_item(identifier, config={
        "s3": {"access": os.environ["IA_ACCESS"], "secret": os.environ["IA_SECRET"]}})


def ia_upload(ep, files):
    """files: {remote name: local path}. Anything already there is left alone."""
    item = ia_item(ep["id"])
    if item.exists:
        owner = item.metadata.get("uploader", "")
        if owner.lower() != os.environ["IA_EMAIL"].strip().lower():
            raise Problem(f"archive.org already has an item called {ep['id']} that isn't yours.")
        have = {f["name"] for f in item.files}
        files = {k: v for k, v in files.items() if k not in have}
        print(f"  {ep['id']} already on archive.org, {len(files)} file(s) still to upload")
    if not files:
        return
    # No "date" field on purpose: the older normalize workflow searches on it and
    # would re-encode these files every day.
    responses = item.upload(
        {k: str(v) for k, v in files.items()}, retries=6, retries_sleep=30,
        metadata={"title": f"{ep['day']:%Y%m%d} {ep['title']}", "mediatype": "audio",
                  "collection": "opensource_audio",
                  "description": f"reading of poem by {ep['author']} in {ep['book']}",
                  "subject": [ep["author"], ep["book"], ep["title"]]})
    bad = [r.status_code for r in responses if r.status_code != 200]
    if bad:
        raise Problem(f"archive.org refused the upload of {ep['id']}: {bad}")


def ia_wait(ep):
    """Wait until both files are really downloadable. Returns the mp3's size in bytes."""
    import requests
    want = [ep["mp3_name"], ep["photo_name"]]
    deadline = time.time() + WAIT_MINUTES * 60
    while True:
        try:
            have = {f["name"]: f for f in ia_item(ep["id"]).files}
            if all(n in have for n in want) and all(
                    requests.get(download_url(ep, n), stream=True, timeout=60).status_code == 200
                    for n in want):
                return int(have[ep["mp3_name"]]["size"])
        except requests.RequestException as err:
            print(f"  archive.org hiccup, will retry: {err}")
        if time.time() > deadline:
            raise Problem(f"{ep['id']} uploaded, but archive.org hasn't made it public after "
                          f"{WAIT_MINUTES} minutes. The next run picks up from here.")
        time.sleep(30)


def download_url(ep, name):
    return f"https://archive.org/download/{ep['id']}/{name}"


# ---------- feed ----------

def feed_items(xml):
    """[(date, season, episode, raw text, offset)] in file order."""
    out = []
    for m in ITEM_RE.finditer(xml):
        raw = m.group()

        def tag(t):
            x = re.search(rf"<{t}>(.*?)</{t}>", raw, re.S)
            return x[1].strip() if x else ""
        num = [int(v) if v.isdigit() else None for v in (tag("itunes:season"), tag("itunes:episode"))]
        out.append((parsedate_to_datetime(tag("pubDate")).date(), *num, raw, m.start()))
    return out


def next_number(items, season):
    return max([e for _, s, e, _, _ in items if s == season and e], default=0) + 1


def render(ep, number, size):
    esc = lambda s: html.escape(s, quote=False)
    d = ep["day"]
    page = f"https://archive.org/details/{ep['id']}"
    return f"""  <item>
      <title>{esc(ep['title'])}</title>
      <description>by {esc(ep['author'])} in {esc(ep['book'])}</description>
      <enclosure url="{download_url(ep, ep['mp3_name'])}" type="audio/mpeg" length="{size}"/>
      <pubDate>{d:%a}, {d.day} {d:%b %Y} 12:00:00 +0000</pubDate>
      <itunes:season>{ep['season']}</itunes:season>
      <itunes:episode>{number}</itunes:episode>
      <itunes:author>{esc(ep['author'])}</itunes:author>
      <itunes:image href="{download_url(ep, ep['photo_name'])}"/>
      <link>{page}</link>
      <guid>{page}</guid>
  </item>"""


def insert(xml, ep, size):
    """Add one entry, newest first, without touching any other character of the feed."""
    items = feed_items(xml)
    entry = render(ep, next_number(items, ep["season"]), size)
    at = next((pos for d, _, _, _, pos in items if d < ep["day"]), None)
    if at is None:
        raise Problem("Couldn't find where to add the entry in feed.xml.")
    new = xml[:at] + entry + "\n\n" + xml[at:]
    ElementTree.fromstring(new.encode("utf-8"))  # refuse to save a broken feed
    return new, entry


# ---------- publishing the feed ----------

def read_feed():
    return FEED.read_bytes().decode("utf-8")


def push_feed(count):
    run("git", "add", str(FEED))
    run("git", "commit", "-m", "new episode" if count == 1 else "new episodes")
    run("git", "pull", "--rebase")  # in case the feed was edited by hand meanwhile
    run("git", "push")


def go_live(guid):
    """Pushes made by a workflow don't rebuild GitHub Pages, so ask for it, then check."""
    import requests
    r = requests.post(f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/pages/builds",
                      headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                               "Accept": "application/vnd.github+json"}, timeout=60)
    print(f"Asked GitHub Pages to rebuild: {r.status_code}")
    for _ in range(40):
        try:
            if guid in requests.get(f"{FEED_URL}?t={time.time()}", timeout=60).text:
                print("Live feed has the new episode.")
                return
        except requests.RequestException:
            pass
        time.sleep(15)
    raise Problem(f"feed.xml was committed, but the public feed hasn't updated after 10 minutes "
                  f"(rebuild request returned {r.status_code}).")


# ---------- main ----------

def prepare(svc, ep, tmp):
    audio = Path(tmp) / "audio.mp3"
    photo = Path(tmp) / f"photo.{ep['photo_name'].rsplit('.', 1)[-1]}"
    audio.write_bytes(drive_bytes(svc, ep["mp3"]))
    photo.write_bytes(drive_bytes(svc, ep["photo"]))
    return normalize(audio), photo


def preview_published(svc, days, day):
    """Rebuild one already-published day and show how it differs from the feed. Changes nothing."""
    if day not in days:
        raise Problem(f"No files dated {day} found in the Drive folders I can see.")
    ep = build_episode(svc, day, days[day])
    items = feed_items(read_feed())
    old = next((i for i in items if i[0] == day), None)
    with tempfile.TemporaryDirectory() as tmp:
        audio, _ = prepare(svc, ep, tmp)
        size = audio.stat().st_size
    entry = render(ep, old[2] if old else next_number(items, ep["season"]), size)
    print("\nEntry the script would write:\n" + entry)
    if old:
        tidy = lambda s: [x.rstrip() for x in s.splitlines()]
        diff = [x for x in difflib.unified_diff(tidy(old[3]), tidy(entry), "in feed now",
                                                "from script", lineterm="", n=0)]
        print("\nDifferences from the feed:\n" + ("\n".join(diff) or "none"))


def main():
    dry = os.environ.get("DRY_RUN", "true").lower() != "false"
    wanted = os.environ.get("PREVIEW_DATE", "").strip()
    today = datetime.now(TZ).date()
    svc = drive_service()
    days = find_days(svc)

    if wanted:
        try:
            day = datetime.strptime(re.sub(r"\D", "", wanted), "%Y%m%d").date()
        except ValueError:
            raise Problem(f"Preview date should look like 20270102, not {wanted}")
        return preview_published(svc, days, day)

    xml = read_feed()
    items = feed_items(xml)
    published = {i[0]: i[3] for i in items}
    recent = sorted(d for d in days if today - timedelta(days=LOOKBACK_DAYS) <= d <= today)
    for d in recent:  # a second poem saved under a date that's already out would otherwise vanish
        for f in days[d]["mp3"]:
            stem = FILE_RE.match(f["name"])
            if d in published and stem and not days[d]["info"] and not same_title(stem[2], published[d]):
                print(f"::warning::{f['name']} was not published: {d} already has an episode. "
                      "If it's a new one, fix the date in its file name.")
    todo = [d for d in recent if d not in published and (days[d]["mp3"] or days[d]["photo"] or days[d]["other"])]

    if not todo:
        newest = max(published)
        print(f"Nothing new. Latest episode in the feed: {newest}")
        if not dry and (today - newest).days >= QUIET_DAYS:
            raise Problem(f"No new episode since {newest}. If you started a new season, share its "
                          "Drive folder with the service account.")
        return

    added, problem = [], None
    for day in todo:  # oldest first; stop at the first problem so numbering stays in order
        try:
            ep = build_episode(svc, day, days[day])
            print(f"\n{day}: {ep['title']} (by {ep['author']} in {ep['book']})")
            with tempfile.TemporaryDirectory() as tmp:
                audio, photo = prepare(svc, ep, tmp)
                size = audio.stat().st_size
                if not dry:
                    ia_upload(ep, {ep["mp3_name"]: audio, ep["photo_name"]: photo})
                    size = ia_wait(ep)
            xml, entry = insert(xml, ep, size)
            print(entry)
            added.append(ep)
        except Exception as err:
            problem = err if isinstance(err, Problem) else Problem(f"{day}: {type(err).__name__}: {err}")
            break

    if dry:
        print("\nDRY RUN: nothing was uploaded or changed.")
    elif added:
        FEED.write_bytes(xml.encode("utf-8"))
        push_feed(len(added))
        go_live(f"https://archive.org/details/{added[-1]['id']}</guid>")
    if problem:
        raise problem


def same_title(file_title, raw_item):
    squash = lambda s: re.sub(r"[^a-z0-9]", "", ascii_only(s).lower())
    old = re.search(r"<title>(.*?)</title>", raw_item, re.S)
    url = re.search(r'<enclosure url="[^"]*/\d{8}[_-]([^"]*?)(?:\.mp3)?"', raw_item)
    from urllib.parse import unquote
    known = {squash(html.unescape(old[1]))} if old else set()
    if url:
        known.add(squash(unquote(url[1])))
    return squash(file_title) in known


if __name__ == "__main__":
    try:
        main()
    except Problem as p:
        print(f"::error::{p}")
        sys.exit(1)
