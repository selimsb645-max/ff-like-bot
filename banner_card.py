#!/usr/bin/env python3
"""
Profile banner-card renderer for the FF BD bot (/banner command).

Adapted 2026-11-29 from the inspected RG-BANNER-API compositor
(~/workspace/banner-api-inspect/, see its REPORT.md): only the Pillow
composition half was taken — the Flask shell is gone and the
"t.me/HYPER_APEX_PRIME" watermark was dropped, not carried over.

Player data does NOT come from an external info API (the original's
INFO_API was a placeholder). bot.py feeds in the fields from the bot's
own authenticated GetPlayerPersonalShow lookup (ff_bd_api.get_banner_info):
name, level, likes, banner_id, avatar_id (head-pic id).

Artwork comes from the same public, unauthenticated sources the original
used — no accounts, tokens or game servers involved:

  * full banner art : raw.githubusercontent.com/pankaj07-ux/ff-assets
  * avatar/item icon: Garena official CDN, then two public mirrors
"""
import io
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import requests
from PIL import Image

# ═══════════════════════════════════════════════════════════════
#  CONFIG
# ═══════════════════════════════════════════════════════════════

BANNER_APIS = [
    "https://raw.githubusercontent.com/pankaj07-ux/ff-assets/main/banners/{}.png",
]

ICON_APIS = [
    # 2026-11-29: the three original sources are all dead (official CDN
    # unreachable, netlify mirror 404s, wasmer now paywalled 402) — the
    # ff-assets repo's avatars/ library serves head-pic IDs directly and
    # is verified working (e.g. 902049012). Keep the old ones as backup.
    "https://raw.githubusercontent.com/pankaj07-ux/ff-assets/main/avatars/{}.png",
    # Duenss/clothers carries a square item icon for (nearly) every item ID,
    # including banners the ff-assets wide-art library lacks.
    "https://raw.githubusercontent.com/Duenss/clothers/main/AVATARES/imagenes/{}.png",
    "https://www.dl.cdn.freefireofficial.com/icons/{}.png",
    "https://ff-item.netlify.app/icons/{}.png",
    "https://iconapi.wasmer.app/{}",
]

CONNECT_TIMEOUT = 5
READ_TIMEOUT = 25

DEFAULT_BANNER_ID = "900000014"
DEFAULT_AVATAR_ID = "900000013"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRAME_PATH = os.path.join(BASE_DIR, "banner_frame.png")

# ═══════════════════════════════════════════════════════════════
#  BOX COORDINATES — 1536×647 banner_frame.png
#  Avatar window: left panel; Banner window: right panel.
#  Coordinates are aligned to the transparent openings in the frame.
# ═══════════════════════════════════════════════════════════════

AVATAR_BOX = (61, 99, 495, 566)
BANNER_BOX = (542, 99, 1470, 566)

UA = {"User-Agent": "BannerCard/1.0"}

logger = logging.getLogger("banner_card")


# ═══════════════════════════════════════════════════════════════
#  MULTI-CDN ARTWORK FETCHING
# ═══════════════════════════════════════════════════════════════

def _is_image_bytes(raw, content_type):
    return ("image" in content_type or raw.startswith(
        (b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"RIFF", b"WEBP")))


@lru_cache(maxsize=2048)
def _cached_icon_bytes(item_id):
    for api in ICON_APIS:
        url = api.format(item_id)
        try:
            r = requests.get(url, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), headers=UA)
            if not r.ok:
                continue
            raw = r.content
            if not _is_image_bytes(raw, r.headers.get("Content-Type", "").lower()) \
                    or len(raw) < 200:
                continue
            with Image.open(io.BytesIO(raw)) as im:
                im.verify()
            logger.info(f"Icon {item_id} from {url.split('/')[2]}")
            return raw
        except (requests.RequestException, OSError, ValueError):
            continue
    logger.warning(f"All CDNs failed for icon {item_id}")
    return None


def fetch_icon_bytes(item_id):
    result = _cached_icon_bytes(str(item_id))
    if result is None:
        _cached_icon_bytes.cache_clear()
    return result


def get_icon(item_id, fallback_id):
    for iid in dict.fromkeys((str(item_id), str(fallback_id))):
        raw = fetch_icon_bytes(iid)
        if raw:
            try:
                with Image.open(io.BytesIO(raw)) as im:
                    return im.convert("RGBA"), iid
            except (OSError, ValueError):
                continue
    return None, str(item_id)


@lru_cache(maxsize=2048)
def _cached_banner_bytes(item_id):
    """Fetch the actual wide banner artwork by its banner ID."""
    for api in BANNER_APIS:
        url = api.format(item_id)
        try:
            r = requests.get(url, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), headers=UA)
            if not r.ok:
                continue
            raw = r.content
            if not _is_image_bytes(raw, r.headers.get("Content-Type", "").lower()) \
                    or len(raw) < 200:
                continue
            with Image.open(io.BytesIO(raw)) as im:
                im.verify()
            logger.info(f"Full banner {item_id} from {url.split('/')[2]}")
            return raw
        except (requests.RequestException, OSError, ValueError):
            continue
    return None


