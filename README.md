# Homelab dashboard

A small self-hosted status page for your homelab. Once a minute it checks every service and host, keeps 35 days of history, and notifies you when something goes down or comes back.

- **Services:** up or down, response time, uptime over 24 hours, 7 days and 30 days, and an hour-by-hour bar for the last day. Click a name to open the service. Click **History** for its response-time chart.
- **Hosts:** CPU, memory, disk and CPU temperature per machine, with history charts. Switches, APs and firewalls can be ping-only.
- **Three agent versions:** one for VMs and containers, one for bare-metal machines (adds drive health through SMART, drive temperatures, and ZFS and RAID health), and one for Proxmox hosts (adds every VM and container on the node, Proxmox storage and cluster quorum).
- **On a VPS, with a probe at home:** the page can run on a VPS while a probe in your home network does the LAN checks and reports to it. The probe only connects out, so you don't need to open any ports at home.
- **Power:** watts per machine without extra hardware (see "Power per machine"), or from Shelly, Tasmota or Home Assistant smart plugs, and load, battery and runtime from a UPS through NUT.
- **Alerts:** ntfy (phone push), Discord DMs from your own bot, Discord or Slack channels, Gotify, Telegram, email or any webhook. It alerts on down and recovered, disk over a limit, CPU too hot, UPS on battery and UPS battery low. One failed check is treated as a blip. Two in a row count as down, and you can change that.
- **The planner is built in:** the Homelab planner runs at `/planner` and saves your plan on the server. "From your plan" in the editor adds its gear and services with one click. `import_plan.py` still turns a planner export into a starting config file.

It's plain Python 3.11+ with no extra packages, so it runs on a Pi.

```
agent/       the metrics agent for each Linux host (port 9101): vm, baremetal or proxmox
  agent.py     one file, no dependencies
  install.sh   installs or updates it as a systemd service
dashboard/   the dashboard. At home it runs as the full dashboard or as the home probe
  collector.py         checks, history (SQLite), alerts, web page and API
  web/index.html       the page
  web/planner.html     the Homelab planner, saved on the server
  web/status.html      the public status page
  import_plan.py       planner export -> config.toml
  config.example.toml  every option, explained
  Dockerfile, docker-compose.yml
vps/         compose file, Caddyfile and example config for running the page on a VPS
```

## Get only what each machine needs

Each machine only needs its own part of the repo. Git's sparse checkout fetches just those folders:

| Machine | Folders it needs |
|---|---|
| Proxmox host, or any Linux box that only runs the agent | `agent` |
| Home dashboard or home probe | `dashboard agent` |
| VPS | `dashboard agent vps` |

For example, on the Proxmox host:

```sh
git clone --filter=blob:none --sparse https://github.com/AreaMonster/homelab_status.git
cd homelab_status
git sparse-checkout set agent
sudo sh agent/install.sh proxmox
```

On the VPS, use `git sparse-checkout set dashboard agent vps` instead. The dashboard's Docker image bundles the one-file agent, which is why `agent` is in both of the dashboard lists.

**To update** a machine, run `git pull` in the repo and then:
- On an agent machine, re-run its install command, for example `sudo sh agent/install.sh proxmox`. That replaces the agent and restarts it.
- On a dashboard or the VPS, run `docker compose up -d --build` in `dashboard/` or `vps/`.

Your `config.toml` and `data/` are never committed (see `.gitignore`), so `git pull` doesn't touch them.

The repo is public, so any machine can clone it without a key. Your settings and tokens only ever live in each machine's own `config.toml`, which git ignores.

## Set it up

**1. Pick the machine that runs the dashboard.** Anything that's always on: a Pi, an LXC or VM on Proxmox, or the NAS. Docker is easiest.

**2. Make a config.** Work in the `dashboard` folder. Either copy the example:

```sh
cd dashboard
cp config.example.toml config.toml
```

or start from your plan. In the planner, open **Import / export**, press **Copy JSON**, and save it as `plan.json`. Then run:

```sh
python3 import_plan.py plan.json > config.toml
```

The import adds your owned hosts and services and leaves out planned and wishlist gear. Check the result: it guesses HTTPS for ports 443 and 8006, and a plain port check for things like SSH and DNS.

**3. Start the dashboard.**

```sh
docker compose up -d --build
```

Run it from `dashboard/`. Then open `http://<that-machine>:8088`. Without Docker, run `python3 collector.py --config config.toml`. You also need `ping` installed for ping checks.

