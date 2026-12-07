import json, os, shutil, socket, ssl, subprocess, sys, tempfile, time, unittest, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(shutil.which("openssl"), "openssl CLI not available")
class RealTlsServerTests(unittest.TestCase):
    """Launches the real run.py with TLS enabled and talks to it over HTTPS.
    The certificate is generated into a temp dir for this test only."""

    def test_https_serves_ui_with_secure_cookie(self):
        tmp = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, tmp, True)
        cert, key = os.path.join(tmp, "c.pem"), os.path.join(tmp, "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert, "-days", "1",
                        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        env = dict(os.environ, TESTAROSSA_HOST="127.0.0.1", TESTAROSSA_PORT=str(port), TESTAROSSA_ORIGIN=f"https://127.0.0.1:{port}",
                   TESTAROSSA_TLS_CERT=cert, TESTAROSSA_TLS_KEY=key, TESTAROSSA_DATA_DIR=tmp)
        env["PYTHONPATH"] = str(ROOT / "backend") + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen([sys.executable, str(ROOT / "backend" / "server.py")], env=env, cwd=str(ROOT / "backend"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def stop_server():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)

        self.addCleanup(stop_server)
        ctx = ssl.create_default_context(cafile=cert)  # verifies against the test certificate
        for _ in range(40):
            try:
                r = urllib.request.urlopen(f"https://127.0.0.1:{port}/", context=ctx, timeout=2); break
            except Exception:
                time.sleep(0.25)
        else:
            self.fail("TLS server did not come up")
        self.assertIn("Secure", r.headers["Set-Cookie"]); self.assertIn(b"Talk to Testarossa", r.read())
        with self.assertRaises(Exception):  # plain HTTP to the TLS port must not work
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2)
        sess = r.headers["Set-Cookie"].split(";")[0]
        req = urllib.request.Request(f"https://127.0.0.1:{port}/api/voice/config", headers={"Cookie": sess}, method="GET")
        cfg = json.loads(urllib.request.urlopen(req, context=ctx, timeout=3).read())
        self.assertTrue(cfg["secure_origin"])


if __name__ == "__main__":
    unittest.main()
