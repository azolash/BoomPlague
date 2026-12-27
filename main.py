import os, re, sys, json, time, shutil, base64, subprocess, urllib.parse
from pathlib import Path
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor

import requests
import websocket
from curl_cffi import requests as cffi_requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.backends import default_backend

# ── config ──
PORT = 9222
CDP_URL = f"http://127.0.0.1:{PORT}/json"
APP_DIR = Path(__file__).parent
PROFILE_DIR = APP_DIR / "browser_profile"

AES_KEY = b"boomplayVr3xopAM"
AES_IV  = b"boomplay8xIsKTn9"
UA_FF = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:162.0) Gecko/20100101 Firefox/162.0"
API_HDRS = {"User-Agent": UA_FF, "Referer": "https://www.boomplay.com/", "Origin": "https://www.boomplay.com"}
SEG_HDRS = {**API_HDRS, "Accept": "*/*", "Accept-Language": "en-US",
            "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "cross-site"}
SESSION = "FORGED_SESSION_TEST_1234567890"
IMEI = "9_zz99zz99z_9zzz9"

if not shutil.which("ffmpeg"):
    sys.exit("ffmpeg not found in PATH")

# ── browser / CDP ──
def find_browser():
    cands = []
    if sys.platform == "win32":
        roots = [os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")]
        rels = [r"Google\Chrome\Application\chrome.exe",
                r"Microsoft\Edge\Application\msedge.exe",
                r"BraveSoftware\Brave-Browser\Application\brave.exe",
                r"Chromium\Application\chrome.exe"]
        for r in roots:
            if not r: continue
            for rel in rels:
                p = os.path.join(r, rel)
                if os.path.isfile(p): cands.append(p)
    elif sys.platform == "darwin":
        for p in ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                  "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
                  "/Applications/Chromium.app/Contents/MacOS/Chromium"]:
            if os.path.isfile(p): cands.append(p)
    else:
        for p in ["/usr/bin/google-chrome", "/usr/bin/chromium",
                  "/usr/bin/chromium-browser", "/usr/bin/microsoft-edge",
                  "/usr/bin/brave-browser"]:
            if os.path.isfile(p): cands.append(p)
    return cands[0] if cands else None


def cdp_alive():
    try:
        return requests.get(CDP_URL, timeout=1.5).status_code == 200
    except Exception:
        return False


def ensure_browser():
    if cdp_alive(): return
    exe = find_browser()
    if not exe: sys.exit("No Chromium browser found (Chrome/Edge/Brave)")
    PROFILE_DIR.mkdir(exist_ok=True)
    subprocess.Popen(
        [exe, f"--remote-debugging-port={PORT}", f"--user-data-dir={PROFILE_DIR}",
         "--remote-allow-origins=*", "--no-first-run", "--no-default-browser-check"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(40):
        time.sleep(0.5)
        if cdp_alive(): return
    sys.exit("Browser launched but CDP didn't respond")


def _cdp_session():
    targets = requests.get(CDP_URL, timeout=5).json()
    page = next(t for t in targets if t.get("type") == "page")
    ws = websocket.create_connection(page["webSocketDebuggerUrl"], suppress_origin=True)
    _id = [0]
    def call(method, params=None):
        _id[0] += 1
        ws.send(json.dumps({"id": _id[0], "method": method, "params": params or {}}))
        while True:
            m = json.loads(ws.recv())
            if m.get("id") == _id[0]: return m
    return ws, call


def cdp_get_html(url, timeout=120):
    ws, cdp = _cdp_session()
    try:
        cdp("Page.navigate", {"url": url})
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(1.2)
            state = cdp("Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True})["result"]["result"]["value"]
            if state != "complete": continue
            title = (cdp("Runtime.evaluate", {"expression": "document.title", "returnByValue": True})["result"]["result"]["value"] or "").lower()
            if any(x in title for x in ("just a moment", "attention required", "verify you are human")):
                continue
            return cdp("Runtime.evaluate", {"expression": "document.documentElement.outerHTML", "returnByValue": True})["result"]["result"]["value"]
        sys.exit(f"Cloudflare not cleared within {timeout}s — solve the challenge in the browser window and rerun")
    finally:
        ws.close()


# ── API ──
def enc(s):
    pad = 16 - (len(s) % 16)
    pt = s.encode() + bytes([pad]) * pad
    c = Cipher(algorithms.AES(AES_KEY), modes.CBC(AES_IV), backend=default_backend()).encryptor()
    return base64.b64encode(c.update(pt) + c.finalize()).decode()


def dec(b64):
    ct = base64.b64decode(b64)
    c = Cipher(algorithms.AES(AES_KEY), modes.CBC(AES_IV), backend=default_backend()).decryptor()
    pt = c.update(ct) + c.finalize()
    return pt[:-pt[-1]]


def api_params(item_id, extra=None):
    p = {"channel": "WEB", "systemVersionCode": 0, "curClientVersionCode": 650, "imei": IMEI,
         "isH5": "T", "ua": UA_FF, "sessionID": SESSION, "itemType": "MUSIC", "itemID": item_id}
    if extra: p.update(extra)
    return "param=" + urllib.parse.quote(enc(json.dumps(p, separators=(",", ":"))), safe="") + "&channel=WEB"


def fetch_m3u8(slug):
    body = api_params(slug)
    r = cffi_requests.post(
        "https://android.boomplaymusic.com/BoomPlayer/content/resource/encrypt/getResourceAddrV2",
        data=body,
        headers={**API_HDRS, "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                 "Accept": "application/json, text/javascript, */*; q=0.01"},
        impersonate="firefox").json()
    if r.get("code") != "0":
        raise RuntimeError(f"getResourceAddrV2 code={r.get('code')} {r.get('desc')}")
    return json.loads(dec(r["resources"]).decode())["cf"]


def fetch_key(num_id):
    q = api_params(num_id, {"requestWay": "hlsAesKey"})
    r = cffi_requests.get(
        "https://android.boomplaymusic.com/BoomPlayer/resource/encrypt/getKey?" + q,
        headers=API_HDRS, impersonate="firefox")
    if len(r.content) != 16:
        raise RuntimeError(f"bad key len {len(r.content)}")
    return r.content


# ── download ──
def safe_filename(s):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', '', s).strip().strip('.')
    s = re.sub(r'\s+', ' ', s)
    return s or "untitled"


def download_audio(slug, num_id, out_stem):
    """out_stem: Path without extension. Returns final written path."""
    m3u8_url = fetch_m3u8(slug)
    key = fetch_key(num_id)
    m3u8_txt = cffi_requests.get(m3u8_url, headers={"User-Agent": UA_FF, "Referer": "https://www.boomplay.com/"}, impersonate="firefox").text
    segs = [l.strip() for l in m3u8_txt.splitlines() if l.strip().endswith(".ts")]
    parsed = urlparse(m3u8_url)
    base_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path.rsplit('/', 1)[0]}/"

    tmp = out_stem.parent / ("_tmp_" + slug)
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "key.bin").write_bytes(key)

    local = []
    for line in m3u8_txt.splitlines():
        s = line.strip()
        if s.startswith("#EXT-X-KEY"): local.append('#EXT-X-KEY:METHOD=AES-128,URI="key.bin"')
        else: local.append(line)
    (tmp / "local.m3u8").write_text("\n".join(local), encoding="utf-8")

    def get_seg(seg):
        rr = cffi_requests.get(base_url + seg, headers=SEG_HDRS, impersonate="firefox")
        if rr.status_code != 200 or len(rr.content) < 1000:
            raise RuntimeError(f"seg {seg} status={rr.status_code} len={len(rr.content)}")
        return seg, rr.content

    with ThreadPoolExecutor(max_workers=8) as ex:
        for seg, content in ex.map(get_seg, segs):
            (tmp / seg).write_bytes(content)

    # detect codec
    # detect codec — parse ffmpeg's "Audio: xxx" line
    probe = subprocess.run(
        ["ffmpeg", "-allowed_extensions", "ALL", "-i", str(tmp / "local.m3u8")],
        capture_output=True, text=True)
    m = re.search(r"Audio:\s+(\w+)", probe.stderr or "")
    codec = m.group(1).lower() if m else ""
    print(f"  codec: {codec or 'unknown'}")

    if codec == "aac":
        out_path = Path(str(out_stem) + ".m4a")
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-allowed_extensions", "ALL",
               "-i", str(tmp / "local.m3u8"), "-c:a", "copy",
               "-bsf:a", "aac_adtstoasc", str(out_path)]
    elif codec == "mp3":
        out_path = Path(str(out_stem) + ".mp3")
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-allowed_extensions", "ALL",
               "-i", str(tmp / "local.m3u8"), "-c:a", "copy", str(out_path)]
    else:
        print(f"  (unknown codec '{codec}' — falling back to aac/m4a)")
        out_path = Path(str(out_stem) + ".m4a")
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-allowed_extensions", "ALL",
               "-i", str(tmp / "local.m3u8"), "-c:a", "copy", str(out_path)]

    subprocess.run(cmd, check=True)
    shutil.rmtree(tmp, ignore_errors=True)
    return out_path


# ── handlers ──
def handle_song(arg):
    slug = arg.split("/songs/")[1].split("?")[0].strip("/") if "/songs/" in arg else arg.strip("/")
    print(f"Fetching song page: {slug}")
    html = cdp_get_html(f"https://www.boomplay.com/songs/{slug}")

    m = re.search(r'data-cid="(\d+)"', html)
    if not m: sys.exit("no data-cid in song page — Cloudflare or page changed")
    num_id = m.group(1)

    title, artist = slug, ""
    for dm in re.finditer(r'data-data="([^"]+)"', html):
        parts = urllib.parse.unquote(dm.group(1)).split("@+#")
        if len(parts) >= 6 and parts[0] == num_id:
            title = parts[4].strip() or slug
            artist = parts[5].strip()
            break
    if title == slug:
        sm = re.search(r'class="songName"[^>]*>([^<]+)<', html)
        if sm: title = sm.group(1).strip()
    if not artist:
        am = re.search(r'class="artistName"[^>]*>([^<]+)<', html)
        if am: artist = am.group(1).strip()

    print(f"  artist:  {artist}")
    print(f"  title:   {title}")
    print(f"  numeric: {num_id}")

    out_dir = APP_DIR / "songs"
    out_dir.mkdir(exist_ok=True)
    stem = out_dir / (f"{safe_filename(artist)} - {safe_filename(title)}" if artist else safe_filename(title))
    for ext in (".m4a", ".mp3"):
        p = Path(str(stem) + ext)
        if p.exists() and p.stat().st_size > 100000:
            print(f"  (skip, exists: {p.name})")
            return
    out_path = download_audio(slug, num_id, stem)
    print(f"  OK -> {out_path} ({out_path.stat().st_size} bytes)")


def handle_artist(arg):
    url = arg if arg.startswith("http") else f"https://www.boomplay.com/artists/{arg.strip('/')}"
    print(f"Fetching: {url}")
    html = cdp_get_html(url)

    name = "unknown"
    tm = re.search(r'<title>(.*?)</title>', html)
    if tm:
        t = tm.group(1)
        for sep in [" - ", " | ", " MP3", " Songs", " songs"]:
            if sep in t:
                name = t.split(sep)[0].strip()
                break
    am = re.search(r'class="artistName"[^>]*>([^<]+)</a>', html)
    if am and am.group(1).strip():
        name = am.group(1).strip()
    print(f"  name: {name}")

    songs, seen = [], set()
    for m in re.finditer(r'<li[^>]*class="[^"]*play_one[^"]*"[^>]*>', html):
        end = html.find("</li>", m.start())
        block = html[m.start():end if end != -1 else m.start() + 4000]
        id_m = re.search(r'data-id="(\d+)"', block)
        link_m = re.search(r'href="[^"]*/songs/([A-Za-z0-9_\-]+)', block) or re.search(r'data-mid="([A-Za-z0-9_\-]+)"', block)
        data_m = re.search(r'data-data="([^"]+)"', block)
        if not id_m or not link_m: continue
        num_id, slug = id_m.group(1), link_m.group(1)
        title = slug
        if data_m:
            parts = urllib.parse.unquote(data_m.group(1)).split("@+#")
            if len(parts) >= 5 and parts[4].strip(): title = parts[4].strip()
        if slug in seen: continue
        seen.add(slug)
        songs.append((slug, num_id, title))

    print(f"  found {len(songs)} songs")
    out_dir = APP_DIR / safe_filename(name)
    out_dir.mkdir(exist_ok=True)

    ok = fail = 0
    for i, (slug, num_id, title) in enumerate(songs, 1):
        print(f"[{i}/{len(songs)}] {title}")
        stem = out_dir / safe_filename(title)
        existing = next((Path(str(stem) + e) for e in (".m4a", ".mp3")
                         if Path(str(stem) + e).exists() and Path(str(stem) + e).stat().st_size > 100000), None)
        if existing:
            print(f"  (skip, exists: {existing.name})"); ok += 1; continue
        try:
            out_path = download_audio(slug, num_id, stem)
            print(f"  OK -> {out_path.name}"); ok += 1
        except Exception as e:
            print(f"  FAIL: {e}"); fail += 1
        time.sleep(0.2)
    print(f"\nDONE. ok={ok} fail={fail}")


# ── main ──
def main():
    print("1) song")
    print("2) artist")
    choice = input("> ").strip()
    if choice not in ("1", "2"): sys.exit("invalid")
    kind = "song" if choice == "1" else "artist"
    arg = input(f"{kind} slug or URL: ").strip()
    if not arg: sys.exit("empty input")

    ensure_browser()
    if kind == "song":
        handle_song(arg)
    else:
        handle_artist(arg)


if __name__ == "__main__":
    main()