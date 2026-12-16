#!/usr/bin/env python3
"""
Publishes the official A Coruña urban bus GTFS (NAP dataset 1376) as a static
site that CoruñaBus reads for automatic timetable updates:

    <out>/manifest.json            (format: FeedManifest in FeedUpdateService.swift)
    <out>/gtfs/gtfs_coruna-<sha12>.zip

Designed to run in a free scheduled GitHub Actions workflow that deploys <out>
to GitHub Pages (see docs/GTFS_UPDATES.md). Standard library only.

The NAP API key is read ONLY from the NAP_API_KEY environment variable (a
GitHub secret). It is never written to the output, never printed and never
reaches the app.

Usage
    # Download from the NAP (needs NAP_API_KEY):
    python3 -I scripts/publish_gtfs.py --nap --base-url https://USER.github.io/REPO --out site
    # Or publish a ZIP you already downloaded:
    python3 -I scripts/publish_gtfs.py --zip gtfs.zip --base-url https://USER.github.io/REPO --out site

Exit codes: 0 = site written, 3 = nothing new (published manifest already has
this file), 1/2 = error. On any error NOTHING is written, so the previously
deployed version stays online and the app keeps its current data.
"""
import argparse, csv, datetime, hashlib, io, json, os, sys, urllib.request, zipfile

FEED_ID = "nap-1376"
SCHEMA = 1
DEFAULT_NAP_URL = "https://nap.transportes.gob.es/api/Fichero/download/1376"
REQUIRED = ["agency.txt", "routes.txt", "stops.txt", "trips.txt", "stop_times.txt"]
# Generous box around the A Coruña bus network (same check as the app).
LAT_RANGE, LON_RANGE = (43.25, 43.42), (-8.50, -8.30)
MAX_SIZE = 200_000_000


class Rejected(Exception):
    pass


def fetch(url, headers=None, timeout=120):
    request = urllib.request.Request(url, headers={"User-Agent": "gtfs-publisher", **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def rows(z, name):
    with z.open(name) as f:
        return list(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline="")))


def analyse(data):
    """Validates the archive like the app does and returns (validFrom, validUntil)."""
    if not data or len(data) > MAX_SIZE:
        raise Rejected("empty or too large")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise Rejected("not a ZIP archive (wrong URL or API key?)")
    bad = z.testzip()
    if bad:
        raise Rejected(f"damaged entry {bad}")
    names = {os.path.basename(n) for n in z.namelist()}
    missing = [n for n in REQUIRED if n not in names]
    if missing:
        raise Rejected(f"missing {missing}")
    if "calendar.txt" not in names and "calendar_dates.txt" not in names:
        raise Rejected("no calendar.txt nor calendar_dates.txt")
    if any("/" in n for n in z.namelist()):
        raise Rejected("files inside folders are not supported")

    stops = rows(z, "stops.txt")
    inside = 0
    for s in stops:
        try:
            lat, lon = float(s["stop_lat"]), float(s["stop_lon"])
        except (KeyError, ValueError):
            continue
        inside += LAT_RANGE[0] <= lat <= LAT_RANGE[1] and LON_RANGE[0] <= lon <= LON_RANGE[1]
    if not stops or inside / len(stops) < 0.9:
        raise Rejected("stops are not in A Coruña")
    routes = rows(z, "routes.txt")
    trips = rows(z, "trips.txt")
    if not routes or not trips:
        raise Rejected("no routes or trips")
    route_ids = {r["route_id"] for r in routes}
    if any(t["route_id"] not in route_ids for t in trips):
        raise Rejected("trips reference unknown routes")

    dates = []
    if "calendar.txt" in names:
        for c in rows(z, "calendar.txt"):
            dates += [c["start_date"], c["end_date"]]
    if "calendar_dates.txt" in names:
        dates += [c["date"] for c in rows(z, "calendar_dates.txt") if c.get("exception_type") == "1"]
    dates = sorted(d for d in dates if len(d) == 8 and d.isdigit())
    if not dates:
        raise Rejected("no service dates")
    return dates[0], dates[-1]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--nap", action="store_true", help="download from the NAP using NAP_API_KEY")
    source.add_argument("--zip", help="publish this local GTFS ZIP")
    parser.add_argument("--base-url", required=True, help="public HTTPS address of the site")
    parser.add_argument("--out", required=True, help="output folder (deployed as the site)")
    parser.add_argument("--now", help="publication time, ISO 8601 (tests only)")
    parser.add_argument("--force", action="store_true", help="write even if already published")
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    if not base.startswith("https://"):
        sys.exit("error: --base-url must be HTTPS (the app rejects anything else)")

    try:
        if args.nap:
            key = os.environ.get("NAP_API_KEY", "").strip()
            if not key:
                sys.exit("error: NAP_API_KEY is not set")
            url = os.environ.get("NAP_DOWNLOAD_URL", "").strip() or DEFAULT_NAP_URL
            data = fetch(url, {"ApiKey": key})
            origin = "NAP MITRAMS · Autobús urbano de la Coruña (dataset 1376)"
        else:
            data = open(args.zip, "rb").read()
            origin = "NAP MITRAMS · Autobús urbano de la Coruña (dataset 1376)"
        valid_from, valid_until = analyse(data)
    except Rejected as error:
        sys.exit(f"rejected: {error}. Nothing published; the current version stays online.")
    except Exception as error:  # network, HTTP 401/404...
        sys.exit(f"error: {type(error).__name__}: {error}. Nothing published.")

    sha = hashlib.sha256(data).hexdigest()

    # Skip when the published manifest already describes this exact file.
    if not args.force:
        try:
            current = json.loads(fetch(f"{base}/manifest.json", timeout=30))
            if current.get("sha256") == sha:
                print(f"unchanged: {sha[:12]} already published")
                sys.exit(3)
            if current.get("validUntil", "") > valid_until:
                sys.exit(f"rejected: published feed ends {current['validUntil']}, new one {valid_until} (older)")
        except SystemExit:
            raise
        except Exception:
            pass  # first publication or site unreachable

    now = (datetime.datetime.fromisoformat(args.now) if args.now
           else datetime.datetime.now(datetime.timezone.utc)).astimezone(datetime.timezone.utc)
    name = f"gtfs_coruna-{sha[:12]}.zip"
    manifest = {
        "schemaVersion": SCHEMA,
        "feedId": FEED_ID,
        "version": f"{valid_from}-{valid_until}-{sha[:8]}",
        "publishedAt": now.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "url": f"{base}/gtfs/{name}",
        "sha256": sha,
        "size": len(data),
        "validFrom": valid_from,
        "validUntil": valid_until,
        "source": origin,
    }
    os.makedirs(os.path.join(args.out, "gtfs"), exist_ok=True)
    with open(os.path.join(args.out, "gtfs", name), "wb") as f:
        f.write(data)
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    # Plain index so the site root is not a 404 (no tracking, no scripts).
    with open(os.path.join(args.out, "index.html"), "w", encoding="utf-8") as f:
        f.write("<!doctype html><meta charset=utf-8><title>CoruñaBus GTFS</title>"
                "<p>Official GTFS of the A Coruña urban bus (NAP MITRAMS, dataset 1376), republished for "
                "the CoruñaBus app. <a href=manifest.json>manifest.json</a></p>")
    open(os.path.join(args.out, ".nojekyll"), "w").close()
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
