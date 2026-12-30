#!/usr/bin/env python3
"""Fond vert remplacé + beauté (peau plus claire, yeux recolorés), image par image.

Chaîne :
  ffmpeg (lecture)  : même chromakey / même masque que les autres workflows -> images RGBA
  ce script         : dé-mélange du vert (même formule que unmix.cube), peau, yeux, nettoyage des bords
  ffmpeg (écriture) : incrustation sur l'image de fond, encodage x264 (mêmes réglages que les autres workflows)

Peau : modèle de segmentation MediaPipe « selfie multiclass » (classes peau du visage / peau du corps,
séparées des vêtements, des cheveux et du fond), affiné par la couleur réelle de TA peau, mesurée sur la vidéo.
Yeux : MediaPipe FaceLandmarker (iris + paupières), positions lissées dans le temps ; seul l'iris visible,
plus sombre que le blanc de l'oeil, est recoloré. Pupille, reflets et anneau sombre de l'iris conservés.
"""
import argparse, math, os, subprocess, sys, time
import numpy as np
import cv2

# ---------------------------------------------------------------- utilitaires

try:                                    # une seule version du calcul, partagée avec edge_mask.py et le workflow long
    from chunk_seek import chunk_input  # noqa: E402
except ImportError:                     # repli : copie identique
    def chunk_input(ss, ln, fps_str, fps):
        try:
            s = float(ss or 0)
        except ValueError:
            s = 0.0
        pre = max(0.0, s - 1.0)
        args = ["-copyts"] + (["-ss", "%.6f" % pre] if pre > 0 else [])
        if ln:
            args += ["-t", "%.6f" % (float(ln) + (s - pre) + 1.0)]
        vf = "fps=%s:start_time=0," % fps_str
        if s > 0:
            vf += "trim=start=%.6f," % max(0.0, s - 0.5 / fps)
        vf += "setpts=PTS-STARTPTS,"
        return args, vf

# peau trop orange (webcam / DroidCam, balance des blancs automatique sous lampe chaude) : seules les teintes
# orangées très saturées sont ramenées vers une saturation naturelle ; bleus (chemise), blancs et gris intacts
_H = np.arange(256, dtype=np.float32)
_HW = np.clip(np.minimum((_H - 0.0) / 4.0, (26.0 - _H) / 6.0), 0.0, 1.0)          # teinte orange 0..26 (OpenCV 0..180)
_HW[170:181] = np.clip((_H[170:181] - 170.0) / 6.0, 0.0, 1.0)                     # rouge-orangé qui reboucle
_S = np.arange(256, dtype=np.float32)
_SN = np.where(_S > 95.0, 95.0 + (_S - 95.0) * 0.40, _S)                            # 151 -> 117, 189 -> 133


def peau_douce(out):
    """Désature uniquement l'orange excessif (image RGB(A) uint8, modifiée sur place)."""
    rgb = np.ascontiguousarray(out[..., :3])
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    h, sat, v = cv2.split(hsv)
    w = _HW[h]
    ns = sat.astype(np.float32) + (_SN[sat] - sat.astype(np.float32)) * w
    touche = (w > 0) & (sat > 95)
    if not touche.any():
        return
    hsv = cv2.merge([h, np.clip(ns + 0.5, 0, 255).astype(np.uint8), v])
    new = cv2.cvtColor(hsv, cv2.COLOR_HSV2RGB)
    out[..., :3][touche] = new[touche]          # seuls les pixels orange saturés changent (aucune perte ailleurs)


