#!/usr/bin/env python3
"""
Publishes the official A Coruña urban bus GTFS (NAP dataset 1376) as a static
site that CoruñaBus reads for automatic timetable updates:

    <out>/manifest.json            (format: FeedManifest in FeedUpdateService.swift)
    <out>/gtfs/gtfs_coruna-<sha12>.zip

Designed to run in a free scheduled GitHub Actions workflow that deploys <out>
to GitHub Pages. Standard library only.

Download from the NAP (official API, https://nap.transportes.gob.es/Account/InstruccionesAPI):
    1. GET /api/Fichero/{conjuntoDatoId}        dataset 1376 and its files
       (fallback: GET /api/Fichero/GetList, filtered by conjuntoDatoId)
    2. choose the GTFS file of the dataset       -> ficheroId (NOT 1376)
    3. GET /api/Fichero/downloadLink/{ficheroId} -> download link
    4. GET <link>                                 -> the ZIP
The obsolete /api/Fichero/download/{ficheroId} is not used. Every API call
sends the "ApiKey" header; the key is sent ONLY to nap.transportes.gob.es.

The NAP API key is read ONLY from the NAP_API_KEY environment variable (a
GitHub secret). It is never written to the output, never printed and never
reaches the app. Optional NAP_FICHERO_ID skips step 1-2 (use only if the
automatic choice is wrong).

Usage
    # Download from the NAP (needs NAP_API_KEY):
    python3 -I scripts/publish_gtfs.py --nap --base-url https://USER.github.io/REPO --out site
    # Or publish a ZIP you already downloaded:
    python3 -I scripts/publish_gtfs.py --zip gtfs.zip --base-url https://USER.github.io/REPO --out site

Exit codes: 0 = site written, 3 = nothing new (published manifest already has
this file), 1/2 = error. On any error NOTHING is written, so the previously
deployed version stays online and the app keeps its current data.
"""
import argparse, csv, datetime, hashlib, io, json, os, shutil, socket, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request, zipfile

FEED_ID = "nap-1376"
SCHEMA = 1
NAP_HOST = "nap.transportes.gob.es"
NAP_API = f"https://{NAP_HOST}/api"
DATASET_ID = 1376  # "conjunto de datos" Autobús urbano de la Coruña (not a file id)
REQUIRED = ["agency.txt", "routes.txt", "stops.txt", "trips.txt", "stop_times.txt"]
# Generous box around the A Coruña bus network (same check as the app).
LAT_RANGE, LON_RANGE = (43.25, 43.42), (-8.50, -8.30)
MAX_SIZE = 200_000_000

# Retries for temporary failures only (HTTP 5xx/429, timeouts, connection errors).
RETRY_DELAYS = (5, 20, 60)
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class Rejected(Exception):
    pass


class DownloadError(Exception):
    """Network/HTTP failure, with a message that never contains the API key."""
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _redact(text, secret):
    text = str(text)
    return text.replace(secret, "***") if secret else text


