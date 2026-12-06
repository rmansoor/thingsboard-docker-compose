#!/usr/bin/env python3
"""
Set up alarm rules and a NOC dashboard for the telecom fleet made by telecom-pump.py.

  1. Alarm rules (ALARM calculated fields on the device profiles cell-site,
     fiber-cpe and nbiot-meter). Each rule raises and clears itself from the
     latest telemetry, so the faults the pump injects show up as alarms.
  2. A "Telecom NOC" dashboard: map of all devices coloured by fault, live alarm
     table, one table per device class, fleet-wide cell load chart, and a
     details page per device class (row click or chart icon).

The dashboard widgets are cloned from the demo "Thermostats" dashboard, so they
match the widget versions of this ThingsBoard release.

Safe to rerun: existing rules with the same name are replaced, and the dashboard
is updated in place.

  ./telecom-setup.py                        # defaults to the demo tenant on http://localhost
  ./telecom-setup.py --user me@x --password ...
"""
import argparse
import copy
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

# ------------------------------------------------------------------ alarm rules
# (profile, alarm name, severity rules [(severity, [filters])], clear filters, details)
# filter = (key, valueType, operation, value)

ALARMS = [
    ("cell-site", "Mains Power Failure",
     [("CRITICAL", [("mainsPower", "BOOLEAN", "EQUAL", False), ("batteryPct", "NUMERIC", "LESS", 20)]),
      ("MAJOR", [("mainsPower", "BOOLEAN", "EQUAL", False)])],
     [("mainsPower", "BOOLEAN", "EQUAL", True)],
     "Site on battery, ${batteryPct}% left"),
    ("cell-site", "Cell Down",
     [("CRITICAL", [("availabilityPct", "NUMERIC", "LESS", 50)])],
     [("availabilityPct", "NUMERIC", "GREATER_OR_EQUAL", 50)],
     "Availability ${availabilityPct}%"),
    ("cell-site", "High Cabinet Temperature",
     [("MAJOR", [("cabinetTempC", "NUMERIC", "GREATER", 50)])],
     [("cabinetTempC", "NUMERIC", "LESS_OR_EQUAL", 45)],
     "Cabinet at ${cabinetTempC} °C"),
    ("cell-site", "VSWR Alarm",
     [("MINOR", [("vswr", "NUMERIC", "GREATER", 1.8)])],
     [("vswr", "NUMERIC", "LESS_OR_EQUAL", 1.5)],
     "Antenna VSWR ${vswr}"),
    ("cell-site", "Backhaul Degraded",
     [("WARNING", [("backhaulLatencyMs", "NUMERIC", "GREATER", 30)])],
     [("backhaulLatencyMs", "NUMERIC", "LESS_OR_EQUAL", 20)],
     "Backhaul latency ${backhaulLatencyMs} ms"),
    ("fiber-cpe", "Loss of Signal",
     [("CRITICAL", [("online", "BOOLEAN", "EQUAL", False)])],
     [("online", "BOOLEAN", "EQUAL", True)],
     "ONT offline, optical RX ${opticalRxDbm} dBm"),
    ("fiber-cpe", "Optical Power Low",
     [("MAJOR", [("opticalRxDbm", "NUMERIC", "LESS", -27)])],
     [("opticalRxDbm", "NUMERIC", "GREATER_OR_EQUAL", -26)],
     "Optical RX ${opticalRxDbm} dBm"),
    ("fiber-cpe", "High Packet Loss",
     [("MINOR", [("packetLossPct", "NUMERIC", "GREATER", 1)])],
     [("packetLossPct", "NUMERIC", "LESS_OR_EQUAL", 0.5)],
     "Packet loss ${packetLossPct}%"),
    ("fiber-cpe", "CPU Overload",
     [("WARNING", [("cpuPct", "NUMERIC", "GREATER", 90)])],
     [("cpuPct", "NUMERIC", "LESS_OR_EQUAL", 80)],
     "CPU ${cpuPct}%"),
    ("nbiot-meter", "Tamper Detected",
     [("CRITICAL", [("tamper", "BOOLEAN", "EQUAL", True)])],
     [("tamper", "BOOLEAN", "EQUAL", False)],
     "Meter tamper switch triggered"),
    ("nbiot-meter", "Low Battery",
     [("MAJOR", [("batteryV", "NUMERIC", "LESS", 3.1)])],
     [("batteryV", "NUMERIC", "GREATER_OR_EQUAL", 3.2)],
     "Battery ${batteryV} V"),
    ("nbiot-meter", "Poor Coverage",
     [("MINOR", [("rsrpDbm", "NUMERIC", "LESS", -125)])],
     [("rsrpDbm", "NUMERIC", "GREATER_OR_EQUAL", -120)],
     "RSRP ${rsrpDbm} dBm, coverage class ${ecl}"),
]


