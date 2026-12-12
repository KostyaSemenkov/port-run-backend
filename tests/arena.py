"""Verify shared cargo and vehicle combat on an empty test server."""

import asyncio
import math
import sys
from uuid import uuid4

from aiohttp import ClientSession


async def verify(base_url):
    async with ClientSession() as http, http.ws_connect(base_url + "/ws") as left, http.ws_connect(base_url + "/ws") as right:
        async def join(socket):
            await socket.send_json({"type": "join", "name": "QA-" + uuid4().hex[:8]})
            return (await socket.receive_json(timeout=4))["id"]

        left_id, right_id = await join(left), await join(right)

        async def read_until(socket, check, timeout=6):
            async def read():
                while True:
                    packet = await socket.receive_json()
                    if packet["type"] == "state" and check(packet):
                        return packet
            return await asyncio.wait_for(read(), timeout)

        def target(state):
            return next(p for p in state["players"] if p["id"] == right_id)

        def distance(a, b):
            return math.hypot(a["x"] - b["x"], a["y"] - b["y"])

        start = await read_until(left, lambda s: len(s["players"]) == 2)
        before = {item["id"]: item for item in start["cargo"]}
        assert len(before) == 3
        driver = next(p for p in start["players"] if p["id"] == left_id)
        pickup = min(before.values(), key=lambda s: distance(s, driver))
        assert distance(pickup, driver) <= 52
        assert sorted(w["weapon"] for w in start["weapons"]) == ["machinegun", "smg", "smg"]
        assert all(p["hp"] == 4 and p["weapon"] == "pistol" for p in start["players"])
        await asyncio.gather(*(s.send_json({"type": "input", "action": True}) for s in (left, right)))
        taken = await read_until(left, lambda s: pickup["id"] not in {p["id"] for p in s["cargo"]})
        peer = await read_until(right, lambda s: s["cargo"] == taken["cargo"])
        assert peer["weapons"] == taken["weapons"]
        after = {item["id"]: item for item in taken["cargo"]}
        assert len(after) == 3 and before.keys() - after.keys() == {pickup["id"]}
        assert all(after[key] == before[key] for key in after.keys() & before.keys())
        replacement, = after.keys() - before.keys()
        assert distance(pickup, after[replacement]) >= 160
        async with http.get(base_url + "/api/world") as response:
            world = await response.json()
        zones = [s for s in world["stops"] if s["id"] in world["deliveryStops"]]
        assert all(distance(after[replacement], zone) >= 110 for zone in zones)
        assert sum(s["mission"] is not None for s in (taken, peer)) == 1

        # If the second player got the parcel first, the first player exited the car.
        unshielded = await read_until(left, lambda s: not target(s)["shield"])
        if any(p["id"] == left_id and p["mode"] == "foot" for p in unshielded["players"]):
            await left.send_json({"type": "input"})
            await left.send_json({"type": "input", "action": True})
            await read_until(left, lambda s: any(p["id"] == left_id and p["mode"] == "car"
                                                  for p in s["players"]))
        await left.send_json({"type": "input", "fire": True})
        for hp in (3, 2, 1, 0):
            snapshot = await read_until(left, lambda s: target(s)["hp"] != hp + 1)
            assert target(snapshot)["hp"] == hp
        assert target(snapshot)["mode"] == "wreck"
        assert any(p["id"] == left_id and p["hp"] == 4 for p in snapshot["players"])
        await left.send_json({"type": "input"})
        await read_until(right, lambda s: target(s)["mode"] == "wreck")
        restored = await read_until(right, lambda s: target(s)["mode"] == "car" and target(s)["shield"])
        assert target(restored)["hp"] == 4 and target(restored)["weapon"] == "pistol"
        print("PASS: common pickup race, three shared markers, three weapons, four single hits and respawn.")


if __name__ == "__main__":
    asyncio.run(verify(sys.argv[1].rstrip("/")))
