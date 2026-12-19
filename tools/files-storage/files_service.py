#!/usr/bin/env python3
import json
import os
import re
import secrets
import string
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.environ.get("FILES_HOST", "127.0.0.1")
PORT = int(os.environ.get("FILES_PORT", "8767"))
PUBLIC_URL = os.environ.get("FILES_PUBLIC_URL", "https://classic-box.org/files").rstrip("/")
ID_LENGTH = 8
ALPHABET = string.ascii_letters + string.digits
URL_RE = re.compile("([A-Za-z0-9]{%d})(\\.[A-Za-z0-9]{1,10})?" % ID_LENGTH)
STATE_DIR = os.environ.get("STATE_DIRECTORY", "/var/lib/files-storage")
FILES_DIR = os.path.join(STATE_DIR, "files")
TMP_DIR = os.path.join(STATE_DIR, "tmp")
UPLOAD_IPS = {ip.strip() for ip in os.environ.get("FILES_UPLOAD_IPS", "194.147.90.27").split(",") if ip.strip()}
MIN_TTL = max(1, int(os.environ.get("FILES_MIN_TTL", "60")))
MAX_TTL = max(MIN_TTL, min(int(os.environ.get("FILES_MAX_TTL", "86400")), 86400))
DEFAULT_TTL = max(MIN_TTL, min(int(os.environ.get("FILES_DEFAULT_TTL", str(MAX_TTL))), MAX_TTL))
MAX_TOTAL = int(os.environ.get("FILES_MAX_TOTAL", str(1024 ** 3)))
MAX_FILE = int(os.environ.get("FILES_MAX_BYTES", str(50 * 1024 * 1024)))
RATE_LIMIT = int(os.environ.get("FILES_RATE_LIMIT", "20"))

state_lock = threading.Lock()
storage_lock = threading.Lock()
hits = {}

def remove(path):
	try:
		os.remove(path)
	except OSError:
		pass

def atomic_write(path, data: bytes, mode):
	fd, tmp = tempfile.mkstemp(dir=TMP_DIR)
	with os.fdopen(fd, "wb") as f:
		f.write(data)
	os.chmod(tmp, mode)
	os.replace(tmp, path)

def data_path(file_id):
	return os.path.join(FILES_DIR, file_id + ".bin")

def meta_path(file_id):
	return os.path.join(FILES_DIR, file_id + ".json")

def remove_file(file_id):
	remove(meta_path(file_id))
	remove(data_path(file_id))

def read_meta(file_id):
	try:
		with open(meta_path(file_id)) as f:
			return json.load(f)
	except Exception:
		return None

def clean_name(name, fallback):
	name = re.sub(r"[^\w.\-]", "_", os.path.basename((name or "").replace("\\", "/")))
	name = name.strip(".")[:100]
	return name or fallback

def url_ext(name):
	ext = os.path.splitext(name)[1]
	return ext if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", ext) else ""

def parse_ttl(value):
	if not value:
		return DEFAULT_TTL
	return max(MIN_TTL, min(int(value), MAX_TTL))

def rate_limited(ip):
	now = time.time()
	with state_lock:
		window = [t for t in hits.get(ip, []) if now - t < 60]
		window.append(now)
		hits[ip] = window
		return len(window) > RATE_LIMIT

def enforce_limits():
	with storage_lock:
		now = time.time()
		entries = []
		known = set()
		for entry in os.scandir(FILES_DIR):
			if not entry.name.endswith(".json"):
				continue
			file_id = entry.name[:-5]
			known.add(file_id)
			meta = read_meta(file_id)
			if not meta or now >= meta["expires"]:
				remove_file(file_id)
				continue
			entries.append((meta["created"], meta["size"], file_id))

		for entry in os.scandir(FILES_DIR):
			if entry.name.endswith(".bin") and entry.name[:-4] not in known:
				try:
					if now - entry.stat().st_mtime > 3600:
						remove(entry.path)
				except OSError:
					pass

		total = sum(e[1] for e in entries)
		entries.sort()
		for _, size, file_id in entries:
			if total <= MAX_TOTAL:
				break
			remove_file(file_id)
			total -= size

def new_id():
	while True:
		file_id = "".join(secrets.choice(ALPHABET) for _ in range(ID_LENGTH))
		if not os.path.exists(meta_path(file_id)):
			return file_id

