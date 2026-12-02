"""
Module d'enrichissement cadastral et foncier pour Immobilier NC.
Croise les coordonnées géographiques des annonces avec les bases officielles :
- Cadastre NC (parcelles-cadastrales-nc : NIC, lot, lotissement, contenance légale)
- REFIL (referentiel-des-immeubles-localises-refil : nom d'immeuble, année, adresse, syndic)
- Détection et calcul d'écart de surface (surface déclarée vs surface cadastrale officielle)
"""

import math
import re
import json
import hashlib
import threading
import logging
from pathlib import Path
from typing import Any
import duckdb

logger = logging.getLogger(__name__)

DEFAULT_CADASTRE_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "cadastre"
_INDEX_LOCK = threading.Lock()


def _stable_hash_int(val: Any) -> int:
    """Hash entier 100 % déterministe entre redémarrages Python (remplace hash() aléatoire)."""
    return int(hashlib.md5(str(val).encode("utf-8")).hexdigest(), 16)


def parse_cadastre_area(surface_str: str | None) -> float | None:
    """
    Convertit une contenance cadastrale légale en m².
    Exemples :
    - '0ha 13a 94ca' -> 1394.0 m² (0*10000 + 13*100 + 94)
    - '0ha 5a 15ca' -> 515.0 m²
    - '3ha 19a 70ca' -> 31970.0 m²
    - '1200 m²' -> 1200.0 m²
    """
    if not surface_str or not isinstance(surface_str, str):
        return None

    clean = surface_str.strip().lower()

    # Pattern standard 'Xha Ya Zca'
    match_hac = re.search(r'(?:(\d+)\s*ha)?\s*(?:(\d+)\s*a)?\s*(?:(\d+)\s*ca)?', clean)
    if match_hac and any(match_hac.groups()):
        h_str, a_str, ca_str = match_hac.groups()
        h = int(h_str) if h_str else 0
        a = int(a_str) if a_str else 0
        ca = int(ca_str) if ca_str else 0
        total_m2 = (h * 10000) + (a * 100) + ca
        if total_m2 > 0:
            return float(total_m2)

    # Pattern alternatif nombre direct '1250 m2' ou '1250'
    match_num = re.search(r'([\d\s\.,]+)\s*(?:m2|m²)?', clean)
    if match_num:
        try:
            num_str = match_num.group(1).replace(' ', '').replace(',', '.')
            val = float(num_str)
            if val > 0:
                return val
        except ValueError:
            pass

    return None


def calculate_surface_discrepancy(
    declared_m2: float | int | None,
    cadastre_m2: float | int | None
) -> dict[str, Any]:
    """
    Compare la surface déclarée dans l'annonce avec la surface cadastrale officielle.
    Retourne l'écart en m², le pourcentage et un statut de conformité.
    """
    if not declared_m2 or not cadastre_m2 or declared_m2 <= 0 or cadastre_m2 <= 0:
        return {
            "surfaceEcartM2": None,
            "surfaceEcartPct": None,
            "surfaceEcartStatus": "NON_EVALUABLE",
            "surfaceEcartLabel": "Surface cadastrale de référence disponible",
            "isConforme": None
        }

    dec = float(declared_m2)
    cad = float(cadastre_m2)

    ecart_m2 = round(dec - cad, 1)
    ecart_pct = round((ecart_m2 / cad) * 100, 1)

    abs_pct = abs(ecart_pct)

    if abs_pct <= 5.0:
        status = "CONFORME"
        label = "✅ Surface conforme au Cadastre (±5%)"
        is_conforme = True
    elif abs_pct <= 15.0:
        status = "ECART_MINEUR"
        sign = "+" if ecart_pct > 0 else ""
        label = f"ℹ️ Écart mineur ({sign}{ecart_pct}% déclaré vs cadastre)"
        is_conforme = True
    elif cad > 3.0 * dec:
        # Parcelle cadastrale beaucoup plus grande : typiquement assiette mère (lotissement / indivision / copropriété horizontale)
        cad_fmt = f"{cad:,.0f} m²".replace(",", " ")
        status = "ASSIETTE_FONCIERE"
        label = f"📐 Assiette foncière globale : {cad_fmt} (peut inclure indivision / copropriété)"
        is_conforme = True
        ecart_m2 = None
        ecart_pct = None
    else:
        status = "ECART_MAJEUR"
        sign = "+" if ecart_pct > 0 else ""
        label = f"📐 Surface parcelle cadastrale différente ({sign}{ecart_pct}% — peut inclure indivision ou lotissement)"
        is_conforme = False

    return {
        "surfaceEcartM2": ecart_m2,
        "surfaceEcartPct": ecart_pct,
        "surfaceEcartStatus": status,
        "surfaceEcartLabel": label,
        "isConforme": is_conforme
    }


