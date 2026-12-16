"""
Tests for scripts/publish_gtfs.py (standard library only, no network).

    python3 -I -m unittest discover -s tests -v

The NAP is simulated: no real request is made and no real API key is used.
Optional: set CORUNABUS_GTFS_ZIP to the GTFS bundled in the CoruñaBus app to
also check that the manifest is byte-for-byte what the app's
PublishedManifestTests expects (skipped when not set).
"""
import contextlib, hashlib, importlib.util, io, json, os, socket, sys, tempfile, unittest, zipfile
import urllib.error
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("publish_gtfs", os.path.join(HERE, "..", "scripts", "publish_gtfs.py"))
pg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pg)

KEY = "test-key-0000-not-real"
API = "https://nap.transportes.gob.es/api"
LINK = "https://nap.transportes.gob.es/descargas/gtfs_coruna.zip?sig=abc"
FICHERO_ID = 98765  # deliberately different from the dataset id 1376


def read(path, mode="rb"):
    with open(path, mode) as f:
        return f.read()


def synthetic_gtfs():
    """Tiny valid GTFS inside the A Coruña box (not real data)."""
    files = {
        "agency.txt": "agency_id,agency_name,agency_url,agency_timezone\nA,Test,https://example.org,Europe/Madrid\n",
        "routes.txt": "route_id,agency_id,route_short_name,route_type\nR1,A,1,3\n",
        "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\nS1,Uno,43.37,-8.40\nS2,Dos,43.36,-8.41\n",
        "trips.txt": "route_id,service_id,trip_id\nR1,W,T1\n",
        "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\nT1,08:00:00,08:00:00,S1,1\nT1,08:05:00,08:05:00,S2,2\n",
        "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nW,1,1,1,1,1,0,0,20270101,20271231\n",
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buffer.getvalue()


def dataset_json(files=None, dataset_id=1376):
    return {
        "conjuntoDatoId": dataset_id, "nombre": "Autobús urbano de la Coruña", "isObsolete": False,
        "ficherosDto": files if files is not None else [
            {"ficheroId": 11111, "tipoFicheroNombre": "NeTEx", "validado": True, "fechaActualizacion": "2026-12-10T08:00:00"},
            {"ficheroId": FICHERO_ID, "tipoFicheroNombre": "GTFS", "validado": True,
             "fechaActualizacion": "2026-12-03T09:00:00", "fechaHasta": "2027-12-31T00:00:00"},
        ],
    }


class FakeResponse(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): self.close()


def http_error(url, code, body=b""):
    return urllib.error.HTTPError(url, code, "error", {}, io.BytesIO(body))


class FakeNAP:
    """Routes urlopen calls; each URL has a queue of answers (bytes or exceptions)."""
    def __init__(self, routes):
        self.routes = {url: list(answers) for url, answers in routes.items()}
        self.requests = []

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.requests.append((url, request.get_header("Apikey")))
        queue = self.routes.get(url)
        if not queue:
            raise http_error(url, 404, b"not routed")
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, BaseException):
            raise answer
        return FakeResponse(answer)


def nap_routes(zip_bytes, **overrides):
    routes = {
        f"{API}/Fichero/1376": [json.dumps(dataset_json()).encode()],
        f"{API}/Fichero/downloadLink/{FICHERO_ID}": [json.dumps(LINK).encode()],
        LINK: [zip_bytes],
    }
    routes.update(overrides)
    return routes


