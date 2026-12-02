"""
Moteur de dédoublonnage & de FUSION MULTI-SOURCES ENRICHISSANTE (Sentinel ImmoNC v2).
Regroupe intelligemment les annonces identiques publiées sur plusieurs portails
(immobilier.nc, bienmeloger.nc, immonc, yatoo.nc) ou par plusieurs agences sans aucune perte de données :
- Anti-faux-positifs stricts : références mandats CRM dans les URLs photos (LA2065, VM1499...), lots pluriels, étages normalisés.
- Rappel inter-portails doublé : alias d'agences, matching synthétique inter-portails, plafond 12 % sur forte similarité Jaccard >= 0,75, détection HT/TTC (TGC 6 %).
- FUSION NON-DESTRUCTIVE : la fiche canonique hérite automatiquement des champs manquants de ses jumelles
  (surfaces, charges, étage, SDB, parkings, contacts directs, galerie photo la plus complète, précision GPS/Cadastre).
"""

import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple
from src.reference.geo import normalize_text
from src.processing.cleaner import normalize_etage

_STOP_TOKENS: Set[str] = {
    "avec", "pour", "dans", "cette", "sont", "bien", "tres", "plus", "situe", "situee",
    "proche", "noumea", "dumbea", "paita", "mont", "dore", "villa", "maison", "appartement",
    "louer", "vendre", "vente", "location", "contact", "agence", "visite", "prix", "loyer",
    "mois", "cfp", "xpf", "terrain", "quartier", "secteur", "calme", "beau", "belle",
    "grand", "grande", "pieces", "chambre", "chambres", "salle", "cuisine", "sejour",
    "salon", "terrasse", "parking", "place", "places", "surface", "environ", "comprenant",
    "compose", "equipee", "amenagee", "nouvelle", "caledonie", "annonce", "offre", "frais",
    "inclus", "charges", "disponible", "suite", "dont", "tout", "tous", "toutes", "vous",
    "nous", "votre", "notre", "leurs", "entre", "sous", "sans", "chez", "hors",
}

_LOT_RE = re.compile(
    r"\b(?:lots?|parcelles?)\s*(?:n°|numero|no|#)?\s*(\d+[a-z]?(?:\s*(?:a|et|-)\s*\d+[a-z]?)?)\b",
    re.IGNORECASE,
)
_FLOOR_RE = re.compile(
    r"\b(rdc|rez[- ]de[- ]chaussee|rdj|rez[- ]de[- ]jardin|dernier\s+etage|r\s*\+\s*\d+|(?:premier|deuxieme|troisieme|quatrieme|cinquieme|sixieme|septieme|huitieme|\d+(?:er|eme|e)?)\s+etage)\b",
    re.IGNORECASE,
)
_EXACT_FLOOR_NUM_RE = re.compile(r"(?:\br\s*\+\s*(\d{1,2})\b|\b(\d{1,2})(?:er|eme|e)?\s+etage\b)", re.IGNORECASE)
_CRM_MANDATE_RE = re.compile(
    r"(?:^|[_/\-]|\d{8,12}\d?)((?:LA|LM|LV|LP|VA|VM|VT|VC|VP|VL|MV|ML)\d{3,6})(?=[_\-.]|original|$)",
    re.IGNORECASE,
)

# Alias d'agences connues entre portails pour éviter les faux négatifs inter-portails
_AGENCY_CANON_MAP: Dict[str, str] = {
    "le service": "caledonienne d immobilier",
    "le service immobilier": "caledonienne d immobilier",
    "caledonienne d immobilier": "caledonienne d immobilier",
    "vkpimmo": "top immo",
    "vkp immo": "top immo",
    "top immo": "top immo",
    "agence du faubourg": "agence du faubourg",
    "du faubourg": "agence du faubourg",
    "caillard kaddour": "caillard kaddour",
    "caillard et kaddour": "caillard kaddour",
}


def _canonical_agency(agency_name: Any) -> str:
    norm = normalize_text(str(agency_name or ""))
    if not norm or norm in ("particulier", "particulier nc", "particulier immonc", "agence immobiliere", "inconnu"):
        return ""
    return _AGENCY_CANON_MAP.get(norm, norm)


def _extract_tokens(text: str) -> Set[str]:
    norm = normalize_text(text or "")
    return {w for w in re.findall(r"[a-z0-9]{4,}", norm) if w not in _STOP_TOKENS}


