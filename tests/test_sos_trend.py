import os
import sys
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import Main


class TestSosTrendEffect(unittest.TestCase):
    def setUp(self):
        self._orig_history_60 = list(Main.history_60)
        self._orig_history = Main.history
        self._orig_counter = Main.sos_omezeni_counter
        Main.history_60 = []
        Main.history = []
        Main.sos_omezeni_counter = False

    def tearDown(self):
        Main.history_60 = self._orig_history_60
        Main.history = self._orig_history
        Main.sos_omezeni_counter = self._orig_counter

    def test_rising_trend_plays_accelerating_alert_short_effect(self):
        # Historie po 1 minutě: před 3 min 81.0 -> nyní 84.5 (stoupá)
        Main.history_60 = [78.0, 81.0, 82.2, 83.4, 84.5]

        trend, diff = Main.get_temperature_trend(current_temp=84.5)
        self.assertEqual(trend, "rising")
        self.assertAlmostEqual(diff, 3.5, places=1)

        sleeps = []
        with mock.patch.object(Main, "Sos_omezeni", return_value=True), \
             mock.patch.object(Main, "alert_short") as short_mock, \
             mock.patch.object(Main, "alert_long") as long_mock, \
             mock.patch.object(Main.time, "sleep", side_effect=sleeps.append):
            Main.Sos(84.5)

        # Efekt stoupání: série alert_short() se zkracujícími se pauzami
        self.assertEqual(short_mock.call_count, len(Main.SOS_RISING_PAUSES) + 1)
        long_mock.assert_not_called()
        self.assertEqual(tuple(sleeps), Main.SOS_RISING_PAUSES)
        # Ověříme, že pauzy přísně klesají (pípání zrychluje)
        self.assertTrue(all(sleeps[i] > sleeps[i + 1] for i in range(len(sleeps) - 1)))

    def test_falling_trend_plays_decelerating_alert_short_effect(self):
        # Historie po 1 minutě: před 3 min 88.0 -> nyní 84.0 (klesá)
        Main.history_60 = [89.0, 88.0, 86.5, 85.1, 84.0]

        trend, diff = Main.get_temperature_trend(current_temp=84.0)
        self.assertEqual(trend, "falling")
        self.assertAlmostEqual(diff, -4.0, places=1)

        sleeps = []
        with mock.patch.object(Main, "Sos_omezeni", return_value=True), \
             mock.patch.object(Main, "alert_short") as short_mock, \
             mock.patch.object(Main, "alert_long") as long_mock, \
             mock.patch.object(Main.time, "sleep", side_effect=sleeps.append):
            Main.Sos(84.0)

        # Efekt klesání: série alert_short() s prodlužujícími se pauzami
        self.assertEqual(short_mock.call_count, len(Main.SOS_FALLING_PAUSES) + 1)
        long_mock.assert_not_called()
        self.assertEqual(tuple(sleeps), Main.SOS_FALLING_PAUSES)
        # Ověříme, že pauzy přísně rostou (pípání zpomaluje)
        self.assertTrue(all(sleeps[i] < sleeps[i + 1] for i in range(len(sleeps) - 1)))

    def test_steady_or_empty_history_falls_back_to_standard_sos(self):
        Main.history_60 = [84.0, 84.0, 84.0, 84.0]

        trend, diff = Main.get_temperature_trend(current_temp=84.0)
        self.assertEqual(trend, "steady")
        self.assertEqual(diff, 0.0)

        with mock.patch.object(Main, "Sos_omezeni", return_value=True), \
             mock.patch.object(Main, "alert_short") as short_mock, \
             mock.patch.object(Main, "alert_long") as long_mock, \
             mock.patch.object(Main.time, "sleep"):
            Main.Sos(84.0)

        self.assertEqual(short_mock.call_count, 3)
        self.assertEqual(long_mock.call_count, 2)

    def test_sos_respects_rate_limit(self):
        Main.history_60 = [80.0, 81.0, 82.0, 85.0]
        with mock.patch.object(Main, "Sos_omezeni", return_value=False), \
             mock.patch.object(Main, "alert_short") as short_mock, \
             mock.patch.object(Main, "alert_long") as long_mock:
            Main.Sos(85.0)

        short_mock.assert_not_called()
        long_mock.assert_not_called()

    def test_fallback_to_main_history_when_history_60_empty(self):
        Main.history_60 = []
        Main.history = [82.0, 85.0]
        trend, diff = Main.get_temperature_trend(current_temp=85.0)
        self.assertEqual(trend, "rising")
        self.assertAlmostEqual(diff, 3.0, places=1)


if __name__ == "__main__":
    unittest.main()