def store(tmp, size, name, ttl):
	file_id = new_id()
	name = clean_name(name, file_id)
	now = int(time.time())
	meta = {"name": name, "size": size, "created": now, "expires": now + ttl}
	os.chmod(tmp, 0o644)
	with storage_lock:
		os.replace(tmp, data_path(file_id))
		atomic_write(meta_path(file_id), json.dumps(meta).encode(), 0o644)
	enforce_limits()
	return file_id, meta

def take(file_id):
	with storage_lock:
		meta = read_meta(file_id)
		if not meta:
			return None, None
		if time.time() >= meta["expires"]:
			remove_file(file_id)
			return None, None
		try:
			f = open(data_path(file_id), "rb")
		except OSError:
			remove_file(file_id)
			return None, None
		return meta, f

def cleanup_loop():
	while True:
		time.sleep(60)
		enforce_limits()
		now = time.time()
		with state_lock:
			for ip in [ip for ip, w in hits.items() if not w or now - w[-1] >= 60]:
				del hits[ip]

class Handler(BaseHTTPRequestHandler):
	server_version = "files-storage"

	def log_message(self, *args):
		pass

	def reply(self, code, payload):
		body = json.dumps(payload).encode()
		self.send_response(code)
		self.send_header("Content-Type", "application/json")
		self.send_header("Content-Length", str(len(body)))
		self.send_header("Cache-Control", "no-store")
		self.end_headers()
		self.wfile.write(body)

	def do_GET(self):
		match = URL_RE.fullmatch(self.path.split("?", 1)[0].strip("/"))
		if not match:
			return self.reply(404, {"error": "not found"})

		meta, f = take(match.group(1))
		if not meta:
			return self.reply(404, {"error": "not found"})

		name = meta["name"]
		fallback = name.encode("ascii", "replace").decode().replace("?", "_")
		disposition = "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (fallback, urllib.parse.quote(name))
		try:
			with f:
				self.send_response(200)
				self.send_header("Content-Type", "application/octet-stream")
				self.send_header("Content-Length", str(meta["size"]))
				self.send_header("Content-Disposition", disposition)
				self.send_header("Cache-Control", "no-store")
				self.send_header("X-Content-Type-Options", "nosniff")
				self.send_header("Access-Control-Allow-Origin", "*")
				self.end_headers()
				while True:
					chunk = f.read(65536)
					if not chunk:
						break
					self.wfile.write(chunk)
		except OSError:
			pass

	def do_POST(self):
		parts = urllib.parse.urlsplit(self.path)
		ip = self.headers.get("X-Real-IP") or self.client_address[0]

		if rate_limited(ip):
			return self.reply(429, {"error": "too many requests"})

		if parts.path == "/upload":
			return self.upload(ip, urllib.parse.parse_qs(parts.query))
		self.reply(404, {"error": "not found"})

	def upload(self, ip, params):
		if ip not in UPLOAD_IPS:
			return self.reply(403, {"error": "forbidden"})

		try:
			ttl = parse_ttl((params.get("ttl") or [""])[0].strip())
		except ValueError:
			return self.reply(400, {"error": "ttl must be seconds"})
		name = (params.get("name") or [""])[0]

		try:
			length = int(self.headers.get("Content-Length", ""))
		except ValueError:
			return self.reply(411, {"error": "content-length required"})

		if length <= 0:
			return self.reply(400, {"error": "empty body"})
		if length > MAX_FILE:
			return self.reply(413, {"error": "file is too large"})

		fd, tmp = tempfile.mkstemp(dir=TMP_DIR)
		left = length
		try:
			with os.fdopen(fd, "wb") as f:
				while left > 0:
					chunk = self.rfile.read(min(left, 1024 * 1024))
					if not chunk:
						break
					f.write(chunk)
					left -= len(chunk)
		except Exception:
			left = length
		if left:
			remove(tmp)
			return self.reply(400, {"error": "incomplete body"})

		file_id, meta = store(tmp, length, name, ttl)
		self.reply(200, {
			"url": f"{PUBLIC_URL}/{file_id}{url_ext(meta['name'])}",
			"name": meta["name"],
			"expires": meta["expires"],
		})

def main():
	os.makedirs(FILES_DIR, exist_ok=True)
	os.makedirs(TMP_DIR, exist_ok=True)
	for f in os.listdir(TMP_DIR):
		remove(os.path.join(TMP_DIR, f))

	enforce_limits()
	threading.Thread(target=cleanup_loop, daemon=True).start()
	ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()

if __name__ == "__main__":
	main()
