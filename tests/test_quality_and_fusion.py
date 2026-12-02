"""Tests unitaires couvrant les Lots A, B, C, D (Ingestion, Zéro-Perte, Fusion Multi-Sources, Quality Gate)."""

import pytest
from src.domain.agencies_directory import resolve_agency_name
from src.ingestion.live_scraper import _dedup_immonc_photos, _clean_html_and_cp1252, _normalize_phone_nc_simple
from src.processing.cleaner import (
    ListingCleaner,
    normalize_etage,
    parse_terrain_surface_m2,
    is_out_of_scope_listing,
)
from src.processing.description_structurer import structure_description, classify_bullet_or_sentence
from src.analysis.deduplicator import detect_and_annotate_duplicates
from src.quality.quality_gate import evaluate_listing_quality, run_quality_gate
from src.models.listing import RawListing, PropertyType, TransactionType


def test_agency_resolution_no_bien_immo_false_positive():
    assert resolve_agency_name("Bien", None, "") == "Bien"
    assert resolve_agency_name("-", None, "") == "Particulier NC"
    assert resolve_agency_name("Francis LE BOLE", "francislebole@gmail.com", "Agences s'abstenir") == "Francis LE BOLE"
    assert resolve_agency_name("William Valadon", None, "Colocation particulière") == "William Valadon"
    assert resolve_agency_name("Bien-Immo", None, "") == "Bien-Immo"
    assert resolve_agency_name(None, "contact@bien-immo.nc", "") == "Bien-Immo"


def test_immonc_photo_dedup_eliminates_triplication():
    urls = [
        "https://immonc.com/photos/photos_big/abc123.jpg",
        "https://www.immonc.com/photos/photos_big/abc123.jpg",
        "https://www.immonc.com/photos/photos_vignette/abc123.jpg",
        "https://www.immonc.com/photos/photos_medium/def456.jpg",
    ]
    deduped = _dedup_immonc_photos(urls)
    assert len(deduped) == 2
    assert all(u.startswith("https://www.immonc.com/photos/photos_big/") for u in deduped)


def test_terrain_surface_parser_fixes_ha_ares_and_decimals():
    assert parse_terrain_surface_m2("superficie d'environ 2ha 20 ares") == 22_000.0
    assert parse_terrain_surface_m2("terrain de 5 hectares et 60 ares") == 56_000.0
    assert parse_terrain_surface_m2("terrain divisible de 2ha29 en zone UR") == 22_900.0
    assert parse_terrain_surface_m2("parcelle de 4.99 ares") == 499.0
    assert parse_terrain_surface_m2("SUPERFICIE TOTALE DE 17a 64ca") == 1_764.0
    assert parse_terrain_surface_m2("Lot 203 - Surface 10A96") == 1_096.0
    assert parse_terrain_surface_m2("Propriété 17.5 Hectares") == 175_000.0


def test_furnished_no_immeuble_or_staging_false_positive():
    cleaner = ListingCleaner()
    assert cleaner.parse_furnished(None, "Immeuble de rapport", "Bel immeuble de 4 appartements au centre-ville", PropertyType.IMMEUBLE) is None
    assert cleaner.parse_furnished(None, "Appartement F3", "Découvrez le potentiel grâce à cette projection meublée par IA !", PropertyType.APPARTEMENT) is None
    assert cleaner.parse_furnished(None, "Appartement F2", "Loué entièrement meublé et équipé", PropertyType.APPARTEMENT) is True
    assert cleaner.parse_furnished(None, "Appartement F2", "Loué non meublé", PropertyType.APPARTEMENT) is False


def test_normalize_etage_canonical():
    assert normalize_etage("rdc") == "Rez-de-chaussée"
    assert normalize_etage("Rez-de-chaussée") == "Rez-de-chaussée"
    assert normalize_etage("1") == "1er étage"
    assert normalize_etage("premier étage") == "1er étage"
    assert normalize_etage("RDJ") == "Rez-de-jardin"
    assert normalize_etage("dernier étage") == "Dernier étage"


def test_out_of_scope_filtering():
    assert is_out_of_scope_listing("RECHERCHE PETIT LOCAL COMMERCIAL", "Budget max 30 000 F/mois") is True
    assert is_out_of_scope_listing("Vendre table de séjour", "Belle table en bois massif") is True
    assert is_out_of_scope_listing("Appartement à Montréal", "Quartier Plateau, Québec, Canada") is True
    assert is_out_of_scope_listing("Villa F4 à Nouméa", "Belle villa calme avec jardin") is False