def _describe(url):
    """Host + path only: never the query string (a signed link may carry tokens)."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.netloc}{parts.path}"


def fetch(url, headers=None, timeout=120, api_key=None, retries=RETRY_DELAYS,
          sleep=None, log=lambda message: print(message, file=sys.stderr)):
    """GET with retries for temporary errors. The ApiKey header is added only for the NAP host."""
    headers = {"User-Agent": "corunabus-gtfs-publisher", **(headers or {})}
    if api_key and urllib.parse.urlsplit(url).hostname == NAP_HOST:
        headers["ApiKey"] = api_key
    where = _describe(url)
    attempts = len(retries) + 1
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            body = ""
            try:
                body = error.read(300).decode("utf-8", "replace").strip()
            except Exception:
                pass
            message = f"HTTP {error.code} from {where}" + (f": {body}" if body else "")
            if error.code == 401:
                message += " (NAP_API_KEY missing or not valid)"
            elif error.code == 403:
                message += " (the API key has no access to this resource)"
            elif error.code == 404:
                message += " (not found: wrong dataset/file id?)"
            message = _redact(message, api_key)
            if error.code not in RETRYABLE_STATUS or attempt == attempts:
                raise DownloadError(message + (f" after {attempt} attempts" if attempt > 1 else ""), error.code)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as error:
            reason = getattr(error, "reason", error)
            message = _redact(f"network error from {where}: {type(reason).__name__}: {reason}", api_key)
            if attempt == attempts:
                raise DownloadError(message + f" after {attempt} attempts")
        delay = retries[attempt - 1]
        log(f"temporary failure ({message}); retry {attempt}/{len(retries)} in {delay} s")
        (sleep or time.sleep)(delay)


def fetch_json(url, api_key, **kwargs):
    data = fetch(url, {"Accept": "application/json"}, timeout=60, api_key=api_key, **kwargs)
    try:
        return json.loads(data.decode("utf-8-sig"))
    except ValueError:
        raise DownloadError(f"{_describe(url)} did not return JSON")


def _date(value):
    return (value or "")[:19]  # ISO 8601 "YYYY-MM-DDTHH:MM:SS" sorts chronologically


def select_gtfs_file(dataset, dataset_id=DATASET_ID):
    """Returns the FicheroAPI entry of the dataset's GTFS file (schema ConjuntoDatoAPI)."""
    if not isinstance(dataset, dict) or dataset.get("conjuntoDatoId") != dataset_id:
        raise Rejected(f"the NAP answer is not dataset {dataset_id}")
    files = dataset.get("ficherosDto") or []
    gtfs = [f for f in files if "gtfs" in (f.get("tipoFicheroNombre") or "").lower()
            and isinstance(f.get("ficheroId"), int)]
    if not gtfs:
        kinds = sorted({f.get("tipoFicheroNombre") or "?" for f in files})
        raise Rejected(f"dataset {dataset_id} has no GTFS file (file types: {kinds or 'none'})")
    # Newest file first; a file validated by the NAP wins over an unvalidated one.
    gtfs.sort(key=lambda f: (bool(f.get("validado")), _date(f.get("fechaActualizacion"))), reverse=True)
    return gtfs[0]


def find_dataset(file_list, dataset_id=DATASET_ID):
    """Picks dataset `dataset_id` from a GetList answer (schema FicheroListAPI)."""
    for dataset in (file_list or {}).get("conjuntosDatoDto") or []:
        if dataset.get("conjuntoDatoId") == dataset_id:
            return dataset
    raise Rejected(f"dataset {dataset_id} not found in /api/Fichero/GetList")


def parse_download_link(data):
    """downloadLink answers a JSON string with the link (plain text accepted too)."""
    text = data.decode("utf-8-sig").strip() if isinstance(data, bytes) else str(data).strip()
    try:
        value = json.loads(text)
    except ValueError:
        value = text
    if not isinstance(value, str) or not value.startswith("https://"):
        raise DownloadError("downloadLink did not return an HTTPS link")
    return value


