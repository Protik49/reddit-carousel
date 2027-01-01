"""Fault-tolerant Reddit-to-TikTok/Reels autopilot using Monid free API."""

import argparse
import base64
import datetime
import hashlib
import hmac
import http.server
import json
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

MONID_API = "https://api.monid.ai/v1"
TIKTOK_API = "https://open.tiktokapis.com/v2"
W, H = 1080, 1920
BG = (15, 17, 21)
CARD = (28, 32, 40)
ACCENT = (255, 69, 0)
TEXT = (242, 244, 248)
MUTED = (156, 163, 175)


def http_json(
    url: str,
    payload: dict | None = None,
    headers: dict | None = None,
    form_data: dict | None = None,
    retries: int = 3,
) -> dict:
    if form_data is not None:
        data = urllib.parse.urlencode(form_data).encode("utf-8")
        req_headers = {"Content-Type": "application/x-www-form-urlencoded", **(headers or {})}
        method = "POST"
    elif payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        method = "POST"
    else:
        data = None
        req_headers = headers or {}
        method = "GET"

    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(5 * (3**attempt))
                continue
            raise RuntimeError(f"HTTP {exc.code} from {url}: {body}") from exc
        except urllib.error.URLError as exc:
            if attempt < retries - 1:
                time.sleep(5 * (3**attempt))
                continue
            raise RuntimeError(f"Network error for {url}: {exc}") from exc
    raise RuntimeError(f"Exhausted retries for {url}")