def test_structurer_zero_loss_fallback_and_entree_classification():
    # Ne jamais retourner sections=[] sur une description monoligne avec 'Contact' en fin
    res = structure_description("Superbe villa F4 à Nouméa avec grande varangue de 25 m², piscine et vue dégagée sur les collines. Contactez-nous au 78.12.34.")
    assert len(res["sections"]) >= 1
    assert classify_bullet_or_sentence("Porte d'entrée blindée") != "conditions_modalites"
    assert classify_bullet_or_sentence("Ponton privatif de 8 m en galva") == "exterieurs"


def test_deduplicator_v2_anti_fp_crm_and_cross_source_fusion():
    # 1. Deux lots distincts avec mandats CRM différents sur immonc -> NE DOIVENT PAS fusionner
    a1 = {
        "id": "immonc_1", "source": "immonc", "sourceUrl": "https://www.immonc.com/1",
        "title": "Appartement F3", "description": "Bel appartement F3 moderne à Dumbéa-sur-Mer avec varangue et 2 parkings.",
        "transactionType": "LOCATION", "commune": "Dumbéa", "quartier": "Dumbéa-sur-Mer",
        "category": "appartement", "rooms": 3, "currentPrice": 120000, "surfaceHabitable": 70.0,
        "agencyName": "Agence A", "images": ["https://www.immonc.com/photos/photos_big/0_1700000000_LA2065_1.jpg"],
        "isDefaultImage": False, "precisionScore": 40,
    }
    a2 = {
        "id": "immonc_2", "source": "immonc", "sourceUrl": "https://www.immonc.com/2",
        "title": "Appartement F3", "description": "Bel appartement F3 moderne à Dumbéa-sur-Mer avec varangue et 2 parkings.",
        "transactionType": "LOCATION", "commune": "Dumbéa", "quartier": "Dumbéa-sur-Mer",
        "category": "appartement", "rooms": 3, "currentPrice": 125000, "surfaceHabitable": 70.0,
        "agencyName": "Agence A", "images": ["https://www.immonc.com/photos/photos_big/0_1700000000_LA3398_1.jpg"],
        "isDefaultImage": False, "precisionScore": 40,
    }
    res_fp = detect_and_annotate_duplicates([a1, a2])
    assert res_fp[0]["duplicateCount"] == 1 and res_fp[1]["duplicateCount"] == 1

    # 2. Vrai doublon inter-portails avec fusion non-destructive (immonc a complementaryDetails + GPS REFIL, bienmeloger a surface + charges + tel)
    b1 = {
        "id": "bienmeloger.nc_100", "source": "bienmeloger.nc", "sourceUrl": "https://www.immobilier.nc/details/100",
        "title": "Villa F4 Anse Vata", "description": "Magnifique villa F4 rénovée à l'Anse Vata avec grande varangue couverte, piscine au sel, cuisine équipée et 2 places couvertes.",
        "transactionType": "VENTE", "commune": "Nouméa", "quartier": "Anse Vata",
        "category": "maison_villa", "rooms": 4, "currentPrice": 58_000_000, "surfaceHabitable": 140.0,
        "surfaceTerrain": 600.0, "chargesMensuelles": 15000, "agencyName": "Chatelin Immobilier",
        "agencyPhone": "+687 28.98.88", "images": ["https://cdn/1.jpg", "https://cdn/2.jpg"], "isDefaultImage": False,
        "precisionScore": 40, "lat": -22.302, "lon": 166.444,
    }
    b2 = {
        "id": "immonc_200", "source": "immonc", "sourceUrl": "https://www.immonc.com/annonce/200",
        "title": "Villa F4 Anse Vata", "description": "Magnifique villa F4 rénovée à l'Anse Vata avec grande varangue couverte, piscine au sel, cuisine équipée et 2 places couvertes.",
        "transactionType": "VENTE", "commune": "Nouméa", "quartier": "Anse Vata",
        "category": "maison_villa", "rooms": 4, "currentPrice": 61_480_000, "surfaceHabitable": 0.0,
        "bathrooms": 2, "complementaryDetails": {"Cuisine": ["Cuisine équipée"]},
        "agencyName": "Chatelin Immobilier", "agencyPhone": "Non renseigné",
        "images": ["https://www.immonc.com/photos/photos_big/x1.jpg"], "isDefaultImage": False,
        "precisionScore": 85, "precisionLevel": "IMMEUBLE_REFIL", "lat": -22.3015, "lon": 166.4442,
        "latPrecise": -22.3015, "lonPrecise": 166.4442,
    }
    res_fuse = detect_and_annotate_duplicates([b1, b2])
    canon = [x for x in res_fuse if not x["isDuplicateSecondary"]][0]
    assert canon["duplicateCount"] == 2
    assert canon["priceSpreadXpf"] == 3_480_000
    assert canon["priceSpreadNote"] == "Écart compatible HT / TTC (TGC 6 %)"
    assert canon["surfaceHabitable"] == 140.0
    assert canon["bathrooms"] == 2
    assert canon["precisionScore"] == 85
    assert len(canon["enrichedFromPortals"]) == 1


