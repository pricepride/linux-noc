#!/usr/bin/env python3
"""
00 리눅스 서버 통합 관제 웹 서버 (Zero-dependency Python 3)
실제 리눅스 시스템(/proc, df, ss, ps, systemctl, journalctl)에서 메트릭을 수집해
PC 브라우저에서 접속 가능한 관제 대시보드를 제공합니다.
"""

import argparse
import json
import os
import platform
import shutil
import socket
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent

ALLOWED_DIAG_CMDS = {
    "uptime": ["uptime"],
    "free -h": ["free", "-h"],
    "df -h": ["df", "-h", "-x", "tmpfs", "-x", "devtmpfs", "-x", "squashfs"],
    "ss -tulpn": ["ss", "-tulpn"],
    "uname -a": ["uname", "-a"],
    "ip -br a": ["ip", "-br", "a"],
    "systemctl --failed": ["systemctl", "--failed", "--no-pager"],
    "last -n 5": ["last", "-n", "5"],
}


def run_cmd(cmd, timeout=3):
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except Exception as e:
        return -1, "", str(e)


class LinuxTelemetryCollector:
    """Thread-safe Linux /proc & system command collector."""

    def __init__(self):
        self.lock = threading.Lock()
        self.prev_cpu = self._read_proc_stat()
        self.prev_net = self._read_proc_net_dev()
        self.prev_disk = self._read_proc_diskstats()
        self.prev_ts = time.monotonic()
        self.os_name = self._read_os_name()

    def _read_os_name(self):
        try:
            with open("/etc/os-release", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("PRETTY_NAME="):
                        return line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
        return f"{platform.system()} {platform.release()}"

    def _read_proc_stat(self):
        cpus = {}
        try:
            with open("/proc/stat", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("cpu"):
                        parts = line.split()
                        name = parts[0]
                        vals = [int(x) for x in parts[1:9]]
                        while len(vals) < 8:
                            vals.append(0)
                        cpus[name] = vals
        except OSError:
            pass
        return cpus

    def _read_proc_net_dev(self):
        rx_total = 0
        tx_total = 0
        per_nic = {}
        try:
            with open("/proc/net/dev", "r", encoding="utf-8") as f:
                for line in f.readlines()[2:]:
                    if ":" not in line:
                        continue
                    iface, data = line.split(":", 1)
                    iface = iface.strip()
                    cols = data.split()
                    if len(cols) < 10:
                        continue
                    rx_bytes = int(cols[0])
                    tx_bytes = int(cols[8])
                    per_nic[iface] = {"rx_bytes": rx_bytes, "tx_bytes": tx_bytes}
                    if iface != "lo":
                        rx_total += rx_bytes
                        tx_total += tx_bytes
        except OSError:
            pass
        return {"rx_total": rx_total, "tx_total": tx_total, "per_nic": per_nic}

    def _read_proc_diskstats(self):
        read_sectors = 0
        write_sectors = 0
        ios = 0
        try:
            with open("/proc/diskstats", "r", encoding="utf-8") as f:
                for line in f:
                    cols = line.split()
                    if len(cols) < 14:
                        continue
                    dev = cols[2]
                    # Skip loop, ram, and partition numbers to avoid double counting
                    if dev.startswith(("loop", "ram", "dm-")):
                        continue
                    if dev.startswith(("sd", "vd", "xvd")) and dev[-1].isdigit():
                        continue
                    if dev.startswith("nvme") and "p" in dev.split("n")[-1]:
                        continue
                    ios += int(cols[3]) + int(cols[7])
                    read_sectors += int(cols[5])
                    write_sectors += int(cols[9])
        except OSError:
            pass
        return {"read_sectors": read_sectors, "write_sectors": write_sectors, "ios": ios}

    def _read_cpu_temp(self):
        try:
            thermal_dir = Path("/sys/class/thermal")
            if thermal_dir.exists():
                for zone in sorted(thermal_dir.glob("thermal_zone*")):
                    temp_file = zone / "temp"
                    if temp_file.exists():
                        raw = int(temp_file.read_text().strip())
                        if 1000 < raw < 120000:
                            return round(raw / 1000.0, 1)
        except Exception:
            pass
        return None

    def _read_memory(self):
        info = {}
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split(":")
                    if len(parts) == 2:
                        val = int(parts[1].strip().split()[0]) * 1024  # bytes
                        info[parts[0].strip()] = val
        except OSError:
            pass
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        used = max(0, total - avail)
        cached = info.get("Cached", 0) + info.get("Buffers", 0)
        swap_total = info.get("SwapTotal", 0)
        swap_free = info.get("SwapFree", 0)
        swap_used = max(0, swap_total - swap_free)
        return {
            "total_gb": round(total / (1024**3), 2),
            "used_gb": round(used / (1024**3), 2),
            "cached_gb": round(cached / (1024**3), 2),
            "pct": round((used / total) * 100, 1) if total else 0.0,
            "swap_pct": round((swap_used / swap_total) * 100, 1) if swap_total else 0.0,
            "swap_used_gb": round(swap_used / (1024**3), 2),
            "swap_total_gb": round(swap_total / (1024**3), 2),
        }

    def _read_uptime_and_load(self):
        uptime_str = "-"
        try:
            secs = int(float(Path("/proc/uptime").read_text().split()[0]))
            days, rem = divmod(secs, 86400)
            hours, rem = divmod(rem, 3600)
            mins = rem // 60
            uptime_str = f"{days}d {hours}h {mins}m"
        except Exception:
            pass

        load = [0.0, 0.0, 0.0]
        tasks = {"running": 0, "total": 0}
        try:
            parts = Path("/proc/loadavg").read_text().split()
            load = [float(parts[0]), float(parts[1]), float(parts[2])]
            if "/" in parts[3]:
                r, t = parts[3].split("/")
                tasks = {"running": int(r), "total": int(t)}
        except Exception:
            pass
        return uptime_str, load, tasks

    def _read_mounts(self):
        mounts = []
        code, out, _ = run_cmd([
            "df", "-B1", "-x", "tmpfs", "-x", "devtmpfs", "-x", "squashfs",
            "-x", "overlay", "--output=source,fstype,size,used,pcent,target"
        ])
        if code != 0 or not out:
            return mounts

        inodes = {}
        icode, iout, _ = run_cmd(["df", "-i", "--output=ipcent,target"])
        if icode == 0 and iout:
            for line in iout.splitlines()[1:]:
                p = line.split()
                if len(p) >= 2:
                    inodes[p[-1]] = p[0].replace("%", "")

        seen = set()
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 6:
                continue
            dev, fs, size_b, used_b, pcent, target = parts[0], parts[1], int(parts[2]), int(parts[3]), parts[4], " ".join(parts[5:])
            if target in seen or size_b == 0:
                continue
            seen.add(target)
            pct = int(pcent.replace("%", "")) if pcent.replace("%", "").isdigit() else round(used_b / size_b * 100)
            mounts.append({
                "path": target,
                "fs": fs,
                "dev": dev,
                "used_gb": round(used_b / (1024**3), 1),
                "total_gb": round(size_b / (1024**3), 1),
                "pct": pct,
                "inode": inodes.get(target, "-"),
            })
        return mounts[:8]

    def _read_nics(self, per_nic_bytes):
        nics = []
        code, out, _ = run_cmd(["ip", "-j", "addr"])
        if code == 0 and out:
            try:
                data = json.loads(out)
                for iface in data:
                    name = iface.get("ifname", "")
                    if name == "lo":
                        continue
                    state = iface.get("operstate", "UNKNOWN")
                    ips = []
                    for addr in iface.get("addr_info", []):
                        if addr.get("family") == "inet":
                            ips.append(f"{addr.get('local')}/{addr.get('prefixlen')}")
                    stats = per_nic_bytes.get(name, {"rx_bytes": 0, "tx_bytes": 0})
                    nics.append({
                        "name": name,
                        "ip": ips[0] if ips else "-",
                        "state": state,
                        "rx": self._fmt_bytes(stats["rx_bytes"]),
                        "tx": self._fmt_bytes(stats["tx_bytes"]),
                    })
            except Exception:
                pass
        return nics[:6]

    def _fmt_bytes(self, b):
        for unit in ["B", "KB", "MB", "GB", "TB"]:
            if b < 1024:
                return f"{b:.1f} {unit}"
            b /= 1024.0
        return f"{b:.1f} PB"

    def _read_ports_and_tcp(self):
        ports = []
        code, out, _ = run_cmd(["ss", "-tulnp"])
        if code == 0 and out:
            seen = set()
            for line in out.splitlines()[1:]:
                cols = line.split()
                if len(cols) < 5:
                    continue
                proto = cols[0]
                local = cols[4]
                port = local.rsplit(":", 1)[-1]
                if not port.isdigit():
                    continue
                svc = ""
                if len(cols) >= 7 and 'users:(("' in cols[6]:
                    svc = cols[6].split('users:(("', 1)[1].split('"', 1)[0]
                key = (proto, port)
                if key not in seen:
                    seen.add(key)
                    ports.append({"port": int(port), "proto": proto, "svc": svc or "listen"})

        tcp_count = 0
        c2, o2, _ = run_cmd(["ss", "-tan"])
        if c2 == 0 and o2:
            tcp_count = max(0, len(o2.splitlines()) - 1)
        return sorted(ports, key=lambda x: x["port"])[:14], tcp_count

    def _read_security(self):
        ssh_sessions = 0
        c1, o1, _ = run_cmd(["who"])
        if c1 == 0 and o1:
            ssh_sessions = len(o1.splitlines())
        fw_status = "확인 불가"
        if shutil.which("ufw"):
            c2, o2, _ = run_cmd(["ufw", "status"])
            if c2 == 0:
                fw_status = "UFW 활성" if "Status: active" in o2 else "UFW 비활성"
            else:
                fw_status = "UFW (권한 필요)"
        return {"ssh_sessions": ssh_sessions, "firewall": fw_status}

    def collect_metrics(self):
        with self.lock:
            now = time.monotonic()
            dt = max(0.2, now - self.prev_ts)
            cur_cpu = self._read_proc_stat()
            cur_net = self._read_proc_net_dev()
            cur_disk = self._read_proc_diskstats()

            # CPU delta
            def calc_cpu(prev, cur):
                if not prev or not cur:
                    return 0.0, 0.0, 0.0, 0.0
                d = [max(0, cur[i] - prev[i]) for i in range(8)]
                total = sum(d)
                if total == 0:
                    return 0.0, 0.0, 0.0, 0.0
                idle = d[3] + d[4]
                used_pct = (total - idle) / total * 100.0
                usr_pct = (d[0] + d[1]) / total * 100.0
                sys_pct = (d[2] + d[5] + d[6]) / total * 100.0
                io_pct = d[4] / total * 100.0
                return round(used_pct, 1), round(usr_pct, 1), round(sys_pct, 1), round(io_pct, 1)

            total_pct, usr_pct, sys_pct, io_pct = calc_cpu(self.prev_cpu.get("cpu"), cur_cpu.get("cpu"))
            per_core = []
            core_keys = sorted(
                [k for k in cur_cpu.keys() if k != "cpu" and k[3:].isdigit()],
                key=lambda k: int(k[3:]),
            )
            for k in core_keys:
                pct, _, _, _ = calc_cpu(self.prev_cpu.get(k), cur_cpu.get(k))
                per_core.append({"core": k.upper(), "pct": pct})

            # Network delta (Mbps)
            rx_mbps = round(max(0, cur_net["rx_total"] - self.prev_net["rx_total"]) * 8 / dt / 1_000_000, 2)
            tx_mbps = round(max(0, cur_net["tx_total"] - self.prev_net["tx_total"]) * 8 / dt / 1_000_000, 2)

            # Disk delta (MB/s, 1 sector = 512 bytes)
            read_mbs = round(max(0, cur_disk["read_sectors"] - self.prev_disk["read_sectors"]) * 512 / dt / (1024**2), 2)
            write_mbs = round(max(0, cur_disk["write_sectors"] - self.prev_disk["write_sectors"]) * 512 / dt / (1024**2), 2)
            iops = round(max(0, cur_disk["ios"] - self.prev_disk["ios"]) / dt, 1)

            self.prev_cpu = cur_cpu
            self.prev_net = cur_net
            self.prev_disk = cur_disk
            self.prev_ts = now

        mem = self._read_memory()
        uptime_str, load, tasks = self._read_uptime_and_load()
        mounts = self._read_mounts()
        nics = self._read_nics(cur_net["per_nic"])
        ports, tcp_count = self._read_ports_and_tcp()
        security = self._read_security()
        temp = self._read_cpu_temp()

        alerts = []
        for m in mounts:
            if m["pct"] >= 85:
                alerts.append({"level": "CRIT", "text": f"{m['path']} 파티션 사용량이 {m['pct']}%입니다 (위험 임계치 85% 초과)."})
            elif m["pct"] >= 80:
                alerts.append({"level": "WARN", "text": f"{m['path']} 파티션 사용량이 {m['pct']}%입니다 (주의 임계치 80% 초과)."})
        if total_pct >= 85:
            alerts.append({"level": "WARN", "text": f"CPU 사용률이 {total_pct}%로 높습니다."})
        if mem["pct"] >= 88:
            alerts.append({"level": "WARN", "text": f"메모리 사용률이 {mem['pct']}%입니다."})

        return {
            "host": {
                "hostname": socket.gethostname(),
                "os": self.os_name,
                "kernel": platform.release(),
                "arch": platform.machine(),
                "uptime": uptime_str,
                "cores": len(per_core) or os.cpu_count() or 1,
                "ip": nics[0]["ip"].split("/")[0] if nics and nics[0]["ip"] != "-" else "127.0.0.1",
            },
            "cpu": {
                "pct": total_pct,
                "usr": usr_pct,
                "sys": sys_pct,
                "iowait": io_pct,
                "temp": temp,
                "per_core": per_core,
            },
            "mem": mem,
            "disk": {
                "read_mbs": read_mbs,
                "write_mbs": write_mbs,
                "total_mbs": round(read_mbs + write_mbs, 2),
                "iops": iops,
            },
            "net": {
                "rx_mbps": rx_mbps,
                "tx_mbps": tx_mbps,
                "total_mbps": round(rx_mbps + tx_mbps, 2),
                "tcp_connections": tcp_count,
                "nics": nics,
                "ports": ports,
            },
            "load": {"m1": load[0], "m5": load[1], "m15": load[2]},
            "tasks": tasks,
            "mounts": mounts,
            "security": security,
            "alerts": alerts,
            "timestamp": time.strftime("%H:%M:%S"),
        }

    def collect_services(self):
        if not shutil.which("systemctl"):
            return {"available": False, "reason": "systemctl을 찾을 수 없습니다.", "services": []}
        code, out, err = run_cmd([
            "systemctl", "list-units", "--type=service", "--all", "--no-pager", "--no-legend", "--plain"
        ])
        if code != 0:
            return {"available": False, "reason": err or "systemd가 활성화되어 있지 않은 환경(컨테이너 등)입니다.", "services": []}
        services = []
        for line in out.splitlines():
            parts = line.split(None, 4)
            if len(parts) < 4:
                continue
            unit, load_st, active_st, sub_st = parts[0], parts[1], parts[2], parts[3]
            desc = parts[4] if len(parts) > 4 else ""
            if load_st == "not-found":
                continue
            services.append({
                "name": unit,
                "status": active_st,
                "sub": sub_st,
                "desc": desc,
            })
        # Sort active/failed first
        order = {"failed": 0, "active": 1, "activating": 2, "inactive": 3}
        services.sort(key=lambda s: (order.get(s["status"], 9), s["name"]))
        return {"available": True, "services": services[:40]}

    def collect_processes(self):
        code, out, _ = run_cmd([
            "ps", "-eo", "pid,user:16,pcpu,pmem,rss,stat,args", "--sort=-pcpu"
        ])
        procs = []
        if code == 0 and out:
            for line in out.splitlines()[1:31]:
                parts = line.split(None, 6)
                if len(parts) < 7:
                    continue
                rss_kb = int(parts[4]) if parts[4].isdigit() else 0
                rss_str = f"{rss_kb / 1024:.1f} MB" if rss_kb < 1024 * 1024 else f"{rss_kb / (1024**2):.2f} GB"
                procs.append({
                    "pid": int(parts[0]),
                    "user": parts[1],
                    "cpu": float(parts[2]),
                    "mem": float(parts[3]),
                    "rss": rss_str,
                    "state": parts[5],
                    "cmd": parts[6],
                })
        return {"processes": procs}

    def collect_logs(self, lines=60):
        entries = []
        if shutil.which("journalctl"):
            code, out, _ = run_cmd(["journalctl", "-n", str(lines), "--no-pager", "-o", "short-iso"])
            if code == 0 and out:
                for line in out.splitlines():
                    entries.append(self._parse_log_line(line))
                return {"source": "journalctl", "logs": entries}

        # Fallback: /var/log/syslog or dmesg
        for path in ["/var/log/syslog", "/var/log/messages"]:
            p = Path(path)
            if p.exists() and os.access(p, os.R_OK):
                try:
                    raw = p.read_text(errors="ignore").splitlines()[-lines:]
                    return {"source": path, "logs": [self._parse_log_line(l) for l in raw]}
                except Exception:
                    pass

        code, out, _ = run_cmd(["dmesg", "-T"])
        if code == 0 and out:
            raw = out.splitlines()[-lines:]
            return {"source": "dmesg", "logs": [self._parse_log_line(l) for l in raw]}

        return {
            "source": "none",
            "logs": [{"ts": time.strftime("%H:%M:%S"), "lvl": "INFO", "unit": "system", "msg": "시스템 로그 접근 권한이 없거나 journald가 실행 중이 아닙니다 (sudo로 실행 시 전체 로그 조회 가능)."}],
        }

    def _parse_log_line(self, line):
        lower = line.lower()
        lvl = "INFO"
        if any(k in lower for k in ["error", "err", "fail", "crit", "panic", "segfault"]):
            lvl = "ERROR"
        elif any(k in lower for k in ["warn", "timeout", "denied"]):
            lvl = "WARN"
        elif any(k in lower for k in ["ssh", "auth", "sudo", "pam_unix", "login"]):
            lvl = "AUTH"

        parts = line.split(None, 3)
        if len(parts) >= 4:
            ts = parts[0][-8:] if len(parts[0]) >= 8 else parts[0]
            unit = parts[2].rstrip(":")
            msg = parts[3]
            return {"ts": ts, "lvl": lvl, "unit": unit[:18], "msg": msg}
        return {"ts": time.strftime("%H:%M:%S"), "lvl": lvl, "unit": "sys", "msg": line}


def make_handler(collector, allow_control, auth_token):
    class NOCHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            # Keep stdout clean
            pass

        def _send_json(self, payload, status=HTTPStatus.OK):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self):
            if not auth_token:
                return True
            hdr = self.headers.get("X-NOC-Token", "")
            qs = parse_qs(urlparse(self.path).query)
            if hdr == auth_token or qs.get("token", [""])[0] == auth_token:
                return True
            self._send_json({"error": "인증 토큰이 필요합니다."}, HTTPStatus.UNAUTHORIZED)
            return False

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/" or path == "/index.html":
                html_path = BASE_DIR / "index.html"
                content = html_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            if not self._check_auth():
                return

            if path == "/api/config":
                self._send_json({"allow_control": allow_control, "auth_required": bool(auth_token)})
            elif path == "/api/metrics":
                self._send_json(collector.collect_metrics())
            elif path == "/api/services":
                self._send_json(collector.collect_services())
            elif path == "/api/processes":
                self._send_json(collector.collect_processes())
            elif path == "/api/logs":
                qs = parse_qs(parsed.query)
                lines = min(200, max(10, int(qs.get("lines", ["60"])[0])))
                self._send_json(collector.collect_logs(lines=lines))
            else:
                self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self):
            if not self._check_auth():
                return

            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(min(length, 16384)) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                self._send_json({"error": "잘못된 JSON 요청입니다."}, HTTPStatus.BAD_REQUEST)
                return

            path = urlparse(self.path).path

            if path == "/api/diag":
                cmd_key = str(body.get("cmd", "")).strip()
                if cmd_key == "help":
                    self._send_json({"output": "지원 진단 명령어: " + ", ".join(ALLOWED_DIAG_CMDS.keys())})
                    return
                if cmd_key not in ALLOWED_DIAG_CMDS:
                    self._send_json({
                        "output": f"허용되지 않은 명령어입니다: '{cmd_key}'\n지원 명령어: {', '.join(ALLOWED_DIAG_CMDS.keys())}"
                    })
                    return
                code, out, err = run_cmd(ALLOWED_DIAG_CMDS[cmd_key], timeout=5)
                self._send_json({"code": code, "output": out or err or "(출력 없음)"})
                return

            if path == "/api/services/action":
                if not allow_control:
                    self._send_json({
                        "error": "현재 읽기 전용 모드입니다. 서비스 제어를 켜려면 서버를 --allow-control 옵션으로 실행하세요."
                    }, HTTPStatus.FORBIDDEN)
                    return
                unit = str(body.get("unit", "")).strip()
                action = str(body.get("action", "")).strip()
                if action not in ("start", "stop", "restart") or not unit.endswith(".service"):
                    self._send_json({"error": "유효하지 않은 서비스 제어 요청입니다."}, HTTPStatus.BAD_REQUEST)
                    return
                code, out, err = run_cmd(["systemctl", action, unit], timeout=10)
                if code == 0:
                    self._send_json({"ok": True, "message": f"{unit} {action} 완료"})
                else:
                    self._send_json({"error": err or f"{unit} {action} 실패 (root/sudo 권한 확인 필요)"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    return NOCHandler


def get_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main():
    parser = argparse.ArgumentParser(description="00 리눅스 서버 통합 관제 웹 서버")
    parser.add_argument("--host", default="0.0.0.0", help="바인드 호스트 (기본: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8080, help="포트 번호 (기본: 8080)")
    parser.add_argument("--allow-control", action="store_true", help="Systemd 서비스 시작/중지/재시작 허용")
    parser.add_argument("--token", default="", help="접속 보호용 토큰 (선택)")
    args = parser.parse_args()

    collector = LinuxTelemetryCollector()
    time.sleep(0.25)  # Warm up delta counters
    handler = make_handler(collector, args.allow_control, args.token)
    server = ThreadingHTTPServer((args.host, args.port), handler)

    lan_ip = get_lan_ip()
    mode = "제어 가능 (--allow-control)" if args.allow_control else "읽기 전용 (안전 모드)"
    print("=" * 62)
    print("  00 리눅스 서버 통합 관제 콘솔 (NOC) 시작됨")
    print(f"  PC 브라우저 접속 주소 : http://{lan_ip}:{args.port}")
    print(f"  로컬 접속 주소        : http://127.0.0.1:{args.port}")
    print(f"  운영 모드             : {mode}")
    print("=" * 62)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n관제 서버를 종료합니다.")
        server.server_close()


if __name__ == "__main__":
    main()