**4. Install the agent on each Linux host.** Get the `agent` folder onto the machine (see "Get only what each machine needs" above). Then, from the repo folder, run `sudo sh agent/install.sh <version>` with the version that fits the machine:

| Machine | Command | What you get |
|---|---|---|
| Proxmox node | `sudo sh install.sh proxmox` | Everything from bare metal, plus each VM and container (running or stopped, CPU, memory), Proxmox storage such as LVM-thin, Ceph and PBS, and cluster quorum. You're alerted when a running guest stops. |
| Any other physical machine | `sudo sh install.sh baremetal` | CPU, memory, disks and load, plus CPU and drive temperatures, SMART health per drive, and ZFS pool and mdadm RAID health. You're alerted on a failing drive, a degraded pool or a hot drive. |
| VM or LXC container | `sudo sh install.sh vm` | CPU, memory, disks, load and uptime. No temperatures, since a VM's sensors aren't real. |

Leave the version out (`sudo sh install.sh`) and it works out which one fits. Proxmox and bare metal run as root, which SMART and `pvesh` need, and the installer adds `smartmontools` if it's missing. The VM version runs as an unprivileged throwaway user. Each version serves `http://<host>:9101/metrics.json`. Point the host's `agent =` line in config.toml at it. The machine running the dashboard can skip the agent and use `local = true` instead.

- **Proxmox:** install the proxmox version on each node itself, not inside a VM. For the VMs, install the vm version inside the ones you want details on. The node's own card already shows each VM's CPU and memory.
- **TrueNAS SCALE:** the system is read-only, so run the agent as a custom app instead. Use the `python:3.13-slim` image, mount `/` read-only at `/host`, set `HOST_ROOT=/host`, and run `python3 /host/<path-to>/agent.py --profile baremetal`. Inside a container it reports usage and temperatures but not SMART, which TrueNAS checks itself. If that's more fuss than it's worth, an HTTPS check on the web UI plus a ping still tells you the NAS is alive.
- **Already run Prometheus node_exporter?** Use `exporter = "http://<ip>:9100/metrics"` and skip the agent.

**5. Turn on alerts.** The quickest is ntfy. Install the ntfy app on your phone, subscribe to a long random topic name, and put `ntfy_url = "https://ntfy.sh/<that-topic>"` under `[alerts]`. Then test it:

```sh
docker compose exec homelab-dash python3 collector.py --test-alert
```

## Dashboard on a VPS, with a probe at home

In this setup, the page runs on your VPS so you can open it from anywhere. A **probe** runs on any always-on machine at home, checks everything on your LAN (pings, ports, web UIs, agents, UPS, plugs), and sends the results to the VPS once a minute. The probe only makes outgoing HTTPS requests, so there's no port forwarding, no VPN and no Cloudflare tunnel.

```
  home network                                    VPS
  ┌───────────────────────────────┐              ┌──────────────────────────────┐
  │ agents, NAS, switch, UPS ...   │              │ Caddy (HTTPS)                │
  │        ▲  checks               │   results    │   └─ dashboard: page,        │
  │ probe (collector, mode=probe) ─┼─────────────▶│      history, alerts         │
  └───────────────────────────────┘  HTTPS out   └──────────────────────────────┘
```

**On the VPS:**

1. Point a domain or subdomain, such as `status.example.net`, at the VPS.
2. Clone the repo on the VPS with `git sparse-checkout set dashboard agent vps` (see "Get only what each machine needs"). In `vps/`, copy `config.example.toml` to `config.toml`. Set a `password`, since the page is on the internet. Then add a `[[probes]]` block with a long random token:
   ```sh
   python3 -c "import secrets; print(secrets.token_urlsafe(24))"
   ```
3. In the `vps` folder, copy `env.example` to `.env` and set your `DOMAIN`. Then start it:
   ```sh
   docker compose up -d --build
   ```
   With `COMPOSE_PROFILES=caddy` in `.env`, the bundled Caddy takes ports 80 and 443 and fetches the HTTPS certificate by itself. Open `https://status.example.net` and log in with any username and your password.

   **If the VPS already runs a web server** (nginx, Apache, Traefik, Nginx Proxy Manager...), ports 80 and 443 are taken. Remove the `COMPOSE_PROFILES` line from `.env` and point your existing server at `http://127.0.0.1:8088`. For nginx, add a site like this, then run `sudo certbot --nginx -d status.example.net` for HTTPS:

   ```nginx
   server {
       listen 80;
       listen [::]:80;
       server_name status.example.net;
       client_max_body_size 20m;   # probes upload saved results in one go after an outage
       location / {
           proxy_pass http://127.0.0.1:8088;
           proxy_set_header Host $host;
           proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
           proxy_set_header X-Forwarded-Proto $scheme;
       }
   }
   ```