def condition(filters):
    return {"type": "SIMPLE", "schedule": None, "expression": {
        "type": "SIMPLE", "operation": "AND",
        "filters": [{"argument": k, "valueType": vt, "operation": None,
                     "predicates": [{"type": vt, "operation": op,
                                     "value": {"staticValue": v, "dynamicValueArgument": None}}]}
                    for k, vt, op, v in filters]}}


def alarm_config(severities, clear, details):
    keys = {f[0] for _, fs in severities for f in fs} | {f[0] for f in clear}
    keys |= {p.split("}")[0] for p in details.split("${")[1:]}
    return {
        "type": "ALARM",
        "arguments": {k: {"refEntityKey": {"key": k, "type": "TS_LATEST"}} for k in sorted(keys)},
        "createRules": {sev: {"condition": condition(fs), "alarmDetails": details, "dashboardId": None}
                        for sev, fs in severities},
        "clearRule": {"condition": condition(clear), "alarmDetails": details, "dashboardId": None},
        "propagate": False, "propagateToOwner": False, "propagateToOwnerHierarchy": False,
        "propagateToTenant": False, "propagateRelationTypes": None, "output": None,
    }


# ------------------------------------------------------------------ REST

class Tb:
    def __init__(self, url, user, password):
        self.url = url.rstrip("/")
        self.token = self.call("POST", "/api/auth/login", {"username": user, "password": password}, auth=False)["token"]

    def call(self, method, path, body=None, auth=True):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        if auth:
            req.add_header("X-Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{method} {path} -> {e.code}: {e.read().decode()[:400]}")

    def profiles(self):
        page = self.call("GET", "/api/deviceProfileInfos?pageSize=100&page=0")
        return {p["name"]: p["id"]["id"] for p in page["data"]}

    def dashboard_by_title(self, title):
        page = self.call("GET", "/api/tenant/dashboards?pageSize=100&page=0&textSearch=" + urllib.parse.quote(title))
        for d in page["data"]:
            if d["title"] == title:
                return self.call("GET", f"/api/dashboard/{d['id']['id']}")
        return None


# ------------------------------------------------------------------ dashboard

def uid():
    return str(uuid.uuid4())


def key(name, ktype="timeseries", label=None, units=None, decimals=None, color="#2196f3", extra=None):
    k = {"name": name, "type": ktype, "label": label or name, "color": color, "settings": {},
         "_hash": 0.5, "units": units, "decimals": decimals}
    if extra:
        k["settings"].update(extra)
    return k


ALARM_CELL = {"useCellStyleFunction": True, "useCellContentFunction": False, "columnWidth": "0px",
              "cellStyleFunction": "return value && value !== 'none' ? {color: '#d32f2f', fontWeight: 600} : {color: '#2e7d32'};"}
BOOL_CELL = {"useCellStyleFunction": True, "useCellContentFunction": True, "columnWidth": "0px",
             "cellContentFunction": "return '&#11044;';",
             "cellStyleFunction": "return {color: value === 'true' ? 'rgb(39,134,34)' : 'rgb(255,0,0)'};"}

