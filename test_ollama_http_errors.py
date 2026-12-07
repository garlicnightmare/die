import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
import urllib.error

import server


class OllamaHTTPErrorDiagnosticTests(unittest.TestCase):
    def test_http_error_body_is_logged_and_original_error_reraised(self):
        body = b'{"error":"runner failed during inference"}'
        error = urllib.error.HTTPError(
            "http://ollama/api/version",
            500,
            "Internal Server Error",
            {},
            io.BytesIO(body),
        )
        output = io.StringIO()

        with patch.object(server.urllib.request, "urlopen", side_effect=error):
            with redirect_stdout(output):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    server.ask("/api/version")

        self.assertIs(caught.exception, error)
        logged = output.getvalue()
        self.assertIn("OLLAMA_HTTP_ERROR", logged)
        self.assertIn('"status": 500', logged)
        self.assertIn("runner failed during inference", logged)

    def test_error_body_is_bounded_to_4096_bytes(self):
        body = b"x" * 5000
        error = urllib.error.HTTPError(
            "http://ollama/api/version",
            500,
            "Internal Server Error",
            {},
            io.BytesIO(body),
        )
        output = io.StringIO()

        with patch.object(server.urllib.request, "urlopen", side_effect=error):
            with redirect_stdout(output):
                with self.assertRaises(urllib.error.HTTPError):
                    server.ask("/api/version")

        logged = output.getvalue()
        self.assertIn('"body_truncated": true', logged)
        self.assertLessEqual(logged.count("x"), 4096)


if __name__ == "__main__":
    unittest.main()