**At home:**

1. Make the probe's config. The easiest way is from the planner export:
   ```sh
   python3 import_plan.py plan.json --probe https://status.example.net > config.toml
   ```
   This writes a fresh token into the probe config, and puts the matching `[[probes]]` block in a comment at the top. Paste that block into the VPS's config.toml and run `docker compose restart` there. To do it by hand instead, set `mode = "probe"` and add a `[probe]` section with `server`, `name` and `token` (see `config.example.toml`).
2. Start the probe with the normal `docker compose up -d --build` in `dashboard/`, then check that it can reach the VPS:
   ```sh
   docker compose exec homelab-dash python3 collector.py --test-push
   ```

**How it behaves:**

- **Places on the page:** Each service and host is labeled with its place, such as "Home" or "VPS". Buttons at the top show whether each place is reporting, and let you show just one place.
- **The VPS can run checks too:** add `[[services]]` to the VPS config to check your public sites from outside. That tells you what the internet sees, not just your LAN.
- **If home goes quiet:** when the probe stops reporting for 3 minutes, you get one alert ("Home stopped reporting"). This catches a home internet outage or a power cut too. Home items show "No data" instead of "down", so you don't get a flood of alerts.
- **Nothing is lost while the VPS is unreachable:** the probe keeps up to 2 days of results and sends them when the VPS is back, so the history has no gap. Late results go into the history without firing old alerts.
- **More than one site:** add more `[[probes]]` blocks, for example one at your parents' place. Each probe gets its own name and token.

## Add hosts and services in the page

Click **Add or edit checks** at the top of the dashboard to add, change or remove hosts and services without touching any config file.

