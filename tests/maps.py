"""Verify three rooms on a freshly started, isolated server. Pass its HTTP URL."""

import asyncio
import math
import sys
from contextlib import AsyncExitStack
from uuid import uuid4

from aiohttp import ClientSession


MAPS = ("port", "neon", "polar")


def xy(point):
    return point["x"], point["y"]


def check_access(world, point):
    x, y = xy(point)
    assert 12 <= x <= world["width"] - 12 and 12 <= y <= world["height"] - 12, point
    for b in world["buildings"]:
        assert not (b["x"] - 12 < x < b["x"] + b["w"] + 12 and
                    b["y"] - 12 < y < b["y"] + b["h"] + 12), (point, b)


def check_world(world):
    width, height = world["width"], world["height"]
    for axis, limit in (("roadsX", width), ("roadsY", height)):
        roads = world[axis]
        assert roads == sorted(set(roads)) and 0 < roads[0] < roads[-1] < limit
    for b in world["buildings"]:
        assert 0 <= b["x"] < b["x"] + b["w"] <= width, b
        assert 0 <= b["y"] < b["y"] + b["h"] <= height, b
    stops, spawns, weapons = world["stops"], world["spawns"], world["weaponSpawns"]
    ids = {s["id"] for s in stops}
    deliveries = set(world["deliveryStops"])
    assert len(ids) == len(stops) and deliveries and deliveries <= ids
    assert len({xy(s) for s in stops}) == len(stops)
    assert len({xy(s) for s in spawns[:10]}) == 10
    assert sorted(s["weapon"] for s in weapons) == ["machinegun", "smg", "smg"]
    for point in stops + spawns:
        check_access(world, point)


def check_markers(world, cargo, weapons):
    deliveries = [s for s in world["stops"] if s["id"] in world["deliveryStops"]]
    assert len(cargo) == len({s["id"] for s in cargo}) == 3
    assert all(s["name"] and s["id"] not in world["deliveryStops"] for s in cargo)
    assert len(weapons) == 3
    assert {(s["id"], s["weapon"]) for s in weapons} == {
        (s["id"], s["weapon"]) for s in world["weaponSpawns"]}
    assert len({xy(s) for s in cargo + weapons}) == 6
    for point in cargo + weapons:
        check_access(world, point)
        dx = min(abs(x - point["x"]) for x in world["roadsX"])
        dy = min(abs(y - point["y"]) for y in world["roadsY"])
        assert min(dx, dy) <= world["roadWidth"] / 2, point
        assert all(math.dist(xy(point), xy(s)) >= 110 for s in deliveries), point


async def verify(base):
    async with AsyncExitStack() as stack:
        http = await stack.enter_async_context(ClientSession())

        async def get(path):
            async with http.get(base + path) as response:
                response.raise_for_status()
                return await response.json()

        async def occupancy():
            maps = (await get("/api/health"))["maps"]
            assert all(m["name"] and m["capacity"] == 10 for m in maps)
            return {m["id"]: m["online"] for m in maps}

        async def join(key=None, token=None, error=None):
            path = "/ws" if key is None else "/ws?map=" + key
            ws = await stack.enter_async_context(http.ws_connect(base + path))
            await ws.send_json({"type": "join", "name": "QA-" + uuid4().hex[:8], "token": token})
            reply = await ws.receive_json(timeout=8)
            if error:
                assert reply["type"] == "error" and reply["code"] == error, (key, reply["type"])
                await ws.close()
                return
            assert reply["type"] == "welcome" and reply["map"] == (key or "port"), key
            return ws, reply

        async def snapshot(ws, ids):
            while True:
                packet = await ws.receive_json()
                if packet["type"] == "state":
                    visible = {p["id"] for p in packet["players"]}
                    assert visible <= ids, "A player from another room is visible"
                    if visible == ids:
                        return packet

        assert await occupancy() == dict.fromkeys(MAPS, 0), "Use an empty test server"
        worlds = {}
        for key in MAPS:
            world = worlds[key] = await get("/api/world?map=" + key)
            assert world["id"] == key and world["name"]
            check_world(world)
        assert len({(tuple(w["roadsX"]), tuple(w["roadsY"])) for w in worlds.values()}) == 3
        assert (await get("/api/world"))["id"] == "port"
        for path in ("/api/world", "/ws"):
            async with http.get(base + path + "?map=unknown") as response:
                assert response.status == 404, (path, response.status)

        leaders = await get("/api/leaderboard")
        original, profile = await join()
        await join("neon", profile["token"], error="in_use")
        await original.close()
        for _ in range(20):
            if (await occupancy())["port"] == 0:
                break
            await asyncio.sleep(.05)
        moved = await join("neon", profile["token"])
        assert moved[1]["token"] == profile["token"]
        assert (await get("/api/health?map=neon"))["online"] == 1
        assert (await get("/api/health"))["online"] == 0
        groups = {"neon": [moved], "port": [await join("port")], "polar": [await join("polar")]}
        assert await occupancy() == dict.fromkeys(MAPS, 1)

        for key, group in groups.items():
            group.extend(await asyncio.gather(*(join(key) for _ in range(9))))
            await join(key, error="full")
        assert await occupancy() == dict.fromkeys(MAPS, 10)
        for key, group in groups.items():
            world = worlds[key]
            ids = {reply["id"] for _, reply in group}
            assert len(ids) == 10
            states = await asyncio.wait_for(asyncio.gather(*(snapshot(ws, ids) for ws, _ in group)), 8)
            cargo, weapons = states[0]["cargo"], states[0]["weapons"]
            check_markers(world, cargo, weapons)
            assert all(s["cargo"] == cargo and s["weapons"] == weapons for s in states)
            starts = {p["id"]: xy(p) for p in states[0]["players"]}
            assert set(starts.values()) == {xy(s) for s in world["spawns"][:10]}, key
            first = starts[group[0][1]["id"]]
            assert first == xy(world["spawns"][0])
            assert min(math.dist(first, xy(s)) for s in cargo) <= 52, key
        assert await get("/api/leaderboard") == leaders
        print("PASS: distinct maps, profile transfer, three isolated rooms of ten, shared cargo and capacity.")


if __name__ == "__main__":
    asyncio.run(verify(sys.argv[1].rstrip("/")))
