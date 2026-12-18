#!/usr/bin/env python3
"""
Hexagone Flux — préparation des prévisions AROME + ARPEGE (Météo-France, API officielles).

Pourquoi ce script : les API AROME/ARPEGE donnent des GRILLES (un paramètre, une échéance par appel),
pas une prévision « pour un point ». On les télécharge ici, hors du site, on les ramène sur une grille
de 0,05° (≈ 5 km) découpée en tuiles de 1° écrites en fichiers, que le workflow publie sur un site
Cloudflare Pages dédié. La Function /api/meteo
lit ensuite une seule tuile : plus aucun appel Météo-France, ni coordonnée de visiteur envoyée, à chaque visite.

Échéances (heure UTC absolue) :
  AROME  : +0 à +24 h toutes les heures, puis +27 à +48 h toutes les 3 h
  ARPEGE : toutes les 3 h, de la fin d'AROME jusqu'à +96 h de son propre run

Secrets / variables d'environnement :
  MF_KEY_AROME, MF_KEY_ARPEGE              clés API du portail, une par API (en-tête « apikey »)
  MF_API_KEY                               (optionnel) clé unique de repli si le portail en donne une pour toutes les API
  PREVI_URL                                adresse du site des tuiles (pour savoir si le run est déjà publié)
  HEURES_RUN                               (optionnel) heures UTC des runs publiés, défaut « 0,6,12,18 »
  AROME_SERVICE, ARPEGE_SERVICE            (optionnel) identifiant du service WCS si le nom change

AROME prévision immédiate (pluie toutes les 15 min, 0 à 6 h) : python previ.py --pi --out site-pi
  (clé MF_KEY_AROMEPI, adresse du site des tuiles PI_URL, service AROMEPI_SERVICE si le nom change)

Modes :
  python previ.py --discover               liste les couvertures disponibles (à lancer en premier)
  python previ.py --sonde                  un appel par modèle : vérifie clé, format GeoTIFF et valeurs (à lancer avant le run complet)
  python previ.py --out dossier            dossier des tuiles (défaut « site »)
  python previ.py --selftest               test complet hors-ligne avec de fausses données
  python previ.py                          exécution normale (s'arrête vite s'il n'y a pas de nouveau run)
"""
import argparse, io, json, os, re, struct, sys, time
from datetime import datetime, timedelta, timezone

import numpy as np
import requests
import tifffile

BASE = "https://public-api.meteofrance.fr/public"
MODELES = {
    "arome": {"chemin": "arome/1.0", "service": os.environ.get("AROME_SERVICE", "MF-NWP-HIGHRES-AROME-0025-FRANCE-WCS"), "periode": "PT1H"},
    # prévision immédiate : 0 à 6 h par pas de 15 min, un run par heure (voir --pi)
    "aromepi": {"chemin": "aromepi/1.0", "service": os.environ.get("AROMEPI_SERVICE", "MF-NWP-HIGHRES-AROMEPI-001-FRANCE-WCS"), "periode": "PT15M"},
    "arpege": {"chemin": "arpege/1.0", "service": os.environ.get("ARPEGE_SERVICE", "MF-NWP-GLOBAL-ARPEGE-005-EURAT-WCS"), "periode": "PT3H"},
}

PRINCIPAUX = ("arome", "arpege")   # run normal ; « aromepi » n'est utilisé qu'avec --pi
PI_PARAMS = ("rain",)              # pluie à 15 min seulement (mm/h)

# Grille de sortie : nœuds tous les 0,05° ; tuiles de 1° × 1° (20 × 20 points)
STEP, N = 0.05, 20
LAT_MIN, LAT_MAX, LON_MIN, LON_MAX = 41, 52, -6, 10
LATS = LAT_MIN + STEP * np.arange((LAT_MAX - LAT_MIN) * N)
LONS = LON_MIN + STEP * np.arange((LON_MAX - LON_MIN) * N)
BBOX = (40.9, 52.1, -6.1, 10.1)  # lat min/max, lon min/max (avec marge)

