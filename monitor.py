"""Veille d'annonces de location.

Pour chaque page de sites.yaml :
- charge la page (navigateur Chromium headless, ou simple requête HTTP),
- relève les liens d'annonces,
- compare avec les liens déjà vus (state/seen.json),
- envoie une notification ntfy pour chaque nouvelle annonce.

Variables d'environnement :
  NTFY_TOPIC   nom du sujet ntfy (obligatoire sauf en mode DEBUG)
  NTFY_SERVER  serveur ntfy (défaut : https://ntfy.sh)
  DEBUG=1      affiche ce qui est trouvé, n'envoie rien, ne sauvegarde rien
  TEST_NOTIF=1 envoie une notification de test et s'arrête
"""

import json
import os
import re
import sys
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import requests
import yaml
from bs4 import BeautifulSoup

STATE_FILE = "state/seen.json"
SITES_FILE = "sites.yaml"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
DEFAULT_PATTERN = r"\d{4,}"  # la plupart des annonces ont un identifiant numérique
GLOBAL_EXCLUDE = r"(\.(jpe?g|png|webp|gif|pdf)(\?|$)|/photos?/|photo_cached|^tel:|^mailto:|^javascript:|[?&]page=|/page/\d|/agences?/?$|/agence-immobiliere/[^/]+/?$|/contact|/estimation|/actus?/|/blog|/conseils?)"
TRACKING_PARAMS = re.compile(r"^(utm_|fbclid|gclid|xtor|at_|_ga|search_id$|offset$|phpsessid$|oscsid$|sid$)", re.I)
MAX_NOTIFS_PER_SITE = 8  # au-delà : probablement un changement de mise en page
FAIL_ALERT_AFTER = 6  # 2 h d'échecs : évite les alertes pour les pages qui flanchent puis reviennent

DEBUG = os.environ.get("DEBUG") == "1"


# ---------------------------------------------------------------- utilitaires

def normalize(url: str, keep_query: bool = True) -> str:
    p = urlparse(url)
    query = ""
    if keep_query and p.query:
        params = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                  if not TRACKING_PARAMS.match(k)]
        query = urlencode(sorted(params))
    return urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip("/") or "/", "", query, ""))


def surface_au_sol(texte: str):
    """Plus grande surface annoncée « au sol » (les parties sous 1,80 m ne comptent pas en loi Carrez)."""
    t = re.sub(r"[\s\u00a0\u202f]+", " ", texte)
    nb = r"(\d{1,2}(?:[.,]\d+)?)"
    vals = re.findall(nb + r" ?m(?:²|2|ètres carrés)[ ,(]{0,3}au sol", t, re.I)
    vals += re.findall(r"(?:surface )?au sol(?: totale)?(?: d'environ| environ| de| :|:)* ?" + nb + r" ?m(?:²|2)", t, re.I)
    return max((float(v.replace(",", ".")) for v in vals), default=None)


def loyer_fiche(texte: str):
    """Loyer mensuel lu sur la fiche complète, quand la liste ne l'indique pas."""
    t = re.sub(r"[\s\u00a0\u202f]+", " ", texte)
    mt = re.search(r"(?<![\d.,])(\d{1,2}[ .]?\d{3}|\d{3})(?:[.,]\d{1,2})? ?€ ?(?:cc\b|charges comprises|/ ?mois|par mois|mensuel)", t, re.I)
    return float(re.sub(r"[ .]", "", mt.group(1))) if mt else None


def surface_utile(summary: str):
    vals = re.findall(r"(\d+(?:[.,]\d+)?) m²", summary or "")
    return max((float(v.replace(",", ".")) for v in vals), default=None)


