"""
Exportateur de snapshots statiques sécurisé par Publish Guard FAIL-CLOSED (Staging -> Validation -> Atomic Swap).
Empêche toute publication corrompue ou amputée sur GitHub Pages / Vercel / Netlify si le Quality Gate est BLOCK ou absent.
Supporte :
  - Mode HTTP (défaut) : interroge http://127.0.0.1:8080/api/*
  - Mode autonome (--standalone, ou repli auto si serveur local arrêté) : génère directement les 4 payloads depuis DuckDB
"""
import json
import os
import sys
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

ENDPOINTS = [
    ("http://127.0.0.1:8080/api/listings", BASE_DIR / "data_listings.json"),
    ("http://127.0.0.1:8080/api/sources", BASE_DIR / "data_sources.json"),
    ("http://127.0.0.1:8080/api/agencies", BASE_DIR / "data_agencies.json"),
    ("http://127.0.0.1:8080/api/quality", BASE_DIR / "data_quality.json"),
]


def _stage_via_http() -> list[tuple[Path, Path, bytes]]:
    staged: list[tuple[Path, Path, bytes]] = []
    for url, filepath in ENDPOINTS:
        with urllib.request.urlopen(url, timeout=60) as resp:
            data = resp.read()
        parsed = json.loads(data.decode("utf-8"))
        if not isinstance(parsed, dict) or parsed.get("success") is False:
            raise ValueError(f"Payload invalide depuis {url}")
        staging_path = filepath.with_suffix(".staging.json")
        staging_path.write_bytes(data)
        staged.append((staging_path, filepath, data))
        print(f"  Staged {filepath.name} ({len(data):,} bytes) [HTTP]")
    return staged


def _stage_standalone() -> list[tuple[Path, Path, bytes]]:
    """Génère directement les 4 snapshots atomiques depuis Python/DuckDB sans dépendre d'un serveur HTTP actif."""
    sys.path.insert(0, str(BASE_DIR))
    import server as srv

    srv.invalidate_listings_cache()
    listings_bytes, _ = srv.NCImmoAPIHandler.build_listings_payload_bytes()
    with srv._CACHE_LOCK:
        q_report = srv._CACHED_QUALITY_REPORT
    if not isinstance(q_report, dict) or not q_report.get("gateStatus"):
        raise RuntimeError("Quality Gate absent après build_listings_payload_bytes (FAIL-CLOSED)")

    sources_dict = srv.NCImmoAPIHandler.build_sources_payload_dict()
    agencies_dict = srv.NCImmoAPIHandler.build_agencies_payload_dict()
    quality_dict = {"success": True, "data": srv.sanitize_for_json(q_report)}

    payloads = [
        (BASE_DIR / "data_listings.json", listings_bytes),
        (BASE_DIR / "data_sources.json", json.dumps(srv.sanitize_for_json(sources_dict), default=str, ensure_ascii=False, allow_nan=False).encode("utf-8")),
        (BASE_DIR / "data_agencies.json", json.dumps(srv.sanitize_for_json(agencies_dict), default=str, ensure_ascii=False, allow_nan=False).encode("utf-8")),
        (BASE_DIR / "data_quality.json", json.dumps(quality_dict, default=str, ensure_ascii=False, allow_nan=False).encode("utf-8")),
    ]

    staged: list[tuple[Path, Path, bytes]] = []
    for filepath, data in payloads:
        parsed = json.loads(data.decode("utf-8"))
        if not isinstance(parsed, dict) or parsed.get("success") is False:
            raise ValueError(f"Payload autonome invalide pour {filepath.name}")
        staging_path = filepath.with_suffix(".staging.json")
        staging_path.write_bytes(data)
        staged.append((staging_path, filepath, data))
        print(f"  Staged {filepath.name} ({len(data):,} bytes) [STANDALONE]")
    return staged


def validate_staging_quality_gate(q_stage: Path, allow_block: bool = False) -> tuple[bool, str, dict]:
    """
    Validation FAIL-CLOSED du rapport Quality Gate stagé :
    - Si fichier absent, illisible, ou gateStatus manquant/inconnu -> BLOCK (jamais PASS par défaut !).
    """
    if not q_stage.exists():
        return False, "BLOCK", {"blockReasons": ["QUALITY_REPORT_MISSING"]}
    try:
        q_payload = (json.loads(q_stage.read_text(encoding="utf-8")) or {}).get("data") or {}
    except Exception as exc:
        return False, "BLOCK", {"blockReasons": [f"QUALITY_REPORT_INVALID_JSON: {exc}"]}

    gate_status = str(q_payload.get("gateStatus") or "").strip().upper()
    if gate_status not in ("PASS", "WARN", "BLOCK"):
        return False, "BLOCK", {"blockReasons": [f"QUALITY_GATE_STATUS_INVALID ({gate_status or 'EMPTY'})"]}

    summary = q_payload.get("summary") or {}
    print(
        f"  [QUALITY GATE] Status={gate_status} | Publiées={summary.get('publishedCount')} | "
        f"Quarantaine={summary.get('quarantinedCount')} | Score moyen={summary.get('avgScore')}/100 | "
        f"Grade A={summary.get('gradeAPct')}% | Fusionnées={summary.get('fusionEnrichedCount')}"
    )
    if gate_status == "BLOCK" and not allow_block:
        return False, gate_status, q_payload
    return True, gate_status, q_payload


def main(allow_block: bool = False, standalone: bool = False) -> int:
    print("Exporting static snapshots with Production Quality Gate FAIL-CLOSED (staging -> atomic swap)...")
    staged: list[tuple[Path, Path, bytes]] = []

    try:
        if standalone:
            staged = _stage_standalone()
        else:
            try:
                staged = _stage_via_http()
            except Exception as http_err:
                print(f"  [INFO] Serveur HTTP local indisponible ({http_err}) -> bascule en mode autonome DuckDB...")
                for sp, _, _ in staged:
                    sp.unlink(missing_ok=True)
                staged = _stage_standalone()
    except Exception as e:
        print(f"  [ERROR] Export failed (FAIL-CLOSED): {e}")
        for sp, _, _ in staged:
            sp.unlink(missing_ok=True)
        return 1

    # Vérification bloquante FAIL-CLOSED du Quality Gate sur data_quality.staging.json
    q_stage = BASE_DIR / "data_quality.staging.json"
    ok, gate_status, q_payload = validate_staging_quality_gate(q_stage, allow_block=allow_block)
    if not ok:
        print(f"  [BLOCKED] Publication bloquée par Quality Gate (Status={gate_status}) : {q_payload.get('blockReasons')}")
        for sp, _, _ in staged:
            sp.unlink(missing_ok=True)
        return 2

    # Swap atomique (os.replace) : aucun fichier corrompu / partiel en production
    for sp, fp, _ in staged:
        os.replace(sp, fp)
        print(f"  Published {fp.name} (atomic swap OK)")

    print("Static data snapshots validated and ready for production!")
    return 0


if __name__ == "__main__":
    sys.exit(main(allow_block="--force" in sys.argv, standalone="--standalone" in sys.argv))
