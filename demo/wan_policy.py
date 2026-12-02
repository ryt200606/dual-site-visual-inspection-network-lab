"""Apply and observe the two-site WAN policy inside the course lab."""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
import json
from pathlib import Path
import re
from statistics import median
import subprocess
import time


PERIOD = 0.5
WINDOW = 5
PATHS = {"a": 1, "b": 2}
ROUTERS = {"mvq-br": 1, "mvq-hq": 2}
PREFIX_GROUPS = {
    "mvq-br": {"10.10.50.0/24": "metadata", "10.10.50.11/32": "metadata", "10.10.50.12/32": "image",
               "10.10.50.13/32": "metadata"},
    "mvq-hq": {"10.20.20.0/24": "metadata", "10.20.30.0/24": "query",
               "10.20.20.11/32": "metadata", "10.20.20.12/32": "image", "10.20.20.13/32": "metadata"},
}
BUSINESSES = {
    "metadata": ("10.10.50.11/32", "10.20.20.11/32"),
    "image": ("10.10.50.12/32", "10.20.20.12/32"),
    "query": ("10.10.50.11/32", "10.20.30.0/24"),
}
LEGACY_PREFIXES = {"mvq-br": ("10.10.50.0/24",), "mvq-hq": ("10.20.20.0/24", "10.20.30.0/24")}
PROBE_TIME = re.compile(r"time[=<]([\d.]+)\s+ms")


def command(*arguments, timeout=1.0, check=True):
    return subprocess.run(arguments, capture_output=True, text=True, timeout=timeout, check=check)


def frr(router, daemon, *commands):
    arguments = ["ip", "netns", "exec", router, "vtysh", "-N", router, "-d", daemon]
    for item in commands:
        arguments.extend(("-c", item))
    result = command(*arguments)
    if any(line.lstrip().startswith("%") for line in result.stdout.splitlines()):
        raise RuntimeError(result.stdout.strip())
    return result.stdout


def peer_ip(router, path):
    return f"10.255.{PATHS[path]}.{ROUTERS[router]}"


def probe(path):
    result = command("ip", "netns", "exec", "mvq-br", "env", "LC_ALL=C", "ping", "-n", "-c", "1", "-W", "0.40",
                     "-I", f"wg-{path}", peer_ip("mvq-br", path), timeout=0.48, check=False)
    match = PROBE_TIME.search(result.stdout)
    return float(match[1]) if match else None


def fibs(router):
    routes = {}
    for prefix in PREFIX_GROUPS[router]:
        value = json.loads(command("ip", "-n", router, "-j", "route", "show", "exact", prefix).stdout)
        device = value[0].get("dev") if value else None
        routes[prefix] = {"wg-a": "a", "wg-b": "b"}.get(device)
    return routes


def router_state(router):
    peers = json.loads(frr(router, "bfdd", "show bfd peers json"))
    summary = json.loads(frr(router, "bgpd", "show bgp ipv4 unicast summary json"))
    bgp = summary.get("ipv4Unicast", summary).get("peers", {})
    return {"fib": fibs(router), "paths": {
        path: {
            "bfd": next((item["status"] for item in peers if item["peer"] == peer_ip(router, path)), "unknown"),
            "bgp": bgp.get(peer_ip(router, path), {}).get("state", "unknown"),
        } for path in PATHS
    }}


def assign_preference(router, preferred):
    sequences = {10: "metadata", 20: "image", 100: "metadata"}
    if router == "mvq-hq":
        sequences[30] = "query"
    commands = ["configure terminal"]
    for route_map, path in (("MVQ-MAIN", "a"), ("MVQ-BACKUP", "b")):
        for sequence, business in sequences.items():
            value = 200 if preferred[business] == path else 100
            commands.extend((f"route-map {route_map} permit {sequence}", f"set local-preference {value}", "exit"))
    commands.append("end")
    frr(router, "bgpd", *commands)


def refresh_routes(router):
    frr(router, "bgpd", "clear bgp * soft in")


def established(router_states, path):
    return all(value["paths"][path]["bfd"] == "up" and value["paths"][path]["bgp"] == "Established"
               for value in router_states.values())


def preferred_route(preferred, router_states):
    other = "b" if preferred == "a" else "a"
    return next((path for path in (preferred, other) if established(router_states, path)), None)