# clé → préfixes de couverture possibles (le premier présent est retenu), hauteur, décimales
PARAMS = {
    "t":    {"pref": ["TEMPERATURE__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND"], "h": 2, "dec": 1},
    "rh":   {"pref": ["RELATIVE_HUMIDITY__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND"], "h": 2, "dec": 0},
    "ws":   {"pref": ["WIND_SPEED__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND"], "h": 10, "dec": 0},
    "u":    {"pref": ["U_COMPONENT_OF_WIND__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND"], "h": 10, "dec": 1, "interne": True},
    "v":    {"pref": ["V_COMPONENT_OF_WIND__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND"], "h": 10, "dec": 1, "interne": True},
    "wd":   {"pref": [], "h": 10, "dec": 0},  # calculée depuis u et v (aucune couverture WIND_DIRECTION)
    # rafale maximale sur la période du modèle (1 h AROME, 3 h ARPEGE) ; repli : rafale instantanée
    "gust": {"pref": ["WIND_SPEED_GUST_MAX__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND", "WIND_SPEED_MAXIMUM_GUST__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND",
                      "WIND_SPEED_GUST__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND"], "h": 10, "dec": 0, "periode": True},
    "rain": {"pref": ["TOTAL_PRECIPITATION__GROUND_OR_WATER_SURFACE"], "h": None, "dec": 2, "cumul": True},
    "cc":   {"pref": ["TOTAL_CLOUD_COVER__GROUND_OR_WATER_SURFACE"], "h": None, "dec": 0},
    "p":    {"pref": ["PRESSURE__MEAN_SEA_LEVEL"], "h": None, "dec": 1},
}
MANQUANT = -32768  # valeur « absente » dans les tuiles binaires (entiers 16 bits)
HEURES_RUN = {int(h) for h in os.environ.get("HEURES_RUN", "0,6,12,18").split(",")}
RE_ID = re.compile(r"^(.+?)___(\d{4}-\d\d-\d\dT\d\d\.\d\d\.\d\dZ)(?:_(P\w+))?$")
def cle_api(url):
    """Clé du portail pour l'API appelée (une clé par API ; MF_API_KEY en repli)."""
    if "/aromepi/" in url:
        return os.environ.get("MF_KEY_AROMEPI") or os.environ.get("MF_API_KEY", "")
    if "/arome/" in url:
        return os.environ.get("MF_KEY_AROME") or os.environ.get("MF_API_KEY", "")
    if "/arpege/" in url:
        return os.environ.get("MF_KEY_ARPEGE") or os.environ.get("MF_API_KEY", "")
    return os.environ.get("MF_API_KEY", "")


FAUX = False
_dernier = [0.0]
_diag = [0]
_DEBUT = time.time()
BUDGET_S = int(os.environ.get("BUDGET_MIN", "50")) * 60   # au-delà on arrête proprement (le workflow coupe à 55 min)
MAX_ECHECS = 6          # appels perdus tolérés avant de garder l'ancienne publication
ESSAIS = 4


class Abandon(Exception):
    """Météo-France trop instable : on ne publie rien, le prochain passage réessaiera."""


def avertir(msg):
    print(f"::warning::{msg}")   # visible dans GitHub sans mettre le passage en échec


# ── réseau ────────────────────────────────────────────────────────────
def get(url, params):
    """GET limité à ≈ 40 req/min (le portail coupe la connexion au-delà), reprise sur 429 et coupures réseau."""
    if FAUX:
        return faux_get(url, params)
    for essai in range(ESSAIS):
        if time.time() - _DEBUT > BUDGET_S:
            raise Abandon("temps maximum atteint")
        attente = 1.5 - (time.time() - _dernier[0])
        if attente > 0:
            time.sleep(attente)
        _dernier[0] = time.time()
        try:
            r = requests.get(url, params=params, headers={"apikey": cle_api(url), "accept": "*/*"}, timeout=90)
        except (requests.ConnectionError, requests.Timeout) as e:
            print(f"  ! coupure réseau (essai {essai + 1}/{ESSAIS}), pause {15 * (essai + 1)} s : {type(e).__name__}")
            time.sleep(15 * (essai + 1))
            continue
        # 500 et « backend error » (même en 404) sont des pannes passagères : on réessaie
        if r.status_code == 429 or r.status_code >= 500 or (r.status_code == 404 and "backend error" in r.text):
            print(f"  ! HTTP {r.status_code} de Météo-France (essai {essai + 1}/{ESSAIS})")
            time.sleep(15 * (essai + 1))
            continue
        if r.status_code in (400, 404):
            if "GetCoverage" in url and _diag[0] < 5:
                _diag[0] += 1
                print(f"  ! refus HTTP {r.status_code} — {url.split('/wcs/')[-1]} {[v for k, v in params if k in ('coverageid', 'subset')]} : {r.text[:300]!r}")
            return None
        r.raise_for_status()
        return r.content
    raise RuntimeError("Météo-France ne répond pas : " + url.split("/wcs/")[-1])


