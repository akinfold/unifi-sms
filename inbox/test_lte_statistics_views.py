from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase


class LteStatisticsViewsTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("lte-staff", is_staff=True)
        self.user = get_user_model().objects.create_user("lte-user")
        self.client.force_login(self.staff)

    @patch("inbox.lte_statistics_views.initialized", return_value=True)
    def test_staff_navigation_and_page(self, initialized):
        page = self.client.get("/statistics/")
        self.assertContains(page, "LTE statistics")
        self.assertContains(page, "Traffic history")
        self.assertContains(page, 'aria-current="page"')
        with patch("inbox.views.initialized", return_value=True), patch("inbox.views.configured", return_value=True):
            self.assertContains(self.client.get("/"), 'href="/statistics/"')
        self.client.force_login(self.user)
        self.assertRedirects(self.client.get("/statistics/"), "/login/", fetch_redirect_response=False)

    def test_endpoints_require_staff(self):
        for path in ("/statistics/recent/", "/statistics/history/"):
            self.assertEqual(Client().get(path).status_code, 403)
            self.client.force_login(self.user)
            self.assertEqual(self.client.get(path).status_code, 403)

    @patch("inbox.lte_statistics.recent_payload", return_value={"points": []})
    @patch("inbox.lte_statistics.history_payload", side_effect=ValueError("Invalid date range."))
    def test_payload_and_validation(self, history, recent):
        response = self.client.get("/statistics/recent/", {"period": "7d"})
        self.assertEqual(response.json(), {"points": []})
        recent.assert_called_once_with("7d")
        self.assertIn("no-store", response["Cache-Control"])
        response = self.client.get("/statistics/history/", {"from": "bad", "group": "month"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "Invalid date range."})
        history.assert_called_once_with("bad", None, "month")
