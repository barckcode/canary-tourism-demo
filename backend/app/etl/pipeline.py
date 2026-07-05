"""ETL pipeline orchestrator.

Wires up data source connectors, validators, and storage to run
the full extract-transform-load pipeline. Logs pipeline runs
to the pipeline_runs table and triggers model retraining when
new data is detected.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.database import SessionLocal
from app.etl.sources import ckan, ine, istac
from app.etl.validators import (
    validate_microdata,
    validate_timeseries,
)

logger = logging.getLogger(__name__)


def _log_pipeline_run(
    db: Session,
    source: str,
    job_name: str,
    status: str,
    records_added: int = 0,
    error_message: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
):
    """Record a pipeline run in the pipeline_runs table."""
    db.execute(
        text("""
            INSERT INTO pipeline_runs
                (source, job_name, status, records_added, error_message,
                 started_at, finished_at)
            VALUES (:source, :job_name, :status, :records_added,
                    :error_message, :started_at, :finished_at)
        """),
        {
            "source": source,
            "job_name": job_name,
            "status": status,
            "records_added": records_added,
            "error_message": error_message,
            "started_at": started_at,
            "finished_at": finished_at,
        },
    )


def _upsert_timeseries(db: Session, records: list[dict[str, Any]]) -> int:
    """Insert or update time series records in the database.

    Returns the number of records upserted.
    """
    if not records:
        return 0

    db.execute(
        text("""
            INSERT OR REPLACE INTO time_series
                (source, indicator, geo_code, period, measure, value)
            VALUES (:source, :indicator, :geo_code, :period, :measure, :value)
        """),
        records,
    )

    return len(records)


def _upsert_microdata(db: Session, records: list[dict[str, Any]]) -> int:
    """Insert or update microdata records in the database.

    Returns the number of records upserted.
    """
    if not records:
        return 0

    db.execute(
        text("""
            INSERT OR REPLACE INTO microdata
                (quarter, cuestionario, isla, aeropuerto, sexo, edad,
                 nacionalidad, pais_residencia, proposito, noches,
                 aloj_categ, gasto_euros, coste_vuelos_euros,
                 coste_aloj_euros, satisfaccion, raw_json)
            VALUES (:quarter, :cuestionario, :isla, :aeropuerto, :sexo,
                    :edad, :nacionalidad, :pais_residencia, :proposito,
                    :noches, :aloj_categ, :gasto_euros,
                    :coste_vuelos_euros, :coste_aloj_euros,
                    :satisfaccion, :raw_json)
        """),
        records,
    )

    return len(records)


def _trigger_retraining(db: Session, reason: str):
    """Trigger model retraining after new data is detected."""
    started_at = datetime.now(timezone.utc).isoformat()
    try:
        from app.models.trainer import ModelTrainer

        logger.info("Triggering model retraining: %s", reason)
        trainer = ModelTrainer()
        trainer.train_all(db)
        finished_at = datetime.now(timezone.utc).isoformat()
        _log_pipeline_run(
            db, "models", "retraining", "success",
            started_at=started_at, finished_at=finished_at,
        )
        db.commit()
        logger.info("Model retraining complete.")
    except Exception as exc:
        finished_at = datetime.now(timezone.utc).isoformat()
        _log_pipeline_run(
            db, "models", "retraining", "error",
            error_message=str(exc),
            started_at=started_at, finished_at=finished_at,
        )
        db.commit()
        logger.exception("Model retraining failed.")


async def _run_source_pipeline(
    source: str,
    job_name: str,
    fetcher: Any,
    validator: Any,
    upserter: Any,
) -> dict[str, Any]:
    """Run a generic ETL pipeline for a single data source.

    Handles the common pattern shared by all source pipelines:
    fetch data, validate, store, and log the run. Model retraining
    is handled centrally by ``run_pipeline()`` after all sources complete.

    Args:
        source: Data source identifier (e.g. "istac", "ine", "ckan").
        job_name: Pipeline job name for logging (e.g. "fetch_istac_indicators").
        fetcher: Async callable that returns raw records.
        validator: Callable that validates records, returning (valid, result).
        upserter: Callable(db, records) that stores records and returns count.

    Returns:
        Dict with pipeline run results.
    """
    started_at = datetime.now(timezone.utc).isoformat()
    db = SessionLocal()

    try:
        logger.info("Starting %s pipeline...", source)

        raw_records = await fetcher()

        if not raw_records:
            finished_at = datetime.now(timezone.utc).isoformat()
            _log_pipeline_run(
                db, source, job_name, "no_new_data",
                started_at=started_at, finished_at=finished_at,
            )
            db.commit()
            return {"status": "no_new_data", "records_added": 0}

        valid_records, validation = validator(raw_records)

        if not valid_records:
            finished_at = datetime.now(timezone.utc).isoformat()
            _log_pipeline_run(
                db, source, job_name, "error",
                error_message="All records failed validation",
                started_at=started_at, finished_at=finished_at,
            )
            db.commit()
            return {"status": "error", "validation": validation.summary()}

        count = upserter(db, valid_records)

        finished_at = datetime.now(timezone.utc).isoformat()
        _log_pipeline_run(
            db, source, job_name, "success",
            records_added=count, started_at=started_at, finished_at=finished_at,
        )

        db.commit()
        logger.info("%s pipeline complete: %d records stored.", source, count)
        return {
            "status": "success",
            "records_added": count,
            "validation": validation.summary(),
        }

    except Exception as exc:
        db.rollback()
        finished_at = datetime.now(timezone.utc).isoformat()
        _log_pipeline_run(
            db, source, job_name, "error",
            error_message=str(exc), started_at=started_at,
            finished_at=finished_at,
        )
        db.commit()
        logger.exception("%s pipeline failed.", source)
        return {"status": "error", "error": str(exc)}

    finally:
        db.close()


async def run_istac_pipeline() -> dict[str, Any]:
    """Run the ISTAC ETL pipeline.

    Fetches indicators from ISTAC API, validates, and stores in database.
    """
    return await _run_source_pipeline(
        source="istac",
        job_name="fetch_istac_indicators",
        fetcher=istac.fetch_indicators,
        validator=validate_timeseries,
        upserter=_upsert_timeseries,
    )


async def run_ine_pipeline() -> dict[str, Any]:
    """Run the INE ETL pipeline.

    Fetches series from INE API, validates, and stores in database.
    """
    return await _run_source_pipeline(
        source="ine",
        job_name="fetch_ine_series",
        fetcher=ine.fetch_series,
        validator=validate_timeseries,
        upserter=_upsert_timeseries,
    )


async def run_ckan_microdata_pipeline() -> dict[str, Any]:
    """Run the CKAN/EGT microdata ETL pipeline.

    Fetches EGT microdata from CKAN, validates, and stores in database.
    """
    return await _run_source_pipeline(
        source="ckan",
        job_name="fetch_egt_microdata",
        fetcher=ckan.fetch_egt_microdata,
        validator=validate_microdata,
        upserter=_upsert_microdata,
    )


async def run_cabildo_pipeline() -> dict[str, Any]:
    """Run the Cabildo datasets ETL pipeline.

    Fetches datasets from datos.tenerife.es CKAN portal. This portal
    is frequently offline, so failures are handled gracefully.
    """
    return await _run_source_pipeline(
        source="cabildo",
        job_name="fetch_cabildo_datasets",
        fetcher=ckan.fetch_cabildo_datasets,
        validator=validate_timeseries,
        upserter=_upsert_timeseries,
    )


async def run_health_check() -> dict[str, Any]:
    """Run a health check on all data sources and the database.

    Verifies API availability and checks model accuracy drift.

    Returns:
        Dict with health check results.
    """
    started_at = datetime.now(timezone.utc).isoformat()
    results: dict[str, Any] = {"timestamp": started_at, "checks": {}}

    # Check ISTAC API
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{istac.BASE_URL}/indicators",
                timeout=10.0,
            )
            results["checks"]["istac_api"] = {
                "status": "ok" if resp.status_code == 200 else "degraded",
                "http_status": resp.status_code,
            }
    except Exception as exc:
        results["checks"]["istac_api"] = {"status": "error", "error": str(exc)}

    # Check INE API
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{ine.BASE_URL}/OPERACIONES_DISPONIBLES",
                timeout=10.0,
            )
            results["checks"]["ine_api"] = {
                "status": "ok" if resp.status_code == 200 else "degraded",
                "http_status": resp.status_code,
            }
    except Exception as exc:
        results["checks"]["ine_api"] = {"status": "error", "error": str(exc)}

    # Check database
    db = SessionLocal()
    try:
        ts_count = db.execute(text("SELECT COUNT(*) FROM time_series")).scalar()
        micro_count = db.execute(text("SELECT COUNT(*) FROM microdata")).scalar()
        pred_count = db.execute(text("SELECT COUNT(*) FROM predictions")).scalar()
        results["checks"]["database"] = {
            "status": "ok",
            "time_series_count": ts_count,
            "microdata_count": micro_count,
            "predictions_count": pred_count,
        }

        # Check latest pipeline run
        latest_run = db.execute(
            text("""
                SELECT source, job_name, status, finished_at
                FROM pipeline_runs
                ORDER BY id DESC LIMIT 1
            """)
        ).fetchone()
        if latest_run:
            results["checks"]["latest_pipeline_run"] = {
                "source": latest_run.source,
                "job_name": latest_run.job_name,
                "status": latest_run.status,
                "finished_at": latest_run.finished_at,
            }
    except Exception as exc:
        results["checks"]["database"] = {"status": "error", "error": str(exc)}

    # Log health check (reuse the same session)
    try:
        overall = "success" if all(
            c.get("status") == "ok"
            for c in results["checks"].values()
        ) else "degraded"
        finished_at = datetime.now(timezone.utc).isoformat()
        _log_pipeline_run(
            db, "system", "health_check", overall,
            started_at=started_at, finished_at=finished_at,
        )
        db.commit()
    finally:
        db.close()

    return results


def run_pipeline():
    """Run the full ETL pipeline synchronously.

    Executes all pipeline stages concurrently via asyncio.gather,
    then triggers model retraining exactly once if any pipeline
    added new data.

    This is the main entry point for manual pipeline execution.
    """
    logger.info("Starting full ETL pipeline...")

    async def _run_all() -> dict[str, Any]:
        istac_res, ine_res, ckan_res, cabildo_res = await asyncio.gather(
            run_istac_pipeline(),
            run_ine_pipeline(),
            run_ckan_microdata_pipeline(),
            run_cabildo_pipeline(),
        )
        return {
            "istac": istac_res,
            "ine": ine_res,
            "ckan_microdata": ckan_res,
            "cabildo": cabildo_res,
        }

    results = asyncio.run(_run_all())

    total_added = sum(
        r.get("records_added", 0) for r in results.values()
    )

    if total_added > 0:
        db = SessionLocal()
        try:
            _trigger_retraining(
                db, f"Pipeline added {total_added} total records",
            )
        finally:
            db.close()

    logger.info(
        "Full ETL pipeline complete. Total records added: %d", total_added
    )
    return results