def smoothstep(x, a, b):
    t = np.clip((x - a) / float(b - a), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- dé-mélange du vert (identique à mklut.py des autres workflows)
def build_unmix_table(K, EK, THR, bleu_borne=True):
    """Table complète des 256^3 couleurs, même formule que unmix.cube.
    bleu_borne=False : le bleu n'est PAS ramené au niveau du rouge (vêtements bleus gardés bleus) — utilisé partout où
    la découpe est pleine (toi) ; la version bornée ne sert qu'aux pixels du bord (reflet cyan du tissu vert).
    Indexée par l'entier 32 bits d'un pixel RGBA (r | g<<8 | b<<16) ; renvoie le pixel corrigé dans le même format."""
    tab = np.empty((256, 256, 256), np.uint32)                           # index [b, g, r]
    b, g = np.meshgrid(np.arange(256, dtype=np.float32), np.arange(256, dtype=np.float32), indexing="ij")
    for r0 in range(256):
        r = np.full_like(g, r0)
        a = 1.0 - np.maximum(g - (r + b) / 2.0, 0.0) / EK
        a = np.clip(a, 0.4, 1.0)
        bright = (r + g + b) / 3.0 > THR
        rr = np.where(bright, np.clip((r - (1 - a) * K[0]) / a, 0, 255), r)
        gg = np.where(bright, np.clip((g - (1 - a) * K[1]) / a, 0, 255), g)
        bb = np.where(bright, np.clip((b - (1 - a) * K[2]) / a, 0, 255), b)
        gg = np.minimum(gg, (rr + bb) / 2.0)
        if bleu_borne:
            bb = np.minimum(bb, rr)
        tab[:, :, r0] = (np.round(rr).astype(np.uint32) | (np.round(gg).astype(np.uint32) << 8)
                         | (np.round(bb).astype(np.uint32) << 16))
    return tab.reshape(-1)


def unmix_smooth(rgb, K, EK, THR):
    """Retrait du vert « lissé » (intérieur de la personne : veste, chemise, barbe).
    Même formule que le retrait habituel (unmix.cube), mais les quantités de correction sont calculées sur une image
    légèrement floutée : la couleur MOYENNE est la même qu'avant (aucun liseré, aucune différence de teinte avec les
    bords), mais le grain de la caméra n'est plus amplifié ni « haché » pixel par pixel.
    rgb : image HxWx3 uint8. Renvoie une image uint8."""
    H, W = rgb.shape[:2]
    hw, hh = max(2, W // 2), max(2, H // 2)
    sm = cv2.GaussianBlur(cv2.resize(rgb, (hw, hh), interpolation=cv2.INTER_AREA).astype(np.float32), (0, 0), 1.5)
    ex = np.maximum(sm[..., 1] - (sm[..., 0] + sm[..., 2]) * 0.5, 0.0)
    a = np.clip(1.0 - ex / np.float32(EK), 0.4, 1.0)
    wb = smoothstep(sm.mean(axis=2), THR - 8.0, THR + 8.0)            # seuil de luminosité adouci (plus de bascule)
    a = (1.0 - (1.0 - a) * wb).astype(np.float32)
    inv = cv2.resize(1.0 / a, (W, H), interpolation=cv2.INTER_LINEAR)             # 1/a
    off = cv2.resize((1.0 - a) / a, (W, H), interpolation=cv2.INTER_LINEAR)        # (1-a)/a
    inv3, off1 = cv2.merge([inv, inv, inv]), off
    c = cv2.multiply(rgb.astype(np.float32), inv3)
    c -= cv2.merge([off1 * np.float32(K[0]), off1 * np.float32(K[1]), off1 * np.float32(K[2])])
    # plafonds du vert (et du cyan) : corrections calculées sur l'image lissée, appliquées en douceur
    cs = cv2.GaussianBlur(cv2.resize(c, (hw, hh), interpolation=cv2.INTER_AREA), (0, 0), 1.5)
    dg = np.maximum(cs[..., 1] - (cs[..., 0] + cs[..., 2]) * 0.5, 0.0)
    # (plus de « bleu ramené au niveau du rouge » à l'intérieur : une chemise bleu ciel devenait verte / kaki — le
    #  reflet du tissu vert est déjà retiré par le dé-mélange et la borne du vert ; le bleu VRAI des vêtements reste)
    db = np.zeros_like(dg)
    z = np.zeros((H, W), np.float32)
    c -= cv2.merge([z, cv2.resize(dg, (W, H), interpolation=cv2.INTER_LINEAR),
                    cv2.resize(db, (W, H), interpolation=cv2.INTER_LINEAR)])
    return cv2.convertScaleAbs(np.maximum(c, 0.0))                     # arrondi + bornage 0..255 -> uint8


def opaque_non_vert(rgba):
    """Un pixel qui n'est PAS vert n'est jamais transparent. Le chromakey (distance de teinte seule) rendait à moitié
    transparents une chemise bleu ciel ou un tissu clair (alpha ~65 %) : le décor passait à travers → chemise grise /
    kaki, contours « fondus ». Ici : vert en trop = G − max(R, B). ≤ 4 → opaque ; ≥ 14 → découpe du chromakey inchangée
    (fond vert, mèches de cheveux mélangées au vert). Pixels très sombres (ombres du tissu) : jamais touchés."""
    c = rgba[..., :3].astype(np.int32)
    ex = c[..., 1] - np.maximum(c[..., 0], c[..., 2])
    lum = (c[..., 0] * 77 + c[..., 1] * 150 + c[..., 2] * 29) >> 8
    g = np.clip((14 - ex) * 25.5, 0, 255)
    g = np.where(lum > 28, g, 0).astype(np.uint8)
    out = np.array(rgba, copy=True)
    al = np.maximum(out[..., 3], g)
    # INTÉRIEUR de ta silhouette (veste rayée sombre, ombres des plis) : plein, sauf un vrai trou qui montre le vert
    # (entre le bras et le corps). Le fond = la zone transparente reliée au bord de l'image.
    H, W = al.shape
    solid = (al >= 100).astype(np.uint8)
    ff = np.zeros((H + 2, W + 2), np.uint8)
    fond = 1 - solid
    for (x, y) in ((0, 0), (W - 1, 0), (W // 2, 0), (0, H // 3), (W - 1, H // 3)):
        if fond[y, x]:
            cv2.floodFill(fond, ff, (x, y), 2)
    plein = (fond != 2).astype(np.uint8)                                # toi + tes trous intérieurs
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * max(3, W // 120) + 1,) * 2)
    coeur = cv2.erode(plein, k) > 0                                     # loin du contour : les cheveux restent fins
    al[coeur & (ex < 25)] = 255
    out[..., 3] = al
    return out


def edge_weight(alpha, W, H):
    """1 = bord de la découpe (contour, cheveux, zones semi-transparentes) -> retrait du vert habituel, plein ;
    0 = intérieur de la personne -> retrait lissé. Transition progressive sur ~1,2 % de la taille de l'image."""
    band = max(6.0, 0.012 * max(W, H))
    inner = (alpha >= 250).astype(np.uint8)
    dist = cv2.distanceTransform(inner, cv2.DIST_L2, 3)
    return 1.0 - smoothstep(dist, 0.5 * band, band)


def apply_unmix_split(tab, rgba, K, EK, THR, W, H):
    """Bords : EXACTEMENT la correction habituelle, pixel par pixel. Intérieur : même correction, lissée.
    Seule la zone où tu te trouves est calculée (le reste est transparent)."""
    full = apply_unmix(tab, rgba)
    alpha = rgba[..., 3]
    rows = np.flatnonzero((alpha >= 250).any(axis=1))
    if rows.size == 0:
        return full
    cols = np.flatnonzero((alpha[rows[0]:rows[-1] + 1] >= 250).any(axis=0))
    m = 8
    y0, y1 = max(0, rows[0] - m), min(H, rows[-1] + 1 + m)
    x0, x1 = max(0, cols[0] - m), min(W, cols[-1] + 1 + m)
    e = edge_weight(alpha[y0:y1, x0:x1], W, H).astype(np.float32)
    if not (e < 0.998).any():
        return full
    smooth = unmix_smooth(np.ascontiguousarray(rgba[y0:y1, x0:x1, :3]), K, EK, THR)
    fz = np.ascontiguousarray(full[y0:y1, x0:x1, :3])
    full[y0:y1, x0:x1, :3] = cv2.blendLinear(fz, smooth, e, (1.0 - e).astype(np.float32))
    return full


TAB_BLEU = None   # table « bleu gardé » (pixels pleins) ; None = ancienne table partout


def apply_unmix(tab, rgba):
    """rgba : image HxWx4 uint8 contiguë. Renvoie une nouvelle image RGBA (alpha conservé).
    Pixels pleins (toi, alpha ≥ 250) : bleu gardé (TAB_BLEU) ; pixels du bord (alpha < 250) : bleu borné, comme avant
    (le reflet cyan du tissu vert disparaît du contour)."""
    v = rgba.view(np.uint32)[..., 0]
    c = v & 0x00FFFFFF
    if TAB_BLEU is None:
        out = tab[c]
    else:
        out = TAB_BLEU[c]
        bord = rgba[..., 3] < 250
        if bord.any():
            out[bord] = tab[c[bord]]
    out = out | (v & 0xFF000000)
    return out.view(np.uint8).reshape(rgba.shape)


# ---------------------------------------------------------------- lissage temporel (filtre « One Euro »)
class OneEuro:
    def __init__(self, fps, mincutoff=1.2, beta=0.15, dcutoff=1.0):
        self.fps, self.mc, self.beta, self.dc = float(fps), mincutoff, beta, dcutoff
        self.x = None
        self.dx = None

    def _alpha(self, cutoff):
        te = 1.0 / self.fps
        tau = 1.0 / (2 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / te)

    def reset(self):
        self.x = None

    def __call__(self, x):
        if self.x is None:
            self.x, self.dx = x.copy(), np.zeros_like(x)
            return x
        dx = (x - self.x) * self.fps
        ad = self._alpha(self.dc)
        self.dx = ad * dx + (1 - ad) * self.dx
        cutoff = self.mc + self.beta * np.abs(self.dx)
        te = 1.0 / self.fps
        tau = 1.0 / (2 * np.pi * cutoff)
        a = 1.0 / (1.0 + tau / te)
        self.x = a * x + (1 - a) * self.x
        return self.x


# ---------------------------------------------------------------- géométrie du visage (indices MediaPipe, 478 points)
RIGHT_EYE = [33, 7, 163, 144, 145, 153, 154, 155, 133, 173, 157, 158, 159, 160, 161, 246]   # œil droit du sujet
LEFT_EYE = [263, 249, 390, 373, 374, 380, 381, 382, 362, 398, 384, 385, 386, 387, 388, 466]
RIGHT_IRIS = [468, 469, 470, 471, 472]
LEFT_IRIS = [473, 474, 475, 476, 477]
RIGHT_EAR = ((33, 133), [(160, 144), (159, 145), (158, 153)])
LEFT_EAR = ((362, 263), [(387, 373), (386, 374), (385, 380)])
LIPS = [61, 146, 91, 181, 84, 17, 314, 405, 321, 375, 291, 409, 270, 269, 267, 0, 37, 39, 40, 185]
RIGHT_BROW = [70, 63, 105, 66, 107, 55, 65, 52, 53, 46]
LEFT_BROW = [300, 293, 334, 296, 336, 285, 295, 282, 283, 276]
EYE_SET = sorted(set(RIGHT_EYE + LEFT_EYE + RIGHT_IRIS + LEFT_IRIS))


def eye_open_ratio(lm, spec):
    (a, b), pairs = spec
    w = float(np.linalg.norm(lm[a] - lm[b]))
    if w < 1e-3:
        return 0.0, 0.0
    return float(np.mean([np.linalg.norm(lm[u] - lm[v]) for u, v in pairs]) / w), w


# ---------------------------------------------------------------- couleurs des yeux (Lab : clarté relative au blanc de l'oeil, a, b)
EYE_COLORS = {
    "bleu_clair":   (0.58, -2.8, -11.5),      # 30/12 : « vampire en vertical » → bleu-gris discret
    "bleu_intense": (0.60, -2.0, -26.0),
    "gris_bleu":    (0.70, -2.0, -8.0),
    "vert":         (0.62, -14.0, 9.0),
}


EYE_SMOOTH = 0.25    # part de la nouvelle mesure prise à chaque image (lissage ~0,15 s à 30 i/s)
EYE_FADE = 0.6      # extinction plus rapide (clignement, mouvement brusque)


# ---------------------------------------------------------------- traitement d'une image
class Beauty:
    def __init__(self, W, H, fps, skin, eyes, eye_color, clean_edges, models):
        self.W, self.H, self.fps = W, H, fps
        self.skin_s = skin            # 0..1.5
        self.eye_s = eyes             # 0..1
        self.eye_col = EYE_COLORS.get(eye_color, EYE_COLORS["gris_bleu"])
        self.clean = clean_edges
        self.peau_douce = False
        self.teint_m = None           # TEINT SAIN : dernier masque de peau (basse résolution)
        self.teint_d = None           # décalage Lab (dL, da, db) lissé dans le temps
        self.teint_on = os.environ.get("BEAUTE_TEINT", "non").lower() == "oui"   # 22/12 : ta peau n'est JAMAIS retouchée par défaut
        self.peau_origine = os.environ.get("BEAUTE_PEAU_ORIGINE", "oui").lower() != "non"   # 23/12 : couleur de la caméra rendue à la peau
        k = 640.0 / max(W, H)
        self.sw, self.sh = int(round(W * k / 2) * 2), int(round(H * k / 2) * 2)
        self.seg = self.lmk = None
        self.skin_ab = None           # moyenne / écart de la couleur de peau (a, b)
        self.lm_prev, self.lm_hold = None, 0
        self.euro = OneEuro(fps, mincutoff=1.0, beta=0.08)
        self.iris_ratio = []          # rayon de l'iris / largeur de l'oeil (stable pour une personne)
        self.ear_hist = []            # ouverture habituelle de TES yeux (référence pour clignements / regard baissé)
        self.prev_c = [None, None]    # position précédente des iris (flou de mouvement)
        # lissage dans le temps (anti-scintillement) : force de l'effet et luminosités de référence, par oeil
        self.eye_w = [None, None]     # None = pas encore vu : la 1re image prend directement la bonne force
                                      # (pas de fondu au début de chaque morceau ni aux raccords)
        self.eye_dec = [None, None]   # décalage repère MediaPipe → vrai centre de l'iris (en rayons)
        self.eye_ref = [None, None]   # luminosité du blanc de l'oeil, lissée
        self.person_hist = []
        self.steady = SteadyPerson()
        self.cloth = None
        self.bord = None              # BordNaturel (contour sans marches ni liseré) ; None = découpe habituelle
        self.soft_edge = None         # SoftEdge (contour fin des cheveux) ; None = découpe habituelle
        self.smooth_key = None        # (K, EK, THR) du retrait lissé à l'intérieur (None = retrait plein partout, comme avant)
        self.last_conf = None
        self.stats = {"frames": 0, "faces": 0, "seg": 0}
        self._init_models(models)

    def _init_models(self, models):
        try:
            import mediapipe as mp
            from mediapipe.tasks import python as mpp
            from mediapipe.tasks.python import vision
            self.mp = mp
        except Exception as e:
            log("::warning::MediaPipe indisponible (%s) : la vidéo sera produite sans retouche." % str(e)[:200])
            return
        segp = os.path.join(models, "selfie_multiclass_256x256.tflite")
        if (self.skin_s > 0 or self.clean) and os.path.exists(segp):
            try:
                o = vision.ImageSegmenterOptions(base_options=mpp.BaseOptions(model_asset_path=segp),
                                                 running_mode=vision.RunningMode.VIDEO,
                                                 output_confidence_masks=True, output_category_mask=False)
                self.seg = vision.ImageSegmenter.create_from_options(o)
            except Exception as e:
                log("::warning::Segmentation (peau) indisponible : %s" % str(e)[:200])
        lmp = os.path.join(models, "face_landmarker.task")
        if (self.eye_s > 0 or self.skin_s > 0) and os.path.exists(lmp):
            try:
                o = vision.FaceLandmarkerOptions(base_options=mpp.BaseOptions(model_asset_path=lmp),
                                                 running_mode=vision.RunningMode.VIDEO, num_faces=2,
                                                 min_face_detection_confidence=0.4, min_face_presence_confidence=0.4,
                                                 min_tracking_confidence=0.4)
                self.lmk = vision.FaceLandmarker.create_from_options(o)
            except Exception as e:
                log("::warning::Détection du visage indisponible : %s" % str(e)[:200])

    # ------------------------------------------------ détections
    def detect(self, rgba, small, ts, n):
        conf = self.last_conf if (n % 2 == 1) else None                 # segmentation une image sur deux (le modèle est lent)
        if self.seg is not None and conf is None:
            try:
                r = self.seg.segment_for_video(self.mp.Image(image_format=self.mp.ImageFormat.SRGB, data=small), ts)
                cm = r.confidence_masks
                if cm and len(cm) >= 5:
                    conf = [np.squeeze(m.numpy_view()).astype(np.float32) for m in cm[:5]]
                    self.stats["seg"] += 1
                    self.last_conf = conf
            except Exception:
                conf = None
        lm = None
        if self.lmk is not None:
            try:
                r = self.lmk.detect_for_video(self.mp.Image(image_format=self.mp.ImageFormat.SRGBA, data=rgba), ts)
                best, area = None, -1.0
                for face in (r.face_landmarks or []):
                    if len(face) < 478:
                        continue
                    pts = np.array([[p.x * self.W, p.y * self.H] for p in face], np.float32)
                    ar = float(np.ptp(pts[:, 0]) * np.ptp(pts[:, 1]))
                    if ar > area:
                        best, area = pts, ar
                lm = best
            except Exception:
                lm = None
        return conf, lm

    # ------------------------------------------------ teint sain (22/12/2026)
    def teint(self, out, conf):
        """Le retrait du vert enlève aussi le ROSE de la peau : teint jaune-gris, « malade » (vu sur les Shorts du 22/12 :
        a/b ≈ 0,4, chroma ≈ 19 contre a/b ≈ 0,45, chroma ≈ 32 sur la caméra). On redonne à la peau (visage + corps,
        segmentation) une couleur saine : saturation remontée jusqu'à ~26, part de rose ≥ 50 % du jaune, un peu de lumière.
        Mesuré sur TA peau image après image, lissé dans le temps (aucun scintillement), jamais sur le reste de l'image."""
        if conf is not None:
            m = np.clip(conf[3] + conf[2], 0.0, 1.0).astype(np.float32)
            face = conf[3] > 0.85
            if int(face.sum()) > 40:
                small = cv2.resize(out[..., :3], (m.shape[1], m.shape[0]), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
                lab = cv2.cvtColor(small, cv2.COLOR_RGB2Lab)
                L, a, b = (float(lab[..., i][face].mean()) for i in range(3))
                if b > 4:
                    C = float(np.hypot(a, b))
                    k = float(np.clip(26.0 / max(C, 1.0), 1.0, 1.5))
                    ta, tb = max(a * k, 0.5 * b * k), b * k
                    d = np.array([float(np.clip(62.0 - L, 0.0, 5.0)), float(np.clip(ta - a, 0.0, 9.0)), float(np.clip(tb - b, 0.0, 8.0))], np.float32)
                    self.teint_d = d if self.teint_d is None else 0.9 * self.teint_d + 0.1 * d
            self.teint_m = cv2.GaussianBlur(m, (0, 0), 1.2)
        if self.teint_m is None or self.teint_d is None or float(np.abs(self.teint_d).max()) < 0.3:
            return
        M = cv2.resize(self.teint_m, (out.shape[1], out.shape[0]), interpolation=cv2.INTER_LINEAR)[..., None]
        rgb = out[..., :3].astype(np.float32) / 255.0
        lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2Lab)
        lab += M * self.teint_d[None, None, :]
        out[..., :3] = np.clip(cv2.cvtColor(lab, cv2.COLOR_Lab2RGB) * 255.0 + 0.5, 0, 255).astype(np.uint8)

    def peau_camera(self, out, src, conf):
        """Couleur de la caméra rendue à la peau (visage + corps) : masque de segmentation lissé, limité à l'intérieur
        de la découpe (bord rongé de 8 px) ; les pixels où la caméra voit franchement du vert (reflet du fond) gardent le retrait."""
        m = np.clip(conf[3] + conf[2], 0.0, 1.0).astype(np.float32)
        m = cv2.GaussianBlur(m, (0, 0), 1.0)
        M = cv2.resize(m, (out.shape[1], out.shape[0]), interpolation=cv2.INTER_LINEAR)
        a = cv2.erode(src[..., 3], cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (17, 17)))
        M *= cv2.GaussianBlur(a.astype(np.float32) / 255.0, (0, 0), 3.0)
        s = src[..., :3].astype(np.int16)
        vert = (s[..., 1] - np.maximum(s[..., 0], s[..., 2])) > 12            # pixel franchement vert : on garde le retrait
        M[vert] = 0.0
        if float(M.max()) < 0.05:
            return
        M = M[..., None]
        o = out[..., :3].astype(np.float32)
        out[..., :3] = np.clip(o + (src[..., :3].astype(np.float32) - o) * M + 0.5, 0, 255).astype(np.uint8)
        self.stats["peau_origine"] = self.stats.get("peau_origine", 0) + 1

    # ------------------------------------------------ peau
    def update_skin_model(self, lab_s, face_skin):
        sel = face_skin > 0.85
        if sel.sum() < 200:
            return
        a, b = lab_s[..., 1][sel], lab_s[..., 2][sel]
        chroma = np.hypot(a, b)
        keep = chroma > np.percentile(chroma, 35)                     # écarte barbe / sourcils (peu colorés)
        a, b, L = a[keep], b[keep], lab_s[..., 0][sel][keep]
        if a.size < 100:
            return
        est = np.array([np.median(a), np.median(b),
                        max(1.4826 * np.median(np.abs(a - np.median(a))), 2.5),
                        max(1.4826 * np.median(np.abs(b - np.median(b))), 2.5),
                        np.median(L)], np.float32)
        self.skin_ab = est if self.skin_ab is None else 0.95 * self.skin_ab + 0.05 * est

    def skin_mask_small(self, conf, lab_s, lm):
        face_skin, body_skin = conf[3], conf[2]
        self.update_skin_model(lab_s, face_skin)
        m = np.clip(face_skin + body_skin, 0.0, 1.0)
        m = smoothstep(m, 0.25, 0.75)
        if self.skin_ab is not None:
            ma, mb, sa, sb, _ = self.skin_ab
            d = np.sqrt(((lab_s[..., 1] - ma) / sa) ** 2 + ((lab_s[..., 2] - mb) / sb) ** 2)
            m = m * (1.0 - smoothstep(d, 2.6, 4.6))
        m = m * smoothstep(lab_s[..., 0], 14.0, 30.0)                     # pas sur les zones très sombres
        if lm is not None:                                               # ni lèvres, ni yeux, ni sourcils
            k = self.sw / float(self.W)
            ex = np.zeros((self.sh, self.sw), np.uint8)
            for poly in (LIPS, RIGHT_EYE, LEFT_EYE, RIGHT_BROW, LEFT_BROW):
                cv2.fillPoly(ex, [np.round(lm[poly] * k).astype(np.int32)], 255, cv2.LINE_AA)
            ex = cv2.GaussianBlur(ex.astype(np.float32) / 255.0, (0, 0), 1.2)
            m = m * (1.0 - np.clip(ex * 1.4, 0, 1))
        return m.astype(np.float32)

    def whiten(self, out, lab_s, small_rgb, mask_s):
        """Peau : plus claire, moins jaune/rouge. Le changement de couleur est calculé en basse résolution
        puis ajouté à l'image : pores, rides, barbe naissante et netteté restent ceux d'origine."""
        if float(mask_s.max()) < 0.02:
            return
        L, A, B = lab_s[..., 0], lab_s[..., 1], lab_s[..., 2]
        s = self.skin_s
        base = cv2.GaussianBlur(L, (0, 0), 1.0)
        L2 = np.clip(L + (100.0 - base) * min(0.62 * s, 0.85), 0, 100)    # éclaircit le teint
        A2 = A * (1.0 - min(0.48 * s, 0.75))                            # moins rouge
        B2 = B * (1.0 - min(0.58 * s, 0.85))                            # moins jaune / hâlé
        new = cv2.cvtColor(cv2.merge([L2, A2, B2]), cv2.COLOR_Lab2RGB)
        delta = (new - small_rgb) * mask_s[..., None] * 255.0
        ys, xs = np.where(mask_s > 0.01)
        sx0, sx1 = max(0, xs.min() - 2), min(self.sw, xs.max() + 3)
        sy0, sy1 = max(0, ys.min() - 2), min(self.sh, ys.max() + 3)
        kx, ky = self.W / float(self.sw), self.H / float(self.sh)
        x0, x1 = int(round(sx0 * kx)), min(self.W, int(round(sx1 * kx)))
        y0, y1 = int(round(sy0 * ky)), min(self.H, int(round(sy1 * ky)))
        full = cv2.resize(np.ascontiguousarray(delta[sy0:sy1, sx0:sx1]), (x1 - x0, y1 - y0), interpolation=cv2.INTER_LINEAR)
        roi = out[y0:y1, x0:x1, :3]
        roi[...] = np.clip(roi.astype(np.float32) + full + 0.5, 0, 255).astype(np.uint8)

    # ------------------------------------------------ yeux
    def eyes(self, out, lm, weight):
        specs = ((RIGHT_EYE, RIGHT_IRIS, RIGHT_EAR), (LEFT_EYE, LEFT_IRIS, LEFT_EAR))
        info = []
        for eye_idx, iris_idx, spec in specs:
            ear, width = eye_open_ratio(lm, spec)
            r = float(np.mean(np.linalg.norm(lm[iris_idx[1:]] - lm[iris_idx[0]], axis=1)))
            info.append((ear, width, r))
        # rapport rayon d'iris / largeur d'oeil : constant pour une personne -> rayon stable, sans « gonflement »
        for ear, width, r in info:
            if width > 8 and len(self.ear_hist) < 3000:
                self.ear_hist.append(ear)
        ear_open = max(float(np.percentile(self.ear_hist, 75)), 0.16) if len(self.ear_hist) >= 20 else 0.26
        for ear, width, r in info:
            if ear > 0.8 * ear_open and width > 8 and 0.12 < r / width < 0.35 and len(self.iris_ratio) < 400:
                self.iris_ratio.append(r / width)
        ratio = float(np.median(self.iris_ratio)) if len(self.iris_ratio) >= 5 else None
        # de profil : l'oeil le plus éloigné est éteint progressivement
        wts = [1.0, 1.0]
        big = 0 if info[0][1] >= info[1][1] else 1
        far = 1 - big
        rel = info[far][1] / max(info[big][1], 1e-6)
        wts[far] = float(smoothstep(np.array(rel), 0.35, 0.60))   # 22/12 : tête légèrement tournée = les DEUX yeux colorés
        # 27/12/2026 : clignement et mouvement jugés pour les DEUX yeux ensemble. Avant, chaque oeil était jugé seul :
        # en 720p l'iris fait ~5 px, le moindre tremblement d'un repère MediaPipe (2-5 px) passait pour un « mouvement
        # rapide » et éteignait CET oeil seulement → un oeil bleu, l'autre brun, d'une image à l'autre.
        deux = info[0][1] > 6 and info[1][1] > 6 and min(wts) >= 0.25
        ouv = [i[0] / ear_open for i in info]
        if deux:
            ouv = [max(ouv)] * 2          # on cligne des deux yeux en même temps : un repère bruité n'éteint plus un seul oeil
        centre = (lm[RIGHT_IRIS[0]] + lm[LEFT_IRIS[0]]) / 2.0
        larg = max(1.0, (info[0][1] + info[1][1]) / 2.0)
        bouge = 0.0
        if self.prev_c[0] is not None:    # vrai mouvement de tête (image floue) : déplacement du centre des DEUX yeux
            bouge = float(np.linalg.norm(centre - self.prev_c[0])) / larg
        self.prev_c[0] = centre.copy()
        flou = float(1.0 - smoothstep(np.array(bouge), 0.35, 0.80))
        a_peindre = []
        for k, (eye_idx, iris_idx, spec) in enumerate(specs):
            ear, width, r = info[k]
            if ratio is not None:
                r = 0.35 * r + 0.65 * ratio * width
            # clignement / oeil fermé : éteint. Regard baissé vers le prompteur (paupière à moitié) : GARDÉ
            fade = float(smoothstep(np.array(ouv[k]), 0.22, 0.42)) * flou
            # iris minuscule (webcam / DroidCam basse définition) : la couleur disparaît dans la pupille -> on la renforce
            petit = float(1.0 - smoothstep(np.array(r), 5.0, 12.0))
            w = min(1.0, weight * wts[k] * fade * self.eye_s * (1.0 + 0.6 * petit)) if width > 6 else 0.0
            a_peindre.append([k, eye_idx, iris_idx, width, r, w, fade])
        # 27/12/2026 : JAMAIS un oeil bleu et l'autre brun. Dès que les DEUX yeux sont visibles (ni fermés, ni vraiment
        # de profil), ils reçoivent la même force cible — avant, une tête un peu tournée, une paupière un peu plus basse
        # ou un oeil dans l'ombre suffisaient à laisser un oeil brun à côté d'un oeil bleu.
        vis = [a for a in a_peindre if a[3] > 6 and a[6] > 0.15 and wts[a[0]] >= 0.25]
        if len(vis) == 2:
            cible = max(a[5] for a in vis)
            for a in vis:
                a[5] = cible
        for a in a_peindre:
            k, w = a[0], a[5]
            # la force suit la cible en douceur : apparition progressive (~0,15 s), disparition plus rapide
            # (clignement, mouvement brusque) -> plus d'allumage / extinction sec d'une image à l'autre
            if self.eye_w[k] is None:
                self.eye_w[k] = w
            else:
                rate = EYE_SMOOTH if w > self.eye_w[k] else EYE_FADE
                self.eye_w[k] += rate * (w - self.eye_w[k])
            if os.environ.get("BEAUTE_DIAG_YEUX") and self.stats.get("faces", 0) % 60 == 1:
                log("  oeil %d : largeur %.0f rayon %.1f poids profil %.2f fade %.2f force %.2f" % (k, a[3], a[4], wts[k], a[6], self.eye_w[k]))
        a_peindre = [tuple(a[:5]) for a in a_peindre]
        if len(vis) == 2:
            self.eye_w[0] = self.eye_w[1] = max(self.eye_w[0], self.eye_w[1])
        for k, eye_idx, iris_idx, width, r in a_peindre:
            if self.eye_w[k] > 0.01 and width > 6:
                self.one_eye(out, lm[eye_idx], lm[iris_idx[0]], r, self.eye_w[k], k)

    def centre_iris(self, L, c, r, x0, y0, lidm, k):
        """Vrai centre de l'iris : le repère MediaPipe tombe souvent 2-4 px à côté → disque bleu décalé, croissant brun
        d'origine visible (effet « lentille » / vampire). On cherche, tout près du repère, le disque sombre le mieux
        entouré de blanc ; décalage lissé dans le temps (aucun tremblement)."""
        h, w = L.shape
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        Ls = cv2.GaussianBlur(np.minimum(L, 75.0), (0, 0), max(0.6, 0.06 * r))      # reflets plafonnés
        ok = lidm > 0.5
        m, best = 0.30 * r, None
        pas = max(0.5, r / 12.0)
        for dy in np.arange(-m, m + 1e-6, pas):
            for dx in np.arange(-m, m + 1e-6, pas):
                d = np.hypot(xx + 0.5 - (c[0] - x0 + dx), yy + 0.5 - (c[1] - y0 + dy)) / r
                a, b = ok & (d < 0.92), ok & (d > 1.08) & (d < 1.45)
                if a.sum() < 8 or b.sum() < 5:
                    continue
                n = float(Ls[b].mean() - Ls[a].mean()) - 6.0 * float(dx * dx + dy * dy) / (r * r)
                if best is None or n > best[0]:
                    best = (n, dx, dy)
        dec = np.array([best[1], best[2]], np.float32) / r if best and best[0] > 4.0 else np.zeros(2, np.float32)
        if k is not None:
            self.eye_dec[k] = dec if self.eye_dec[k] is None else self.eye_dec[k] + 0.22 * (dec - self.eye_dec[k])
            dec = self.eye_dec[k]
        return np.array([c[0] + dec[0] * r, c[1] + dec[1] * r], np.float32)

    def one_eye(self, out, lid, c, r, strength, eye_k=None):
        """Yeux bleus NATURELS (30/12/2026). Avant : un disque bleu uni, au bord net, clair jusque sous la paupière, posé à
        côté de l'iris → « vampire » dès que ton visage est en gros plan (vertical). Désormais on imite un vrai œil clair :
        l'image d'origine reste dessous (ombres, reflet de lampe, grain), la couleur est un bleu-gris discret, plus sombre
        sous la paupière du haut, plus clair en bas, bord de l'iris foncé et fondu, pupille noire nette, fines stries."""
        H, W = self.H, self.W
        if not (np.isfinite(r) and 1.5 < r < 0.1 * max(W, H)):
            return
        q = 0.35 * r + 3
        x0 = int(max(0, math.floor(min(lid[:, 0].min(), c[0] - r) - q)))
        x1 = int(min(W, math.ceil(max(lid[:, 0].max(), c[0] + r) + q)))
        y0 = int(max(0, math.floor(min(lid[:, 1].min(), c[1] - r) - q)))
        y1 = int(min(H, math.ceil(max(lid[:, 1].max(), c[1] + r) + q)))
        if x1 - x0 < 6 or y1 - y0 < 4:
            return
        h, w = y1 - y0, x1 - x0
        SS = 4
        big = np.zeros((h * SS, w * SS), np.uint8)               # ouverture entre les paupières
        cv2.fillPoly(big, [np.round((lid - [x0, y0]) * SS).astype(np.int32)], 255, cv2.LINE_AA)
        lidm = cv2.resize(big, (w, h), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
        roi = out[y0:y1, x0:x1, :3].astype(np.float32) / 255.0
        lab = cv2.cvtColor(roi, cv2.COLOR_RGB2Lab)
        L, A, B = lab[..., 0], lab[..., 1], lab[..., 2]
        c = self.centre_iris(L, c, r, x0, y0, lidm, eye_k)
        yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
        ux, uy = (xx + 0.5 - c[0]) / r, (yy + 0.5 - c[1]) / r
        d = np.hypot(ux, uy)
        # blanc de l'œil : référence de lumière, lissée dans le temps et commune aux deux yeux
        scl = (lidm > 0.6) & (d > 1.15)
        Lw = float(np.percentile(L[scl], 70)) if scl.sum() >= 6 else 65.0
        Lw = min(max(Lw, 40.0), 90.0)
        if eye_k is not None:
            ref = self.eye_ref[eye_k]
            ref = Lw if ref is None or abs(Lw - ref) > 25.0 else ref + EYE_SMOOTH * (Lw - ref)
            self.eye_ref[eye_k] = ref
            autre = self.eye_ref[1 - eye_k]
            Lw = 0.5 * (ref + autre) if autre is not None and abs(autre - ref) < 25.0 else ref
        # paupières : la couleur s'éteint avant les cils (bord fondu), jamais de bleu sur la peau
        dist = cv2.distanceTransform((lidm > 0.5).astype(np.uint8), cv2.DIST_L2, 5)
        paup = smoothstep(dist, 0.0, max(1.6, 0.16 * r))
        disque = 1.0 - smoothstep(d, 0.84, 1.06)
        reflet = smoothstep(L, Lw * 0.86, Lw * 1.02)            # reflet de la lampe et blanc de l'œil : intacts
        m = disque * paup * (1.0 - reflet)
        geo = float((disque * paup).sum())
        if geo < 3.0 or float(m.sum()) < 0.25 * geo:             # rien d'assez sombre à cet endroit : ce n'est pas l'iris
            return
        # la mesure d'origine dans l'anneau de l'iris (hors pupille) : sa texture est gardée telle quelle
        ring = (d > 0.45) & (d < 0.88) & (m > 0.4)
        Li = float(np.median(L[ring])) if ring.sum() >= 6 else float(np.average(L, weights=m))
        lt, at, bt = self.eye_col
        fin = float(smoothstep(np.array(r), 6.0, 14.0))         # détails seulement si l'iris est assez grand pour les montrer
        ombre = 1.0 - 0.42 * (1.0 - smoothstep(uy, -0.95, 0.15))           # ombre de la paupière du haut
        ombre = ombre * (1.0 + 0.10 * smoothstep(uy, 0.0, 0.8))             # lumière qui ressort en bas de l'iris
        anneau = 1.0 - 0.50 * smoothstep(d, 0.66, 0.98)
        th = np.arctan2(uy, ux)
        stries = (np.sin(th * 23.0 + 1.3) + 0.8 * np.sin(th * 37.0 + 0.4) + 0.6 * np.sin(th * 61.0 + 2.1)) / 2.4
        stries = 0.09 * fin * stries * smoothstep(d, 0.36, 0.52) * (1.0 - smoothstep(d, 0.80, 0.98))
        cible = lt * Lw * ombre * anneau * (1.0 + stries)
        tex = np.clip(L - Li, -14.0, 22.0) * 0.75
        L2 = np.maximum(cible + tex, 3.0)
        pupille = 1.0 - smoothstep(d, 0.27, 0.27 + max(0.16, 1.6 / r))
        L2 = L2 * (1.0 - pupille) + np.minimum(L, 7.0 + 0.04 * Lw) * pupille
        coul = (1.0 - 0.9 * pupille) * (1.0 - 0.45 * smoothstep(d, 0.72, 1.0))
        A2 = A * 0.10 * (1.0 - pupille) + at * coul
        B2 = B * 0.10 * (1.0 - pupille) + bt * coul + 3.5 * fin * (1.0 - smoothstep(np.abs(d - 0.46), 0.0, 0.13))   # couronne plus chaude
        new = cv2.cvtColor(cv2.merge([L2.astype(np.float32), A2.astype(np.float32), B2.astype(np.float32)]), cv2.COLOR_Lab2RGB)
        k_op = 0.0 if strength <= 0.02 else min(0.90, 0.35 + 1.1 * strength)
        m = cv2.GaussianBlur(m.astype(np.float32), (0, 0), max(0.5, 0.05 * r)) * k_op
        if os.environ.get("BEAUTE_DIAG_YEUX") and self.stats.get("faces", 0) % 30 == 1:
            log("  oeil %s r=%.1f blanc=%.0f iris=%.0f décalage=%s force=%.2f" % (eye_k, r, Lw, Li, self.eye_dec, strength))
        res = roi + (new - roi) * m[..., None]
        out[y0:y1, x0:x1, :3] = np.clip(res * 255.0 + 0.5, 0, 255).astype(np.uint8)

    # ------------------------------------------------ nettoyage des bords (mur, plafond... visibles hors du tissu vert)
    def set_cloth(self, mask):
        """mask : zone du tissu vert (0..1). En dehors, seule la personne est gardée."""
        self.cloth = mask

    def person_mask(self, conf, small):
        p = 1.0 - conf[0]
        guide = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255.0
        try:
            p = cv2.ximgproc.guidedFilter(guide, p.astype(np.float32), 3, 2e-3)   # contour collé au vrai bord (bras sur le mur)
        except Exception:
            pass
        p = self.steady(p.astype(np.float32))                          # stable : jamais de clignotement aux bords
        p = cv2.dilate(p, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
        return cv2.GaussianBlur(p, (0, 0), 0.8)

    # ------------------------------------------------ image complète
    def process(self, rgba, n, unmix_tab):
        """rgba : image d'entrée (HxWx4, alpha = masque du chromakey). Renvoie l'image RGBA finale."""
        self.stats["frames"] += 1
        ts = int(round(n * 1000.0 / self.fps))
        small4 = cv2.resize(rgba, (self.sw, self.sh), interpolation=cv2.INTER_AREA)
        small = np.ascontiguousarray(small4[..., :3])
        conf, lm = self.detect(rgba, small, ts, n) if (self.seg or self.lmk) else (None, None)

        # suivi du visage : lissage, et maintien bref si une image n'est pas détectée
        lw = 1.0
        if lm is not None:
            self.stats["faces"] += 1
            if self.lm_prev is not None and np.median(np.linalg.norm(lm - self.lm_prev, axis=1)) > 0.08 * max(np.ptp(lm[:, 0]), 1):
                self.euro.reset()                                       # changement brusque (autre plan) : pas de traînée
            lm = self.euro(lm)
            self.lm_prev, self.lm_hold = lm.copy(), 0
        elif self.lm_prev is not None and self.lm_hold < 3:
            self.lm_hold += 1
            lm, lw = self.lm_prev, 1.0 - 0.3 * self.lm_hold
        else:
            self.euro.reset()

        if self.soft_edge is not None:
            try:
                rgba = np.array(rgba, copy=True)
                self.soft_edge(rgba)
            except Exception as e:                                      # jamais bloquant : découpe habituelle
                if not self.stats.get("soft_err"):
                    log("::warning::Contour fin des cheveux en échec (%s) : découpe habituelle utilisée." % str(e)[:150])
                self.stats["soft_err"] = self.stats.get("soft_err", 0) + 1
                self.soft_edge = None
        out = None
        if self.smooth_key is not None:                                 # bords : correction habituelle ; intérieur : lissée
            try:
                out = apply_unmix_split(unmix_tab, rgba, *self.smooth_key, self.W, self.H)
            except Exception as e:                                      # jamais bloquant : retour au réglage habituel
                if not self.stats.get("split_err"):
                    log("::warning::Retrait lissé du vert en échec (%s) : retrait plein utilisé." % str(e)[:150])
                self.stats["split_err"] = self.stats.get("split_err", 0) + 1
        if out is None:
            # sans fond vert : image d'origine intacte ; sinon même correction du vert que les autres workflows
            out = rgba.copy() if unmix_tab is None else apply_unmix(unmix_tab, rgba)
        if conf is not None and self.skin_s > 0:
            small_out = cv2.resize(out, (self.sw, self.sh), interpolation=cv2.INTER_AREA)[..., :3].astype(np.float32) / 255.0
            lab_s = cv2.cvtColor(small_out, cv2.COLOR_RGB2Lab)
            ms = self.skin_mask_small(conf, lab_s, lm)
            guide = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255.0
            try:
                ms = cv2.ximgproc.guidedFilter(guide, ms, 4, 1e-3)       # bords de la peau collés aux vrais contours
            except Exception:
                ms = cv2.GaussianBlur(ms, (0, 0), 1.5)
            self.whiten(out, lab_s, small_out, np.clip(ms, 0, 1))
        # PEAU D'ORIGINE (23/12/2026 : « juge les yeux et la peau » — Shorts au teint jaune-gris, look années 80) : le retrait du vert
        # (intérieur compris) retire aussi le ROSE de la peau. Ta peau n'est pas retouchée : elle reprend EXACTEMENT la couleur de
        # la caméra (avant retrait du vert), sur la peau seulement (visage + mains, segmentation), loin des bords découpés (où le
        # retrait du vert reste indispensable). Rien d'ajouté, rien de lissé. BEAUTE_PEAU_ORIGINE=non : ancien comportement.
        if self.peau_origine and unmix_tab is not None and conf is not None:
            try:
                self.peau_camera(out, rgba, conf)
            except Exception as e:                                      # jamais bloquant
                if not self.stats.get("origine_err"):
                    log("::warning::Peau d'origine en échec (%s) : retrait du vert habituel." % str(e)[:150])
                self.stats["origine_err"] = 1
                self.peau_origine = False
        if self.peau_douce:
            peau_douce(out)
        if self.teint_on and unmix_tab is not None:                    # APRÈS « peau douce » (qui désature l'orange)
            try:
                self.teint(out, conf)
            except Exception as e:                                      # jamais bloquant
                if not self.stats.get("teint_err"):
                    log("::warning::Teint sain en échec (%s) : peau laissée telle quelle." % str(e)[:150])
                self.stats["teint_err"] = 1
                self.teint_on = False
        if lm is not None and self.eye_s > 0:
            self.eyes(out, lm, lw)
        if conf is not None and self.clean and self.cloth is not None:
            p = cv2.resize(self.person_mask(conf, small), (self.W, self.H), interpolation=cv2.INTER_LINEAR)
            keep = np.maximum(self.cloth, np.clip(p, 0, 1))
            out[..., 3] = (out[..., 3].astype(np.float32) * keep + 0.5).astype(np.uint8)
        if self.bord is not None:
            try:
                self.bord(out)
            except Exception as e:                                      # jamais bloquant
                log("::warning::Contour naturel en échec (%s) : découpe habituelle." % str(e)[:150])
                self.bord = None
        return out


class BordNaturel:
    """Contour « comme filmé » (30/12/2026) : la découpe faisait des marches d'escalier (la couleur d'une webcam est codée
    2 à 3 fois moins finement que l'image) et un liseré clair autour des oreilles et des joues → effet collage.
      1. contour lissé, sans marches ; 2. pixels du bord repeints avec TA couleur prise juste à l'intérieur ;
      3. un peu de la lumière du décor revient sur le contour. Les mèches sombres gardent leur finesse."""

    def __init__(self, W, H, decor=None):
        k = max(W, H) / 1920.0
        self.s, self.k = max(1.0, 2.3 * k), k
        self.fond = None if decor is None else cv2.GaussianBlur(decor, (0, 0), 14 * k).astype(np.float32)
        self.elt = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * max(2, int(round(4 * k))) + 1,) * 2)

    def __call__(self, rgba):
        a0 = rgba[..., 3]
        ys, xs = np.flatnonzero((a0 > 8).any(axis=1)), np.flatnonzero((a0 > 8).any(axis=0))
        if ys.size == 0:
            return
        m = int(12 * self.k) + 4
        y0, y1, x0, x1 = max(0, ys[0] - m), min(a0.shape[0], ys[-1] + m), max(0, xs[0] - m), min(a0.shape[1], xs[-1] + m)
        z = rgba[y0:y1, x0:x1]
        a = z[..., 3].astype(np.float32) / 255.0
        plein = cv2.erode((a > 0.98).astype(np.uint8), self.elt, borderType=cv2.BORDER_REPLICATE)
        bande = (cv2.dilate((a > 0.03).astype(np.uint8), self.elt) > 0) & (plein == 0)
        large = cv2.dilate(bande.astype(np.uint8), self.elt, iterations=2) > 0
        if not bande.any():
            return
        c = z[..., :3].astype(np.float32)
        ag = smoothstep(cv2.GaussianBlur(a, (0, 0), self.s, borderType=cv2.BORDER_REPLICATE), 0.36, 0.90)
        p = plein.astype(np.float32)
        s = 4.0 * self.k
        pw = cv2.GaussianBlur(p, (0, 0), s)
        dedans = cv2.GaussianBlur(c * p[..., None], (0, 0), s) / np.maximum(pw, 1e-3)[..., None]
        lum, ref = c @ np.float32([0.299, 0.587, 0.114]), dedans @ np.float32([0.299, 0.587, 0.114])
        meche = (1.0 - smoothstep(lum, 62.0, 92.0)) * (1.0 - smoothstep(ag, 0.75, 1.0)) \
            * (1.0 - smoothstep(ref, 88.0, 120.0)) * smoothstep(pw, 0.008, 0.05)              # cheveux : fins, d'origine (jamais un trait noir le long de la peau)
        q = bande * smoothstep(pw, 0.02, 0.12) * (1.0 - meche) * smoothstep(np.abs(lum - ref), 4.0, 22.0) * 0.85
        c += (dedans - c) * q[..., None]
        an = np.where(bande, np.maximum(ag, a * meche), a)
        if self.fond is not None:
            bord = 0.30 * (1.0 - cv2.GaussianBlur(a, (0, 0), 6.0 * self.k, borderType=cv2.BORDER_REPLICATE)) * large
            c += (self.fond[y0:y1, x0:x1] - c) * bord[..., None]
        z[..., :3] = np.clip(c + 0.5, 0, 255).astype(np.uint8)
        z[..., 3] = np.clip(an * 255.0 + 0.5, 0, 255).astype(np.uint8)


class SoftEdge:
    """Contour fin et stable (cheveux, oreilles) : la découpe habituelle est rongée de 3 pixels et presque « tout ou
    rien », donc les pointes des cheveux disparaissent et le bord change d'une image à l'autre (scintillement, liseré
    gris). Ici, SEULEMENT dans une bande étroite autour du bord habituel, la transparence suit la quantité de vert
    réellement présente dans chaque pixel (mèche fine = à moitié transparente au lieu d'être coupée ; seulement des
    pixels foncés ajoutés, jamais le liseré clair que le téléphone dessine autour de la peau), puis elle est
    lissée dans le temps quand rien ne bouge (le grain de la caméra ne fait plus vibrer le contour ; un vrai mouvement
    passe tout de suite, sans traînée). Le reste de l'image (intérieur de toi, fond) est exactement comme avant."""
    OUT, IN = 12, 4          # bande : jusqu'à 12 px à l'extérieur du bord habituel (mèches), 4 px vers l'intérieur

    def __init__(self, EK):
        self.t0, self.t1 = 0.10 * EK, 0.75 * EK       # sous t0 : opaque ; au-dessus de t1 : fond (le fond mesure ~EK)
        self.prev = None
        self.k_out = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * self.OUT + 1, 2 * self.OUT + 1))
        self.k_in = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * self.IN + 1, 2 * self.IN + 1))

    def __call__(self, rgba):
        a0 = rgba[..., 3]
        rows = np.flatnonzero((a0 > 0).any(axis=1))
        if rows.size == 0:
            self.prev = None
            return
        H, W = a0.shape
        cols = np.flatnonzero((a0[rows[0]:rows[-1] + 1] > 0).any(axis=0))
        m = self.OUT + 4
        y0, y1 = max(0, rows[0] - m), min(H, rows[-1] + 1 + m)
        x0, x1 = max(0, cols[0] - m), min(W, cols[-1] + 1 + m)
        a = a0[y0:y1, x0:x1]
        outer = cv2.dilate((a > 8).astype(np.uint8), self.k_out) > 0
        inner = cv2.erode((a >= 250).astype(np.uint8), self.k_in) > 0
        band = outer & ~inner
        c = rgba[y0:y1, x0:x1, :3].astype(np.float32)
        ex = c[..., 1] - (c[..., 0] + c[..., 2]) * 0.5                  # vert en trop (même mesure que le retrait du vert)
        soft = np.clip((self.t1 - ex) / (self.t1 - self.t0), 0.0, 1.0)
        # le téléphone accentue les contours : un fin liseré clair, peu vert, entoure la peau (oreilles, crâne).
        # Seuls les pixels FONCÉS (mèches) sont ajoutés à la découpe habituelle : jamais ce liseré clair, ni le mélange
        # peau / vert du bord des joues (il ferait un trait sombre autour du visage).
        lum = c[..., 0] * 0.299 + c[..., 1] * 0.587 + c[..., 2] * 0.114
        soft *= 1.0 - smoothstep(lum, 80.0, 105.0)
        soft = cv2.GaussianBlur(soft.astype(np.float32), (0, 0), 0.6)
        key = (y0, y1, x0, x1)
        if self.prev is not None and self.prev[0] == key:
            pv = self.prev[1]
            calm = np.abs(soft - pv) < 0.25                              # pas de mouvement : moyenne avec l'image d'avant
            soft = np.where(calm, 0.55 * soft + 0.45 * pv, soft).astype(np.float32)
        self.prev = (key, soft)
        new = np.where(band, np.maximum(a.astype(np.float32), soft * 255.0), a.astype(np.float32))
        new = np.where(inner, 255.0, new)
        rgba[y0:y1, x0:x1, 3] = (new + 0.5).astype(np.uint8)


