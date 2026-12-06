# ThingsBoard PE sandbox: session notes

Session dates: 3–4 December 2026
Folder: `~/Developer/tb-pe-sandbox`
Source material: `~/Downloads/ThingsBoard PE Sandbox Replicating the Telekom Platform.pdf` and the target-architecture screenshot (OTC eu-de, three availability zones).

---

## 0. One-command setup: `local-sandbox.sh`

Everything in sections 5 and 6 is automated by `local-sandbox.sh`. **Requirements: Docker (with compose) and bash** —
macOS, Linux, or Windows via WSL2 — and about 12–16 GB of memory for Docker. Downloading, configuration, health checks,
folder ownership and the telecom scripts run in helper containers (`python:3.13-alpine`, `alpine:3.20`), so no git, curl,
Python or sudo is needed on the host. The live data stream runs as the container `tb-telecom-pump`.

```bash
./local-sandbox.sh install     # clone + configure + pull + install + start (~10 min first time)
#   open http://localhost, activate, create the sysadmin (keep "demo tenant" ticked)
./local-sandbox.sh telecom     # 180 telecom devices + 24 h history, 12 alarm rules, Telecom NOC dashboard, live stream
./local-sandbox.sh status | start | stop | pump-stop | logs [service] | reset
```

On a new machine (any OS with Docker): copy `local-sandbox.sh`, `telecom-pump.py` and `telecom-setup.py` into an empty folder and run
`./local-sandbox.sh install` there (or set `SANDBOX_DIR`). Options: `LICENSE_KEY`, `TB_BRANCH`, `TB_HEAP` (default 2048M).

Fix found while writing it: the hand edit meant to give tb-node a bigger heap never applied, so tb-node ran with the
512 MB helper heap. The script sets 2 GB and applies it to this folder on the next `start`.

## 1. Quick reference

| What | Where | Login |
|---|---|---|
| ThingsBoard UI | http://localhost | System admin: the account you created on the activation page |
| Demo tenant | http://localhost | `tenant@thingsboard.org` / `tenant` |
| Demo customers | http://localhost | `customer@thingsboard.org` / `customer` (also customerA, customerB, customerC) |
| Grafana | http://localhost:3000 | `admin` / `foobar` (set in `basic/monitoring/grafana/config.monitoring`) |
| MQTT (devices) | `localhost:1883` | username = device access token |
| HTTP (devices) | `http://localhost/api/v1/<token>/telemetry` | token in the URL |
| CoAP (devices) | `localhost:5683/udp` | token in the URL |
| Kafka (debugging) | `localhost:9092` | none |

All ports listen on `127.0.0.1` only. The stock Kafka and Valkey images are frozen `bitnamilegacy` builds with no security fixes, so the sandbox stays off the network.

```bash
cd ~/Developer/tb-pe-sandbox
export PATH="/Applications/Docker.app/Contents/Resources/bin:$PATH"   # docker-credential-desktop
./docker-start-services.sh     # start (about 1 minute until the UI answers)
./docker-stop-services.sh      # stop and free about 9.5 GB
./telecom-pump.py              # stream telecom data (see section 6)
```

Change the Grafana password and the demo passwords if anyone else can reach this machine.

---

## 2. Target platform (from the screenshot)

**Edge:** Anti-DDoS, Elastic IP, dedicated WAF, 3 public and 3 internal load balancers, Enterprise VPN, public and private NAT gateways.

**PROD VPC, eu-de, three availability zones.** Each zone has:
- 4 CCE worker nodes running the ThingsBoard PE services, ZooKeeper, backend, NTP, DNS and the NOC gateway
- 1 DMS for Kafka broker (managed)
- 1 Cassandra node on an ECS VM

PostgreSQL and Redis across the zones:
- **Zone 1:** RDS PostgreSQL primary, DCS Redis master
- **Zone 2:** RDS PostgreSQL standby, DCS Redis standby
- **Zone 3:** RDS PostgreSQL read replica, no cache node

Docker workspaces: AT and CZ in zone 1, CZ in zone 2, SK in zone 3.

**mgmt VPC, peered with PROD:** CCE with 3 nodes, Argo CD, Grafana, Loki, Mimir, OpenBao, Semaphore UI, plus an access gateway and pipeline runners.

**Regional services:** OBS, SWR, KMS, CBR, CTS, Cloud Eye, DNS, IAM, Host Security Service and VPC endpoints.

**The PDF disagrees with the diagram on Kafka.** The PDF replaces Kafka with Redpanda, but the diagram shows managed Kafka (DMS). A sandbox that imitates the platform should use managed Kafka.

---

## 3. Cloud sandbox options and monthly cost