def test_quality_gate_quarantines_p0_and_scores_clean_listing():
    good = {
        "id": "bienmeloger.nc_1", "source": "bienmeloger.nc", "title": "Appartement F3 Anse Vata",
        "description": "Très bel appartement F3 lumineux de 85 m² avec varangue de 20 m², climatisé, 2 parkings couverts.",
        "category": "appartement", "transactionType": "VENTE", "currentPrice": 32_000_000,
        "surfaceHabitable": 85.0, "rooms": 3, "bedrooms": 2, "quartier": "Anse Vata",
        "lat": -22.302, "lon": 166.444, "precisionScore": 85, "isDefaultImage": False,
        "agencyPhone": "+687 28.98.88", "structuredDescription": [{"key": "cadre_vie", "items": ["Bel F3"]}],
    }
    bad = {
        "id": "yatoo.nc_bad", "source": "yatoo.nc", "title": "Vendre table de séjour",
        "description": "Table en bois 6 personnes.", "category": "maison_villa",
        "transactionType": "LOCATION", "currentPrice": 25_000, "lat": -22.27, "lon": 166.44,
    }
    pub, quar, rep = run_quality_gate([good, bad])
    assert len(pub) == 1 and pub[0]["qualityGrade"] == "A"
    assert len(quar) == 1 and "HORS_PERIMETRE_RECHERCHE_OU_OBJET" in quar[0]["quarantineReasons"]
    assert rep["summary"]["publishedCount"] == 1
    assert rep["summary"]["quarantinedCount"] == 1


def test_auto_quality_control_runs_on_every_import(tmp_path):
    """Vérifie que IngestionPipeline.process_and_store exécute systématiquement le contrôle qualité post-import."""
    from src.storage.database import PropertyDatabase
    from src.ingestion.collector import IngestionPipeline
    from src.quality.post_import_controller import run_post_import_control

    db = PropertyDatabase(db_path=tmp_path / "test_auto_qc.duckdb")
    pipe = IngestionPipeline(db=db)

    raw_batch = [
        RawListing(
            source="immonc",
            source_id="9001",
            url="https://www.immonc.com/annonce/vente/appartement-f3/noumea-anse-vata-9001",
            title="Appartement F3 Anse Vata",
            description="Bel appartement F3 de 82 m² au premier étage avec deux salles d'eau, varangue 18 m² et vue mer. Contact : 78.12.34.",
            raw_price="34 000 000 F CFP",
            raw_surface="82",
            raw_rooms="F3",
            raw_location="Nouméa - Anse Vata",
            transaction_type_declared="Vente",
            property_type_declared="Appartement",
            agency_name="Chatelin Immobilier",
            image_url="https://immonc.com/photos/photos_big/photo1.jpg",
            images_json='["https://immonc.com/photos/photos_big/photo1.jpg", "https://www.immonc.com/photos/photos_vignette/photo1.jpg"]',
        ),
        RawListing(
            source="yatoo.nc",
            source_id="9002",
            url="https://yatoo.nc/annonces/ventes-immobilieres/9002",
            title="Vendre table de séjour",
            description="Table en bois massif 6 personnes.",
            raw_price="45 000 F CFP",
            raw_location="Nouméa",
        ),
    ]

    res = pipe.process_and_store(raw_batch, batch_tag="unit_auto_qc")
    # L'objet hors-périmètre est rejeté dès l'import
    assert res["stored_cleaned"] == 1
    assert res["rejected"] == 1
    # Le contrôle qualité automatique s'est exécuté systématiquement
    qc = res["quality_control"]
    assert qc is not None
    assert qc["gate_status"] in ("PASS", "WARN")
    assert qc["sanitization"]["sanitized"] == 1
    assert qc["ai_cache_updated"] == 1

    # Vérifier la déduplication photos, SDB=2, étage canonique et cache v4.1 en base
    row = db.query("SELECT bathrooms, etage, images_json FROM listings WHERE id = 'immonc_9001'").iloc[0]
    assert int(row["bathrooms"]) == 2
    assert row["etage"] == "1er étage"
    import json
    assert len(json.loads(row["images_json"])) == 1
    cache_cnt = int(db.query("SELECT COUNT(*) AS c FROM listing_ai_enrichment WHERE listing_id = 'immonc_9001'").iloc[0]["c"])
    assert cache_cnt == 1

    # Vérifier l'archivage du rapport horodaté sur run_post_import_control
    log_dir = tmp_path / "logs"
    qc2 = run_post_import_control(db=db, batch_tag="unit_full", run_geo=False, rebuild_ai_cache=True, run_canary=False, save_report=True, log_dir=log_dir)
    assert (log_dir / "quality_gate_last.json").exists()
    assert (log_dir / "quality_gate_history.jsonl").exists()
    assert qc2["summary"]["publishedCount"] == 1