def _summarize(text: str) -> str:
    """Résume le texte d'une carte d'annonce : type · surface · prix · lieu."""
    t = re.sub(r"[\s\u00a0\u202f]+", " ", text).strip()
    parts = []
    if re.search(r"\b(appartement|studio|bien|déjà|actuellement) lou[ée]\b(?! (?:non )?(?:meubl|vide|nu\b))", t, re.I):
        parts.append("déjà loué")
    typ = re.search(r"\b(studio|appartement|appart|t\d|f\d|\d+\s*pi[eè]ces?|chambre|maison|duplex|loft)\b", t, re.I)
    if typ:
        parts.append(typ.group(0).strip().capitalize())
    pieces = re.search(r"\b(\d+)\s*pi[eè]ces?\b", t, re.I)
    if pieces and not (typ and "pi" in typ.group(0).lower()):
        parts.append(f"{pieces.group(1)} pièce{'s' if int(pieces.group(1)) > 1 else ''}")
    if re.search(r"\ben colocation\b", t, re.I):
        parts.append("en colocation")
    surf = re.search(r"(\d+(?:[.,]\d+)?)\s?m(²|2)(?!\w)", t, re.I)
    if surf:
        parts.append(f"{surf.group(1)} m²")
    sol = surface_au_sol(t)
    if sol:
        parts.append(f"{sol:g} m² au sol")
    price = re.search(r"(?<![\w.,])(\d{1,2}[ .]?\d{3}|\d{3})(?:[.,]\d{1,2})?\s?(€|euros?\b)", t, re.I)
    if price:
        if len(price.group(1)) == 3 and re.search(r"(?<!\d)\d{3}[ .]$", t[:price.start()]):
            parts.append("à vendre")  # « 165 000 € » : seul « 000 € » a été lu
        montant = re.sub(r"\s?(€|euros?)$", " €", price.group(0), flags=re.I)
        # « 857 € + 50 € charges » : on raisonne charges comprises
        ch = re.match(r"[\s|/a-z]{0,12}\+\s*(\d{1,3})(?:[.,]\d+)?\s?€[\s|]*(?:de |par )?charges", t[price.end():], re.I)
        if ch:
            montant = f"{int(price_of(montant)) + int(ch.group(1))} €"
        parts.append(montant)
    place = re.search(r"\b(75|92|93|94|95)\d{3}\b[^|€\d]{0,40}", t) or \
        re.search(r"(?:\((?:0[1-9]|[1-8]\d|9[0-5])\d{3}\)|\b(?:0[1-9]|[1-8]\d|9[0-5])\d{3}\b(?= ?[A-Za-zÀ-ÿ]))[^|€\d]{0,40}", t)
    if place:
        parts.append(place.group(0).strip(" -,|"))
    else:
        arr = re.search(r"\bParis (\d{1,2}) ?(?:er|e|[eè]me)\b", t, re.I)
        if arr:
            parts.append(arr.group(0))
    if len(parts) >= 2:
        return " · ".join(parts)
    return t[:140]


def price_of(summary: str):
    mt = re.search(r"(\d{1,2}[ .]?\d{3}|\d{3})(?:[.,]\d{1,2})? €", summary or "")
    return float(re.sub(r"[ .]", "", mt.group(1))) if mt else None


# Critères globaux (28 décembre 2026 : studio à Paris, 900 € maximum)
GLOBAL_MAX_PRICE = 900
SURFACE_CONFORT = 20  # minimum voulu, au sol compris ; en dessous, l'annonce est écartée après lecture de la fiche
GLOBAL_MIN_SURFACE = 9  # minimum légal d'un logement décent
ZONES_OK = {f"750{i:02d}" for i in range(1, 21)} | {"75116"}
ARRONDISSEMENTS_OK = set(range(1, 21))
PLUSIEURS_PIECES = re.compile(
    r"(?<![\d.,])([2-9]|1\d)[\s_-]*pi[eè]ces?\b|\b[TF][2-9]\b|\b(deux|trois|quatre|cinq)[\s_-]pi[eè]ces?\b", re.I)