These prices come from memory and are rough. Allow about ±15% and check them in the provider's calculator before committing.

### Managed-service replica on AWS Frankfurt (eu-central-1)

| OTC component | AWS equivalent | Lean | Load-test ready |
|---|---|---|---|
| CCE workers | EKS + 3 workers, one per zone | 3× m6i.xlarge | 3× m6i.2xlarge |
| DMS Kafka ×3 | MSK, 3 brokers | kafka.t3.small | kafka.m7g.large |
| RDS PostgreSQL, primary + standby + replica | RDS Multi-AZ + read replica | db.t4g.medium | db.m7g.large |
| DCS Redis | ElastiCache, 2 nodes | cache.t4g.small | cache.m7g.large |
| Cassandra ×3 | 3 EC2 VMs + 200 GB gp3 each | m6i.large | m6i.xlarge |
| Workspaces AT/CZ/SK | 3 Docker VMs | t3.medium | t3.large |
| mgmt VPC | second EKS cluster + 3 nodes, VPC peering | t3.large | m6i.xlarge |
| ELB ×6, NAT ×2, VPN, WAF, EIP | ALB/NLB ×6, NAT Gateway ×2, Site-to-Site VPN, AWS WAF, Shield Standard | | |
| OBS, SWR, KMS, CBR, CTS, Cloud Eye, DNS, HSS | S3 with Object Lock, ECR, KMS, AWS Backup, CloudTrail, CloudWatch, Route 53, GuardDuty/Inspector | | |
| **Always on** | | **≈ $2,200/month** | **≈ $4,600/month** |
| **Business hours only** | | **≈ $1,330/month** | **≈ $2,700/month** |

Stopping outside business hours saves only about 40%. MSK, ElastiCache, the EKS control planes, the load balancers, NAT and VPN keep billing when stopped.

### Smaller options

| Option | Setup | Cost |
|---|---|---|
| Product only | One 2 vCPU / 8 GB VM, ThingsBoard PE as a single container with PostgreSQL | ~$25–75/month (t3.large) |
| Smallest that looks like the target | One 8 vCPU / 32 GB VM, k3d with the stock k8s scripts, hybrid database | ~$115 business hours, ~$350 always on (m6i.2xlarge) |
| PDF size A | One 12 vCPU / 48 GB VM | ~$180–490/month |
| PDF size B | Self-managed multi-node, 52 vCPU / 192 GB | ~$700–2,000/month |

Not included: Shield Advanced ($3,000/month), the restore-test Cassandra cluster (about $0.30–0.60 an hour while it runs), taxes, support plans and any OTC test environment.

---

## 4. What Kafka and Cassandra do in ThingsBoard

These findings come from the code (`application/src/main/resources/thingsboard.yml`, `dao/src/main/resources/cassandra/*.cql`) and from ThingsBoard's architecture documentation.

### Kafka: the message bus between microservices
- The queue type defaults to `in-memory` (thingsboard.yml:2143). The in-memory queue is not durable and cannot talk across nodes, so it is for development only.
- Messages are partitioned by a hash of the entity ID, so all messages from one device go to one partition, in order. Each partition is owned by one node. ZooKeeper reassigns partitions when a node fails.
- `TB_KAFKA_ACKS=all` waits for all in-sync replicas. Production needs at least 3 brokers.

| Topic | Carries |
|---|---|
| `tb_transport.api.*` | Transports checking device credentials and sessions with core |
| `tb_rule_engine.main/hp/sq` | Every telemetry message, attribute update and event, sent to the rule chains |
| `tb_core` | Device state, subscriptions, RPC, OTA |
| `*.notifications.<service>` | Messages addressed to one specific node, such as websocket updates |
| `js_eval.*` | Rule-node scripts sent to the JS executors |
| `tb_ie.*` | PE integrations (uplink and downlink) |
| `tb_cf_*`, `tb_edge*`, `tb_version_control`, `tb_housekeeper`, `tb_usage_stats`, `edqs.*` | Calculated fields, Edge, Git version control, cleanup, usage limits, entity query service |

The local sandbox has 229 topics.

### Cassandra: telemetry history only
- Hybrid mode sets `DATABASE_TS_TYPE=cassandra` (thingsboard.yml:311).
- `ts_kv_cf` holds one row per device, key and timestamp, grouped into monthly partitions (`TS_KV_PARTITIONING=MONTHS`). `TS_KV_TTL=0` keeps data forever.
- `ts_kv_partitions_cf` indexes which months hold data.
- **Latest values stay in PostgreSQL** (`ts_kv_latest`) by default.
- **PostgreSQL holds everything else:** tenants, users, devices and credentials, attributes, relations, alarms, dashboards, rule chains, PE entities and events.