class FileSelectionTests(unittest.TestCase):
    def test_picks_the_gtfs_file_not_the_dataset_id(self):
        chosen = pg.select_gtfs_file(dataset_json())
        self.assertEqual(chosen["ficheroId"], FICHERO_ID)
        self.assertNotEqual(chosen["ficheroId"], 1376)

    def test_newest_validated_gtfs_wins(self):
        files = [
            {"ficheroId": 1, "tipoFicheroNombre": "GTFS", "validado": True, "fechaActualizacion": "2026-01-01T00:00:00"},
            {"ficheroId": 2, "tipoFicheroNombre": "GTFS", "validado": True, "fechaActualizacion": "2026-12-01T00:00:00"},
            {"ficheroId": 3, "tipoFicheroNombre": "GTFS", "validado": False, "fechaActualizacion": "2026-12-15T00:00:00"},
        ]
        self.assertEqual(pg.select_gtfs_file(dataset_json(files))["ficheroId"], 2)

    def test_no_gtfs_file_is_rejected_with_the_types_found(self):
        with self.assertRaises(pg.Rejected) as cm:
            pg.select_gtfs_file(dataset_json([{"ficheroId": 5, "tipoFicheroNombre": "NeTEx"}]))
        self.assertIn("NeTEx", str(cm.exception))

    def test_other_dataset_is_rejected(self):
        with self.assertRaises(pg.Rejected):
            pg.select_gtfs_file(dataset_json(dataset_id=999))

    def test_dataset_is_found_in_getlist(self):
        answer = {"conjuntosDatoDto": [dataset_json(dataset_id=7), dataset_json()], "filesNum": 4}
        self.assertEqual(pg.find_dataset(answer)["conjuntoDatoId"], 1376)
        with self.assertRaises(pg.Rejected):
            pg.find_dataset({"conjuntosDatoDto": [dataset_json(dataset_id=7)]})

    def test_download_link_formats(self):
        self.assertEqual(pg.parse_download_link(json.dumps(LINK).encode()), LINK)
        self.assertEqual(pg.parse_download_link(LINK.encode()), LINK)
        for bad in (b'"http://insecure.example/x.zip"', b'{"url": 1}', b""):
            with self.assertRaises(pg.DownloadError):
                pg.parse_download_link(bad)


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        self.log = []

    def fetch(self, fake, url, **kwargs):
        with mock.patch("urllib.request.urlopen", fake):
            return pg.fetch(url, api_key=KEY, sleep=self.sleeps.append, log=self.log.append, **kwargs)

    def test_temporary_5xx_is_retried(self):
        url = f"{API}/Fichero/1376"
        fake = FakeNAP({url: [http_error(url, 500), http_error(url, 503), b"ok"]})
        self.assertEqual(self.fetch(fake, url), b"ok")
        self.assertEqual(self.sleeps, [5, 20])
        self.assertEqual(len(fake.requests), 3)

    def test_timeout_is_retried(self):
        url = f"{API}/Fichero/1376"
        fake = FakeNAP({url: [urllib.error.URLError(socket.timeout("timed out")), b"ok"]})
        self.assertEqual(self.fetch(fake, url), b"ok")
        self.assertEqual(self.sleeps, [5])

    def test_persistent_500_reports_code_and_attempts(self):
        url = f"{API}/Fichero/1376"
        fake = FakeNAP({url: [http_error(url, 500, b"Internal Server Error")]})
        with self.assertRaises(pg.DownloadError) as cm:
            self.fetch(fake, url)
        self.assertEqual(cm.exception.status, 500)
        self.assertIn("HTTP 500", str(cm.exception))
        self.assertIn("after 4 attempts", str(cm.exception))
        self.assertEqual(len(fake.requests), 4)

    def test_401_is_not_retried_and_explained(self):
        url = f"{API}/Fichero/1376"
        fake = FakeNAP({url: [http_error(url, 401, b"Api Key was not provided.")]})
        with self.assertRaises(pg.DownloadError) as cm:
            self.fetch(fake, url)
        self.assertEqual(cm.exception.status, 401)
        self.assertIn("NAP_API_KEY", str(cm.exception))
        self.assertEqual(self.sleeps, [])

    def test_404_is_not_retried(self):
        url = f"{API}/Fichero/downloadLink/1"
        with self.assertRaises(pg.DownloadError) as cm:
            self.fetch(FakeNAP({url: [http_error(url, 404)]}), url)
        self.assertEqual(cm.exception.status, 404)
        self.assertEqual(self.sleeps, [])

    def test_key_is_never_in_messages_even_if_echoed(self):
        url = f"{API}/Fichero/1376"
        fake = FakeNAP({url: [http_error(url, 500, f"bad key {KEY}".encode())]})
        with self.assertRaises(pg.DownloadError) as cm:
            self.fetch(fake, url)
        self.assertNotIn(KEY, str(cm.exception))
        self.assertTrue(all(KEY not in line for line in self.log))

    def test_key_only_sent_to_the_nap(self):
        fake = FakeNAP({f"{API}/x": [b"a"], "https://cdn.example.org/f.zip": [b"b"]})
        self.fetch(fake, f"{API}/x")
        self.fetch(fake, "https://cdn.example.org/f.zip")
        self.assertEqual(fake.requests, [(f"{API}/x", KEY), ("https://cdn.example.org/f.zip", None)])

    def test_query_string_of_links_is_not_logged(self):
        fake = FakeNAP({LINK: [http_error(LINK, 502), b"ok"]})
        self.fetch(fake, LINK)
        self.assertTrue(self.log and all("sig=" not in line for line in self.log))


