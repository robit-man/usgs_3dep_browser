#!/usr/bin/env python3
"""
USGS 3DEP EPT browser/downloader with curses UI.

Features
--------
- Public, unsigned access to `s3://usgs-lidar-public/` in `us-west-2`
- Cached top-level prefix index
- Lazy child-prefix loading
- Fast filter/search inside a curses TUI
- Dataset selection at top or child prefix depth
- Filesystem browser for choosing output directory
- Recursive size estimate for selected prefix
- Recursive download with skip-if-same-size behavior
"""

from __future__ import annotations

import curses
import curses.textpad
import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# -----------------------------
# Bootstrap boto3 if needed
# -----------------------------
def ensure_boto3():
    try:
        import boto3  # noqa: F401
        import botocore  # noqa: F401
        return
    except Exception:
        pass

    print("[setup] boto3/botocore not found; attempting user-site install...", file=sys.stderr)
    cmd = [sys.executable, "-m", "pip", "install", "--user", "boto3", "botocore"]
    subprocess.check_call(cmd)
    import boto3  # noqa: F401
    import botocore  # noqa: F401


ensure_boto3()

import boto3
from boto3.s3.transfer import TransferConfig
from botocore import UNSIGNED
from botocore.client import Config


REGION = os.environ.get("REGION", "us-west-2")
BUCKET = os.environ.get("BUCKET", "usgs-lidar-public")
OUT_BASE = os.environ.get("OUT_BASE", "./USGS_3DEP_EPT")
CACHE_DIR = Path(os.environ.get("CACHE_DIR", str(Path(OUT_BASE) / ".cache"))).expanduser()
INDEX_PATH = Path(os.environ.get("INDEX_PATH", str(Path(OUT_BASE) / "index.json"))).expanduser()

STATE_CODES = set("""
AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT
NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC
AS GU MP PR VI UM
""".split())

REGION_MAP: Dict[str, str] = {}


def _add_region(states: List[str], name: str):
    for s in states:
        REGION_MAP[s] = name


_add_region(["CT", "ME", "MA", "NH", "RI", "VT", "NJ", "NY", "PA"], "Northeast")
_add_region(["IL", "IN", "MI", "OH", "WI", "IA", "KS", "MN", "MO", "NE", "ND", "SD"], "Midwest")
_add_region(
    ["DE", "FL", "GA", "MD", "NC", "SC", "VA", "DC", "WV", "AL", "KY", "MS", "TN", "AR", "LA", "OK", "TX"],
    "South",
)
_add_region(["AZ", "CO", "ID", "MT", "NV", "NM", "UT", "WY", "AK", "CA", "HI", "OR", "WA"], "West")
_add_region(["AS", "GU", "MP", "PR", "VI", "UM"], "Territories")


def infer_state(prefix: str) -> str:
    base = prefix.rstrip("/").split("/", 1)[0]
    if len(base) >= 3 and base[:2].isalpha() and base[2] == "_":
        candidate = base[:2].upper()
        if candidate in STATE_CODES:
            return candidate
    return ""


def infer_region(state: str) -> str:
    return REGION_MAP.get(state, "")


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def human_bytes(num: int) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    value = float(num)
    idx = 0
    while value >= 1024.0 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(value)} {units[idx]}"
    return f"{value:.2f} {units[idx]}"