- **Pick where each one is checked from.** Choose "Home" for anything on your LAN, or the VPS for public sites. A probe gets its list from the VPS with every report, so a change at home shows up within a minute, and you never edit config on the probe again.
- **Scan your network:** "Scan Home network" makes the probe look through your LAN (a /24 takes about a minute). It lists every machine that answers, says which ones run the agent (and whether they're a VM, bare metal or Proxmox), and finds web UIs on common ports by their page title (Proxmox, Jellyfin, Pterodactyl, Portainer, Home Assistant and many more). Click Add next to what you want; nothing is added on its own. Only private networks can be scanned, at most 1024 addresses at a time.
- **Local and public address:** give a service a "Public URL" and the server checks it over the internet too, next to the local check from home. Both show on the same tile and in its history, and each alerts on its own ("Jellyfin public URL is down"). This works with Cloudflare tunnels: when the tunnel or the app behind it is down, Cloudflare answers with an error page (502, 530), which counts as down. A Cloudflare Access login page counts as up.
- **What you can add:** services (web page, open port or ping, optionally linked to a host and a group) and hosts (agent, ping only or node_exporter). UPS and smart plugs are still set in config.toml.
- **Saved on the server** in `data/managed.json`, next to config.toml. A probe keeps its own copy, so it keeps checking while the VPS is unreachable.
- **config.toml still works.** Anything listed there shows in the editor marked "config file", and you change it in the file.
- **Editing is only on when the page has a password.** That's the default on a VPS. At home without a password, set `allow_edit = true` under `[general]` if only your LAN can reach the page.

## Arrange the page

- **Customize** (next to "Add or edit checks") lets you drag tiles and host cards into the order you want, or move them with the arrow buttons. Groups move with ↑ ↓. The order is saved on the server (`data/layout.json`), so it's the same on every device.
- **Pause alerts** for a service or host during maintenance, for an hour up to a week, from the same Customize view. The tile shows until when. Alerts still show in the log, marked as not sent.
- **Needs attention** at the top lists everything that's down, offline, too full or too hot, with a button that jumps to it.
- **Search** with the box at the top, or press `/`. Click a group name to fold it away; that's remembered per browser.

## Game servers, certificates, weekly report, public page

- **Minecraft servers:** pick "Minecraft server" as the check (or let the network scan find them on 25565 and 25577). It speaks the server list ping, so it works for Paper, Velocity and BungeeCord, and the tile shows players online, the version and the MOTD. Give it a public address too (like `play.example.com:25565`) and the server pings that over the internet as well, shown on the same tile with its own player count. If you only have the public address, leave the address empty and it's checked from the server.
- **Certificates:** every https check also reads the certificate. When one has 14 days or less left, you get an alert, the tile shows it, and it's listed under "Needs attention". That includes public URLs behind Cloudflare. Self-signed certificates on your LAN are skipped.
- **Weekly report:** every Monday at 09:00 you get a summary on your alert channels: uptime per service (only the ones under 100% are listed), incidents, disk growth with a "full in about N days" estimate, and expiring certificates. Set `TZ=Europe/Zurich` (your zone) in `vps/.env` so it arrives at your 9 o'clock. Change the time with `report_day` and `report_time` under `[alerts]`, turn it off with `weekly_report = false`, or send one now with `docker compose exec homelab-dash python3 collector.py --send-report`.
- **Public status page:** in Customize, tick "Public page" on what you want to share. It's at `/status` (for example `https://homelab.cedlabs.net/status`), needs no password, and only shows names, up/down, uptime and player counts. It never shows addresses or error messages. Set its title with `status_title` under `[general]`.

## Detail pages

Click a host's name (or Details) to open everything about it:

- **Right now:** CPU per core, time spent waiting on disk, memory split into used, cache and free, swap, network and disk traffic per card and disk, load over 1, 5 and 15 minutes, temperature and power with a kWh-per-month estimate.
- **History charts** for the chosen range: CPU (average and peak), memory and swap, network, disk activity, fullest disk, load, temperature, power and ping.
- **Disks** with how fast each one grows per day over the last week, and when it's full at that pace.
- **VMs and containers** on a Proxmox host: CPU, memory, disk, network and uptime. Click a row for its own charts.
- **Docker containers**, grouped by compose project: state, health, CPU, memory, network, restarts and published ports.
- **Busiest programs** by CPU and by memory, plus SMART drives and pool health, uptime for each of the last 30 days, outages and alerts.

Click a service's Details for uptime over 24 hours, 7 days and 30 days, response time (average, median, 95% and 99%, slowest), response time and player charts, uptime per day, its outages and its alerts.

The new numbers come from the agent, so update it on each machine: `cd /opt/homelab_status && sudo git pull && sudo sh agent/install.sh <version>`. Hosts with the old agent keep working and just show less.

## Docker containers

The agent lists the Docker containers on its machine when it can read the Docker socket. It only reads from it. `install.sh` gives the agent access when Docker is installed. Run it with `AGENT_DOCKER=0` to leave Docker out. Access to the Docker socket is as powerful as root, so only do this on machines where that's fine for the agent.

- You get an alert when a running container stops, or its health check turns unhealthy, and again when it recovers. It's covered by the same "Alert when one of its VMs or containers stops" setting as VMs.
- **Services are linked to their containers:** when a service's port is published by exactly one container on its host, the tile shows that container's state, CPU and memory. To pick them yourself, choose the host and tick one or more containers in the editor, or a whole compose project (`containers = ["name", "compose:project"]` in config.toml).
- **Docker check:** a service can also be "Docker containers are running": it's up while every container you picked runs and none is unhealthy. Handy for things without a web page, like a database or an MQTT broker, and for a stack of several containers.
- **Add as service:** in a host's details, each container without a service has "+ Add as service", and each compose project "+ Add project as one service". A container with a published web port becomes a web check linked to it; anything else becomes a Docker check.

## Pterodactyl game servers

Wings names its containers by a long ID, so on its own the dashboard can only show those. Give it a key for your Panel and it shows each game server by name instead, with its state, a link to it in the Panel, and its address.

1. In the Panel, log in as an admin, open **Account → API Credentials** and create a key (a client key, starting with `ptlc_`). Allow only the IP of the machine that will use it if you like.
2. Put it in the `config.toml` of whatever can reach your Panel: the home probe if the Panel is only on your LAN, otherwise the VPS.

   ```toml
   [pterodactyl]
   url = "https://panel.example.net"
   api_key = "ptlc_..."
   # link = "https://panel.yourdomain.com"   # optional, see below
   ```

   If the probe talks to the Panel by its local address but the console only works on its public one, set `link` to the public address: the API calls use `url`, the "panel" links in the page use `link`.
3. Restart it with `docker compose up -d`.

The key stays on that machine; only names, states and addresses are passed on. Container alerts then name the game server ("game server Survival SMP stopped"). In the node's details, **+ Add as service** on a game server creates a Minecraft check for its address and port, linked to the container, so you also get player counts.

## Updates and reboots

Every 6 hours each agent counts the package updates waiting (apt, which covers Proxmox too), how many of them are security updates, and whether the machine needs a reboot (a newer kernel is installed, or `/run/reboot-required` exists). It also checks whether a newer image exists for each Docker container's tag. It never installs anything.

These show on the host card, in the host's details and under "Needs attention" (reboots and security updates), and the weekly Discord report lists them per host. The counts use the package lists from the machine's last `apt update`; most systems refresh them daily on their own.

## Internet at home

The home probe (or a server that has no probes, because then it is the home) measures your internet connection:

- **Every check:** 5 pings each to 1.1.1.1 and 8.8.8.8, giving latency, packet loss and jitter.
- **Every 10 minutes:** your public IP address. You get a Discord alert when it changes, with the old and new address, so you know to update DNS records or firewall rules.
- **Once a day:** a speed test against Cloudflare's speed test servers (about 25 MB down and 12 MB up, so roughly 1 GB a month). The **Run speed test** button on the Internet card, or the button under the bot's `/internet` card, runs one right away.
- **Outages:** while the internet is down the probe can't report, so it keeps its results and sends them once it's back. You then get one message saying how long the internet was down and when. The details page lists every outage of the last 30 days, and the weekly report has the week's uptime, outages and average speed.
- **Unstable connection:** an alert when packet loss averages 10% or more, or latency 150 ms or more, over 5 checks in a row.

Settings go under `[internet]` in config.toml, all optional:

```toml
[internet]
# enabled = true                 # "auto" (default): on for a probe and for a server without probes
# targets = ["1.1.1.1", "8.8.8.8"]
# speedtest_hours = 24           # 0 = only when you press the button
# speedtest_mb = 25              # download size; the upload is half of it
# ip_url = "https://api.ipify.org"   # "" = don't look up the public IP
# loss_warn = 10                 # these two are read by the server
# latency_warn = 150
```

## Solar panels (Fronius)

The probe at home can read a Fronius inverter (GEN24, Tauro, or a Symo/Primo with a Datamanager) through its local Solar API. It only reads, needs no account or key, and doesn't use the cloud.

1. If you can, turn the official API on: open the inverter's web page (its IP in a browser), log in, go to **Communication > Solar API** and switch it on. Older Datamanager models have it on already. If you can't log in (the installer has the password), it usually works anyway: a GEN24 then gets read through the same data feed its own start page shows without a login.
2. Add this to the probe's config.toml and restart it with `docker compose restart`:

```toml
[solar]
url = "http://192.168.1.50"     # the inverter's local address
# name = "Fronius GEN24"        # what the page calls it
```

The page gets a **Solar** card: what the panels produce now, what the house uses, what goes to or comes from the grid, today's energy, and how much of your lab's power the sun covers. The details page adds charts for 1 hour to 30 days, energy per day for the last 30 days, and how much of your solar you use yourself. House use and the grid need a Fronius Smart Meter; without one you see production only. The bot has `/solar`, and the weekly report lists the week's energy and best day. If the inverter stops answering for 10 minutes you get an alert. Solar history is kept for a year.

## Power per machine

Each physical machine shows its watts, with history, kWh per month and a total for the lab. The page always says where the number comes from. It uses the best source a machine has:

1. **A smart plug** (`power = {...}` in config.toml): measured.
2. **IPMI**, on servers: measured by the server's own power supplies. Needs `ipmitool` (`apt install ipmitool`, then run `install.sh` again). You also get an alert when a power supply fails or loses mains power.
3. **The processor's own energy counters** (Intel, and most AMD since Zen), for processor and memory, plus NVIDIA graphics cards through `nvidia-smi`. Those are real readings. The board, drives, fans and power supply losses can't be read, so they're added as a **base load**: a guess of 25 W plus 5 W per hard disk, until you set it in the editor or calibrate the machine.
4. **Idle and full-load watts** you set in the editor, for machines without energy counters. The power then follows the CPU load.

VMs and LXCs show no watts, because their host's reading already includes them.

### Calibrate a machine with your solar meter

If the dashboard reads a Fronius inverter with a Smart Meter, that meter can measure your machines too. The script switches the machine between idle and full load a few times, then turns it off once, and the dashboard sees how much the house total changes.

Run it once per machine, after dark (panels at 0 W) and when the house is quiet:

```sh
sudo python3 /opt/homelab-agent/calibrate.py               # start now
sudo python3 /opt/homelab-agent/calibrate.py --at 23:30    # or at a set time
sudo python3 /opt/homelab-agent/calibrate.py --status      # how far it is
```

- It takes about 25 minutes in total. After about 15 minutes **the machine turns off and starts again by itself** about 7 minutes later. Everything on it is offline for that time. Alerts for it wait 15 minutes, so you only hear about it if it doesn't come back. If it stays off, press its power button, and look for "RTC alarm" or "wake on RTC" in its BIOS.
- You get a message with the result. If a fridge or heat pump switched at the wrong moment, it says so and nothing changes. Then run it again on a quieter evening.
- `--no-shutdown` runs only the load test, `--cancel` stops it.
- The machine has to be on the same house connection as the meter. Run it again after changing hardware.

### TrueNAS

TrueNAS replaces its system folders with every update, so the agent runs from a folder on one of your pools and TrueNAS starts it. In the TrueNAS shell:

```sh
cd /mnt/tank            # one of your pools
sudo git clone https://github.com/AreaMonster/homelab_status.git
sudo sh homelab_status/agent/install.sh truenas
```

It shows each pool's real usage (datasets, snapshots and VM disks), drive health, apps and the VMs TrueNAS runs. TrueNAS counts in TiB and the dashboard in TB, so 5.33 TiB there is 5.86 TB here.

This adds a Post Init command under System > Advanced Settings > Init/Shutdown Scripts. To update: `cd /mnt/tank/homelab_status && sudo git pull && sudo sh agent/install.sh truenas`. The calibration is at `/mnt/tank/homelab_status/agent/calibrate.py`.

## Early warnings

Once an hour the server looks at the trends, to warn you before something breaks:

- **Disks filling up:** a disk that will be full in under 14 days at its pace over the last week. The details page shows "Full in" for every disk.
- **Memory creeping up:** memory use that has climbed steadily for a day or more and will run out within a week. A steady climb like that is usually a program leaking memory, and restarting that program fixes it.
- **Drives getting worse:** the agents read the SMART counters that rise before a drive fails (reallocated, pending and uncorrectable sectors, NVMe media errors) and how worn an SSD is. You get an alert when a counter goes up (at most once a day per drive), when an SSD is 90% worn or when its spare blocks run low. Rising CRC errors usually mean a bad SATA cable rather than the drive. The drive table in the host's details shows the counters. This needs the baremetal or proxmox agent version and smartmontools.

They show under **Early warnings** in the host's details, in "Needs attention", on the bot's `/host` card and in the weekly report.

## Install it as an app

The page can be installed on your phone like an app, with its own icon and no browser bars:

- **iPhone or iPad:** open the dashboard in Safari, tap Share, then **Add to Home Screen**.
- **Android:** open it in Chrome, tap the menu, then **Install app** (or **Add to Home screen**).

It needs HTTPS, which the VPS setup already has. With a `password` set, the page now shows a login form instead of the browser's password box, which an installed app can't show. "Keep me logged in" keeps you logged in for 90 days on that device; **Log out** is at the bottom of the page. Changing the password logs every device out. After 10 wrong passwords in 10 minutes the login refuses for a while. Scripts can still use the password with HTTP basic auth (`curl -u x:password`).

The app always loads live data; when your phone is offline it shows a short "can't reach your dashboard" page instead of a browser error.

## How fresh the data is

Each place runs its checks every `interval` seconds (60 by default, in config.toml), and the page asks for new results every 15 seconds and right away when you come back to the tab. The line under the headline says when each place last reported. Pick **1 hour** for charts with one point per minute; the longer ranges average over 5 minutes or more, so they move slowly. For faster updates set `interval = 30` (or lower) in the probe's config.toml. If a round takes longer than the interval, usually because something doesn't answer and the check waits for its timeout, the log says so.

## Disk space

History is kept for `retention_days` (35 by default) and older data is deleted every hour, so the database stops growing after that and SQLite reuses the freed space. With about 15 services, 5 hosts and 12 VMs it levels off around 150 MB at a 60 s interval and 300 MB at 30 s. The VPS stores the same amount for what the probe sends. Container logs are capped at 30 MB. Lower `retention_days` to use less, though the 30-day views then show less.

## Fewer, clearer alerts

Alerts from one round go out together. When a host goes offline, the services on it (the host picked for them, or the one with their address) are listed in the host's message instead of each sending its own, and the same when it comes back. When more than three things happen at once you get one message listing them.

## When the server itself is down

The server can't tell you it's down, so:

- **The home probe watches it.** Give the probe the same Discord settings under `[alerts]` in its config.toml. If the server doesn't accept its results for 5 minutes, the probe DMs you, and again when it's back. (The server already tells you when the probe stops reporting, which usually means the power or internet at home is out.)
- **Optionally, an outside check.** Set `heartbeat_url` under `[general]` on the server to a ping URL from a free service like healthchecks.io. The server calls it after every round, and that service alerts you when the calls stop.

## Keeping everything up to date

Every agent, probe and the server report their version, and the server checks GitHub every 6 hours for the newest one. When something is behind, "Needs attention" says so; **How to update** lists each machine with the exact command to run (with a Copy button). The bot's `updates` command shows the same list.

## Proxmox backups

The proxmox agent reads the backups on the node's backup storages (local, NFS, Proxmox Backup Server…) every 30 minutes, plus your backup jobs and how the last runs went. It only reads.

- The VMs and containers table gets a **Last backup** column, and the node's details a **Backups** section.
- **Needs attention** lists running VMs and containers that a job covers but that have no backup from the last 3 days, and a failed last run.
- You get a Discord alert when a backup run fails, and again when one works.
- The weekly report lists VMs and containers whose backups are old.

## Links

Each details page has its own address (`#host=pve`, `#service=...`), so the browser's Back button closes it, a reload keeps it open, and you can bookmark it. Click next to any dialog to close it; the editor stays open while a form has unsaved changes.

Clicking a service's name opens its public URL while that answers, and the local address when there's no public URL or it's down. The tooltip and the details page say which one it opens.

## The planner

The Homelab planner lives at `/planner` (the "Planner" button on the page). It's the same planner as before: rack, room, network, services and power. The difference is that "Save plan" now stores the plan on the server, in `data/plan.json`, so it's the same on every device. Saving needs the page password, like the editor.

- **Bring your old plan over:** in the old planner, open Import / export and download the JSON. In `/planner`, open Import / export and load that file, then press Save plan.
- **Add it to the dashboard:** in "Add or edit checks", press "From your plan". It lists owned gear that has an IP address and the services on it, and you add them one at a time or all at once. Servers, NAS boxes, mini PCs and Pis become agent hosts, switches and routers become ping hosts, and services get the right check from their port (https for 443, 8006, 8443 and similar, a port check for SSH or DNS, a Minecraft check for 25565 and 25577, http otherwise). What's already on the page shows as "Added". Planned and wishlist gear is left out.
- If two devices edit the plan at once, the second save is refused instead of overwriting the first. Export your version, reload and import it again if you want to keep it.
- **Live status:** the planner shows what the dashboard sees, refreshed every 30 seconds. The LEDs on your gear, in the rack, on the shelf and in the room's 3D view, turn green (online), amber (needs a look), red and blinking (offline) or grey (no data). Hover one for CPU, memory and power. Gear is matched to a dashboard host by its IP address or name; pick the host by hand under **Dashboard host** in the device's settings if they differ, or "Don't link". The Power tab adds what your smart plugs and UPS measure right now next to your estimates.

## Discord DMs

The dashboard can DM you from your own Discord bot. It takes about five minutes.

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications), press **New Application** and name it, for example "Homelab".
2. Open **Bot**, press **Reset Token**, and copy the token. Treat it like a password.
3. Open **Installation**. Under Installation Contexts, keep **Guild Install** ticked. Under Default Install Settings, add the `bot` scope. Then open the install link it shows and add the bot to a server you're in. A private server with just you is fine. Discord only lets a bot DM people it shares a server with.
4. In Discord, open **Settings > Advanced** and turn on **Developer Mode**. Then right-click your own name and choose **Copy User ID**.
5. Put both under `[alerts]` in config.toml:

   ```toml
   discord_bot_token = "the token from step 2"
   discord_user_id = "the ID from step 4"
   ```

