"""Exercise pickup placement and cooldowns, without a network or database."""

import json
import math
import random
import sys
import unittest
from itertools import combinations
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from server import Driver, Room, WEAPON_RESPAWN, WORLD_FILES


def pos(item):
    return item["x"], item["y"]


class ItemTests(unittest.TestCase):
    def check_layout(self, room):
        items = [*room.ground_cargo.values(), *room.weapons.values()]
        self.assertEqual(len(room.ground_cargo), 3)
        self.assertEqual(len(room.weapons), 3)
        self.assertEqual(len({room.sector(*pos(p)) for p in items}), 6)
        for a, b in combinations(items, 2):
            self.assertGreaterEqual(math.dist(pos(a), pos(b)), 160)
        for item in items:
            self.assertTrue(room.allowed(*pos(item), 12))
            for zone in room.delivery_stops:
                self.assertGreaterEqual(math.dist(pos(item), pos(zone)), 110)

    def test_all_maps(self):
        random.seed(8080)
        for filename in WORLD_FILES:
            with self.subTest(world=filename):
                world = json.loads((ROOT / filename).read_text(encoding="utf-8-sig"))
                room = Room(world)
                self.check_layout(room)
                for i, spawn in enumerate(world["spawns"]):
                    d = Driver(str(i), "Test", "p", "red", *pos(spawn), 0, 0, 0, None)
                    room.drivers[d.id] = d
                observed = set()
                for n in range(120):
                    pickup = random.choice(list(room.ground_cargo.values()))
                    truck = room.drivers[str(n % 10)]
                    truck.x, truck.y = pos(pickup)
                    truck.park()
                    room.take_cargo(truck, pickup)
                    self.assertTrue(all(math.dist(pos(c), pos(pickup)) >= 160
                                        for c in room.ground_cargo.values()))
                    self.assertIn(truck.cargo["destination"], room.delivery_stops)
                    truck.cargo = None
                    now = n * 20
                    item = list(room.weapons.values())[n % 3]
                    truck.x, truck.y = pos(item)
                    truck.park()
                    truck.weapon = "pistol"
                    room.update_car(truck, now)
                    self.assertEqual(truck.weapon, item["weapon"])
                    room.respawn_items(now + WEAPON_RESPAWN - .01)
                    self.assertNotIn(item, room.visible_weapons())
                    self.assertEqual(len(room.visible_weapons()), 2)
                    room.respawn_items(now + WEAPON_RESPAWN)
                    self.assertEqual(len(room.visible_weapons()), 3)
                    moved = room.weapons[item["id"]]
                    self.assertGreaterEqual(math.dist(pos(item), pos(moved)), 160)
                    observed.add(pos(moved))
                    self.check_layout(room)
                self.assertGreater(len(observed), 60)


if __name__ == "__main__":
    unittest.main()