def download_from_nap(api_key, dataset_id=DATASET_ID, fichero_id=None, log=lambda m: print(m, file=sys.stderr), **kwargs):
    """Returns (zip bytes, description of the file used)."""
    if fichero_id is None:
        try:
            dataset = fetch_json(f"{NAP_API}/Fichero/{dataset_id}", api_key, log=log, **kwargs)
        except DownloadError as error:
            if error.status in (401, 403):
                raise
            log(f"dataset endpoint failed ({error}); trying /api/Fichero/GetList")
            dataset = find_dataset(fetch_json(f"{NAP_API}/Fichero/GetList", api_key, log=log, **kwargs), dataset_id)
        chosen = select_gtfs_file(dataset, dataset_id)
        fichero_id = chosen["ficheroId"]
        info = (f"dataset {dataset_id} \"{dataset.get('nombre') or ''}\" -> file {fichero_id} "
                f"({chosen.get('tipoFicheroNombre')}, updated {_date(chosen.get('fechaActualizacion'))}, "
                f"valid until {_date(chosen.get('fechaHasta'))[:10] or '?'})")
    else:
        info = f"file {fichero_id} (NAP_FICHERO_ID)"
    log(f"NAP: {info}")
    link = parse_download_link(fetch(f"{NAP_API}/Fichero/downloadLink/{fichero_id}",
                                     {"Accept": "application/json"}, timeout=60, api_key=api_key, log=log, **kwargs))
    log(f"NAP: downloading from {_describe(link)}")
    data = fetch(link, {"Accept": "application/octet-stream, application/zip"}, timeout=180,
                 api_key=api_key, log=log, **kwargs)
    return data, info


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


def write_site(out, name, data, manifest):
    """Atomic: everything is written to a temporary folder that replaces `out` only when complete."""
    parent = os.path.dirname(os.path.abspath(out)) or "."
    staging = tempfile.mkdtemp(prefix=".site-", dir=parent)
    try:
        os.makedirs(os.path.join(staging, "gtfs"))
        with open(os.path.join(staging, "gtfs", name), "wb") as f:
            f.write(data)
        with open(os.path.join(staging, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        # Plain index so the site root is not a 404 (no tracking, no scripts).
        with open(os.path.join(staging, "index.html"), "w", encoding="utf-8") as f:
            f.write("<!doctype html><meta charset=utf-8><title>CoruñaBus GTFS</title>"
                    "<p>Official GTFS of the A Coruña urban bus (NAP MITRAMS, dataset 1376), republished for "
                    "the CoruñaBus app. <a href=manifest.json>manifest.json</a></p>")
        open(os.path.join(staging, ".nojekyll"), "w").close()
        if os.path.exists(out):
            shutil.rmtree(out)
        os.replace(staging, out)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--nap", action="store_true", help="download from the NAP using NAP_API_KEY")
    source.add_argument("--zip", help="publish this local GTFS ZIP")
    parser.add_argument("--base-url", required=True, help="public HTTPS address of the site")
    parser.add_argument("--out", required=True, help="output folder (deployed as the site)")
    parser.add_argument("--now", help="publication time, ISO 8601 (tests only)")
    parser.add_argument("--force", action="store_true", help="write even if already published")
    args = parser.parse_args(argv)

    base = args.base_url.rstrip("/")
    if not base.startswith("https://"):
        sys.exit("error: --base-url must be HTTPS (the app rejects anything else)")

    key = ""
    try:
        if args.nap:
            key = os.environ.get("NAP_API_KEY", "").strip()
            if not key:
                sys.exit("error: NAP_API_KEY is not set")
            fichero = os.environ.get("NAP_FICHERO_ID", "").strip()
            if fichero and not fichero.isdigit():
                sys.exit("error: NAP_FICHERO_ID must be a number")
            data, _ = download_from_nap(key, fichero_id=int(fichero) if fichero else None)
        else:
            data = open(args.zip, "rb").read()
        origin = "NAP MITRAMS · Autobús urbano de la Coruña (dataset 1376)"
        valid_from, valid_until = analyse(data)
    except Rejected as error:
        sys.exit(_redact(f"rejected: {error}. Nothing published; the current version stays online.", key))
    except DownloadError as error:
        sys.exit(_redact(f"error: {error}. Nothing published; the current version stays online.", key))
    except Exception as error:  # anything unexpected
        sys.exit(_redact(f"error: {type(error).__name__}: {error}. Nothing published.", key))

    sha = hashlib.sha256(data).hexdigest()

    # Skip when the published manifest already describes this exact file.
    if not args.force:
        try:
            current = json.loads(fetch(f"{base}/manifest.json", timeout=30, retries=()))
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
    write_site(args.out, name, data, manifest)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