class DownloadFlowTests(unittest.TestCase):
    def run_flow(self, routes, **kwargs):
        fake = FakeNAP(routes)
        with mock.patch("urllib.request.urlopen", fake):
            data, info = pg.download_from_nap(KEY, sleep=lambda s: None, log=lambda m: None, **kwargs)
        return data, info, fake

    def test_uses_dataset_then_downloadlink_never_the_obsolete_endpoint(self):
        zip_bytes = synthetic_gtfs()
        data, info, fake = self.run_flow(nap_routes(zip_bytes))
        self.assertEqual(data, zip_bytes)
        urls = [u for u, _ in fake.requests]
        self.assertEqual(urls, [f"{API}/Fichero/1376", f"{API}/Fichero/downloadLink/{FICHERO_ID}", LINK])
        self.assertFalse(any("/Fichero/download/" in u for u in urls))
        self.assertIn(str(FICHERO_ID), info)

    def test_falls_back_to_getlist_when_the_dataset_endpoint_fails(self):
        zip_bytes = synthetic_gtfs()
        routes = nap_routes(zip_bytes, **{
            f"{API}/Fichero/1376": [http_error(f"{API}/Fichero/1376", 500)],
            f"{API}/Fichero/GetList": [json.dumps({"conjuntosDatoDto": [dataset_json()]}).encode()],
        })
        data, _, fake = self.run_flow(routes)
        self.assertEqual(data, zip_bytes)
        self.assertIn(f"{API}/Fichero/GetList", [u for u, _ in fake.requests])

    def test_invalid_key_stops_without_fallback(self):
        routes = nap_routes(b"", **{f"{API}/Fichero/1376": [http_error(f"{API}/Fichero/1376", 401)]})
        with self.assertRaises(pg.DownloadError):
            self.run_flow(routes)

    def test_explicit_fichero_id_skips_discovery(self):
        zip_bytes = synthetic_gtfs()
        _, _, fake = self.run_flow(nap_routes(zip_bytes), fichero_id=FICHERO_ID)
        self.assertEqual([u for u, _ in fake.requests][0], f"{API}/Fichero/downloadLink/{FICHERO_ID}")