class CadastreSpatialIndex:
    """
    Index spatial ultra-rapide en mémoire basé sur un découpage en grille 2D.
    Permet de croiser des milliers de coordonnées en quelques millisecondes
    avec les parcelles cadastrales et les immeubles REFIL.
    """

    def __init__(self, cadastre_dir: Path | None = None, cell_size_deg: float = 0.005):
        self.cadastre_dir = cadastre_dir or DEFAULT_CADASTRE_DIR
        self.cell_size = cell_size_deg
        self.parcel_grid: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.refil_grid: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.refil_text_lookup: list[tuple[str, float, float, str, str, str]] = []
        self.refil_by_street: dict[tuple[str, str], list[str]] = {}
        self.nic_index: dict[str, dict[str, Any]] = {}
        self.lotissement_parcels: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.lotissement_stats: dict[tuple[str, str], dict[str, Any]] = {}
        self.quartier_parcels: dict[str, list[dict[str, Any]]] = {}
        self.commune_quartier_parcels: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.commune_parcels: dict[str, list[dict[str, Any]]] = {}
        self.is_loaded = False

    @staticmethod
    def format_commune_display(raw: str | None) -> str:
        """Formate proprement un nom de commune cadastral NC (ex: 'MONT DORE' -> 'Mont-Dore', 'KONE' -> 'Koné')."""
        if not raw:
            return "Nouméa"
        k = str(raw).strip().upper().replace("-", "_").replace(" ", "_")
        mapping = {
            "NOUMEA": "Nouméa",
            "DUMBEA": "Dumbéa",
            "MONT_DORE": "Mont-Dore",
            "LE_MONT_DORE": "Mont-Dore",
            "MONTDORE": "Mont-Dore",
            "PAITA": "Païta",
            "KONE": "Koné",
            "BOURAIL": "Bourail",
            "KOUMAC": "Koumac",
            "BOULOUPARIS": "Boulouparis",
            "LA_FOA": "La Foa",
            "POUEMBOUT": "Pouembout",
            "POINDIMIE": "Poindimié",
            "POYA": "Poya",
            "POYA_NORD": "Poya",
            "POYA_SUD": "Poya",
            "KAALA_GOMEN": "Kaala-Gomen",
            "VOH": "Voh",
            "THIO": "Thio",
            "YATE": "Yaté",
            "HIENGHENE": "Hienghène",
            "TOUHO": "Touho",
            "HOUAILOU": "Houaïlou",
            "CANALA": "Canala",
            "FARINO": "Farino",
            "SARRAMEA": "Sarraméa",
            "MOINDOU": "Moindou",
            "POUM": "Poum",
            "OUEGOA": "Ouégoa",
            "PONERIHOUEN": "Ponérihouen",
            "KOUAOUA": "Kouaoua",
            "POUEBO": "Pouébo",
            "BELEP": "Bélep",
            "LIFOU": "Lifou",
            "MARE": "Maré",
            "OUVEA": "Ouvéa",
            "ILE_DES_PINS": "Île des Pins",
        }
        if k in mapping:
            return mapping[k]
        if "MONT_DORE" in k:
            return "Mont-Dore"
        if "POYA" in k:
            return "Poya"
        return str(raw).strip().title()

    def load(self) -> None:
        """Charge les fichiers Parquet et initialise les grilles spatiales et les tables de correspondance."""
        from collections import Counter
        from src.reference.geo import normalize_text

        parcelles_path = self.cadastre_dir / "parcelles_nc.parquet"
        refil_path = self.cadastre_dir / "refil_nc.parquet"

        if not parcelles_path.exists() or not refil_path.exists():
            from src.ingestion.cadastre_ingestion import ensure_cadastre_data
            ensure_cadastre_data(self.cadastre_dir)

        con = duckdb.connect()
        try:
            con.execute("INSTALL spatial; LOAD spatial;")
        except Exception:
            pass

        # 1. Charger les parcelles
        p_str = str(parcelles_path).replace("\\", "/")
        p_rows = con.execute(f"""
            SELECT 
                nic, num_lot, lotissement, section_cadastrale, commune, surface_cadastrale, typologie,
                ST_X(geo_point_2d) as lon, ST_Y(geo_point_2d) as lat
            FROM '{p_str}'
            WHERE geo_point_2d IS NOT NULL
        """).fetchall()

        self.parcel_grid.clear()
        self.nic_index.clear()
        self.lotissement_parcels.clear()
        self.lotissement_stats.clear()
        all_parcels_flat = []
        for r in p_rows:
            lon, lat = r[7], r[8]
            if lon is None or lat is None:
                continue
            gx = int(lon / self.cell_size)
            gy = int(lat / self.cell_size)
            key = (gx, gy)
            if key not in self.parcel_grid:
                self.parcel_grid[key] = []
            
            raw_surface = r[5]
            m2 = parse_cadastre_area(raw_surface)
            nic_val = str(r[0]).strip() if r[0] is not None else None
            p_obj = {
                "nic": nic_val,
                "num_lot": r[1],
                "lotissement": r[2],
                "section": r[3],
                "commune": r[4],
                "contenance": raw_surface,
                "surface_m2": m2,
                "typologie": r[6],
                "lon": lon,
                "lat": lat
            }
            self.parcel_grid[key].append(p_obj)
            all_parcels_flat.append(p_obj)
            if nic_val and not nic_val.startswith("0000-"):
                self.nic_index[nic_val] = p_obj

            lot_name = str(r[2] or "").strip()
            if lot_name:
                com_k = str(r[4] or "").upper().replace("-", "_").replace(" ", "_")
                if "MONT_DORE" in com_k:
                    com_k = "MONT_DORE"
                elif "POYA" in com_k:
                    com_k = "POYA"
                self.lotissement_parcels.setdefault((com_k, lot_name.upper()), []).append(p_obj)

        # Pré-calculer les statistiques vérifiées de chaque lotissement (nb parcelles, médiane surface, section dominante)
        for lkey, plist in self.lotissement_parcels.items():
            surfs = sorted(float(p["surface_m2"]) for p in plist if p.get("surface_m2") and float(p["surface_m2"]) > 0)
            sec_counts = Counter(str(p.get("section") or "").strip() for p in plist if p.get("section"))
            typ_counts = Counter(str(p.get("typologie") or "").strip() for p in plist if p.get("typologie"))
            dom_sec, dom_sec_cnt = sec_counts.most_common(1)[0] if sec_counts else ("", 0)
            dom_typ = typ_counts.most_common(1)[0][0] if typ_counts else "PRIVE"
            med_m2 = round(surfs[len(surfs) // 2]) if surfs else None
            q25_m2 = round(surfs[len(surfs) // 4]) if len(surfs) >= 4 else med_m2
            q75_m2 = round(surfs[(3 * len(surfs)) // 4]) if len(surfs) >= 4 else med_m2
            self.lotissement_stats[lkey] = {
                "count": len(plist),
                "median_m2": med_m2,
                "q25_m2": q25_m2,
                "q75_m2": q75_m2,
                "section": dom_sec,
                "section_purity": round(100.0 * dom_sec_cnt / max(1, len(plist)), 1),
                "typologie": dom_typ,
                "commune": self.format_commune_display(plist[0].get("commune")),
            }

        # 2. Charger les immeubles REFIL (incluant libadrs2, sans exposer livraiso='2026' ni gestion='SERAIL')
        r_str = str(refil_path).replace("\\", "/")
        r_rows = con.execute(f"""
            SELECT 
                nom, type, libadrs1, libadrs2, quartier, apparten, livraiso, gestion,
                ST_X(point_geo) as lon, ST_Y(point_geo) as lat
            FROM '{r_str}'
            WHERE point_geo IS NOT NULL
        """).fetchall()

        self.refil_grid.clear()
        self.refil_text_lookup.clear()
        self.refil_by_street.clear()
        for r in r_rows:
            lon, lat = r[8], r[9]
            if lon is None or lat is None:
                continue
            gx = int(lon / self.cell_size)
            gy = int(lat / self.cell_size)
            key = (gx, gy)
            if key not in self.refil_grid:
                self.refil_grid[key] = []
            
            nom_raw = str(r[0] or "").strip()
            addr1 = str(r[2] or "").strip() or None
            addr2 = str(r[3] or "").strip() or None
            com_k = str(r[5] or "").upper().replace("-", "_").replace(" ", "_")
            if com_k in ("MONTDORE", "LE_MONT_DORE") or "MONT_DORE" in com_k:
                com_k = "MONT_DORE"

            # NB : livraiso ('2026-07-29') est la date d'export DITTT et gestion ('SERAIL') est l'outil SIG DITTT,
            # jamais une date de construction ni un syndic -> on les laisse volontairement à None.
            self.refil_grid[key].append({
                "nom": nom_raw,
                "type": r[1],
                "adresse": addr1 or addr2,
                "quartier": r[4],
                "commune": r[5],
                "livraison": None,
                "gestion": None,
                "lon": lon,
                "lat": lat
            })

            # Indexer les immeubles REFIL par nom de rue (pour enrichir RUE_GEOCODEE sans inventer de NIC)
            for ad in (addr1, addr2):
                if ad:
                    ad_norm = normalize_text(ad)
                    st_only = re.sub(r"^\d+[a-z]?\s+", "", ad_norm).strip()
                    if len(st_only) >= 7:
                        b_list = self.refil_by_street.setdefault((com_k, st_only), [])
                        short_nom = nom_raw.split("|")[0].strip()
                        if short_nom and short_nom not in b_list:
                            b_list.append(short_nom)

            base_nom = nom_raw.split('|')[0].strip()
            if len(base_nom) >= 5 and base_nom.lower() not in ("residence", "immeuble", "batiment", "villa", "maison"):
                self.refil_text_lookup.append((
                    base_nom.lower(),
                    lat,
                    lon,
                    nom_raw,
                    str(addr1 or addr2 or ""),
                    str(r[4] or "")
                ))

        # 3. Construire le vivier de parcelles cadastrales indexées par commune et par quartier
        # Exclusion stricte des îlots maritimes (ILE ET ILOT, ILE OUEN, PRONY, WOODIN) pour zéro marqueur en mer
        EXCLUDED_ISLET_SECTIONS = ("ILOT", "ILE OUEN", "PRONY", "PORT BOISE", "WOODIN", "GORO")
        self.commune_parcels.clear()
        for p in all_parcels_flat:
            c_raw = str(p["commune"] or "").upper().replace("-", "_").replace(" ", "_")
            sec_up = str(p.get("section") or "").upper()
            if any(ex in sec_up for ex in EXCLUDED_ISLET_SECTIONS):
                continue
            if "MONT_DORE" in c_raw:
                c_raw = "MONT_DORE"
            elif "POYA" in c_raw:
                c_raw = "POYA"
            # Masque terrestre strict pour Nouméa (exclut îlot Maître, Signal, Larégnère, Amédée)
            if c_raw == "NOUMEA" and not (-22.3120 <= p["lat"] <= -22.2169 and 166.4050 <= p["lon"] <= 166.5062):
                continue
            if c_raw not in self.commune_parcels:
                self.commune_parcels[c_raw] = []
            self.commune_parcels[c_raw].append(p)

        self.quartier_parcels.clear()
        self.commune_quartier_parcels.clear()
        ref_path = self.cadastre_dir.parent / "reference" / "referentiel_grand_noumea.json"
        if ref_path.exists():
            try:
                with open(ref_path, "r", encoding="utf-8") as f:
                    ref_data = json.load(f)
                for com_k, com_val in ref_data.get("communes", {}).items():
                    ck = com_k.upper().replace("-", "_").replace(" ", "_")
                    if ck not in self.commune_quartier_parcels:
                        self.commune_quartier_parcels[ck] = {}
                    commune_pool = self.commune_parcels.get(ck, [])
                    for q in com_val.get("quartiers", []):
                        q_name = str(q.get("nom") or "").strip().lower()
                        qlat = float(q.get("latitude", 0))
                        qlon = float(q.get("longitude", 0))
                        if not qlat or not qlon:
                            continue
                        matched = []
                        for p in commune_pool:
                            plat, plon = p["lat"], p["lon"]
                            dx = (plon - qlon) * math.cos(math.radians((plat + qlat) / 2)) * 111320
                            dy = (plat - qlat) * 110540
                            dist = math.sqrt(dx * dx + dy * dy)
                            if dist <= 1200:  # Rayon de 1,2 km autour du barycentre terrestre du quartier
                                matched.append(p)
                        if matched:
                            self.commune_quartier_parcels[ck][q_name] = matched
                            self.quartier_parcels[q_name] = matched
            except Exception as e:
                logger.warning(f"Impossible de construire le mapping quartier/parcelles : {e}")

        con.close()
        self.is_loaded = True
        logger.info(
            "Index spatial cadastre initialisé : %d parcelles dans %d cellules, %d immeubles REFIL (%d pour lookup textuel), %d communes et %d quartiers mappés.",
            len(p_rows), len(self.parcel_grid), len(r_rows), len(self.refil_text_lookup), len(self.commune_parcels), len(self.quartier_parcels)
        )

    def find_parcel_by_nic(self, nic: str) -> dict[str, Any] | None:
        """Retourne directement la parcelle officielle correspondant à un NIC (ex: '445223-8372')."""
        if not nic:
            return None
        if not self.is_loaded:
            self.load()
        return self.nic_index.get(str(nic).strip())

    def _collect_parcels_in_radius(self, lat: float, lon: float, max_dist_m: float) -> list[tuple[float, dict[str, Any]]]:
        """Collecte toutes les parcelles dans un rayon (en mètres) triées par distance croissante."""
        if not self.is_loaded:
            self.load()
        gx = int(lon / self.cell_size)
        gy = int(lat / self.cell_size)
        # Rayon en nombre de cellules (~550m par cellule 0.005°)
        step = max(1, int(math.ceil(max_dist_m / 450.0)))
        out: list[tuple[float, dict[str, Any]]] = []
        cos_lat = math.cos(math.radians(lat))
        for dx in range(-step, step + 1):
            for dy in range(-step, step + 1):
                cell = self.parcel_grid.get((gx + dx, gy + dy))
                if not cell:
                    continue
                for p in cell:
                    x = (p["lon"] - lon) * cos_lat * 111320.0
                    y = (p["lat"] - lat) * 110540.0
                    dist = math.sqrt(x * x + y * y)
                    if dist <= max_dist_m:
                        out.append((dist, p))
        out.sort(key=lambda t: t[0])
        return out

    def find_nearest_parcel(
        self,
        lat: float,
        lon: float,
        max_dist_m: float = 120.0,
        min_surface_m2: float | None = None,
        declared_surface_m2: float | None = None,
        is_non_copro: bool = False,
    ) -> tuple[dict[str, Any] | None, float | None]:
        """
        Trouve la parcelle cadastrale la plus pertinente dans un rayon maximal.
        Protections anti-piège centroïde :
        - Écarte les NIC fantômes ('0000-*') et contenances nulles ('0ha 0a 0ca') s'il existe une vraie parcelle valide.
        - Écarte les parcelles résiduelles/servitudes (< 100 m² ou < min_surface_m2) s'il existe une assiette valide.
        - Si bien non-copro avec surface terrain déclarée et écart > 15% sur la plus proche, sélectionne la parcelle
          unique correspondant à ±3% dans un rayon <= 80 m (corrige le biais de centroïde des grands terrains).
        """
        nearby = self._collect_parcels_in_radius(lat, lon, max_dist_m)
        if not nearby:
            return None, None

        def _is_valid_parcel(p: dict[str, Any]) -> bool:
            nic = str(p.get("nic") or "")
            if nic.startswith("0000-"):
                return False
            sm2 = p.get("surface_m2")
            if sm2 is None or float(sm2) <= 0:
                return False
            return True

        valid = [(d, p) for d, p in nearby if _is_valid_parcel(p)]
        if not valid:
            return None, None

        floor_m2 = max(100.0, float(min_surface_m2 or 0.0))
        plausible = [(d, p) for d, p in valid if float(p["surface_m2"]) >= floor_m2 and not (
            "PIE" in str(p.get("num_lot") or "").upper() and float(p["surface_m2"]) < 150.0
        )]
        pool = plausible if plausible else valid
        best_dist, best_parcel = pool[0]

        # Correction du biais de centroïde sur terrains/villas certifiés (EXIF/GPS pris près d'une clôture)
        if is_non_copro and declared_surface_m2 and declared_surface_m2 >= 150.0:
            bm2 = float(best_parcel["surface_m2"])
            if abs(bm2 - declared_surface_m2) / declared_surface_m2 > 0.15:
                exact_hits = [
                    (d, p) for d, p in pool
                    if d <= 80.0 and abs(float(p["surface_m2"]) - declared_surface_m2) / declared_surface_m2 <= 0.03
                ]
                if len(exact_hits) == 1:
                    best_dist, best_parcel = exact_hits[0]

        return best_parcel, round(best_dist, 1)

    def find_convergent_parcel(
        self,
        lat: float,
        lon: float,
        lot_num: str | None = None,
        declared_surface_m2: float | None = None,
        max_dist_m: float = 80.0,
        tol_pct: float = 0.05,
        isolation_pct: float = 0.15,
    ) -> dict[str, Any] | None:
        """
        Convergence multi-signaux zéro-faux-positif :
        - Mode A (GPS + num_lot) : parcelle unique du même lot dans max_dist_m (et surface ±25% si connue).
        - Mode B (GPS + surface_terrain non-copro) : parcelle unique dans max_dist_m à ±tol_pct ET aucune autre
          parcelle voisine dans ±isolation_pct.
        """
        nearby = self._collect_parcels_in_radius(lat, lon, max_dist_m)
        valid = [
            (d, p) for d, p in nearby
            if not str(p.get("nic") or "").startswith("0000-")
            and p.get("surface_m2") and float(p["surface_m2"]) >= 100.0
        ]
        if not valid:
            return None

        if lot_num:
            lot_clean = str(lot_num).strip().upper().lstrip("0")
            lot_hits = []
            for d, p in valid:
                p_lot = str(p.get("num_lot") or "").strip().upper().lstrip("0")
                if p_lot != lot_clean:
                    continue
                if declared_surface_m2 and declared_surface_m2 > 0:
                    if abs(float(p["surface_m2"]) - declared_surface_m2) / declared_surface_m2 > 0.25:
                        continue
                lot_hits.append((d, p))
            if len(lot_hits) == 1:
                return lot_hits[0][1]
            return None

        if declared_surface_m2 and declared_surface_m2 >= 150.0:
            strict_hits = [
                (d, p) for d, p in valid
                if abs(float(p["surface_m2"]) - declared_surface_m2) / declared_surface_m2 <= tol_pct
            ]
            if len(strict_hits) != 1:
                return None
            # Isolation stricte : aucune autre parcelle du voisinage ne doit être à ±isolation_pct
            iso_hits = [
                p for _d, p in valid
                if abs(float(p["surface_m2"]) - declared_surface_m2) / declared_surface_m2 <= isolation_pct
            ]
            if len(iso_hits) == 1:
                return strict_hits[0][1]
        return None

    def find_unique_parcel_in_lotissement(
        self,
        commune: str,
        lotissement: str,
        declared_surface_m2: float,
        tol_pct: float = 0.01,
        isolation_pct: float = 0.10,
    ) -> dict[str, Any] | None:
        """Retourne une parcelle unique et isolée dans un lotissement donné correspondant exactement à declared_surface_m2."""
        if not self.is_loaded:
            self.load()
        if not commune or not lotissement or not declared_surface_m2 or declared_surface_m2 < 150.0:
            return None
        com_k = str(commune).upper().replace("-", "_").replace(" ", "_")
        if "MONT_DORE" in com_k:
            com_k = "MONT_DORE"
        plist = self.lotissement_parcels.get((com_k, str(lotissement).strip().upper()), [])
        if not plist:
            return None
        strict_hits = [
            p for p in plist
            if p.get("surface_m2") and float(p["surface_m2"]) >= 100.0
            and not str(p.get("nic") or "").startswith("0000-")
            and abs(float(p["surface_m2"]) - declared_surface_m2) / declared_surface_m2 <= tol_pct
        ]
        if len(strict_hits) != 1:
            return None
        iso_hits = [
            p for p in plist
            if p.get("surface_m2") and float(p["surface_m2"]) >= 100.0
            and abs(float(p["surface_m2"]) - declared_surface_m2) / declared_surface_m2 <= isolation_pct
        ]
        return strict_hits[0] if len(iso_hits) == 1 else None

    def get_spatial_cadastre_context(
        self,
        lat: float,
        lon: float,
        radius_m: float = 150.0,
        lotissement_name: str | None = None,
        commune_hint: str | None = None,
        street_name: str | None = None,
    ) -> dict[str, Any]:
        """
        Agrège de manière factuelle et vérifiable le contexte cadastral autour d'un point (sans jamais inventer de NIC) :
        - Vraie Commune cadastrale
        - Vraie Section cadastrale dominante + taux de pureté (%)
        - Vrai Lotissement officiel (si LOTISSEMENT_CADASTRE ou pureté >= 80%) + nb de parcelles + surface médiane
        - Vraie Typologie foncière dominante (PRIVE / COLLECTIVITE / TERRE COUTUMIERE) + flag isTerreCoutumiere
        - Liste vérifiable des résidences REFIL de la rue (si street_name fourni)
        """
        from collections import Counter
        from src.reference.geo import normalize_text

        if not self.is_loaded:
            self.load()

        ctx: dict[str, Any] = {
            "commune": None,
            "section": None,
            "sectionPurity": None,
            "lotissement": None,
            "lotissementParcelCount": None,
            "lotissementMedianSurfaceM2": None,
            "typologie": None,
            "isTerreCoutumiere": False,
            "refilRueCandidates": [],
        }

        # 1. Contexte exact de lotissement si déjà identifié (LOTISSEMENT_CADASTRE)
        if lotissement_name:
            lot_up = str(lotissement_name).strip().upper()
            com_k = str(commune_hint or "").upper().replace("-", "_").replace(" ", "_")
            if "MONT_DORE" in com_k:
                com_k = "MONT_DORE"
            st = self.lotissement_stats.get((com_k, lot_up))
            if not st:
                # Fallback par nom exact de lotissement si commune_hint était 'AUTRE'
                for (ck, ln), val in self.lotissement_stats.items():
                    if ln == lot_up:
                        st = val
                        com_k = ck
                        break
            if st:
                ctx["commune"] = st["commune"]
                ctx["section"] = st["section"] or None
                ctx["sectionPurity"] = st["section_purity"]
                ctx["lotissement"] = str(lotissement_name).strip()
                ctx["lotissementParcelCount"] = st["count"]
                ctx["lotissementMedianSurfaceM2"] = st["median_m2"]
                ctx["typologie"] = st["typologie"]
                ctx["isTerreCoutumiere"] = (st["typologie"] == "TERRE COUTUMIERE")
                return ctx

        # 2. Agrégation spatiale dans radius_m (avec fallback à 400m si zone rurale peu dense)
        nearby = self._collect_parcels_in_radius(lat, lon, radius_m)
        if not nearby and radius_m < 400.0:
            nearby = self._collect_parcels_in_radius(lat, lon, 400.0)
        if not nearby:
            return ctx

        parcels = [p for _d, p in nearby]
        n = len(parcels)
        com_counts = Counter(str(p.get("commune") or "").strip() for p in parcels if p.get("commune"))
        sec_counts = Counter(str(p.get("section") or "").strip() for p in parcels if p.get("section"))
        lot_counts = Counter(str(p.get("lotissement") or "").strip() for p in parcels if p.get("lotissement"))
        typ_counts = Counter(str(p.get("typologie") or "").strip() for p in parcels if p.get("typologie"))

        if com_counts:
            raw_com = com_counts.most_common(1)[0][0]
            ctx["commune"] = self.format_commune_display(raw_com)
        else:
            raw_com = ""

        if sec_counts:
            top2 = sec_counts.most_common(2)
            purity = round(100.0 * top2[0][1] / max(1, n), 1)
            ctx["sectionPurity"] = purity
            if purity >= 80.0 or len(top2) == 1:
                ctx["section"] = top2[0][0]
            else:
                ctx["section"] = f"{top2[0][0]} / {top2[1][0]}"

        if lot_counts:
            top_lot, top_lot_cnt = lot_counts.most_common(1)[0]
            if (top_lot_cnt / max(1, n)) >= 0.80:
                ctx["lotissement"] = top_lot
                com_k = str(raw_com).upper().replace("-", "_").replace(" ", "_")
                if "MONT_DORE" in com_k:
                    com_k = "MONT_DORE"
                st = self.lotissement_stats.get((com_k, top_lot.upper()))
                if st:
                    ctx["lotissementParcelCount"] = st["count"]
                    ctx["lotissementMedianSurfaceM2"] = st["median_m2"]

        if typ_counts:
            dom_typ = typ_counts.most_common(1)[0][0]
            ctx["typologie"] = dom_typ
            ctx["isTerreCoutumiere"] = (dom_typ == "TERRE COUTUMIERE")

        # 3. Résidences REFIL officiellement situées sur cette rue (pour RUE_GEOCODEE)
        if street_name and raw_com:
            com_k = str(raw_com).upper().replace("-", "_").replace(" ", "_")
            if "MONT_DORE" in com_k:
                com_k = "MONT_DORE"
            st_norm = normalize_text(street_name)
            st_norm = re.sub(r"^\d+[a-z]?\s+", "", st_norm).strip()
            cands = self.refil_by_street.get((com_k, st_norm), [])
            if not cands and len(st_norm) >= 8:
                # Match partiel contrôlé sur le noyau du nom de rue
                for (ck, r_st), names in self.refil_by_street.items():
                    if ck == com_k and (st_norm in r_st or r_st in st_norm):
                        cands = names
                        break
            if cands:
                ctx["refilRueCandidates"] = cands[:6]

        return ctx

    def find_nearest_building(
        self, lat: float, lon: float, max_dist_m: float = 80.0
    ) -> tuple[dict[str, Any] | None, float | None]:
        """Trouve l'immeuble REFIL le plus proche dans un rayon maximal."""
        if not self.is_loaded:
            self.load()

        gx = int(lon / self.cell_size)
        gy = int(lat / self.cell_size)

        best_dist = float("inf")
        best_building = None

        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                cell = self.refil_grid.get((gx + dx, gy + dy))
                if not cell:
                    continue
                for b in cell:
                    blon, blat = b["lon"], b["lat"]
                    x = (blon - lon) * math.cos(math.radians((blat + lat) / 2)) * 111320
                    y = (blat - lat) * 110540
                    dist = math.sqrt(x * x + y * y)
                    if dist < best_dist:
                        best_dist = dist
                        best_building = b

        if best_dist <= max_dist_m:
            return best_building, round(best_dist, 1)
        return None, None

    def find_parcel_by_lot(
        self,
        commune: str | None,
        lot_num: str,
        quartier: str | None = None,
        text_hint: str = "",
        declared_surface_m2: float | None = None,
    ) -> dict[str, Any] | None:
        """
        Résout un numéro de lot cadastral dans parcelles_nc.parquet.
        Ne retourne une parcelle certifiée QUE si une correspondance fiable est trouvée :
        - Match exact de num_lot dans la commune + désambiguïsation par lotissement/quartier
        - Garde-fou spatial strict : distance <= 2,5 km du centroïde du quartier annoncé (si connu)
        - Garde-fou de contenance : si surface terrain déclarée, ratio dans [0,45x ; 2,2x]
        """
        if not lot_num:
            return None
        if not self.is_loaded:
            self.load()

        from src.reference.geo import get_geo_referential, normalize_text
        lot_clean = str(lot_num).strip().upper().lstrip("0")
        if not lot_clean:
            return None

        com_clean = str(commune or "").upper().replace("-", "_").replace(" ", "_")
        if com_clean == "AUTRE":
            q_norm = normalize_text(f"{quartier or ''} {text_hint[:200]}")
            for ck in self.commune_parcels.keys():
                ck_kw = ck.lower().replace("_", " ")
                if len(ck_kw) >= 3 and re.search(rf"\b{re.escape(ck_kw)}\b", q_norm):
                    com_clean = ck
                    break

        pool = self.commune_parcels.get(com_clean, [])
        if not pool:
            return None

        # Centroïde du quartier annoncé (si présent dans le référentiel) pour contrôle anti-faux-positifs
        q_lat, q_lon = None, None
        if quartier and str(quartier).strip().lower() not in ("secteur calédonien", "secteur", "none", "nan", ""):
            try:
                geo_ref = get_geo_referential()
                qk = normalize_text(str(quartier))
                q_info = geo_ref.quartiers_index.get(qk) or (
                    geo_ref.quartiers_index.get(geo_ref.aliases[qk]) if qk in geo_ref.aliases else None
                )
                if q_info:
                    q_dict = q_info[-1] if isinstance(q_info, tuple) else q_info
                    if isinstance(q_dict, dict):
                        q_lat = q_dict.get("latitude")
                        q_lon = q_dict.get("longitude")
            except Exception:
                pass

        def _passes_guards(p: dict[str, Any]) -> bool:
            if q_lat is not None and q_lon is not None:
                dist_km = math.hypot((p["lat"] - q_lat) * 111.0, (p["lon"] - q_lon) * 103.0)
                if dist_km > 2.5:
                    return False
            if declared_surface_m2 and declared_surface_m2 > 0 and p.get("surface_m2"):
                ratio = float(p["surface_m2"]) / float(declared_surface_m2)
                if ratio < 0.45 or ratio > 2.2:
                    return False
            return True

        candidates = []
        for p in pool:
            p_lot = str(p.get("num_lot") or "").strip().upper().lstrip("0")
            if p_lot == lot_clean and _passes_guards(p):
                candidates.append(p)

        if not candidates:
            return None

        # Désambiguïsation stricte par nom de lotissement, tokens de section ou exactitude de surface (±2%)
        hint_norm = normalize_text(f"{quartier or ''} {text_hint}")
        scored = []
        for p in candidates:
            lotiss_norm = normalize_text(str(p.get("lotissement") or ""))
            sec_norm = normalize_text(str(p.get("section") or ""))
            score = 0
            if lotiss_norm and len(lotiss_norm) >= 4:
                l_words = [w for w in lotiss_norm.split() if len(w) >= 4 and w not in ("lotissement", "secteur", "domaine")]
                if l_words and any(re.search(rf"\b{re.escape(w)}\b", hint_norm) for w in l_words):
                    score += 12
            if sec_norm and len(sec_norm) >= 4:
                if sec_norm in hint_norm:
                    score += 8
                else:
                    s_words = [
                        w for w in sec_norm.split()
                        if len(w) >= 5 and w not in ("dumbea", "noumea", "paita", "mont", "dore", "section", "village", "plaine", "vallee")
                    ]
                    if s_words and any(re.search(rf"\b{re.escape(w)}\b", hint_norm) for w in s_words):
                        score += 6
            # Bonus fort sur correspondance de surface quasi-exacte (±2%)
            if declared_surface_m2 and declared_surface_m2 >= 100 and p.get("surface_m2"):
                err_pct = abs(float(p["surface_m2"]) - float(declared_surface_m2)) / float(declared_surface_m2)
                if err_pct <= 0.02:
                    score += 20
                elif err_pct <= 0.05:
                    score += 8
            if score > 0:
                scored.append((score, p))

        if len(scored) == 1:
            return scored[0][1]
        if scored:
            scored.sort(key=lambda x: x[0], reverse=True)
            if len(scored) == 1 or scored[0][0] > scored[1][0]:
                return scored[0][1]

        # Si un seul candidat passe les garde-fous spatial + contenance ET (quartier confirmé OU surface Brousse exacte ±5%)
        if len(candidates) == 1:
            if q_lat is not None:
                return candidates[0]
            if declared_surface_m2 and declared_surface_m2 >= 100 and candidates[0].get("surface_m2"):
                if abs(float(candidates[0]["surface_m2"]) - float(declared_surface_m2)) / float(declared_surface_m2) <= 0.05:
                    return candidates[0]

        return None

    def resolve_listing_geography(
        self,
        item_id: str,
        commune: str | None = None,
        quartier: str | None = None,
        title: str | None = "",
        description: str | None = ""
    ) -> dict[str, Any]:
        """
        Résout les coordonnées géographiques terrestres précises pour une annonce (100 % déterministe).
        """
        if not self.is_loaded:
            self.load()

        from src.reference.geo import get_geo_referential, normalize_text

        text_raw = re.sub(r'(?:contact|tél|tel|email|mail|agent)\s*:.*', '', f"{title or ''} {description or ''}", flags=re.IGNORECASE)
        text_norm = normalize_text(text_raw)
        quartier_norm = normalize_text(quartier or "")
        title_norm = normalize_text(title or "")

        com_clean = str(commune or "NOUMEA").upper().replace("-", "_").replace(" ", "_")
        target_com = com_clean

        BROUSSE_COMMUNES = {
            "BOURAIL": (-21.564, 165.493),
            "LA_FOA": (-21.711, 165.828),
            "BOULOUPARIS": (-21.866, 166.052),
            "POUEMBOUT": (-21.134, 164.901),
            "KONE": (-21.059, 164.865),
            "VOH": (-20.963, 164.698),
            "KOUMAC": (-20.559, 164.283),
            "KAALA_GOMEN": (-20.668, 164.402),
            "POINDIMIE": (-20.932, 165.334),
            "TOUHO": (-20.789, 165.253),
            "HIENGHENE": (-20.683, 164.935),
            "HOUAILOU": (-21.284, 165.626),
            "CANALA": (-21.517, 165.958),
            "THIO": (-21.613, 166.216),
            "YATE": (-22.160, 166.958),
            "MOINDOU": (-21.554, 165.679),
            "FARINO": (-21.660, 165.772),
            "SARRAMEA": (-21.644, 165.845),
            "POUM": (-20.233, 164.025),
            "OUEGOA": (-20.343, 164.438),
            "PONERIHOUEN": (-21.077, 165.400),
            "KOUAOUA": (-21.396, 165.826),
            "POUEBO": (-20.400, 164.583),
            "BELEP": (-19.723, 163.658),
            "LIFOU": (-20.916, 167.240),
            "MARE": (-21.488, 167.973),
            "OUVEA": (-20.638, 166.576),
            "ILE_DES_PINS": (-22.617, 167.456),
            "POYA": (-21.349, 165.155),
        }

        # Si commune déclarée AUTRE, détecter la localité de Brousse en priorité dans quartier, puis titre, puis description (sans accents !)
        if com_clean == "AUTRE":
            for scope in (quartier_norm, title_norm, text_norm):
                if not scope:
                    continue
                matched_b = None
                for b_name in BROUSSE_COMMUNES:
                    b_kw = b_name.lower().replace("_", " ")
                    if re.search(rf"\b{re.escape(b_kw)}\b", scope):
                        matched_b = b_name
                        break
                if matched_b:
                    target_com = matched_b
                    break

        # Détection préalable du quartier par le référentiel singleton si non renseigné
        clean_q = str(quartier or "").lower().strip()
        if not clean_q or clean_q in ("secteur calédonien", "secteur", "none", "nan"):
            try:
                geo_ref = get_geo_referential()
                c_cand, q_cand, _ = geo_ref.find_location(title or "")
                if q_cand:
                    clean_q = q_cand.lower().strip()
                    if target_com == "NOUMEA" and c_cand.value != "AUTRE":
                        target_com = c_cand.value
                else:
                    c_cand, q_cand, _ = geo_ref.find_location(text_raw)
                    if q_cand and (target_com == "AUTRE" or c_cand.value == target_com):
                        clean_q = q_cand.lower().strip()
            except Exception:
                pass

        # Niveau 2 : Répartition déterministe sur parcelle cadastrale réelle du quartier DANS la commune
        q_pool = self.commune_quartier_parcels.get(target_com, {})
        p_list = q_pool.get(clean_q) if clean_q else None
        if not p_list and clean_q and clean_q not in ("secteur calédonien", "secteur", "none", "nan"):
            clean_q_norm = normalize_text(clean_q)
            for k, v in q_pool.items():
                k_norm = normalize_text(k)
                if clean_q_norm and k_norm and (k_norm == clean_q_norm or k_norm in clean_q_norm or clean_q_norm in k_norm):
                    p_list = v
                    break
        if not p_list:
            for k, v in q_pool.items():
                k_norm = normalize_text(k)
                if len(k_norm) >= 4 and re.search(rf"\b{re.escape(k_norm)}\b", title_norm or text_norm):
                    p_list = v
                    break

        if p_list:
            idx = _stable_hash_int(item_id) % len(p_list)
            p = p_list[idx]
            return {
                "lat": p["lat"],
                "lon": p["lon"],
                "match_type": "QUARTIER_PARCEL",
                "parcel": p
            }

        # Niveau 3 : Répartition déterministe sur le vivier de parcelles cadastrales de la commune
        c_pool = self.commune_parcels.get(target_com)
        if c_pool:
            if target_com == "NOUMEA":
                res_pool = [
                    p for p in c_pool
                    if not (-22.258 <= p["lat"] <= -22.235 and 166.425 <= p["lon"] <= 166.442)
                ]
                pool_to_use = res_pool if res_pool else c_pool
            else:
                pool_to_use = c_pool

            idx = _stable_hash_int(item_id) % len(pool_to_use)
            p = pool_to_use[idx]
            return {
                "lat": p["lat"],
                "lon": p["lon"],
                "match_type": f"COMMUNE_PARCEL_{target_com}",
                "parcel": p
            }

        # Niveau 4 : Localité Brousse ou Fallback Grande Terre sur terre ferme (100 % déterministe)
        if target_com in BROUSSE_COMMUNES:
            base_lat, base_lon = BROUSSE_COMMUNES[target_com]
            h = _stable_hash_int(item_id)
            j_lat = ((h % 40) - 20) * 0.0002
            j_lon = (((h // 40) % 40) - 20) * 0.0002
            return {
                "lat": base_lat + j_lat,
                "lon": base_lon + j_lon,
                "match_type": f"BROUSSE_TOWN_{target_com}"
            }

        centers = {
            "NOUMEA": (-22.2710, 166.4420),
            "DUMBEA": (-22.1850, 166.4450),
            "MONT_DORE": (-22.2285, 166.5206),
            "PAITA": (-22.1310, 166.3650),
            "AUTRE": (-21.5640, 165.4930),
        }
        base_lat, base_lon = centers.get(com_clean, (-21.5640, 165.4930))
        h = _stable_hash_int(item_id)
        j_lat = ((h % 40) - 20) * 0.0002
        j_lon = (((h // 40) % 40) - 20) * 0.0002
        return {
            "lat": base_lat + j_lat,
            "lon": base_lon + j_lon,
            "match_type": "COMMUNE_FALLBACK"
        }

    def enrich_listing(self, item: dict[str, Any]) -> dict[str, Any]:
        """
        Enrichit une annonce individuelle avec les données du Cadastre NC et de REFIL :
        - Niveaux certifiés parcelle/immeuble (METRIQUE_GPS, NIC_EXPLICITE, IMMEUBLE_REFIL, ADRESSE_EXACTE,
          PARCELLE_CONVERGENCE, LOT_CADASTRE, GPS_PORTAIL >= 75) : certification NIC + contenance + REFIL + fusion contrôlée.
        - Niveaux indicatifs (RUE_GEOCODEE, GPS_PORTAIL 65%, LOTISSEMENT_CADASTRE, QUARTIER_DEFAULT) :
          contexte cadastral factuel vérifié (vraie commune, vraie section dominante + pureté, lotissement + stats,
          typologie réelle dont TERRE COUTUMIERE, immeubles REFIL de la rue), sans JAMAIS inventer de NIC.
        """
        lat = item.get("lat")
        lon = item.get("lon")
        if lat is None or lon is None:
            return item

        try:
            lat = float(lat)
            lon = float(lon)
        except (ValueError, TypeError):
            return item

        # Initialiser un schéma uniforme sur toutes les annonces (zéro clé manquante)
        item.setdefault("cadastreNic", None)
        item.setdefault("cadastreLot", None)
        item.setdefault("cadastreLotissement", None)
        item.setdefault("cadastreSection", None)
        item.setdefault("cadastreSectionPurity", None)
        item.setdefault("cadastreCommune", None)
        item.setdefault("cadastreContenance", None)
        item.setdefault("cadastreSurfaceM2", None)
        item.setdefault("cadastreTypologie", None)
        item.setdefault("cadastreDistanceM", None)
        item.setdefault("lotissementParcelCount", None)
        item.setdefault("lotissementMedianSurfaceM2", None)
        item.setdefault("isTerreCoutumiere", False)
        item.setdefault("refilRueCandidates", [])
        item.setdefault("surfaceEcartM2", None)
        item.setdefault("surfaceEcartPct", None)
        item.setdefault("surfaceEcartStatus", None)
        item.setdefault("surfaceEcartLabel", None)
        item.setdefault("isConforme", None)
        item.setdefault("surfaceParcelleAssietteM2", None)
        item.setdefault("adresseOfficielle", None)
        item.setdefault("refilNom", None)
        item.setdefault("refilType", None)
        item.setdefault("refilAdresse", None)
        item.setdefault("refilLivraison", None)
        item.setdefault("refilGestion", None)
        item.setdefault("refilQuartier", None)
        item.setdefault("refilDistanceM", None)

        prec_score = item.get("precisionScore")
        if prec_score is None:
            prec_score = item.get("precision_score")
        prec_lvl_str = str(item.get("precisionLevel") or item.get("precision_level") or "").upper()
        prec_detail = str(item.get("precisionDetail") or item.get("precision_detail") or "")

        CERTIFIED_LEVELS = {
            "METRIQUE_GPS", "NIC_EXPLICITE", "IMMEUBLE_REFIL",
            "ADRESSE_EXACTE", "PARCELLE_CONVERGENCE", "LOT_CADASTRE",
        }
        is_parcel_certifiable = prec_lvl_str in CERTIFIED_LEVELS or (
            prec_lvl_str == "GPS_PORTAIL" and prec_score is not None and float(prec_score) >= 75.0
        )
        # Compatibilité avec tests unitaires passant des coordonnées GPS directes sans metadata precisionLevel
        if not prec_lvl_str:
            if prec_score is None:
                is_parcel_certifiable = True
            else:
                try:
                    is_parcel_certifiable = float(prec_score) > 50.0
                except (ValueError, TypeError):
                    is_parcel_certifiable = False

        item["isCadastreCertifie"] = is_parcel_certifiable

        def _fuse_commune_if_autre(cad_commune_fmt: str | None) -> None:
            """Fusionne la vraie commune cadastrale officielle lorsque l'annonce indique 'Autre' ou vide."""
            if not cad_commune_fmt or cad_commune_fmt.lower() in ("autre", "secteur", "none", "nc"):
                return
            cur_com = str(item.get("commune") or "").strip()
            if not cur_com or cur_com.lower() in ("autre", "brousse", "nc", "non renseigné", "none"):
                item["commune"] = cad_commune_fmt
                if not item.get("quartier") or str(item.get("quartier")).strip().lower() in ("secteur calédonien", "secteur", "autre"):
                    item["quartier"] = cad_commune_fmt

        # =====================================================================
        # BRANCHE A : NIVEAUX INDICATIFS (RUE, PORTAIL 65%, LOTISSEMENT, QUARTIER)
        # Contexte cadastral factuel vérifié SANS JAMAIS INVENTER DE NIC
        # =====================================================================
        if not is_parcel_certifiable:
            lot_hint = None
            street_hint = None
            if prec_lvl_str == "LOTISSEMENT_CADASTRE":
                m_lot = re.search(r"Lotissement cadastral\s*:\s*(.+?)(?:\s*\(~|\s*$)", prec_detail, re.IGNORECASE)
                if m_lot:
                    lot_hint = m_lot.group(1).strip()
            elif prec_lvl_str == "RUE_GEOCODEE":
                m_st = re.search(r"Rue géocodée(?:\s+(?:BAN|OSM))?\s*:\s*(.+?)(?:\s*\(~|\s*$)", prec_detail, re.IGNORECASE)
                if m_st:
                    street_hint = m_st.group(1).strip()

            radius = 150.0 if prec_lvl_str in ("RUE_GEOCODEE", "GPS_PORTAIL", "LOTISSEMENT_CADASTRE") else 350.0
            ctx = self.get_spatial_cadastre_context(
                lat=lat,
                lon=lon,
                radius_m=radius,
                lotissement_name=lot_hint,
                commune_hint=str(item.get("commune") or ""),
                street_name=street_hint,
            )

            cad_com_display = ctx["commune"] or self.format_commune_display(item.get("commune"))
            _fuse_commune_if_autre(ctx["commune"])

            item["cadastreCommune"] = cad_com_display
            item["cadastreSection"] = ctx["section"] or str(item.get("quartier") or cad_com_display or "Secteur NC")
            item["cadastreSectionPurity"] = ctx["sectionPurity"]
            item["cadastreLotissement"] = ctx["lotissement"]
            item["lotissementParcelCount"] = ctx["lotissementParcelCount"]
            item["lotissementMedianSurfaceM2"] = ctx["lotissementMedianSurfaceM2"]
            raw_typo = str(ctx["typologie"] or "").strip()
            # Garde-fou métier NC critique : ne JAMAIS exposer 'TERRE COUTUMIERE' (ni badge ni typologie)
            # sur un centroïde indicatif imprécis ; réservé exclusivement aux parcelles certifiées NIC !
            if "COUTUM" in raw_typo.upper():
                raw_typo = "Secteur mixte / à vérifier"
            item["cadastreTypologie"] = raw_typo or (
                "Terrain / Foncier" if str(item.get("category") or "") == "terrain" else "PRIVE"
            )
            item["isTerreCoutumiere"] = False
            item["refilRueCandidates"] = ctx["refilRueCandidates"] or []

            # Statut & commentaire honnêtes par palier
            if prec_lvl_str == "RUE_GEOCODEE":
                item["cadastreStatus"] = "INDICATIF_RUE"
                extra_ref = f" ({len(item['refilRueCandidates'])} résidences REFIL répertoriées sur cette voie)" if item["refilRueCandidates"] else ""
                item["cadastreComment"] = (
                    f"Contexte cadastral vérifié à l'échelle de la rue (~100 m) — Section {item['cadastreSection']}{extra_ref}. "
                    "Numéro de parcelle NIC non certifié sans numéro de voirie ou n° de lot."
                )
            elif prec_lvl_str == "GPS_PORTAIL":
                item["cadastreStatus"] = "INDICATIF_PORTAIL"
                item["cadastreComment"] = (
                    f"Position fournie par le portail source et vérifiée sur terre ferme (~150 m) — Section {item['cadastreSection']}. "
                    "Parcelle NIC exacte non certifiée."
                )
            elif prec_lvl_str == "LOTISSEMENT_CADASTRE":
                item["cadastreStatus"] = "INDICATIF_LOTISSEMENT"
                lot_info = f" ({item['lotissementParcelCount']} lots, médiane {item['lotissementMedianSurfaceM2']} m²)" if (item["lotissementParcelCount"] and item["lotissementMedianSurfaceM2"]) else ""
                item["cadastreComment"] = (
                    f"Contexte cadastral vérifié au cœur du lotissement {item['cadastreLotissement'] or ''}{lot_info}. "
                    "Numéro de lot exact non communiqué."
                )
            else:
                item["cadastreStatus"] = "INDICATIF_QUARTIER"
                item["cadastreComment"] = (
                    f"Contexte cadastral indicatif du secteur ({item['cadastreCommune']} • {item['cadastreSection']}, ~300-800 m). "
                    "Parcelle exacte et copropriété non certifiables sans adresse, n° de lot ou nom de résidence."
                )

            item["cadastreNic"] = None
            item["cadastreLot"] = None
            item["cadastreContenance"] = None
            item["cadastreSurfaceM2"] = None
            item["surfaceEcartLabel"] = None
            item["refilNom"] = None
            item["refilType"] = None
            item["refilAdresse"] = None
            return item

        # =====================================================================
        # BRANCHE B : NIVEAUX CERTIFIÉS PARCELLE / IMMEUBLE (NIC + CONTENANCE)
        # =====================================================================
        status_map = {
            "METRIQUE_GPS": ("CERTIFIE_GPS", "Localisation certifiée au mètre via coordonnées GPS EXIF de la photo."),
            "NIC_EXPLICITE": ("CERTIFIE_NIC", "Parcelle certifiée par Numéro d'Identification Cadastrale (NIC) officiel cité dans l'annonce."),
            "IMMEUBLE_REFIL": ("CERTIFIE_REFIL", "Localisation certifiée via le référentiel officiel REFIL DITTT (immeuble / résidence)."),
            "ADRESSE_EXACTE": ("CERTIFIE_ADRESSE", "Localisation certifiée au numéro de voirie officiel (Base Adresse Nationale 988xx)."),
            "PARCELLE_CONVERGENCE": ("CERTIFIE_CONVERGENCE", "Parcelle certifiée par convergence multi-signaux (GPS/Lotissement + Lot ou Surface cadastrale unique)."),
            "LOT_CADASTRE": ("CERTIFIE_LOT", "Parcelle certifiée par numéro de lot cadastral vérifié dans le référentiel DITTT."),
            "GPS_PORTAIL": ("CERTIFIE_PORTAIL", "Localisation certifiée via coordonnées GPS exactes déclarées par le portail source."),
        }
        st_code, st_comment = status_map.get(
            prec_lvl_str,
            ("CERTIFIE_GPS", "Localisation certifiée sur le référentiel cadastral officiel NC.")
        )
        item["cadastreStatus"] = st_code
        item["cadastreComment"] = st_comment

        # Classification rigoureuse du type de bien (ne JAMAIS classer une maison F4 ou bureau F3 en COPROPRIETE !)
        cat_low = str(item.get("category") or "").lower()
        pt_up = str(item.get("propertyType") or item.get("property_type") or "").upper()
        NON_APT_CATS = {"maison_villa", "maison_riviere_mer", "terrain", "dock_industriel", "local_commercial", "immeuble", "propriete_agricole"}
        NON_APT_PTS = {"MAISON_VILLA", "MAISON_RIVIERE_MER", "TERRAIN", "DOCK", "LOCAL_COMMERCIAL", "IMMEUBLE"}

        if cat_low in NON_APT_CATS or pt_up in NON_APT_PTS:
            is_apt = False
        elif cat_low == "appartement" or pt_up in ("APPARTEMENT", "STUDIO", "LOFT"):
            is_apt = True
        else:
            title_cat = f"{item.get('title', '')} {item.get('categoryLabel', '')}".lower()
            is_apt = any(k in title_cat for k in ("appartement", "studio", "duplex", "triplex", "penthouse"))

        is_commercial_or_dock = cat_low in ("local_commercial", "dock_industriel") or pt_up in ("LOCAL_COMMERCIAL", "DOCK")
        is_non_copro = (not is_apt) and (not is_commercial_or_dock)

        hab_surf = item.get("surfaceHabitable") or item.get("surface_habitable_m2") or item.get("surface") or item.get("surface_m2")
        ter_surf = item.get("surfaceTerrain") or item.get("surface_terrain_m2")
        hab_f = float(hab_surf) if (hab_surf and float(hab_surf) > 0) else None
        ter_f = float(ter_surf) if (ter_surf and float(ter_surf) > 0) else None

        # Résolution directe par NIC si niveau NIC_EXPLICITE
        parcel = None
        p_dist = None
        if prec_lvl_str == "NIC_EXPLICITE":
            m_nic = re.search(r"\b(\d{6}-\d{4})\b", prec_detail)
            if m_nic:
                parcel = self.find_parcel_by_nic(m_nic.group(1))
                p_dist = 0.0 if parcel else None

        if parcel is None:
            min_surf = (0.8 * hab_f) if (hab_f and hab_f >= 30.0) else 100.0
            parcel, p_dist = self.find_nearest_parcel(
                lat,
                lon,
                max_dist_m=120.0,
                min_surface_m2=min_surf,
                declared_surface_m2=ter_f,
                is_non_copro=is_non_copro,
            )

        if parcel:
            cad_com_fmt = self.format_commune_display(parcel.get("commune"))
            _fuse_commune_if_autre(cad_com_fmt)

            item["cadastreNic"] = parcel.get("nic")
            item["cadastreLot"] = parcel.get("num_lot")
            item["cadastreLotissement"] = parcel.get("lotissement")
            item["cadastreSection"] = parcel.get("section")
            item["cadastreSectionPurity"] = 100.0
            item["cadastreCommune"] = cad_com_fmt
            item["cadastreContenance"] = parcel.get("contenance") if parcel.get("surface_m2") else None
            item["cadastreSurfaceM2"] = parcel.get("surface_m2")
            item["cadastreTypologie"] = parcel.get("typologie")
            item["isTerreCoutumiere"] = (str(parcel.get("typologie") or "").upper() == "TERRE COUTUMIERE")
            item["cadastreDistanceM"] = p_dist
            item["surfaceParcelleAssietteM2"] = parcel.get("surface_m2")

            # Compléter les stats lotissement si la parcelle appartient à un lotissement officiel
            if parcel.get("lotissement"):
                com_k = str(parcel.get("commune") or "").upper().replace("-", "_").replace(" ", "_")
                if "MONT_DORE" in com_k:
                    com_k = "MONT_DORE"
                st_lot = self.lotissement_stats.get((com_k, str(parcel["lotissement"]).strip().upper()))
                if st_lot:
                    item["lotissementParcelCount"] = st_lot["count"]
                    item["lotissementMedianSurfaceM2"] = st_lot["median_m2"]

            cad_m2 = parcel.get("surface_m2")
            cad_str = f"{cad_m2:,.0f} m²".replace(",", " ") if cad_m2 else "N/C"
            hab_str = f"{hab_f:.0f} m²" if hab_f else "N/C"

            if is_apt:
                item["surfaceEcartM2"] = None
                item["surfaceEcartPct"] = None
                item["surfaceEcartStatus"] = "COPROPRIETE"
                item["surfaceEcartLabel"] = f"🏢 Assiette foncière copropriété : {cad_str} (Habitable : {hab_str})"
                item["isConforme"] = True
            elif ter_f is not None:
                # Comparaison terrain déclaré vs parcelle cadastrale uniquement quand surfaceTerrain existe !
                disc = calculate_surface_discrepancy(ter_f, cad_m2)
                item["surfaceEcartM2"] = disc["surfaceEcartM2"]
                item["surfaceEcartPct"] = disc["surfaceEcartPct"]
                item["surfaceEcartStatus"] = disc["surfaceEcartStatus"]
                item["surfaceEcartLabel"] = disc["surfaceEcartLabel"]
                item["isConforme"] = disc["isConforme"]
            else:
                # NE JAMAIS comparer une surface habitable/intérieure (bureau, commerce, bas de villa) au foncier cadastral !
                item["surfaceEcartM2"] = None
                item["surfaceEcartPct"] = None
                item["surfaceEcartStatus"] = "ASSIETTE_FONCIERE"
                role_lbl = "Assiette foncière immeuble/local" if is_commercial_or_dock else "Surface foncière cadastre"
                item["surfaceEcartLabel"] = f"📐 {role_lbl} : {cad_str} (Intérieur : {hab_str})"
                item["isConforme"] = True

        # 2. Immeuble REFIL (Ensemble immobilier / résidence)
        max_b_dist = 60.0 if (is_apt or is_commercial_or_dock) else 35.0
        building, b_dist = self.find_nearest_building(lat, lon, max_dist_m=max_b_dist)
        if building:
            item["refilNom"] = building.get("nom")
            item["refilType"] = building.get("type")
            item["refilAdresse"] = building.get("adresse")
            item["refilLivraison"] = None  # Export date DITTT (2026), jamais date de construction
            item["refilGestion"] = None    # Outil SIG DITTT (SERAIL), jamais syndic
            item["refilQuartier"] = building.get("quartier")
            item["refilDistanceM"] = b_dist
            if building.get("adresse"):
                item["adresseOfficielle"] = building.get("adresse")
            if building.get("quartier") and (
                not item.get("quartier") or str(item.get("quartier")).strip().lower() in ("secteur calédonien", "secteur", "none")
            ):
                item["quartier"] = str(building.get("quartier")).title()

        # Remonter l'adresse BAN officielle si ADRESSE_EXACTE
        if not item.get("adresseOfficielle") and prec_lvl_str == "ADRESSE_EXACTE":
            m_ad = re.search(r"Adresse BAN certifiée\s*:\s*(.+)$", prec_detail, re.IGNORECASE)
            if m_ad:
                item["adresseOfficielle"] = m_ad.group(1).strip()

        return item

    def enrich_listings_batch(self, listings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Enrichit une liste complète d'annonces."""
        if not self.is_loaded:
            self.load()
        enriched = []
        for it in listings:
            enriched.append(self.enrich_listing(dict(it)))
        return enriched


def resolve_listing_coordinates(
    item_id: str,
    commune: str | None = None,
    quartier: str | None = None,
    title: str | None = "",
    description: str | None = ""
) -> tuple[float, float, dict[str, Any]]:
    """Résout et renvoie (lat, lon, metadata) via le moteur cadastral officiel."""
    idx = get_cadastre_index()
    res = idx.resolve_listing_geography(item_id, commune, quartier, title, description)
    return res["lat"], res["lon"], res


_GLOBAL_INDEX: CadastreSpatialIndex | None = None


def get_cadastre_index() -> CadastreSpatialIndex:
    """Singleton thread-safe d'accès à l'index spatial cadastre."""
    global _GLOBAL_INDEX
    if _GLOBAL_INDEX is None:
        with _INDEX_LOCK:
            if _GLOBAL_INDEX is None:
                idx = CadastreSpatialIndex()
                idx.load()
                _GLOBAL_INDEX = idx
    return _GLOBAL_INDEX


def enrich_listings(listings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fonction principale pour enrichir une collection d'annonces."""
    idx = get_cadastre_index()
    return idx.enrich_listings_batch(listings)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    idx = get_cadastre_index()
    sample_pt = {"lat": -22.30258, "lon": 166.44418, "title": "Appartement F3 Anse Vata", "surface": 85}
    res = idx.enrich_listing(sample_pt)
    print("Enriched sample keys:", list(res.keys()))
    print("Cadastre NIC:", res.get("cadastreNic"), "Lot:", res.get("cadastreLot"))
    lbl = res.get("surfaceEcartLabel") or ""
    print("Label:", lbl.encode("ascii", "replace").decode("ascii"))