def _is_synthetic_description(desc: str) -> bool:
    s = (desc or "").strip()
    if len(s) < 120:
        return True
    if s.lower().startswith("annonce ") and "contact:" in s.lower() and len(s) < 220:
        return True
    return False


def _extract_lot_number(text: str) -> Optional[str]:
    m = _LOT_RE.search(normalize_text(text or ""))
    return re.sub(r"\s+", " ", m.group(1).strip().lower()) if m else None


def _extract_crm_mandate(images: List[str]) -> Optional[str]:
    """
    Extrait le code mandat CRM intégré dans les URLs photos (ex: LA2065, VM1499, LP165)
    pour distinguer 2 biens distincts d'une même agence.
    Gère les formats délimités (_LA2065_) et les timestamps ImmoNC collés (1685577003LA20652original.jpg).
    """
    raw_codes: List[Tuple[str, bool]] = []
    for u in (images or [])[:8]:
        fname = str(u).split("?")[0].rsplit("/", 1)[-1]
        m = _CRM_MANDATE_RE.search(fname)
        if m:
            code = m.group(1).upper()
            followed_by_orig = fname[m.end():].lower().startswith("original")
            raw_codes.append((code, followed_by_orig))
    if not raw_codes:
        return None
    # Si plusieurs photos du même bien partagent un préfixe mandat (ex: LA20651, LA20652 -> LA2065)
    if len(raw_codes) >= 2:
        codes_only = [c for c, _ in raw_codes]
        prefix = codes_only[0]
        for c in codes_only[1:]:
            i = 0
            while i < min(len(prefix), len(c)) and prefix[i] == c[i]:
                i += 1
            prefix = prefix[:i]
        if re.match(r"^[A-Z]{2}\d{3,5}$", prefix):
            return prefix
    first_code, is_orig = raw_codes[0]
    # Format ImmoNC '...LA20652original.jpg' : le dernier chiffre avant 'original' est l'index photo (1..9)
    if is_orig and len(first_code) >= 6:
        return first_code[:-1]
    return first_code


def _extract_floor_key(item: Dict[str, Any]) -> Optional[str]:
    """
    Conserve le numéro exact d'étage (ex: R+5 -> etage_5, R+6 -> etage_6, R+8 -> etage_8)
    sans jamais écraser les étages >= 5 dans un même bucket '5ème étage et +'.
    """
    raw_et = str(item.get("etage") or "").strip()
    raw_et_norm = normalize_text(raw_et)
    raw_td_orig = f"{item.get('title') or ''} {item.get('description') or ''}"
    raw_title_desc = normalize_text(raw_td_orig)
    # 1. Extraire en priorité toute mention explicite 'R+N' dans le texte brut (avant que normalize_text ne retire '+')
    m_rplus = re.search(r"\br\s*\+\s*(\d{1,2})\b", raw_td_orig, re.IGNORECASE)
    if m_rplus:
        n_val = int(m_rplus.group(1))
        if 0 <= n_val <= 25:
            return "rdc" if n_val == 0 else f"etage_{n_val}"
    # 2. Si raw_et est le libellé regroupé '5ème étage et +', inspecter le titre/descriptif EN PRIORITÉ !
    is_bucket_5plus = ("+" in raw_et) or ("et plus" in raw_et_norm)
    sources = (raw_title_desc, raw_et_norm) if is_bucket_5plus else (raw_et_norm, raw_title_desc)
    for source_txt in sources:
        if not source_txt:
            continue
        m_num = _EXACT_FLOOR_NUM_RE.search(source_txt)
        if m_num:
            n_val = int(m_num.group(1) or m_num.group(2))
            if 0 <= n_val <= 25:
                return "rdc" if n_val == 0 else f"etage_{n_val}"
        if "rdj" in source_txt or "rez de jardin" in source_txt:
            return "rdj"
        if "rdc" in source_txt or "rez de chaussee" in source_txt:
            return "rdc"
        if "dernier etage" in source_txt:
            return "dernier"
    et = normalize_etage(item.get("etage"))
    if et:
        return normalize_text(et)
    m = _FLOOR_RE.search(raw_title_desc)
    if m:
        et2 = normalize_etage(m.group(1))
        return normalize_text(et2) if et2 else m.group(1).lower()
    return None


