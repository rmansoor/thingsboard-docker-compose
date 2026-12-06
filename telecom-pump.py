#!/usr/bin/env python3
"""
Pump synthetic telecom telemetry into the local ThingsBoard PE sandbox.

Creates a fleet of telecom devices in three countries (AT, CZ, SK) and streams
realistic-looking data with a daily traffic curve, random drift and occasional
faults:

  cell-site   5G/4G base station (gNodeB/eNodeB): PRB load, active UEs,
              DL/UL throughput, RSRP/SINR, cabinet temperature, power, VSWR,
              mains/battery status
  fiber-cpe   FTTH router (ONT): optical RX power, WAN throughput, latency,
              packet loss, CPU, connected clients
  nbiot-meter NB-IoT smart meter: RSRP/RSRQ/SNR, coverage class (ECL),
              battery, energy reading, sends rarely

Device-side traffic goes through the device API (HTTP by default, MQTT if
paho-mqtt is installed), so it takes the same path as real devices:
transport -> Kafka -> rule engine -> Cassandra / PostgreSQL.

Standard library only for HTTP. For MQTT:  pip install paho-mqtt

Examples
  # 10 sites, 20 routers, 30 meters per country; one reading every 10 s, until Ctrl-C
  ./telecom-pump.py

  # first fill 24 hours of history (charts have data at once), then go live
  ./telecom-pump.py --backfill-hours 24

  # small load test: 100 sites per country, every 2 s, for 10 minutes, over MQTT
  ./telecom-pump.py --sites 100 --cpes 0 --meters 0 --interval 2 --duration 600 --protocol mqtt

  # inject faults more often (for alarm/rule-chain testing)
  ./telecom-pump.py --fault-rate 0.05
"""
import argparse
import json
import math
import random
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# ---------------------------------------------------------------- geography

COUNTRIES = {
    "AT": [("VIE", "Vienna", 48.2082, 16.3738), ("GRZ", "Graz", 47.0707, 15.4395),
           ("LNZ", "Linz", 48.3069, 14.2858), ("SZG", "Salzburg", 47.8095, 13.0550),
           ("INN", "Innsbruck", 47.2692, 11.4041)],
    "CZ": [("PRG", "Prague", 50.0755, 14.4378), ("BRQ", "Brno", 49.1951, 16.6068),
           ("OSR", "Ostrava", 49.8209, 18.2625), ("PLZ", "Plzen", 49.7384, 13.3736),
           ("OLO", "Olomouc", 49.5938, 17.2509)],
    "SK": [("BTS", "Bratislava", 48.1486, 17.1077), ("KSC", "Kosice", 48.7164, 21.2611),
           ("ZIL", "Zilina", 49.2231, 18.7394), ("NIT", "Nitra", 48.3069, 18.0864),
           ("BBY", "Banska Bystrica", 48.7363, 19.1462)],
}
VENDORS_RAN = ["Ericsson", "Nokia", "Huawei", "Samsung"]
VENDORS_CPE = ["Huawei", "ZTE", "Nokia", "Sagemcom", "AVM"]
VENDORS_METER = ["Landis+Gyr", "Itron", "Kamstrup", "Iskraemeco"]


def traffic_curve(ts_ms):
    """0.15 (night) .. 1.0 (evening peak), using local hour of day."""
    h = (time.localtime(ts_ms / 1000).tm_hour + time.localtime(ts_ms / 1000).tm_min / 60.0)
    # low at 04:00, peak around 20:00, smaller bump at 12:00
    base = 0.55 - 0.40 * math.cos((h - 4) / 24 * 2 * math.pi)
    lunch = 0.10 * math.exp(-((h - 12.5) ** 2) / 4)
    evening = 0.15 * math.exp(-((h - 20.5) ** 2) / 3)
    return max(0.12, min(1.0, base + lunch + evening))


def walk(v, step, lo, hi):
    return max(lo, min(hi, v + random.uniform(-step, step)))


# ---------------------------------------------------------------- device models

