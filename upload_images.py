#!/usr/bin/env python3
"""obsidian-7bu-uploader

Watch an Obsidian vault for newly pasted images, upload them to 7bu.top
(or any Lsky-Pro-compatible image host), replace the ![[wikilink]]
references in your notes with an HTML <img> tag, then delete the
local file.

Optional background cleanup: periodically check a specific 7bu album.
Any image in that album that is no longer referenced by any .md file in
the vault is marked as an orphan. Orphans that have stayed orphan for
longer than `cleanup_grace_days` get deleted from 7bu.

Configuration is loaded from `config.json` next to this script.
See `config.example.json` for the schema.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
EXAMPLE_PATH = SCRIPT_DIR / "config.example.json"
STATE_PATH = SCRIPT_DIR / "cleanup_state.json"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico"}

DEFAULT_HTML_TEMPLATE = (
    '<img src="{url}" alt="{alt}" loading="lazy" '
    'style="display:block;margin:1em auto;max-width:100%;height:auto;" />'
)

WIKILINK_RE_TMPL = r'!\[\[{name}(?:\|[^\]]*)?\]\]'


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        sys.exit(
            f"missing config file: {CONFIG_PATH}\n"
            f"copy {EXAMPLE_PATH.name} to config.json and fill in your token + vault_path."
        )
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if not cfg.get("token"):
        sys.exit("config.json: `token` is required")
    if not cfg.get("vault_path"):
        sys.exit("config.json: `vault_path` is required")
    cfg.setdefault("api_url", "https://7bu.top/api/v1/upload")
    cfg.setdefault("watch_recursive", False)
    cfg.setdefault("delete_local_after_upload", True)
    cfg.setdefault("html_template", DEFAULT_HTML_TEMPLATE)
    cfg.setdefault("cleanup_enabled", False)
    cfg.setdefault("cleanup_grace_days", 7)
    cfg.setdefault("cleanup_interval_hours", 6)
    cfg["vault"] = Path(cfg["vault_path"]).expanduser().resolve()
    if not cfg["vault"].is_dir():
        sys.exit(f"vault_path is not a directory: {cfg['vault']}")
    parsed = urlparse(cfg["api_url"])
    cfg["api_base"] = f"{parsed.scheme}://{parsed.netloc}"
    if cfg["cleanup_enabled"] and not cfg.get("album_id"):
        sys.exit("config.json: cleanup_enabled=true requires an album_id")
    return cfg


# ---------- upload pipeline ----------


def wait_for_stable(path: Path, timeout: float = 10.0) -> bool:
    prev = -1
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return False
        if size > 0 and size == prev:
            return True
        prev = size
        time.sleep(0.3)
    return False


def upload(path: Path, cfg: dict) -> str | None:
    headers = {
        "Authorization": f"Bearer {cfg['token']}",
        "Accept": "application/json",
    }
    data = {}
    if cfg.get("strategy_id"):
        data["strategy_id"] = cfg["strategy_id"]
    if cfg.get("album_id"):
        data["album_id"] = cfg["album_id"]
    try:
        with path.open("rb") as f:
            r = requests.post(
                cfg["api_url"],
                headers=headers,
                files={"file": (path.name, f)},
                data=data,
                timeout=120,
            )
    except requests.RequestException as e:
        print(f"  ! network error: {e}")
        return None
    try:
        body = r.json()
    except ValueError:
        print(f"  ! HTTP {r.status_code}: {r.text[:200]}")
        return None
    if body.get("status") is False:
        print(f"  ! upload failed: {body.get('message')}")
        return None
    try:
        return body["data"]["links"]["url"]
    except (KeyError, TypeError):
        print(f"  ! unexpected response: {body}")
        return None


def replace_in_notes(vault: Path, filename: str, url: str, template: str) -> int:
    pattern = re.compile(WIKILINK_RE_TMPL.format(name=re.escape(filename)))
    replacement = template.format(url=url, alt=Path(filename).stem)
    total = 0
    for md in vault.rglob("*.md"):
        try:
            text = md.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        new_text, n = pattern.subn(replacement, text)
        if n:
            md.write_text(new_text, encoding="utf-8")
            total += n
            print(f"  - {md.relative_to(vault)}: replaced {n}")
    return total


class Handler(FileSystemEventHandler):
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.in_flight: set[str] = set()

    def on_created(self, event):
        if event.is_directory:
            return
        path = Path(event.src_path)
        if path.suffix.lower() not in IMAGE_EXTS:
            return
        if not self.cfg["watch_recursive"] and path.parent != self.cfg["vault"]:
            return
        if path.name in self.in_flight:
            return
        self.in_flight.add(path.name)
        try:
            self.handle(path)
        finally:
            self.in_flight.discard(path.name)

    def handle(self, path: Path):
        print(f"[+] new image: {path.relative_to(self.cfg['vault'])}")
        if not wait_for_stable(path):
            print("  ! file did not stabilize, skipping")
            return
        url = upload(path, self.cfg)
        if not url:
            return
        print(f"  -> {url}")

        n = 0
        for _ in range(10):
            n = replace_in_notes(
                self.cfg["vault"], path.name, url, self.cfg["html_template"]
            )
            if n:
                break
            time.sleep(0.5)

        if n == 0:
            print(f"  ! no ![[{path.name}]] reference found; keeping local file")
            return
        if self.cfg["delete_local_after_upload"]:
            try:
                path.unlink()
                print(f"  ✓ done ({n} reference{'s' if n != 1 else ''} replaced, local deleted)")
            except OSError as e:
                print(f"  ! could not delete local file: {e}")
        else:
            print(f"  ✓ done ({n} reference{'s' if n != 1 else ''} replaced, local kept)")


# ---------- cleanup pipeline ----------


def list_album_images(cfg: dict):
    """Yield {'key': ..., 'url': ...} for all images in the configured album."""
    headers = {
        "Authorization": f"Bearer {cfg['token']}",
        "Accept": "application/json",
    }
    page = 1
    while True:
        try:
            r = requests.get(
                f"{cfg['api_base']}/api/v1/images",
                headers=headers,
                params={"album_id": cfg["album_id"], "page": page},
                timeout=60,
            )
        except requests.RequestException as e:
            print(f"[cleanup] list error: {e}")
            return
        try:
            body = r.json()
        except ValueError:
            print(f"[cleanup] non-json response: HTTP {r.status_code}")
            return
        if not body.get("status"):
            print(f"[cleanup] list failed: {body.get('message')}")
            return
        data = body["data"]
        for item in data.get("data", []):
            yield {"key": item["key"], "url": item["links"]["url"]}
        if not data.get("next_page_url"):
            return
        page += 1


def delete_image(cfg: dict, key: str) -> bool:
    try:
        r = requests.delete(
            f"{cfg['api_base']}/api/v1/images/{key}",
            headers={
                "Authorization": f"Bearer {cfg['token']}",
                "Accept": "application/json",
            },
            timeout=60,
        )
    except requests.RequestException as e:
        print(f"[cleanup] delete error for {key}: {e}")
        return False
    try:
        body = r.json()
    except ValueError:
        print(f"[cleanup] delete non-json HTTP {r.status_code}")
        return False
    if body.get("status"):
        return True
    print(f"[cleanup] delete failed for {key}: {body.get('message')}")
    return False


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {"orphans": {}}


def save_state(state: dict):
    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def all_notes_text(vault: Path) -> str:
    """Concatenate every .md file once so we can do substring search per URL."""
    chunks = []
    for md in vault.rglob("*.md"):
        try:
            chunks.append(md.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
    return "\n".join(chunks)


def cleanup_pass(cfg: dict):
    """One sweep of the album. Returns counts for logging."""
    print(f"[cleanup] sweeping album {cfg['album_id']} ...")
    state = load_state()
    orphans = state.setdefault("orphans", {})
    notes_text = all_notes_text(cfg["vault"])
    now = datetime.now(timezone.utc)
    grace = timedelta(days=cfg["cleanup_grace_days"])

    seen_keys = set()
    new_orphan = 0
    still_orphan = 0
    deleted = 0
    rescued = 0

    for img in list_album_images(cfg):
        key = img["key"]
        url = img["url"]
        seen_keys.add(key)
        referenced = url in notes_text
        if referenced:
            if key in orphans:
                orphans.pop(key, None)
                rescued += 1
            continue
        # not referenced
        if key in orphans:
            first = datetime.fromisoformat(orphans[key]["first_seen_orphan_at"])
            if now - first >= grace:
                if delete_image(cfg, key):
                    orphans.pop(key, None)
                    deleted += 1
                    print(f"[cleanup] deleted (orphan {(now - first).days}d): {url}")
            else:
                still_orphan += 1
        else:
            orphans[key] = {
                "url": url,
                "first_seen_orphan_at": now.isoformat(),
            }
            new_orphan += 1

    # Forget entries for images that no longer exist on the host
    # (manually deleted, etc.) so the state stays clean.
    for stale_key in [k for k in orphans if k not in seen_keys]:
        orphans.pop(stale_key)

    save_state(state)
    print(
        f"[cleanup] done: new orphans={new_orphan}, still pending={still_orphan}, "
        f"deleted={deleted}, rescued={rescued}"
    )


def cleanup_loop(cfg: dict):
    """Run cleanup once on startup, then every cleanup_interval_hours."""
    interval = max(1, int(cfg["cleanup_interval_hours"])) * 3600
    # short initial delay so the daemon can start watching first
    time.sleep(30)
    while True:
        try:
            cleanup_pass(cfg)
        except Exception as e:
            print(f"[cleanup] unexpected error: {e}")
        time.sleep(interval)


# ---------- entry ----------


def main():
    cfg = load_config()
    print(f"watching {cfg['vault']} (recursive={cfg['watch_recursive']}) ...")
    observer = Observer()
    observer.schedule(Handler(cfg), str(cfg["vault"]), recursive=cfg["watch_recursive"])
    observer.start()

    if cfg["cleanup_enabled"]:
        print(
            f"cleanup enabled: album={cfg['album_id']}, "
            f"grace={cfg['cleanup_grace_days']}d, every {cfg['cleanup_interval_hours']}h"
        )
        threading.Thread(target=cleanup_loop, args=(cfg,), daemon=True).start()
    else:
        print("cleanup disabled (set cleanup_enabled=true in config.json to turn on)")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
    observer.join()


if __name__ == "__main__":
    main()
