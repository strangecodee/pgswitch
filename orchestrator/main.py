"""FastAPI control plane for the Unified Database Backup & Recovery Platform."""

import asyncio
import re
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import catalog, cold, engines, ha, pitr
from .config import FRONTEND_DIR
from .storage import storage

AUTO_POLICY: Dict[str, Any] = {
    "enabled": False,
    "interval_sec": 60,
    "auto_verify": True,
    "last_run_at": None,
}


async def _auto_backup_loop():
    while True:
        await asyncio.sleep(max(10, int(AUTO_POLICY["interval_sec"])))
        if not AUTO_POLICY["enabled"]:
            continue
        for db_id in ("pg-cluster", "mysql-prod"):
            try:
                bkp = await asyncio.to_thread(engines.trigger_backup, db_id, "COLD")
                if AUTO_POLICY["auto_verify"]:
                    await asyncio.to_thread(engines.verify_backup, bkp["id"])
            except Exception:
                pass
        AUTO_POLICY["last_run_at"] = catalog.utc_now_iso()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    catalog.init_db()
    storage.ensure_buckets()
    task = asyncio.create_task(_auto_backup_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(
    title="pgSwitch Unified Backup & DR Orchestrator",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class BackupTriggerRequest(BaseModel):
    db_id: str = "pg-cluster"
    storage_tier: str = "COLD"
    backup_mode: str = "auto"  # auto | pitr


class RecoverRequest(BaseModel):
    db_id: str = "pg-cluster"
    strategy: str = "HOT"  # HOT | WARM | COLD
    target_point: Optional[str] = None
    backup_id: Optional[str] = None
    start_position: Optional[int] = None
    stop_position: Optional[int] = None
    dry_run: bool = False
    keep_instance: bool = True
    allow_data_loss: bool = False
    env_name: Optional[str] = None


class ChaosRequest(BaseModel):
    action: str  # stop_primary | accidental_drop
    db_id: str = "pg-cluster"


class AdvisorRequest(BaseModel):
    incident_type: str = "primary_down"  # primary_down | accidental_drop | region_outage | audit_clone
    db_id: str = "pg-cluster"
    rto_sla_sec: int = 30


class AutoPolicyRequest(BaseModel):
    enabled: bool
    interval_sec: int = 60
    auto_verify: bool = True


@app.get("/api/health")
def api_health():
    return {
        "status": "ok",
        "minio_connected": storage.minio_available,
    }


@app.get("/api/databases")
def api_databases():
    dbs = engines.discover_databases()
    backups = catalog.list_backups()
    recoveries = catalog.list_recovery_events(limit=10)
    verified_count = sum(1 for b in backups if b["verified"])
    avg_score = round(sum(b["assurance_score"] for b in backups) / len(backups), 1) if backups else 100.0
    max_rpo = max((d["rpo_lag_sec"] for d in dbs), default=0.0)
    last_rto = recoveries[0]["rto_ms"] if recoveries else None

    return {
        "databases": dbs,
        "kpis": {
            "total_databases": len(dbs),
            "total_backups": len(backups),
            "verified_backups": verified_count,
            "verification_score": avg_score,
            "current_rpo_sec": max_rpo,
            "last_rto_ms": last_rto,
            "minio_connected": storage.minio_available,
        },
    }


@app.get("/api/backups")
def api_list_backups(db_id: Optional[str] = Query(default=None)):
    return {"backups": catalog.list_backups(db_id)}


@app.post("/api/backups/trigger")
def api_trigger_backup(req: BackupTriggerRequest):
    try:
        record = engines.trigger_backup(req.db_id, req.storage_tier, req.backup_mode)
        return {"backup": record}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/backups/{backup_id}/verify")
def api_verify_backup(backup_id: str):
    try:
        updated = engines.verify_backup(backup_id)
        return {"backup": updated}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/logs/timeline")
def api_timeline():
    return {"events": engines.sync_and_get_timeline()}


@app.post("/api/recover/plan")
def api_recover_plan(req: RecoverRequest):
    try:
        plan = engines.plan_recovery(
            db_id=req.db_id,
            strategy=req.strategy,
            target_point=req.target_point,
            backup_id=req.backup_id,
            start_position=req.start_position,
            stop_position=req.stop_position,
            allow_data_loss=req.allow_data_loss,
            env_name=req.env_name,
        )
        return {"plan": plan}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/recover")
def api_recover(req: RecoverRequest):
    try:
        if req.dry_run:
            plan = engines.plan_recovery(
                db_id=req.db_id,
                strategy=req.strategy,
                target_point=req.target_point,
                backup_id=req.backup_id,
                start_position=req.start_position,
                stop_position=req.stop_position,
                allow_data_loss=req.allow_data_loss,
                env_name=req.env_name,
            )
            return {"dry_run": True, "plan": plan}

        event = engines.execute_recovery(
            db_id=req.db_id,
            strategy=req.strategy,
            target_point=req.target_point,
            backup_id=req.backup_id,
            start_position=req.start_position,
            stop_position=req.stop_position,
            keep_instance=req.keep_instance,
            allow_data_loss=req.allow_data_loss,
            env_name=req.env_name,
        )
        return {"recovery": event}
    except (pitr.RecoveryConflictError, ha.HAConflictError, cold.ColdConflictError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/cold/readiness/{db_id}")
def api_cold_readiness(db_id: str):
    if db_id not in ("pg-cluster", "mysql-prod"):
        raise HTTPException(status_code=404, detail=f"Unknown db_id: {db_id}")
    return {"readiness": cold.compute_cold_readiness(db_id)}


@app.get("/api/cold/environments")
def api_list_cold_envs(status: Optional[str] = Query(default=None)):
    return {"environments": catalog.list_cold_envs(status)}


@app.get("/api/cold/environments/{env_id}")
def api_inspect_cold_env(env_id: str):
    try:
        return {"environment": cold.inspect_cold_env(env_id)}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/cold/environments/{env_id}/cleanup")
def api_cleanup_cold_env(env_id: str):
    try:
        return {"environment": cold.cleanup_cold_env(env_id)}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/ha/status")
def api_ha_status():
    return {
        "health": ha.inspect_ha_health(),
        "audit_events": catalog.list_ha_audit_events("pg-cluster", limit=30),
    }


@app.post("/api/ha/failback")
def api_ha_failback():
    try:
        return {"failback": ha.rejoin_old_primary()}
    except ha.HAConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/recover/cleanup/{container_name}")
def api_recover_cleanup(container_name: str):
    if not re.fullmatch(r"pgswitch-pitr-[A-Za-z0-9_-]+", container_name):
        raise HTTPException(status_code=400, detail="Only valid pgswitch-pitr-* containers can be cleaned up")
    removed = pitr.cleanup_container(container_name)
    return {"removed": removed, "container": container_name}


@app.get("/api/recover/history")
def api_recover_history():
    return {"recoveries": catalog.list_recovery_events(limit=20)}


@app.post("/api/chaos/simulate")
def api_chaos_simulate(req: ChaosRequest):
    try:
        return engines.simulate_chaos(req.action, req.db_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/chaos/reset")
def api_chaos_reset():
    try:
        return engines.reset_chaos()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/advisor/recommend")
def api_advisor_recommend(req: AdvisorRequest):
    try:
        return {"recommendation": engines.recommend_recovery_strategy(req.incident_type, req.db_id, req.rto_sla_sec)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/policy/auto-backup")
def api_get_auto_policy():
    return {"policy": AUTO_POLICY}


@app.post("/api/policy/auto-backup")
def api_set_auto_policy(req: AutoPolicyRequest):
    AUTO_POLICY["enabled"] = req.enabled
    AUTO_POLICY["interval_sec"] = max(15, req.interval_sec)
    AUTO_POLICY["auto_verify"] = req.auto_verify
    return {"policy": AUTO_POLICY}


if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
def serve_index():
    index_file = FRONTEND_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Frontend index.html not found")
    return FileResponse(str(index_file))