def truncate(s: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(s) <= width:
        return s
    if width <= 1:
        return s[:width]
    return s[: max(0, width - 1)] + "…"


@dataclass
class PrefixRecord:
    prefix: str
    state: str = ""
    us_census_region: str = ""
    children: List[str] = field(default_factory=list)


class S3Index:
    def __init__(self, bucket: str, region: str, cache_dir: Path, index_path: Path):
        self.bucket = bucket
        self.region = region
        self.cache_dir = cache_dir
        self.index_path = index_path
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.s3 = boto3.client(
            "s3",
            region_name=region,
            config=Config(signature_version=UNSIGNED, retries={"max_attempts": 10, "mode": "standard"}),
        )
        self.top_prefixes: List[str] = []
        self.children_map: Dict[str, List[str]] = {}
        self.generated_at = ""
        self.size_cache: Dict[str, Dict[str, int]] = {}

    def verify_access(self):
        self.s3.list_objects_v2(Bucket=self.bucket, MaxKeys=1)

    def list_common_prefixes(self, prefix: str = "") -> List[str]:
        paginator = self.s3.get_paginator("list_objects_v2")
        found: List[str] = []
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix, Delimiter="/"):
            for cp in page.get("CommonPrefixes", []) or []:
                p = cp.get("Prefix")
                if p:
                    found.append(p)
        return sorted(set(found))

    def build_top_index(self):
        self.verify_access()
        self.top_prefixes = self.list_common_prefixes("")
        self.generated_at = now_iso()
        self.save()

    def get_children(self, prefix: str, force: bool = False) -> List[str]:
        if prefix in self.children_map and not force:
            return self.children_map[prefix]
        children = self.list_common_prefixes(prefix)
        self.children_map[prefix] = children
        self.generated_at = now_iso()
        self.save()
        return children

    def export_document(self) -> Dict:
        prefixes: List[Dict] = []
        by_state: Dict[str, List[str]] = defaultdict(list)
        by_region: Dict[str, List[str]] = defaultdict(list)

        for p in self.top_prefixes:
            state = infer_state(p)
            region = infer_region(state) if state else ""
            rec = {
                "prefix": p,
                "state": state,
                "us_census_region": region,
                "children": self.children_map.get(p, []),
            }
            prefixes.append(rec)
            if state:
                by_state[state].append(p)
            if region:
                by_region[region].append(p)

        return {
            "source": {
                "bucket": self.bucket,
                "region": self.region,
                "uri": f"s3://{self.bucket}/",
            },
            "generated_at": self.generated_at or now_iso(),
            "levels_indexed": 2 if self.children_map else 1,
            "top_level_count": len(self.top_prefixes),
            "prefixes": prefixes,
            "by_state": {k: sorted(v) for k, v in sorted(by_state.items())},
            "by_us_census_region": {k: sorted(v) for k, v in sorted(by_region.items())},
            "size_cache": self.size_cache,
            "notes": [
                "State/region tagging is heuristic: use the two-letter prefix before '_' when present.",
                "Children are loaded lazily by the TUI unless preloaded.",
                "Downloads use unsigned public S3 access and preserve keys under the chosen prefix.",
            ],
        }

    def save(self):
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        with self.index_path.open("w", encoding="utf-8") as f:
            json.dump(self.export_document(), f, indent=2)

    def load(self) -> bool:
        if not self.index_path.exists():
            return False
        with self.index_path.open("r", encoding="utf-8") as f:
            doc = json.load(f)
        src = doc.get("source", {})
        if src.get("bucket") and src.get("bucket") != self.bucket:
            return False
        if src.get("region") and src.get("region") != self.region:
            return False
        self.generated_at = doc.get("generated_at", "")
        self.top_prefixes = []
        self.children_map = {}
        for rec in doc.get("prefixes", []):
            p = rec.get("prefix")
            if not p:
                continue
            self.top_prefixes.append(p)
            children = rec.get("children", []) or []
            if children:
                self.children_map[p] = children
        self.top_prefixes = sorted(set(self.top_prefixes))
        self.size_cache = doc.get("size_cache", {}) or {}
        return True

    def search(self, text: str) -> List[str]:
        text = (text or "").strip().lower()
        if not text:
            return self.top_prefixes[:]
        hits = []
        for p in self.top_prefixes:
            state = infer_state(p)
            region = infer_region(state)
            hay = f"{p} {state} {region}".lower()
            if text in hay:
                hits.append(p)
        return hits

    def estimate_prefix_size(self, prefix: str, progress=None) -> Tuple[int, int]:
        total_bytes = 0
        total_objects = 0
        paginator = self.s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            contents = page.get("Contents", []) or []
            for obj in contents:
                key = obj["Key"]
                if key.endswith("/"):
                    continue
                total_objects += 1
                total_bytes += int(obj.get("Size", 0))
                if progress:
                    progress(total_objects, total_bytes, key)
        self.size_cache[prefix] = {"objects": total_objects, "bytes": total_bytes}
        self.save()
        return total_bytes, total_objects

    def download_prefix(self, prefix: str, dest_root: Path, progress=None) -> Tuple[int, int, int]:
        dest_root.mkdir(parents=True, exist_ok=True)
        paginator = self.s3.get_paginator("list_objects_v2")
        transfer_cfg = TransferConfig(
            multipart_threshold=64 * 1024 * 1024,
            multipart_chunksize=16 * 1024 * 1024,
            max_concurrency=8,
            use_threads=True,
        )

        downloaded = 0
        skipped = 0
        total_bytes = 0

        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for obj in page.get("Contents", []) or []:
                key = obj["Key"]
                if key.endswith("/"):
                    continue
                size = int(obj.get("Size", 0))
                rel = key[len(prefix):] if key.startswith(prefix) else key
                out_path = dest_root / rel
                out_path.parent.mkdir(parents=True, exist_ok=True)

                if out_path.exists() and out_path.stat().st_size == size:
                    skipped += 1
                    total_bytes += size
                    if progress:
                        progress(downloaded, skipped, total_bytes, key, "skip")
                    continue

                seen = {"n": 0}

                def cb(bytes_amount):
                    seen["n"] += int(bytes_amount)
                    if progress:
                        progress(downloaded, skipped, total_bytes + seen["n"], key, "xfer")

                self.s3.download_file(self.bucket, key, str(out_path), Callback=cb, Config=transfer_cfg)
                downloaded += 1
                total_bytes += size
                if progress:
                    progress(downloaded, skipped, total_bytes, key, "done")

        return downloaded, skipped, total_bytes