6. Run this once. It logs the bot in to Discord, which Discord requires once before a bot can send messages, and DMs you a test:

   ```sh
   docker compose exec homelab-dash python3 collector.py --discord-setup
   ```

   Then restart with `docker compose restart`.

If the test says the bot can't DM you, open that server's **Privacy Settings** and allow direct messages from server members.

Alerts arrive as colored cards: red for down, amber for warnings and green for recovered. If you set `dashboard_url`, each card's title links to the dashboard.

### Commands

The dashboard server stays connected to Discord, so the bot answers right away, with colored cards. In your DM with the bot, type `/` and pick one:

- `/status`: what's down, offline or needs a look
- `/host`: one machine: CPU, memory, temperature, network, disks, VMs, containers, updates, health
- `/service`: one service: state, response time, uptime over 24 hours / 7 days / 30 days, players, certificate, last problem
- `/players`: who's online on your Minecraft servers
- `/containers`: Docker containers on every host (or one), stopped and unhealthy ones first
- `/vms`: Proxmox VMs and LXCs
- `/backups`: last backup run and VMs without a recent backup
- `/solar`: solar power now, today's energy, buying or selling to the grid
- `/internet`: your home internet: latency, packet loss, last speed test, public IP and outages, with a **Speed test** button
- `/alerts`: the last alerts
- `/mute`: pause alerts. Start typing a host or service name and pick it, or pick "Everything", then choose how long (1 hour if you leave it out). A muted host also mutes the services on it.
- `/unmute`, `/mutes`, `/updates`, `/help`

