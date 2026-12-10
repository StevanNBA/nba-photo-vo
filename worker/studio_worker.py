#!/usr/bin/env python3
"""
NBA Photo VO : traitement automatique des photos
================================================
Pour chaque photo envoyée par un préparateur :
  1. masque la plaque d'immatriculation (détection automatique, ou zone tracée par un vendeur) ;
  2. pour les vues extérieures : détoure la voiture et la pose sur un fond studio (ombre + reflet) ;
  3. dépose les versions finales dans Supabase et met la fiche à jour ;
  4. prévient les vendeurs par e-mail quand un véhicule est complet et traité (si SMTP configuré).

Lancement :
  python studio_worker.py                 traite ce qui attend puis s'arrête (GitHub Actions, tâche planifiée)
  python studio_worker.py --loop          tourne en continu (PC de la concession allumé en journée)
  python studio_worker.py --test a.jpg    essai local sans Supabase (écrit a_final.jpg et a_studio.jpg)

Réglages : variables d'environnement (voir .env.example).
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import logging
import os
import smtplib
import sys
import time
from email.message import EmailMessage
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

# --------------------------------------------------------------------------- réglages
def _load_dotenv():
    """Lit un fichier .env posé à côté du script (utile sur un PC de la concession)."""
    f = Path(__file__).with_name(".env")
    if not f.exists():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split(" #", 1)[0].split("\t#", 1)[0].strip().strip('"').strip("'")
        os.environ.setdefault(k.strip(), v)

_load_dotenv()


def env(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    return v if v not in (None, "") else default

SUPABASE_URL = env("SUPABASE_URL")
SUPABASE_KEY = env("SUPABASE_SERVICE_KEY")          # clé service_role : à garder secrète
BUCKET = env("BUCKET", "photos-vo")

ENGINE = env("DETOURAGE", "rembg").lower()           # rembg (gratuit) | photoroom (payant, ~0,02 $/photo)
REMBG_MODEL = env("REMBG_MODEL", "isnet-general-use")
PHOTOROOM_API_KEY = env("PHOTOROOM_API_KEY")

PLATE_STYLE = env("PLATE_STYLE", "cache").lower()    # cache | flou
PLATE_TEXT = env("PLATE_TEXT", "DISTINXION")         # utilisé seulement s'il n'y a aucune image de cache
PLATE_IMAGE = env("PLATE_IMAGE", str(Path(__file__).with_name("cache_distinxion.png")))   # cache-plaque posé sur les photos
PLATE_MIN_CONF = float(env("PLATE_MIN_CONF", "0.45"))

OUT_W, OUT_H = int(env("OUT_W", "1920")), int(env("OUT_H", "1440"))
JPEG_Q = int(env("JPEG_Q", "90"))
THUMB_W = 480
STUDIO_BG = env("STUDIO_BG")                         # photo de fond (showroom NBA) facultative
HORIZON = float(env("STUDIO_HORIZON", "0.60"))       # hauteur de la jonction mur/sol (0-1)
CAR_BOTTOM = float(env("STUDIO_CAR_BOTTOM", "0.86")) # où posent les roues (0-1)
CAR_WIDTH = float(env("STUDIO_CAR_WIDTH", "0.84"))   # largeur max occupée par la voiture
CAR_MAX_H = float(env("STUDIO_CAR_MAX_H", "0.64"))   # hauteur max occupée
REFLECTION = env("STUDIO_REFLET", "1") == "1"

BATCH = int(env("BATCH", "60"))
LOOP_DELAY = int(env("LOOP_DELAY", "30"))
STALE_MIN = 20                                       # une photo « en cours » depuis 20 min est relancée

SMTP_HOST, SMTP_PORT = env("SMTP_HOST"), int(env("SMTP_PORT", "587"))
SMTP_USER, SMTP_PASS = env("SMTP_USER"), env("SMTP_PASS")
MAIL_FROM, MAIL_TO = env("MAIL_FROM", SMTP_USER), [m.strip() for m in env("MAIL_TO").split(",") if m.strip()]
APP_URL = env("APP_URL")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("photo-vo")

# --------------------------------------------------------------------------- plaques
_detector = None

def plate_detector():
    global _detector
    if _detector is None:
        from open_image_models import create_detector
        _detector = create_detector("yolo-v9-t-640-license-plate-end2end")
    return _detector


def detect_plates(img: Image.Image, strict: bool = False) -> list[tuple[int, int, int, int, float]]:
    """Plaques détectées. strict=True pour les séries importées (photos intérieures mêlées) :
    confiance plus haute, plaque dans la moitié basse de l'image et pas trop large (évite boutons et écrans)."""
    bgr = cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)
    w, h = img.size
    boxes = []
    for r in plate_detector().predict(bgr):
        b = r.bounding_box
        bw, bh = b.x2 - b.x1, b.y2 - b.y1
        if r.confidence < (max(PLATE_MIN_CONF, 0.6) if strict else PLATE_MIN_CONF) or bw < w * 0.012 or bh < 5:
            continue
        if strict and (bw > w * 0.30 or (b.y1 + b.y2) / 2 < h * 0.40):
            continue
        if not (1.1 <= bw / max(bh, 1) <= 8.5):
            continue
        boxes.append((int(b.x1), int(b.y1), int(b.x2), int(b.y2), float(r.confidence)))
    return boxes


