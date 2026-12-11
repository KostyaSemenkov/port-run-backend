import asyncio
import hashlib
import json
import logging
import math
import os
import random
import secrets
import time
import uuid
from contextlib import closing, suppress
from dataclasses import dataclass, field
from pathlib import Path

import psycopg2
from aiohttp import WSMsgType, web


CAPACITY = 10
TICK = 1 / 20
INTERACTION_RADIUS = 52
COLORS = ("#ffae46", "#7ee5d5", "#ff7196", "#78baff", "#b58cff",
          "#e8d765", "#ff8e69", "#83d66e", "#d4c7ff", "#ef85d4")
CONTROL_KEYS = ("up", "down", "left", "right", "brake", "action")
LOG = logging.getLogger("port-run")


def connect():
    return psycopg2.connect(
        dbname=os.environ.get("PGDATABASE", "portrun"),
        host=os.environ.get("PGHOST", "/var/run/postgresql"),
        user=os.environ.get("PGUSER", "postgres"),
        connect_timeout=3,
        options="-c statement_timeout=5000 -c lock_timeout=4000",
    )


def initialize_db():
    with closing(connect()) as db, db, db.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS drivers (
                profile TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                score BIGINT NOT NULL DEFAULT 0,
                deliveries BIGINT NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS receipts (
                job UUID PRIMARY KEY,
                profile TEXT NOT NULL REFERENCES drivers(profile)
            );
        """)


def profile_key(token):
    return hashlib.sha256(token.encode()).hexdigest()


def open_profile(token, name):
    with closing(connect()) as db, db, db.cursor() as cur:
        if token:
            cur.execute("UPDATE drivers SET name=%s WHERE profile=%s RETURNING score, deliveries",
                        (name, profile_key(token)))
            row = cur.fetchone()
            if row:
                return token, *row
        token = secrets.token_urlsafe(32)
        cur.execute("INSERT INTO drivers (profile, name) VALUES (%s, %s)", (profile_key(token), name))
        return token, 0, 0


def pay_delivery(profile, job, reward):
    # A retry after a lost response must not credit the same job twice.
    with closing(connect()) as db, db, db.cursor() as cur:
        cur.execute("INSERT INTO receipts (job, profile) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (job, profile))
        if cur.rowcount:
            cur.execute("UPDATE drivers SET score=score+%s, deliveries=deliveries+1 WHERE profile=%s",
                        (reward, profile))
        cur.execute("SELECT score, deliveries FROM drivers WHERE profile=%s", (profile,))
        return cur.fetchone()


def read_leaders():
    with closing(connect()) as db, db.cursor() as cur:
        cur.execute("""SELECT name, score, deliveries FROM drivers WHERE deliveries > 0
                       ORDER BY score DESC, deliveries DESC, name, profile LIMIT 10""")
        return [dict(name=name, score=score, deliveries=count) for name, score, count in cur.fetchall()]


def probe_db():
    with closing(connect()) as db, db.cursor() as cur:
        cur.execute("SELECT 1")


@dataclass
class Driver:
    id: str
    name: str
    profile: str
    color: str
    x: float
    y: float
    angle: float
    score: int
    deliveries: int
    ws: web.WebSocketResponse
    car_x: float = field(init=False)
    car_y: float = field(init=False)
    car_angle: float = field(init=False)
    speed: float = 0.0
    mode: str = "car"
    controls: dict = field(default_factory=dict)
    pickup: dict = field(default_factory=dict)
    destination: dict = field(default_factory=dict)
    phase: str = "pickup"
    reward: int = 0
    job: str = ""
    risky: bool = False
    paying: bool = False
    protected_until: float = 0.0
    notice: str = ""
    latest: dict = field(default_factory=dict)
    updated: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self):
        self.park()

    def park(self):
        self.car_x, self.car_y, self.car_angle = self.x, self.y, self.angle

    def state(self):
        return {
            "id": self.id, "name": self.name, "color": self.color, "mode": self.mode,
            "x": round(self.x, 2), "y": round(self.y, 2), "angle": round(self.angle, 4),
            "speed": round(self.speed, 1), "score": self.score, "deliveries": self.deliveries,
            "carX": round(self.car_x, 2), "carY": round(self.car_y, 2), "carAngle": round(self.car_angle, 4),
        }

    @property
    def target(self):
        return self.pickup if self.phase == "pickup" else self.destination


def street_projection(world, point):
    """Project onto a street centreline. Axis 0 is vertical, 1 is horizontal."""
    x, y = point
    street_x = min(world["roadsX"], key=lambda n: abs(n - x))
    street_y = min(world["roadsY"], key=lambda n: abs(n - y))
    if abs(street_x - x) <= abs(street_y - y):
        return (street_x, y), 0
    return (x, street_y), 1


def street_route(world, start, target):
    first, a = street_projection(world, start)
    last, b = street_projection(world, target)
    path = [first]
    if a != b:
        # Perpendicular streets meet at a single junction.
        path.append((first[0], last[1]) if a == 0 else (last[0], first[1]))
    elif first[a] != last[b]:
        # Choose a cross street that minimizes the detour between parallel roads.
        cross_streets = world["roadsY" if a == 0 else "roadsX"]
        cross = min(cross_streets, key=lambda n: abs(n - first[1-a]) + abs(n - last[1-a]))
        if a == 0:
            path.extend([(first[0], cross), (last[0], cross)])
        else:
            path.extend([(cross, first[1]), (cross, last[1])])
    path.append(last)
    if math.dist(last, target) < world["roadWidth"] / 2:
        path.append(target)
    return path


class Patrol:
    def __init__(self, identifier, route):
        self.id = identifier
        self.loop = route
        self.x, self.y = route[0]
        self.angle = 0.0
        self.index = 1
        self.path = []
        self.chasing = None
        self.plan_at = 0.0

    def state(self):
        return {"id": self.id, "x": round(self.x, 2), "y": round(self.y, 2),
                "angle": round(self.angle, 4), "chasing": self.chasing}

    def update(self, room, dt, now):
        def distance(d):
            return math.hypot(self.x - d.x, self.y - d.y)

        candidates = [d for d in room.drivers.values()
                      if d.risky and d.phase == "dropoff" and not d.paying and now > d.protected_until
                      and distance(d) < (680 if d.id == self.chasing else 420)]
        driver = min(candidates, key=distance, default=None)
        chase_id = driver.id if driver else None
        target = (driver.x, driver.y) if driver else self.loop[self.index]
        if chase_id != self.chasing or now >= self.plan_at or not self.path:
            self.path = street_route(room.world, (self.x, self.y), target)
            self.chasing = chase_id
            self.plan_at = now + (0.85 if driver else 60)

        remaining = dt * (185 if driver else 77)
        while self.path and remaining > 0:
            tx, ty = self.path[0]
            dx, dy = tx - self.x, ty - self.y
            length = math.hypot(dx, dy)
            if length > .01:
                self.angle = math.atan2(dy, dx)
            if length <= remaining:
                self.x, self.y = tx, ty
                remaining -= length
                self.path.pop(0)
            else:
                self.x += remaining * dx / length
                self.y += remaining * dy / length
                remaining = 0
        if driver and distance(driver) <= 23:
            room.assign_job(driver)
            driver.protected_until = now + 5
            driver.notice = "Патруль перехватил груз. Заберите новый заказ."
            self.chasing = None
            self.path.clear()
        elif not driver and not self.path:
            self.index = (self.index + 1) % len(self.loop)


class Room:
    def __init__(self, world):
        self.world = world
        self.drivers = {}
        self.pending = set()
        xs, ys = world["roadsX"], world["roadsY"]
        loops = [
            [(xs[0], ys[1]), (xs[3], ys[1]), (xs[3], ys[-2]), (xs[0], ys[-2])],
            [(xs[-1], ys[-2]), (xs[2], ys[-2]), (xs[2], ys[0]), (xs[-1], ys[0])],
        ]
        self.patrols = [Patrol(f"patrol-{i+1}", loop) for i, loop in enumerate(loops)]

    def assign_job(self, driver):
        # Pick an accessible first marker. Subsequent pickups start at the last delivery.
        stops = self.world["stops"]
        driver.pickup = min(stops, key=lambda s: math.hypot(s["x"] - driver.x, s["y"] - driver.y))
        other = [s for s in stops if s["id"] != driver.pickup["id"]]
        driver.destination = random.choice(other)
        distance = math.hypot(driver.destination["x"] - driver.pickup["x"],
                              driver.destination["y"] - driver.pickup["y"])
        driver.reward = 100 + 10 * round(distance / 80)
        driver.risky = driver.deliveries % 2 == 1
        if driver.risky:
            driver.reward *= 2
        driver.job = str(uuid.uuid4())
        driver.phase = "pickup"

    def allowed(self, x, y, radius):
        if not (radius <= x <= self.world["width"] - radius and
                radius <= y <= self.world["height"] - radius):
            return False
        for b in self.world["buildings"]:
            if b["x"] - radius < x < b["x"] + b["w"] + radius and b["y"] - radius < y < b["y"] + b["h"] + radius:
                return False
        return True

    def move(self, d, dt):
        inp = d.controls
        forward = int(inp.get("up", False)) - int(inp.get("down", False))
        turn = int(inp.get("right", False)) - int(inp.get("left", False))
        if d.mode == "foot":
            norm = math.hypot(turn, forward)
            d.speed = 76.0 if norm else 0.0
            if not norm:
                return
            d.angle = math.atan2(-forward, turn)
            step = d.speed * dt / norm
            if self.allowed(d.x + turn * step, d.y, 6):
                d.x += turn * step
            if self.allowed(d.x, d.y - forward * step, 6):
                d.y -= forward * step
            return

        if inp.get("brake") or not forward:
            drag = 540 if inp.get("brake") else 55
            d.speed = math.copysign(max(0.0, abs(d.speed) - drag * dt), d.speed)
        else:
            d.speed = max(-110, min(275, d.speed + forward * 200 * dt))
        if abs(d.speed) < .1:
            return
        steer = min(1.0, abs(d.speed) / 45)
        d.angle = (d.angle + turn * math.copysign(2.55 * steer, d.speed) * dt) % math.tau
        next_x = d.x + math.cos(d.angle) * d.speed * dt
        next_y = d.y + math.sin(d.angle) * d.speed * dt
        if self.allowed(next_x, next_y, 12):
            d.x, d.y = next_x, next_y
        else:
            d.speed = 0.0
        d.park()

    async def interact(self, d):
        target = d.target
        if math.hypot(target["x"] - d.x, target["y"] - d.y) <= INTERACTION_RADIUS:
            if d.phase == "pickup":
                d.phase = "dropoff"
            else:
                d.paying = True
                try:
                    d.score, d.deliveries = await asyncio.to_thread(pay_delivery, d.profile, d.job, d.reward)
                finally:
                    d.paying = False
                self.assign_job(d)
            return
        if d.mode == "foot":
            if math.hypot(d.car_x - d.x, d.car_y - d.y) <= 54:
                d.x, d.y, d.angle = d.car_x, d.car_y, d.car_angle
                d.speed = 0.0
                d.mode = "car"
            return
        # Try both doors and the front/back if parked close to a wall.
        for offset in (math.pi / 2, -math.pi / 2, math.pi, 0):
            x = d.x + 25 * math.cos(d.angle + offset)
            y = d.y + 25 * math.sin(d.angle + offset)
            if self.allowed(x, y, 6):
                d.park()
                d.x, d.y, d.mode, d.speed = x, y, "foot", 0.0
                break

    async def tick(self):
        last = time.monotonic()
        while True:
            await asyncio.sleep(TICK)
            now = time.monotonic()
            dt = min(now - last, .09)
            last = now
            for d in self.drivers.values():
                self.move(d, dt)
            for patrol in self.patrols:
                patrol.update(self, dt, now)
            positions = [driver.state() for driver in self.drivers.values()]
            patrol_positions = [patrol.state() for patrol in self.patrols]
            for d in self.drivers.values():
                d.latest = {"type": "state", "players": positions, "patrols": patrol_positions,
                            "mission": {"phase": d.phase, "target": d.target["id"],
                                        "reward": d.reward, "risky": d.risky}}
                d.updated.set()

    async def broadcast_to(self, driver):
        # A slow client drops superseded snapshots without affecting the simulation.
        try:
            while True:
                await driver.updated.wait()
                driver.updated.clear()
                if driver.notice:
                    message, driver.notice = driver.notice, ""
                    await asyncio.wait_for(driver.ws.send_json({"type": "notice", "message": message}), timeout=3)
                await asyncio.wait_for(driver.ws.send_json(driver.latest), timeout=3)
        except (ConnectionError, asyncio.TimeoutError, RuntimeError):
            await driver.ws.close()

    async def websocket(self, request):
        ws = web.WebSocketResponse(heartbeat=15, max_msg_size=2048, compress=False)
        await ws.prepare(request)
        driver = None
        writer = None
        reservation = None

        async def reject(code, message):
            await ws.send_json({"type": "error", "code": code, "message": message})
            await ws.close()
            return ws

        try:
            first = await ws.receive(timeout=8)
            if first.type != WSMsgType.TEXT:
                return await reject("join", "Нужны имя и команда входа.")
            payload = json.loads(first.data)
            if not isinstance(payload, dict) or payload.get("type") != "join":
                return await reject("join", "Ожидается вход в комнату.")
            name = payload.get("name")
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 24 or not name.strip().isprintable():
                return await reject("name", "Введите имя длиной от 1 до 24 символов.")
            name = name.strip()
            token = payload.get("token")
            if token is not None and (not isinstance(token, str) or len(token) > 180):
                return await reject("token", "Некорректный ключ профиля.")
            if len(self.drivers) + len(self.pending) >= CAPACITY:
                return await reject("full", "Все 10 мест заняты. Попробуйте позже.")
            key = profile_key(token or secrets.token_urlsafe(32))
            if key in self.pending or any(d.profile == key for d in self.drivers.values()):
                return await reject("in_use", "Этот профиль уже в городе.")
            reservation = key
            self.pending.add(key)
            token, score, deliveries = await asyncio.to_thread(open_profile, token, name)
            occupied = {d.color for d in self.drivers.values()}
            slot = next(i for i, color in enumerate(COLORS) if color not in occupied)
            spawn = self.world["spawns"][slot % len(self.world["spawns"])]
            driver = Driver(uuid.uuid4().hex[:12], name, profile_key(token), COLORS[slot],
                            spawn["x"], spawn["y"], spawn["angle"], score, deliveries, ws)
            self.assign_job(driver)
            self.drivers[driver.id] = driver
            self.pending.discard(key)
            await ws.send_json({"type": "welcome", "id": driver.id, "token": token})
            writer = asyncio.create_task(self.broadcast_to(driver))
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    break
                data = json.loads(msg.data)
                if not isinstance(data, dict) or data.get("type") != "input":
                    continue
                previous = driver.controls
                driver.controls = {k: data.get(k) is True for k in CONTROL_KEYS}
                if driver.controls["action"] and not previous.get("action"):
                    try:
                        await self.interact(driver)
                    except psycopg2.Error:
                        LOG.exception("Could not credit delivery")
                        await ws.send_json({"type": "notice", "message": "Сохранение недоступно. Повторите действие."})
        except (asyncio.TimeoutError, ValueError):
            if not ws.closed:
                await reject("request", "Не удалось принять сообщение.")
        except psycopg2.Error:
            LOG.exception("Could not load driver profile")
            await reject("database", "База данных недоступна.")
        except ConnectionError:
            pass
        finally:
            self.pending.discard(reservation)
            if driver:
                self.drivers.pop(driver.id, None)
            if writer:
                writer.cancel()
                with suppress(asyncio.CancelledError):
                    await writer
        return ws


def application():
    world = json.loads(Path(__file__).with_name("world.json").read_text(encoding="utf-8-sig"))
    room = Room(world)
    app = web.Application()

    async def health(_request):
        try:
            await asyncio.to_thread(probe_db)
        except psycopg2.Error:
            return web.json_response({"status": "unavailable"}, status=503)
        return web.json_response({"status": "ok", "online": len(room.drivers), "capacity": CAPACITY})

    async def map_data(_request):
        return web.json_response(world)

    async def leaderboard(_request):
        try:
            return web.json_response({"leaders": await asyncio.to_thread(read_leaders)})
        except psycopg2.Error:
            return web.json_response({"error": "База данных недоступна."}, status=503)

    async def simulation(_app):
        await asyncio.to_thread(initialize_db)
        task = asyncio.create_task(room.tick())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def shutdown(_app):
        await asyncio.gather(*(d.ws.close(code=1001) for d in list(room.drivers.values())),
                             return_exceptions=True)

    app.router.add_get("/api/health", health)
    app.router.add_get("/api/world", map_data)
    app.router.add_get("/api/leaderboard", leaderboard)
    app.router.add_get("/ws", room.websocket)
    app.cleanup_ctx.append(simulation)
    app.on_shutdown.append(shutdown)
    return app


if __name__ == "__main__":
    web.run_app(application(), host="0.0.0.0", port=8000)