LOGEMENT = re.compile(r"studio|appart|pi[eè]ce|duplex|loft|\b[tf]1\b", re.I)
PAS_LOGEMENT = re.compile(r"parking|stationnement|garage|\bbox\b|\bcave\b|bureau|commerce|commercial|\blocal\b", re.I)
VILLES_HORS_ZONE = re.compile(
    r"(vincennes|champigny|saint-mande|saint-maur|charenton|maisons-alfort|alfortville|creteil|nogent|fontenay|"
    r"joinville|gentilly|arcueil|cachan|malakoff|vanves|issy|boulogne|sevres|saint-cloud|suresnes|puteaux|nanterre|"
    r"rueil|bois-colombes|villeneuve|les-lilas|pre-saint-gervais|romainville|noisy|rosny|bondy|saint-ouen|st-ouen|clichy|courbevoie|(?<!seine-)saint-denis|st-denis|aubervilliers|pantin|asnieres|gennevilliers|villejuif|kremlin|"
    r"drancy|stains|bobigny|montreuil|bagnolet|ivry|montrouge|bagneux|la-garenne|"
    r"la-courneuve|epinay|argenteuil|colombes|levallois|neuilly|chatillon|vitry)", re.I)


PREUVE_PARIS = re.compile(r"(?<!\d)75(0[012]\d|116)(?!\d)|paris[\s_-]*\(?(0?[1-9]|1\d|20)(?!\d)", re.I)


def lieu_connu(url: str, summary: str) -> bool:
    return bool(PREUVE_PARIS.search(f"{summary or ''} {url}"))


def hors_criteres(url: str, summary: str, paris_only: bool = False):
    """Renvoie la raison du rejet, ou None si l'annonce peut être notifiée."""
    s = summary or ""
    prix = price_of(s)
    if prix and prix > GLOBAL_MAX_PRICE:
        return f"loyer {prix:.0f} €"
    surf = re.search(r"(\d+(?:[.,]\d+)?) m²", s)
    if surf and float(surf.group(1).replace(",", ".")) < GLOBAL_MIN_SURFACE:
        return f"surface {surf.group(1)} m²"
    texte = f"{s} {url}"
    chemin = urlparse(url).path
    pieces = PLUSIEURS_PIECES.search(s) or PLUSIEURS_PIECES.search(chemin)
    if pieces:
        return f"pas un studio ({pieces.group(0)})"
    if re.search(r"/(vente|achat|acheter)/", chemin, re.I) or re.search(r"\d{2,3}[ .\u202f]\d{3} ?€", s):
        return "vente"
    if re.search(r"colocation", chemin, re.I) or "en colocation" in s:
        return "colocation"
    if "à vendre" in s:
        return "vente"
    if "déjà loué" in s:
        return "déjà loué"
    if prix and prix < 250 and not LOGEMENT.search(f"{s} {chemin}"):
        return "sans doute un parking"
    if PAS_LOGEMENT.search(f"{s} {chemin}") and not LOGEMENT.search(f"{s} {chemin}"):
        return "pas un logement"
    cps = set(re.findall(r"(?<!\d)((?:75|92|93|94|95)\d{3})(?!\d)", texte))
    cps |= set(re.findall(r"\(((?:0[1-9]|[1-8]\d|9[0-5])\d{3})\)|\b((?:0[1-9]|[1-8]\d|9[0-5])\d{3})\b(?= ?[A-Za-zÀ-ÿ])", s) and
               [a or b for a, b in re.findall(r"\(((?:0[1-9]|[1-8]\d|9[0-5])\d{3})\)|\b((?:0[1-9]|[1-8]\d|9[0-5])\d{3})\b(?= ?[A-Za-zÀ-ÿ])", s)])
    if cps:
        return None if cps & ZONES_OK else f"code postal {', '.join(sorted(cps))}"
    arr = re.search(r"paris[- ](\d{1,2})(?:e|eme|ème)?\b", url, re.I)
    if arr and int(arr.group(1)) not in ARRONDISSEMENTS_OK:
        return f"Paris {arr.group(1)}e"
    if VILLES_HORS_ZONE.search(url):
        return "ville hors zone"
    if paris_only and not lieu_connu(url, s):
        return "aucune mention de Paris"
    return None