def _font(size: int):
    for f in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "arialbd.ttf", "C:/Windows/Fonts/arialbd.ttf", "/Library/Fonts/Arial Bold.ttf"):
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _order(pts: np.ndarray) -> np.ndarray:
    """Coins dans l'ordre haut-gauche, haut-droit, bas-droit, bas-gauche."""
    pts = pts.astype(np.float32)
    s, d = pts.sum(1), np.diff(pts, axis=1).ravel()
    return np.array([pts[np.argmin(s)], pts[np.argmin(d)], pts[np.argmax(s)], pts[np.argmax(d)]], np.float32)


def _iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0])); iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    return inter / max(1e-6, (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)


def plate_quad(img: Image.Image, box) -> np.ndarray:
    """Cherche les 4 coins réels de la plaque (vue en biais sur les 3/4) autour de la zone détectée."""
    W, H = img.size
    x1, y1, x2, y2 = [float(v) for v in box[:4]]
    bw, bh = max(1.0, x2 - x1), max(1.0, y2 - y1)
    X1, Y1 = max(0, int(x1 - bw * 0.12)), max(0, int(y1 - bh * 0.3))
    X2, Y2 = min(W, int(x2 + bw * 0.12)), min(H, int(y2 + bh * 0.3))
    rect = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], np.float32)
    gray = cv2.cvtColor(np.asarray(img.crop((X1, Y1, X2, Y2))), cv2.COLOR_RGB2GRAY)
    if gray.size == 0:
        return rect
    gray = cv2.bilateralFilter(gray, 7, 40, 7)
    masks = [cv2.dilate(cv2.Canny(gray, 40, 120), np.ones((3, 3), np.uint8))]
    _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)   # fond de plaque clair ou foncé
    masks += [otsu, 255 - otsu]
    ref = (x1 - X1, y1 - Y1, x2 - X1, y2 - Y1)
    best = None
    for m in masks:
        cnts, _ = cv2.findContours(m, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for c in cnts:
            hull = cv2.convexHull(c)
            area = cv2.contourArea(hull)
            if not (0.55 * bw * bh <= area <= 1.5 * bw * bh):
                continue
            approx = cv2.approxPolyDP(hull, 0.04 * cv2.arcLength(hull, True), True)
            if len(approx) == 4 and cv2.isContourConvex(approx):
                q = _order(approx.reshape(4, 2))
            else:
                q = _order(cv2.boxPoints(cv2.minAreaRect(hull)))
            w_ = (np.linalg.norm(q[1] - q[0]) + np.linalg.norm(q[2] - q[3])) / 2
            h_ = (np.linalg.norm(q[3] - q[0]) + np.linalg.norm(q[2] - q[1])) / 2
            if h_ < 3 or not (1.6 <= w_ / h_ <= 7.5):
                continue
            iou = _iou((q[:, 0].min(), q[:, 1].min(), q[:, 0].max(), q[:, 1].max()), ref)
            if iou >= 0.6 and (best is None or iou > best[0]):
                best = (iou, q)
    if best is None:
        return rect
    q = best[1] + np.array([X1, Y1], np.float32)
    c = q.mean(0)
    return (c + (q - c) * 1.05).astype(np.float32)                      # léger débord pour couvrir le cadre d'origine


_cache_img = None

def plate_cache() -> Image.Image:
    """Image du cache-plaque (PNG fourni ou cache blanc avec texte), en haute définition."""
    global _cache_img
    if _cache_img is None:
        if PLATE_IMAGE and Path(PLATE_IMAGE).exists():
            _cache_img = Image.open(PLATE_IMAGE).convert("RGBA")
        else:
            w, h = 1040, 220                                             # proportions d'une plaque française
            im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)
            d.rounded_rectangle([2, 2, w - 3, h - 3], radius=22, fill=(250, 250, 252, 255), outline=(30, 41, 59, 255), width=8)
            size = 120
            f = _font(size)
            while size > 20 and d.textlength(PLATE_TEXT, font=f) > w * 0.86:
                size -= 4
                f = _font(size)
            d.text((w / 2, h / 2), PLATE_TEXT, font=f, fill=(15, 39, 71, 255), anchor="mm")
            _cache_img = im
    return _cache_img