class Device:
    kind = ""
    interval_factor = 1  # send every N ticks

    def __init__(self, country, city, idx):
        self.country = country
        self.city_code, self.city, lat, lon = city
        self.idx = idx
        self.lat = round(lat + random.uniform(-0.08, 0.08), 6)
        self.lon = round(lon + random.uniform(-0.12, 0.12), 6)
        self.token = None
        self.fault_left = 0
        self.fault = None

    @property
    def name(self):
        return f"{self.country}-{self.city_code}-{self.prefix}-{self.idx:04d}"

    def attributes(self):
        return {"country": self.country, "city": self.city,
                "latitude": self.lat, "longitude": self.lon}

    def maybe_fault(self, rate):
        if self.fault_left > 0:
            self.fault_left -= 1
            if self.fault_left == 0:
                self.fault = None
        elif random.random() < rate:
            self.fault = random.choice(self.FAULTS)
            self.fault_left = random.randint(3, 15)


class CellSite(Device):
    kind, prefix = "cell-site", "GNB"
    FAULTS = ["mains_failure", "high_temperature", "vswr_alarm", "backhaul_degraded", "cell_down"]

    def __init__(self, *a):
        super().__init__(*a)
        self.tech = random.choice(["5G NR", "5G NR", "LTE"])
        self.band = random.choice(["n78", "n28", "B3", "B20", "B7"])
        self.vendor = random.choice(VENDORS_RAN)
        self.capacity = random.choice([300, 600, 1000, 1500])  # Mbps
        self.size = random.uniform(0.5, 1.5)
        self.temp = random.uniform(24, 32)
        self.battery = 100.0

    def attributes(self):
        return {**super().attributes(), "deviceClass": "cell-site", "technology": self.tech,
                "band": self.band, "vendor": self.vendor, "sectors": 3,
                "backhaulCapacityMbps": self.capacity, "siteId": self.name}

    def reading(self, ts):
        load = traffic_curve(ts) * self.size
        prb = max(2.0, min(99.0, load * 70 + random.gauss(0, 4)))
        ues = int(max(0, load * 400 * random.uniform(0.85, 1.15)))
        dl = round(min(self.capacity, self.capacity * prb / 100 * random.uniform(0.7, 0.95)), 1)
        ul = round(dl * random.uniform(0.08, 0.15), 1)
        sinr = round(18 - prb / 8 + random.gauss(0, 1.5), 1)
        rsrp = round(-85 - prb / 10 + random.gauss(0, 2), 1)
        self.temp = walk(self.temp, 0.3, 18, 45)
        power = round(1.8 + 2.2 * prb / 100 + random.gauss(0, 0.05), 2)
        vswr = round(random.uniform(1.1, 1.3), 2)
        mains, avail, drop = True, 100.0, round(max(0, random.gauss(0.3, 0.1)), 2)
        latency = round(random.uniform(4, 9), 1)
        if self.fault == "mains_failure":
            mains = False
            self.battery = max(0.0, self.battery - random.uniform(2, 5))
        else:
            self.battery = min(100.0, self.battery + 3)
        if self.fault == "high_temperature":
            self.temp = min(70, self.temp + random.uniform(2, 4))
        if self.fault == "vswr_alarm":
            vswr = round(random.uniform(1.8, 3.0), 2)
        if self.fault == "backhaul_degraded":
            latency = round(random.uniform(40, 150), 1)
            dl, ul = round(dl * 0.3, 1), round(ul * 0.3, 1)
        if self.fault == "cell_down" or (not mains and self.battery == 0):
            prb, ues, dl, ul, avail, power = 0.0, 0, 0.0, 0.0, 0.0, 0.3
        return {"prbUtilizationDl": round(prb, 1), "activeUes": ues,
                "throughputDlMbps": dl, "throughputUlMbps": ul,
                "avgRsrpDbm": rsrp, "avgSinrDb": sinr, "callDropRatePct": drop,
                "availabilityPct": avail, "backhaulLatencyMs": latency,
                "cabinetTempC": round(self.temp, 1), "powerKw": power, "vswr": vswr,
                "mainsPower": mains, "batteryPct": round(self.battery, 1),
                "activeAlarm": self.fault or "none"}