### Supporting services
- **ZooKeeper:** service discovery and partition assignment.
- **Valkey/Redis:** cache. Losing it causes the restart cascade from the P1 incident.

### What this means for the sandbox
- Kafka is the part to test: message loss, queue lag and rebalancing.
- A restore needs PostgreSQL and Cassandra restored to the same point in time.

---

## 5. Local Docker sandbox

### Build
- Source: the official `github.com/thingsboard/thingsboard-pe-docker-compose`, branch `release-4.4.0.2`. It is cloned into its own folder, separate from the fork repo, as the PDF advises.
- Images: `thingsboard/tb-node:4.4.0.2` and the matching service images. They are multi-arch, so they run natively on Apple Silicon.
- Setup: `TB_SETUP=basic`. One tb-node runs core and rule engine; the transports, JS executors, web UI and report service run as separate containers.

| Container | Role |
|---|---|
| tb-monolith | Core + rule engine |
| tb-mqtt-transport, tb-http-transport, tb-coap-transport | Device protocols |
| tb-js-executor ×2 | Rule-node scripts |
| tb-web-ui, tb-web-report | UI and PDF reports |
| kafka | `bitnamilegacy/kafka:4.0`, KRaft, 1 broker |
| zookeeper | Cluster coordination |
| valkey | Cache |
| postgres:16 | Entities and latest values |
| cassandra:5.0 | Telemetry history |
| prometheus + grafana | Metrics |
| haproxy-certbot | Load balancer, like the ELBs |

### Changes from the stock files

All changes are visible with `git diff` in the sandbox folder.

| File | Change | Why |
|---|---|---|
| `.env` | `DATABASE=hybrid`; `JAVA_OPTS=-Xmx512M -Xms256M -Xss384k` | Cassandra for telemetry; small heaps for the helper services |
| `basic/docker-compose.yml` | tb-monolith heap 3 GB | Main node needs more memory |
| | JS executors 10 → 2 | Laptop |
| | SNMP, LwM2M and VC executor set to `replicas: 0` | Save about 1 GB; not needed |
| | All published ports bound to `127.0.0.1` | Unpatched images |
| `basic/docker-compose.hybrid.yml` | Cassandra `MAX_HEAP_SIZE=1536M` | Laptop |
| `kafka.env` | `KAFKA_HEAP_OPTS=-Xmx1G -Xms1G` | Laptop |
| `basic/docker-compose.kafka.yml`, `basic/docker-compose.prometheus-grafana.yml` | Ports bound to localhost | Same reason |

To turn LwM2M back on, remove its `deploy: replicas: 0` block and run `./docker-start-services.sh`.

### Install and activation
1. `./docker-create-log-folders.sh --skipChown`, then `./docker-install-tb.sh --loadDemo`. This created the PostgreSQL schema, the Cassandra keyspace and the Kafka topics.
2. PE 4.4 ships with **no default users**. Open http://localhost and activate: the license comes from the License Portal or a Development key. A second step creates the system administrator account. Leaving "Set up a demo tenant" ticked loads the demo tenant, customers and devices.
3. Without a license key, development mode is limited to 30 days of total run time. To use a key, set `TB_LICENSE_SECRET` in `tb-node.env`.

### End-to-end check
- 5 MQTT messages from a test device raised the `tb_rule_engine.main` offsets from 1 to 17.
- All 5 voltage rows appeared in Cassandra `ts_kv_cf` (partition 1796083200000).
- The latest `voltage` and `power` values appeared in PostgreSQL `ts_kv_latest`.

### Resources and troubleshooting
- **The sandbox needs about 9.5 GB of Docker memory.** With 8 GB, Cassandra was killed for lack of memory, ZooKeeper sessions timed out, HTTP posts timed out and the Docker daemon froze at about 690% CPU. Docker Desktop memory was raised to **16 GB** on 4 December 2026.
- To fit, the `pdi-portal-entitlements-*` containers were stopped. Restart them with:
  `docker start pdi-portal-entitlements-db-1 pdi-portal-entitlements-keycloak-1 pdi-portal-entitlements-portal-1 pdi-portal-entitlements-mailpit-1`
- If a command fails with `docker-credential-desktop not found`, add `/Applications/Docker.app/Contents/Resources/bin` to PATH.
- Containers use `restart: always`. After Docker restarts, run `./docker-start-services.sh` again so the `replicas: 0` settings apply.
- A login 401 right after install means activation is not finished.

---

## 6. Telecom data pump: `telecom-pump.py`

