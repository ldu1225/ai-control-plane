"""Former Gemini Platform service names in billing / catalog data are shown with the current name."""

import unittest

import support  # noqa: F401  (puts src on sys.path)

from controlplane.services import models


class ServiceDisplayNameTest(unittest.TestCase):
    def test_former_names_show_as_gemini_platform(self):
        for raw in ("Vertex AI", "vertex ai ", "Agent Platform", "Gemini Enterprise Agent Platform", "Gemini Platform"):
            self.assertEqual(models.display_service(raw), "Gemini Platform", raw)

    def test_other_services_and_empty_values_are_unchanged(self):
        for raw in ("BigQuery", "Gemini API", "", None):
            self.assertEqual(models.display_service(raw), raw)


if __name__ == "__main__":
    unittest.main()
