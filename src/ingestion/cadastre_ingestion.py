"""
Module d'ingestion et d'initialisation des référentiels Cadastre & REFIL (data.gouv.nc)
Fournit les fonctions pour télécharger, charger et indexer les parcelles et immeubles
de Nouvelle-Calédonie dans DuckDB.
"""

import os
import ssl
import time
import logging
import urllib.request
from pathlib import Path
import duckdb

logger = logging.getLogger(__name__)

DATA_GOUV_PARCELLES_URL = (
    "https://data.gouv.nc/api/v2/catalog/datasets/parcelles-cadastrales-nc/exports/parquet"
)
DATA_GOUV_REFIL_URL = (
    "https://data.gouv.nc/api/v2/catalog/datasets/referentiel-des-immeubles-localises-refil/exports/parquet"
)

DEFAULT_CADASTRE_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "cadastre"
DEFAULT_MAX_AGE_DAYS = 30


def _file_age_days(path: Path) -> float | None:
    if not path.exists() or path.stat().st_size < 1000:
        return None
    return round((time.time() - path.stat().st_mtime) / 86400.0, 2)


def _download_parquet_atomic(url: str, dest_file: Path, ctx: ssl.SSLContext, headers: dict, label: str) -> bool:
    """Télécharge un fichier Parquet de façon atomique (.tmp -> replace) sans jamais corrompre l'existant en cas d'erreur."""
    tmp_file = dest_file.with_suffix(".parquet.tmp")
    try:
        logger.info("Téléchargement %s (data.gouv.nc)...", label)
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, context=ctx, timeout=90) as resp:
            data = resp.read()
        if len(data) < 10_000:
            raise ValueError(f"Fichier {label} trop petit ({len(data)} octets)")
        tmp_file.write_bytes(data)
        # Vérification basique de validité Parquet via DuckDB avant remplacement atomique
        con = duckdb.connect()
        try:
            cnt = con.execute(f"SELECT COUNT(*) FROM read_parquet('{str(tmp_file).replace(chr(92), '/')}')").fetchone()[0]
            if cnt < 100:
                raise ValueError(f"Parquet {label} invalide ({cnt} lignes)")
        finally:
            con.close()
        os.replace(tmp_file, dest_file)
        logger.info("%s mis à jour avec succès : %s octets (%d lignes)", label, len(data), cnt)
        return True
    except Exception as exc:
        logger.warning("Échec rafraîchissement %s (conservation copie locale si présente) : %s", label, exc)
        if tmp_file.exists():
            try:
                tmp_file.unlink()
            except Exception:
                pass
        if not dest_file.exists() or dest_file.stat().st_size < 1000:
            raise
        return False


def ensure_cadastre_data(
    target_dir: Path | None = None,
    max_age_days: int | None = None,
    force_refresh: bool = False,
) -> tuple[Path, Path]:
    """
    Vérifie la présence (et la fraîcheur si max_age_days ou force_refresh est demandé) des fichiers Parquet
    locaux pour le Cadastre NC et REFIL DITTT. Téléchargement atomique avec repli sûr sur la copie locale.
    """
    dest_dir = target_dir or DEFAULT_CADASTRE_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)

    parcelles_file = dest_dir / "parcelles_nc.parquet"
    refil_file = dest_dir / "refil_nc.parquet"

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    headers = {"User-Agent": "Mozilla/5.0 (ImmobilierNC/2.0; OpenData Ingestion)"}

    p_age = _file_age_days(parcelles_file)
    r_age = _file_age_days(refil_file)
    need_p = force_refresh or (p_age is None) or (max_age_days is not None and p_age > max_age_days)
    need_r = force_refresh or (r_age is None) or (max_age_days is not None and r_age > max_age_days)

    refreshed_any = False
    if need_p:
        if _download_parquet_atomic(DATA_GOUV_PARCELLES_URL, parcelles_file, ctx, headers, "Cadastre NC (parcelles_nc)"):
            refreshed_any = True
    if need_r:
        if _download_parquet_atomic(DATA_GOUV_REFIL_URL, refil_file, ctx, headers, "REFIL DITTT (refil_nc)"):
            refreshed_any = True

    if refreshed_any:
        # Invalider le singleton spatial en mémoire s'il était déjà chargé
        try:
            import src.analysis.cadastre_enrichment as ce_mod
            for attr_name in ("_GLOBAL_INDEX", "_GLOBAL_CADASTRE_INDEX"):
                idx_obj = getattr(ce_mod, attr_name, None)
                if idx_obj is not None:
                    idx_obj.is_loaded = False
        except Exception:
            pass

    return parcelles_file, refil_file


