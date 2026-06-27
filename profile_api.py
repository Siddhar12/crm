#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TrackMyDea — LinkedIn profile fetch companion.

A tiny standalone Flask service that powers the "⚡ Fetch from LinkedIn" button
in index.html. Paste a profile URL → it opens that profile with your existing
logged-in scraper session and returns {name, role, company, photo}.

It does NOT modify the scraper. It only *imports* a couple of helper functions
from it (so it reuses the same logged-in browser profile and parsing logic).

Run it with the same Python you use for the scraper:

    # point this at your scraper folder if it isn't D:\\scraper
    set SCRAPER_DIR=D:\\scraper
    python profile_api.py

Then it listens on http://127.0.0.1:5001  — leave it running while you use the app.
"""

import os
import sys
import asyncio

from flask import Flask, jsonify, request

# ── Locate the scraper and borrow its helpers (no changes made to it) ──────────
SCRAPER_DIR = os.environ.get("SCRAPER_DIR", r"D:\scraper")
if SCRAPER_DIR not in sys.path:
    sys.path.insert(0, SCRAPER_DIR)

try:
    from linkedin_scraper import _make_context, _company_from_title  # type: ignore
    import accounts  # the scraper's multi-account manager
    # CRITICAL: point _make_context at the ACTIVE logged-in account folder, exactly
    # like the scraper's app.py does on startup. Without this we'd launch the default
    # (possibly logged-out) profile and LinkedIn serves a guest/wall page.
    try:
        _ACTIVE_DIR = accounts.apply_active()
    except Exception:
        _ACTIVE_DIR = "(scraper default profile)"
except Exception as e:  # pragma: no cover
    print(f"\n  ✗ Couldn't import the scraper from: {SCRAPER_DIR}\n    {e}")
    print("    Set SCRAPER_DIR to your scraper folder and run again "
          "with the scraper's Python.\n")
    raise

PORT = int(os.environ.get("PROFILE_API_PORT", "5001"))

app = Flask(__name__)


@app.after_request
def _cors(resp):
    # The app may be opened from file:// (Origin: null); allow any origin since
    # this only listens on localhost.
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


async def _scrape_profile(url: str) -> dict:
    """Open one LinkedIn profile with the logged-in session and read the basics."""
    from playwright.async_api import async_playwright

    out = {"name": "", "role": "", "company": "", "photo": "",
           "location": "", "profile_url": url}

    async with async_playwright() as p:
        _, context = await _make_context(p)
        page = await context.new_page()
        try:
            # Warm up the session first (like the scraper does) so LinkedIn treats us
            # as logged in before we open the profile.
            await page.goto("https://www.linkedin.com/feed/",
                            wait_until="domcontentloaded", timeout=30000)
            if any(s in page.url.lower() for s in ("login", "authwall", "checkpoint")):
                raise RuntimeError(
                    "The scraper's active account isn't logged in. Open the scraper, "
                    "sign in (or switch to a logged-in account), then retry.")
            await asyncio.sleep(1.5)

            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            # NB: don't wait for "networkidle" — LinkedIn keeps long-poll/websocket
            # connections open and never goes idle.
            if any(s in page.url.lower() for s in ("login", "authwall", "checkpoint")):
                raise RuntimeError(
                    "Hit a LinkedIn auth wall opening that profile. Make sure the "
                    "scraper's active account is logged in, then retry.")
            # Poll until the profile's name <h1> actually renders. LinkedIn's SPA can
            # take 15-30s to paint the top card in an automated browser, so a single
            # short wait reads an empty page. Scroll each round to trigger lazy-load
            # (incl. the profile photo).
            for _ in range(40):
                ready = await page.evaluate(
                    """() => [...document.querySelectorAll('h1')].some(h => {
                         const t = (h.textContent || '').trim();
                         return t.length > 1 && t.toLowerCase() !== 'linkedin';
                       })"""
                )
                if ready:
                    break
                await page.evaluate("window.scrollBy(0, 400)")
                await asyncio.sleep(1.0)
            # settle, then scroll back to the top so the top-card photo is mounted
            await asyncio.sleep(1.0)
            await page.evaluate("window.scrollTo(0, 0)")
            await asyncio.sleep(0.6)

            # Read everything in ONE in-browser pass. Returns immediately (never
            # auto-waits) and leans on Open Graph meta + <title>, which are far more
            # stable than LinkedIn's churning CSS class names.
            info = await page.evaluate(
                """() => {
                    const txt = (el) => el ? (el.textContent || '').trim() : '';
                    const q = (s) => document.querySelector(s);
                    const meta = (p) => {
                      const el = document.querySelector(`meta[property="${p}"]`)
                              || document.querySelector(`meta[name="${p}"]`);
                      return el ? (el.getAttribute('content') || '') : '';
                    };

                    // name: first non-empty real <h1>, else og:title, else <title>
                    let name = '';
                    for (const h of Array.from(document.querySelectorAll('h1'))) {
                      const t = txt(h);
                      if (t && t.toLowerCase() !== 'linkedin') { name = t; break; }
                    }
                    if (!name) name = (meta('og:title') || '').trim();
                    if (!name) {
                      let t = (document.title || '').replace(/^\\(\\d+\\+?\\)\\s*/, '');
                      name = t.split('|')[0].trim();
                    }

                    // role / headline
                    let role = '';
                    for (const s of ['div.text-body-medium.break-words',
                                     '.pv-text-details__left-panel .text-body-medium',
                                     'main .text-body-medium',
                                     'div.text-body-medium']) {
                      const el = q(s);
                      if (el && txt(el)) { role = txt(el); break; }
                    }

                    const location = txt(q(
                      'span.text-body-small.inline.t-black--light.break-words'));

                    // photo: top-card img, else og:image
                    let photo = '';
                    const psels = ['img.pv-top-card-profile-picture__image--show',
                                   'img.pv-top-card-profile-picture__image',
                                   'img.profile-photo-edit__preview',
                                   '.pv-top-card__photo img',
                                   'button img.evi-image'];
                    for (const s of psels) {
                      const el = q(s);
                      if (el && el.src && el.src.startsWith('http')) { photo = el.src; break; }
                    }
                    if (!photo && name) {
                      const n = name.toLowerCase();
                      const hit = Array.from(document.querySelectorAll('img'))
                        .find(i => (i.alt||'').trim().toLowerCase() === n
                                   && i.src && i.src.startsWith('http'));
                      if (hit) photo = hit.src;
                    }
                    if (!photo) photo = meta('og:image');

                    return {
                      name, role, location, photo,
                      _title: document.title,
                      _h1count: document.querySelectorAll('h1').length,
                      _url: window.location.href,
                    };
                }"""
            )
            out["name"] = (info.get("name") or "").strip()
            out["role"] = (info.get("role") or "").strip()
            out["location"] = (info.get("location") or "").strip()
            out["photo"] = info.get("photo") or ""
            out["_debug"] = {k: info.get(k) for k in ("_title", "_h1count", "_url")}

            # DEBUG: dump what the automated browser actually sees, so we can tell a
            # guest/wall page apart from a render-timing problem.
            if os.environ.get("PROFILE_API_DEBUG"):
                try:
                    dbg = os.environ["PROFILE_API_DEBUG"]
                    os.makedirs(dbg, exist_ok=True)
                    await page.screenshot(path=os.path.join(dbg, "li_debug.png"))
                    html = await page.content()
                    with open(os.path.join(dbg, "li_debug.html"), "w",
                              encoding="utf-8", errors="replace") as f:
                        f.write(html)
                except Exception:
                    pass
        finally:
            await context.close()

    out["company"] = _company_from_title(out.get("role", "")) or ""
    return out


@app.route("/api/profile", methods=["GET", "POST", "OPTIONS"])
def api_profile():
    if request.method == "OPTIONS":
        return ("", 204)
    url = ((request.json or {}).get("url", "") if request.method == "POST"
           else request.args.get("url", "")) or ""
    url = url.strip()
    if "linkedin.com/in/" not in url:
        return jsonify({"error": "Provide a LinkedIn profile URL (…/in/…)"}), 400
    try:
        data = asyncio.run(_scrape_profile(url))
        if not data.get("name"):
            return jsonify({"error": "Could not read the profile — it may be "
                                     "private, or the page layout changed.", **data}), 502
        return jsonify({"ok": True, **data})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/ping")
def api_ping():
    return jsonify({"ok": True, "service": "trackmydea-profile-api"})


if __name__ == "__main__":
    print(f"\n  TrackMyDea profile API — http://127.0.0.1:{PORT}")
    print(f"  Using scraper at:    {SCRAPER_DIR}")
    print(f"  Active LinkedIn dir: {_ACTIVE_DIR}")
    print("  Leave this running while you use the app. Ctrl+C to quit.\n")
    app.run(host="127.0.0.1", port=PORT, threaded=True)