class FSBrowser:
    def __init__(self, stdscr, start_dir: Path):
        self.stdscr = stdscr
        self.cwd = start_dir.expanduser().resolve()
        self.index = 0
        self.status = "Enter=open/select   Backspace=parent   m=mkdir   e=manual path   s=select this dir   q=cancel"

    def prompt(self, title: str, initial: str = "") -> Optional[str]:
        h, w = self.stdscr.getmaxyx()
        win_h = 5
        win_w = max(40, min(w - 4, 100))
        y = max(0, (h - win_h) // 2)
        x = max(0, (w - win_w) // 2)
        win = curses.newwin(win_h, win_w, y, x)
        win.box()
        win.addnstr(1, 2, title, win_w - 4)
        edit_w = win_w - 4
        edit = curses.newwin(1, edit_w, y + 2, x + 2)
        edit.addstr(0, 0, initial)
        curses.curs_set(1)
        tb = curses.textpad.Textbox(edit)
        try:
            data = tb.edit().strip()
        finally:
            curses.curs_set(0)
        return data

    def entries(self) -> List[Path]:
        items = []
        try:
            for p in sorted(self.cwd.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                if p.is_dir():
                    items.append(p)
        except Exception:
            items = []
        return items

    def run(self) -> Optional[Path]:
        while True:
            entries = self.entries()
            if self.index >= len(entries):
                self.index = max(0, len(entries) - 1)

            self.draw(entries)
            ch = self.stdscr.getch()

            if ch in (ord("q"), 27):
                return None
            if ch in (curses.KEY_UP, ord("k")):
                self.index = max(0, self.index - 1)
            elif ch in (curses.KEY_DOWN, ord("j")):
                self.index = min(max(0, len(entries) - 1), self.index + 1)
            elif ch in (curses.KEY_NPAGE,):
                self.index = min(max(0, len(entries) - 1), self.index + 10)
            elif ch in (curses.KEY_PPAGE,):
                self.index = max(0, self.index - 10)
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                parent = self.cwd.parent
                if parent != self.cwd:
                    self.cwd = parent
                    self.index = 0
            elif ch == ord("m"):
                name = self.prompt("Create directory in current location:", "")
                if name:
                    try:
                        (self.cwd / name).mkdir(parents=True, exist_ok=True)
                        self.status = f"Created: {self.cwd / name}"
                    except Exception as e:
                        self.status = f"mkdir failed: {e}"
            elif ch == ord("e"):
                typed = self.prompt("Enter/select path:", str(self.cwd))
                if typed:
                    p = Path(os.path.expanduser(typed))
                    if p.exists() and p.is_dir():
                        self.cwd = p.resolve()
                        self.index = 0
                    else:
                        self.status = "Not a directory."
            elif ch in (ord("s"),):
                return self.cwd
            elif ch in (curses.KEY_ENTER, 10, 13):
                if entries:
                    self.cwd = entries[self.index].resolve()
                    self.index = 0

    def draw(self, entries: List[Path]):
        self.stdscr.erase()
        h, w = self.stdscr.getmaxyx()
        title = f"Choose output directory: {self.cwd}"
        self.stdscr.addnstr(0, 0, truncate(title, w - 1), w - 1, curses.A_BOLD)

        list_top = 2
        visible = max(1, h - 4)
        start = max(0, self.index - visible // 2)
        stop = min(len(entries), start + visible)

        for row, p in enumerate(entries[start:stop], start=list_top):
            marker = "▶ " if (start + row - list_top) == self.index else "  "
            text = marker + p.name + "/"
            attr = curses.A_REVERSE if (start + row - list_top) == self.index else curses.A_NORMAL
            self.stdscr.addnstr(row, 0, truncate(text, w - 1), w - 1, attr)

        self.stdscr.addnstr(h - 1, 0, truncate(self.status, w - 1), w - 1, curses.A_DIM)
        self.stdscr.refresh()


class BrowserApp:
    def __init__(self, stdscr, index: S3Index, out_base: Path):
        self.stdscr = stdscr
        self.index = index
        self.out_base = out_base.expanduser().resolve()
        self.out_base.mkdir(parents=True, exist_ok=True)

        self.filter_text = ""
        self.filtered: List[str] = index.top_prefixes[:]
        self.top_i = 0
        self.child_i = 0
        self.focus = "top"
        self.status = "Ready."
        self.selected_target: Optional[str] = None
        self.last_size: Optional[Tuple[str, int, int]] = None
        self.running = True

    def prompt(self, title: str, initial: str = "") -> Optional[str]:
        h, w = self.stdscr.getmaxyx()
        win_h = 5
        win_w = max(40, min(w - 4, 110))
        y = max(0, (h - win_h) // 2)
        x = max(0, (w - win_w) // 2)
        win = curses.newwin(win_h, win_w, y, x)
        win.box()
        win.addnstr(1, 2, title, win_w - 4)
        edit_w = win_w - 4
        edit = curses.newwin(1, edit_w, y + 2, x + 2)
        edit.addstr(0, 0, initial)
        curses.curs_set(1)
        tb = curses.textpad.Textbox(edit)
        try:
            data = tb.edit().strip()
        finally:
            curses.curs_set(0)
        return data

    def confirm(self, msg: str) -> bool:
        ans = self.prompt(f"{msg} [type YES]", "")
        return (ans or "").strip().upper() == "YES"

    def refresh_filtered(self):
        self.filtered = self.index.search(self.filter_text)
        self.top_i = min(self.top_i, max(0, len(self.filtered) - 1))
        self.child_i = 0

    def current_top(self) -> Optional[str]:
        if not self.filtered:
            return None
        return self.filtered[self.top_i]

    def current_children(self) -> List[str]:
        top = self.current_top()
        if not top:
            return []
        return self.index.children_map.get(top, [])

    def current_target(self) -> Optional[str]:
        if self.selected_target:
            return self.selected_target
        top = self.current_top()
        if not top:
            return None
        if self.focus == "child":
            children = self.current_children()
            if children:
                return children[self.child_i]
        return top

    def set_status(self, msg: str):
        self.status = msg

    def choose_output_dir(self):
        browser = FSBrowser(self.stdscr, self.out_base)
        chosen = browser.run()
        if chosen:
            self.out_base = chosen
            self.set_status(f"Output directory set to: {self.out_base}")
        else:
            self.set_status("Output directory unchanged.")

    def load_children_for_current(self, force: bool = False):
        top = self.current_top()
        if not top:
            self.set_status("No top-level prefix selected.")
            return
        self.set_status(f"Loading children for {top}")
        self.draw()
        try:
            children = self.index.get_children(top, force=force)
            if children:
                self.focus = "child"
                self.child_i = 0
                self.set_status(f"Loaded {len(children)} child prefixes.")
            else:
                self.set_status("No child prefixes found under selected top-level prefix.")
        except Exception as e:
            self.set_status(f"Child load failed: {e}")

    def preload_all_children(self):
        if not self.confirm("Load child prefixes for ALL top-level prefixes?"):
            self.set_status("Cancelled child preload.")
            return
        total = len(self.index.top_prefixes)
        for i, top in enumerate(self.index.top_prefixes, start=1):
            self.set_status(f"Preloading children {i}/{total}: {top}")
            self.draw()
            try:
                self.index.get_children(top, force=False)
            except Exception as e:
                self.set_status(f"Warning on {top}: {e}")
        self.set_status("Finished preloading child prefixes.")

    def select_current_target(self):
        target = self.current_target()
        if not target:
            self.set_status("Nothing selected.")
            return
        self.selected_target = target
        self.set_status(f"Selection pinned to: {target}")

    def clear_selection(self):
        self.selected_target = None
        self.set_status("Pinned selection cleared; selection now follows cursor.")

    def size_current_target(self):
        prefix = self.current_target()
        if not prefix:
            self.set_status("Nothing selected.")
            return

        cached = self.index.size_cache.get(prefix)
        if cached:
            self.last_size = (prefix, int(cached.get("bytes", 0)), int(cached.get("objects", 0)))
            self.set_status(
                f"Cached size for {prefix}: {cached.get('objects', 0)} objects, {human_bytes(int(cached.get('bytes', 0)))}"
            )
            return

        self.set_status(f"Sizing {prefix} ...")
        self.draw()

        def prog(obj_count, byte_count, key):
            self.set_status(
                f"Sizing {prefix} | objects={obj_count} bytes={human_bytes(byte_count)} | {truncate(key, 50)}"
            )
            self.draw()

        try:
            total_bytes, total_objects = self.index.estimate_prefix_size(prefix, progress=prog)
            self.last_size = (prefix, total_bytes, total_objects)
            self.set_status(f"Size complete: {total_objects} objects, {human_bytes(total_bytes)}")
        except Exception as e:
            self.set_status(f"Size failed: {e}")

    def download_current_target(self):
        prefix = self.current_target()
        if not prefix:
            self.set_status("Nothing selected.")
            return

        dest_root = (self.out_base / prefix.rstrip("/")).resolve()
        msg = f"Download {prefix} into {dest_root}?"
        if not self.confirm(msg):
            self.set_status("Download cancelled.")
            return

        self.set_status(f"Downloading {prefix} into {dest_root}")
        self.draw()

        last_draw = {"t": 0.0}

        def prog(downloaded, skipped, bytes_done, key, stage):
            now = time.time()
            if stage == "xfer" and (now - last_draw["t"]) < 0.05:
                return
            last_draw["t"] = now
            self.set_status(
                f"Downloading | files={downloaded} skipped={skipped} bytes={human_bytes(bytes_done)} | {truncate(key, 50)}"
            )
            self.draw()

        try:
            downloaded, skipped, total_bytes = self.index.download_prefix(prefix, dest_root, progress=prog)
            self.set_status(
                f"Download complete: downloaded={downloaded}, skipped={skipped}, total={human_bytes(total_bytes)}"
            )
        except Exception as e:
            self.set_status(f"Download failed: {e}")

    def rebuild_top_index(self):
        if not self.confirm("Rebuild top-level prefix index from S3?"):
            self.set_status("Index rebuild cancelled.")
            return
        self.set_status("Rebuilding top-level prefix index...")
        self.draw()
        try:
            self.index.build_top_index()
            self.refresh_filtered()
            self.set_status(f"Loaded {len(self.index.top_prefixes)} top-level prefixes.")
        except Exception as e:
            self.set_status(f"Index rebuild failed: {e}")

    def edit_filter(self):
        typed = self.prompt("Filter top-level prefixes:", self.filter_text)
        if typed is None:
            return
        self.filter_text = typed
        self.refresh_filtered()
        self.set_status(f"Filter applied. Matches: {len(self.filtered)}")

    def run(self):
        curses.curs_set(0)
        self.stdscr.keypad(True)
        try:
            curses.use_default_colors()
        except Exception:
            pass

        while self.running:
            self.draw()
            ch = self.stdscr.getch()

            if ch in (ord("q"),):
                self.running = False
            elif ch == ord("/"):
                self.edit_filter()
            elif ch == 9:
                self.focus = "child" if self.focus == "top" and self.current_children() else "top"
            elif ch in (curses.KEY_UP, ord("k")):
                if self.focus == "top":
                    self.top_i = max(0, self.top_i - 1)
                    self.child_i = 0
                else:
                    self.child_i = max(0, self.child_i - 1)
            elif ch in (curses.KEY_DOWN, ord("j")):
                if self.focus == "top":
                    self.top_i = min(max(0, len(self.filtered) - 1), self.top_i + 1)
                    self.child_i = 0
                else:
                    self.child_i = min(max(0, len(self.current_children()) - 1), self.child_i + 1)
            elif ch == curses.KEY_NPAGE:
                if self.focus == "top":
                    self.top_i = min(max(0, len(self.filtered) - 1), self.top_i + 15)
                    self.child_i = 0
                else:
                    self.child_i = min(max(0, len(self.current_children()) - 1), self.child_i + 15)
            elif ch == curses.KEY_PPAGE:
                if self.focus == "top":
                    self.top_i = max(0, self.top_i - 15)
                    self.child_i = 0
                else:
                    self.child_i = max(0, self.child_i - 15)
            elif ch in (10, 13, curses.KEY_ENTER):
                self.select_current_target()
            elif ch == ord("c"):
                self.load_children_for_current(force=False)
            elif ch == ord("R"):
                self.load_children_for_current(force=True)
            elif ch == ord("A"):
                self.preload_all_children()
            elif ch == ord("u"):
                self.clear_selection()
            elif ch == ord("s"):
                self.size_current_target()
            elif ch == ord("d"):
                self.download_current_target()
            elif ch == ord("o"):
                self.choose_output_dir()
            elif ch == ord("i"):
                self.rebuild_top_index()

    def draw_list(self, y: int, x: int, h: int, w: int, items: List[str], selected_idx: int, title: str, active: bool):
        if h <= 0 or w <= 0:
            return
        self.stdscr.addnstr(y, x, truncate(title, w - 1), w - 1, curses.A_BOLD | (curses.A_UNDERLINE if active else 0))
        body_h = max(0, h - 1)
        if body_h <= 0:
            return
        start = max(0, selected_idx - body_h // 2)
        stop = min(len(items), start + body_h)

        for row_idx, item_idx in enumerate(range(start, stop), start=1):
            item = items[item_idx]
            attr = curses.A_REVERSE if (item_idx == selected_idx and active) else curses.A_NORMAL
            marker = "▶ " if item_idx == selected_idx else "  "
            self.stdscr.addnstr(y + row_idx, x, truncate(marker + item, w - 1), w - 1, attr)

    def draw(self):
        self.stdscr.erase()
        h, w = self.stdscr.getmaxyx()

        top_title = f"USGS 3DEP / {self.index.bucket} / region={self.index.region}"
        self.stdscr.addnstr(0, 0, truncate(top_title, w - 1), w - 1, curses.A_BOLD)

        info = f"Filter: {self.filter_text or '(none)'} | Output: {self.out_base}"
        self.stdscr.addnstr(1, 0, truncate(info, w - 1), w - 1)

        body_y = 3
        body_h = max(6, h - 6)
        left_w = max(25, w // 2)
        right_w = max(20, w - left_w - 1)

        self.draw_list(
            body_y,
            0,
            body_h,
            left_w,
            self.filtered,
            self.top_i,
            f"Top-level prefixes ({len(self.filtered)} matches)",
            self.focus == "top",
        )

        top = self.current_top()
        children = self.current_children() if top else []
        right_x = left_w + 1
        self.draw_list(
            body_y,
            right_x,
            body_h // 2,
            right_w,
            children,
            self.child_i,
            f"Child prefixes ({len(children)})",
            self.focus == "child",
        )

        detail_y = body_y + body_h // 2 + 1
        detail_lines = []
        current = self.current_target()
        if top:
            st = infer_state(top)
            reg = infer_region(st)
            detail_lines.append(f"Top:     {top}")
            detail_lines.append(f"State:   {st or '-'}")
            detail_lines.append(f"Region:  {reg or '-'}")
        else:
            detail_lines.append("Top:     -")

        detail_lines.append(f"Target:  {current or '-'}")
        detail_lines.append(f"Pinned:  {self.selected_target or '-'}")
        detail_lines.append(f"Save to: {self.out_base}")
        if current and current in self.index.size_cache:
            meta = self.index.size_cache[current]
            detail_lines.append(
                f"Size:    {meta.get('objects', 0)} objects / {human_bytes(int(meta.get('bytes', 0)))}"
            )

        max_detail_h = h - detail_y - 2
        for i, line in enumerate(detail_lines[:max(0, max_detail_h)]):
            self.stdscr.addnstr(detail_y + i, right_x, truncate(line, right_w - 1), right_w - 1)

        help_line = (
            "/ filter | ↑↓ move | TAB switch pane | c load children | R reload children | ENTER pin target | "
            "u unpin | s size | d download | o output dir | i rebuild top index | A preload children | q quit"
        )
        self.stdscr.addnstr(h - 2, 0, truncate(help_line, w - 1), w - 1, curses.A_DIM)
        self.stdscr.addnstr(h - 1, 0, truncate(self.status, w - 1), w - 1, curses.A_BOLD)
        self.stdscr.refresh()


def main():
    out_base = Path(OUT_BASE).expanduser()
    out_base.mkdir(parents=True, exist_ok=True)

    index = S3Index(BUCKET, REGION, CACHE_DIR, INDEX_PATH)
    try:
        loaded = index.load()
        if not loaded or not index.top_prefixes:
            index.build_top_index()
    except Exception as e:
        print(f"[error] failed to initialize index: {e}", file=sys.stderr)
        sys.exit(1)

    def curses_main(stdscr):
        app = BrowserApp(stdscr, index, out_base)
        app.run()

    curses.wrapper(curses_main)


if __name__ == "__main__":
    main()