def url_wcs(m, action):
    d = MODELES[m]
    return f"{BASE}/{d['chemin']}/wcs/{d['service']}/{action}"


def couvertures(m):
    xml = get(url_wcs(m, "GetCapabilities"), [("service", "WCS"), ("version", "2.0.1"), ("language", "eng")])
    if not xml:
        raise RuntimeError(f"GetCapabilities vide pour {m} : service {MODELES[m]['service']} incorrect ?")
    out = []
    for cid in re.findall(r"CoverageId>([^<]+)<", xml.decode("utf-8", "replace")):
        mo = RE_ID.match(cid.strip())
        if mo:
            out.append((mo.group(1), mo.group(2), mo.group(3), cid.strip()))
    return out


def iso_ref(ref):  # 2026-10-25T09.00.00Z → datetime
    return datetime.strptime(ref, "%Y-%m-%dT%H.%M.%SZ").replace(tzinfo=timezone.utc)


def duree_h(periode):
    """« PT15M » → 0,25 ; « PT1H » → 1 ; « PT3H » → 3 (durée en heures)."""
    mo = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?$", periode or "")
    h = (int(mo.group(1) or 0) + int(mo.group(2) or 0) / 60) if mo else 0
    return h or 1.0


def derniere_ref(couv):
    # on ne publie que les runs des heures HEURES_RUN (limite les déploiements Pages)
    refs = sorted({r for n, r, _, _ in couv if n in PARAMS["t"]["pref"] and iso_ref(r).hour in HEURES_RUN})
    return refs[-1] if refs else None


def choisir(couv, cle, ref, modele):
    """Identifiant de couverture pour (cle, ref), ou None. Les paramètres cumulés / « max sur période » exigent la période du modèle."""
    p = PARAMS[cle]
    for pref in p["pref"]:
        c = [x for x in couv if x[0] == pref and x[1] == ref]
        if not c:
            continue
        if {x[2] for x in c} != {None}:  # la couverture existe par période (PT1H, PT3H, P1D…)
            voulue = MODELES[modele]["periode"]
            c = [x for x in c if x[2] == voulue]
            if not c:
                continue
        return c[0][3]
    return None


# ── lecture d'une grille GeoTIFF ──────────────────────────────────────
def lire_tiff(octets):
    with tifffile.TiffFile(io.BytesIO(octets)) as tf:
        page = tf.pages[0]
        a = page.asarray().astype("float64")
        if a.ndim == 3:
            a = a[..., 0] if a.shape[-1] <= 4 else a[0]
        sc, tp = page.tags.get(33550), page.tags.get(33922)
        if sc is None or tp is None:
            raise ValueError("GeoTIFF sans géoréférencement (tags 33550/33922)")
        sx, sy = float(sc.value[0]), float(sc.value[1])
        x0, y0 = float(tp.value[3]), float(tp.value[4])
        nd = page.tags.get(42113)
        if nd is not None:
            try:
                a[a == float(str(nd.value).strip("\x00"))] = np.nan
            except ValueError:
                pass
    a[np.abs(a) > 1e15] = np.nan
    return a, x0, y0, sx, sy


def echantillonner(a, x0, y0, sx, sy):
    h, w = a.shape
    ii = np.rint((y0 - LATS) / sy).astype(int)
    jj = np.rint((LONS - x0) / sx).astype(int)
    sub = a[np.clip(ii, 0, h - 1)][:, np.clip(jj, 0, w - 1)].astype("float32")
    sub[(ii < 0) | (ii >= h), :] = np.nan
    sub[:, (jj < 0) | (jj >= w)] = np.nan
    return sub


def telecharger(modele, cid, cle, valide):
    p = PARAMS[cle]
    params = [("service", "WCS"), ("version", "2.0.1"), ("coverageid", cid),
              ("subset", f"time({valide.strftime('%Y-%m-%dT%H:%M:%SZ')})"),
              ("subset", f"lat({BBOX[0]},{BBOX[1]})"), ("subset", f"long({BBOX[2]},{BBOX[3]})"),
              ("format", "image/tiff")]
    if p["h"] is not None:
        params.insert(4, ("subset", f"height({p['h']})"))
    return get(url_wcs(modele, "GetCoverage"), params)