class SteadyPerson:
    """Silhouette STABLE hors du tissu vert (mur, bords de l'image) : jamais de clignotement.
      - près des bords GAUCHE et DROIT de l'image (épaule qui sort du cadre puis revient), la détection est moins sûre :
        seuil abaissé (rien ne change en haut, près de ta tête) ;
      - une partie de toi détectée reste gardée et ne s'efface que doucement (~0,4 s) : une image ratée par la détection
        ne fait plus apparaître / disparaître ta chemise d'une image à l'autre."""
    DECAY, HOLD = 0.88, 4    # gardé tel quel 4 images, puis effacé doucement (~0,5 s)

    def __init__(self):
        self.prev, self.band, self.hist = None, None, []

    def __call__(self, raw):
        h, w = raw.shape
        if self.band is None or self.band.shape != raw.shape:
            yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
            # SEULEMENT les côtés gauche et droit (là où sort ton épaule) ; rien en haut (tête, cheveux) ni en bas
            d = np.minimum(xx, w - 1 - xx) / float(w)
            self.band = np.clip(1.0 - d / 0.07, 0.0, 1.0).astype(np.float32)   # 1 au bord, 0 à 7 % vers l'intérieur
            self.prev, self.hist = None, []
        p = smoothstep(raw, 0.25, 0.55) * (1.0 - self.band) + smoothstep(raw, 0.12, 0.40) * self.band
        p = p.astype(np.float32)
        self.hist = (self.hist + [p])[-self.HOLD:]
        p = np.maximum.reduce(self.hist)
        if self.prev is not None:
            p = np.maximum(p, self.prev * self.DECAY)
        self.prev = p
        return p