def get_banner(item_id, fallback_id):
    """Return (image, used_id, mode). Prefer the player's own wide banner
    artwork ('fit'); if the wide-art library lacks it, cover-crop the
    player's own banner item icon ('cover') — still their real banner
    design — and only then fall back to the default banner's artwork."""
    item_id, fallback_id = str(item_id), str(fallback_id)
    raw = _cached_banner_bytes(item_id)
    if raw:
        try:
            with Image.open(io.BytesIO(raw)) as im:
                return im.convert("RGBA"), item_id, "fit"
        except (OSError, ValueError):
            pass
    icon, used = get_icon(item_id, item_id)
    if icon is not None:
        logger.warning(f"Wide art for banner {item_id} unavailable; "
                       "cover-cropping its item icon")
        # Item icons present the banner inside an item card; crop to the
        # card's art region first so the window shows the banner design
        # itself rather than the whole card.
        iw, ih = icon.size
        icon = icon.crop((int(iw * 0.10), int(ih * 0.20),
                          int(iw * 0.95), int(ih * 0.74)))
        return icon, used, "cover"
    raw = _cached_banner_bytes(fallback_id)
    if raw:
        try:
            with Image.open(io.BytesIO(raw)) as im:
                return im.convert("RGBA"), fallback_id, "fit"
        except (OSError, ValueError):
            pass
    icon, used = get_icon(fallback_id, fallback_id)
    if icon is not None:
        return icon, used, "cover"
    return None, item_id, "fit"


# ═══════════════════════════════════════════════════════════════
#  FRAME
# ═══════════════════════════════════════════════════════════════

@lru_cache(maxsize=1)
def load_frame():
    with Image.open(FRAME_PATH) as im:
        return im.convert("RGBA")


# ═══════════════════════════════════════════════════════════════
#  FITTING — cover-crop for the avatar, full-art resize for the banner
# ═══════════════════════════════════════════════════════════════

def cover(img, target_w, target_h):
    """Resize + center-crop so the image fills the box exactly."""
    img_ratio = img.width / img.height
    target_ratio = target_w / target_h

    if img_ratio > target_ratio:
        new_h = target_h
        new_w = int(target_h * img_ratio)
    else:
        new_w = target_w
        new_h = int(target_w / img_ratio)

    img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    left = (new_w - target_w) // 2
    top = (new_h - target_h) // 2
    return img.crop((left, top, left + target_w, top + target_h))


def fit_banner(img, target_w, target_h):
    """Show the complete banner artwork resized to the window dimensions
    (no cropping — banner art is already the right aspect family)."""
    img = img.convert("RGBA")
    return img.resize((target_w, target_h), Image.Resampling.LANCZOS)


# ═══════════════════════════════════════════════════════════════
#  BANNER COMPOSITION
# ═══════════════════════════════════════════════════════════════

def make_banner(info):
    """Render the banner card PNG for a profile dict as returned by
    ff_bd_api.get_banner_info() (banner_id / avatar_id may be None —
    the scene defaults are used then). Returns PNG bytes."""
    banner_id = str(info.get("banner_id") or DEFAULT_BANNER_ID)
    avatar_id = str(info.get("avatar_id") or DEFAULT_AVATAR_ID)

    # ─── Fetch artwork in parallel ───
    with ThreadPoolExecutor(max_workers=2) as pool:
        fb = pool.submit(get_banner, banner_id, DEFAULT_BANNER_ID)
        fa = pool.submit(get_icon, avatar_id, DEFAULT_AVATAR_ID)
        banner_img, banner_used, banner_mode = fb.result()
        avatar_img, avatar_used = fa.result()

    frame = load_frame()
    W, H = frame.size
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))

    # ─── Avatar — fills its window (cover-crop) ───
    if avatar_img is not None:
        x0, y0, x1, y1 = AVATAR_BOX
        canvas.alpha_composite(cover(avatar_img, x1 - x0, y1 - y0), (x0, y0))

    # ─── Banner — full artwork in its window (cover-crop if only the
    #     banner's square item icon was available) ───
    if banner_img is not None:
        x0, y0, x1, y1 = BANNER_BOX
        if banner_mode == "cover":
            placed = cover(banner_img, x1 - x0, y1 - y0)
        else:
            placed = fit_banner(banner_img, x1 - x0, y1 - y0)
        canvas.alpha_composite(placed, (x0, y0))

    # ─── Frame overlay ───
    canvas.alpha_composite(frame)

    logger.info(f"Banner card: banner={banner_used} avatar={avatar_used} size={W}x{H}")
    print(f"[banner-card] requested banner={banner_id} avatar={avatar_id} "
          f"-> used banner={banner_used} ({banner_mode}) avatar={avatar_used}",
          flush=True)

    out = io.BytesIO()
    canvas.save(out, format="PNG", optimize=True, compress_level=6)
    return out.getvalue()