def as_metrics(window):
    samples = [value for value in window if value is not None]
    return {"samples": len(window), "received": len(samples),
            "rtt_ms": round(median(samples), 2) if samples else None,
            "loss_pct": round(100 * (len(window) - len(samples)) / len(window), 2) if window else None}


def healthy(metrics):
    return (metrics["samples"] == WINDOW and metrics["loss_pct"] == 0 and
            metrics["rtt_ms"] is not None and metrics["rtt_ms"] < 80)


def degraded(metrics):
    if metrics["samples"] != WINDOW:
        return False
    return metrics["loss_pct"] >= 40 or (metrics["rtt_ms"] is not None and metrics["rtt_ms"] > 120)


def high_loss(metrics):
    return metrics["samples"] == WINDOW and metrics["loss_pct"] >= 40


def business_fibs(states):
    result = {}
    for business, (forward_prefix, return_prefix) in BUSINESSES.items():
        forward = states.get("mvq-br", {}).get("fib", {}).get(forward_prefix)
        returned = states.get("mvq-hq", {}).get("fib", {}).get(return_prefix)
        result[business] = forward if forward in PATHS and forward == returned else "none"
    return result


class Policy:
    def __init__(self, directory):
        self.directory = directory
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.windows = {path: deque(maxlen=WINDOW) for path in PATHS}
        self.mode = None
        self.preferred = dict.fromkeys(BUSINESSES, "a")
        self.bad_cycles = 0
        self.loss_cycles = 0
        self.backup_bad_cycles = 0
        self.healthy_since = None
        self.last_soft_at = None
        self.last_soft_time = None
        self.preference_reason = "preferred_primary"
        self.last_observation = None
        self.metadata_recovered_at = None
        self.metadata_fib_outage = False
        self.business_bad_cycles = 0
        self.last_ack_at = 0.0
        self.slo = {}
        try:
            previous = json.loads((directory / "policy.json").read_text(encoding="utf-8"))
            self.metadata_recovered_at = previous.get("metadata_recovered_at")
            self.metadata_fib_outage = previous.get("metadata_fib_outage", False)
        except (OSError, ValueError, TypeError):
            pass

    def for_routers(self, function, *args):
        jobs = {router: self.pool.submit(function, router, *args) for router in ROUTERS}
        # A failed router must not start rollback while its peer still applies the old change.
        wait(jobs.values())
        return {router: job.result() for router, job in jobs.items()}

    def apply(self, preferred, require_both=False):
        """Confirm both FRR FIBs before committing the new policy preference."""
        self.for_routers(assign_preference, preferred)
        self.for_routers(refresh_routes)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            states = self.for_routers(router_state)
            if require_both and not all(established(states, path) for path in PATHS):
                raise RuntimeError("BFD/BGP changed during a quality switch")
            if all(states[router]["fib"][prefix] == preferred_route(preferred[business], states)
                   for router, groups in PREFIX_GROUPS.items() for prefix, business in groups.items()):
                return states
            time.sleep(0.08)
        raise RuntimeError("both FIBs did not converge to the expected path")

    def switch(self, preferred, require_both):
        try:
            states = self.apply(preferred, require_both=require_both)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as change_error:
            try:
                self.apply(self.preferred)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as rollback_error:
                raise RuntimeError(f"policy change failed: {change_error}; rollback failed: {rollback_error}") from rollback_error
            raise RuntimeError(f"policy change rolled back: {change_error}") from change_error
        self.preferred = preferred
        return states

    def current_mode(self):
        value = (self.directory / "policy-mode").read_text().strip()
        return value if value in {"adaptive", "split", "static", "slo"} else "static"

    def observe_business(self):
        try:
            sample = json.loads(Path("/var/tmp/mvq-course-demo/branch.ack.json").read_text())
            stamp = float(sample["at"])
            if not 0 <= time.time() - stamp <= 3:
                raise ValueError("stale edge confirmation")
            # A local supervisor reads the HQ HTTPS service without crossing either WAN tunnel.
            result = command("ip", "netns", "exec", "mvq-supervisor", "curl", "--noproxy", "*", "-fsS",
                             "--cacert", "/var/tmp/mvq-course-demo/tls.crt", "--max-time", ".6", "-o", "/dev/null",
                             "-w", "%{time_total}", "https://10.10.50.11:8445/health", timeout=0.8)
            local_ms = float(result.stdout) * 1000
            admission = json.loads(Path("/var/tmp/mvq-course-demo/branch.policy-state.json").read_text())
            queues = json.loads(command("ip", "netns", "exec", "mvq-br", "tc", "-s", "-j", "qdisc", "show",
                                       "dev", "wg-a").stdout)
            backlog = sum(q.get("backlog", 0) for q in queues if q.get("parent") in {"1:20", "1:30"})
            self.slo = {"ack_ms": sample["ack_ms"], "ack_at": stamp, "hq_health_ms": local_ms,
                        "oldest_pending_metadata_ms": admission.get("oldest_metadata_ms"),
                        "image_rate_mbps": admission.get("rate_mbps"),
                        "primary_queue_bytes": backlog, "fresh": True}
            if stamp != self.last_ack_at:
                self.last_ack_at = stamp
                congested = sample["ack_ms"] >= 450 and local_ms < 250 and backlog >= 4096
                self.business_bad_cycles = self.business_bad_cycles + 1 if congested else 0
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            self.business_bad_cycles = 0
            self.slo = {"fresh": False, "reason": str(exc)}

    def gather(self):
        probes = {path: self.pool.submit(probe, path) for path in PATHS}
        states = self.for_routers(router_state)
        for path, job in probes.items():
            try:
                self.windows[path].append(job.result())
            except subprocess.TimeoutExpired:
                self.windows[path].append(None)
        return states

    def tick(self):
        requested_mode = self.current_mode()
        if self.mode != requested_mode:
            # Restore the base preference also after a controller restart.
            self.switch(dict.fromkeys(BUSINESSES, "a"), require_both=False)
            self.mode = requested_mode
            self.bad_cycles = 0
            self.loss_cycles = 0
            self.backup_bad_cycles = 0
            self.healthy_since = None
            self.last_soft_at = None
            self.last_soft_time = None
            self.business_bad_cycles = 0
            self.last_ack_at = 0.0
            self.slo = {}
            self.preference_reason = "preferred_primary"
            for window in self.windows.values():
                window.clear()
        states = self.gather()
        paths = {path: as_metrics(window) for path, window in self.windows.items()}
        now = time.monotonic()
        both_paths_up = all(established(states, path) for path in PATHS)
        if self.mode == "slo":
            self.observe_business()
        if self.mode in {"adaptive", "split", "slo"} and both_paths_up:
            states = self.quality_decision(states, paths, now)
        else:
            # FRR withdraws a path on BFD Down without consulting probe timers.
            self.bad_cycles = 0
            self.loss_cycles = 0
            self.backup_bad_cycles = 0
            self.healthy_since = None
        self.publish(states, paths)

    def quality_decision(self, states, paths, now):
        can_use_a = paths["a"]["samples"] == WINDOW and paths["a"]["loss_pct"] == 0
        using_b = "b" in self.preferred.values()
        self.backup_bad_cycles = self.backup_bad_cycles + 1 if using_b and high_loss(paths["b"]) and can_use_a else 0
        self.loss_cycles = self.loss_cycles + 1 if high_loss(paths["a"]) and healthy(paths["b"]) else 0
        self.bad_cycles = self.bad_cycles + 1 if degraded(paths["a"]) and healthy(paths["b"]) else 0
        desired = None
        reason = None
        cooldown_over = self.last_soft_time is None or now - self.last_soft_time >= 10
        if self.backup_bad_cycles >= 3:
            desired, reason = dict.fromkeys(BUSINESSES, "a"), "backup_quality_rejected"
        elif self.loss_cycles >= 3:
            desired, reason = dict.fromkeys(BUSINESSES, "b"), "primary_loss_failover"
        elif (self.mode == "slo" and self.preferred["metadata"] == "a" and self.business_bad_cycles >= 3
              and healthy(paths["b"]) and cooldown_over):
            desired, reason = {"metadata": "b", "query": "b", "image": "a"}, "business_queue_congestion"
        elif self.preferred["metadata"] == "a" and self.bad_cycles >= 3 and cooldown_over:
            desired = dict.fromkeys(BUSINESSES, "b")
            if self.mode in {"split", "slo"}:
                desired["image"] = "a"
            reason = "business_split" if self.mode in {"split", "slo"} else "quality_failover"
        elif using_b:
            allow_return = (self.preference_reason != "business_queue_congestion" or
                            (self.slo.get("fresh") and self.slo.get("primary_queue_bytes", 4096) < 4096))
            if healthy(paths["a"]) and allow_return:
                if self.healthy_since is None:
                    self.healthy_since = now
            else:
                self.healthy_since = None
            if self.healthy_since is not None and now - self.healthy_since >= 5 and cooldown_over:
                desired, reason = dict.fromkeys(BUSINESSES, "a"), "quality_recovered"
        if desired is not None and desired != self.preferred:
            states = self.switch(desired, require_both=True)
            self.preference_reason = reason
            self.last_soft_at, self.last_soft_time = time.time(), time.monotonic()
            self.bad_cycles = self.loss_cycles = self.backup_bad_cycles = 0
            self.healthy_since = None
        return states

    def publish(self, states, paths, error=None):
        for path in PATHS:
            paths[path].update(states.get("mvq-br", {}).get("paths", {}).get(path, {}))
        fib = {router: value["fib"] for router, value in states.items()}
        businesses = business_fibs(states)
        active = fib.get("mvq-br", {}).get("10.10.50.0/24")
        consistent = len(states) == len(ROUTERS) and all(
            states[router]["fib"][prefix] == preferred_route(self.preferred[business], states)
            for router, groups in PREFIX_GROUPS.items() for prefix, business in groups.items())
        reason = self.preference_reason
        if error:
            reason = "policy_error"
        elif not consistent:
            reason = "route_transition"
        elif active is None:
            reason = "both_unavailable" if not any(established(states, path) for path in PATHS) else "route_transition"
        elif any(businesses[business] != preferred for business, preferred in self.preferred.items()):
            reason = "hard_failover"
        now = time.time()
        if len(states) == len(ROUTERS):
            forward, returned = BUSINESSES["metadata"]
            no_metadata_routes = (fib["mvq-br"][forward] is None and fib["mvq-hq"][returned] is None)
            if no_metadata_routes:
                self.metadata_fib_outage = True
            elif businesses["metadata"] != "none" and self.metadata_fib_outage:
                self.metadata_recovered_at = now
                self.metadata_fib_outage = False
        observation = {"mode": self.mode, "active_path": active, "preferred_path": self.preferred["metadata"], "reason": reason,
                       "business_paths": businesses, "preferred_business_paths": self.preferred.copy(),
                       "fib": {router: {prefix: routes[prefix] for prefix in LEGACY_PREFIXES[router]}
                               for router, routes in fib.items()},
                       "service_fib": {router: {prefix: route for prefix, route in routes.items()
                                                if prefix not in LEGACY_PREFIXES[router]}
                                       for router, routes in fib.items()},
                       "bfd": {path: value.get("bfd") for path, value in paths.items()},
                       "bgp": {path: value.get("bgp") for path, value in paths.items()}, "error": error,
                       "metadata_recovered_at": self.metadata_recovered_at, "metadata_fib_outage": self.metadata_fib_outage}
        document = {**observation, "paths": paths, "updated_at": now, "last_switch_at": self.last_soft_at,
                     "bad_cycles": self.bad_cycles, "business_observation": self.slo,
                     "business_bad_cycles": self.business_bad_cycles}
        temporary = self.directory / "policy.json.tmp"
        temporary.write_text(json.dumps(document) + "\n", encoding="utf-8")
        temporary.replace(self.directory / "policy.json")
        if observation != self.last_observation:
            with (self.directory / "policy-events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"at": now, **document}) + "\n")
            self.last_observation = observation

    def run(self):
        while True:
            start = time.monotonic()
            try:
                self.tick()
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                self.bad_cycles = 0
                self.loss_cycles = 0
                self.backup_bad_cycles = 0
                self.healthy_since = None
                self.publish({}, {path: as_metrics(window) for path, window in self.windows.items()}, str(error))
            time.sleep(max(0, PERIOD - (time.monotonic() - start)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    Policy(args.state_dir).run()


if __name__ == "__main__":
    main()
