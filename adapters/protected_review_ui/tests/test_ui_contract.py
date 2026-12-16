from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ProtectedReviewUIContract(unittest.TestCase):
    def test_standalone_dashboard_has_secure_review_surface(self):
        html = (ROOT / "index.html").read_text()
        js = (ROOT / "app.js").read_text()
        css = (ROOT / "style.css").read_text()
        self.assertIn('id="proposal-id"', html)
        self.assertIn('id="review-code"', html)
        self.assertIn("/review/session", js)
        self.assertIn("Idempotency-Key", js)
        self.assertIn("textContent", js)
        self.assertIn("aria-live", html)
        self.assertIn("@media", css)
        self.assertNotIn("localStorage", js)
        self.assertNotIn("sessionStorage", js)
        self.assertNotIn("innerHTML", js)


if __name__ == "__main__":
    unittest.main()