# ---------------------------------------------------------------- zone du tissu vert (mesurée une fois par vidéo)
def analyze_cloth(src, W, H, TM, EK, n=16, seg_model=None):
    """Masque (0..1, taille W x H) : 1 = zone traitée normalement, 0 = « mur » à remplacer par le fond.
    Est considéré comme mur UNIQUEMENT ce qui est à la fois :
      - jamais vert sur les n images,
      - immobile (même couleur d'une image à l'autre),
      - jamais occupé par toi (silhouette détectée sur les n images, avec une large marge),
      - relié au bord de l'image.
    Tout le reste (toi, tes vêtements, le tissu) garde exactement le traitement habituel. None = rien à nettoyer."""
    dur = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src]).decode().strip())
    w, h = 384, int(round(384 * H / float(W)))
    frames = []
    for k in range(n):
        t = dur * (k + 0.5) / n
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", "%.3f" % t, "-i", src, "-frames:v", "1",
                              "-vf", TM + "scale=%d:%d:flags=area,format=rgb24" % (w, h), "-f", "rawvideo", "-"],
                             capture_output=True).stdout
        if len(raw) == w * h * 3:
            frames.append(np.frombuffer(raw, np.uint8).reshape(h, w, 3))
    if len(frames) < 3:
        return None
    green = np.zeros((h, w), bool)
    for f in frames:
        f32 = f.astype(np.float32)
        green |= (f32[..., 1] - (f32[..., 0] + f32[..., 2]) / 2.0) > 0.35 * EK
    if green.mean() < 0.25:                                             # tissu non reconnu : pas de nettoyage
        return None
    gray = np.stack([cv2.cvtColor(f, cv2.COLOR_RGB2GRAY).astype(np.float32) for f in frames])
    still = gray.std(axis=0) < 9.0
    person = np.zeros((h, w), bool)
    if seg_model and os.path.exists(seg_model):
        try:
            import mediapipe as mp
            from mediapipe.tasks import python as mpp
            from mediapipe.tasks.python import vision
            seg = vision.ImageSegmenter.create_from_options(vision.ImageSegmenterOptions(
                base_options=mpp.BaseOptions(model_asset_path=seg_model), running_mode=vision.RunningMode.IMAGE,
                output_confidence_masks=True, output_category_mask=False))
            for f in frames:
                r = seg.segment(mp.Image(image_format=mp.ImageFormat.SRGB, data=np.ascontiguousarray(f)))
                person |= (1.0 - np.squeeze(r.confidence_masks[0].numpy_view())) > 0.15
        except Exception as e:
            log("::warning::Silhouette non détectée pour la mesure des bords (%s) : pas de nettoyage." % str(e)[:120])
            return None
    else:
        return None
    m = int(0.06 * w) * 2 + 1                                           # large marge autour de toi
    person = cv2.dilate(person.astype(np.uint8), np.ones((m, m), np.uint8)) > 0
    greenish = cv2.dilate(green.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    wall = (~greenish) & still & (~person)
    wall = cv2.morphologyEx(wall.astype(np.uint8) * 255, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    nlab, lab, stats, _ = cv2.connectedComponentsWithStats(wall, 8)
    keep_wall = np.zeros((h, w), np.uint8)
    for i in range(1, nlab):
        x, y, bw, bh, area = stats[i]
        touches = x == 0 or y == 0 or x + bw >= w or y + bh >= h
        if touches and area > 0.002 * w * h:
            keep_wall[lab == i] = 255
    if keep_wall.max() == 0:
        return None
    # Lisière tissu / mur : la bande de transition (mélange clair-vert, pli, ombre du bord du tissu) n'est ni assez
    # verte pour le chromakey, ni classée « mur » → liseré clair visible. On étend le mur de quelques pixels VERS le
    # tissu (qui y serait de toute façon transparent) : jamais sur toi (large marge), seulement près du tissu.
    b = max(5, int(round(0.035 * w))) | 1
    near_cloth = cv2.dilate(green.astype(np.uint8), np.ones((b, b), np.uint8)) > 0
    grow = cv2.dilate(keep_wall, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (b, b))) > 0
    keep_wall[grow & near_cloth & (~person)] = 255
    zone = 255 - keep_wall
    zone = cv2.resize(zone, (W, H), interpolation=cv2.INTER_LINEAR).astype(np.float32) / 255.0
    return cv2.GaussianBlur(zone, (0, 0), 2.0)


# ---------------------------------------------------------------- programme principal
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--ss", default="0")
    ap.add_argument("--len", default="")
    ap.add_argument("--w", type=int, required=True)
    ap.add_argument("--h", type=int, required=True)
    ap.add_argument("--fps", required=True)
    ap.add_argument("--hdr", default="false")
    ap.add_argument("--bg", default="")
    ap.add_argument("--key", default="", help="R,G,B,EK,SIM,THR,HEX")
    ap.add_argument("--sans-vert", default="false", help="true = vidéo SANS fond vert : seuls les yeux changent, "
                    "tout le reste de l'image est gardé tel quel (aucun détourage, aucun fond, couleurs d'origine)")
    ap.add_argument("--skin", default="60")
    ap.add_argument("--eyes", default="45")
    ap.add_argument("--eye-color", default="bleu_clair")
    ap.add_argument("--peau", default="garde", help="douce = peau trop orange (webcam, DroidCam) ramenée à une saturation "
                    "naturelle ; garde = couleurs d'origine (défaut)")
    ap.add_argument("--clean-edges", default="true")
    ap.add_argument("--vert-interieur", default="doux", help="doux = retrait habituel sur les bords, lissé à l'intérieur ; "
                    "plein = partout (ancien comportement)")
    ap.add_argument("--bleu", default="garde", help="garde = vêtements bleus gardés bleus (défaut) ; ancien = bleu ramené "
                    "au rouge partout (réglage d'avant)")
    ap.add_argument("--contour", default="fin", help="fin = contour des cheveux fin et stable (défaut) ; ancien = découpe d'avant")
    ap.add_argument("--models", default=".")
    ap.add_argument("--out", required=True)
    ap.add_argument("--audio-out", default="")
    ap.add_argument("--preset", default="slow")
    ap.add_argument("--studio", default="", help="LxH (ex. 1920x1080) : vidéo VERTICALE posée en entier, à pleine hauteur, "
                    "sur le décor horizontal → vraie vidéo horizontale (jamais de flou sur les côtés)")
    ap.add_argument("--debug-frames", default="", help="dossier : enregistre quelques images avant/après")
    a = ap.parse_args()

    def num(txt, default):
        try:
            return float(str(txt).strip().replace(",", ".") or default)
        except ValueError:
            log("::warning::Valeur '%s' non comprise : %s utilisé." % (txt, default))
            return float(default)
    a.skin, a.eyes = num(a.skin, 60), num(a.eyes, 45)
    sans_vert = str(a.sans_vert).strip().lower() == "true"
    if sans_vert:
        R = G = B = 0
        EK, SIM, THR, HEX = "20", "0.1", "100", "000000"
        a.clean_edges = "false"
    else:
        if not a.key or not a.bg:
            ap.error("--key et --bg sont nécessaires (sauf avec --sans-vert true)")
        R, G, B, EK, SIM, THR, HEX = a.key.split(",")
    K = (float(R), float(G), float(B))
    W, H = a.w, a.h
    f_num, f_den = (a.fps.split("/") + ["1"])[:2]
    fps = float(f_num) / float(f_den)
    TM = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=mobius:desat=0,"
          "zscale=t=bt709:m=bt709:r=tv,format=yuv420p,") if a.hdr == "true" else ""

    cloth = None
    if a.clean_edges == "true":
        try:
            cloth = analyze_cloth(a.src, W, H, TM, float(EK), seg_model=os.path.join(a.models, "selfie_multiclass_256x256.tflite"))
        except Exception as e:
            log("::warning::Zone du tissu non mesurée (%s) : pas de nettoyage des bords." % str(e)[:150])
        if cloth is not None and a.debug_frames:
            os.makedirs(a.debug_frames, exist_ok=True)
            cv2.imwrite(os.path.join(a.debug_frames, "zone_tissu.png"), (cloth * 255).astype(np.uint8))

    t0 = time.time()
    tab = None if sans_vert else build_unmix_table(K, float(EK), float(THR))
    global TAB_BLEU
    if tab is not None and str(a.bleu).strip().lower() != "ancien":
        TAB_BLEU = build_unmix_table(K, float(EK), float(THR), bleu_borne=False)
        log("Couleurs : vêtements bleus gardés bleus (bleu borné seulement sur le contour)")
    if tab is not None:
        log("Table de dé-mélange prête (%.1f s)" % (time.time() - t0))

    seek = ["-ss", a.ss] if a.ss not in ("", "0", "0.0") else []
    dur = ["-t", a.len] if a.len else []
    in_args, vf0 = chunk_input(a.ss, a.len, a.fps, fps)
    fc_in = ("[0:v]" + vf0 + "%sscale=%d:%d,setsar=1,fps=%s,split=2[a][c];"
             "[a]format=yuva420p,chromakey=0x%s:%s:0.06,alphaextract,erosion,erosion,erosion,boxblur=1:1[mat];"
             "[c]format=rgba[cl];[cl][mat]alphamerge,format=rgba[o]") % (TM, W, H, a.fps, HEX, SIM)
    if sans_vert:
        # couleurs EXACTEMENT celles d'origine : conversion image <-> pixels avec la bonne matrice dans les deux sens
        mat = "bt709"
        if not TM:
            try:
                cs = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=color_space",
                                     "-of", "csv=p=0", a.src], capture_output=True, text=True, timeout=60).stdout.strip()
                mat = "bt601" if cs in ("bt470bg", "smpte170m", "bt601") else ("bt709" if cs in ("bt709", "") or max(W, H) >= 1000 else "bt601")
            except Exception:
                mat = "bt709"
        fc_in = ("[0:v]" + vf0 + "%sscale=%d:%d:flags=lanczos+accurate_rnd+full_chroma_int:in_color_matrix=%s,setsar=1,fps=%s,format=rgba[o]") % (
            TM, W, H, mat, a.fps)
        log("Sans fond vert : seuls les yeux sont retouchés, le reste de l'image est gardé tel quel (couleurs %s)" % mat)
    cmd_in = ["ffmpeg", "-v", "error", *in_args, "-i", a.src, "-filter_complex", fc_in, "-map", "[o]",
              "-f", "rawvideo", "-pix_fmt", "rgba", "-"]
    fc_out = ("[1:v]scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,setsar=1,noise=alls=3:allf=t[bg];"
              "[0:v]setsar=1[fg];[bg][fg]overlay=shortest=1:format=auto[out]") % (W, H, W, H)
    studio_ramp = None
    if a.studio and not sans_vert:
        # PLATEAU HORIZONTAL : toi (détouré) à pleine hauteur au centre du décor 16:9. Les bords de ton image verticale
        # sont fondus sur 4 % (un reste de mur ou de plafond ne fait jamais de cadre visible).
        SW, SH = [int(v) for v in a.studio.lower().split("x")]
        fw = int(round(W * SH / H / 2.0)) * 2
        e = max(4, int(W * 0.04))            # fondu des bords, appliqué sur ton image (voir boucle)
        rx = np.minimum(1.0, np.minimum(np.arange(W) + 0.5, W - np.arange(W) - 0.5) / e)
        ry = np.minimum(1.0, (np.arange(H) + 0.5) / e)
        studio_ramp = np.ascontiguousarray((np.outer(ry, rx) * 255.0 + 0.5).astype(np.uint8))
        fc_out = ("[1:v]scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,setsar=1,noise=alls=3:allf=t[bg];"
                  "[0:v]scale=%d:%d:flags=lanczos,setsar=1[fg];[bg][fg]overlay=x=%d:y=0:shortest=1:format=auto[out]") % (
            SW, SH, SW, SH, fw, SH, (SW - fw) // 2)
        log("Plateau horizontal : toi à pleine hauteur au centre du décor %dx%d (aucun flou)" % (SW, SH))
    cmd_out = ["ffmpeg", "-v", "error", "-y",
               "-f", "rawvideo", "-pix_fmt", "rgba", "-s", "%dx%d" % (W, H), "-framerate", a.fps, "-i", "-",
               "-framerate", a.fps, "-loop", "1", "-i", a.bg,
               "-filter_complex", fc_out, "-map", "[out]",
               "-c:v", "libx264", "-preset", a.preset, "-crf", "17", "-pix_fmt", "yuv420p", "-r", a.fps, "-fps_mode", "cfr",
               a.out]
    if sans_vert:   # aucune image de fond : l'image retouchée est encodée telle quelle, couleurs bt709 déclarées
        cmd_out = ["ffmpeg", "-v", "error", "-y",
                   "-f", "rawvideo", "-pix_fmt", "rgba", "-s", "%dx%d" % (W, H), "-framerate", a.fps, "-i", "-",
                   "-vf", "scale=flags=bicubic+accurate_rnd+full_chroma_int:out_color_matrix=bt709:out_range=tv,format=yuv420p",
                   "-c:v", "libx264", "-preset", a.preset, "-crf", "17", "-pix_fmt", "yuv420p", "-r", a.fps, "-fps_mode", "cfr",
                   "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
                   a.out]
    if a.audio_out:
        has_audio = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                                    "-of", "csv=p=0", a.src], capture_output=True, text=True).stdout.strip()
        if has_audio:
            subprocess.run(["ffmpeg", "-v", "error", "-y", *seek, *dur, "-i", a.src, "-map", "0:a:0", "-vn",
                            "-c:a", "pcm_s16le", *dur, a.audio_out], check=True)

    bt = Beauty(W, H, fps, max(0.0, min(a.skin, 150.0)) / 100.0, max(0.0, min(a.eyes, 100.0)) / 100.0,
                a.eye_color, a.clean_edges == "true", a.models)
    bt.set_cloth(cloth)
    bt.peau_douce = str(a.peau).strip().lower() == "douce"
    if bt.peau_douce:
        log("Peau : orange excessif adouci (teintes orangées très saturées seulement ; bleus, blancs, décor intacts)")
    if sans_vert:
        pass
    elif str(a.vert_interieur).strip().lower() != "plein":
        bt.smooth_key = (K, float(EK), float(THR))
        log("Retrait du vert : habituel sur les bords, lissé à l'intérieur (veste, chemise, barbe : même couleur, sans grain)")
    else:
        log("Retrait du vert : plein partout (ancien réglage)")
    if not sans_vert and str(a.contour).strip().lower() != "ancien":
        bt.soft_edge = SoftEdge(float(EK))
        decor = None
        try:
            im = cv2.cvtColor(cv2.imread(a.bg), cv2.COLOR_BGR2RGB)
            TW, TH = (SW, SH) if studio_ramp is not None else (W, H)
            k_ = max(TW / im.shape[1], TH / im.shape[0])
            im = cv2.resize(im, (max(TW, int(round(im.shape[1] * k_))), max(TH, int(round(im.shape[0] * k_)))), interpolation=cv2.INTER_AREA)
            oy, ox = (im.shape[0] - TH) // 2, (im.shape[1] - TW) // 2
            im = im[oy:oy + TH, ox:ox + TW]
            if studio_ramp is not None:
                im = cv2.resize(im[:, (SW - fw) // 2:(SW - fw) // 2 + fw], (W, H))
            decor = np.ascontiguousarray(im)
        except Exception as e:
            log("::warning::Lumière du décor non lue (%s)" % str(e)[:100])
        bt.bord = BordNaturel(W, H, decor)
        log("Contour : fin et stable, sans marches ni liseré, lumière du décor sur les bords")
    elif not sans_vert:
        log("Contour : découpe d'avant")
    if not sans_vert:
        log("Nettoyage des bords hors du tissu vert : %s" % ("oui" if bt.cloth is not None else "non (tissu sur toute l'image)"))
    garde_opaque = (os.environ.get("GARDE_OPAQUE") or "oui").strip().lower() != "non"
    if tab is not None and garde_opaque:
        log("Découpe : tout ce qui n'est pas vert reste opaque (chemise bleu ciel, tissus clairs jamais transparents)")
    pin = subprocess.Popen(cmd_in, stdout=subprocess.PIPE)
    pout = subprocess.Popen(cmd_out, stdin=subprocess.PIPE)
    fsize = W * H * 4
    n = 0
    n_max = int(math.floor(float(a.len) * fps + 0.5)) if a.len else None    # nombre exact d'images du morceau
    dbg = a.debug_frames
    if dbg:
        os.makedirs(dbg, exist_ok=True)
    t1 = time.time()
    try:
        while True:
            if n_max is not None and n >= n_max:
                break
            buf = pin.stdout.read(fsize)
            if len(buf) < fsize:
                break
            fr = np.frombuffer(buf, np.uint8).reshape(H, W, 4)
            if tab is not None and garde_opaque:
                fr = opaque_non_vert(fr)
            try:
                res = bt.process(fr, n, tab)
            except Exception as e:                                      # une image difficile ne bloque jamais la vidéo
                if n < 3 or n % 500 == 0:
                    log("::warning::Image %d non retouchée (%s)" % (n, str(e)[:150]))
                res = fr.copy() if tab is None else apply_unmix(tab, fr)
            if studio_ramp is not None:
                res = np.ascontiguousarray(res)
                res[..., 3] = cv2.multiply(res[..., 3], studio_ramp, scale=1.0 / 255.0)
            pout.stdin.write(np.ascontiguousarray(res).tobytes())
            if dbg and n % max(1, int(round(fps * 2))) == 0:
                cv2.imwrite(os.path.join(dbg, "f%05d_avant.jpg" % n), cv2.cvtColor(fr[..., :3], cv2.COLOR_RGB2BGR))
                cv2.imwrite(os.path.join(dbg, "f%05d_apres.jpg" % n), cv2.cvtColor(res[..., :3], cv2.COLOR_RGB2BGR))
            n += 1
            if n % 300 == 0:
                el = time.time() - t1
                log("  %d images (%.1f i/s)" % (n, n / max(el, 1e-6)))
    finally:
        pout.stdin.close()
        rc_out = pout.wait()
        pin.stdout.close()
        rc_in = pin.wait()
    st = bt.stats
    log("Beauté : %d images en %.0f s | visage détecté sur %d (%.0f %%) | segmentation peau sur %d (%.0f %%)" % (
        n, time.time() - t1, st["faces"], 100.0 * st["faces"] / max(n, 1), st["seg"], 100.0 * st["seg"] / max((n + 1) // 2, 1)))
    if n > 20 and a.eyes > 0 and st["faces"] < 0.2 * n:
        log("::warning::Visage détecté sur moins de 20 %% des images : les yeux restent naturels sur le reste.")
    if rc_out != 0 or n == 0:
        log("::error::Encodage vidéo en échec (code %s, %d images)" % (rc_out, n))
        sys.stdout.flush()
        os._exit(1)
    sys.stdout.flush()
    os._exit(0)                                                         # évite un message inoffensif de MediaPipe à la fermeture


if __name__ == "__main__":
    main()