def test_geo_precision_v2_street_and_lotissement_extraction():
    """Vérifie l'extraction propre de noms de rues (anti-proximité & anti-footers) et la résolution de lotissements."""
    from src.analysis.geo_precision_enricher import GeoPrecisionEnricher

    assert GeoPrecisionEnricher.extract_street_reference("Bureau idéalement situé rue Jules Ferry à Nouméa") == "rue Jules Ferry"
    assert GeoPrecisionEnricher.extract_street_reference("Appartement situé promenade Pierre Vernier avec vue") == "promenade Pierre Vernier"
    assert GeoPrecisionEnricher.extract_street_reference("À seulement 50 mètres de la promenade Pierre Vernier") is None
    assert GeoPrecisionEnricher.extract_street_reference("Maison dans une rue calme sans issue") is None
    assert GeoPrecisionEnricher.extract_street_reference("Bel F2 Centre-Ville.\nContact : Agence\nAdresse : 38 route de l'Anse Vata") is None

    enr = GeoPrecisionEnricher()
    assert len(enr.lotissement_entries) > 100
    assert enr._coords_in_commune(-22.302, 166.444, "NOUMEA") is True
    assert enr._coords_in_commune(-22.302, 166.444, "PAITA") is False


def test_cadastre_v3_guards_and_contextual_fusion():
    """Tests anti-régression Lots 1-3 : Unicode, NIC explicite, anti-faux-positifs, contexte honnête & fusion."""
    from src.reference.geo import normalize_text
    from src.analysis.geo_precision_enricher import GeoPrecisionEnricher
    from src.analysis.cadastre_enrichment import get_cadastre_index

    # 1. Bug Unicode apostrophe courbe U+2019 (ne doit jamais fusionner "l’immeuble" -> "limmeuble")
    assert normalize_text("l’immeuble Oregon à Nouméa") == "l immeuble oregon a noumea"

    # 2. Extracteur NIC explicite (rejette 0000-*)
    assert GeoPrecisionEnricher.extract_cadastre_nic_reference("Terrain Lot 178 – NIC 445223-8372 à Apogoti") == "445223-8372"
    assert GeoPrecisionEnricher.extract_cadastre_nic_reference("Parcelle fantôme NIC 0000-001595") is None

    enr = GeoPrecisionEnricher()
    # 3. Exclusion des lots locatifs/copropriété sur appartements
    assert enr.extract_cadastre_lot_reference("Lot n°1 : En rez-de-chaussée, un appartement F3 de 62m²", property_type="APPARTEMENT") is None
    assert enr.extract_cadastre_lot_reference("Terrain nu Lot n° 27 lotissement Cap Apogoti", property_type="TERRAIN") == "27"

    # 4. Verrouillage Brousse / Hors-NC sur lotissements (zéro téléportation Papeete->Koumac ou Koné->La Foa)
    assert enr.match_lotissement_cadastre("Zone Industriel de Tipaerui, Papeete, Polynésie Française", commune="AUTRE", quartier="Secteur Calédonien") is None
    assert enr.match_lotissement_cadastre("Maison F5 proche du collège", commune="AUTRE", quartier="Koné") is None
    assert enr.match_lotissement_cadastre("Appartement F3 Faubourg Blanchot", commune="NOUMEA", quartier="Faubourg Blanchot") is None

    # 5. Enrichissement cadastral honnête & fixes FP-2 / FP-3 / FN-1 / FP-9
    cad = get_cadastre_index()

    # 5a. Maison F4 certifiée ne doit JAMAIS être classée COPROPRIETE
    villa = cad.enrich_listing({
        "id": "test_villa_f4",
        "title": "Vente Maison F4 avec jardin",
        "category": "maison_villa",
        "commune": "Nouméa",
        "quartier": "Trianon",
        "lat": -22.2882,
        "lon": 166.4472,
        "surfaceHabitable": 110,
        "surfaceTerrain": 650,
        "precisionLevel": "METRIQUE_GPS",
        "precisionScore": 95,
    })
    assert villa["isCadastreCertifie"] is True
    assert villa["surfaceEcartStatus"] != "COPROPRIETE"
    assert villa["refilLivraison"] is None
    assert villa["refilGestion"] is None

    # 5b. Bureau certifié sans surfaceTerrain ne doit JAMAIS produire ECART_MAJEUR (-99%)
    bureau = cad.enrich_listing({
        "id": "test_bureau_refil",
        "title": "Location Bureau F3 75 m²",
        "category": "local_commercial",
        "commune": "Nouméa",
        "quartier": "Quartier Latin",
        "lat": -22.2755,
        "lon": 166.4460,
        "surfaceHabitable": 75,
        "surfaceTerrain": 0,
        "precisionLevel": "IMMEUBLE_REFIL",
        "precisionScore": 85,
    })
    assert bureau["isCadastreCertifie"] is True
    assert bureau["surfaceEcartStatus"] == "ASSIETTE_FONCIERE"

    # 5c. LOTISSEMENT_CADASTRE conserve son cadastreLotissement + vraie section + fusionne commune='Autre' sans inventer de NIC
    lotiss_item = cad.enrich_listing({
        "id": "test_lotiss_ctx",
        "title": "Terrain Lotissement Les Hauts de Koé",
        "category": "terrain",
        "commune": "Autre",
        "quartier": "Secteur Calédonien",
        "lat": -22.1725,
        "lon": 166.4630,
        "precisionLevel": "LOTISSEMENT_CADASTRE",
        "precisionScore": 60,
        "precisionDetail": "Lotissement cadastral : LOTISSEMENT LES HAUTS DE KOE (~150m)",
    })
    assert lotiss_item["isCadastreCertifie"] is False
    assert lotiss_item["cadastreNic"] is None
    assert lotiss_item["cadastreLotissement"] == "LOTISSEMENT LES HAUTS DE KOE"
    assert lotiss_item["lotissementParcelCount"] and lotiss_item["lotissementParcelCount"] > 5
    assert lotiss_item["commune"] == "Dumbéa"