def grille(modele, cid, cle, valide):
    brut = telecharger(modele, cid, cle, valide)
    if brut is None:
        return None
    g = echantillonner(*lire_tiff(brut))
    if PARAMS[cle].get("cumul"):
        mo = RE_ID.match(cid)
        g = g / duree_h(mo.group(3) if mo else MODELES[modele]["periode"])  # mm sur la période → mm/h
    return g


def direction_vent(u, v):
    """Direction d'où vient le vent, en degrés (convention météo) à partir des composantes U (est) et V (nord)."""
    return (270.0 - np.degrees(np.arctan2(v, u))) % 360.0


def sonde(couv):
    """Un seul appel par modèle : vérifie clé, format, géoréférencement et valeur à Perpignan. À lancer avant un run complet."""
    for modele in couv:
        ref = derniere_ref(couv[modele])
        valide = iso_ref(ref) + timedelta(hours=3)
        print(f"\n== sonde {modele} : run {ref}, échéance {valide:%d/%m %Hh} UTC")
        for cle in ("t", "rain", "gust", "u"):
            cid = choisir(couv[modele], cle, ref, modele)
            print(f"  [{cle}] couverture : {cid}")
            if not cid:
                continue
            brut = telecharger(modele, cid, cle, valide)
            if brut is None:
                print("      refusé (voir le message « refus HTTP » ci-dessus)")
                continue
            try:
                a, x0, y0, sx, sy = lire_tiff(brut)
            except Exception as e:  # noqa: BLE001
                print(f"      réponse non lisible comme GeoTIFF : {e} ; début = {brut[:80]!r}")
                continue
            g = echantillonner(a, x0, y0, sx, sy)
            i, j = int(round((42.7 - LAT_MIN) / STEP)), int(round((2.9 - LON_MIN) / STEP))
            print(f"      OK {len(brut) // 1024} Ko, grille {a.shape}, origine ({x0:.3f}, {y0:.3f}), pas ({sx:.4f}, {sy:.4f}), "
                  f"min {np.nanmin(a):.2f} max {np.nanmax(a):.2f}, valeur à Perpignan : {g[i, j]:.2f}")


def convertir(cle, g):
    if cle == "t" and np.nanmean(g) > 150:
        g = g - 273.15
    if cle == "p" and np.nanmean(g) > 2000:
        g = g / 100.0
    if cle in ("ws", "gust"):
        g = g * 3.6
    return g


# ── échéances ─────────────────────────────────────────────────────────
def echeances_arome(ref_a):
    d = iso_ref(ref_a)
    return [d + timedelta(hours=h) for h in list(range(0, 25)) + list(range(27, 49, 3))]


def echeances_arpege(ref_p, apres):
    """Échéances ARPEGE (toutes les 3 h, jusqu'à +96 h) postérieures à `apres` (dernière échéance AROME obtenue)."""
    d = iso_ref(ref_p)
    out = []
    for h in range(0, 97, 3):
        t = d + timedelta(hours=h)
        if apres is None or t > apres:
            out.append(t)
    return out


# ── tuiles ────────────────────────────────────────────────────────────
# Format binaire (lu par la Function sans JSON.parse, pour rester sous la limite de CPU gratuite) :
#   "HFP1" | uint32 LE = taille de l'en-tête | en-tête JSON (UTF-8) | Int16 LE [paramètre][échéance][point 20×20]
#   valeur réelle = entier / 10^décimales ; -32768 = absent
def cle_tuile(la0, lo0):
    return f"t_{la0}_{'m' + str(-lo0) if lo0 < 0 else lo0}"


def construire(series, temps, refs):
    cles = [c for c in PARAMS if c in series]
    cube = {c: np.stack([series[c].get(t, np.full((len(LATS), len(LONS)), np.nan, "float32")) for t in temps]) for c in cles}
    gen = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    for la0 in range(LAT_MIN, LAT_MAX):
        for lo0 in range(LON_MIN, LON_MAX):
            i0, j0 = (la0 - LAT_MIN) * N, (lo0 - LON_MIN) * N
            blocs = []
            for c in cles:
                blk = cube[c][:, i0:i0 + N, j0:j0 + N].reshape(len(temps), N * N).astype("float64")
                x = np.clip(np.rint(np.nan_to_num(blk) * 10 ** PARAMS[c]["dec"]), -32767, 32767)
                x[np.isnan(blk)] = MANQUANT
                blocs.append(x.astype("<i2"))
            entete = json.dumps({"v": 2, "step": STEP, "n": N, "lat0": la0, "lon0": lo0, "gen": gen, "ref": refs,
                                 "times": [t.strftime("%Y-%m-%dT%H:%MZ") for t in temps], "params": cles,
                                 "dec": {c: PARAMS[c]["dec"] for c in cles}}, separators=(",", ":")).encode()
            yield cle_tuile(la0, lo0), b"HFP1" + struct.pack("<I", len(entete)) + entete + np.stack(blocs).tobytes()