CLASSES = {
    "cell-site": {
        "alias": "Cell sites", "title": "Cell sites (gNodeB / eNodeB)", "state": "site", "icon": "cell_tower",
        "table": [key("activeAlarm", label="Alarm", extra=ALARM_CELL),
                  key("mainsPower", label="Mains", extra=BOOL_CELL),
                  key("prbUtilizationDl", label="PRB load", units="%", decimals=0),
                  key("activeUes", label="Users", decimals=0),
                  key("throughputDlMbps", label="DL", units="Mbps", decimals=0),
                  key("throughputUlMbps", label="UL", units="Mbps", decimals=0),
                  key("avgSinrDb", label="SINR", units="dB", decimals=1),
                  key("backhaulLatencyMs", label="Backhaul", units="ms", decimals=0),
                  key("cabinetTempC", label="Cabinet", units="°C", decimals=1),
                  key("batteryPct", label="Battery", units="%", decimals=0),
                  key("city", "attribute", "City"), key("technology", "attribute", "Tech"),
                  key("vendor", "attribute", "Vendor")],
        "charts": [("Load and users", [("prbUtilizationDl", "PRB load %", "#1E88E5"), ("activeUes", "Active users", "#43A047")]),
                   ("Throughput (Mbps)", [("throughputDlMbps", "Downlink", "#3949AB"), ("throughputUlMbps", "Uplink", "#00ACC1")]),
                   ("Radio quality", [("avgSinrDb", "SINR dB", "#8E24AA"), ("avgRsrpDbm", "RSRP dBm", "#F4511E")]),
                   ("Site health", [("cabinetTempC", "Cabinet °C", "#E53935"), ("batteryPct", "Battery %", "#FDD835"),
                                    ("powerKw", "Power kW", "#6D4C41"), ("backhaulLatencyMs", "Backhaul ms", "#757575")])],
    },
    "fiber-cpe": {
        "alias": "Fiber CPEs", "title": "Fiber CPEs (FTTH ONT)", "state": "cpe", "icon": "router",
        "table": [key("activeAlarm", label="Alarm", extra=ALARM_CELL),
                  key("online", label="Online", extra=BOOL_CELL),
                  key("opticalRxDbm", label="Optical RX", units="dBm", decimals=1),
                  key("wanDownMbps", label="Down", units="Mbps", decimals=0),
                  key("latencyMs", label="Latency", units="ms", decimals=0),
                  key("packetLossPct", label="Loss", units="%", decimals=2),
                  key("cpuPct", label="CPU", units="%", decimals=0),
                  key("city", "attribute", "City"), key("vendor", "attribute", "Vendor")],
        "charts": [("Optical power (dBm)", [("opticalRxDbm", "RX", "#1E88E5"), ("opticalTxDbm", "TX", "#43A047")]),
                   ("WAN throughput (Mbps)", [("wanDownMbps", "Down", "#3949AB"), ("wanUpMbps", "Up", "#00ACC1")]),
                   ("Quality", [("latencyMs", "Latency ms", "#F4511E"), ("packetLossPct", "Packet loss %", "#E53935")]),
                   ("Device", [("cpuPct", "CPU %", "#8E24AA"), ("connectedClients", "Clients", "#FDD835")])],
    },
    "nbiot-meter": {
        "alias": "NB-IoT meters", "title": "NB-IoT smart meters", "state": "meter", "icon": "electric_meter",
        "table": [key("activeAlarm", label="Alarm", extra=ALARM_CELL),
                  key("rsrpDbm", label="RSRP", units="dBm", decimals=0),
                  key("ecl", label="ECL", decimals=0),
                  key("batteryV", label="Battery", units="V", decimals=2),
                  key("energyKwh", label="Energy", units="kWh", decimals=1),
                  key("city", "attribute", "City"), key("vendor", "attribute", "Vendor")],
        "charts": [("Coverage", [("rsrpDbm", "RSRP dBm", "#1E88E5"), ("snrDb", "SNR dB", "#43A047")]),
                   ("Battery (V)", [("batteryV", "Battery", "#FDD835")]),
                   ("Energy (kWh)", [("energyKwh", "Energy", "#3949AB")]),
                   ("Radio", [("ecl", "Coverage class", "#8E24AA"), ("txPowerDbm", "TX power dBm", "#F4511E")])],
    },
}


