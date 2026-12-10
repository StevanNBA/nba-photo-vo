#!/usr/bin/env python3
"""
NBA Photo VO : traitement automatique des photos
================================================
Pour chaque photo envoyée par un préparateur :
  1. masque la plaque d'immatriculation (détection automatique, ou zone tracée par un vendeur) ;
  2. si la clé Gemini est fournie : Nano Banana pose les vues extérieures sur le décor NBA et retouche
     l'extérieur vu à travers les vitres sur les vues intérieures (sans clé : photos laissées au naturel) ;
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
from PIL import Image, ImageDraw, ImageFont, ImageOps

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

# Retouche Nano Banana (fond studio + vitres) : elle s'active toute seule dès que le secret GEMINI_API_KEY existe.
# Sans clé : plaque DISTINXION seulement, les photos partent au naturel. STUDIO=off la coupe même avec une clé.
GEMINI_API_KEY = env("GEMINI_API_KEY")
STUDIO_MODE = "off" if env("STUDIO").lower() == "off" or not GEMINI_API_KEY else "gemini"
GEMINI_IMAGE_MODEL = env("GEMINI_IMAGE_MODEL", "gemini-nano-banana-3")       # modèle d'image (Nano Banana)
GEMINI_CLASSIFY_MODEL = env("GEMINI_CLASSIFY_MODEL", "gemini-flash-lite-latest")  # tri des séries importées
GEMINI_IMAGE_SIZE = env("GEMINI_IMAGE_SIZE", "2K")
STUDIO_PROMPT = env("STUDIO_PROMPT", str(Path(__file__).with_name("prompt_studio.txt")))
PLATE_AFTER_STUDIO = env("PLAQUE_APRES_STUDIO", "oui").lower() not in ("non", "0", "false", "off")   # reposer notre cache sur l'image générée
STUDIO_PROMPT_INT = env("STUDIO_PROMPT_INT", str(Path(__file__).with_name("prompt_interieur.txt")))
# Jamais envoyées à une IA générative : elle pourrait réécrire un chiffre (kilométrage) ou le contenu d'un écran.
NO_GEN_CODES = {"int_compteur", "int_hud", "int_ecran", "int_carplay"}
STUDIO_DECOR = env("STUDIO_DECOR")                   # image du décor ; vide = worker/decor_studio.(jpg|jpeg|png|webp)

PLATE_STYLE = env("PLATE_STYLE", "cache").lower()    # cache | flou
PLATE_TEXT = env("PLATE_TEXT", "DISTINXION")         # utilisé seulement s'il n'y a aucune image de cache
PLATE_IMAGE = env("PLATE_IMAGE", str(Path(__file__).with_name("cache_distinxion.png")))   # cache-plaque posé sur les photos
PLATE_MIN_CONF = float(env("PLATE_MIN_CONF", "0.45"))

OUT_W, OUT_H = int(env("OUT_W", "2048")), int(env("OUT_H", "1536"))
JPEG_Q = int(env("JPEG_Q", "90"))
THUMB_W = 480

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
    masks = [cv2.dilate(cv2.Canny(gray, 40, 120), np.ones((3, 3), np.uint8)),
             cv2.dilate(cv2.Canny(gray, 15, 60), np.ones((3, 3), np.uint8)),                       # plaques peu contrastées
             cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, 31, -5)]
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
        plate_quad.found = False
        return rect
    plate_quad.found = True
    q = best[1] + np.array([X1, Y1], np.float32)
    c = q.mean(0)
    return (c + (q - c) * 1.05).astype(np.float32)                      # léger débord pour couvrir le cadre d'origine


_cache_img = None

def plate_cache() -> Image.Image:
    """Image du cache-plaque (PNG fourni ou cache blanc avec texte), en haute définition."""
    global _cache_img
    if _cache_img is None:
        b64 = Path(PLATE_IMAGE).with_suffix(".b64") if PLATE_IMAGE else None
        if PLATE_IMAGE and Path(PLATE_IMAGE).exists():
            _cache_img = Image.open(PLATE_IMAGE).convert("RGBA")
        elif b64 is not None and b64.exists():                          # version texte du PNG (dépôt GitHub sans binaire)
            import base64
            _cache_img = Image.open(io.BytesIO(base64.b64decode(b64.read_text()))).convert("RGBA")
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
        cache_img = plate_cache()
        if not getattr(plate_quad, "found", True):
            qw = float(np.linalg.norm(q[1] - q[0])); qh = float(np.linalg.norm(q[3] - q[0]))
            cw0, ch0 = cache_img.size
            if qw > 0 and qh > 0 and abs((qw / qh) - (cw0 / ch0)) > 0.15:
                target = qw / qh                                           # proportions de la zone détectée
                W2, H2 = (cw0, int(round(cw0 / target))) if target < cw0 / ch0 else (int(round(ch0 * target)), ch0)
                pad = Image.new("RGBA", (W2, H2), (250, 250, 252, 255))
                pad.paste(cache_img, ((W2 - cw0) // 2, (H2 - ch0) // 2), cache_img)
                cache_img = pad
        cache = np.asarray(cache_img).astype(np.float32)
        ch, cw = cache.shape[:2]
        M = cv2.getPerspectiveTransform(np.array([[0, 0], [cw - 1, 0], [cw - 1, ch - 1], [0, ch - 1]], np.float32), local)
        warped = cv2.warpPerspective(cache, M, (X2 - X1, Y2 - Y1), flags=cv2.INTER_AREA if cw > (X2 - X1) else cv2.INTER_LINEAR,
                                     borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0, 0))
        a = warped[..., 3:4] / 255.0
        rgb = warped[..., :3] * light
        out[Y1:Y2, X1:X2] = rgb * a + region * (1 - a)
    return Image.fromarray(out.clip(0, 255).astype(np.uint8), "RGB")

# --------------------------------------------------------------------------- fond studio par Nano Banana
_gemini = None

def gemini():
    global _gemini
    if _gemini is None:
        if not GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY manquante")
        from google import genai
        _gemini = genai.Client(api_key=GEMINI_API_KEY)
    return _gemini


def _decor_path() -> Path | None:
    if STUDIO_DECOR:
        return Path(STUDIO_DECOR) if Path(STUDIO_DECOR).exists() else None
    for ext in ("jpg", "jpeg", "png", "webp"):
        f = Path(__file__).with_name(f"decor_studio.{ext}")
        if f.exists():
            return f
    return None


def _read_prompt(path: str, default: str) -> str:
    f = Path(path)
    if f.exists():
        txt = "\n".join(l for l in f.read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("#")).strip()
        if txt:
            return txt
    return default


def _studio_prompt() -> str:
    return _read_prompt(STUDIO_PROMPT,
        "Place la voiture de la première image dans le décor de la seconde image, posée au sol, à la même échelle et avec la même perspective. "
        "Conserve la voiture strictement identique : forme, jantes, logos, couleur et plaque. Adapte l'éclairage, l'ombre au sol et les reflets "
        "sur la carrosserie au décor, pour un rendu photo réaliste de showroom. Format paysage 4:3.")


def _interior_prompt() -> str:
    return _read_prompt(STUDIO_PROMPT_INT,
        "Remplace uniquement ce qui est visible à travers les vitres, le pare-brise et la lunette arrière par le fond de référence, "
        "avec une perspective et une netteté cohérentes. Ne modifie rien dans l'habitacle. Même cadrage, format paysage 4:3.")


def _image_from_response(resp) -> Image.Image:
    for cand in (resp.candidates or []):
        content = getattr(cand, "content", None)
        for part in (getattr(content, "parts", None) or []):
            blob = getattr(part, "inline_data", None)
            if blob is not None and blob.data:
                return Image.open(io.BytesIO(blob.data)).convert("RGB")
    reason = ", ".join(str(getattr(c, "finish_reason", "")) for c in (resp.candidates or [])) or "aucune réponse"
    raise RuntimeError(f"Nano Banana n'a pas renvoyé d'image ({reason})")


def make_studio_gemini(img: Image.Image, kind: str = "exterieur") -> Image.Image:
    """Extérieur : photo (plaque déjà remplacée) + décor + plaque de référence + prompt → photo studio, puis on repose le cache DISTINXION.
    Vitres : photo d'habitacle + décor + prompt intérieur → seul l'extérieur vu à travers les vitrages est remplacé."""
    from google.genai import types
    decor = _decor_path()
    ext = kind == "exterieur"
    sujet = "du véhicule" if ext else "de l'habitacle"
    legend = ["Images jointes :", f"- image 1 : la photo {sujet} à retoucher"]
    n = 2
    if decor is not None:
        legend.append(f"- image {n} : le fond de référence"); n += 1
    else:
        legend.append("- pas d'image de fond : reproduis le fond décrit ci-dessus")
    if ext:
        legend.append(f"- image {n} : la plaque de référence « DISTINXION »")
    prompt = _studio_prompt() if ext else _interior_prompt()
    parts = [prompt + "\n\n" + "\n".join(legend), types.Part.from_bytes(data=jpeg(img, 92), mime_type="image/jpeg")]
    if decor is not None:
        mime = "image/png" if decor.suffix.lower() == ".png" else ("image/webp" if decor.suffix.lower() == ".webp" else "image/jpeg")
        parts.append(types.Part.from_bytes(data=decor.read_bytes(), mime_type=mime))
    if ext:
        pbuf = io.BytesIO(); plate_cache().save(pbuf, "PNG")
        parts.append(types.Part.from_bytes(data=pbuf.getvalue(), mime_type="image/png"))
    last = None
    for cfg in (types.ImageConfig(aspect_ratio="4:3", image_size=GEMINI_IMAGE_SIZE), types.ImageConfig(aspect_ratio="4:3")):
        try:
            resp = gemini().models.generate_content(model=GEMINI_IMAGE_MODEL, contents=parts,
                                                    config=types.GenerateContentConfig(response_modalities=["TEXT", "IMAGE"], image_config=cfg))
            out = _image_from_response(resp)
            break
        except Exception as e:                                             # noqa: BLE001 (2e essai sans taille imposée)
            last = e
    else:
        raise RuntimeError(f"Nano Banana : {last}")
    out = ImageOps.fit(out, (OUT_W, OUT_H), Image.LANCZOS)
    if not ext or not PLATE_AFTER_STUDIO:
        return out
    boxes = detect_plates(out, strict=True)                                # sécurité : le texte généré peut être déformé
    return mask_plates(out, boxes) if boxes else out


CLASSIFY_SERIE = ("Réponds par un seul mot. EXTERIEUR : la photo montre la voiture ENTIÈRE vue de l'extérieur (3/4, face, profil ou arrière). "
                  "VITRES : vue de l'habitacle où l'on voit nettement l'environnement extérieur (bâtiments, autres voitures, parking, arbres, "
                  "personnes) à travers les vitres, le pare-brise ou la lunette arrière. AUTRE : tout le reste (détail, jante, phare, moteur, "
                  "clés, gros plan sur le compteur, le kilométrage, un écran ou l'affichage tête haute, habitacle sans vue sur l'extérieur, "
                  "ou seulement le ciel).")
CLASSIFY_VITRES = ("Réponds uniquement par OUI ou NON. Sur cette photo d'intérieur de voiture, voit-on nettement l'environnement extérieur "
                   "(bâtiments, autres voitures, parking, arbres, personnes) à travers les vitres, le pare-brise ou la lunette arrière ? "
                   "Réponds NON si l'on ne voit que le ciel ou presque rien de l'extérieur, ou si c'est un gros plan sur le compteur ou un écran.")

def classify(img: Image.Image, question: str) -> str:
    """Petit modèle Gemini (quelques millièmes de centime) : renvoie le premier mot de la réponse, en majuscules ; '' si échec."""
    try:
        from google.genai import types
        t = img.copy(); t.thumbnail((768, 768))
        resp = gemini().models.generate_content(model=GEMINI_CLASSIFY_MODEL,
                                                contents=[question, types.Part.from_bytes(data=jpeg(t, 80), mime_type="image/jpeg")],
                                                config=types.GenerateContentConfig(temperature=0, max_output_tokens=8))
        words = (resp.text or "").strip().upper().replace("É", "E").split()
        return words[0].strip(".,:;!") if words else ""
    except Exception as e:                                                 # noqa: BLE001
        log.warning("tri impossible (%s) : pas de retouche Nano Banana pour cette photo", e)
        return ""


def is_exterior_overview(img: Image.Image) -> bool:
    return classify(img, CLASSIFY_SERIE).startswith("EXT")


def studio_kind(img: Image.Image, categorie: str | None, code: str | None = None) -> str | None:
    """'exterieur' (fond studio complet), 'vitres' (seul l'extérieur vu à travers les vitres) ou None (photo laissée telle quelle)."""
    if code in NO_GEN_CODES or categorie in ("defaut", "detail"):
        return None
    if categorie == "serie":
        k = classify(img, CLASSIFY_SERIE)
        return "exterieur" if k.startswith("EXT") else "vitres" if k.startswith("VIT") else None
    if categorie in ("interieur", "equipement"):
        return "vitres" if classify(img, CLASSIFY_VITRES).startswith("OUI") else None
    return "exterieur"


def build_studio(final: Image.Image, categorie: str | None, code: str | None = None) -> Image.Image | None:
    if STUDIO_MODE == "off":
        return None
    kind = studio_kind(final, categorie, code)
    return make_studio_gemini(final, kind) if kind else None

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
    studio = build_studio(final, "serie" if strict else None) if need_studio else None
    return final, studio, plaque, boxes


def mask_only(data: bytes, need_plate: bool, manual_zone: dict | None = None, strict: bool = False):
    final, _, plaque, boxes = process_image(data, need_plate, False, manual_zone, strict)
    return final, plaque, boxes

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
        final, plaque, boxes = mask_only(data, row["need_plate"], row.get("plaque_manuelle"), strict=row.get("categorie") == "serie")
        studio, studio_err = None, None
        if row["need_studio"]:
            try:
                studio = build_studio(final, row.get("categorie"), row.get("shot_code"))
            except Exception as e:                                         # noqa: BLE001
                studio_err = f"fond studio non généré : {e}"[:500]
                log.warning("%s : %s", src, studio_err)
        p_final = src.replace("/source/", "/final/")
        p_tfinal = src.replace("/source/", "/thumb_final/")
        upload(sb, p_final, jpeg(final))
        upload(sb, p_tfinal, thumb(final))
        patch = {"path_final": p_final, "path_thumb_final": p_tfinal, "plaque": plaque if (row["need_plate"] or row.get("plaque_manuelle")) else "non_concernee",
                 "traitement": "termine", "traite_le": now_iso(), "erreur": studio_err}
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
    rows = (sb.table("photo_images").select("id,path_source,need_plate,need_studio,plaque_manuelle,essais,categorie,shot_code")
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