Names are suggested as you type. Cards have buttons: **Refresh**, **Mute 1 h / 1 day**, and **Open dashboard** when `dashboard_url` is set. Alert DMs come with **Mute 1 h**, **Mute 1 day** and **Details** buttons, so you can silence something straight from the notification.

Typing them as plain messages works too: `status`, `mute pve 2h`, `mute all 30m`, `unmute all`. Only your own account (discord_user_id) can use them. If the commands don't show up after the first start, restart the Discord app (Ctrl+R on desktop). Set `discord_commands = false` under `[alerts]` to turn this off.

If you'd rather have alerts in a channel than in DMs, a channel webhook is simpler. Open the channel's settings, go to **Integrations > Webhooks**, create one, and put its URL in `webhook_url`.

## Useful commands

```sh
python3 collector.py --once          # one round of checks printed to the terminal (sends no alerts)
python3 collector.py --test-alert    # send a test notification to every channel
python3 collector.py --discord-setup # one-time Discord bot login plus a test DM
python3 collector.py --test-push     # probe: send one round to the VPS and confirm it arrived
docker compose logs -f               # see checks and alerts as they happen
```

After you edit config.toml, restart the container with `docker compose restart`. History and alert state survive restarts, so a restart won't resend "disk full" or "on battery".

## Security notes