def mask_plates(img: Image.Image, boxes) -> Image.Image:
    """Remplace chaque plaque par le cache NBA, déformé en perspective et éclairé comme la photo."""
    out = np.asarray(img).astype(np.float32).copy()
    W, H = img.size
    for box in boxes:
        q = plate_quad(img, box)
        xs, ys = q[:, 0], q[:, 1]
        X1, Y1 = int(max(0, np.floor(xs.min()) - 2)), int(max(0, np.floor(ys.min()) - 2))
        X2, Y2 = int(min(W, np.ceil(xs.max()) + 2)), int(min(H, np.ceil(ys.max()) + 2))
        if X2 - X1 < 4 or Y2 - Y1 < 3:
            continue
        local = q - np.array([X1, Y1], np.float32)
        region = out[Y1:Y2, X1:X2]
        poly = np.zeros(region.shape[:2], np.uint8)
        cv2.fillConvexPoly(poly, local.astype(np.int32), 255)
        if PLATE_STYLE == "flou":
            small = cv2.resize(region, (max(1, (X2 - X1) // 12), max(1, (Y2 - Y1) // 12)), interpolation=cv2.INTER_AREA)
            pix = cv2.GaussianBlur(cv2.resize(small, (X2 - X1, Y2 - Y1), interpolation=cv2.INTER_NEAREST), (0, 0), 2)
            m = (poly > 0)[..., None]
            out[Y1:Y2, X1:X2] = np.where(m, pix, region)
            continue
        # luminosité de la plaque d'origine : le cache prend le même éclairage
        lum = cv2.cvtColor(region.astype(np.uint8), cv2.COLOR_RGB2GRAY)[poly > 0]
        light = float(np.clip(np.percentile(lum, 90) / 235.0, 0.55, 1.03)) if lum.size else 1.0
        cache = np.asarray(plate_cache()).astype(np.float32)
        ch, cw = cache.shape[:2]
        M = cv2.getPerspectiveTransform(np.array([[0, 0], [cw - 1, 0], [cw - 1, ch - 1], [0, ch - 1]], np.float32), local)
        warped = cv2.warpPerspective(cache, M, (X2 - X1, Y2 - Y1), flags=cv2.INTER_AREA if cw > (X2 - X1) else cv2.INTER_LINEAR,
                                     borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0, 0))
        a = warped[..., 3:4] / 255.0
        rgb = warped[..., :3] * light
        out[Y1:Y2, X1:X2] = rgb * a + region * (1 - a)
    return Image.fromarray(out.clip(0, 255).astype(np.uint8), "RGB")

# --------------------------------------------------------------------------- détourage
_rembg_session = None

def cutout(img: Image.Image) -> Image.Image:
    """Renvoie la voiture seule (RGBA)."""
    if ENGINE == "photoroom":
        if not PHOTOROOM_API_KEY:
            raise RuntimeError("PHOTOROOM_API_KEY manquante")
        import requests
        buf = io.BytesIO(); img.save(buf, "JPEG", quality=95)
        r = requests.post("https://sdk.photoroom.com/v1/segment", headers={"x-api-key": PHOTOROOM_API_KEY},
                          files={"image_file": ("photo.jpg", buf.getvalue(), "image/jpeg")}, data={"format": "png"}, timeout=90)
        if r.status_code != 200:
            raise RuntimeError(f"Photoroom {r.status_code} : {r.text[:200]}")
        rgba = Image.open(io.BytesIO(r.content)).convert("RGBA")
        if rgba.size != img.size:
            rgba = rgba.resize(img.size, Image.LANCZOS)
    else:
        global _rembg_session
        from rembg import new_session, remove
        if _rembg_session is None:
            _rembg_session = new_session(REMBG_MODEL)
        rgba = remove(img, session=_rembg_session, post_process_mask=True).convert("RGBA")
    return clean_alpha(rgba)


def clean_alpha(rgba: Image.Image) -> Image.Image:
    """Garde la voiture (plus grande zone) et supprime les petits morceaux de décor."""
    a = np.array(rgba.getchannel("A"))
    binary = (a > 110).astype(np.uint8)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(binary, 8)
    if n > 2:
        areas = stats[1:, cv2.CC_STAT_AREA]
        keep_ids = 1 + np.where(areas >= areas.max() * 0.04)[0]
        keep = np.isin(labels, keep_ids).astype(np.uint8)
        near = cv2.dilate(keep, np.ones((7, 7), np.uint8)) > 0             # bords adoucis autour de la voiture
        a = np.where(near, a, 0)
        a[(binary > 0) & (keep == 0)] = 0
    a[a < 12] = 0
    out = rgba.copy()
    out.putalpha(Image.fromarray(a.astype(np.uint8)))
    return out

# --------------------------------------------------------------------------- fond studio
def studio_background(W: int, H: int) -> Image.Image:
    if STUDIO_BG and Path(STUDIO_BG).exists():
        return ImageOps.fit(Image.open(STUDIO_BG).convert("RGB"), (W, H), Image.LANCZOS)
    y = np.arange(H, dtype=np.float32)[:, None]
    hz = H * HORIZON
    wall_top, wall_bot = np.array([205, 210, 217], np.float32), np.array([242, 243, 246], np.float32)
    floor_top, floor_bot = np.array([228, 230, 234], np.float32), np.array([188, 193, 200], np.float32)
    t_w = np.clip(y / hz, 0, 1)[..., None]
    t_f = np.clip((y - hz) / (H - hz), 0, 1)[..., None]
    wall = wall_top + (wall_bot - wall_top) * t_w ** 0.8
    floor = floor_top + (floor_bot - floor_top) * t_f ** 0.9
    blend = np.clip((y - (hz - H * 0.02)) / (H * 0.04), 0, 1)
    blend = (blend * blend * (3 - 2 * blend))[..., None]                  # transition douce mur / sol
    col = wall * (1 - blend) + floor * blend
    img = np.repeat(col, W, axis=1)
    xx = (np.arange(W, dtype=np.float32)[None, :] - W / 2) / (W / 2)
    yy = (y - hz) / H
    light = np.exp(-(xx ** 2) * 1.6 - (yy ** 2) * 9)[..., None] * 14       # halo lumineux au centre
    vign = (1 - 0.10 * (xx ** 2))[..., None]
    img = np.clip((img + light) * vign, 0, 255).astype(np.uint8)
    return Image.fromarray(img, "RGB")


def ground_line(alpha: np.ndarray):
    """Ligne du sol sous la voiture (suit la perspective : passe par les deux roues les plus basses)."""
    nh, nw = alpha.shape
    op = alpha > 0.5
    valid = op.any(axis=0)
    bottom = np.where(valid, nh - 1 - np.argmax(op[::-1], axis=0), 0).astype(np.float32)
    xs = np.where(valid)[0]
    if len(xs) < 2:
        return bottom, valid, np.full(nw, nh - 1, np.float32)
    step = max(1, len(xs) // 500)
    pts = [(int(x), float(bottom[x])) for x in xs[::step]]
    if pts[-1][0] != int(xs[-1]):
        pts.append((int(xs[-1]), float(bottom[xs[-1]])))
    hull = []                                                              # enveloppe convexe côté sol
    for p in pts:
        while len(hull) >= 2:
            (x1, y1), (x2, y2) = hull[-2], hull[-1]
            if (x2 - x1) * (p[1] - y1) - (y2 - y1) * (p[0] - x1) >= 0:
                hull.pop()
            else:
                break
        hull.append(p)
    hx = np.array([q[0] for q in hull], np.float32)
    hy = np.array([q[1] for q in hull], np.float32)
    g = np.interp(np.arange(nw, dtype=np.float32), hx, hy)
    g = np.where(valid, np.maximum(g, bottom), g).astype(np.float32)
    return bottom, valid, g


def make_studio(img: Image.Image) -> Image.Image:
    W, H = OUT_W, OUT_H
    car = cutout(img)
    bbox = car.getchannel("A").point(lambda v: 255 if v > 40 else 0).getbbox()
    if not bbox:
        raise RuntimeError("voiture non trouvée sur la photo")
    car = car.crop(bbox)
    cw, ch = car.size
    scale = min(CAR_WIDTH * W / cw, CAR_MAX_H * H / ch, 2.0)
    nw, nh = max(1, int(cw * scale)), max(1, int(ch * scale))
    car = car.resize((nw, nh), Image.LANCZOS)
    x, y = (W - nw) // 2, int(H * CAR_BOTTOM) - nh

    alpha = np.array(car.getchannel("A"), np.float32) / 255
    bottom, valid, g = ground_line(alpha)
    xs = np.where(valid)[0]
    pad = int(nh * 0.35)
    Hc = nh + pad
    Y = np.arange(Hc, dtype=np.float32)[:, None]

    # ombre : contact sous les roues + zone sombre sous la caisse (s'estompe en montant) + halo diffus
    dist = g[None, :] - Y                                                  # >0 au-dessus du sol
    inside = (Y >= (np.minimum(bottom, g) - nh * 0.01)[None, :]) & valid[None, :]
    under = np.where(inside & (dist >= -nh * 0.006), np.exp(-np.clip(dist, 0, None) / (nh * 0.035)), 0).astype(np.float32)
    edge = np.clip(np.minimum(np.arange(nw) - xs[0], xs[-1] - np.arange(nw)) / (nw * 0.06), 0, 1).astype(np.float32)
    halo = (np.exp(-(dist / (nh * 0.03)) ** 2) * (0.35 + 0.65 * edge)[None, :] * ((np.arange(nw) >= xs[0]) & (np.arange(nw) <= xs[-1]))[None, :]).astype(np.float32)
    layer = np.zeros((H, W), np.float32)
    def put(arr, weight, sigma):
        tmp = np.zeros((H, W), np.float32)
        h_ = min(Hc, H - y)
        tmp[y:y + h_, x:x + nw] = arr[:h_]
        tmp = cv2.GaussianBlur(tmp, (0, 0), max(1.0, sigma))
        np.maximum(layer, tmp * weight, out=layer)
    put(under, 0.70, nh * 0.012)
    put(halo, 0.40, nh * 0.045)

    bg = np.array(studio_background(W, H), np.float32)
    bg *= (1 - layer[..., None])
    bg = Image.fromarray(bg.clip(0, 255).astype(np.uint8), "RGB").convert("RGBA")

    # reflet discret, symétrique par rapport à la ligne de sol
    if REFLECTION:
        src = np.array(car)
        map_x = np.tile(np.arange(nw, dtype=np.float32), (Hc, 1))
        map_y = (2 * g[None, :] - Y).astype(np.float32)
        refl = cv2.remap(src, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0, 0))
        d = Y - g[None, :]
        fade = np.clip(1 - d / (nh * 0.28), 0, 1) ** 1.6 * 0.15
        fade[d < 1] = 0
        refl[..., 3] = (refl[..., 3].astype(np.float32) * fade).astype(np.uint8)
        h_ = min(Hc, H - y)
        bg.alpha_composite(Image.fromarray(refl[:h_], "RGBA"), (x, y))
    bg.alpha_composite(car, (x, y))
    return bg.convert("RGB")

# --------------------------------------------------------------------------- traitement d'une photo
def jpeg(img: Image.Image, q: int = JPEG_Q) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=q, optimize=True, progressive=True)
    return buf.getvalue()


def thumb(img: Image.Image) -> bytes:
    t = img.copy()
    t.thumbnail((THUMB_W, THUMB_W), Image.LANCZOS)
    return jpeg(t, 78)


def process_image(data: bytes, need_plate: bool, need_studio: bool, manual_zone: dict | None = None, strict: bool = False):
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    W, H = img.size
    boxes, plaque = [], "non_concernee"
    if manual_zone:
        z = manual_zone
        zb = (int(z["x"] * W), int(z["y"] * H), int((z["x"] + z["w"]) * W), int((z["y"] + z["h"]) * H))
        # on cherche la plaque à l'intérieur de la zone tracée (plus précis qu'un rectangle tracé au doigt)
        mx, my = int((zb[2] - zb[0]) * 0.15), int((zb[3] - zb[1]) * 0.15)
        cx1, cy1 = max(0, zb[0] - mx), max(0, zb[1] - my)
        crop = img.crop((cx1, cy1, min(W, zb[2] + mx), min(H, zb[3] + my)))
        found = sorted(detect_plates(crop), key=lambda b: -(b[2] - b[0]) * (b[3] - b[1])) if crop.width > 8 and crop.height > 8 else []
        boxes = [(found[0][0] + cx1, found[0][1] + cy1, found[0][2] + cx1, found[0][3] + cy1, 1.0)] if found else [(*zb, 1.0)]
        plaque = "manuelle"
    elif need_plate:
        boxes = detect_plates(img, strict)
        plaque = "masquee" if boxes else ("non_concernee" if strict else "non_detectee")
    final = mask_plates(img, boxes) if boxes else img
    studio = make_studio(final) if need_studio else None
    return final, studio, plaque, boxes

# --------------------------------------------------------------------------- Supabase
def sb_client():
    if not SUPABASE_URL or not SUPABASE_KEY:
        sys.exit("SUPABASE_URL et SUPABASE_SERVICE_KEY doivent être renseignés.")
    from supabase import create_client
    return create_client(SUPABASE_URL, SUPABASE_KEY)


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def upload(sb, path: str, data: bytes):
    sb.storage.from_(BUCKET).upload(path, data, {"content-type": "image/jpeg", "upsert": "true", "cache-control": "31536000"})


def reset_stale(sb):
    limit = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=STALE_MIN)).isoformat()
    r = sb.table("photo_images").update({"traitement": "en_attente"}).eq("traitement", "en_cours").lt("traitement_debut", limit).execute()
    if r.data:
        log.info("%d photo(s) bloquée(s) relancée(s)", len(r.data))


