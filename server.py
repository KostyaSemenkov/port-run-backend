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
from collections import deque
from contextlib import closing, suppress
from dataclasses import dataclass, field
from pathlib import Path

import psycopg2
from aiohttp import WSMsgType, web


CAPACITY = 10
DEFAULT_MAP = "port"
WORLD_FILES = ("world.json", "neon.json", "polar.json")
TICK = 1 / 20
INTERACTION_RADIUS = 52
GROUND_CARGO_COUNT = 3
ITEM_GAP = 175
MAX_HP = 4
SHOT_INTERVALS = {"pistol": .50, "smg": .25, "machinegun": .125}
WEAPON_LEVELS = tuple(SHOT_INTERVALS)
WEAPON_RESPAWN = 12
CAR_RESPAWN = 3
COLORS = ("#ffae46", "#7ee5d5", "#ff7196", "#78baff", "#b58cff",
          "#e8d765", "#ff8e69", "#83d66e", "#d4c7ff", "#ef85d4")
CONTROL_KEYS = ("up", "down", "left", "right", "brake", "action", "fire")
LOG = logging.getLogger("port-run")


def connect():
    dsn = os.environ.get("DATABASE_URL")
    if dsn:
        return psycopg2.connect(dsn, connect_timeout=3,
                                options="-c statement_timeout=5000 -c lock_timeout=4000")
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
    steering: float = 0.0
    mode: str = "car"
    controls: dict = field(default_factory=dict)
    cargo: dict | None = None
    paying: bool = False
    protected_until: float = 0.0
    spawn_shield_until: float = 0.0
    hp: int = MAX_HP
    weapon: str = "pistol"
    next_shot: float = 0.0
    respawn_at: float = 0.0
    hit_until: float = 0.0
    notice: str = ""
    latest: dict = field(default_factory=dict)
    updated: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self):
        self.park()

    def park(self):
        self.car_x, self.car_y, self.car_angle = self.x, self.y, self.angle

    def state(self, now):
        return {
            "id": self.id, "name": self.name, "color": self.color, "mode": self.mode,
            "x": round(self.x, 2), "y": round(self.y, 2), "angle": round(self.angle, 4),
            "speed": round(self.speed, 1), "score": self.score, "deliveries": self.deliveries,
            "carX": round(self.car_x, 2), "carY": round(self.car_y, 2), "carAngle": round(self.car_angle, 4),
            "hp": self.hp, "weapon": self.weapon, "shield": now < self.spawn_shield_until,
            "hit": now < self.hit_until, "respawnIn": max(0, math.ceil(self.respawn_at - now)),
        }

    def mission(self):
        if self.cargo is None:
            return None
        return {"phase": "dropoff", "target": self.cargo["destination"]["id"],
                "reward": self.cargo["reward"], "risky": self.cargo["risky"]}


@dataclass
class Shot:
    owner: str
    x: float
    y: float
    angle: float
    remaining: float = 480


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
                      if d.cargo and d.cargo["risky"] and not d.paying and now > d.protected_until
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
            driver.cargo = None
            driver.protected_until = now + 5
            driver.notice = "Патруль перехватил груз. Заберите новый заказ."
            self.chasing = None
            self.path.clear()
        elif not driver and not self.path:
            self.index = (self.index + 1) % len(self.loop)