def test_quality_gate_cadastre_invariants_and_referential_freshness():
    """Vérifie que run_quality_gate détecte les régressions cadastrales et que refresh_cadastre_if_stale contrôle l'âge."""
    from src.quality.quality_gate import run_quality_gate
    from src.ingestion.cadastre_ingestion import refresh_cadastre_if_stale

    # 1. Fraîcheur des Parquet locaux (ne doit pas re-télécharger si récents < 365j)
    fresh = refresh_cadastre_if_stale(max_age_days=3650)
    assert fresh["was_stale"] is False
    assert fresh["refreshed"] is False
    assert fresh["parcelles_age_days"] is not None
    assert fresh["refil_age_days"] is not None

    # 2. Détection automatique des violations cadastrales dans run_quality_gate
    bad_item = {
        "id": "bad_cad_1",
        "source": "immonc",
        "title": "Maison F4 Anse Vata",
        "description": "Belle maison F4 avec jardin et piscine proche de la plage et des commerces à Nouméa.",
        "category": "maison_villa",
        "transactionType": "VENTE",
        "currentPrice": 55_000_000,
        "surfaceHabitable": 120.0,
        "surfaceTerrain": 600.0,
        "quartier": "Anse Vata",
        "commune": "Nouméa",
        "lat": -22.302,
        "lon": 166.444,
        "precisionScore": 60,
        "precisionLevel": "LOTISSEMENT_CADASTRE",
        "isCadastreCertifie": False,
        "cadastreLotissement": None,
        "surfaceEcartStatus": "COPROPRIETE",
        "refilLivraison": "2026",
        "refilGestion": "SERAIL",
        "structuredDescription": [{"title": "Synthèse", "items": ["ok"]}],
        "agencyPhone": "24.10.10",
    }
    _pub, _quar, rep = run_quality_gate([bad_item])
    blocks = " ".join(rep.get("blockReasons") or [])
    warns = " ".join(rep.get("warnReasons") or [])
    assert rep["gateStatus"] == "BLOCK"
    assert "CADASTRE_REFIL_FAKE_META" in blocks
    assert "CADASTRE_VILLA_COPRO_FP" in blocks
    assert "CADASTRE_LOTISS_MISSING" in warns
    assert rep["cadastreCoverage"]["invariants"]["fakeRefilMetaCount"] == 1
    assert rep["cadastreCoverage"]["invariants"]["villaCoproFpCount"] == 1
    assert rep["cadastreCoverage"]["invariants"]["lotissMissingNameCount"] == 1


