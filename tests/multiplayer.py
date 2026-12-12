"""Integration test for an empty test server. Pass its HTTP base URL as argv[1]."""

import asyncio
import sys
from contextlib import AsyncExitStack
from uuid import uuid4

from aiohttp import ClientSession


async def until(socket, predicate):
    async def read():
        while True:
            packet = await socket.receive_json()
            if predicate(packet):
                return packet
    return await asyncio.wait_for(read(), timeout=6)


async def verify(base_url):
    async with AsyncExitStack() as stack:
        http = await stack.enter_async_context(ClientSession())
        async def join(name, token=None):
            ws = await stack.enter_async_context(http.ws_connect(base_url + "/ws"))
            await ws.send_json({"type": "join", "name": name, "token": token})
            reply = await until(ws, lambda msg: msg["type"] in ("welcome", "error"))
            return ws, reply

        prefix = "QA-" + uuid4().hex[:4]
        connections = await asyncio.gather(*(join(f"{prefix}-{i}") for i in range(10)))
        assert all(reply["type"] == "welcome" for _, reply in connections)
        ids = {reply["id"] for _, reply in connections}
        assert len(ids) == 10
        all_visible = lambda msg: (msg["type"] == "state" and {p["id"] for p in msg["players"]} == ids)
        states = await asyncio.gather(*(until(ws, all_visible) for ws, _ in connections))
        for field in ("cargo", "weapons"):
            shared = states[0][field]
            assert len(shared) == len({item["id"] for item in shared}) == 3
            assert all(state[field] == shared for state in states)
        _, refused = await join(prefix + "-11")
        assert refused["code"] == "full", refused

        driver, identity = connections[0]
        observer = connections[1][0]
        def find_driver(state):
            return next(p for p in state["players"] if p["id"] == identity["id"])
        start = find_driver(states[0])
        await driver.send_json({"type": "input", "up": True, "down": False, "left": False,
                                "right": False, "brake": False, "action": False})
        await until(observer, lambda msg: all_visible(msg) and abs(find_driver(msg)["x"] - start["x"]) > 4)
        await driver.close()
        await until(observer, lambda msg: msg["type"] == "state" and len(msg["players"]) == 9)
        _, back = await join(prefix + "-0", identity["token"])
        assert back["type"] == "welcome" and back["token"] == identity["token"]
        print("PASS: ten players share one city, movement reaches a peer, eleventh refused, reconnect accepted.")


if __name__ == "__main__":
    asyncio.run(verify(sys.argv[1].rstrip("/")))