def extract_listings(html: str, base_url: str, pattern: str, exclude: str | None,
                     keep_query: bool) -> list[tuple[str, str]]:
    """Renvoie [(lien, résumé)] pour chaque lien d'annonce de la page."""
    soup = BeautifulSoup(html, "html.parser")
    base_host = urlparse(base_url).netloc.lower().removeprefix("www.")
    page_self = normalize(base_url, keep_query)
    base_tag = soup.find("base", href=True)
    link_base = urljoin(base_url, base_tag["href"]) if base_tag else base_url
    rx = re.compile(pattern)
    rx_ex = re.compile(exclude) if exclude else None
    rx_global = re.compile(GLOBAL_EXCLUDE, re.I)

    def target_of(a):
        href = a.get("href", "").strip()
        if not href or href.startswith("#") or rx_global.search(href):
            return None
        absolute = urljoin(link_base, href)
        p = urlparse(absolute)
        if p.scheme not in ("http", "https"):
            return None
        if p.netloc.lower().removeprefix("www.") != base_host:
            return None
        target = p.path + ("?" + p.query if p.query else "")
        if not rx.search(target) or (rx_ex and rx_ex.search(target)):
            return None
        norm = normalize(absolute, keep_query)
        return None if norm == page_self else norm

    anchors = [(a, target_of(a)) for a in soup.find_all("a", href=True)]
    anchors = [(a, t) for a, t in anchors if t]
    found: dict[str, str] = {}
    for a, url in anchors:
        node = a
        for _ in range(6):
            txt = node.get_text(" ", strip=True)
            if "€" in txt or "m²" in txt:
                break
            parent = node.parent
            if parent is None:
                break
            others = {target_of(x) for x in parent.find_all("a", href=True)} - {None, url}
            if others:
                break
            node = parent
        summary = _summarize(node.get_text(" | ", strip=True))
        if url not in found or (len(summary) > len(found[url]) and "€" in summary):
            found[url] = summary
    return list(found.items())


def extract_links(html: str, base_url: str, pattern: str, exclude: str | None,
                  keep_query: bool) -> list[str]:
    return [u for u, _ in extract_listings(html, base_url, pattern, exclude, keep_query)]


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)