def build_dashboard(template, existing=None):
    tw = template["configuration"]["widgets"]
    by_type = {}
    for w in tw.values():
        by_type.setdefault(w["typeFullFqn"], w)
    t_table, t_alarm = by_type["system.cards.entities_table"], by_type["system.alarm_widgets.alarms_table"]
    t_chart, t_map = by_type["system.time_series_chart"], by_type["system.map"]
    grid = copy.deepcopy(template["configuration"]["states"]["default"]["layouts"]["main"]["gridSettings"])

    aliases, widgets, states = {}, {}, {}
    all_alias, sel_alias = uid(), uid()
    aliases[all_alias] = {"id": all_alias, "alias": "All telecom devices", "filter": {
        "type": "deviceType", "resolveMultiple": True, "deviceNameFilter": "", "deviceTypes": list(CLASSES)}}
    aliases[sel_alias] = {"id": sel_alias, "alias": "Selected device", "filter": {
        "type": "stateEntity", "resolveMultiple": False, "stateEntityParamName": None, "defaultStateEntity": None}}
    for prof, c in CLASSES.items():
        c["alias_id"] = uid()
        aliases[c["alias_id"]] = {"id": c["alias_id"], "alias": c["alias"], "filter": {
            "type": "deviceType", "resolveMultiple": True, "deviceNameFilter": "", "deviceTypes": [prof]}}

    def add(state_layout, w, row, col, sx, sy):
        wid = uid()
        w["id"], w["sizeX"], w["sizeY"], w["row"], w["col"] = wid, sx, sy, row, col
        widgets[wid] = w
        state_layout[wid] = {"sizeX": sx, "sizeY": sy, "row": row, "col": col, "mobileHeight": sy}

    # -- main page
    main = {}
    m = copy.deepcopy(t_map)
    mk = m["config"]["settings"]["markers"][0]
    mk["dsEntityAliasId"] = all_alias
    mk["additionalDataKeys"] = [key("activeAlarm"), key("deviceClass", "attribute"), key("city", "attribute"),
                                key("vendor", "attribute")]
    mk["markerIcon"]["icon"] = "cell_tower"
    mk["markerIcon"]["size"] = 36
    mk["markerIcon"]["color"]["colorFunction"] = (
        "if (data.activeAlarm && data.activeAlarm !== 'none') { return 'rgb(211,47,47)'; }\n"
        "if (data.deviceClass === 'cell-site') { return 'rgb(30,136,229)'; }\n"
        "if (data.deviceClass === 'fiber-cpe') { return 'rgb(67,160,71)'; }\n"
        "return 'rgb(142,36,170)';")
    mk["label"] = {"show": False, "type": "pattern", "pattern": "${entityName}", "patternFunction": None}
    mk["tooltip"].update({"type": "pattern", "tagActions": [], "pattern":
        "<b>${entityName}</b><br/>${deviceClass} · ${city}<br/>Vendor: ${vendor}<br/><b>Alarm:</b> ${activeAlarm}"})
    mk["markerClustering"]["enable"] = True
    m["config"]["title"] = "Network map — blue sites, green CPEs, purple meters, red in fault"
    m["config"]["settings"]["fitMapBounds"] = True
    add(main, m, 0, 0, 14, 8)

    a = copy.deepcopy(t_alarm)
    a["config"]["alarmSource"]["entityAliasId"] = all_alias
    a["config"]["title"] = "Active alarms"
    a["config"]["settings"]["alarmsTitle"] = "Active alarms"
    a["config"]["alarmFilterConfig"] = {"statusList": ["ACTIVE"], "severityList": [], "typeList": [],
                                        "searchPropagatedAlarms": False}
    add(main, a, 0, 14, 10, 8)

    ch = copy.deepcopy(t_chart)
    ch["config"]["datasources"] = [{"type": "entity", "name": "", "entityAliasId": CLASSES["cell-site"]["alias_id"],
                                    "dataKeys": [dict(copy.deepcopy(t_chart["config"]["datasources"][0]["dataKeys"][0]),
                                                      name="prbUtilizationDl", label="${entityName}", color="#1E88E5")]}]
    ch["config"]["title"] = "Cell load (PRB %) — all sites"
    ch["config"]["settings"]["showLegend"] = False
    ch["config"]["useDashboardTimewindow"] = True
    add(main, ch, 8, 0, 24, 6)

    row = 14
    for prof, c in CLASSES.items():
        t = copy.deepcopy(t_table)
        cfg = t["config"]
        cfg["datasources"] = [{"type": "entity", "name": None, "entityAliasId": c["alias_id"], "dataKeys": c["table"]}]
        cfg["title"] = c["title"]
        cfg["settings"]["entitiesTitle"] = c["title"]
        cfg["settings"]["defaultPageSize"] = 10
        details = {"id": uid(), "name": "Details", "icon": "show_chart", "type": "openDashboardState",
                   "targetDashboardStateId": c["state"], "setEntityId": True}
        cfg["actions"] = {"rowClick": [dict(details, id=uid())], "actionCellButton": [details]}
        add(main, t, row, 0, 24, 8)
        row += 8

    states["default"] = {"name": "Telecom NOC", "root": True,
                         "layouts": {"main": {"widgets": main, "gridSettings": grid}}}

    # -- one details page per device class
    base_key = t_chart["config"]["datasources"][0]["dataKeys"][0]
    for prof, c in CLASSES.items():
        lay = {}
        for i, (title, keys) in enumerate(c["charts"]):
            w = copy.deepcopy(t_chart)
            w["config"]["datasources"] = [{"type": "entity", "name": "", "entityAliasId": sel_alias, "dataKeys": [
                dict(copy.deepcopy(base_key), name=k, label=lbl, color=col) for k, lbl, col in keys]}]
            w["config"]["title"] = title
            w["config"]["useDashboardTimewindow"] = True
            add(lay, w, (i // 2) * 6, (i % 2) * 12, 12, 6)
        al = copy.deepcopy(t_alarm)
        al["config"]["alarmSource"]["entityAliasId"] = sel_alias
        al["config"]["title"] = "Alarm history"
        al["config"]["settings"]["alarmsTitle"] = "Alarm history"
        al["config"]["alarmFilterConfig"] = {"statusList": [], "severityList": [], "typeList": [],
                                             "searchPropagatedAlarms": False}
        add(lay, al, 12, 0, 24, 6)
        states[c["state"]] = {"name": "${entityName}", "root": False,
                              "layouts": {"main": {"widgets": lay, "gridSettings": grid}}}

    conf = copy.deepcopy(template["configuration"])
    conf.update(widgets=widgets, states=states, entityAliases=aliases, filters={})
    conf["timewindow"] = {"selectedTab": 0, "realtime": {"realtimeType": 0, "timewindowMs": 6 * 3600 * 1000,
                                                          "interval": 60000},
                          "aggregation": {"type": "AVG", "limit": 25000}}
    dash = {"title": "Telecom NOC", "configuration": conf}
    if existing:
        dash.update(id=existing["id"], version=existing.get("version"))
    return dash


# ------------------------------------------------------------------ main

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://localhost")
    p.add_argument("--user", default="tenant@thingsboard.org")
    p.add_argument("--password", default="tenant")
    p.add_argument("--template", default="Thermostats", help="demo dashboard to take widget definitions from")
    args = p.parse_args()
    tb = Tb(args.url, args.user, args.password)

    profiles = tb.profiles()
    missing = [x for x in CLASSES if x not in profiles]
    if missing:
        sys.exit(f"Device profiles {missing} not found. Run ./telecom-pump.py first.")

    print("Alarm rules")
    for prof, name, sev, clear, details in ALARMS:
        pid = profiles[prof]
        existing = tb.call("GET", f"/api/DEVICE_PROFILE/{pid}/calculatedFields?pageSize=100&page=0")["data"]
        for cf in existing:
            if cf["name"] == name:
                tb.call("DELETE", f"/api/calculatedField/{cf['id']['id']}")
        tb.call("POST", "/api/calculatedField", {
            "name": name, "type": "ALARM", "configurationVersion": 0,
            "entityId": {"entityType": "DEVICE_PROFILE", "id": pid},
            "configuration": alarm_config(sev, clear, details)})
        print(f"  {prof:12s} {name:26s} {'/'.join(s for s, _ in sev)}")

    print("Dashboard")
    template = tb.dashboard_by_title(args.template)
    if not template:
        sys.exit(f"Template dashboard '{args.template}' not found (it comes with the demo tenant).")
    existing = tb.dashboard_by_title("Telecom NOC")
    saved = tb.call("POST", "/api/dashboard", build_dashboard(template, existing))
    print(f"  {'updated' if existing else 'created'}: {args.url}/dashboards/{saved['id']['id']}")


if __name__ == "__main__":
    main()
