#!/usr/bin/env python3
import json
import re
import subprocess
import threading
import urllib.parse
import uuid
from queue import Queue
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "dnf-updates.json"
REPOSITORY_RE = re.compile(
    r"^\s*(?P<name>\S+)\s+(?P<arch>\S+)\s+(?P<version>\S+)\s+"
    r"(?P<repo>\S+)\s+(?P<size>[\d.]+\s+(?:B|KiB|MiB|GiB))\s*$"
)
COUNT_RE = re.compile(r"^ (Installing|Upgrading|Replacing|Removing):\s+(\d+) packages", re.MULTILINE)
TOTAL_RE = re.compile(r"^Total size of inbound packages is ([^.]+\b)", re.MULTILINE)
DOWNLOAD_SIZE_RE = re.compile(
    r"^Total (?:download|inbound) size:\s*(?P<size>[\d.]+\s*(?:[KMGT]?i?B|[KMGT])(?:\b|$))",
    re.MULTILINE | re.IGNORECASE,
)
EXTRA_RE = re.compile(
    r"^After this operation, (.+?) extra will be used "
    r"\(install (.+?), remove (.+?)\)\.",
    re.MULTILINE,
)
UPGRADE_JOBS = {}
UPGRADE_JOBS_LOCK = threading.Lock()
UPGRADE_QUEUE = Queue()
UPGRADE_WORKER = None
UPGRADE_WORKER_LOCK = threading.Lock()
REFRESH_LOCK = threading.Lock()


def parse_size(size_text):
    match = re.match(r"([\d.]+)\s*([KMGT]?i?B|[KMGT])", size_text.strip(), re.IGNORECASE)
    if not match:
        return 0
    value = float(match.group(1))
    unit = match.group(2).upper()
    multipliers = {
        "B": 1,
        "K": 1024,
        "KB": 1024,
        "KIB": 1024,
        "M": 1024 ** 2,
        "MB": 1024 ** 2,
        "MIB": 1024 ** 2,
        "G": 1024 ** 3,
        "GB": 1024 ** 3,
        "GIB": 1024 ** 3,
        "T": 1024 ** 4,
        "TB": 1024 ** 4,
        "TIB": 1024 ** 4,
    }
    return int(value * multipliers.get(unit, 1))


def format_size(byte_size):
    if byte_size >= 1024 ** 3:
        return f"{byte_size / 1024 ** 3:.1f} GiB"
    if byte_size >= 1024 ** 2:
        return f"{byte_size / 1024 ** 2:.1f} MiB"
    if byte_size >= 1024:
        return f"{byte_size / 1024:.1f} KiB"
    return f"{byte_size} B"