def get_cadastre_freshness(target_dir: Path | None = None) -> dict:
    """Retourne l'âge en jours des fichiers Parquet Cadastre NC & REFIL DITTT."""
    dest_dir = target_dir or DEFAULT_CADASTRE_DIR
    parcelles_file = dest_dir / "parcelles_nc.parquet"
    refil_file = dest_dir / "refil_nc.parquet"
    p_age = _file_age_days(parcelles_file)
    r_age = _file_age_days(refil_file)
    ages = [a for a in (p_age, r_age) if a is not None]
    return {
        "parcelles_age_days": p_age,
        "refil_age_days": r_age,
        "max_age_observed_days": max(ages) if ages else None,
        "missing": (p_age is None or r_age is None),
    }


def refresh_cadastre_if_stale(
    target_dir: Path | None = None,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
) -> dict:
    """
    Contrôle l'âge des référentiels Cadastre NC & REFIL DITTT et les rafraîchit automatiquement depuis data.gouv.nc
    s'ils dépassent `max_age_days` jours (30 jours par défaut). Sans danger hors-ligne (conserve les fichiers locaux)
    tout en remontant explicitement tout échec réseau au lieu d'un faux succès.
    """
    dest_dir = target_dir or DEFAULT_CADASTRE_DIR
    parcelles_file = dest_dir / "parcelles_nc.parquet"
    refil_file = dest_dir / "refil_nc.parquet"
    p_before = _file_age_days(parcelles_file)
    r_before = _file_age_days(refil_file)
    p_mtime_before = parcelles_file.stat().st_mtime if parcelles_file.exists() else None
    r_mtime_before = refil_file.stat().st_mtime if refil_file.exists() else None
    was_stale = (p_before is None or p_before > max_age_days or r_before is None or r_before > max_age_days)

    refreshed = False
    error_msg = None
    if was_stale:
        try:
            ensure_cadastre_data(dest_dir, max_age_days=max_age_days)
            p_mtime_after = parcelles_file.stat().st_mtime if parcelles_file.exists() else None
            r_mtime_after = refil_file.stat().st_mtime if refil_file.exists() else None
            p_updated = (p_mtime_after is not None and p_mtime_after != p_mtime_before)
            r_updated = (r_mtime_after is not None and r_mtime_after != r_mtime_before)
            refreshed = bool(p_updated or r_updated)
            p_after = _file_age_days(parcelles_file)
            r_after = _file_age_days(refil_file)
            still_stale = (p_after is None or p_after > max_age_days or r_after is None or r_after > max_age_days)
            if still_stale and not refreshed:
                error_msg = "REFRESH_FAILED_STALE_FALLBACK"
        except Exception as exc:
            error_msg = str(exc)

    return {
        "max_age_days": max_age_days,
        "parcelles_age_days": _file_age_days(parcelles_file),
        "refil_age_days": _file_age_days(refil_file),
        "was_stale": was_stale,
        "refreshed": refreshed,
        "error": error_msg,
    }


def init_cadastre_tables(con: duckdb.DuckDBPyConnection, cadastre_dir: Path | None = None) -> None:
    """
    Initialise l'extension spatiale DuckDB et configure les vues sur le Cadastre et REFIL.
    """
    parcelles_file, refil_file = ensure_cadastre_data(cadastre_dir)
    parcelles_str = str(parcelles_file).replace("\\", "/")
    refil_str = str(refil_file).replace("\\", "/")

    # Activer l'extension spatiale
    try:
        con.execute("INSTALL spatial;")
    except Exception:
        pass
    try:
        con.execute("LOAD spatial;")
    except Exception as e:
        logger.warning("Impossible de charger l'extension spatial DuckDB: %s", e)

    # Créer les vues permanentes ou tables
    con.execute(f"""
        CREATE VIEW IF NOT EXISTS cadastre_parcelles AS
        SELECT * FROM '{parcelles_str}'
    """)

    con.execute(f"""
        CREATE VIEW IF NOT EXISTS cadastre_refil AS
        SELECT * FROM '{refil_str}'
    """)
    logger.info("Vues cadastre_parcelles et cadastre_refil créées dans DuckDB.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    p_path, r_path = ensure_cadastre_data()
    print(f"Parcelles: {p_path} (taille: {p_path.stat().st_size} octets)")
    print(f"REFIL: {r_path} (taille: {r_path.stat().st_size} octets)")
    test_con = duckdb.connect()
    init_cadastre_tables(test_con)
    p_count = test_con.execute("SELECT count(*) FROM cadastre_parcelles").fetchone()[0]
    r_count = test_con.execute("SELECT count(*) FROM cadastre_refil").fetchone()[0]
    print(f"Comptage: {p_count} parcelles, {r_count} immeubles REFIL.")