def nuit() -> bool:
    """Vrai entre 21h et 8h, heure de Paris."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return not (8 <= datetime.now(ZoneInfo("Europe/Paris")).hour < 21)


def notify(title: str, message: str, click: str | None = None, tags=None, priority=3) -> None:
    topic = os.environ.get("NTFY_TOPIC")
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    if DEBUG or not topic:
        print(f"[notif simulée] {title} | {message} | {click or ''}")
        return
    if nuit():
        print(f"[nuit, non envoyée] {title}")
        return
    # Priorité 3 au plus : 4 et 5 peuvent passer outre le mode Ne pas déranger de l'iPhone
    priority = min(priority, 3)
    payload = {"topic": topic, "title": title, "message": message,
               "priority": priority, "tags": tags or []}
    if click:
        payload["click"] = click
    try:
        requests.post(server, json=payload, timeout=15).raise_for_status()
    except requests.RequestException as e:
        print(f"Échec de la notification : {e}", file=sys.stderr)


# ---------------------------------------------------------------- chargement

class Fetcher:
    def __init__(self):
        self._pw = None
        self._browser = None
        self._ctx = None
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"})

    def http(self, url: str) -> str:
        r = self.session.get(url, timeout=30)
        r.raise_for_status()
        return r.text

    def browser(self, url: str, wait_ms: int) -> str:
        if self._browser is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            exe = os.environ.get("CHROMIUM_PATH") or None  # pour tester hors GitHub
            self._browser = self._pw.chromium.launch(executable_path=exe)
            self._ctx = self._browser.new_context(user_agent=UA, locale="fr-FR",
                                                  viewport={"width": 1366, "height": 900})
        page = self._ctx.new_page()
        try:
            from playwright.sync_api import TimeoutError as PWTimeout
            try:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            except PWTimeout:
                # Site lent (pubs, scripts tiers) : si la page est quand même affichée, on la lit
                if len(page.content()) < 5000:
                    raise
                print(f"   {url[:60]} : chargement lent, page lue quand même")
                resp = None
            if resp is not None and resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status}")
            page.wait_for_timeout(wait_ms)
            for _ in range(4):  # fait charger les listes paresseuses
                page.mouse.wheel(0, 2500)
                page.wait_for_timeout(600)
            for essai in range(4):
                try:
                    return page.content()
                except Exception as e:  # noqa: BLE001
                    # Certains sites se rechargent tout seuls (vérification anti-robots) : on attend la vraie page
                    if "navigating" not in str(e) or essai == 3:
                        raise
                    page.wait_for_timeout(3000)
        finally:
            page.close()

    def close(self):
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()


# ---------------------------------------------------------------- programme

def lieu_fiche(fiche: str):
    """Code postal annoncé dans le titre de la fiche (le reste de la page cite aussi d'autres annonces)."""
    page = BeautifulSoup(fiche, "html.parser")
    for x in page.find_all("h1") + page.find_all("title"):
        mt = re.search(r"(?<!\d)((?:0[1-9]|[1-8]\d|9[0-5])\d{3})(?!\d)", x.get_text(" ", strip=True))
        if mt:
            return mt.group(1)
    return None


def a_verifier(url: str, resume: str, site: dict) -> bool:
    """Faut-il ouvrir la fiche avant de notifier ?"""
    return (site.get("verifier_lieu", False) or not lieu_connu(url, resume)
            or price_of(resume) is None or (surface_utile(resume) or 0) < SURFACE_CONFORT)


def completer(fetcher, url: str, resume: str, mode: str, verifier_lieu: bool = False):
    """Lit la fiche complète : loyer manquant, bien déjà loué, surface au sol. Renvoie (résumé, refus)."""
    try:
        fiche = fetcher.http(url) if mode == "http" else fetcher.browser(url, 1500)
    except Exception as e:  # noqa: BLE001 - simple bonus, on notifie quand même
        print(f"   fiche illisible {url[:80]} : {str(e)[:80]}")
        if verifier_lieu or not lieu_connu(url, resume):
            return resume, "lieu non vérifié"
        petite = surface_utile(resume)
        return resume, (f"trop petit, {petite:g} m²" if petite and petite < SURFACE_CONFORT else None)
    # Paris uniquement : sans preuve que le bien est à Paris, on ne notifie pas
    cp = lieu_fiche(fiche)
    if verifier_lieu or not lieu_connu(url, resume):
        if cp and cp not in ZONES_OK:
            return resume, f"hors Paris, {cp}"
        if not cp and (verifier_lieu or not lieu_connu(url, resume)):
            return resume, "aucune preuve que ce soit à Paris"
        if cp not in resume:
            resume += f" · {cp}"
    corps = BeautifulSoup(fiche, "html.parser").get_text(" ")
    if re.search(r"actuellement lou[ée]|bien (?:déjà )?lou[ée]\b|n'est plus disponible", corps, re.I):
        return resume, "déjà loué"
    if price_of(resume) is None:
        loyer = loyer_fiche(corps)
        if loyer and loyer > GLOBAL_MAX_PRICE:
            return resume, f"loyer {loyer:.0f} €"
        if loyer:
            resume += f" · {loyer:.0f} €"
    sol = surface_au_sol(corps)
    if sol and sol > (surface_utile(resume) or 0):
        resume += f" · {sol:g} m² au sol"
    if surface_utile(resume) is None:  # surface absente de la liste : on la cherche dans le titre de la fiche
        page = BeautifulSoup(fiche, "html.parser")
        titres = " | ".join(x.get_text(" ", strip=True) for x in page.find_all(["title", "h1"])[:3])
        mt = re.search(r"(\d{1,3}(?:[.,]\d+)?) ?m(?:²|2)(?!\w)", re.sub(r"\s+", " ", titres))
        if mt:
            resume += f" · {mt.group(1)} m²"
    surface = surface_utile(resume)
    if surface is not None and surface < SURFACE_CONFORT:
        return resume, f"trop petit, {surface:g} m²"
    return resume, None


# ------------------------------------------------- péniches et bateaux-logements

def lieu_bateau(url: str, texte: str) -> bool:
    """Ces agences écrivent souvent « Paris » sans code postal, mais aussi « à 10 min de Paris »."""
    if lieu_connu(url, texte):
        return True
    chemin = urlparse(url).path
    if re.search(r"bateau\+paris\b", chemin, re.I):
        return True
    t = re.sub(r"(?:proche|pr[eè]s|min(?:utes)?|aux portes|km|ouest|est|sud|nord)[^|.]{0,12}\bparis\b", " ", texte, flags=re.I)
    return bool(re.search(r"\bparis\b", t, re.I))


def refus_bateau(url: str, resume: str):
    s = resume or ""
    prix = price_of(s)
    if prix and prix > GLOBAL_MAX_PRICE:
        return f"loyer {prix:.0f} €"
    cps = set(re.findall(r"(?<!\d)((?:7[5789]|9[1-5])\d{3})(?!\d)", s))
    if cps and not cps & ZONES_OK:
        return f"code postal {', '.join(sorted(cps))}"
    if VILLES_HORS_ZONE.search(url) or re.search(r"a-la-vente|/vente", url):
        return "hors Paris ou vente"
    return None


def completer_bateau(fetcher, url: str, resume: str, mode: str):
    try:
        fiche = fetcher.http(url) if mode == "http" else fetcher.browser(url, 1500)
    except Exception as e:  # noqa: BLE001
        print(f"   fiche illisible {url[:80]} : {str(e)[:80]}")
        return resume, "lieu non vérifié"
    page = BeautifulSoup(fiche, "html.parser")
    titres = " | ".join(x.get_text(" ", strip=True) for x in page.find_all(["h1", "title"])[:3])
    cp = lieu_fiche(fiche)
    if cp and cp not in ZONES_OK:
        return resume, f"hors Paris, {cp}"
    if not cp and not lieu_bateau(url, f"{resume} | {titres}"):
        return resume, "aucune preuve que ce soit à Paris"
    corps = page.get_text(" ")
    if re.search(r"actuellement lou[ée]|bien (?:déjà )?lou[ée]\b|n'est plus disponible", corps, re.I):
        return resume, "déjà loué"
    if price_of(resume) is None:
        loyer = loyer_fiche(corps)
        if loyer and loyer > GLOBAL_MAX_PRICE:
            return resume, f"loyer {loyer:.0f} €"
        resume = f"{resume or titres[:80]} · " + (f"{loyer:.0f} €" if loyer else "loyer non indiqué")
    return resume, None


def refus_liste(url: str, resume, site: dict):
    if site.get("bateau"):
        return refus_bateau(url, resume)
    return hors_criteres(url, resume, site.get("paris_only", False))


def verifier(fetcher, url: str, resume: str, mode: str, site: dict):
    if site.get("bateau"):
        return completer_bateau(fetcher, url, resume, mode)
    if a_verifier(url, resume, site):
        return completer(fetcher, url, resume, mode, site.get("verifier_lieu", False))
    return resume, None


def hors_horaires() -> bool:
    """Vrai si on est en dehors de lun-sam 8h-21h, heure de Paris."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("Europe/Paris"))
    return now.weekday() == 6 or not (8 <= now.hour < 21)


def run() -> int:
    if os.path.exists("PAUSE") and not DEBUG and os.environ.get("TEST_NOTIF") != "1":
        print("Veille en pause (fichier PAUSE présent).")
        return 0
    # GitHub lance parfois les tâches programmées avec des heures de retard :
    # on ne vérifie (et ne notifie) que pendant les horaires voulus.
    # La nuit, aucun passage normal, même lancé de l'extérieur : les nouveautés attendent le matin.
    if (os.environ.get("GITHUB_EVENT_NAME") == "schedule" and hors_horaires()) or \
            (nuit() and not DEBUG and os.environ.get("TEST_NOTIF") != "1"):
        print("Hors horaires (lun-sam 8h-21h, Paris) : passage ignoré.")
        return 0

    if os.environ.get("TEST_NOTIF") == "1":
        notify("Test veille studio", "Si tu lis ceci, les notifications marchent.",
               tags=["white_check_mark"])
        return 0

    with open(SITES_FILE, encoding="utf-8") as f:
        sites = yaml.safe_load(f)["sites"]
    # Sites prioritaires (bailleurs sans frais d'agence) : en tête de passage, puis revus en fin de passage
    prio = [s for s in sites if re.match(r"(Inli|CDC)", s["name"])]
    sites = prio + [s for s in sites if s not in prio] + prio

    state = load_state()
    seen = state.setdefault("seen", {})
    fails = state.setdefault("fails", {})
    counts = state.setdefault("counts", {})
    filtre = os.environ.get("SITE_FILTRE")
    if DEBUG and filtre:
        sites = [s for s in sites if re.search(filtre, s["name"], re.I)]
    fetcher = Fetcher()
    errors = 0

    deja_en_ligne = []  # annonces déjà présentes à la première visite d'une page
    try:
        deja_vus = set()
        for site in sites:
            key = site["name"]
            url = site["url"]
            mode = site.get("mode", "browser")
            keep_query = site.get("keep_query", False)
            every = int(site.get("every", 1))
            if every > 1 and not DEBUG:
                slot = int(time.time() // 1200)  # un créneau = 20 min
                if (slot + sum(map(ord, key))) % every:
                    continue  # site interrogé moins souvent (anti-blocage)
            try:
                html = fetcher.http(url) if mode == "http" else fetcher.browser(url, site.get("wait", 4000))
                listings = extract_listings(html, url, site.get("pattern", DEFAULT_PATTERN),
                                            site.get("exclude"), keep_query)
                links = [u for u, _ in listings]
                summaries = dict(listings)
            except Exception as e:  # noqa: BLE001 - on veut continuer sur les autres sites
                if key in deja_vus:
                    continue  # 2e visite d'un site prioritaire : l'échec est déjà compté
                deja_vus.add(key)
                errors += 1
                fails[key] = fails.get(key, 0) + 1
                print(f"ERREUR {key}: {e}")
                if fails[key] == FAIL_ALERT_AFTER and not DEBUG:
                    notify(f"Page en panne : {key}",
                           f"{FAIL_ALERT_AFTER} échecs d'affilée ({str(e)[:120]}). Vérifie l'URL.",
                           click=url, tags=["warning"], priority=2)
                continue

            deja_vus.add(key)
            fails.pop(key, None)

            # Surveillance par compteur, pour les sites dont les annonces n'ont pas de lien lisible
            count = None
            if site.get("count_regex") or site.get("empty_text"):
                text = re.sub(r"\s+", " ", BeautifulSoup(html, "html.parser").get_text(" "))
                if site.get("count_regex"):
                    mt = re.search(site["count_regex"], text, re.I)
                    count = int(mt.group(1)) if mt else 0
                else:
                    count = 0 if site["empty_text"].lower() in text.lower() else 1
                if DEBUG:
                    print(f"   compteur {key} : {count}")
                else:
                    prev = counts.get(key)
                    counts[key] = count
                    if prev is not None and count > prev:
                        notify(f"🏠 {key}", f"Nouvelle(s) annonce(s) : {prev} → {count}. Touche pour voir la liste.",
                               click=url, tags=["house"], priority=4)

            if DEBUG:
                print(f"\n== {key} ({mode}) : {len(links)} liens d'annonces")
                for l in links[:40]:
                    raison = refus_liste(l, summaries.get(l), site)
                    print(f"   {'rejet : ' + raison if raison else 'GARDE'} | {l}  [{summaries.get(l, '')}]")
                if filtre:
                    for l in links:
                        if not refus_liste(l, summaries.get(l), site):
                            print("   FICHE", l[:110], verifier(fetcher, l, summaries.get(l) or "", mode, site))
                    page = BeautifulSoup(html, "html.parser")
                    print(f"   PAGE {page.title} {re.sub(r'\s+', ' ', (page.body or page).get_text(' '))[:1800]}")
                    for a in page.find_all("a", href=True):
                        if re.search(r"\d{4,}|locat|annonce", a["href"]):
                            print("   LIEN", a["href"][:150], "|", a.get_text(" ", strip=True)[:100])
                continue

            previous = set(seen.get(key, []))
            first_time = key not in seen
            ailleurs = {u for k, v in seen.items() if k != key for u in v}  # même annonce déjà vue sur une autre page
            new = [l for l in links if l not in previous]
            # on garde aussi les anciens liens pour ne pas re-notifier une annonce
            # qui disparaît puis réapparaît dans la liste
            seen[key] = sorted(previous | set(links))[-500:]

            if site.get("prix_obligatoire"):  # page qui mélange ventes et locations
                links = [l for l in links if price_of(summaries.get(l)) is not None]
                new = [l for l in new if l in links]
            # Site qui laisse en ligne ses biens loués : on ne les mémorise pas, pour être prévenu s'ils se libèrent
            relocation = site.get("relocation", False)

            new = [l for l in new if l not in ailleurs]
            if first_time:
                gardes = [l for l in links if l not in ailleurs and not refus_liste(l, summaries.get(l), site)]
                for l in gardes:
                    resume, refus = summaries.get(l) or "", None
                    resume, refus = verifier(fetcher, l, resume, mode, site)
                    if (refus == "déjà loué" and relocation) or refus == "lieu non vérifié":
                        seen[key] = [x for x in seen[key] if x != l]
                    if not refus:
                        deja_en_ligne.append((key, l, resume))
                print(f"{key}: première passe, {len(links)} liens mémorisés, {len(gardes)} dans les critères")
                continue
            if not new:
                print(f"{key}: rien de nouveau")
                continue

            avant = len(new)
            new = [l for l in new if not refus_liste(l, summaries.get(l), site)]
            if len(new) < avant:
                print(f"{key}: {avant - len(new)} annonce(s) hors critères globaux")
            if not new:
                continue
            max_price = site.get("max_price")
            if max_price:
                kept = [l for l in new if (price_of(summaries.get(l)) or 0) <= max_price]
                if len(kept) < len(new):
                    print(f"{key}: {len(new) - len(kept)} annonce(s) ignorée(s) au-dessus de {max_price} €")
                new = kept
                if not new:
                    continue
            print(f"{key}: {len(new)} nouvelle(s) annonce(s)")
            if len(new) > MAX_NOTIFS_PER_SITE and not relocation:
                notify(f"{key} : {len(new)} nouveaux liens",
                       "Beaucoup de nouveautés d'un coup, la page a peut-être changé. Ouvre-la pour vérifier.",
                       click=url, tags=["house"])
            else:
                for l in new:
                    resume = summaries.get(l) or ""
                    resume, refus = verifier(fetcher, l, resume, mode, site)
                    if refus:
                        if (refus == "déjà loué" and relocation) or refus == "lieu non vérifié":
                            seen[key] = [x for x in seen[key] if x != l]
                        print(f"   écartée après lecture de la fiche ({refus}) : {l[:100]}")
                        continue
                    surface = surface_utile(resume)
                    grand = surface is not None and surface >= SURFACE_CONFORT
                    titre = f"{'🐈 Grand studio' if grand else '🏠 Studio'} {f'{surface:g} m² ' if surface else ''}· {key}"
                    if site.get("bateau"):
                        titre = f"⚓ Péniche {f'{surface:g} m² ' if surface else ''}· {key}"
                    message = f"{resume}\n{l}" if resume else l
                    notify(titre, message, click=l, tags=["house"], priority=4 if grand else 3 if surface is None else 2)
            time.sleep(1)
    finally:
        fetcher.close()

    if deja_en_ligne:
        deja_en_ligne.sort(key=lambda x: -(surface_utile(x[2]) or 0))  # les plus grands d'abord
        # Plusieurs messages courts : ntfy transforme les textes de plus de 4 ko en pièce jointe
        for i in range(0, len(deja_en_ligne), 15):
            lot = deja_en_ligne[i:i + 15]
            notify(f"Déjà en ligne : annonces {i + 1} à {i + len(lot)} sur {len(deja_en_ligne)}",
                   "\n\n".join(f"{k} : {r[:90]}{'' if price_of(r) else ' · loyer non indiqué'}\n{l}" for k, l, r in lot), tags=["house"], priority=2)

    if not DEBUG:
        save_state(state)
    print(f"\nTerminé. {len(sites)} pages, {errors} erreur(s).")
    return 0


if __name__ == "__main__":
    sys.exit(run())