def process_row(sb, row: dict) -> bool:
    claim = (sb.table("photo_images").update({"traitement": "en_cours", "traitement_debut": now_iso()})
             .eq("id", row["id"]).eq("traitement", "en_attente").execute())
    if not claim.data:
        return False                                                       # déjà pris par un autre worker
    src = row["path_source"]
    t0 = time.time()
    try:
        data = sb.storage.from_(BUCKET).download(src)
        final, studio, plaque, boxes = process_image(data, row["need_plate"], row["need_studio"], row.get("plaque_manuelle"),
                                                     strict=row.get("categorie") == "serie")
        p_final = src.replace("/source/", "/final/")
        p_tfinal = src.replace("/source/", "/thumb_final/")
        upload(sb, p_final, jpeg(final))
        upload(sb, p_tfinal, thumb(final))
        patch = {"path_final": p_final, "path_thumb_final": p_tfinal, "plaque": plaque if (row["need_plate"] or row.get("plaque_manuelle")) else "non_concernee",
                 "traitement": "termine", "traite_le": now_iso(), "erreur": None}
        if studio is not None:
            p_studio = src.replace("/source/", "/studio/")
            p_tstudio = src.replace("/source/", "/thumb_studio/")
            upload(sb, p_studio, jpeg(studio))
            upload(sb, p_tstudio, thumb(studio))
            patch.update({"path_studio": p_studio, "path_thumb_studio": p_tstudio})
        sb.table("photo_images").update(patch).eq("id", row["id"]).execute()
        log.info("✓ %s  plaque=%s%s  (%.1fs)", src, plaque, " +studio" if studio is not None else "", time.time() - t0)
        return True
    except Exception as e:                                                 # noqa: BLE001
        essais = (row.get("essais") or 0) + 1
        log.exception("✗ %s : %s", src, e)
        sb.table("photo_images").update({"traitement": "erreur" if essais >= 3 else "en_attente", "essais": essais,
                                         "erreur": str(e)[:500]}).eq("id", row["id"]).execute()
        return False