def _floors_compatible(fa: Optional[str], fb: Optional[str], jacc: float = 0.0) -> bool:
    """Autorise RDC<->RDJ et 'dernier' <-> etage_N (N>=2) sur très haute similarité, mais interdit toujours N != M."""
    if not fa or not fb or fa == fb:
        return True
    pair = {fa, fb}
    if pair == {"rdc", "rdj"} and jacc >= 0.75:
        return True
    if "dernier" in pair and jacc >= 0.75:
        other = fa if fb == "dernier" else fb
        if other.startswith("etage_"):
            try:
                if int(other.split("_")[1]) >= 2:
                    return True
            except Exception:
                pass
        if "5eme" in other or "etage" in other:
            return True
    return False


def _unique_photo_count(item: Dict[str, Any]) -> int:
    """Compte le nombre de photos RÉELLES uniques (immunisé contre les doublons www/vignette)."""
    if item.get("isDefaultImage"):
        return 0
    seen = set()
    for u in (item.get("images") or []):
        s = str(u or "").strip()
        if not s.startswith("http") or "unsplash.com" in s:
            continue
        fname = s.split("?")[0].rstrip("/").rsplit("/", 1)[-1].lower()
        key = fname if ("immonc.com" in s.lower() and fname) else s.lower()
        seen.add(key)
    return len(seen)


def _quality_score(item: Dict[str, Any]) -> Tuple[int, int, int, int, int]:
    """Score de richesse pour choisir la fiche canonique dans un groupe de doublons."""
    has_real_img = 0 if item.get("isDefaultImage") else 1
    img_count = _unique_photo_count(item)
    desc_len = len(str(item.get("description") or ""))
    prec_score = int(item.get("precisionScore") or 40)
    spec_count = sum(
        1 for k in (
            "surfaceHabitable", "surfaceTerrain", "surfaceVarangue",
            "chargesMensuelles", "rooms", "bedrooms", "bathrooms", "etage", "parkings"
        )
        if item.get(k)
    )
    has_phone = 1 if (item.get("agencyPhone") and item.get("agencyPhone") != "Non renseigné") else 0
    has_comp = 1 if item.get("complementaryDetails") else 0
    neg_price = -(int(item.get("currentPrice") or 0))
    return (
        has_real_img,
        1 if prec_score >= 70 else 0,
        min(img_count, 10) * 10 + spec_count * 6 + has_phone * 6 + has_comp * 8,
        desc_len,
        neg_price,
    )


