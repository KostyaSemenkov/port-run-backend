"""Run with python3 tests/steering.py from the backend directory."""

import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import Driver, Room, TICK


class SteeringTests(unittest.TestCase):
    def setUp(self):
        self.room = Room({"width": 1500, "height": 1500, "buildings": [],
                          "roadsX": [100, 400, 800, 1200], "roadsY": [100, 600, 1100],
                          "deliveryStops": [], "stops": [], "weaponSpawns": [],
                          "spawns": [{"x": 400, "y": 600}]})
        self.car = Driver("1", "Test", "p", "red", 600, 600, 0, 0, 0, None)

    def drive(self, ticks, **buttons):
        self.car.controls = buttons
        for _ in range(ticks):
            self.room.move(self.car, TICK)

    def test_tap_then_release(self):
        self.car.speed = 275
        self.drive(2, up=True, right=True)
        self.drive(2, up=True)
        corrected = self.car.angle
        self.assertTrue(0 < math.degrees(corrected) < 5)
        self.drive(10, up=True)
        self.assertEqual(self.car.angle, corrected)
        self.assertEqual(self.car.speed, 275)

    def test_corner_and_change_of_direction(self):
        self.car.speed = 275
        self.drive(1, up=True, right=True)
        initial = self.car.angle
        self.drive(19, up=True, right=True)
        corner = self.car.angle
        self.assertTrue(80 < math.degrees(corner) < 100)
        self.assertLess(initial, corner / 20)
        self.assertTrue(180 < self.car.speed < 220)
        self.drive(1, up=True, left=True)
        self.assertLess(self.car.angle, corner)

    def test_stationary_and_reverse(self):
        self.drive(10, left=True)
        self.assertEqual(self.car.angle, 0)
        self.drive(5, down=True, left=True)
        self.assertTrue(0 < self.car.angle < .5)
        self.drive(10, left=True, brake=True)
        self.assertEqual(self.car.speed, 0)
        self.assertEqual(self.car.steering, 0)

    def test_glancing_contact(self):
        self.room.world["buildings"] = [{"x": 500, "y": 613, "w": 300, "h": 100}]
        self.car.speed, self.car.angle = 180, .2
        self.drive(3, up=True)
        self.assertGreater(self.car.x, 620)
        self.assertTrue(self.room.allowed(self.car.x, self.car.y, 12))

    def test_walking(self):
        self.car.mode = "foot"
        self.drive(10, left=True)
        self.assertAlmostEqual(self.car.x, 562)
        self.assertEqual(self.car.y, 600)


if __name__ == "__main__":
    unittest.main()
