#!/usr/bin/env python3
"""Décors « comme filmés » (30/12/2026). Une photo nette de bord à bord, vue du sol au plafond, derrière un visage filmé de près
sonne faux : une vraie caméra verrait une partie de la pièce, à hauteur des épaules, floue et un peu plus sombre que toi.
Ici : cadrage resserré (ni tapis ni plafond), flou d'OBJECTIF (disque, en lumière linéaire : les lampes font de vrais ronds, pas
un flou gaussien), un ton plus sombre et moins saturé, léger vignettage. À relancer seulement si un décor change :
    python3 scripts/decor_realiste.py        (lit input/originaux/, écrit input/)"""
import os
import cv2
import numpy as np

ICI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "input")
#        fichier                               x0    y0    part gardée  flou (‰ du grand côté)  lumière  couleur
DECORS = {"background-bibliotheque":          (0.13, 0.00, 0.76, 4.4, 0.84, 0.92),
          "background-bibliotheque-vertical": (0.10, 0.16, 0.68, 4.4, 0.86, 0.92),
          "background":                       (0.06, 0.02, 0.86, 4.2, 0.95, 0.90),
          }   # background-vertical.jpg : déjà cadré et adouci, laissé tel quel


def objectif(im, r):
    """Flou d'objectif : disque à bord doux, calculé en lumière linéaire."""
    n = int(np.ceil(r)) + 1
    y, x = np.mgrid[-n:n + 1, -n:n + 1].astype(np.float32)
    k = np.clip(r + 0.5 - np.hypot(x, y), 0, 1)
    return cv2.filter2D(im, -1, k / k.sum(), borderType=cv2.BORDER_REFLECT)


def faire(nom):
    x0, y0, part, flou, lum, sat = DECORS[nom]
    src = cv2.imread(os.path.join(ICI, "originaux", nom + ".jpg"))
    H, W = src.shape[:2]
    a = src[int(y0 * H):int((y0 + part) * H), int(x0 * W):int((x0 + part) * W)]
    a = cv2.resize(a, (W, H), interpolation=cv2.INTER_CUBIC).astype(np.float32) / 255.0
    lin = np.clip(a, 0, 1) ** 2.2
    lin = objectif(lin, flou * max(W, H) / 1000.0)
    g = lin @ np.array([0.0722, 0.7152, 0.2126], np.float32)
    lin = (g[..., None] + (lin - g[..., None]) * sat) * lum ** 2.2
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    d = np.hypot((xx / W - 0.5) * 1.1, (yy / H - 0.45) * 1.1)
    lin *= (1.0 - 0.30 * np.clip((d - 0.30) / 0.45, 0, 1) ** 1.5)[..., None]
    out = np.clip(lin, 0, 1) ** (1 / 2.2) * 255.0
    out += np.random.default_rng(3).normal(0, 0.8, out.shape)              # pas de paliers dans les dégradés
    cv2.imwrite(os.path.join(ICI, nom + ".jpg"), np.clip(out + 0.5, 0, 255).astype(np.uint8), [cv2.IMWRITE_JPEG_QUALITY, 94])


if __name__ == "__main__":
    for n in DECORS:
        faire(n)