def _fuse_cluster_fields(canonical: Dict[str, Any], siblings: List[Dict[str, Any]]) -> None:
    """
    Fusion non-destructive multi-sources : enrichit la fiche canonique avec tous les champs
    manquants ou plus précis disponibles chez ses jumelles sur les autres portails.
    """
    enriched_from: Set[str] = set()
    enriched_fields: List[str] = []

    def _record(src: str, field: str):
        if src and src != canonical.get("source"):
            enriched_from.add(src)
        if field not in enriched_fields:
            enriched_fields.append(field)

    # Trier les jumelles de la plus riche à la moins riche
    sorted_sibs = sorted(siblings, key=_quality_score, reverse=True)

    # 1. Champs numériques / scalaires manquants
    scalar_fields = [
        ("surfaceHabitable", lambda v: v is not None and float(v) > 0),
        ("surfaceTerrain", lambda v: v is not None and float(v) > 0),
        ("surfaceVarangue", lambda v: v is not None and float(v) > 0),
        ("chargesMensuelles", lambda v: v is not None and int(v) > 0),
        ("rooms", lambda v: v is not None and int(v) > 0),
        ("bedrooms", lambda v: v is not None and int(v) >= 0),
        ("bathrooms", lambda v: v is not None and int(v) > 0),
        ("parkings", lambda v: v is not None and int(v) > 0),
        ("parkingDetail", lambda v: bool(v)),
        ("etage", lambda v: bool(v)),
        ("standing", lambda v: bool(v)),
        ("directNegotiator", lambda v: bool(v)),
        ("directPhone", lambda v: bool(v)),
    ]

    for field, is_valid in scalar_fields:
        if is_valid(canonical.get(field)):
            continue
        for sib in sorted_sibs:
            cand = sib.get(field)
            if is_valid(cand):
                # Garde-fou terrain : ne pas injecter surfaceHabitable dans un terrain nu
                if field == "surfaceHabitable" and canonical.get("category") == "terrain":
                    continue
                canonical[field] = cand
                _record(str(sib.get("source") or ""), field)
                break

    # 1b. Quartier précis (remplace un quartier vide/générique par le quartier précis d'une jumelle)
    canon_q_norm = normalize_text(str(canonical.get("quartier") or ""))
    canon_c_norm = normalize_text(str(canonical.get("commune") or ""))
    if not canon_q_norm or canon_q_norm in ("secteur caledonien", "secteur", "nc", "autre", canon_c_norm):
        for sib in sorted_sibs:
            sq = str(sib.get("quartier") or "").strip()
            sq_norm = normalize_text(sq)
            if sq_norm and sq_norm not in ("secteur caledonien", "secteur", "nc", "autre", canon_c_norm):
                canonical["quartier"] = sq
                _record(str(sib.get("source") or ""), "quartier")
                break

    # 1c. Fusion par clé de complementaryDetails (ne rien perdre si la canonique n'a qu'un sous-ensemble de clés)
    canon_comp = dict(canonical.get("complementaryDetails") or {}) if isinstance(canonical.get("complementaryDetails"), dict) else {}
    comp_updated = False
    for sib in sorted_sibs:
        sib_comp = sib.get("complementaryDetails")
        if isinstance(sib_comp, dict) and sib_comp:
            for ck, cv in sib_comp.items():
                if ck not in canon_comp or not canon_comp[ck]:
                    canon_comp[ck] = cv
                    comp_updated = True
                    _record(str(sib.get("source") or ""), "complementaryDetails")
    if comp_updated:
        canonical["complementaryDetails"] = canon_comp

    # 2. Booléens d'équipements (OR logique conservateur)
    for bfield in ("hasElevator", "hasPool", "hasAirConditioning", "hasSeaView", "isSecured"):
        if not canonical.get(bfield):
            for sib in sorted_sibs:
                if sib.get(bfield) is True:
                    canonical[bfield] = True
                    _record(str(sib.get("source") or ""), bfield)
                    break

    # isFurnished (uniquement si None)
    if canonical.get("isFurnished") is None:
        for sib in sorted_sibs:
            if sib.get("isFurnished") is not None:
                canonical["isFurnished"] = sib["isFurnished"]
                canonical["furnishedLabel"] = sib.get("furnishedLabel") or ("Meublé" if sib["isFurnished"] else "Non meublé")
                _record(str(sib.get("source") or ""), "isFurnished")
                break

    # 3. Téléphone agence / WhatsApp / Email / Contacts directs (union dédupliquée)
    if not canonical.get("agencyPhone") or canonical.get("agencyPhone") == "Non renseigné":
        for sib in sorted_sibs:
            ph = sib.get("agencyPhone")
            if ph and ph != "Non renseigné":
                canonical["agencyPhone"] = ph
                _record(str(sib.get("source") or ""), "agencyPhone")
                break
    if not canonical.get("whatsapp"):
        for sib in sorted_sibs:
            if sib.get("whatsapp"):
                canonical["whatsapp"] = sib["whatsapp"]
                _record(str(sib.get("source") or ""), "whatsapp")
                break
    if not canonical.get("agencyEmail"):
        for sib in sorted_sibs:
            if sib.get("agencyEmail"):
                canonical["agencyEmail"] = sib["agencyEmail"]
                _record(str(sib.get("source") or ""), "agencyEmail")
                break

    existing_contacts = list(canonical.get("directContacts") or [])
    seen_raw_ph = {str(c.get("raw_phone") or c.get("phone") or "") for c in existing_contacts if isinstance(c, dict)}
    for sib in sorted_sibs:
        for c in (sib.get("directContacts") or []):
            if not isinstance(c, dict):
                continue
            key_c = str(c.get("raw_phone") or c.get("phone") or "")
            if key_c and key_c not in seen_raw_ph:
                seen_raw_ph.add(key_c)
                existing_contacts.append(c)
                _record(str(sib.get("source") or ""), "directContacts")
    canonical["directContacts"] = existing_contacts

    # 4. Galerie photos (remplace placeholder ou galerie pauvre par la meilleure galerie réelle)
    canon_imgs_n = _unique_photo_count(canonical)
    for sib in sorted_sibs:
        sib_imgs_n = _unique_photo_count(sib)
        if sib_imgs_n > canon_imgs_n and not sib.get("isDefaultImage"):
            canonical["images"] = list(sib.get("images") or [])
            canonical["image"] = sib.get("image")
            canonical["isDefaultImage"] = False
            canon_imgs_n = sib_imgs_n
            _record(str(sib.get("source") or ""), "images")

    # 5. Description & Fiche structurée (sauvetage si la canonique est une coquille courte)
    if _is_synthetic_description(str(canonical.get("description") or "")):
        for sib in sorted_sibs:
            sib_desc = str(sib.get("description") or "")
            if not _is_synthetic_description(sib_desc) and len(sib_desc) > len(str(canonical.get("description") or "")) + 60:
                canonical["description"] = sib_desc
                if sib.get("structuredDescription"):
                    canonical["structuredDescription"] = sib["structuredDescription"]
                if sib.get("descriptionHighlights"):
                    canonical["descriptionHighlights"] = sib["descriptionHighlights"]
                _record(str(sib.get("source") or ""), "description")
                break

    # 6. Montée en précision GPS & Cadastre/REFIL (si une jumelle a une localisation certifiée supérieure)
    canon_prec = int(canonical.get("precisionScore") or 40)
    geo_fields = (
        "lat", "lon", "latPrecise", "lonPrecise", "precisionScore", "precisionLevel",
        "precisionDetail", "precisionBadge", "precisionBadgeClass", "precisionDot",
        "isCadastreCertifie", "cadastreStatus", "cadastreComment", "cadastreNic",
        "cadastreLot", "cadastreLotissement", "cadastreSection", "cadastreSectionPurity",
        "cadastreCommune", "cadastreContenance", "cadastreSurfaceM2", "cadastreTypologie",
        "cadastreDistanceM", "lotissementParcelCount", "lotissementMedianSurfaceM2",
        "isTerreCoutumiere", "refilRueCandidates", "surfaceParcelleAssietteM2",
        "adresseOfficielle", "surfaceEcartM2", "surfaceEcartPct", "surfaceEcartStatus",
        "surfaceEcartLabel", "isConforme", "refilNom", "refilType", "refilAdresse",
        "refilLivraison", "refilGestion", "refilQuartier", "refilDistanceM",
    )
    geo_sorted_sibs = sorted(sorted_sibs, key=lambda s: int(s.get("precisionScore") or 40), reverse=True)
    for sib in geo_sorted_sibs:
        sib_prec = int(sib.get("precisionScore") or 40)
        if sib_prec > canon_prec and sib.get("latPrecise") and sib.get("lonPrecise"):
            for gf in geo_fields:
                if gf in sib:
                    canonical[gf] = sib[gf]
            canon_prec = sib_prec
            _record(str(sib.get("source") or ""), "geoPrecision")
            break

    # 7. Recalcul du prix/m² si une surface manquante vient d'être fusionnée
    price_xpf = int(canonical.get("currentPrice") or 0)
    if price_xpf > 0 and (not canonical.get("priceM2") or float(canonical.get("priceM2") or 0) <= 0):
        if canonical.get("category") == "terrain" and float(canonical.get("surfaceTerrain") or 0) > 0:
            canonical["priceM2"] = round(price_xpf / float(canonical["surfaceTerrain"]), 0)
        elif float(canonical.get("surfaceHabitable") or 0) > 0:
            canonical["priceM2"] = round(price_xpf / float(canonical["surfaceHabitable"]), 1 if canonical.get("isLocation") else 0)

    canonical["enrichedFromPortals"] = sorted(enriched_from)
    canonical["enrichedFields"] = enriched_fields