# ── publication : fichiers statiques (déployés ensuite sur Cloudflare Pages par le workflow) ──
def lire_meta(out):
    """meta du dernier run publié : sur le site en ligne (PREVI_URL), sinon dans le dossier local."""
    try:
        url = os.environ.get("PREVI_URL", "").rstrip("/")
        if url:
            r = requests.get(url + "/meta", timeout=60)
            return r.json() if r.status_code == 200 else {}
        return json.load(open(os.path.join(out, "meta")))
    except Exception:
        return {}


def ecrire_lot(out, paires):
    """paires : [(nom, octets)], un fichier par tuile."""
    os.makedirs(out, exist_ok=True)
    for k, v in paires:
        with open(os.path.join(out, k), "wb") as f:
            f.write(v)


# ── programme principal ───────────────────────────────────────────────
def principal(args):
    if not FAUX:
        for m in (("aromepi",) if args.pi else PRINCIPAUX):
            if not cle_api(url_wcs(m, "")):
                sys.exit(f"Clé API manquante pour {m} : définir MF_KEY_{m.upper()} (ou MF_API_KEY)")
    if args.pi:
        return principal_pi(args)
    couv = {m: couvertures(m) for m in PRINCIPAUX}
    if args.discover:
        for m, c in couv.items():
            ref = derniere_ref(c)
            print(f"\n== {m} ({MODELES[m]['service']}) — dernier run : {ref} — {len(c)} couvertures")
            for n in sorted({(n, p) for n, r, p, _ in c if r == ref}):
                print("  ", n[0], n[1] or "")
        return 0
    if args.sonde:
        sonde(couv)
        return 0
    refs = {m: derniere_ref(couv[m]) for m in PRINCIPAUX}
    if not refs["arome"] and not refs["arpege"]:
        print("Aucun run aux heures publiées (HEURES_RUN) : rien à faire.")
        return 0
    # ARPEGE sort ~1 h après AROME : on attend les deux du même cycle (sinon 2 déploiements par cycle),
    # sauf si le run AROME a plus de 6 h.
    if refs["arome"] and refs["arpege"] and not args.force:
        ra, rp = iso_ref(refs["arome"]), iso_ref(refs["arpege"])
        if rp < ra and datetime.now(timezone.utc) - ra < timedelta(hours=6):
            print("ARPEGE du même cycle pas encore disponible : on attend le prochain passage.", refs)
            return 0
    meta = lire_meta(args.out)
    if meta.get("ref") == refs and meta.get("complet", True) and not args.force:
        print("Aucun nouveau run, rien à faire.", refs)
        return 0
    print("Runs retenus :", refs)

    series = {c: {} for c in PARAMS}
    temps_ok = set()
    echecs = []

    def recuperer(modele, valide):
        ok = False
        for cle in PARAMS:
            cid = choisir(couv[modele], cle, refs[modele], modele)
            if not cid:
                continue
            try:
                g = grille(modele, cid, cle, valide)
            except Abandon:
                raise
            except Exception as e:  # noqa: BLE001 — un appel perdu ne doit pas tout arrêter
                echecs.append(f"{modele} {cle} {valide:%d/%m %H}h")
                print(f"  ! perdu : {echecs[-1]} ({e})")
                if len(echecs) > MAX_ECHECS:
                    raise Abandon(f"{len(echecs)} appels perdus")
                continue
            if g is None:
                continue
            series[cle][valide] = convertir(cle, g)
            if cle == "t":
                temps_ok.add(valide)
                ok = True
        print(f"  {modele} {valide:%d/%m %H}h {'ok' if ok else 'absent'}")
        return ok

    derniere_arome = None
    try:
        if refs["arome"]:
            for valide in echeances_arome(refs["arome"]):
                if recuperer("arome", valide):
                    derniere_arome = valide
        if refs["arpege"]:
            for valide in echeances_arpege(refs["arpege"], derniere_arome):
                recuperer("arpege", valide)
    except Abandon as e:
        # temps ou pannes : on publie ce qu'on a (au moins 20 échéances) plutôt que de laisser les tuiles vieillir
        if len(temps_ok) < 20:
            raise
        echecs.append(str(e))
        avertir(f"Arrêt anticipé ({e}) : publication partielle de {len(temps_ok)} échéances.")

    if len(temps_ok) < 10:
        avertir("Trop peu d'échéances récupérées : rien n'est publié.")
        return 0
    for t in set(series["u"]) & set(series["v"]):  # direction du vent depuis U et V
        series["wd"][t] = direction_vent(series["u"][t], series["v"][t]).astype("float32")
    series = {c: s_ for c, s_ in series.items() if s_ and not PARAMS[c].get("interne")}
    temps = sorted(temps_ok)
    paires = list(construire(series, temps, refs))
    ecrire_lot(args.out, paires)
    meta = {"ref": refs, "gen": datetime.now(timezone.utc).isoformat(), "echeances": len(temps), "params": sorted(series), "complet": not echecs}
    if echecs:
        avertir(f"Publication avec {len(echecs)} valeur(s) manquante(s), nouvel essai au prochain passage.")
    # 404.html évite que Pages réponde une page par défaut pour une tuile absente
    ecrire_lot(args.out, [("meta", json.dumps(meta).encode()), ("404.html", b"absent")])
    print(f"{len(paires)} tuiles préparées, {len(temps)} échéances, paramètres : {sorted(series)}")
    return 0