def test_pass0_dedup_merges_relisting_and_surface_discrepancy_but_keeps_distinct_lots():
    """Pass 0 doit fusionner un doublon avec écart de surface ou ré-publication intra-portail,
    sans jamais fusionner deux lots distincts d'un même programme."""
    base_desc = (
        "Magnifique villa F4 de standing située sur les hauteurs de Val Plaisance à Nouméa, "
        "comprenant un séjour lumineux climatisé, une grande varangue couverte avec vue mer panoramique, "
        "une cuisine américaine équipée, une piscine au sel et un garage double sécurisé."
    )
    listings = [
        # Paire 1 : même bien sur 2 portails avec écart de surface (136 vs 180 m²)
        {
            "id": "pair1_a",
            "source": "immobilier.nc",
            "title": "Villa F4 Val Plaisance vue mer",
            "description": base_desc,
            "transactionType": "VENTE",
            "category": "maison_villa",
            "commune": "Nouméa",
            "quartier": "Val Plaisance",
            "currentPrice": 58000000,
            "surfaceHabitable": 136,
            "rooms": 4,
            "agencyName": "Agence A",
            "sourceUrl": "https://immobilier.nc/1",
        },
        {
            "id": "pair1_b",
            "source": "immo.nc",
            "title": "Superbe Villa F4 Val Plaisance",
            "description": base_desc + " Contactez notre agence pour organiser une visite.",
            "transactionType": "VENTE",
            "category": "maison_villa",
            "commune": "Nouméa",
            "quartier": "Val Plaisance",
            "currentPrice": 58000000,
            "surfaceHabitable": 180,
            "rooms": 4,
            "agencyName": "Agence A",
            "sourceUrl": "https://immo.nc/2",
        },
        # Paire 2 : ré-publication intra-portail avec baisse de 10%
        {
            "id": "pair2_a",
            "source": "yatoo.nc",
            "title": "Appartement F3 Anse Vata front de mer",
            "description": (
                "Exclusivité Anse Vata : bel appartement F3 traversant en étage élevé avec ascenseur, "
                "terrasse face au lagon, deux chambres climatisées avec placards, deux places de parking couvertes et cellier."
            ),
            "transactionType": "VENTE",
            "category": "appartement",
            "commune": "Nouméa",
            "quartier": "Anse Vata",
            "currentPrice": 32000000,
            "surfaceHabitable": 82,
            "rooms": 3,
            "agencyName": "Agence B",
            "sourceUrl": "https://yatoo.nc/a",
        },
        {
            "id": "pair2_b",
            "source": "yatoo.nc",
            "title": "Appartement F3 Anse Vata front de mer - Baisse",
            "description": (
                "Exclusivité Anse Vata : bel appartement F3 traversant en étage élevé avec ascenseur, "
                "terrasse face au lagon, deux chambres climatisées avec placards, deux places de parking couvertes et cellier."
            ),
            "transactionType": "VENTE",
            "category": "appartement",
            "commune": "Nouméa",
            "quartier": "Anse Vata",
            "currentPrice": 28800000,
            "surfaceHabitable": 82,
            "rooms": 3,
            "agencyName": "Agence B",
            "sourceUrl": "https://yatoo.nc/b",
        },
        # Paire 3 : 2 lots DISTINCTS (ne doivent PAS fusionner)
        {
            "id": "lot_12",
            "source": "immobilier.nc",
            "title": "Terrain viabilisé Lot 12 Païta",
            "description": (
                "Superbe terrain plat et viabilisé dans un lotissement calme et verdoyant de Païta "
                "avec vue dégagée sur la chaîne, proche des écoles et des commerces du village, prêt à bâtir."
            ),
            "transactionType": "VENTE",
            "category": "terrain",
            "commune": "Païta",
            "quartier": "Païta",
            "currentPrice": 16500000,
            "surfaceTerrain": 1000,
            "agencyName": "Agence C",
            "sourceUrl": "https://immobilier.nc/lot12",
        },
        {
            "id": "lot_14",
            "source": "immobilier.nc",
            "title": "Terrain viabilisé Lot 14 Païta",
            "description": (
                "Superbe terrain plat et viabilisé dans un lotissement calme et verdoyant de Païta "
                "avec vue dégagée sur la chaîne, proche des écoles et des commerces du village, prêt à bâtir."
            ),
            "transactionType": "VENTE",
            "category": "terrain",
            "commune": "Païta",
            "quartier": "Païta",
            "currentPrice": 16500000,
            "surfaceTerrain": 1000,
            "agencyName": "Agence C",
            "sourceUrl": "https://immobilier.nc/lot14",
        },
    ]

    detect_and_annotate_duplicates(listings)
    by_id = {x["id"]: x for x in listings}

    # Paire 1 et Paire 2 doivent être fusionnées chacune en 1 groupe de 2
    assert by_id["pair1_a"]["duplicateCount"] == 2
    assert by_id["pair1_b"]["duplicateCount"] == 2
    assert (by_id["pair1_a"]["isDuplicateSecondary"] ^ by_id["pair1_b"]["isDuplicateSecondary"])

    assert by_id["pair2_a"]["duplicateCount"] == 2
    assert by_id["pair2_b"]["duplicateCount"] == 2
    assert (by_id["pair2_a"]["isDuplicateSecondary"] ^ by_id["pair2_b"]["isDuplicateSecondary"])

    # Paire 3 (Lot 12 vs Lot 14) ne doit JAMAIS fusionner
    assert by_id["lot_12"]["duplicateCount"] == 1
    assert by_id["lot_14"]["duplicateCount"] == 1
    assert not by_id["lot_12"]["isDuplicateSecondary"]
    assert not by_id["lot_14"]["isDuplicateSecondary"]