class Room:
    def __init__(self, world, active_profiles=None):
        self.world = world
        self.drivers = {}
        self.pending = set()
        self.active_profiles = active_profiles if active_profiles is not None else set()
        delivery_ids = set(world["deliveryStops"])
        self.delivery_stops = [s for s in world["stops"] if s["id"] in delivery_ids]
        self.sites = self.street_sites()
        self.recent_sites = deque(maxlen=8)
        self.reset_items()
        xs, ys = world["roadsX"], world["roadsY"]
        loops = [
            [(xs[0], ys[1]), (xs[3], ys[1]), (xs[3], ys[-2]), (xs[0], ys[-2])],
            [(xs[-1], ys[-2]), (xs[2], ys[-2]), (xs[2], ys[0]), (xs[-1], ys[0])],
        ]
        self.patrols = [Patrol(f"patrol-{i+1}", loop) for i, loop in enumerate(loops)]

    def street_sites(self):
        # Stay between junctions, away from dead ends and delivery circles.
        xs, ys = self.world["roadsX"], self.world["roadsY"]
        points = {(x + offset, y) for x in xs for y in range(ys[0], ys[-1]+1, 50)
                  for offset in (-22, 22)}
        points.update((x, y + offset) for y in ys for x in range(xs[0], xs[-1]+1, 50)
                      for offset in (-22, 22))
        keep_clear = self.delivery_stops + self.world["spawns"] + self.world.get("plaques", [])
        return [(x, y) for x, y in sorted(points) if self.allowed(x, y, 32)
                and all(math.hypot(x-p["x"], y-p["y"]) >= 140 for p in keep_clear)]

    def sector(self, x, y):
        return chr(65 + x * 8 // self.world["width"]) + str(1 + y * 6 // self.world["height"])

    def new_site(self):
        occupied = [(p["x"], p["y"]) for p in (*self.ground_cargo.values(), *self.weapons.values())]
        occupied.extend(self.recent_sites)
        sectors = {self.sector(x, y) for x, y in occupied}
        for x, y in random.sample(self.sites, len(self.sites)):
            if self.sector(x, y) in sectors:
                continue
            if any(math.hypot(x-px, y-py) < ITEM_GAP for px, py in occupied):
                continue
            if any(min(math.hypot(x-d.x, y-d.y), math.hypot(x-d.car_x, y-d.car_y)) < 100
                   for d in self.drivers.values()):
                continue
            return x, y
        raise RuntimeError("No free street for a pickup")

    def reset_items(self):
        self.ground_cargo = {}
        self.weapons = {}
        self.weapon_ready_at = {}
        self.shots = []
        # Leave one starter parcel within reach, with space for the cars beside it.
        start = self.world["spawns"][0]
        angle = math.pi + random.uniform(-.75, .45)
        r = random.randint(40, INTERACTION_RADIUS - 1)
        self.add_parcel(round(start["x"] + r * math.cos(angle)), round(start["y"] + r * math.sin(angle)))
        for _ in range(GROUND_CARGO_COUNT - 1):
            self.add_parcel(*self.new_site())
        for spec in self.world["weaponSpawns"]:
            x, y = self.new_site()
            self.weapons[spec["id"]] = dict(spec, x=x, y=y)

    def add_parcel(self, x, y):
        key = uuid.uuid4().hex[:12]
        self.ground_cargo[key] = {"id": key, "x": x, "y": y, "name": "Сектор " + self.sector(x, y)}

    def respawn_items(self, now):
        for key, ready_at in list(self.weapon_ready_at.items()):
            if now >= ready_at:
                # The hidden marker still reserves its old location until moved.
                x, y = self.new_site()
                old = self.weapons[key]
                self.recent_sites.append((old["x"], old["y"]))
                self.weapons[key] = dict(old, x=x, y=y)
                del self.weapon_ready_at[key]

    def visible_weapons(self):
        return [v for k, v in self.weapons.items() if k not in self.weapon_ready_at]

    def take_cargo(self, driver, pickup):
        # Claim and refill in one event-loop turn, before any database operation.
        x, y = self.new_site()
        del self.ground_cargo[pickup["id"]]
        self.recent_sites.append((pickup["x"], pickup["y"]))
        destination = random.choice(self.delivery_stops)
        distance = math.hypot(destination["x"] - pickup["x"], destination["y"] - pickup["y"])
        risky = driver.deliveries % 2 == 1
        driver.cargo = {"destination": destination, "risky": risky,
                        "reward": (100 + 10 * round(distance / 80)) * (2 if risky else 1),
                        "job": str(uuid.uuid4())}
        self.add_parcel(x, y)

    def allowed(self, x, y, radius):
        if not (radius <= x <= self.world["width"] - radius and
                radius <= y <= self.world["height"] - radius):
            return False
        for b in self.world["buildings"]:
            if b["x"] - radius < x < b["x"] + b["w"] + radius and b["y"] - radius < y < b["y"] + b["h"] + radius:
                return False
        return True

    def move(self, d, dt):
        if not d.hp:
            return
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

        # A tap makes a small correction. Build up steering during a held turn,
        # release quickly, and never steer the old way after changing direction.
        if turn * d.steering < 0:
            d.steering = 0.0
        step = dt / (.24 if turn else .075)
        d.steering += max(-step, min(step, turn - d.steering))
        if inp.get("brake") or not forward:
            drag = 540 if inp.get("brake") else 55
            d.speed = math.copysign(max(0.0, abs(d.speed) - drag * dt), d.speed)
        else:
            # Ease off the throttle only on committed turns so a street corner
            # stays reachable without having to operate the brake separately.
            limit = 275 - 85 * max(0, 2 * abs(d.steering) - 1)
            if forward > 0 and d.speed > limit:
                d.speed = max(limit, d.speed - 230 * dt)
            else:
                d.speed = max(-110, min(limit, d.speed + forward * 200 * dt))
        if abs(d.speed) < .1:
            d.steering = 0.0
            return
        speed = abs(d.speed)
        turn_rate = (1.95 - .30 * speed / 275) * min(1.0, speed / 65)
        d.angle = (d.angle + d.steering * math.copysign(turn_rate, d.speed) * dt) % math.tau
        next_x = d.x + math.cos(d.angle) * d.speed * dt
        next_y = d.y + math.sin(d.angle) * d.speed * dt
        if self.allowed(next_x, next_y, 12):
            d.x, d.y = next_x, next_y
        elif abs(next_x - d.x) > abs(next_y - d.y) and self.allowed(next_x, d.y, 12):
            # A glancing scrape should let the driver steer away from the wall.
            d.x = next_x
            d.speed *= .9
        elif abs(next_y - d.y) > abs(next_x - d.x) and self.allowed(d.x, next_y, 12):
            d.y = next_y
            d.speed *= .9
        else:
            d.speed = 0.0
        d.park()

    async def interact(self, d):
        if not d.hp:
            return
        if d.cargo:
            target = d.cargo["destination"]
            if math.hypot(target["x"] - d.x, target["y"] - d.y) <= INTERACTION_RADIUS:
                d.paying = True
                try:
                    d.score, d.deliveries = await asyncio.to_thread(
                        pay_delivery, d.profile, d.cargo["job"], d.cargo["reward"])
                    d.cargo = None
                finally:
                    d.paying = False
                    if not d.hp:
                        d.cargo = None
                return
        else:
            pickup = min(self.ground_cargo.values(), key=lambda s: math.hypot(s["x"] - d.x, s["y"] - d.y))
            if math.hypot(pickup["x"] - d.x, pickup["y"] - d.y) <= INTERACTION_RADIUS:
                self.take_cargo(d, pickup)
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
                d.steering = 0.0
                d.x, d.y, d.mode, d.speed = x, y, "foot", 0.0
                break

    def update_car(self, d, now):
        if not d.hp:
            if now >= d.respawn_at and not d.paying:
                def clearance(spawn):
                    return min((math.hypot(other.car_x - spawn["x"], other.car_y - spawn["y"])
                                for other in self.drivers.values() if other.hp), default=0)
                spawn = max(self.world["spawns"], key=clearance)
                d.x, d.y, d.angle = spawn["x"], spawn["y"], spawn["angle"]
                d.hp, d.weapon, d.mode, d.respawn_at = MAX_HP, "pistol", "car", 0
                d.steering = 0.0
                d.speed, d.spawn_shield_until = 0, now + 2
                d.park()
            return
        if d.mode != "car":
            return
        for item in self.weapons.values():
            if (item["id"] not in self.weapon_ready_at
                    and WEAPON_LEVELS.index(item["weapon"]) > WEAPON_LEVELS.index(d.weapon)
                    and math.hypot(item["x"] - d.x, item["y"] - d.y) <= 29):
                d.weapon = item["weapon"]
                self.weapon_ready_at[item["id"]] = now + WEAPON_RESPAWN
        if d.controls.get("fire") and now >= d.next_shot:
            d.spawn_shield_until = 0
            d.next_shot = now + SHOT_INTERVALS[d.weapon]
            self.shots.append(Shot(d.id, d.x, d.y, d.angle))

    def update_shots(self, dt, now):
        active = []
        for shot in self.shots:
            distance = min(shot.remaining, 600 * dt)
            steps = max(1, math.ceil(distance / 5))
            dx = math.cos(shot.angle) * distance / steps
            dy = math.sin(shot.angle) * distance / steps
            targets = [d for d in self.drivers.values() if d.id != shot.owner and d.hp]
            for _ in range(steps):
                shot.x, shot.y = shot.x + dx, shot.y + dy
                if not self.allowed(shot.x, shot.y, 0):
                    break
                hit = next((d for d in targets if math.hypot(d.car_x - shot.x, d.car_y - shot.y) <= 13), None)
                if hit:
                    if now >= hit.spawn_shield_until:
                        hit.hp -= 1
                        hit.hit_until = now + .18
                        if not hit.hp:
                            hit.x, hit.y, hit.angle = hit.car_x, hit.car_y, hit.car_angle
                            hit.mode, hit.speed, hit.respawn_at = "wreck", 0, now + CAR_RESPAWN
                            if not hit.paying:
                                hit.cargo = None
                            hit.notice = "Машина выбыла. Новая машина появится через 3 секунды."
                    break
            else:
                shot.remaining -= distance
                if shot.remaining > 0:
                    active.append(shot)
        self.shots = active

    async def tick(self):
        last = time.monotonic()
        while True:
            await asyncio.sleep(TICK)
            now = time.monotonic()
            dt = min(now - last, .09)
            last = now
            if not self.drivers:
                continue
            self.respawn_items(now)
            for d in self.drivers.values():
                self.move(d, dt)
                self.update_car(d, now)
            self.update_shots(dt, now)
            for patrol in self.patrols:
                patrol.update(self, dt, now)
            positions = [driver.state(now) for driver in self.drivers.values()]
            patrol_positions = [patrol.state() for patrol in self.patrols]
            cargo = list(self.ground_cargo.values())
            weapons = self.visible_weapons()
            shots = [{"x": round(shot.x, 1), "y": round(shot.y, 1), "angle": shot.angle}
                     for shot in self.shots]
            for d in self.drivers.values():
                d.latest = {"type": "state", "players": positions, "patrols": patrol_positions,
                            "cargo": cargo, "weapons": weapons, "shots": shots, "mission": d.mission()}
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
            if key in self.active_profiles:
                return await reject("in_use", "Этот профиль уже в городе.")
            reservation = key
            self.pending.add(key)
            self.active_profiles.add(key)
            token, score, deliveries = await asyncio.to_thread(open_profile, token, name)
            occupied = {d.color for d in self.drivers.values()}
            slot = next(i for i, color in enumerate(COLORS) if color not in occupied)
            spawn = self.world["spawns"][slot % len(self.world["spawns"])]
            driver = Driver(uuid.uuid4().hex[:12], name, profile_key(token), COLORS[slot],
                            spawn["x"], spawn["y"], spawn["angle"], score, deliveries, ws)
            driver.spawn_shield_until = time.monotonic() + 2
            self.drivers[driver.id] = driver
            self.pending.discard(key)
            # open_profile issues a fresh key for a new or expired profile.
            self.active_profiles.discard(key)
            reservation = driver.profile
            self.active_profiles.add(reservation)
            await ws.send_json({"type": "welcome", "id": driver.id, "token": token,
                                "map": self.world["id"]})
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
            self.active_profiles.discard(reservation)
            if driver:
                self.drivers.pop(driver.id, None)
                if not self.drivers:
                    self.recent_sites.extend((p["x"], p["y"]) for p in
                                             (*self.ground_cargo.values(), *self.weapons.values()))
                    self.reset_items()
            if writer:
                writer.cancel()
                with suppress(asyncio.CancelledError):
                    await writer
        return ws


def application():
    active_profiles = set()
    rooms = {}
    for filename in WORLD_FILES:
        world = json.loads(Path(__file__).with_name(filename).read_text(encoding="utf-8-sig"))
        rooms[world["id"]] = Room(world, active_profiles)
    app = web.Application()

    def select_room(request):
        room = rooms.get(request.query.get("map", DEFAULT_MAP))
        if room is None:
            raise web.HTTPNotFound(text="Карта не найдена")
        return room

    async def health(request):
        room = select_room(request)
        try:
            await asyncio.to_thread(probe_db)
        except psycopg2.Error:
            return web.json_response({"status": "unavailable"}, status=503)
        maps = [{"id": key, "name": r.world["name"], "online": len(r.drivers), "capacity": CAPACITY}
                for key, r in rooms.items()]
        return web.json_response({"status": "ok", "online": len(room.drivers),
                                  "capacity": CAPACITY, "maps": maps})

    async def map_data(request):
        room = select_room(request)
        return web.json_response(dict(room.world, weaponSpawns=room.visible_weapons()))

    async def websocket(request):
        return await select_room(request).websocket(request)

    async def leaderboard(_request):
        try:
            return web.json_response({"leaders": await asyncio.to_thread(read_leaders)})
        except psycopg2.Error:
            return web.json_response({"error": "База данных недоступна."}, status=503)

    async def simulation(_app):
        await asyncio.to_thread(initialize_db)
        tasks = [asyncio.create_task(room.tick()) for room in rooms.values()]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def shutdown(_app):
        await asyncio.gather(*(d.ws.close(code=1001) for room in rooms.values() for d in room.drivers.values()),
                             return_exceptions=True)

    app.router.add_get("/api/health", health)
    app.router.add_get("/api/world", map_data)
    app.router.add_get("/api/leaderboard", leaderboard)
    app.router.add_get("/ws", websocket)
    app.cleanup_ctx.append(simulation)
    app.on_shutdown.append(shutdown)
    return app


if __name__ == "__main__":
    web.run_app(application(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