class FiberCpe(Device):
    kind, prefix = "fiber-cpe", "ONT"
    FAULTS = ["fiber_degraded", "los", "cpu_overload", "packet_loss"]

    def __init__(self, *a):
        super().__init__(*a)
        self.vendor = random.choice(VENDORS_CPE)
        self.plan = random.choice([300, 500, 1000])
        self.rx = random.uniform(-22, -14)
        self.uptime = random.randint(3600, 90 * 86400)

    def attributes(self):
        return {**super().attributes(), "deviceClass": "fiber-cpe", "vendor": self.vendor,
                "planMbps": self.plan, "firmware": f"V{random.randint(3,5)}.{random.randint(0,9)}.{random.randint(10,99)}",
                "subscriberId": f"SUB-{self.country}-{random.randint(100000, 999999)}"}

    def reading(self, ts):
        load = traffic_curve(ts)
        self.rx = walk(self.rx, 0.1, -27, -12)
        self.uptime += 10
        down = round(self.plan * load * random.uniform(0.02, 0.4), 1)
        r = {"opticalRxDbm": round(self.rx, 2), "opticalTxDbm": round(random.uniform(1.5, 3.5), 2),
             "wanDownMbps": down, "wanUpMbps": round(down * random.uniform(0.05, 0.3), 1),
             "latencyMs": round(random.uniform(3, 12), 1), "packetLossPct": round(max(0, random.gauss(0.02, 0.02)), 3),
             "cpuPct": round(min(100, 10 + load * 30 + random.gauss(0, 5)), 1),
             "connectedClients": int(1 + load * 10 * random.uniform(0.5, 1.2)),
             "uptimeSec": self.uptime, "online": True, "activeAlarm": self.fault or "none"}
        if self.fault == "fiber_degraded":
            r["opticalRxDbm"] = round(random.uniform(-30, -27.5), 2)
            r["packetLossPct"] = round(random.uniform(1, 5), 2)
        if self.fault == "los":
            r.update(opticalRxDbm=-40.0, wanDownMbps=0.0, wanUpMbps=0.0, online=False, connectedClients=0)
            self.uptime = 0
        if self.fault == "cpu_overload":
            r["cpuPct"] = round(random.uniform(92, 100), 1)
            r["latencyMs"] = round(random.uniform(50, 200), 1)
        if self.fault == "packet_loss":
            r["packetLossPct"] = round(random.uniform(2, 15), 2)
        return r


class NbiotMeter(Device):
    kind, prefix = "nbiot-meter", "NBM"
    interval_factor = 6  # NB-IoT devices report rarely
    FAULTS = ["poor_coverage", "battery_low", "tamper"]

    def __init__(self, *a):
        super().__init__(*a)
        self.vendor = random.choice(VENDORS_METER)
        self.rsrp = random.uniform(-115, -85)
        self.battery = random.uniform(3.4, 3.65)
        self.energy = random.uniform(1000, 20000)

    def attributes(self):
        return {**super().attributes(), "deviceClass": "nbiot-meter", "vendor": self.vendor,
                "iccid": "8943" + "".join(random.choice("0123456789") for _ in range(15)),
                "imei": "35" + "".join(random.choice("0123456789") for _ in range(13)),
                "apn": "iot.sandbox.test", "psmEnabled": True}

    def reading(self, ts):
        self.rsrp = walk(self.rsrp, 1.5, -130, -75)
        self.battery = max(2.9, self.battery - random.uniform(0, 0.0005))
        self.energy += traffic_curve(ts) * random.uniform(0.05, 0.4)
        rsrp = self.rsrp
        if self.fault == "poor_coverage":
            rsrp = random.uniform(-140, -128)
        ecl = 0 if rsrp > -105 else (1 if rsrp > -120 else 2)
        r = {"rsrpDbm": round(rsrp, 1), "rsrqDb": round(random.uniform(-15, -6), 1),
             "snrDb": round((rsrp + 130) / 4 + random.gauss(0, 1), 1), "ecl": ecl,
             "batteryV": round(self.battery, 3), "energyKwh": round(self.energy, 2),
             "txPowerDbm": 23 if ecl == 2 else (18 if ecl == 1 else 10),
             "uplinkBytes": random.randint(80, 400), "tamper": False,
             "activeAlarm": self.fault or "none"}
        if self.fault == "battery_low":
            r["batteryV"] = round(random.uniform(2.9, 3.1), 3)
        if self.fault == "tamper":
            r["tamper"] = True
        return r