def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS posts (id TEXT PRIMARY KEY, status TEXT, publish_id TEXT, attempts INTEGER DEFAULT 0, updated_at TEXT)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS tokens (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    return conn


def set_post_status(conn: sqlite3.Connection, post_id: str, status: str, publish_id: str | None = None) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO posts(id, status, publish_id, attempts, updated_at) VALUES(?, ?, ?, 1, ?)
           ON CONFLICT(id) DO UPDATE SET status=excluded.status,
           publish_id=COALESCE(excluded.publish_id, posts.publish_id),
           attempts=posts.attempts+1, updated_at=excluded.updated_at""",
        (post_id, status, publish_id, now),
    )
    conn.commit()


def monid_run(provider: str, endpoint: str, body: dict, api_key: str) -> dict:
    headers = {"Authorization": f"Bearer {api_key}"}
    res = http_json(
        f"{MONID_API}/run",
        {"provider": provider, "endpoint": endpoint, "input": {"body": body}, "maxCost": 0},
        headers,
    )
    while res.get("status") == "RUNNING":
        time.sleep(3)
        res = http_json(f"{MONID_API}/runs/{res['runId']}", headers=headers)
    if res.get("output") is None:
        raise RuntimeError(f"Monid failed ({provider}{endpoint}): {res.get('providerResponse')}")
    return res["output"]


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        ["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
        if bold
        else ["C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
    )
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def wrap_lines(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.splitlines() or [""]:
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        cur = words[0]
        for w in words[1:]:
            test = f"{cur} {w}"
            if draw.textbbox((0, 0), test, font=font)[2] <= max_width:
                cur = test
            else:
                lines.append(cur)
                cur = w
        lines.append(cur)
    return lines


def draw_slide(header: str, body: str, footer: str, out_path: Path, body_size: int = 50) -> None:
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    pad_x = 72
    inner_x = pad_x + 56
    inner_w = W - 2 * inner_x
    f_header = load_font(36, bold=True)
    f_body = load_font(body_size, bold=False)
    f_footer = load_font(32, bold=False)

    line_h = int(body_size * 1.38)
    max_lines = (H - 320 - 255) // line_h
    lines = wrap_lines(draw, body, f_body, inner_w)[:max_lines]
    card_h = 135 + len(lines) * line_h + 120
    card_y = (H - card_h) // 2

    draw.rounded_rectangle([pad_x, card_y, W - pad_x, card_y + card_h], radius=36, fill=CARD)
    draw.text((inner_x, card_y + 52), header, font=f_header, fill=ACCENT)

    y = card_y + 135
    for line in lines:
        draw.text((inner_x, y), line, font=f_body, fill=TEXT)
        y += line_h

    draw.text((inner_x, card_y + card_h - 84), footer, font=f_footer, fill=MUTED)
    img.save(out_path, format="JPEG", quality=92)


def render_carousel(post: dict, comments: list[dict], out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    total = 1 + len(comments)

    cover = out_dir / "slide_01.jpg"
    draw_slide(f"r/{post['subreddit']}", post["title"], f"{post.get('likes', 0):,} upvotes  •  1/{total}", cover, body_size=62)
    paths.append(cover)

    for idx, c in enumerate(comments, start=2):
        slide = out_dir / f"slide_{idx:02d}.jpg"
        draw_slide(f"u/{c['author']}", c["text"], f"{c.get('likes', 0):,} likes  •  {idx}/{total}", slide, body_size=46)
        paths.append(slide)
    return paths


def pick_top_posts(subreddit: str, conn: sqlite3.Connection, api_key: str, count: int) -> list[dict]:
    published = {r[0] for r in conn.execute("SELECT id FROM posts WHERE status='published'")}
    data = monid_run(
        "sft",
        "/free/reddit/subreddit-posts",
        {"subreddit": subreddit, "sort": "top", "postedWithin": "yesterday", "limit": 25},
        api_key,
    )
    candidates = [p for p in data.get("posts", []) if p["id"] not in published and (p.get("comments") or 0) > 0]
    candidates.sort(key=lambda p: p.get("likes") or 0, reverse=True)
    return candidates[:count]


def fetch_comments(post_id: str, count: int, api_key: str) -> list[dict]:
    data = monid_run("sft", "/free/reddit/comments", {"post": post_id, "limit": 25}, api_key)
    top = [
        c for c in data.get("comments", [])
        if c.get("depth", 0) == 0 and c.get("text") and c["text"] not in ("[deleted]", "[removed]")
    ]
    top.sort(key=lambda c: c.get("likes") or 0, reverse=True)
    return top[:count]


def resolve_music(subreddit: str, explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit)
        return p if p.exists() else None
    for candidate in (Path("music") / f"{subreddit}.mp3", Path("music") / "default.mp3"):
        if candidate.exists():
            return candidate
    return None


def build_reel_mp4(out_dir: Path, music_path: Path | None, sec_per_slide: float = 3.0) -> Path:
    mp4 = out_dir / "reel.mp4"
    cmd = ["ffmpeg", "-y", "-framerate", f"1/{sec_per_slide}", "-i", str(out_dir / "slide_%02d.jpg")]
    cmd += ["-stream_loop", "-1", "-i", str(music_path)] if music_path else ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "128k", "-shortest", "-movflags", "+faststart", str(mp4)]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return mp4


def s3_put_file(file_path: Path, key: str, content_type: str) -> str:
    endpoint = os.environ["R2_ENDPOINT"].rstrip("/")
    bucket = os.environ["R2_BUCKET"]
    access_key = os.environ["R2_ACCESS_KEY_ID"]
    secret_key = os.environ["R2_SECRET_ACCESS_KEY"]
    public_base = os.environ["PUBLIC_BASE_URL"].rstrip("/")

    data = file_path.read_bytes()
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date, date_stamp = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    host = urllib.parse.urlparse(endpoint).netloc
    canonical_uri = f"/{bucket}/{key.lstrip('/')}"
    payload_hash = hashlib.sha256(data).hexdigest()

    headers_map = {"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    signed_headers = ";".join(headers_map)
    canonical_headers = "".join(f"{k}:{v}\n" for k, v in headers_map.items())
    canonical_req = f"PUT\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
    scope = f"{date_stamp}/auto/s3/aws4_request"
    string_to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{hashlib.sha256(canonical_req.encode()).hexdigest()}"

    def sign(k: bytes, msg: str) -> bytes:
        return hmac.new(k, msg.encode(), hashlib.sha256).digest()

    k_signing = sign(sign(sign(sign(f"AWS4{secret_key}".encode(), date_stamp), "auto"), "s3"), "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()
    auth = f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed_headers}, Signature={signature}"

    req = urllib.request.Request(f"{endpoint}{canonical_uri}", data=data, method="PUT", headers={**headers_map, "Content-Type": content_type, "Authorization": auth})
    with urllib.request.urlopen(req, timeout=120):
        pass
    return f"{public_base}/{key.lstrip('/')}"


def gh_put_file(file_path: Path, repo_path: str, repo: str, token: str, public_base: str) -> tuple[str, str]:
    url = f"https://api.github.com/repos/{repo}/contents/{repo_path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "reddit-carousel"}
    sha = None
    try:
        sha = http_json(url, headers=headers, retries=1).get("sha")
    except RuntimeError:
        pass
    body: dict = {"message": f"slides: add {repo_path}", "content": base64.b64encode(file_path.read_bytes()).decode("ascii")}
    if sha:
        body["sha"] = sha
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="PUT", headers={**headers, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    return f"{public_base.rstrip('/')}/{repo_path.lstrip('/')}", res["content"]["sha"]


def gh_delete_file(repo_path: str, sha: str, repo: str, token: str) -> None:
    url = f"https://api.github.com/repos/{repo}/contents/{repo_path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "reddit-carousel", "Content-Type": "application/json"}
    req = urllib.request.Request(url, data=json.dumps({"message": f"slides: clean {repo_path}", "sha": sha}).encode(), method="DELETE", headers=headers)
    with urllib.request.urlopen(req, timeout=60):
        pass


def wait_url_200(url: str, timeout_s: int = 120) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=15) as r:
                if r.status == 200:
                    return
        except Exception:
            pass
        time.sleep(5)
    raise TimeoutError(f"GitHub Pages did not serve {url} within {timeout_s}s")


def get_tiktok_token(conn: sqlite3.Connection) -> str | None:
    client_key = os.environ.get("TIKTOK_CLIENT_KEY")
    client_secret = os.environ.get("TIKTOK_CLIENT_SECRET")
    row = conn.execute("SELECT value FROM tokens WHERE key='tiktok_refresh_token'").fetchone()
    refresh_token = (row[0] if row else None) or os.environ.get("TIKTOK_REFRESH_TOKEN")

    if client_key and client_secret and refresh_token:
        res = http_json(
            f"{TIKTOK_API}/oauth/token/",
            form_data={
                "client_key": client_key,
                "client_secret": client_secret,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
        )
        if res.get("refresh_token"):
            conn.execute("INSERT OR REPLACE INTO tokens(key, value) VALUES('tiktok_refresh_token', ?)", (res["refresh_token"],))
            conn.commit()
        return res["access_token"]
    return os.environ.get("TIKTOK_ACCESS_TOKEN")


def exchange_tiktok_code(conn: sqlite3.Connection, code: str, redirect_uri: str) -> dict:
    res = http_json(
        f"{TIKTOK_API}/oauth/token/",
        form_data={
            "client_key": os.environ["TIKTOK_CLIENT_KEY"],
            "client_secret": os.environ["TIKTOK_CLIENT_SECRET"],
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
    )
    if res.get("refresh_token"):
        conn.execute("INSERT OR REPLACE INTO tokens(key, value) VALUES('tiktok_refresh_token', ?)", (res["refresh_token"],))
        conn.commit()
    return res


def publish_tiktok(image_urls: list[str], title: str, token: str, mode: str = "MEDIA_UPLOAD") -> dict:
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}
    http_json(f"{TIKTOK_API}/post/publish/creator_info/query/", {}, headers)
    post_info: dict = {
        "title": title[:90],
        "privacy_level": os.environ.get("TIKTOK_PRIVACY_LEVEL", "SELF_ONLY"),
        "disable_comment": False,
    }
    music_id = os.environ.get("TIKTOK_MUSIC_ID")
    if mode == "DIRECT_POST":
        if music_id:
            post_info["music_id"] = music_id
        else:
            post_info["auto_add_music"] = True
    payload = {
        "post_info": post_info,
        "source_info": {"source": "PULL_FROM_URL", "photo_cover_index": 0, "photo_images": image_urls},
        "post_mode": mode,
        "media_type": "PHOTO",
    }
    init_res = http_json(f"{TIKTOK_API}/post/publish/content/init/", payload, headers)
    publish_id = (init_res.get("data") or {}).get("publish_id")
    if not publish_id:
        return init_res
    for _ in range(20):
        time.sleep(5)
        status = http_json(f"{TIKTOK_API}/post/publish/status/fetch/", {"publish_id": publish_id}, headers)
        state = (status.get("data") or {}).get("status")
        if state in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX"):
            return status
        if state == "FAILED":
            raise RuntimeError(f"TikTok publish failed: {status}")
    return init_res


def publish_instagram_reel(video_url: str, caption: str, ig_user_id: str, token: str) -> dict:
    base = os.environ.get("IG_GRAPH_BASE", "https://graph.instagram.com/v22.0").rstrip("/")
    container = http_json(f"{base}/{ig_user_id}/media", {"media_type": "REELS", "video_url": video_url, "caption": caption[:2200], "access_token": token})
    cid = container["id"]
    for _ in range(30):
        time.sleep(5)
        status = http_json(f"{base}/{cid}?fields=status_code&access_token={urllib.parse.quote(token)}")
        code = status.get("status_code")
        if code == "FINISHED":
            return http_json(f"{base}/{ig_user_id}/media_publish", {"creation_id": cid, "access_token": token})
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram container failed: {status}")
    raise TimeoutError(f"Instagram container timed out: {cid}")


def start_http_server(public_dir: Path, out_dir: Path, port: int) -> None:
    public_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def translate_path(self, path: str) -> str:
            clean = urllib.parse.urlparse(path).path
            if clean == "/callback":
                return str(public_dir / "callback.html")
            if clean.startswith("/slides/"):
                rel = clean[len("/slides/"):].lstrip("/")
                return str((out_dir / rel).resolve())
            rel = clean.lstrip("/") or "tos.html"
            return str((public_dir / rel).resolve())

        def log_message(self, fmt: str, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Serving {public_dir} and /slides/* on :{port}", flush=True)


def run_cycle(args: argparse.Namespace, conn: sqlite3.Connection) -> None:
    if args.demo_json:
        bundle = json.loads(Path(args.demo_json).read_text(encoding="utf-8"))
        jobs = [(bundle["post"], bundle["comments"][: args.slides])]
    else:
        api_key = os.environ.get("MONID_API_KEY")
        if not api_key:
            raise SystemExit("Set MONID_API_KEY first.")
        posts = pick_top_posts(args.subreddit, conn, api_key, args.top)
        jobs = []
        for p in posts:
            try:
                jobs.append((p, fetch_comments(p["id"], args.slides, api_key)))
            except Exception as exc:
                print(f"Skip {p['id']} comment fetch error: {exc}", flush=True)

    base_url = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    use_r2 = all(os.environ.get(k) for k in ("R2_ENDPOINT", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "PUBLIC_BASE_URL"))
    gh_token, gh_repo = os.environ.get("GH_TOKEN"), os.environ.get("GH_REPO", "Protik49/reddit-carousel")
    use_gh = bool(gh_token and base_url)
    tt_token = get_tiktok_token(conn) if not args.demo_json else None
    ig_id, ig_token = os.environ.get("IG_USER_ID"), os.environ.get("IG_ACCESS_TOKEN")

    for idx, (post, comments) in enumerate(jobs):
        post_dir = Path(args.out) / post["id"]
        gh_uploaded: list[tuple[str, str]] = []
        try:
            slides = render_carousel(post, comments, post_dir)
            reel = None
            if shutil.which("ffmpeg") and (args.music or os.environ.get("IG_ACCESS_TOKEN")):
                music = resolve_music(post["subreddit"], args.music or os.environ.get("MUSIC_FILE"))
                reel = build_reel_mp4(post_dir, music, args.sec_per_slide)
            set_post_status(conn, post["id"], "rendered")
            print(f"Rendered {len(slides)} slides" + (f" + {reel}" if reel else ""), flush=True)

            if use_r2:
                slide_urls = [s3_put_file(s, f"{post['id']}/{s.name}", "image/jpeg") for s in slides]
                reel_url = s3_put_file(reel, f"{post['id']}/{reel.name}", "video/mp4") if reel else ""
            elif use_gh and tt_token:
                slide_urls = []
                for s in slides:
                    rpath = f"slides/{post['id']}/{s.name}"
                    u, sha = gh_put_file(s, rpath, gh_repo, gh_token, base_url)
                    slide_urls.append(u)
                    gh_uploaded.append((rpath, sha))
                wait_url_200(slide_urls[-1])
                reel_url = ""
            elif base_url:
                slide_urls = [f"{base_url}/slides/{post['id']}/{s.name}" for s in slides]
                reel_url = f"{base_url}/slides/{post['id']}/{reel.name}" if reel else ""
            else:
                slide_urls, reel_url = [], ""

            if tt_token and slide_urls:
                res = publish_tiktok(slide_urls, post["title"], tt_token, os.environ.get("TIKTOK_POST_MODE", "MEDIA_UPLOAD"))
                set_post_status(conn, post["id"], "published", (res.get("data") or {}).get("publish_id"))
                print(f"TikTok {post['id']}: {json.dumps(res)}", flush=True)

            if ig_id and ig_token and reel_url:
                res = publish_instagram_reel(reel_url, f"{post['title']}\n\nr/{post['subreddit']} #reddit", ig_id, ig_token)
                print(f"Instagram {post['id']}: {json.dumps(res)}", flush=True)

            if (tt_token or ig_token) and slide_urls:
                shutil.rmtree(post_dir, ignore_errors=True)
            if idx < len(jobs) - 1 and args.space_minutes > 0:
                time.sleep(args.space_minutes * 60)
        except Exception as exc:
            set_post_status(conn, post["id"], "failed")
            print(f"Failed {post['id']}: {exc}", flush=True)
        finally:
            for rpath, sha in gh_uploaded:
                try:
                    gh_delete_file(rpath, sha, gh_repo, gh_token)
                except Exception as exc:
                    print(f"Cleanup warning {rpath}: {exc}", flush=True)


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main() -> None:
    load_dotenv(Path(".env"))
    in_container = Path("/home/container").exists()
    p = argparse.ArgumentParser()
    p.add_argument("--subreddit", default=os.environ.get("SUBREDDIT", "AskReddit"))
    p.add_argument("--top", type=int, default=int(os.environ.get("TOP_POSTS", "3")), help="Top posts per cycle")
    p.add_argument("--slides", type=int, default=int(os.environ.get("SLIDES", "5")), help="Comment slides per post")
    p.add_argument("--out", default="output")
    p.add_argument("--public", default="public")
    p.add_argument("--db", default="state.db")
    p.add_argument("--music", help="Optional MP3 path for Instagram Reel audio")
    p.add_argument("--sec-per-slide", type=float, default=3.0)
    p.add_argument("--space-minutes", type=float, default=float(os.environ.get("SPACE_MINUTES", "0")), help="Delay between posts")
    p.add_argument("--serve", action="store_true", default=in_container, help="Serve public/ and /slides/* on PORT")
    p.add_argument("--loop-hours", type=float, default=float(os.environ.get("LOOP_HOURS", "8" if in_container else "0")), help="Repeat cycle every N hours")
    p.add_argument("--auth-code", help="Exchange TikTok OAuth code and store refresh_token")
    p.add_argument("--redirect-uri", default="http://localhost:8080/callback")
    p.add_argument("--demo-json", help="Optional local JSON {post, comments} for offline test")
    args = p.parse_args()

    conn = init_db(Path(args.db))
    if args.auth_code:
        print(json.dumps(exchange_tiktok_code(conn, args.auth_code, args.redirect_uri)))
        return

    if args.serve:
        start_http_server(Path(args.public), Path(args.out), int(os.environ.get("PORT", "8080")))

    while True:
        run_cycle(args, conn)
        if args.loop_hours <= 0:
            break
        time.sleep(args.loop_hours * 3600)


if __name__ == "__main__":
    main()