The script needs only the Python standard library. MQTT mode needs `pip install paho-mqtt`.

It sends data through the device API, so it takes the real path: transport → Kafka → rule engine → Cassandra and PostgreSQL.

### Fleet
The fleet covers 3 countries with 5 cities each:
- **AT:** Vienna, Graz, Linz, Salzburg, Innsbruck
- **CZ:** Prague, Brno, Ostrava, Plzen, Olomouc
- **SK:** Bratislava, Kosice, Zilina, Nitra, Banska Bystrica

| Profile | Name pattern | Telemetry | Faults |
|---|---|---|---|
| `cell-site` (5G/LTE gNodeB) | `AT-VIE-GNB-0001` | prbUtilizationDl, activeUes, throughputDl/UlMbps, avgRsrpDbm, avgSinrDb, callDropRatePct, availabilityPct, backhaulLatencyMs, cabinetTempC, powerKw, vswr, mainsPower, batteryPct, activeAlarm | mains_failure, high_temperature, vswr_alarm, backhaul_degraded, cell_down |
| `fiber-cpe` (FTTH ONT) | `CZ-PRG-ONT-0003` | opticalRx/TxDbm, wanDown/UpMbps, latencyMs, packetLossPct, cpuPct, connectedClients, uptimeSec, online, activeAlarm | fiber_degraded, los, cpu_overload, packet_loss |
| `nbiot-meter` (NB-IoT smart meter, reports every 6th tick) | `SK-BTS-NBM-0007` | rsrpDbm, rsrqDb, snrDb, ecl, batteryV, energyKwh, txPowerDbm, uplinkBytes, tamper, activeAlarm | poor_coverage, battery_low, tamper |

- **Attributes:** country, city, latitude, longitude and vendor, plus band/technology for cell sites, subscriberId/firmware for routers, and IMEI/ICCID/APN for meters.
- **Patterns:** traffic follows a daily curve (low around 04:00, peak around 20:00), values drift gradually, and faults last 3–15 readings.
- **Repeatable:** device names come from a fixed seed (`--seed 42`), so reruns reuse the same devices.

### Usage
```bash
./telecom-pump.py                          # default fleet: 10 sites, 20 CPEs, 30 meters per country (180 devices), every 10 s
./telecom-pump.py --backfill-hours 24      # first send 24 h of history, then stream live
./telecom-pump.py --fault-rate 0.05        # more faults, for alarm testing
./telecom-pump.py --sites 100 --cpes 0 --meters 0 --interval 2 --duration 600 --protocol mqtt   # mini load test
./telecom-pump.py --help
```

### Results
- **24 hours of history:** 360 batches, 0 errors. One cell site had 225 points per metric, and its PRB load followed the daily curve (03h 12%, 12h 72%, 19h 78%).
- **10-minute sustained run at 16 GB:** 6,480 messages at about 10.8 per second, 0 errors, API responses of 0.02–0.18 s, VM CPU about 80–120%, no ZooKeeper or out-of-memory errors.

---

## 7. Differences from the target platform

The local sandbox has:
- One instance of each component, so no failover between zones
- One Kafka broker in a container rather than managed DMS
- PostgreSQL in a container rather than RDS with a standby and replica
- No Kong, WAF, VPN or the mgmt VPC tooling (Argo CD, Loki, Mimir, OpenBao)
- A license-portal key rather than the customer's license setup

It is good for learning the product, drafting runbooks and running dependency-failure drills. It is not good for HA, zone-loss or performance evidence.

---

## 8. Suggested next steps

1. **Dashboard:** a map of sites, cell load and throughput charts, a fault list, and router and meter health.
2. **Alarm rules** on the device profiles: mainsPower = false, cabinetTempC > 50, vswr > 1.8, opticalRxDbm < −27, online = false, batteryV < 3.1.
3. **Drills from the PDF:**
   - `docker stop basic-valkey-1`: cache loss and restart cascade
   - `docker stop basic-kafka-1` while the pump runs, then start it again: check whether any readings are missing
   - `docker stop basic-cassandra-1`: charts fail, but latest values and entities keep working
4. **Cloud:** when the local build has done its job, build the lean AWS setup (section 3) or the single-VM k3d option, then the T-Cloud check.

---

## 9. Files in this folder

| File | Purpose |
|---|---|
| `SESSION-NOTES.md` | This document |
| `telecom-pump.py` | Data generator |
| `install.log` | Output of the ThingsBoard install |
| `pump-test.log` | Output of the 10-minute sustained run |
| `.test-device` | ID and token of the first test device (`sandbox-meter-1`) |
| `.env`, `*.env`, `basic/*.yml` | Deployment configuration (see section 5) |