- The dashboard has no login unless you set `password` under `[general]`. On a VPS, always set one. At home, keep it on your LAN or put it behind your reverse proxy with auth.
- Probes log in with their own token, separate from the page password. A wrong token is refused and logged. Use a long random token, and a different one for each probe.
- Agents answer anyone who can reach port 9101. They only expose usage numbers, but you can set `AGENT_TOKEN` in the systemd unit and `token = "..."` on the host to require a key, or firewall the port to the dashboard machine.
- Anyone with the page password can add checks, which makes the server or a probe connect to any address they type. Keep the password to yourself.
- Alert channel secrets (webhook URLs, bot tokens, SMTP passwords) live in config.toml. Don't commit it anywhere public.

## API

- `GET /api/state` returns the live status of everything, plus 24 hours of hourly uptime per service and recent alerts.
- `GET /api/history?type=service|host|ups|inet|solar&id=<id>&range=1h|24h|7d|30d` returns the time series behind the charts.
- `POST /api/push` is where probes send their results, using `Authorization: Bearer <token>`. The reply carries the probe's hosts and services from the page when they've changed.
- `GET /api/manage` and `POST /api/manage` back the editor and the network scan. Writes need the page password and an `X-Homelab-Edit: 1` header, so other websites can't make your browser change things.
- `GET /api/plan` and `POST /api/plan` load and save the planner's plan (`{base, plan}`; a save based on an older copy gets 409). Same rules as the editor.
- `GET /healthz` returns `ok`.
- `POST /login` takes the page password from a form and sets a session cookie; `GET /logout` clears it.
- `GET /status` and `GET /api/public` are the public status page and its data. They need no password and only contain what you shared.

Open the page with `?demo` to see it with example data.