def notify_ready(sb):
    if not (SMTP_HOST and MAIL_TO):
        return
    vs = (sb.table("photo_vehicules").select("id,immat,marque_modele,couleur,prepare_par_nom,commentaire,photo_images(traitement,plaque,categorie)")
          .eq("statut", "a_valider").is_("notifie_le", "null").execute().data)
    for v in vs:
        imgs = v.get("photo_images") or []
        if not imgs or any(i["traitement"] in ("en_attente", "en_cours") for i in imgs):
            continue
        n_plq = sum(1 for i in imgs if i["plaque"] == "non_detectee")
        n_err = sum(1 for i in imgs if i["traitement"] == "erreur")
        n_def = sum(1 for i in imgs if i["categorie"] == "defaut")
        lien = f"{APP_URL.rstrip('/')}/#v={v['id']}" if APP_URL else ""
        msg = EmailMessage()
        msg["Subject"] = f"📸 Photos prêtes : {v['immat']} {v.get('marque_modele') or ''}".strip()
        msg["From"], msg["To"] = MAIL_FROM, ", ".join(MAIL_TO)
        lignes = [f"Les photos de {v['immat']} ({v.get('marque_modele') or 'modèle non renseigné'}) sont prêtes à valider.",
                  f"Préparateur : {v.get('prepare_par_nom') or '?'}",
                  f"{len(imgs)} photos dont {n_def} défaut(s)."]
        if n_plq:
            lignes.append(f"⚠ {n_plq} plaque(s) non détectée(s) : à masquer à la main avant publication.")
        if n_err:
            lignes.append(f"⚠ {n_err} photo(s) en erreur de traitement.")
        if v.get("commentaire"):
            lignes.append(f"Commentaire : {v['commentaire']}")
        if lien:
            lignes += ["", f"Voir et télécharger pour Spider-VO : {lien}"]
        msg.set_content("\n".join(lignes))
        try:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
                s.starttls()
                if SMTP_USER:
                    s.login(SMTP_USER, SMTP_PASS)
                s.send_message(msg)
            sb.table("photo_vehicules").update({"notifie_le": now_iso()}).eq("id", v["id"]).execute()
            log.info("✉ notification envoyée pour %s", v["immat"])
        except Exception as e:                                             # noqa: BLE001
            log.warning("E-mail non envoyé pour %s : %s", v["immat"], e)