class MainTests(unittest.TestCase):
    """End to end through main(): nothing is written on any error."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.out = os.path.join(self.tmp, "site")

    def run_main(self, routes, extra_env=None):
        env = {"NAP_API_KEY": KEY, **(extra_env or {})}
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", FakeNAP(routes)), \
                mock.patch("time.sleep", lambda s: None), contextlib.redirect_stderr(stderr), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                pg.main(["--nap", "--base-url", "https://alisva-dot.github.io/corunabus-gtfs-updates",
                         "--out", self.out, "--now", "2026-12-16T07:00:00+01:00"])
                return 0, stderr.getvalue()
            except SystemExit as exit:
                return exit.code, stderr.getvalue()

    def test_nap_500_publishes_nothing_and_hides_the_key(self):
        url = f"{API}/Fichero/1376"
        code, log = self.run_main({url: [http_error(url, 500)], f"{API}/Fichero/GetList": [http_error(url, 500)]})
        self.assertIn("HTTP 500", str(code))
        self.assertIn("Nothing published", str(code))
        self.assertNotIn(KEY, str(code) + log)
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual([n for n in os.listdir(self.tmp)], [])  # no half-written staging folder

    def test_invalid_zip_publishes_nothing(self):
        code, _ = self.run_main(nap_routes(b"<html>not a zip</html>"))
        self.assertIn("rejected", str(code))
        self.assertFalse(os.path.exists(self.out))

    def test_successful_run_writes_the_same_manifest_format(self):
        zip_bytes = synthetic_gtfs()
        code, log = self.run_main(nap_routes(zip_bytes))
        self.assertEqual(code, 0, log)
        manifest = json.loads(read(os.path.join(self.out, "manifest.json")))
        sha = hashlib.sha256(zip_bytes).hexdigest()
        self.assertEqual(manifest, {
            "schemaVersion": 1, "feedId": "nap-1376", "version": f"20270101-20271231-{sha[:8]}",
            "publishedAt": "2026-12-16T06:00:00Z",
            "url": f"https://alisva-dot.github.io/corunabus-gtfs-updates/gtfs/gtfs_coruna-{sha[:12]}.zip",
            "sha256": sha, "size": len(zip_bytes), "validFrom": "20270101", "validUntil": "20271231",
            "source": "NAP MITRAMS · Autobús urbano de la Coruña (dataset 1376)",
        })
        self.assertEqual(read(os.path.join(self.out, "gtfs", f"gtfs_coruna-{sha[:12]}.zip")), zip_bytes)
        self.assertTrue(os.path.exists(os.path.join(self.out, ".nojekyll")))
        self.assertNotIn(KEY, log)
        for root, _, names in os.walk(self.out):
            for name in names:
                self.assertNotIn(KEY.encode(), read(os.path.join(root, name)))

    def test_missing_key(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit) as cm:
                pg.main(["--nap", "--base-url", "https://x.github.io/y", "--out", self.out])
        self.assertIn("NAP_API_KEY is not set", str(cm.exception.code))


@unittest.skipUnless(os.environ.get("CORUNABUS_GTFS_ZIP"), "set CORUNABUS_GTFS_ZIP to the app's bundled GTFS")
class AppCompatibilityTests(unittest.TestCase):
    """Same file + same time as the app's PublishedManifestTests -> identical manifest."""
    def test_matches_published_manifest_tests(self):
        out = os.path.join(tempfile.mkdtemp(), "site")
        with contextlib.redirect_stdout(io.StringIO()):
            pg.main(["--zip", os.environ["CORUNABUS_GTFS_ZIP"], "--base-url", "https://usuario.github.io/corunabus-data",
                     "--out", out, "--now", "2026-12-16T07:00:00+01:00", "--force"])
        manifest = json.loads(read(os.path.join(out, "manifest.json")))
        self.assertEqual(manifest, {
            "schemaVersion": 1, "feedId": "nap-1376", "version": "20260101-20261231-37dba9bd",
            "publishedAt": "2026-12-16T06:00:00Z",
            "url": "https://usuario.github.io/corunabus-data/gtfs/gtfs_coruna-37dba9bd1205.zip",
            "sha256": "37dba9bd120510f6630c6181a2df16da3d7949f70dd316776ade5c76a3ce22fc",
            "size": 3262719, "validFrom": "20260101", "validUntil": "20261231",
            "source": "NAP MITRAMS · Autobús urbano de la Coruña (dataset 1376)",
        })


if __name__ == "__main__":
    unittest.main()
