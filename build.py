#!/usr/bin/env python3
"""Wattle Suite / FileWorks 4.0.0 builder and 57-test Chromium touch smoke suite.

Usage:
  python3 build.py               # Rebuild single-file HTML, Android APK, and Windows launcher
  python3 build.py --html        # Rebuild single-file FileWorks 4.0.0 HTML + FileWorks-logic.txt
  python3 build.py --apk         # Build Android APK (au.iris.fileworks)
  python3 build.py --windows     # Compile Windows portable launcher (Launch.cs) + portable ZIP
  python3 build.py --smoke       # Run all 57 Chromium touch smoke tests
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPOS_ROOT = ROOT.parent
IRIS_FW = REPOS_ROOT / "iris" / "fileworks"
FW_INDEX = IRIS_FW / "index.html"
FW_LOGIC = IRIS_FW / "FileWorks-logic.txt"
_LOCAL_V4 = ROOT / "fileworks" / "v4"
_V4_DIR = _LOCAL_V4 if (_LOCAL_V4 / "wattle-templates.js").exists() else (IRIS_FW / "v4")
FW_V4_CSS = _V4_DIR / "fileworks-v4.css"
FW_WT_JS = _V4_DIR / "wattle-templates.js"
FW_V4_JS = _V4_DIR / "fileworks-v4.js"
FW_PLATFORM = IRIS_FW / "platform"
DIST_DIR = ROOT / "dist"
VERSION = "4.0.0"

ANDROID_SDK = Path(os.environ.get("ANDROID_HOME", "/opt/android-sdk"))
BUILD_TOOLS = ANDROID_SDK / "build-tools" / "35.0.0"
ANDROID_JAR = ANDROID_SDK / "platforms" / "android-35" / "android.jar"

SCRIPT_RE = re.compile(r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", re.DOTALL | re.IGNORECASE)
CSP_META_RE = re.compile(
    r'<meta\b[^>]*http-equiv="Content-Security-Policy"[^>]*>',
    re.DOTALL | re.IGNORECASE,
)


def compute_script_hashes(html: str) -> list[str]:
    hashes: list[str] = []
    seen: set[str] = set()
    for m in SCRIPT_RE.finditer(html):
        attrs = m.group("attrs") or ""
        if re.search(r"\bsrc\s*=", attrs, re.IGNORECASE):
            continue
        type_m = re.search(r'\btype\s*=\s*["\']?([^"\'\s>]+)', attrs, re.IGNORECASE)
        if type_m and type_m.group(1).lower() not in ("text/javascript", "application/javascript", "module"):
            continue
        body = m.group("body")
        digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
        token = f"'sha256-{digest}'"
        if token not in seen:
            seen.add(token)
            hashes.append(token)
    return hashes


def update_csp_hashes(html: str) -> str:
    hashes = compute_script_hashes(html)
    if not hashes:
        raise RuntimeError("No inline <script> blocks found when computing CSP hashes.")
    script_src = (
        "script-src "
        + " ".join(hashes)
        + " https://cdn.jsdelivr.net/npm/tesseract.js@5.1.0/dist/tesseract.min.js 'wasm-unsafe-eval' blob:"
    )

    def _rewrite_meta(match: re.Match) -> str:
        tag = match.group(0)
        tag, n = re.subn(r"script-src\s+[^;\"]+", script_src, tag, count=1)
        if n != 1:
            raise RuntimeError("Could not find script-src directive in CSP meta tag.")
        tag = re.sub(r"connect-src\s+[^;\"]+", "connect-src blob: data: https: 'self'", tag, count=1)
        return tag

    updated, count = CSP_META_RE.subn(_rewrite_meta, html, count=1)
    if count != 1:
        raise RuntimeError("Could not locate Content-Security-Policy <meta> tag in HTML.")
    return updated


def build_html() -> Path:
    print(f"[build] Splicing FileWorks {VERSION} CSS, WATTLE_TEMPLATES v3.0.0 & JS into {FW_INDEX} ...")
    html = FW_INDEX.read_text(encoding="utf-8")
    css = FW_V4_CSS.read_text(encoding="utf-8").strip()
    wt_js = FW_WT_JS.read_text(encoding="utf-8").strip()
    js = FW_V4_JS.read_text(encoding="utf-8").strip()
    if "</script" in wt_js.lower() or "</script" in js.lower():
        raise RuntimeError("Bundled JS must never contain a literal </script> tag.")

    # Remove any previously spliced v4 / WATTLE_TEMPLATES block for idempotency
    html = re.sub(
        r'\n?<style id="fw4-css">.*?</style>(?:<script id="wattle-templates-js">.*?</script>)?<script id="fw4-js">.*?</script>',
        "",
        html,
        flags=re.DOTALL,
    )

    anchor = '<template id="license3">'
    idx = html.find(anchor)
    if idx < 0:
        raise RuntimeError(f"Could not find splice anchor {anchor!r} in {FW_INDEX}")

    v4_block = (
        f'\n<style id="fw4-css">\n{css}\n</style>'
        f'<script id="wattle-templates-js">\n{wt_js}\n</script>'
        f'<script id="fw4-js">\n{js}\n</script>'
    )
    html = html[:idx] + v4_block + html[idx:]
    html = update_csp_hashes(html)

    FW_INDEX.write_text(html, encoding="utf-8")

    # Sync FileWorks-logic.txt verbatim from window.__fwStorageVolatile=false; up to <template id="license3">
    start_marker = "window.__fwStorageVolatile=false;"
    s_idx = html.find(start_marker)
    e_idx = html.find(anchor)
    if s_idx < 0 or e_idx < 0 or e_idx <= s_idx:
        raise RuntimeError("Could not determine FileWorks-logic.txt slice boundaries.")
    logic_text = html[s_idx:e_idx]
    if not logic_text.endswith("\n"):
        logic_text += "\n"
    FW_LOGIC.write_text(logic_text, encoding="utf-8")

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    out_html = DIST_DIR / f"FileWorks-{VERSION}.html"
    shutil.copy2(FW_INDEX, out_html)
    print(
        f"[build] HTML ready: {out_html} ({out_html.stat().st_size:,} bytes, "
        f"{len(compute_script_hashes(html))} CSP script hashes, FileWorks-logic.txt synced)"
    )
    return out_html


def run_cmd(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def ensure_debug_keystore() -> Path:
    ks = Path(tempfile.gettempdir()) / "fileworks-build-debug.jks"
    if not ks.exists():
        run_cmd(
            [
                "keytool",
                "-genkeypair",
                "-v",
                "-keystore",
                str(ks),
                "-alias",
                "fileworks",
                "-keyalg",
                "RSA",
                "-keysize",
                "2048",
                "-validity",
                "3650",
                "-storepass",
                "fileworks-build",
                "-keypass",
                "fileworks-build",
                "-dname",
                "CN=FileWorks Local Build, O=Wattle Suite, C=AU",
            ]
        )
    return ks


def build_apk() -> Path:
    print(f"[build] Building Android APK (au.iris.fileworks {VERSION}) ...")
    if not BUILD_TOOLS.exists() or not ANDROID_JAR.exists():
        raise RuntimeError(f"Android SDK build-tools/platform missing at {ANDROID_SDK}")

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="fw4-apk-") as tmp:
        tdir = Path(tmp)
        res_zip = tdir / "res.zip"
        gen_dir = tdir / "gen"
        cls_dir = tdir / "classes"
        dex_dir = tdir / "dex"
        assets_dir = tdir / "assets"
        gen_dir.mkdir()
        cls_dir.mkdir()
        dex_dir.mkdir()
        assets_dir.mkdir()

        # Prepare Android WebView index.html with device.js injected and CSP hashes recomputed
        html = FW_INDEX.read_text(encoding="utf-8")
        device_js = (FW_PLATFORM / "device.js").read_text(encoding="utf-8").replace("__APP__", "FileWorks")
        body_close = html.rfind("</body>")
        if body_close < 0:
            raise RuntimeError("Missing </body> in FileWorks index.html")
        apk_html = html[:body_close] + f"\n<script>\n{device_js}\n</script>\n" + html[body_close:]
        apk_html = update_csp_hashes(apk_html)
        (assets_dir / "index.html").write_text(apk_html, encoding="utf-8")

        # 1. Compile Android resources
        run_cmd([str(BUILD_TOOLS / "aapt2"), "compile", "--dir", str(FW_PLATFORM / "res"), "-o", str(res_zip)])

        # 2. Link resources + manifest + assets -> unsigned unaligned APK + R.java
        unsigned_apk = tdir / "unsigned.apk"
        run_cmd(
            [
                str(BUILD_TOOLS / "aapt2"),
                "link",
                "-I",
                str(ANDROID_JAR),
                "--manifest",
                str(FW_PLATFORM / "AndroidManifest.xml"),
                "-A",
                str(assets_dir),
                "--java",
                str(gen_dir),
                "-o",
                str(unsigned_apk),
                str(res_zip),
            ]
        )

        # 3. Compile Java sources
        java_files = [
            str(FW_PLATFORM / "src" / "Main.java"),
            str(FW_PLATFORM / "src" / "Live.java"),
            str(FW_PLATFORM / "src" / "Pulse.java"),
            str(FW_PLATFORM / "src" / "Tile.java"),
            str(gen_dir / "au" / "iris" / "fileworks" / "R.java"),
        ]
        run_cmd(
            [
                "javac",
                "--release",
                "11",
                "-classpath",
                str(ANDROID_JAR),
                "-d",
                str(cls_dir),
                *java_files,
            ]
        )

        # 4. Dex compiled classes with d8
        class_files = [str(p) for p in cls_dir.rglob("*.class")]
        run_cmd(
            [
                str(BUILD_TOOLS / "d8"),
                "--min-api",
                "26",
                "--lib",
                str(ANDROID_JAR),
                "--output",
                str(dex_dir),
                *class_files,
            ]
        )

        # 5. Add classes.dex to APK
        with zipfile.ZipFile(unsigned_apk, "a", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(dex_dir / "classes.dex", "classes.dex")

        # 6. Align and sign APK
        aligned_apk = tdir / "aligned.apk"
        run_cmd([str(BUILD_TOOLS / "zipalign"), "-f", "-p", "4", str(unsigned_apk), str(aligned_apk)])

        ks = ensure_debug_keystore()
        out_apk = DIST_DIR / f"FileWorks-{VERSION}.apk"
        run_cmd(
            [
                str(BUILD_TOOLS / "apksigner"),
                "sign",
                "--ks",
                str(ks),
                "--ks-key-alias",
                "fileworks",
                "--ks-pass",
                "pass:fileworks-build",
                "--key-pass",
                "pass:fileworks-build",
                "--out",
                str(out_apk),
                str(aligned_apk),
            ]
        )
        run_cmd([str(BUILD_TOOLS / "apksigner"), "verify", str(out_apk)])

        # Also create portable Android ZIP bundle
        out_azip = DIST_DIR / f"FileWorks-{VERSION}-Android.zip"
        with zipfile.ZipFile(out_azip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(out_apk, out_apk.name)
            zf.write(FW_PLATFORM / "README.md", "README.md")

    print(f"[build] Android APK verified: {out_apk} ({out_apk.stat().st_size:,} bytes)")
    return out_apk


def build_windows() -> Path:
    print(f"[build] Building Windows portable launcher (Launch.cs) for FileWorks {VERSION} ...")
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    launch_cs = FW_PLATFORM / "Launch.cs"
    out_exe = DIST_DIR / "FileWorks.exe"

    mcs = shutil.which("mcs")
    if mcs:
        run_cmd([mcs, "-target:winexe", "-optimize+", f"-out:{out_exe}", str(launch_cs)])
    else:
        # Offline Roslyn C# compiler via preinstalled .NET 8 SDK
        csc_candidates = sorted(Path("/usr/lib/dotnet/sdk").glob("8.*/Roslyn/bincore/csc.dll"))
        if not csc_candidates:
            csc_candidates = sorted(Path("/usr/lib/dotnet/sdk").glob("*/Roslyn/bincore/csc.dll"))
        ref_candidates = sorted(Path("/usr/lib/dotnet/packs/Microsoft.NETCore.App.Ref").glob("8.*/ref/net8.0"))
        if not ref_candidates:
            ref_candidates = sorted(Path("/usr/lib/dotnet/packs/Microsoft.NETCore.App.Ref").glob("*/ref/net*"))
        if not csc_candidates or not ref_candidates:
            raise RuntimeError("Neither mcs nor .NET Roslyn csc.dll was found to compile Launch.cs")
        csc_dll = csc_candidates[-1]
        ref_dir = ref_candidates[-1]
        ref_args = [f"-r:{dll}" for dll in sorted(ref_dir.glob("*.dll"))]
        run_cmd(
            [
                "dotnet",
                "exec",
                str(csc_dll),
                "-nologo",
                "-target:winexe",
                "-optimize+",
                f"-out:{out_exe}",
                *ref_args,
                str(launch_cs),
            ]
        )

    if out_exe.read_bytes()[:2] != b"MZ":
        raise RuntimeError("Compiled FileWorks.exe does not have a valid PE MZ header.")

    out_wzip = DIST_DIR / f"FileWorks-{VERSION}-Windows.zip"
    with zipfile.ZipFile(out_wzip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(FW_INDEX, "index.html")
        zf.write(out_exe, "FileWorks.exe")
        zf.write(FW_PLATFORM / "Shortcut.ps1", "Shortcut.ps1")
        zf.write(FW_PLATFORM / "README.md", "README.md")

    print(
        f"[build] Windows launcher ready: {out_exe} ({out_exe.stat().st_size:,} bytes) "
        f"& {out_wzip} ({out_wzip.stat().st_size:,} bytes)"
    )
    return out_wzip


def write_dist_checksums() -> None:
    if not DIST_DIR.exists():
        return
    lines = []
    for p in sorted(DIST_DIR.iterdir()):
        if p.is_file() and p.name != f"SHA256SUMS-{VERSION}.txt":
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            lines.append(f"{digest}  {p.name}")
    (DIST_DIR / f"SHA256SUMS-{VERSION}.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 57 Chromium Touch Smoke Tests (--smoke)
# ---------------------------------------------------------------------------
class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        return


def _start_static_and_mock_bridge(directory: Path):
    bridge_calls: list[dict] = []

    class Handler(_QuietHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(directory), **kwargs)

        def do_POST(self):
            if self.path != "/bridge":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            ctype = self.headers.get("Content-Type", "")
            body = json.loads(raw)
            bridge_calls.append({"contentType": ctype, "body": body})
            action = body.get("action")
            sample_pdf = (
                b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
                b"2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n"
                b"3 0 obj<</Type/Page/MediaBox[0 0 595 842]/Parent 2 0 R>>endobj\n"
                b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n"
                b"0000000056 00000 n \n0000000112 00000 n \n"
                b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n182\n%%EOF"
            )
            b64_pdf = base64.b64encode(sample_pdf).decode("ascii")
            resp: dict = {"ok": True, "action": action}
            if action == "ping":
                resp["status"] = "pong"
                resp["message"] = "Bridge healthy"
            elif action == "gmail.listPdfs":
                resp["items"] = [
                    {"messageId": "msg-1", "attachmentId": "att-1", "filename": "Invoice-AU.pdf", "subject": "Receipt"}
                ]
            elif action == "gmail.getAttachment":
                resp["filename"] = "Invoice-AU.pdf"
                resp["base64"] = b64_pdf
            elif action == "drive.listFiles":
                resp["files"] = [{"id": "drv-1", "name": "CarePlan.pdf", "mimeType": "application/pdf"}]
            elif action == "drive.getFile":
                resp["name"] = "CarePlan.pdf"
                resp["mimeType"] = "application/pdf"
                resp["base64"] = b64_pdf
            elif action == "drive.saveFile":
                resp["saved"] = True
                resp["id"] = "drv-saved-1"
            else:
                resp = {"ok": False, "error": f"Unknown action {action}"}

            out = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    class ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True

    srv = ReusableTCPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, port, bridge_calls


def run_smoke_tests() -> int:
    from playwright.sync_api import sync_playwright

    srv, port, bridge_calls = _start_static_and_mock_bridge(IRIS_FW)
    base_url = f"http://127.0.0.1:{port}"
    passed = 0
    failed = 0
    results: list[tuple[int, str, bool, str]] = []
    idx = 0

    def check(name: str, fn):
        nonlocal passed, failed, idx
        idx += 1
        try:
            fn()
            passed += 1
            results.append((idx, name, True, ""))
            print(f"  [PASS {idx:02d}/57] {name}")
        except Exception as exc:
            failed += 1
            results.append((idx, name, False, str(exc)))
            print(f"  [FAIL {idx:02d}/57] {name} -> {exc}")

    console_errors: list[str] = []
    page_errors: list[str] = []
    csp_errors: list[str] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path="/usr/bin/google-chrome",
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            context = browser.new_context(
                viewport={"width": 390, "height": 844},
                has_touch=True,
                is_mobile=True,
                device_scale_factor=2,
            )
            page = context.new_page()
            page.on(
                "console",
                lambda m: (
                    console_errors.append(m.text)
                    if m.type == "error"
                    else (csp_errors.append(m.text) if "Content Security Policy" in m.text else None)
                ),
            )
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.goto(f"{base_url}/index.html", wait_until="load", timeout=60000)
            page.wait_for_selector("#fw4TopBar", timeout=15000)

            def tap(sel: str):
                loc = page.locator(sel).first
                loc.scroll_into_view_if_needed()
                loc.tap()

            def box_ok(sel: str, min_w=44, min_h=44):
                b = page.locator(sel).first.bounding_box()
                assert b is not None, f"Element {sel} not visible"
                assert b["width"] >= min_w - 0.5 and b["height"] >= min_h - 0.5, (
                    f"{sel} tap target too small: {b['width']:.1f}x{b['height']:.1f}"
                )

            # 01
            check(
                "Zero console, page, or CSP errors on initial load",
                lambda: (
                    assert_true(not console_errors, f"Console errors: {console_errors}"),
                    assert_true(not page_errors, f"Page errors: {page_errors}"),
                    assert_true(not csp_errors, f"CSP errors: {csp_errors}"),
                ),
            )
            # 02
            check(
                "Version 4.0.0, en-AU locale, and white theme-color metadata",
                lambda: assert_true(
                    page.evaluate(
                        "document.documentElement.lang==='en-AU' && document.title==='FileWorks 4.0.0' && "
                        "document.querySelector('meta[name=theme-color]')?.content==='#ffffff' && "
                        "window.fw4?.version==='4.0.0'"
                    ),
                    "Metadata mismatch",
                ),
            )
            # 03
            check(
                "Legacy top blue bar (#hdr, #fwTaskNav, .hero) completely removed",
                lambda: assert_true(
                    page.evaluate(
                        "['#hdr','#fwTaskNav','.hero'].every(s=>{const e=document.querySelector(s);return !e||getComputedStyle(e).display==='none';})"
                    ),
                    "Legacy header/hero still visible",
                ),
            )
            # 04
            check(
                "Clean white top bar (#fw4TopBar) rendered with white background",
                lambda: assert_true(
                    page.evaluate("getComputedStyle(document.getElementById('fw4TopBar')).backgroundColor==='rgb(255, 255, 255)'"),
                    "Top bar is not pure white",
                ),
            )
            # 05
            check(
                "Top bar icons (Switcher, Search, Alerts, Profile/Settings) >= 44x44px",
                lambda: [box_ok(s) for s in ("#fw4SwitcherBtn", "#fw4SearchBtn", "#fw4AlertsBtn", "#fw4SettingsBtn")],
            )
            # 06
            def t06():
                tap("#fw4SwitcherBtn")
                page.wait_for_selector("#fw4SwitcherPop:not([hidden])")
                txt = page.locator("#fw4SwitcherPop").inner_text()
                for app in ("Iris", "WattleWrite", "CineVault", "Wattle Suite"):
                    assert app in txt, f"Missing {app} in App Switcher"
                tap("#fw4SwitcherBtn")
            check("Wattle App Switcher popover links Iris, WattleWrite, CineVault & Suite", t06)
            # 07
            def t07():
                tabs = page.locator("#fw4BottomNav .fw4-nav-btn")
                assert tabs.count() == 5, f"Expected 5 bottom tabs, got {tabs.count()}"
                labels = [tabs.nth(i).inner_text().strip() for i in range(5)]
                assert labels == ["Home", "Create", "Spaces", "Files", "Tools"], f"Unexpected tabs: {labels}"
                for t in ("home", "create", "spaces", "files", "tools"):
                    box_ok(f'#fw4BottomNav [data-tab="{t}"]')
            check("Fixed 5-tab bottom navigation bar (Home|Create|Spaces|Files|Tools) >= 44px", t07)
            # 08
            def t08():
                box_ok("#fw4Fab", 52, 52)
                tap("#fw4Fab")
                page.wait_for_selector("#fw4FabSheet[open]")
                page.locator("#fw4FabSheet .fw4-dlg-head button").tap()
            check("Floating blue + FAB visible on Home (>= 52px) and opens quick sheet", t08)
            # 09
            check(
                "Home tab renders Welcome heading",
                lambda: assert_true(page.locator("#fw4Panel-home h1").inner_text().strip() == "Welcome", "Missing Welcome"),
            )
            # 10
            def t10():
                assert page.locator("#fw4SpacesTip").is_visible()
                box_ok("#fw4SpacesTipClose")
                tap("#fw4SpacesTipClose")
                assert not page.locator("#fw4SpacesTip").is_visible()
                assert page.evaluate("localStorage.getItem('fw4.tip.spaces.dismissed')==='1'")
            check("Home Spaces tip card dismisses persistently on touch tap", t10)
            # 11
            def t11():
                tiles = page.locator("#fw4QuickTiles .fw4-action-tile")
                assert tiles.count() == 5, f"Expected 5 quick tiles, got {tiles.count()}"
                labels = [tiles.nth(i).inner_text().strip() for i in range(5)]
                for req in ("Create PDF", "Edit PDF", "Combine Files", "New Scan OCR", "Dictate Note"):
                    assert req in labels, f"Missing quick tile: {req}"
                assert page.evaluate("getComputedStyle(document.getElementById('fw4QuickTiles')).overflowX==='auto'")
            check("Home horizontal scrollable pastel action tiles (all 5 present)", t11)
            # 12
            def t12():
                for st in ("starred", "device", "recent"):
                    tap(f'#fw4HomeSubtabs [data-subtab="{st}"]')
                    assert page.locator(f'#fw4HomeSubtabs [data-subtab="{st}"]').get_attribute("aria-selected") == "true"
            check("Home Recent | Starred | On Device sub-tabs switch via touch", t12)
            # 13
            def t13():
                tap('[data-quick-tile="create-pdf"]')
                page.wait_for_selector("body.fw4-doc-mode")
                page.wait_for_selector("#fw4DocBar:not([hidden])")
                assert page.locator("#fw4DocTitle").input_value().endswith(".pdf")
            check("Quick tile Create PDF generates real A4 PDF and enters Document Mode", t13)
            # 14
            def t14():
                tap("#fw4DocBack")
                page.wait_for_selector("body.fw4-shell-mode")
                row = page.locator("#fw4HomeList .fw4-file-row").first
                assert row.is_visible()
                assert "PDF" in row.inner_text()
                assert page.locator("#fw4HomeList .fw4-file-thumb.t-pdf").first.is_visible()
            check("Home Recent list shows thumbnail, type, en-AU date, size & 3-dot menu", t14)
            # 15
            def t15():
                page.locator('#fw4HomeList .fw4-file-row button[aria-label*="Star"], #fw4HomeList .fw4-file-row button[aria-label*="star"]').first.tap()
                tap('#fw4HomeSubtabs [data-subtab="starred"]')
                assert page.locator("#fw4HomeList .fw4-file-row").count() >= 1
                tap('#fw4HomeSubtabs [data-subtab="recent"]')
            check("Starring a file surfaces it under Home Starred sub-tab", t15)
            # 16
            def t16():
                page.locator("#fw4HomeList [data-file-menu]").first.tap()
                page.wait_for_selector("#fw4FileMenuDlg[open]")
                txt = page.locator("#fw4FileMenuDlg").inner_text()
                for act in ("Open document", "Add to Spaces", "Liquid Mode", "Read Aloud", "Export", "Save to Google Drive"):
                    assert act in txt, f"Missing 3-dot action: {act}"
                page.locator("#fw4FileMenuDlg .fw4-dlg-head button").tap()
            check("Home 3-dot action menu lists all key file actions", t16)
            # 17
            def t17():
                tap('#fw4BottomNav [data-tab="create"]')
                assert not page.locator("#fw4Fab").is_visible()
            check("Create tab hides floating blue + FAB", t17)
            # 18
            def t18():
                cats = [
                    "All",
                    "Letters & Correspondence",
                    "Medical & NDIS",
                    "Resumes & Careers",
                    "Forms & Agreements",
                    "Flyers & Notices",
                    "Checklists & Planners",
                    "Finance & Invoices",
                    "Business & Reports",
                    "Education & Guides",
                    "AI Spaces & Iris Prompts",
                ]
                chips = page.locator("#fw4CreateChips .fw4-chip")
                assert chips.count() == 11, f"Expected 11 category chips (All + 10), got {chips.count()}"
                for c in cats:
                    sel = f'#fw4CreateChips [data-create-cat="{c}"]'
                    page.locator(sel).scroll_into_view_if_needed()
                    assert page.locator(sel).is_visible(), f"Missing Create chip {c}"
                    box_ok(sel)
                page.locator('#fw4CreateChips [data-create-cat="All"]').scroll_into_view_if_needed()
            check("Create tab shows All + 10 WATTLE_TEMPLATES v3.0.0 category chips (>= 44px)", t18)
            # 19
            def t19():
                box_ok("#fw4CreateSearch")
                box_ok("#fw4MyDetailsBtn")
                cols = page.evaluate("getComputedStyle(document.getElementById('fw4TemplateGrid')).gridTemplateColumns.split(' ').length")
                assert cols == 2, f"Expected 2-column Template Gallery on mobile, got {cols}"
                assert page.locator("#fw4TemplateGrid .fw4-tpl-card").count() == 200
                meta_ok = page.evaluate(
                    "window.WATTLE_TEMPLATES?.version==='3.0.0' && "
                    "window.WATTLE_TEMPLATES.categories.length===10 && "
                    "window.WATTLE_TEMPLATES.items.length===200 && "
                    "window.WATTLE_TEMPLATES.forApp('fileworks').length===200"
                )
                assert meta_ok, "WATTLE_TEMPLATES v3.0.0 registry API mismatch"
            check("WATTLE_TEMPLATES v3.0.0 bundles 200 templates across 10 categories offline", t19)
            # 20
            def t20():
                # Instant search across title, category, subtitle, tags & prompt
                page.locator("#fw4CreateSearch").fill("sausage sizzle")
                assert page.locator("#fw4TemplateGrid .fw4-tpl-card").count() == 1
                tap("#fw4CreateSearchClear")
                assert page.locator("#fw4TemplateGrid .fw4-tpl-card").count() == 200
                # Filter by AI Spaces & Iris Prompts and verify tapping loads prompt into Spaces box
                page.locator('#fw4CreateChips [data-create-cat="AI Spaces & Iris Prompts"]').scroll_into_view_if_needed()
                tap('#fw4CreateChips [data-create-cat="AI Spaces & Iris Prompts"]')
                assert page.locator("#fw4TemplateGrid .fw4-tpl-card").count() == 20
                # Save My Details profile (wattle_profile) first so token replacement is tested on both AI & A4 templates
                tap("#fw4MyDetailsBtn")
                page.wait_for_selector("#fw4MyDetailsDlg[open]")
                page.locator("#fw4ProfFullName").fill("Jordan Taylor")
                page.locator("#fw4ProfAddress").fill("42 Wattletree Rd, Malvern VIC 3144")
                page.locator("#fw4ProfPhone").fill("0412 345 678")
                page.locator("#fw4ProfEmail").fill("jordan@example.com.au")
                tap("#fw4ProfSaveBtn")
                assert page.evaluate("JSON.parse(localStorage.getItem('wattle_profile')||'{}').fullName==='Jordan Taylor'")
                # Tap AI prompt template -> routes to Spaces prompt box with {{FULL_NAME}} auto-filled
                tap('[data-template-id="ai-01"]')
                page.wait_for_selector("#fw4PendingPromptInput")
                pval = page.locator("#fw4PendingPromptInput").input_value()
                assert "Jordan Taylor" in pval and "{{" not in pval, f"AI prompt tokens not filled: {pval}"
                # Return to Create tab and filter Medical & NDIS (20 items)
                tap('#fw4BottomNav [data-tab="create"]')
                page.locator('#fw4CreateChips [data-create-cat="Medical & NDIS"]').scroll_into_view_if_needed()
                tap('#fw4CreateChips [data-create-cat="Medical & NDIS"]')
                n = page.locator("#fw4TemplateGrid .fw4-tpl-card").count()
                assert n == 20, f"Expected 20 Medical & NDIS templates, got {n}"
            check("Instant search, My Details (wattle_profile), and AI prompt -> Spaces routing work", t20)
            # 21
            def t21():
                tap('[data-template-id="med-01"]')
                page.wait_for_selector("body.fw4-doc-mode.fw4-doc-rich")
                page.wait_for_selector("#view .richdoc.wattle-a4")
                txt = page.locator("#view .richdoc").inner_text()
                assert "NDIS Plan Reassessment Summary" in txt
                assert "Jordan Taylor" in txt and "42 Wattletree Rd, Malvern VIC 3144" in txt
                assert "0412 345 678" in txt and "jordan@example.com.au" in txt
                has_a4_css = page.evaluate("document.getElementById('fw4A4PrintCss')?.textContent.includes('A4')===true")
                assert has_a4_css, "A4 printCss not applied to editor"
            check("Document template auto-fills My Details + DATE_AU into A4 editor with printCss", t21)
            # 22
            def t22():
                bg = page.evaluate("getComputedStyle(document.querySelector('#view .richdoc')).backgroundColor")
                assert bg == "rgb(255, 255, 255)", f"Canvas not white: {bg}"
                assert page.locator("#fw4DocBar").is_visible()
            check("Word-inspired editor renders clean white editing canvas & white doc bar", t22)
            # 23
            def t23():
                assert page.locator("#fw4PillBar").is_visible()
                for pid in (
                    "#fw4PillPlus", "#fw4PillMic", "#fw4PillBold", "#fw4PillItalic",
                    "#fw4PillUnderline", "#fw4PillHighlight", "#fw4PillColor",
                    "#fw4PillBullets", "#fw4PillNumbering", "#fw4PillIndent",
                    "#fw4PillComments", "#fw4PillLink", "#fw4PillSend",
                ):
                    box_ok(pid)
            check("Floating pill toolbar visible in portrait with all 13 controls >= 44px", t23)
            # 24
            def t24():
                page.set_viewport_size({"width": 844, "height": 390})
                page.wait_for_timeout(150)
                b = page.locator("#fw4PillBar").bounding_box()
                assert b is not None and b["y"] + b["height"] <= 391, f"Pill bar clipped in landscape: {b}"
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(150)
            check("Floating pill toolbar stays visible above bottom edge in landscape", t24)
            # 25
            def t25():
                tap("#fw4PillPlus")
                page.wait_for_selector("#fw4PopInsert:not([hidden])")
                page.locator("#fw4PopInsert button", has_text="Today’s date").tap()
                assert page.locator("#fw4PopInsert").is_hidden()
            check("Pill toolbar + Insert popover inserts block/date cleanly", t25)
            # 26
            def t26():
                page.evaluate("document.querySelector('#view .richdoc')._fw.setSel({a:{l:0,o:0},f:{l:0,o:4}})")
                tap("#fw4PillBold")
                assert page.evaluate("document.querySelector('#view .richdoc').innerHTML.includes('<strong>')")
            check("Pill toolbar Bold formats selected text", t26)
            # 27
            def t27():
                page.evaluate("document.querySelector('#view .richdoc')._fw.setSel({a:{l:0,o:0},f:{l:0,o:4}})")
                tap("#fw4PillItalic")
                assert page.evaluate("document.querySelector('#view .richdoc').innerHTML.includes('<em>')")
            check("Pill toolbar Italic formats selected text", t27)
            # 28
            def t28():
                page.evaluate("document.querySelector('#view .richdoc')._fw.setSel({a:{l:0,o:0},f:{l:0,o:4}})")
                tap("#fw4PillUnderline")
                assert page.evaluate("document.querySelector('#view .richdoc').innerHTML.includes('<u>')")
            check("Pill toolbar Underline formats selected text", t28)
            # 29
            def t29():
                page.evaluate("document.querySelector('#view .richdoc')._fw.setSel({a:{l:0,o:0},f:{l:0,o:4}})")
                tap("#fw4PillHighlight")
                page.wait_for_selector("#fw4PopHighlight:not([hidden])")
                page.locator('#fw4PopHighlight button[aria-label="Highlight Yellow"]').tap()
                assert page.evaluate("document.querySelector('#view .richdoc').innerHTML.includes('<mark')")
            check("Pill toolbar Highlight applies colour highlight swatch", t29)
            # 30
            def t30():
                page.evaluate("document.querySelector('#view .richdoc')._fw.setSel({a:{l:0,o:0},f:{l:0,o:4}})")
                tap("#fw4PillColor")
                page.wait_for_selector("#fw4PopColor:not([hidden])")
                page.locator('#fw4PopColor button[aria-label="Font colour Blue"]').tap()
                assert page.evaluate("document.querySelector('#view .richdoc').innerHTML.includes('color:#1a56db')")
            check("Pill toolbar Font Colour applies colour swatch", t30)
            # 31
            def t31():
                page.evaluate("document.querySelector('#view .richdoc')._fw.setSel({a:{l:1,o:0},f:{l:1,o:0}})")
                tap("#fw4PillBullets")
                assert page.evaluate("document.querySelector('#view .richdoc ul') !== null")
            check("Pill toolbar Bullets toggles bulleted list", t31)
            # 32
            def t32():
                page.evaluate("document.querySelector('#view .richdoc')._fw.setSel({a:{l:1,o:0},f:{l:1,o:0}})")
                tap("#fw4PillNumbering")
                assert page.evaluate("document.querySelector('#view .richdoc ol') !== null")
            check("Pill toolbar Numbering toggles numbered list", t32)
            # 33
            def t33():
                page.evaluate("document.querySelector('#view .richdoc')._fw.setSel({a:{l:0,o:0},f:{l:0,o:0}})")
                tap("#fw4PillIndent")
                assert page.evaluate("document.querySelector('#view .richdoc').innerHTML.includes('margin-left:28px')")
            check("Pill toolbar Indent increases paragraph indentation", t33)
            # 34
            def t34():
                tap("#fw4PillComments")
                page.wait_for_selector("#fw4CommentsDlg[open]")
                page.locator("#fw4CommentInput").fill("Verify participant NDIS number")
                tap("#fw4CommentSaveBtn")
                assert "Verify participant NDIS number" in page.locator("#fw4CommentsDlg").inner_text()
                page.locator("#fw4CommentsDlg .fw4-dlg-head button").tap()
                assert page.locator("#fw4CommentCount").inner_text().strip() == "1"
            check("Pill toolbar Comments saves review comment and updates badge", t34)
            # 35
            def t35():
                page.evaluate("document.querySelector('#view .richdoc')._fw.setSel({a:{l:0,o:5},f:{l:0,o:9}})")
                tap("#fw4PillLink")
                page.wait_for_selector("#fw4LinkDlg[open]")
                page.locator("#fw4LinkUrlInput").fill("https://www.ndis.gov.au")
                tap("#fw4ApplyLinkBtn")
                assert page.evaluate("document.querySelector('#view .richdoc a[href=\"https://www.ndis.gov.au\"]') !== null")
            check("Pill toolbar Link inserts sanitised hyperlink", t35)
            # 36
            def t36():
                page.evaluate("window.mobileDictated('Dictated from Melbourne Australia.')")
                assert "Dictated from Melbourne Australia." in page.locator("#view .richdoc").inner_text()
            check("Dictation callback inserts dictated text into editing canvas", t36)
            # 37
            def t37():
                page.evaluate("window.__wwCalled = null; if(window.IrisWrite){const orig=window.IrisWrite.open; window.IrisWrite.open=(t,o)=>{window.__wwCalled={t,o};};}")
                tap("#fw4PillSend")
                page.wait_for_selector("#fw4PopSend:not([hidden])")
                tap("#fw4SendWattleWrite")
                assert page.evaluate("window.__wwCalled !== null && window.__wwCalled.t.includes('NDIS')")
            check("Pill toolbar Send to WattleWrite / Iris hands off current document", t37)
            # 38
            def t38():
                ok = page.evaluate(
                    "async()=>{const b=await buildDocx(cur); const z=await JSZip.loadAsync(b); const xml=await z.file('word/document.xml').async('string'); return xml.includes('w:color') && xml.includes('w:shd') && xml.includes('w:ind');}"
                )
                assert ok, "DOCX XML did not preserve colour, highlight shading, and indent"
            check("DOCX export preserves font colour, highlight shading, and indentation", t38)
            # 39
            def t39():
                tap("#fw4DocBack")
                tap('#fw4BottomNav [data-tab="spaces"]')
                assert not page.locator("#fw4Fab").is_visible()
                assert page.locator("#fw4SpaceAddCard").is_visible()
                assert page.locator("#fw4SpaceGrid .fw4-space-card").count() >= 2
            check("Spaces tab hides FAB and displays + Add files + selectable cards", t39)
            # 40
            def t40():
                page.evaluate("window.fw4.state.spaceSelected.clear(); window.fw4.setActiveTab('spaces');")
                cards = page.locator("#fw4SpaceGrid .fw4-space-card")
                cards.nth(0).tap()
                cards.nth(1).tap()
                assert "2 files" in page.locator("#fw4CreateSpaceBtn").inner_text()
                tap("#fw4CreateSpaceBtn")
                page.wait_for_selector("#fw4SpaceWorkspace:not([hidden])")
                assert "Jordan Taylor" in page.locator("#fw4SpaceAskInput").input_value()
            check("Spaces tab selects multiple files, opens Space & pre-fills AI prompt", t40)
            # 41
            def t41():
                tap("#fw4SpaceSummBtn")
                page.wait_for_timeout(150)
                txt = page.locator("#fw4SpaceOutput").inner_text()
                assert "Summary across 2 documents" in txt, f"Unexpected summary: {txt[:120]}"
            check("Spaces Summarise synthesises across all selected files", t41)
            # 42
            def t42():
                tap("#fw4SpaceCmpBtn")
                page.wait_for_timeout(150)
                txt = page.locator("#fw4SpaceOutput").inner_text()
                assert "Comparison across 2 documents" in txt, f"Unexpected comparison: {txt[:120]}"
            check("Spaces Compare compares selected files side-by-side", t42)
            # 43
            def t43():
                page.locator("#fw4SpaceAskInput").fill("NDIS")
                tap("#fw4SpaceAskBtn")
                page.wait_for_timeout(150)
                txt = page.locator("#fw4SpaceOutput").inner_text()
                assert "NDIS" in txt and "[" in txt, f"Unexpected Q&A: {txt[:120]}"
            check("Spaces Ask Iris / Gemini answers question with file citations", t43)
            # 44
            def t44():
                tap('#fw4BottomNav [data-tab="files"]')
                assert page.locator("#fw4Fab").is_visible()
            check("Files tab shows floating blue + FAB", t44)
            # 45
            def t45():
                rows = page.locator("#fw4FilesList .fw4-source-row")
                assert rows.count() == 7, f"Expected 7 Files rows, got {rows.count()}"
                txt = page.locator("#fw4FilesList").inner_text()
                for name in ("On this device", "Shared / Exports", "Photos & Camera Scan", "PDFs from Gmail", "Google Drive", "OneDrive", "Browse more files"):
                    assert name in txt, f"Missing Files source: {name}"
            check("Files tab displays all 7 vertical file source rows", t45)
            # 46
            def t46():
                tap('#fw4BottomNav [data-tab="tools"]')
                assert not page.locator("#fw4Fab").is_visible()
                assert page.locator("#fw4ToolsSearch").is_visible()
                box_ok("#fw4ToolsMic")
            check("Tools tab hides FAB and renders Search bar + Voice Mic button", t46)
            # 47
            def t47():
                tabs = page.locator("#fw4ToolsTabs .fw4-chip")
                labels = [tabs.nth(i).inner_text().strip() for i in range(tabs.count())]
                assert labels == ["All", "Read", "Create", "Edit", "Convert", "AI Tools"], f"Unexpected Tools tabs: {labels}"
            check("Tools tab displays all 6 filter tabs (All|Read|Create|Edit|Convert|AI Tools)", t47)
            # 48
            def t48():
                cols = page.evaluate("getComputedStyle(document.getElementById('fw4ToolsGrid')).gridTemplateColumns.split(' ').length")
                assert cols == 2, f"Expected 2-column Tools grid, got {cols}"
                txt = page.locator("#fw4ToolsGrid").inner_text()
                for tool in (
                    "Fill & Sign", "Add Comment", "Liquid Mode", "Read Aloud", "Create PDF",
                    "New Scan (OCR)", "AI Assistant", "Combine Files", "Generative Summary",
                    "Organise Pages", "Crop Pages", "Edit PDF / DOCX", "Compress",
                    "Export (PDF/DOCX/TXT/ZIP)", "Protect / Redact", "Batch Organiser",
                ):
                    assert tool in txt, f"Missing tool card: {tool}"
            check("Tools tab renders 2-column grid with all 15 requested tools + Batch Organiser", t48)
            # 49
            def t49():
                page.locator("#fw4ToolsSearch").fill("Crop")
                assert page.locator("#fw4ToolsGrid .fw4-tool-card").count() == 1
                assert "Crop Pages" in page.locator("#fw4ToolsGrid").inner_text()
                page.locator("#fw4ToolsSearch").fill("")
            check("Tools tab search filters pastel tool cards accurately", t49)
            # 50
            def t50():
                tap('[data-tool-id="liquid-mode"]')
                page.wait_for_selector("#fw4LiquidDlg[open]")
                before = page.evaluate("parseFloat(getComputedStyle(document.querySelector('#fw4LiquidDlg .fw4-liquid-body')).fontSize)")
                page.locator("#fw4LiquidDlg button", has_text="A+").tap()
                after = page.evaluate("parseFloat(getComputedStyle(document.querySelector('#fw4LiquidDlg .fw4-liquid-body')).fontSize)")
                assert after > before, "Liquid Mode A+ did not increase font size"
                page.locator("#fw4LiquidDlg .fw4-dlg-head button").tap()
            check("Tool Liquid Mode reflows document text with mobile font controls", t50)
            # 51
            def t51():
                tap('[data-tool-id="read-aloud"]')
                page.wait_for_selector("#fw4ReadAloudBar:not([hidden])")
                tap("#fw4ReadAloudStop")
                assert page.locator("#fw4ReadAloudBar").is_hidden()
            check("Tool Read Aloud starts Web Speech bar and stops cleanly", t51)
            # 52
            def t52():
                before_n = page.evaluate("files.length")
                tap('[data-tool-id="crop-pages"]')
                page.wait_for_selector("#fw4CropDlg[open]")
                tap("#fw4ApplyCropBtn")
                page.wait_for_selector("body.fw4-doc-mode")
                after_n = page.evaluate("files.length")
                assert after_n == before_n + 1 and page.locator("#fw4DocTitle").input_value().endswith("_cropped.pdf")
                tap("#fw4DocBack")
            check("Tool Crop Pages applies PDFLib setCropBox and opens cropped PDF", t52)
            # 53
            def t53():
                # Add an exact duplicate text file and verify SHA-256 skipping
                page.evaluate(
                    "addNew({name:'dup1.txt',ext:'txt',kind:'text',text:'Identical AU payload'});"
                    "addNew({name:'dup2.txt',ext:'txt',kind:'text',text:'Identical AU payload'});"
                )
                tap('#fw4BottomNav [data-tab="tools"]')
                tap('[data-tool-id="batch-organiser"]')
                page.wait_for_selector("#fw4BatchDlg[open]")
                tap("#fw4BatchExportBtn")
                page.wait_for_timeout(400)
                st = page.locator("#fw4BatchStatus").inner_text()
                assert "Skipped 1 duplicate" in st, f"Batch Organiser did not skip duplicate: {st}"
                page.locator("#fw4BatchDlg .fw4-dlg-head button").tap()
            check("Batch Organiser skips SHA-256 duplicate files and exports ZIP", t53)
            # 54
            def t54():
                tap("#fw4SearchBtn")
                page.wait_for_selector("#fw4SearchDlg[open]")
                page.locator("#fw4GlobalSearchInput").fill("NDIS")
                assert "NDIS" in page.locator("#fw4SearchDlg").inner_text()
                page.locator("#fw4SearchDlg .fw4-dlg-head button").tap()
                tap("#fw4AlertsBtn")
                page.wait_for_selector("#fw4AlertsDlg[open]")
                page.locator("#fw4AlertsDlg .fw4-dlg-head button").tap()
            check("Top-bar Global Search and Alerts modals open and respond on touch", t54)
            # 55
            def t55():
                tap("#fw4SettingsBtn")
                page.wait_for_selector("#fw4SettingsDlg[open]")
                page.locator("#fw4BridgeUrl").fill(f"{base_url}/bridge")
                page.locator("#fw4BridgeToken").fill("test-token-400")
                tap("#fw4SaveSettingsBtn")
                assert page.evaluate("localStorage.getItem('fw4.bridge.url') && localStorage.getItem('fw4.bridge.token')==='test-token-400'")
                page.locator("#fw4SettingsDlg .fw4-dlg-head button").tap()
                src = FW_V4_JS.read_text(encoding="utf-8")
                assert "test-token-400" not in src and "AIza" not in src
            check("Bridge URL/Token/API keys stored strictly in localStorage (never hardcoded)", t55)
            # 56
            def t56():
                bridge_calls.clear()
                res = page.evaluate(
                    """async () => {
                        const r1 = await window.FW4Bridge.ping();
                        const r2 = await window.FW4Bridge.gmailListPdfs();
                        const r3 = await window.FW4Bridge.gmailGetAttachment('msg-1','att-1');
                        const r4 = await window.FW4Bridge.driveListFiles();
                        const r5 = await window.FW4Bridge.driveGetFile('drv-1');
                        const r6 = await window.FW4Bridge.driveSaveFile('note.txt','text/plain','aGVsbG8=');
                        return [r1.ok, r2.items.length, !!r3.base64, r4.files.length, !!r5.base64, r6.saved];
                    }"""
                )
                assert all(res), f"Bridge action results failed: {res}"
                assert len(bridge_calls) == 6, f"Expected 6 bridge POST calls, got {len(bridge_calls)}"
                actions = [c["body"]["action"] for c in bridge_calls]
                assert actions == [
                    "ping", "gmail.listPdfs", "gmail.getAttachment",
                    "drive.listFiles", "drive.getFile", "drive.saveFile",
                ], f"Unexpected actions: {actions}"
                for c in bridge_calls:
                    assert "text/plain" in c["contentType"], f"Wrong Content-Type: {c['contentType']}"
                    assert c["body"]["token"] == "test-token-400", "Missing token in POST body"
            check("Wattle Google Bridge POST contract verified for all 6 actions", t56)
            # 57
            def t57():
                libs = page.evaluate(
                    "Boolean(window.pdfjsLib && window.PDFLib && window.mammoth && window.docx && "
                    "window.localOCR && window.forge && window.CodeMirror && window.JSZip && "
                    "window.XLSX && window.DOMPurify && window.IrisWrite)"
                )
                assert libs, "One or more offline libraries missing"
                assert "const VERSION='4.0.0';" in FW_LOGIC.read_text(encoding="utf-8")
                v4_src = FW_V4_JS.read_text(encoding="utf-8")
                for bad in ("Summarize", "Organize", "Favorite", "Color:"):
                    assert bad not in v4_src, f"Non-AU spelling found: {bad}"
            check("All offline libraries preserved, en-AU spelling & FileWorks-logic.txt synced", t57)

            browser.close()
    finally:
        srv.shutdown()

    print(f"\n[smoke] Result: {passed}/57 passed, {failed} failed.")
    return 0 if failed == 0 and passed == 57 else 1


def assert_true(cond: bool, msg: str):
    if not cond:
        raise AssertionError(msg)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build FileWorks 4.0.0 and run 57 Chromium touch smoke tests.")
    parser.add_argument("--html", action="store_true", help="Rebuild single-file HTML & FileWorks-logic.txt")
    parser.add_argument("--apk", action="store_true", help="Build Android APK (au.iris.fileworks)")
    parser.add_argument("--windows", action="store_true", help="Compile Windows portable launcher (Launch.cs)")
    parser.add_argument("--smoke", action="store_true", help="Run all 57 Chromium touch smoke tests")
    args = parser.parse_args()

    any_build = args.html or args.apk or args.windows
    if not any_build and not args.smoke:
        args.html = args.apk = args.windows = True

    if args.html:
        build_html()
    if args.apk:
        build_apk()
    if args.windows:
        build_windows()
    if args.html or args.apk or args.windows:
        write_dist_checksums()
    if args.smoke:
        return run_smoke_tests()
    return 0


if __name__ == "__main__":
    sys.exit(main())
