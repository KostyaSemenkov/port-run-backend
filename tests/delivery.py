"""Play a delivery on an isolated instance; rerun with --resume after a database restart."""

import argparse
import asyncio
import json
import math
import os
import time
import uuid
from pathlib import Path

from aiohttp import ClientSession


async def play(base_url, receipt, resume):
    profile = (json.loads(receipt.read_text()) if resume
               else {"name": "QA-" + uuid.uuid4().hex[:12], "token": None})
    async with ClientSession() as http, http.ws_connect(base_url + "/ws") as socket:
        await socket.send_json({"type": "join", "name": profile["name"], "token": profile["token"]})
        welcome = await socket.receive_json(timeout=5)
        assert welcome["type"] == "welcome", welcome
        if resume:
            assert profile["token"] == welcome["token"], "Profile was lost"
        profile["token"] = welcome["token"]
        ground = []

        async def state():
            nonlocal ground
            while True:
                packet = await socket.receive_json(timeout=5)
                if packet["type"] == "state":
                    ground = packet["cargo"]
                    driver = next(p for p in packet["players"] if p["id"] == welcome["id"])
                    return driver, packet["mission"]

        async def pulse():
            await socket.send_json({"type": "input", "action": True})
            await socket.send_json({"type": "input", "action": False})

        async def wait_for(check):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                driver, mission = await state()
                if check(driver, mission):
                    return driver, mission
            raise AssertionError("Expected player or mission change was not observed")

        async def walk_axis(axis, destination):
            driver, _ = await state()
            delta = destination - driver[axis]
            if abs(delta) < 6:
                return
            if axis == "x":
                key = "right" if delta > 0 else "left"
            else:
                key = "down" if delta > 0 else "up"
            await socket.send_json({"type": "input", key: True})
            deadline = time.monotonic() + abs(delta) / 55 + 4
            while time.monotonic() < deadline:
                driver, _ = await state()
                if math.copysign(1, delta) * (destination - driver[axis]) <= 4:
                    await socket.send_json({"type": "input"})
                    return
            raise AssertionError(f"Unable to walk along {axis} to {destination}")

        driver, mission = await state()
        if resume:
            assert driver["score"] == profile["score"] and driver["deliveries"] == profile["deliveries"]
        else:
            async with http.get(base_url + "/api/world") as response:
                world = await response.json()
            stops = {s["id"]: s for s in world["stops"]}
            assert mission is None and len(ground) == 3
            start = min(ground, key=lambda s: math.hypot(driver["x"] - s["x"], driver["y"] - s["y"]))
            assert math.hypot(driver["x"] - start["x"], driver["y"] - start["y"]) <= 52, (
                "Run on a freshly started server so a parcel is within reach")
            await pulse()
            _, mission = await wait_for(lambda p, m: m and m["phase"] == "dropoff")
            assert len(ground) == 3 and start["id"] not in {s["id"] for s in ground}
            reward = mission["reward"]
            target = stops[mission["target"]]
            assert target["id"] in world["deliveryStops"]
            assert all(math.hypot(s["x"] - target["x"], s["y"] - target["y"]) >= 110 for s in ground)
            # Exit and re-enter the parked vehicle, then complete a route on foot.
            for mode in ("foot", "car", "foot"):
                await pulse()
                driver, _ = await wait_for(lambda p, m: p["mode"] == mode)
            # Follow public streets between intersections and only then approach the kerb.
            nearest = lambda values, coord: min(values, key=lambda n: abs(n - coord))
            await walk_axis("x", nearest(world["roadsX"], driver["x"]))
            await walk_axis("y", nearest(world["roadsY"], target["y"]))
            await walk_axis("x", target["x"])
            await walk_axis("y", target["y"])
            await pulse()
            driver, _ = await wait_for(lambda p, m: p["deliveries"] == 1 and m is None)
            assert len(ground) == 3
            assert all(math.hypot(s["x"] - target["x"], s["y"] - target["y"]) >= 110 for s in ground)
            assert driver["score"] == reward and reward > 0
            profile.update(score=driver["score"], deliveries=driver["deliveries"])
            # Test receipt contains the bearer token; create a private file.
            with os.fdopen(os.open(receipt, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w") as out:
                json.dump(profile, out)

        async with http.get(base_url + "/api/leaderboard") as response:
            leaders = (await response.json())["leaders"]
        assert any(p["name"] == profile["name"] and p["score"] == profile["score"]
                   and p["deliveries"] == profile["deliveries"] for p in leaders)
        print("PASS: profile, reward and ranking survived restart." if resume else
              "PASS: pickup, vehicle exit/re-entry, street route, delivery reward and ranking.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--receipt", type=Path, default=Path("/tmp/port-run-delivery-test.json"))
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    asyncio.run(play(args.url.rstrip("/"), args.receipt, args.resume))
