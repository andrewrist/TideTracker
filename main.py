#!/usr/bin/env python3
"""
main.py - Pi Zero 2 W sensor logger.

Reads distance + full environmental panel from the Qwiic sensor chain every
`measurement.interval_seconds` and POSTs the readings as JSON to the URL in
the config file.

Run manually:
    python3 main.py --config /etc/pi-sensor-logger/config.yaml

Or via systemd (see pi-sensor-logger.service).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict

import yaml

from sensors import SensorBus
from spool import Spool
from uploader import Uploader

log = logging.getLogger("sensor_logger")

DEFAULT_CONFIG_PATH = "/etc/pi-sensor-logger/config.yaml"

# ---------------------------------------------------------------------- #
# Signal handling
# ---------------------------------------------------------------------- #
_shutdown = False


def _signal_handler(signum, _frame):  # noqa: D401
    global _shutdown
    log.info("Received signal %d, shutting down...", signum)
    _shutdown = True


# ---------------------------------------------------------------------- #
# Helpers
# ---------------------------------------------------------------------- #
def configure_logging(cfg: Dict[str, Any]) -> None:
    level = getattr(logging, str(cfg.get("level", "INFO")).upper(), logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    logfile = cfg.get("file")
    if logfile:
        try:
            from logging.handlers import TimedRotatingFileHandler

            handlers.append(
                TimedRotatingFileHandler(
                    logfile,
                    when="midnight",
                    backupCount=int(cfg.get("rotate_keep_days", 30)),
                    encoding="utf-8",
                )
            )
        except (PermissionError, FileNotFoundError, OSError) as exc:
            print(f"warning: cannot open log file {logfile}: {exc}", file=sys.stderr)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        handlers=handlers,
        force=True,
    )


def load_config(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def wifi_status() -> Dict[str, Any]:
    """Report WiFi SSID + local IP without managing the connection."""
    info: Dict[str, Any] = {"connected": False, "ssid": None, "ip": None}
    # IP address
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        # We never actually send; this just picks the local interface.
        s.connect(("8.8.8.8", 80))
        info["ip"] = s.getsockname()[0]
        s.close()
    except OSError:
        pass

    # Current SSID via iwgetid (present on Raspberry Pi OS)
    try:
        out = subprocess.check_output(
            ["iwgetid", "-r"], timeout=3, stderr=subprocess.DEVNULL
        )
        ssid = out.decode().strip()
        if ssid:
            info["ssid"] = ssid
            info["connected"] = True
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        # If we can't run iwgetid, fall back to "connected if we have an IP".
        info["connected"] = bool(info["ip"])

    return info


DEFAULT_RECONNECT_CMD = ["sudo", "-n", "/usr/local/sbin/pi-sensor-wifi-reconnect"]


def try_wifi_reconnect(cmd: list, timeout: int = 90) -> None:
    """Run the configured reconnect command; never raises."""
    log.warning("Attempting to re-establish network connection: %s", " ".join(cmd))
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = (res.stdout + res.stderr).strip()
        log.info("Reconnect command exited %d%s", res.returncode,
                 f": {out[-300:]}" if out else "")
    except (subprocess.SubprocessError, OSError) as exc:
        log.error("Reconnect command failed: %s", exc)


def drain_spool(spool: Spool, uploader: Uploader, max_items: int) -> bool:
    """Upload spooled readings oldest-first. Returns False if an upload failed.

    A row is deleted only after the server acknowledges it (or permanently
    rejects it), so a crash or lost connection never loses data. Stops at the
    first transient failure to preserve ordering and avoid hammering a dead link.
    """
    sent = 0
    while sent < max_items and not _shutdown:
        batch = spool.peek(1)
        if not batch:
            break
        row_id, payload = batch[0]
        result = uploader.send(payload, retries=None if sent == 0 else 1)
        if result == "retry":
            return False
        if result == "reject":
            log.error("Server permanently rejected reading %s; discarding it",
                      payload.get("timestamp"))
        spool.delete(row_id)
        sent += 1
    if sent > 1:
        log.info("Uploaded %d spooled reading(s); %d remaining", sent, spool.count())
    return True


def interruptible_sleep(total_seconds: float) -> None:
    """Sleep, but wake quickly on shutdown signal."""
    end = time.monotonic() + total_seconds
    while not _shutdown and time.monotonic() < end:
        time.sleep(min(0.5, end - time.monotonic()))


# ---------------------------------------------------------------------- #
# Main
# ---------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description="Raspberry Pi sensor logger")
    parser.add_argument(
        "--config",
        default=os.environ.get("CONFIG_PATH", DEFAULT_CONFIG_PATH),
        help=f"Path to config.yaml (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Take a single reading, upload it, and exit (useful for testing)",
    )
    args = parser.parse_args()

    try:
        config = load_config(args.config)
    except FileNotFoundError:
        print(f"error: config file not found: {args.config}", file=sys.stderr)
        return 2

    configure_logging(config.get("logging", {}))
    log.info("pi-sensor-logger starting (config=%s)", args.config)

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    meas_cfg = config.get("measurement", {}) or {}
    interval = int(meas_cfg.get("interval_seconds", 60))
    sensor_height_mm = float(meas_cfg.get("sensor_height_mm", 3200))
    up_cfg = config.get("upload", {})
    device_id = str(up_cfg.get("device_id") or socket.gethostname())
    wifi_cfg = config.get("wifi", {}) or {}
    expected_ssid = wifi_cfg.get("expected_ssid")
    reconnect_cmd = wifi_cfg.get("reconnect_command", DEFAULT_RECONNECT_CMD)
    if isinstance(reconnect_cmd, str):
        reconnect_cmd = reconnect_cmd.split()
    reconnect_interval = float(wifi_cfg.get("reconnect_interval_seconds", 300))
    spool_cfg = config.get("spool", {}) or {}
    spool_path = str(spool_cfg.get("path", "/var/lib/pi-sensor-logger/spool.db"))
    drain_batch = int(spool_cfg.get("drain_batch_size", 200))

    # ------------------------------------------------------------------ #
    # Sensor init
    # ------------------------------------------------------------------ #
    history_window = int(meas_cfg.get("distance_history_window", 5))
    try:
        bus = SensorBus(distance_history_window=history_window)
    except Exception as exc:  # noqa: BLE001
        log.error("Failed to open I2C bus: %s", exc)
        return 3

    s_cfg = config.get("sensors", {}) or {}

    # Distance sensor priority: RCWL-1655 GPIO → HC-SR04 Qwiic → VL53L1X ToF.
    # First sensor to init successfully is used; the rest are skipped.
    distance_found = False

    rcwl_gpio_cfg = s_cfg.get("rcwl1655_gpio", {}) or {}
    if not distance_found and rcwl_gpio_cfg.get("enabled", True):
        distance_found = bus.init_rcwl1655_gpio(
            trig_pin=int(rcwl_gpio_cfg.get("trig_pin", 23)),
            echo_pin=int(rcwl_gpio_cfg.get("echo_pin", 24)),
            max_distance_m=float(rcwl_gpio_cfg.get("max_distance_m", 4.0)),
        )

    hcsr04_cfg = s_cfg.get("hcsr04", {}) or {}
    if not distance_found and hcsr04_cfg.get("enabled", True):
        distance_found = bus.init_hcsr04(address=int(hcsr04_cfg.get("address", 0x00)))

    vl_cfg = s_cfg.get("vl53l1x", {}) or {}
    if not distance_found and vl_cfg.get("enabled", True):
        bus.init_vl53l1x(
            address=int(vl_cfg.get("address", 0x29)),
            distance_mode=str(vl_cfg.get("distance_mode", "long")),
            timing_budget_ms=int(vl_cfg.get("timing_budget_ms", 100)),
        )

    bme_cfg = s_cfg.get("bme280", {}) or {}
    if bme_cfg.get("enabled", True):
        bus.init_bme280(address=int(bme_cfg.get("address", 0x77)))

    ens_cfg = s_cfg.get("ens160", {}) or {}
    if ens_cfg.get("enabled", True):
        bus.init_ens160(address=int(ens_cfg.get("address", 0x53)))

    # ------------------------------------------------------------------ #
    # Uploader
    # ------------------------------------------------------------------ #
    if not up_cfg.get("url"):
        log.error("upload.url not set in config; aborting")
        return 4

    uploader = Uploader(
        url=str(up_cfg["url"]),
        auth=up_cfg.get("auth", {}) or {},
        timeout=int(up_cfg.get("timeout_seconds", 10)),
        retries=int(up_cfg.get("retries", 3)),
    )

    try:
        spool = Spool(spool_path, max_rows=int(spool_cfg.get("max_rows", 20000)))
    except (sqlite3.Error, OSError) as exc:
        log.error("Cannot open spool %s: %s", spool_path, exc)
        return 5
    log.info("Spool %s holds %d unsent reading(s)", spool_path, spool.count())

    log.info(
        "Measurement loop starting (interval=%ds, device_id=%s, url=%s)",
        interval,
        device_id,
        up_cfg["url"],
    )

    offline_since = None      # monotonic time of first failed cycle in current outage
    last_reconnect = 0.0      # monotonic time of last reconnect attempt

    # ------------------------------------------------------------------ #
    # Main loop
    # ------------------------------------------------------------------ #
    while not _shutdown:
        loop_start = time.monotonic()
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")

        # An unexpected error in one cycle must not take the logger down.
        try:
            distance_mm = bus.read_distance_mm(samples=3)
            tide_height_ft = (
                round(((sensor_height_mm - distance_mm) / 25.4) / 12, 3)
                if distance_mm is not None
                else None
            )
            bme = bus.read_bme280()
            ens = bus.read_ens160(
                temp_c=bme.get("temperature_c"),
                hum_pct=bme.get("humidity_pct"),
            )
            wifi = wifi_status()
            if wifi.get("ssid") and wifi.get("ip"):
                wifi["ssid"] = f"{wifi['ssid']} ({wifi['ip']})"

            payload: Dict[str, Any] = {
                "device_id": device_id,
                "timestamp": ts,
                "distance_mm": distance_mm,
                "tide_height_ft": tide_height_ft,
                "temperature_f": (
                    None if bme["temperature_c"] is None
                    else round(bme["temperature_c"] * 9.0 / 5.0 + 32.0, 2)
                ),
                "humidity_pct": bme["humidity_pct"],
                "pressure_hpa": bme["pressure_hpa"],
                "aqi": ens["aqi"],
                "tvoc_ppb": ens["tvoc_ppb"],
                "eco2_ppm": ens["eco2_ppm"],
                "ens160_data_validity": ens["data_validity"],
                "wifi": wifi,
            }

            log.info(
                "Reading: %s",
                json.dumps({k: v for k, v in payload.items() if k != "wifi"}),
            )

            if expected_ssid and wifi.get("ssid") and wifi["ssid"] != expected_ssid:
                log.warning(
                    "Connected to SSID %r but config expects %r",
                    wifi["ssid"],
                    expected_ssid,
                )

            # Enqueue first so the reading survives a crash or lost link, then
            # drain the spool oldest-first (missed uploads go out before this one).
            spool.enqueue(payload)
            if wifi["connected"]:
                online = drain_spool(spool, uploader, drain_batch)
            else:
                online = False
                log.warning("WiFi not connected; %d reading(s) spooled", spool.count())

            if online:
                if offline_since is not None:
                    log.info("Connection restored after %.0fs",
                             time.monotonic() - offline_since)
                offline_since = None
            else:
                now_m = time.monotonic()
                if offline_since is None:
                    offline_since = now_m
                    last_reconnect = now_m
                log.warning("Offline; %d reading(s) waiting in spool", spool.count())
                if (reconnect_cmd and not args.once
                        and now_m - last_reconnect >= reconnect_interval):
                    last_reconnect = now_m
                    try_wifi_reconnect(reconnect_cmd)
        except Exception:  # noqa: BLE001
            log.exception("Unexpected error in measurement cycle; continuing")

        if args.once:
            log.info("--once specified; exiting after first reading")
            break

        # Sleep the remainder of the interval
        elapsed = time.monotonic() - loop_start
        interruptible_sleep(max(0.0, interval - elapsed))

    spool.close()
    log.info("Exiting cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
