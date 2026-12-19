"""Redirect-based SSRF guard for portal connectors (no network needed)."""
import os
import unittest

os.environ.setdefault("JOBS_STORE", "memory")

from connectors.http_client import BlockedRedirect, request_with_guard


class FakeResponse:
    def __init__(self, status_code, headers=None, text=""):
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        return self.responses.pop(0)


BTEUP_URL = "https://result.bteexam.com/even/main/rollno.aspx"


class TestRedirectGuard(unittest.TestCase):
    def test_redirect_to_metadata_address_is_refused(self):
        session = FakeSession([FakeResponse(302, {"location": "http://169.254.169.254/latest/meta-data/"})])
        with self.assertRaises(BlockedRedirect):
            request_with_guard(session, "GET", BTEUP_URL, "bteup")
        # The blocked target must never be requested.
        self.assertEqual(len(session.calls), 1)

    def test_redirect_to_another_host_is_refused(self):
        session = FakeSession([FakeResponse(302, {"location": "https://evil.example/collect"})])
        with self.assertRaises(BlockedRedirect):
            request_with_guard(session, "GET", BTEUP_URL, "bteup")
        self.assertEqual(len(session.calls), 1)

    def test_redirect_within_the_allowed_host_is_followed(self):
        session = FakeSession([
            FakeResponse(302, {"location": "/even/main/rollno2.aspx"}),
            FakeResponse(200, text="ok"),
        ])
        response = request_with_guard(session, "GET", BTEUP_URL, "bteup")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([call[1] for call in session.calls],
                         [BTEUP_URL, "https://result.bteexam.com/even/main/rollno2.aspx"])

    def test_too_many_redirects_is_refused(self):
        responses = [FakeResponse(302, {"location": "/again"}) for _ in range(6)]
        session = FakeSession(responses)
        with self.assertRaises(BlockedRedirect):
            request_with_guard(session, "GET", BTEUP_URL, "bteup")


if __name__ == "__main__":
    unittest.main()