def test_out_of_scope_non_nc_and_low_rent_quarantine():
    """Les annonces hors-NC (USA/France/Portugal), recherches locataire/acquéreur et loyers < 15k F
    doivent être rejetés / mis en quarantaine P0."""
    from src.processing.cleaner import is_out_of_scope_listing

    assert is_out_of_scope_listing("Recherche colocation F3 Nouméa", "") is True
    assert is_out_of_scope_listing("Maison à International (USA)", "Floride") is True
    assert is_out_of_scope_listing("Villa Mollans-sur-Ouvèze (France)", "Drôme provençale") is True
    assert is_out_of_scope_listing("Appartement T3", "Este apartamento em Lisboa tem dois elevadores") is True
    assert is_out_of_scope_listing("Villa F4 Val Plaisance", "Belle villa climatisée à Nouméa") is False

    bad_rent = {
        "id": "rent_glitch_1",
        "source": "immo.nc",
        "title": "Appartement F2 Nouméa",
        "description": "Appartement F2 bien situé au cœur de Nouméa avec parking sécurisé et terrasse.",
        "transactionType": "LOCATION",
        "category": "appartement",
        "commune": "Nouméa",
        "quartier": "Centre Ville",
        "currentPrice": 5000,
        "surfaceHabitable": 45,
        "lat": -22.275,
        "lon": 166.442,
    }
    res = evaluate_listing_quality(bad_rent)
    assert res["isQuarantined"] is True
    assert "LOYER_HABITATION_ABERRANT_BAS" in res["quarantineReasons"]


def test_non_certified_cadastre_never_flags_terre_coutumiere():
    """Le badge Terre Coutumière ne doit JAMAIS être posé sur un bien sans NIC certifié."""
    from src.analysis.cadastre_enrichment import enrich_listings

    item = {
        "id": "indic_kone",
        "source": "immobilier.nc",
        "title": "Maison F4 Koné",
        "description": "Maison familiale située dans le village de Koné proche des commerces.",
        "commune": "Koné",
        "quartier": "Koné",
        "category": "maison_villa",
        "currentPrice": 28000000,
        "lat": -21.0595,
        "lon": 164.8658,
    }
    enriched = enrich_listings([item])[0]
    if not enriched.get("isCadastreCertifie"):
        assert enriched.get("isTerreCoutumiere") is False


def test_canary_immonc_price_extraction_and_drift_guard():
    """Le vérificateur canari doit extraire les prix ImmoNC et détecter un drift si 0 prix extrait."""
    from src.quality.canary_verifier import _extract_price_from_html

    sample_html = '<div class="detail-price"><span class="venderprice">42 500 000 F CFP</span></div>'
    assert _extract_price_from_html(sample_html, "immo.nc") == 42500000
    fallback_html = "<p>Prix de vente : 185 000 XPF / mois</p>"
    assert _extract_price_from_html(fallback_html, "immo.nc") == 185000