# ── AROME prévision immédiate : tuiles « pluie 15 min » publiées sur un site Pages séparé ──────────
# Site séparé (PI_URL) : un déploiement Pages remplace tout le site, il ne faut pas effacer les tuiles AROME/ARPEGE.
def derniere_ref_pi(couv):
    refs = sorted({r for n, r, _, _ in couv if n in PARAMS["rain"]["pref"]})
    return refs[-1] if refs else None


def principal_pi(args):
    couv = couvertures("aromepi")
    if args.discover:
        ref = derniere_ref_pi(couv)
        print(f"\n== aromepi ({MODELES['aromepi']['service']}) — dernier run : {ref} — {len(couv)} couvertures")
        for n in sorted({(n, p) for n, r, p, _ in couv if r == ref}):
            print("  ", n[0], n[1] or "")
        return 0
    ref = derniere_ref_pi(couv)
    if not ref:
        avertir("AROME-PI : aucune couverture de pluie trouvée (voir --discover).")
        return 0
    if args.sonde:
        cid = choisir(couv, "rain", ref, "aromepi")
        valide = iso_ref(ref) + timedelta(minutes=60)
        print(f"== sonde aromepi : run {ref}, couverture {cid}")
        brut = telecharger("aromepi", cid, "rain", valide) if cid else None
        if brut is None:
            print("  refusé ou absent")
            return 0
        a, x0, y0, sx, sy = lire_tiff(brut)
        g = echantillonner(a, x0, y0, sx, sy)
        i, j = int(round((42.7 - LAT_MIN) / STEP)), int(round((2.9 - LON_MIN) / STEP))
        print(f"  OK {len(brut) // 1024} Ko, grille {a.shape}, min {np.nanmin(a):.2f} max {np.nanmax(a):.2f}, Perpignan {g[i, j]:.2f} (mm sur la période)")
        return 0
    meta = lire_meta_pi(args.out)
    if meta.get("ref") == {"aromepi": ref} and meta.get("complet", True) and not args.force:
        print("AROME-PI : aucun nouveau run.", ref)
        return 0
    cid = choisir(couv, "rain", ref, "aromepi")
    if not cid:
        avertir("AROME-PI : couverture de pluie introuvable pour ce run.")
        return 0
    serie, echecs = {}, 0
    d0 = iso_ref(ref)
    for k in range(1, 25):                      # +15 min … +6 h
        valide = d0 + timedelta(minutes=15 * k)
        try:
            g = grille("aromepi", cid, "rain", valide)
        except Abandon:
            raise
        except Exception as e:  # noqa: BLE001
            echecs += 1
            print(f"  ! perdu : +{15 * k} min ({e})")
            if echecs > 4:
                raise Abandon("trop d'appels perdus")
            continue
        if g is not None:
            serie[valide] = g
    if len(serie) < 8:
        avertir("AROME-PI : trop peu d'échéances, rien n'est publié.")
        return 0
    temps = sorted(serie)
    paires = list(construire({"rain": serie}, temps, {"aromepi": ref}))
    ecrire_lot(args.out, paires)
    meta = {"ref": {"aromepi": ref}, "gen": datetime.now(timezone.utc).isoformat(), "echeances": len(temps), "complet": echecs == 0}
    ecrire_lot(args.out, [("meta", json.dumps(meta).encode()), ("404.html", b"absent")])
    print(f"AROME-PI : {len(paires)} tuiles, {len(temps)} échéances")
    return 0