def run_once(sb) -> int:
    reset_stale(sb)
    rows = (sb.table("photo_images").select("id,path_source,need_plate,need_studio,plaque_manuelle,essais,categorie")
            .eq("traitement", "en_attente").order("created_at").limit(BATCH).execute().data)
    done = sum(1 for r in rows if process_row(sb, r))
    notify_ready(sb)
    return done

# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Traitement automatique des photos VO")
    ap.add_argument("--loop", action="store_true", help="tourner en continu")
    ap.add_argument("--test", nargs="+", metavar="PHOTO", help="essai local sur des fichiers, sans Supabase")
    ap.add_argument("--no-studio", action="store_true", help="avec --test : ne pas faire le fond studio")
    a = ap.parse_args()

    if a.test:
        for f in a.test:
            p = Path(f)
            t0 = time.time()
            final, studio, plaque, boxes = process_image(p.read_bytes(), True, not a.no_studio)
            final.save(p.with_name(p.stem + "_final.jpg"), quality=JPEG_Q)
            if studio is not None:
                studio.save(p.with_name(p.stem + "_studio.jpg"), quality=JPEG_Q)
            log.info("%s : plaque=%s %s (%.1fs)", p.name, plaque, [b[:4] for b in boxes], time.time() - t0)
        return

    sb = sb_client()
    if not a.loop:
        n = run_once(sb)
        log.info("Terminé : %d photo(s) traitée(s)", n)
        return
    log.info("Traitement en continu (Ctrl+C pour arrêter)")
    while True:
        try:
            n = run_once(sb)
            if n == 0:
                time.sleep(LOOP_DELAY)
        except KeyboardInterrupt:
            break
        except Exception as e:                                             # noqa: BLE001
            log.warning("Erreur, nouvel essai dans 60 s : %s", e)
            time.sleep(60)


if __name__ == "__main__":
    main()
