#!/usr/bin/env python3
"""ROTATION DES DÉCORS (fond vert) : une vidéo = un décor, la vidéo suivante prend l'autre.

usage : rotation_fond.py <clé de la vidéo> [décor imposé : day | bibliotheque | auto]   → écrit le décor sur la sortie standard

- Même clé (même vidéo relancée, horizontale + verticale, Shorts et Premières d'un même live) → TOUJOURS le même décor.
- Nouvelle clé → l'autre décor que celui de la dernière vidéo, tous workflows confondus (la mémoire des deux dépôts est lue).
- Mémoire : fichier fonds.json, branche « etat-fonds » du dépôt (jamais dans les releases ni sur main ; recréée si effacée).
- Mémoire illisible ou non enregistrée → décor calculé à partir de la clé : même vidéo, même décor. Jamais bloquant.
Même fichier dans vdo-BACKGROUND-replace-GREEN- et Push-overlay."""
import base64
import hashlib
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request

DECORS = ("day", "bibliotheque")
DEPOTS = ("vdo-BACKGROUND-replace-GREEN-", "Push-overlay")
BRANCHE, FICHIER, GARDES = "etat-fonds", "fonds.json", 200


def log(m):
    print(m, file=sys.stderr)


def api(chemin, corps=None, methode=None):
    h = {"Accept": "application/vnd.github+json", "User-Agent": "rotation-fond"}
    jeton = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if jeton:
        h["Authorization"] = "Bearer " + jeton
    r = urllib.request.Request("https://api.github.com/" + chemin, headers=h, method=methode,
                               data=json.dumps(corps).encode() if corps is not None else None)
    with urllib.request.urlopen(r, timeout=30) as f:
        return json.loads(f.read() or b"{}")


def lire(depot):
    """(choix enregistrés, sha du fichier) ; ([], None) si rien n'existe encore. Autre erreur : exception."""
    try:
        j = api(f"repos/{depot}/contents/{FICHIER}?ref={BRANCHE}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return [], None
        raise
    try:
        c = json.loads(base64.b64decode(j.get("content") or ""))["choix"]
        return [x for x in c if isinstance(x, dict) and x.get("cle") and x.get("fond") in DECORS], j["sha"]
    except (ValueError, KeyError, TypeError):
        return [], j.get("sha")                      # fichier abîmé : on repart de zéro


def ecrire(depot, choix, sha):
    corps = {"message": f"Décor : {choix[-1]['fond']}", "branch": BRANCHE,
             "content": base64.b64encode(json.dumps({"choix": choix[-GARDES:]}, ensure_ascii=False, indent=1).encode()).decode()}
    if sha:
        corps["sha"] = sha
    try:
        api(f"repos/{depot}/contents/{FICHIER}", corps, "PUT")
    except urllib.error.HTTPError as e:
        if e.code != 404 or sha:
            raise
        base = api(f"repos/{depot}")["default_branch"]                       # première fois : créer la branche
        api(f"repos/{depot}/git/refs", {"ref": f"refs/heads/{BRANCHE}",
                                        "sha": api(f"repos/{depot}/git/ref/heads/{base}")["object"]["sha"]}, "POST")
        api(f"repos/{depot}/contents/{FICHIER}", corps, "PUT")


def decider(cle, choix, impose="auto"):
    """(décor, déjà connu ?) à partir des choix des deux dépôts."""
    if impose in DECORS:
        return impose, False
    ordre = sorted(choix, key=lambda x: float(x.get("t") or 0))
    deja = [x for x in ordre if x["cle"] == cle]
    if deja:
        return deja[-1]["fond"], True
    if not ordre:
        return DECORS[1], False                      # toute première fois : le nouveau décor
    return DECORS[1 - DECORS.index(ordre[-1]["fond"])], False


def secours(cle):
    return DECORS[int(hashlib.sha256(cle.encode()).hexdigest(), 16) % 2]


def choisir(cle, impose="auto", noter=True):
    moi = os.environ.get("GITHUB_REPOSITORY") or ""
    proprio = os.environ.get("OWNER") or moi.split("/")[0] or "MaxMcNeil"
    fond = None
    for essai in range(8):
        try:
            tout, sha, miens = [], None, []
            for d in dict.fromkeys([moi] * bool(moi) + [f"{proprio}/{d}" for d in DEPOTS]):
                try:
                    c, s = lire(d)
                except Exception:
                    if d == moi:
                        raise
                    c, s = [], None                  # l'autre dépôt injoignable : on fait avec le nôtre
                tout += c
                if d == moi:
                    miens, sha = c, s
            fond, connu = decider(cle, tout, impose)
            if connu or not noter or not moi:
                return fond
            ecrire(moi, miens + [{"cle": cle, "fond": fond, "t": time.time()}], sha)
            return fond
        except urllib.error.HTTPError as e:
            if e.code in (409, 422):                 # un autre lancement vient d'écrire : on relit et on redécide
                time.sleep(0.5 + random.random() * 2 * (essai + 1))
                continue
            log(f"::warning title=Décor::mémoire de la rotation inaccessible (HTTP {e.code})")
            break
        except Exception as e:  # noqa: BLE001 - jamais bloquant
            log(f"rotation du décor, essai {essai + 1} : {str(e)[:120]}")
            if essai >= 3:
                break
            time.sleep(2 * (essai + 1))
    return impose if impose in DECORS else secours(cle)


if __name__ == "__main__":
    cle = (sys.argv[1] if len(sys.argv) > 1 else "").strip() or os.environ.get("GITHUB_RUN_ID", "inconnue")
    impose = (sys.argv[2] if len(sys.argv) > 2 else "auto").strip()
    f = choisir(cle, impose, noter=os.environ.get("ROTATION_NOTER", "oui") != "non")
    log(f"Décor de cette vidéo : {f}  (clé {cle})")
    print(f)