# ---------------------------------------------------------------- ThingsBoard REST

class TbRest:
    def __init__(self, url, user, password):
        self.url = url.rstrip("/")
        self.token = None
        self.login(user, password)

    def _req(self, method, path, body=None, auth=True):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if auth:
            req.add_header("X-Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise RuntimeError(f"{method} {path} -> {e.code}: {e.read().decode()[:300]}")

    def login(self, user, password):
        self.token = self._req("POST", "/api/auth/login", {"username": user, "password": password}, auth=False)["token"]

    def device_token(self, dev):
        found = self._req("GET", "/api/tenant/devices?deviceName=" + urllib.parse.quote(dev.name))
        if not found:
            # "type" becomes the device profile; ThingsBoard creates the profile if it does not exist
            found = self._req("POST", "/api/device", {"name": dev.name, "type": dev.kind,
                                                      "label": f"{dev.city} {dev.kind}"})
        creds = self._req("GET", f"/api/device/{found['id']['id']}/credentials")
        return creds["credentialsId"]


# ---------------------------------------------------------------- senders

class HttpSender:
    def __init__(self, url):
        self.url = url.rstrip("/")

    def _post(self, token, kind, payload):
        req = urllib.request.Request(f"{self.url}/api/v1/{token}/{kind}",
                                     data=json.dumps(payload).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()

    def telemetry(self, dev, payload):
        self._post(dev.token, "telemetry", payload)

    def attributes(self, dev, payload):
        self._post(dev.token, "attributes", payload)

    def close(self):
        pass


class MqttSender:
    """One MQTT connection per device, as real devices do."""

    def __init__(self, host, port):
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            sys.exit("MQTT needs paho-mqtt:  pip install paho-mqtt   (or use --protocol http)")
        self.mqtt, self.host, self.port = mqtt, host, port
        self.clients, self.lock = {}, threading.Lock()

    def _client(self, dev):
        with self.lock:
            c = self.clients.get(dev.token)
        if c:
            return c
        try:
            c = self.mqtt.Client(self.mqtt.CallbackAPIVersion.VERSION2, client_id=dev.name)
        except AttributeError:  # paho-mqtt < 2.0
            c = self.mqtt.Client(client_id=dev.name)
        c.username_pw_set(dev.token)
        c.connect(self.host, self.port, keepalive=60)
        c.loop_start()
        with self.lock:
            self.clients[dev.token] = c
        return c

    def telemetry(self, dev, payload):
        self._client(dev).publish("v1/devices/me/telemetry", json.dumps(payload), qos=1).wait_for_publish(10)

    def attributes(self, dev, payload):
        self._client(dev).publish("v1/devices/me/attributes", json.dumps(payload), qos=1).wait_for_publish(10)

    def close(self):
        for c in self.clients.values():
            c.loop_stop()
            c.disconnect()


# ---------------------------------------------------------------- main

def build_fleet(args):
    rnd_state = random.getstate()
    random.seed(args.seed)  # same names and static attributes on every run
    fleet = []
    for country in args.countries:
        cities = COUNTRIES[country]
        for cls, n in ((CellSite, args.sites), (FiberCpe, args.cpes), (NbiotMeter, args.meters)):
            for i in range(1, n + 1):
                fleet.append(cls(country, cities[(i - 1) % len(cities)], i))
    static = {id(d): d.attributes() for d in fleet}
    random.setstate(rnd_state)
    return fleet, static


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://localhost", help="ThingsBoard base URL (default %(default)s)")
    p.add_argument("--user", default="tenant@thingsboard.org")
    p.add_argument("--password", default="tenant")
    p.add_argument("--countries", default="AT,CZ,SK", type=lambda s: [c.strip().upper() for c in s.split(",")])
    p.add_argument("--sites", type=int, default=10, help="cell sites per country")
    p.add_argument("--cpes", type=int, default=20, help="fiber routers per country")
    p.add_argument("--meters", type=int, default=30, help="NB-IoT meters per country")
    p.add_argument("--interval", type=float, default=10, help="seconds between readings (meters send every 6th)")
    p.add_argument("--duration", type=float, default=0, help="seconds to run; 0 = until Ctrl-C")
    p.add_argument("--backfill-hours", type=float, default=0, help="first send this many hours of history")
    p.add_argument("--backfill-step", type=float, default=300, help="seconds between historic points (default 300)")
    p.add_argument("--fault-rate", type=float, default=0.005, help="chance per reading that a fault starts")
    p.add_argument("--protocol", choices=["http", "mqtt"], default="http")
    p.add_argument("--mqtt-host", default="localhost")
    p.add_argument("--mqtt-port", type=int, default=1883)
    p.add_argument("--workers", type=int, default=16, help="parallel senders")
    p.add_argument("--seed", type=int, default=42, help="fleet seed; keep it the same to reuse devices")
    args = p.parse_args()
    for c in args.countries:
        if c not in COUNTRIES:
            sys.exit(f"Unknown country {c}; choose from {', '.join(COUNTRIES)}")

    fleet, static = build_fleet(args)
    print(f"Fleet: {len(fleet)} devices "
          f"({args.sites} sites, {args.cpes} CPEs, {args.meters} meters per country x {len(args.countries)})")

    rest = TbRest(args.url, args.user, args.password)
    sender = HttpSender(args.url) if args.protocol == "http" else MqttSender(args.mqtt_host, args.mqtt_port)
    pool = ThreadPoolExecutor(max_workers=args.workers)

    # 1. provision devices and set their static attributes
    print("Provisioning devices ...")
    def provision(d):
        d.token = rest.device_token(d)
        sender.attributes(d, static[id(d)])
    for i, _ in enumerate(pool.map(provision, fleet), 1):
        if i % 50 == 0 or i == len(fleet):
            print(f"  {i}/{len(fleet)}")

    stats = {"msgs": 0, "errors": 0}
    lock = threading.Lock()

    def send(d, payload):
        try:
            sender.telemetry(d, payload)
            with lock:
                stats["msgs"] += 1
        except Exception as e:  # keep pumping; report errors in the status line
            with lock:
                stats["errors"] += 1
                if stats["errors"] <= 5:
                    print(f"  ! {d.name}: {e}")

    # 2. optional history, sent as timestamped batches
    if args.backfill_hours > 0:
        now = int(time.time() * 1000)
        start = now - int(args.backfill_hours * 3600 * 1000)
        step = int(args.backfill_step * 1000)
        print(f"Backfilling {args.backfill_hours} h of history every {args.backfill_step:.0f} s ...")
        def backfill(d):
            batch, n = [], 0
            for ts in range(start, now, step):
                n += 1
                if n % d.interval_factor:
                    continue
                d.maybe_fault(args.fault_rate)
                batch.append({"ts": ts, "values": d.reading(ts)})
                if len(batch) == 100:
                    send(d, batch)
                    batch = []
            if batch:
                send(d, batch)
        list(pool.map(backfill, fleet))
        print(f"  done: {stats['msgs']} batches, {stats['errors']} errors")

    # 3. live stream
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    print(f"Streaming every {args.interval:g} s over {args.protocol.upper()} "
          f"(fault rate {args.fault_rate}); Ctrl-C to stop")
    t0, tick, sent_before = time.time(), 0, stats["msgs"]
    while not stop.is_set():
        tick_start = time.time()
        ts = int(tick_start * 1000)
        due = [d for d in fleet if tick % d.interval_factor == 0]
        futures = []
        for d in due:
            d.maybe_fault(args.fault_rate)
            futures.append(pool.submit(send, d, {"ts": ts, "values": d.reading(ts)}))
        for f in futures:
            f.result()
        tick += 1
        faults = sum(1 for d in fleet if d.fault)
        elapsed = time.time() - t0
        rate = (stats["msgs"] - sent_before) / elapsed if elapsed else 0
        print(f"\r  tick {tick}: sent {stats['msgs'] - sent_before} msgs ({rate:.1f}/s), "
              f"errors {stats['errors']}, devices in fault {faults}   ", end="", flush=True)
        if args.duration and elapsed >= args.duration:
            break
        stop.wait(max(0, args.interval - (time.time() - tick_start)))
    print()
    pool.shutdown(wait=True)
    sender.close()
    print(f"Stopped. Total messages {stats['msgs']}, errors {stats['errors']}")


if __name__ == "__main__":
    main()