def lire_meta_pi(out):
    try:
        url = os.environ.get("PI_URL", "").rstrip("/")
        if url:
            r = requests.get(url + "/meta", timeout=60)
            return r.json() if r.status_code == 200 else {}
        return json.load(open(os.path.join(out, "meta")))
    except Exception:
        return {}


# ── faux serveur pour --selftest ──────────────────────────────────────
def faux_get(url, params):
    if "GetCapabilities" in url and "/aromepi/" in url:
        ref = (datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)).strftime("%Y-%m-%dT%H.00.00Z")
        return f"<c><wcs:CoverageId>TOTAL_PRECIPITATION__GROUND_OR_WATER_SURFACE___{ref}_PT15M</wcs:CoverageId></c>".encode()
    if "GetCapabilities" in url:
        ref = (datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)).strftime("%Y-%m-%dT%H.00.00Z")
        ids = []
        for p in PARAMS.values():
            for pref in p["pref"]:
                if p.get("cumul") or (p.get("periode") and "GUST_MAX" in pref):
                    ids += [f"{pref}___{ref}_PT1H", f"{pref}___{ref}_PT3H"]
                elif not p.get("periode") or pref.startswith("WIND_SPEED_GUST__"):
                    ids += [f"{pref}___{ref}"]
        return ("<c>" + "".join(f"<wcs:CoverageId>{i}</wcs:CoverageId>" for i in ids) + "</c>").encode()
    d = dict(params)
    cid = d["coverageid"]
    lat = np.linspace(52.1, 40.9, 448)[:, None]
    lon = np.linspace(-6.1, 10.1, 648)[None, :]
    base = {"TEMPERATURE": 285 + (50 - lat) * 0.8 + 0 * lon, "RELATIVE_HUMIDITY": 70 + 0 * lat + 0 * lon,
            "WIND_SPEED_GUST": 12 + 0 * lat + 0 * lon, "WIND_SPEED": 5 + 0 * lat + 0 * lon, "WIND_DIRECTION": 200 + 0 * lat + 0 * lon,
            "TOTAL_PRECIPITATION": np.where(lon > 5, 1.5, 0.0) + 0 * lat, "TOTAL_CLOUD_COVER": 40 + 0 * lat + 0 * lon,
            "PRESSURE": 101300 + 0 * lat + 0 * lon,
            "U_COMPONENT_OF_WIND": 3 + 0 * lat + 0 * lon, "V_COMPONENT_OF_WIND": 4 + 0 * lat + 0 * lon}
    cle = next(k for k in sorted(base, key=len, reverse=True) if cid.startswith(k))
    buf = io.BytesIO()
    tifffile.imwrite(buf, base[cle].astype("float32"), extratags=[(33550, "d", 3, (0.025, 0.025, 0.0), True), (33922, "d", 6, (0, 0, 0, -6.1, 52.1, 0.0), True)])
    return buf.getvalue()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--discover", action="store_true")
    ap.add_argument("--sonde", action="store_true", help="un appel par modèle pour vérifier clé, format et valeurs")
    ap.add_argument("--pi", action="store_true", help="AROME prévision immédiate (pluie 15 min), site séparé")
    ap.add_argument("--out", default="site")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        FAUX = True
        HEURES_RUN.update(range(24))
        a.out, a.force = ("/tmp/previ_selftest_pi" if a.pi else "/tmp/previ_selftest"), True
        _dernier[0] = 1e18  # pas d'attente en test
        time.sleep = lambda s: None
    try:
        sys.exit(principal(a))
    except Exception as e:  # noqa: BLE001
        avertir(f"Mise à jour reportée, l'ancienne publication reste en ligne : {type(e).__name__} : {e}")
        sys.exit(0)