def get_advisories():
    try:
        result = subprocess.run(
            ["dnf5", "updateinfo", "list", "--json", "--available"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            return {}
        advisories = json.loads(result.stdout)
    except (json.JSONDecodeError, subprocess.TimeoutExpired, FileNotFoundError):
        return {}

    by_package = {}
    for advisory in advisories:
        nevra = advisory.get("nevra", "")
        package_name = nevra
        if "." in package_name:
            package_name = package_name.rsplit(".", 1)[0]
        match = re.match(r"^(.+)-[^-]+-[^-]+$", package_name)
        if match:
            package_name = match.group(1)
        existing = by_package.get(package_name)
        priority = (advisory.get("type", "other").lower(),
                    advisory.get("severity", "none").lower())
        if existing:
            existing_priority = (existing["type"].lower(), existing["severity"].lower())
            priority_rank = {"critical": 5, "important": 4, "moderate": 3,
                             "low": 2, "none": 1}
            if priority_rank.get(priority[1], 0) > priority_rank.get(existing_priority[1], 0):
                by_package[package_name] = {
                    "advisory": advisory.get("name", ""),
                    "type": advisory.get("type", "other"),
                    "severity": advisory.get("severity", "None"),
                }
        else:
            by_package[package_name] = {
                "advisory": advisory.get("name", ""),
                "type": advisory.get("type", "other"),
                "severity": advisory.get("severity", "None"),
            }
    return by_package


def apply_advisories(data):
    advisories = get_advisories()
    for package in data.get("packages", []):
        package.update(advisories.get(package["name"], {
            "advisory": "",
            "type": "unclassified",
            "severity": "None",
        }))
    return data


def parse_dnf(output):
    upgrades = []
    removed = {}
    current = None
    pending = None

    for line in output.splitlines():
        if line.strip() == "Upgrading:":
            current = "upgrading"
            continue
        if line.strip() in ("Installing:", "Replacing:", "Removing:"):
            if line.strip() == "Installing:":
                current = "installing"
            elif line.strip() == "Replacing:":
                current = "replacing"
            elif line.strip() == "Removing:":
                current = "removing"
            else:
                current = None
            continue
        if line.strip() == "Transaction Summary:":
            current = None
            continue

        replace_match = re.match(
            r"^\s+replacing\s+\S+\s+(?:\S+)\s+(?P<version>\S+)",
            line,
        )
        if replace_match and current == "upgrading" and pending:
            pending["old_version"] = replace_match.group("version").lstrip("0:")
            continue

        match = REPOSITORY_RE.match(line)
        if not match or current not in ("upgrading", "installing", "replacing", "removing"):
            continue

        data = match.groupdict()
        package = {
            "name": data["name"],
            "arch": data["arch"],
            "version": data["version"].lstrip("0:"),
            "repository": data["repo"],
            "size": data["size"].strip(),
            "old_version": "",
        }
        key = (package["name"], package["arch"])
        if current == "removing":
            removed[key] = package["version"]
            continue
        if current in ("upgrading", "installing", "replacing"):
            existing = next(
                (item for item in upgrades if (item["name"], item["arch"]) == key),
                None,
            )
            if existing:
                existing["version"] = package["version"]
                existing["size"] = package["size"]
                existing["repository"] = package["repository"]
            else:
                upgrades.append(package)

    for package in upgrades:
        key = (package["name"], package["arch"])
        if key in removed:
            package["old_version"] = removed[key]

    counts = {name: int(count) for name, count in COUNT_RE.findall(output)}
    total_match = TOTAL_RE.search(output)
    download_match = DOWNLOAD_SIZE_RE.search(output)
    extra_match = EXTRA_RE.search(output)
    package_total = sum(parse_size(package["size"]) for package in upgrades)
    if package_total:
        download_size = format_size(package_total)
    elif total_match:
        download_size = total_match.group(1).strip()
    elif download_match:
        download_size = download_match.group("size").strip()
    else:
        download_size = "0 MiB"

    return {
        "packages": upgrades,
        "count": len(upgrades),
        "installing": counts.get("Installing", 0),
        "replacing": counts.get("Replacing", 0),
        "removing": counts.get("Removing", 0),
        "download_size": download_size,
        "extra_size": extra_match.group(1).strip() if extra_match else "0 MiB",
        "install_size": extra_match.group(2).strip() if extra_match else "0 MiB",
        "remove_size": extra_match.group(3).strip() if extra_match else "0 MiB",
    }


def refresh_updates():
    with REFRESH_LOCK:
        command = [
            "dnf", "upgrade", "--assumeno", "--skip-file-locks",
            "--setopt=keepcache=true",
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=240)
        output = result.stdout + "\n" + result.stderr
        data = parse_dnf(output)
        apply_advisories(data)
        data["error"] = None if data["count"] else (
            "No upgrades found" if result.returncode in (0, 1) else output[-4000:]
        )
        CACHE.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return data


def get_updates(refresh=False):
    if refresh or not CACHE.exists():
        return refresh_updates()
    try:
        data = json.loads(CACHE.read_text(encoding="utf-8"))
        apply_advisories(data)
        package_total = sum(
            parse_size(package.get("size", ""))
            for package in data.get("packages", [])
        )
        if package_total:
            data["download_size"] = format_size(package_total)
        return data
    except json.JSONDecodeError:
        return refresh_updates()


def start_upgrade(package=None):
    if package and not re.fullmatch(r"[A-Za-z0-9_.+@:-]+", package):
        raise ValueError("Invalid package name")
    job_id = uuid.uuid4().hex
    with UPGRADE_JOBS_LOCK:
        UPGRADE_JOBS[job_id] = {"status": "running", "package": package}
    UPGRADE_QUEUE.put((job_id, package or ""))
    ensure_upgrade_worker()
    return job_id


def ensure_upgrade_worker():
    global UPGRADE_WORKER
    with UPGRADE_WORKER_LOCK:
        if UPGRADE_WORKER and UPGRADE_WORKER.is_alive():
            return
        UPGRADE_WORKER = threading.Thread(target=upgrade_worker, daemon=True)
        UPGRADE_WORKER.start()


def upgrade_worker():
    command = [
        "pkexec", "sh", "-c",
        (
            "while IFS= read -r package; do "
            "if [ -n \"$package\" ]; then "
            "dnf -y upgrade \"$package\" >/dev/null 2>&1; "
            "else dnf -y upgrade >/dev/null 2>&1; fi; "
            "return_code=$?; "
            "printf '__UPDATER_DONE__:%s\\n' \"$return_code\"; "
            "done"
        ),
    ]
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, bufsize=1,
    )
    while True:
        job_id, package = UPGRADE_QUEUE.get()
        try:
            if process.poll() is not None:
                raise RuntimeError("The authenticated package worker stopped")
            process.stdin.write(package + "\n")
            process.stdin.flush()
            marker = process.stdout.readline().strip()
            match = re.fullmatch(r"__UPDATER_DONE__:(\d+)", marker)
            if not match:
                raise RuntimeError("The package worker returned an invalid status")
            return_code = int(match.group(1))
            if return_code == 0:
                refresh_updates()
            with UPGRADE_JOBS_LOCK:
                job = UPGRADE_JOBS[job_id]
                job["status"] = "completed" if return_code == 0 else "failed"
                job["returncode"] = return_code
                if return_code != 0:
                    job["error"] = "Package update failed"
        except Exception as exc:
            with UPGRADE_JOBS_LOCK:
                job = UPGRADE_JOBS[job_id]
                job["status"] = "failed"
                job["error"] = str(exc)
            if process.poll() is not None:
                break
        finally:
            UPGRADE_QUEUE.task_done()


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def json_response(self, data, status=200):
        body = json.dumps(data).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/updates":
            refresh = urllib.parse.parse_qs(parsed.query).get("refresh") == ["1"]
            try:
                self.json_response(get_updates(refresh))
            except Exception as exc:
                self.json_response({"error": str(exc), "packages": [], "count": 0}, 500)
            return
        if parsed.path == "/api/upgrade/status":
            job_id = urllib.parse.parse_qs(parsed.query).get("job", [None])[0]
            with UPGRADE_JOBS_LOCK:
                job = UPGRADE_JOBS.get(job_id)
            if not job:
                self.json_response({"error": "Upgrade job not found"}, 404)
            else:
                self.json_response(job)
            return
        super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/api/refresh", "/api/upgrade"):
            self.json_response({"error": "Not found"}, 404)
            return

        try:
            if parsed.path == "/api/refresh":
                data = refresh_updates()
                self.json_response(data)
                return

            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            package = payload.get("package")
            job_id = start_upgrade(package)
            self.json_response({"started": True, "job": job_id, "package": package})
        except Exception as exc:
            self.json_response({"error": str(exc)}, 500)


if __name__ == "__main__":
    class ReusableHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True

    try:
        server = ReusableHTTPServer(("127.0.0.1", 4173), Handler)
    except OSError as exc:
        if exc.errno == 98:
            print(
                "Server is already running at http://127.0.0.1:4173\n"
                "Stop the existing process before starting another one."
            )
        else:
            print(f"Could not start server: {exc}")
        raise SystemExit(0)
    print("Fedora Software running at http://127.0.0.1:4173")
    server.serve_forever()