def test_fail_closed_export_and_per_portal_amputation_block(tmp_path):
    """L'export doit bloquer sur gateStatus absent/vide (FAIL-CLOSED) et sur amputation >40% d'un portail."""
    import json
    from export_static_data import validate_staging_quality_gate

    # 1. Fichier manquant ou gateStatus vide -> BLOCK (jamais PASS par défaut)
    ok_missing, st_missing, _ = validate_staging_quality_gate(tmp_path / "missing.json")
    assert ok_missing is False and st_missing == "BLOCK"

    empty_q = tmp_path / "data_quality.staging.json"
    empty_q.write_text('{"success": true, "data": {}}', encoding="utf-8")
    ok_empty, st_empty, _ = validate_staging_quality_gate(empty_q)
    assert ok_empty is False and st_empty == "BLOCK"

    # 2. Amputation d'un portail (>40% perte vs N-1) -> BLOCK
    prev_snap = tmp_path / "prev_listings.json"
    prev_items = [
        {"id": f"immo_{i}", "source": "immobilier.nc"} for i in range(40)
    ] + [
        {"id": f"yat_{i}", "source": "yatoo.nc"} for i in range(40)
    ]
    prev_snap.write_text(json.dumps({"count": 80, "data": prev_items}), encoding="utf-8")

    # Simuler la disparition totale de yatoo.nc (0/40) alors que immobilier.nc reste sain (40/40)
    cur_items = [
        {
            "id": f"immo_{i}",
            "source": "immobilier.nc",
            "title": f"Appartement F3 Anse Vata #{i}",
            "description": "Bel appartement F3 climatisé avec terrasse, vue dégagée et parking sécurisé à Nouméa.",
            "transactionType": "VENTE",
            "category": "appartement",
            "commune": "Nouméa",
            "quartier": "Anse Vata",
            "currentPrice": 28_000_000,
            "surfaceHabitable": 75,
            "rooms": 3,
            "bedrooms": 2,
            "lat": -22.30,
            "lon": 166.44,
            "agencyPhone": "24.10.10",
            "structuredDescription": [{"title": "Synthèse", "items": ["ok"]}],
        }
        for i in range(40)
    ]
    _pub, _quar, rep = run_quality_gate(cur_items, prev_snapshot_path=prev_snap)
    assert rep["gateStatus"] == "BLOCK"
    assert any("AMPUTATION_PORTAIL (yatoo.nc" in r for r in rep["blockReasons"])


def test_crm_mandate_real_immonc_format_and_exact_floor_guard():
    """_CRM_MANDATE_RE doit distinguer les vrais mandats CRM ImmoNC (timestamps collés)
    et _extract_floor_key doit distinguer R+5 / R+6 / R+8 (zéro faux positif Aqualuna)."""
    from src.analysis.deduplicator import _extract_crm_mandate, _extract_floor_key

    assert _extract_crm_mandate([
        "https://www.immonc.com/media/5332776_1792630838_1685577003LA34481original.jpg",
        "https://www.immonc.com/media/5332776_1792630838_1685577003LA34482original.jpg",
    ]) == "LA3448"
    assert _extract_crm_mandate([
        "https://www.immonc.com/media/5332777_1792630838_1685577003LA34491original.jpg",
    ]) == "LA3449"
    assert _extract_crm_mandate([
        "https://www.immonc.com/media/5324120_1700000000_1699999999LP1651original.jpg",
        "https://www.immonc.com/media/5324120_1700000000_1699999999LP1652original.jpg",
    ]) == "LP165"

    f5 = _extract_floor_key({"title": "Appartement F4 R+5 Aqualuna", "etage": "5ème étage et +"})
    f6 = _extract_floor_key({"title": "Appartement F4 R+6 Aqualuna", "etage": "5ème étage et +"})
    f8 = _extract_floor_key({"title": "Appartement F4 R+8 Aqualuna", "etage": "5ème étage et +"})
    assert f5 == "etage_5" and f6 == "etage_6" and f8 == "etage_8"
    assert len({f5, f6, f8}) == 3


def test_indicative_cadastre_never_exposes_terre_coutumiere_typologie():
    """Le Quality Gate doit BLOQUER toute exposition de 'TERRE COUTUMIERE' dans cadastreTypologie sans NIC certifié."""
    leak_item = {
        "id": "tc_typo_leak",
        "source": "immonc",
        "title": "Appartement F2 Koné",
        "description": "Appartement F2 lumineux au centre de Koné proche des commerces et services.",
        "transactionType": "LOCATION",
        "category": "appartement",
        "commune": "Koné",
        "quartier": "Koné",
        "currentPrice": 95_000,
        "surfaceHabitable": 48,
        "lat": -21.0595,
        "lon": 164.8658,
        "isCadastreCertifie": False,
        "isTerreCoutumiere": False,
        "cadastreTypologie": "TERRE COUTUMIERE",
        "agencyPhone": "47.20.20",
        "structuredDescription": [{"title": "Synthèse", "items": ["ok"]}],
    }
    _pub, _quar, rep = run_quality_gate([leak_item])
    assert rep["gateStatus"] == "BLOCK"
    assert any("CADASTRE_INDICATIVE_TERRE_COUTUMIERE" in r for r in rep["blockReasons"])