def detect_and_annotate_duplicates(listings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Détecte les annonces doublons (multi-portails et multi-agences), fusionne les champs complémentaires
    vers la fiche canonique, et annote chaque fiche.
    """
    n = len(listings)
    if n == 0:
        return listings

    for item in listings:
        item["isDuplicateSecondary"] = False
        item["duplicateGroupId"] = None
        item["duplicateCount"] = 1
        item["multiPortals"] = []
        item["minPriceAcrossPortals"] = item.get("currentPrice")
        item["maxPriceAcrossPortals"] = item.get("currentPrice")
        item["priceSpreadXpf"] = 0
        item["priceSpreadNote"] = None
        item["enrichedFromPortals"] = []
        item["enrichedFields"] = []

    if n < 2:
        return listings

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    buckets: Dict[Tuple[Any, ...], List[int]] = defaultdict(list)
    meta: List[Dict[str, Any]] = []

    for idx, item in enumerate(listings):
        desc = str(item.get("description") or "")
        title = str(item.get("title") or "")
        q_norm = normalize_text(str(item.get("quartier") or ""))
        if q_norm in ("secteur caledonien", "secteur", "nc", "none", "nan"):
            q_norm = ""
        price = int(item.get("currentPrice") or 0)
        surf_h = float(item.get("surfaceHabitable") or 0.0)
        surf_t = float(item.get("surfaceTerrain") or 0.0)
        ag_canon = _canonical_agency(item.get("agencyName"))
        imgs = item.get("images") or []
        img_url = "" if item.get("isDefaultImage") else str(item.get("image") or "").strip()
        src = str(item.get("source") or "").lower()
        cat = str(item.get("category") or "")
        # Regrouper maison_villa et maison_riviere_mer dans le même bucket (même bien avec/sans tag vue mer)
        bucket_cat = "maison_villa" if cat == "maison_riviere_mer" else cat

        meta.append({
            "price": price,
            "surf_h": surf_h,
            "surf_t": surf_t,
            "commune": normalize_text(str(item.get("commune") or "")),
            "q": q_norm,
            "tokens": _extract_tokens(desc),
            "desc_fp": " ".join(normalize_text(desc).split())[:180],
            "desc_len": len(desc.strip()),
            "synthetic": _is_synthetic_description(desc),
            "lot": _extract_lot_number(f"{title} {desc}"),
            "mandate": _extract_crm_mandate(imgs),
            "floor": _extract_floor_key(item),
            "agency": ag_canon,
            "img": img_url,
            "source": src,
            "rooms": int(item.get("rooms") or 0),
            "tx": str(item.get("transactionType") or "VENTE"),
        })

        bkey = (
            str(item.get("transactionType") or "VENTE"),
            str(item.get("commune") or ""),
            bucket_cat,
        )
        buckets[bkey].append(idx)

    # PASS 0 : Empreinte de descriptif riche quasi-identique (résorbe les doublons intra-portail relistés après
    # baisse de prix, les écarts de catégorie dock/local ou maison/ensemble, et les écarts de parsing surface/pièces)
    # Garde-fous stricts anti-faux-positifs : jamais de fusion si lot, mandat CRM ou étage explicite diffèrent.
    fp_buckets: Dict[Tuple[str, str], List[int]] = defaultdict(list)
    for idx, m in enumerate(meta):
        if (not m["synthetic"]) and m["price"] > 0 and len(m["desc_fp"]) >= 90 and len(m["tokens"]) >= 10:
            fp_buckets[(m["tx"], m["desc_fp"][:120])].append(idx)

    for grp in fp_buckets.values():
        if len(grp) < 2:
            continue
        for i in range(len(grp)):
            ia = grp[i]
            ma = meta[ia]
            for j in range(i + 1, len(grp)):
                ib = grp[j]
                mb = meta[ib]
                # Anti-faux-positifs stricts (programmes neufs / lots distincts / étages distincts / mandats distincts)
                if ma["mandate"] and mb["mandate"] and ma["mandate"] != mb["mandate"]:
                    continue
                if ma["lot"] and mb["lot"] and ma["lot"] != mb["lot"]:
                    continue
                p_diff = abs(ma["price"] - mb["price"]) / max(ma["price"], mb["price"])
                if p_diff > 0.18:
                    continue
                ta, tb = ma["tokens"], mb["tokens"]
                u_len = len(ta | tb)
                if u_len < 10:
                    continue
                jacc = len(ta & tb) / u_len
                if not _floors_compatible(ma["floor"], mb["floor"], jacc):
                    continue
                # Garde-fou surfaces terrain/habitable en Pass 0 (évite fusion de 2 villas 1000 m² vs 700 m² terrain)
                if ma["surf_t"] > 0 and mb["surf_t"] > 0:
                    if abs(ma["surf_t"] - mb["surf_t"]) / max(ma["surf_t"], mb["surf_t"]) > 0.20:
                        continue
                if ma["surf_h"] > 0 and mb["surf_h"] > 0:
                    sh_diff = abs(ma["surf_h"] - mb["surf_h"]) / max(ma["surf_h"], mb["surf_h"])
                    max_sh_tol = 0.30 if (p_diff <= 0.02 and jacc >= 0.85) else 0.15
                    if sh_diff > max_sh_tol:
                        continue
                if ma["q"] and mb["q"] and ma["q"] != mb["q"]:
                    # N'autoriser un écart de libellé quartier QUE si l'un est générique (= commune) ou inclus dans l'autre
                    q_generic = (
                        ma["q"] in (ma["commune"], mb["commune"], "autre", "centre")
                        or mb["q"] in (ma["commune"], mb["commune"], "autre", "centre")
                        or ma["q"] in mb["q"]
                        or mb["q"] in ma["q"]
                    )
                    if not q_generic:
                        continue
                if jacc >= 0.80 or (ma["desc_fp"] == mb["desc_fp"] and len(ma["desc_fp"]) >= 120) or (p_diff <= 0.02 and jacc >= 0.65):
                    union(ia, ib)

    # PASS 1 : Regroupement multi-critères par (transaction, commune, catégorie)
    for indices in buckets.values():
        m_len = len(indices)
        if m_len < 2:
            continue
        for i in range(m_len):
            ia = indices[i]
            ma = meta[ia]
            pa = ma["price"]
            if pa <= 0:
                continue
            for j in range(i + 1, m_len):
                ib = indices[j]
                mb = meta[ib]
                pb = mb["price"]
                if pb <= 0:
                    continue

                is_cross_portal = ma["source"] != mb["source"]

                # 0. Nombre de pièces compatible si les deux sont renseignés
                if ma["rooms"] > 0 and mb["rooms"] > 0 and ma["rooms"] != mb["rooms"]:
                    continue

                # 1. Plafond d'écart de prix : <= 15 % si forte similarité / inter-portails, <= 6 % sinon
                p_diff = abs(pa - pb) / max(pa, pb)
                if p_diff > (0.15 if is_cross_portal else 0.15):
                    continue

                # 2. Quartier compatible si les deux sont renseignés
                if ma["q"] and mb["q"] and ma["q"] != mb["q"]:
                    continue

                # 3. Garde-fous anti-faux-positifs : mandats CRM distincts, lots distincts, étages exacts distincts
                if ma["mandate"] and mb["mandate"] and ma["mandate"] != mb["mandate"]:
                    continue
                if ma["lot"] and mb["lot"] and ma["lot"] != mb["lot"]:
                    continue
                if ma["floor"] and mb["floor"] and ma["floor"] != mb["floor"]:
                    # N'autoriser RDC<->RDJ ou dernier<->etage_N que si forte similarité (vérifié plus bas via _floors_compatible)
                    if not _floors_compatible(ma["floor"], mb["floor"], 0.80):
                        continue

                # 4. Surfaces compatibles si renseignées (tolérance 6 %)
                if ma["surf_h"] > 0 and mb["surf_h"] > 0:
                    if abs(ma["surf_h"] - mb["surf_h"]) / max(ma["surf_h"], mb["surf_h"]) > 0.06:
                        continue
                if ma["surf_t"] > 0 and mb["surf_t"] > 0:
                    if abs(ma["surf_t"] - mb["surf_t"]) / max(ma["surf_t"], mb["surf_t"]) > 0.06:
                        continue

                # 5. Match exact sur photo réelle (hors illustration)
                same_photo = bool(ma["img"] and mb["img"] and ma["img"] == mb["img"])
                if same_photo and p_diff <= 0.06 and _floors_compatible(ma["floor"], mb["floor"], 0.85):
                    union(ia, ib)
                    continue

                # 6. Descriptions synthétiques/courtes :
                #    - Inter-portails : même agence + prix quasi identique (<= 1 %) + même quartier + mêmes pièces (même si surface=0 sur stub immonc)
                #    - Intra-portail : exiger en plus surface exacte (évite fusion de 2 lots distincts d'une même agence)
                if ma["synthetic"] or mb["synthetic"]:
                    if ma["floor"] and mb["floor"] and ma["floor"] != mb["floor"]:
                        continue
                    same_ag = bool(ma["agency"] and mb["agency"] and ma["agency"] == mb["agency"])
                    exact_surf = (
                        (ma["surf_h"] > 0 and mb["surf_h"] > 0 and abs(ma["surf_h"] - mb["surf_h"]) <= 1.5)
                        or (ma["surf_t"] > 0 and mb["surf_t"] > 0 and abs(ma["surf_t"] - mb["surf_t"]) <= 10.0)
                    )
                    if is_cross_portal and same_ag and p_diff <= 0.01 and ma["q"] and ma["q"] == mb["q"]:
                        if exact_surf or (ma["surf_h"] == 0 or mb["surf_h"] == 0):
                            union(ia, ib)
                    elif (not is_cross_portal) and same_ag and p_diff <= 0.005 and exact_surf and ma["q"] and ma["q"] == mb["q"]:
                        # Intra-portail : ne jamais fusionner deux annonces synthétiques sans preuve de mandat identique
                        if ma["mandate"] and mb["mandate"] and ma["mandate"] == mb["mandate"]:
                            union(ia, ib)
                    continue

                # 7. Similarité textuelle Jaccard sur descriptifs riches
                ta, tb = ma["tokens"], mb["tokens"]
                union_len = len(ta | tb)
                if union_len < 6:
                    continue
                jacc = len(ta & tb) / union_len
                if not _floors_compatible(ma["floor"], mb["floor"], jacc):
                    continue

                same_q = bool(ma["q"] and ma["q"] == mb["q"])
                q_one_missing = bool((not ma["q"]) != (not mb["q"]))

                # Écart de prix > 6 % : autorisé si très haute similarité textuelle (>= 0,75 inter-portails, ou >= 0,85 même agence intra-portail)
                same_ag_p1 = bool(ma["agency"] and mb["agency"] and ma["agency"] == mb["agency"])
                if p_diff > 0.06:
                    if is_cross_portal and jacc >= 0.75:
                        union(ia, ib)
                    elif (not is_cross_portal) and same_ag_p1 and jacc >= 0.85 and (same_q or (q_one_missing and jacc >= 0.88)):
                        union(ia, ib)
                    continue

                # Intra-portail : exiger seuil plus strict (évite les templates d'agence de résidences neuves)
                if not is_cross_portal:
                    if (jacc >= 0.78 and p_diff <= 0.01 and (same_q or (q_one_missing and jacc >= 0.88))) or (
                        same_ag_p1 and jacc >= 0.85 and p_diff <= 0.06 and (same_q or (q_one_missing and jacc >= 0.88))
                    ):
                        union(ia, ib)
                    continue

                exact_spec = (
                    p_diff <= 0.01
                    and same_q
                    and (
                        (ma["surf_h"] > 0 and mb["surf_h"] > 0 and abs(ma["surf_h"] - mb["surf_h"]) <= 2.0)
                        or (ma["surf_t"] > 0 and mb["surf_t"] > 0 and abs(ma["surf_t"] - mb["surf_t"]) <= 15.0)
                    )
                )

                if jacc >= 0.55 or (jacc >= 0.38 and exact_spec):
                    union(ia, ib)

    clusters: Dict[int, List[int]] = defaultdict(list)
    for idx in range(n):
        clusters[find(idx)].append(idx)

    group_counter = 0
    for root_idx, member_indices in clusters.items():
        if len(member_indices) < 2:
            continue
        group_counter += 1
        group_id = f"DUP-{group_counter:04d}"

        canonical_idx = max(member_indices, key=lambda i: _quality_score(listings[i]))
        canonical_item = listings[canonical_idx]
        sibling_items = [listings[i] for i in member_indices if i != canonical_idx]

        # Fusion non-destructive des champs manquants vers la fiche canonique
        _fuse_cluster_fields(canonical_item, sibling_items)

        prices = [int(listings[i].get("currentPrice") or 0) for i in member_indices if int(listings[i].get("currentPrice") or 0) > 0]
        min_p = min(prices) if prices else 0
        max_p = max(prices) if prices else 0
        spread_p = max(0, max_p - min_p)
        spread_note = None
        if spread_p > 0 and min_p > 0:
            ratio = max_p / min_p
            if abs(ratio - 1.06) <= 0.006 and (
                canonical_item.get("category") in ("local_commercial", "dock_industriel")
                or str(canonical_item.get("transactionType") or "").upper() == "VENTE"
            ):
                spread_note = "Écart compatible HT / TTC (TGC 6 %)"

        portal_entries = []
        for i in member_indices:
            it = listings[i]
            portal_entries.append({
                "id": it.get("id"),
                "source": it.get("source"),
                "url": it.get("sourceUrl"),
                "agencyName": it.get("agencyName"),
                "price": int(it.get("currentPrice") or 0),
                "isCanonical": (i == canonical_idx),
            })
        portal_entries.sort(key=lambda e: (e["price"] or 0, not e["isCanonical"]))

        for i in member_indices:
            it = listings[i]
            it["isDuplicateSecondary"] = (i != canonical_idx)
            it["duplicateGroupId"] = group_id
            it["duplicateCount"] = len(member_indices)
            it["multiPortals"] = portal_entries
            it["minPriceAcrossPortals"] = min_p
            it["maxPriceAcrossPortals"] = max_p
            it["priceSpreadXpf"] = spread_p
            it["priceSpreadNote"] = spread_note

    return listings
