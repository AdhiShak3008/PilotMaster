from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import re
import threading
from typing import Any, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session

from DocPilot.backend.app.core.dependencies import get_current_user
from DocPilot.backend.app.db.database import SessionLocal
from DocPilot.backend.app.db.session import get_db
from DocPilot.backend.app.models.document import Document
from DocPilot.backend.app.models.user import User
from DocPilot.backend.app.models.workspace import (
    Workspace,
    WorkspaceAccessRequest,
    WorkspaceMember,
)
from pilotcore.config import REDIS_URL
from pilotcore.retrieval.backends import QdrantBackend, get_vector_backend
from pilotcore.retrieval.embeddings import get_embeddings_batch

router = APIRouter()
_DATASET_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="corpus-dataset")
_LOCAL_LOCKS: set[str] = set()
_LOCAL_LOCK_GUARD = threading.Lock()
_INGEST_PROGRESS: dict[int, dict[str, Any]] = {}
_PROGRESS_LOCK = threading.Lock()


def _set_ingest_progress(workspace_id: int, **fields: Any) -> None:
    with _PROGRESS_LOCK:
        cur = _INGEST_PROGRESS.get(
            workspace_id,
            {"status": "idle", "phase": "idle", "percent": 0, "processed": 0, "total": 0, "message": ""},
        )
        cur.update(fields)
        _INGEST_PROGRESS[workspace_id] = cur


@contextmanager
def acquire_workspace_lock(lock_name: str, ttl_seconds: int = 15):
    """
    DiffWeave-inspired distributed mutex (Redis SET NX EX with local fallback)
    to prevent race conditions during workspace creation, member updates, or dataset ingestion.
    """
    redis_client = None
    acquired_redis = False
    if REDIS_URL:
        try:
            import redis

            redis_client = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=0.5)
            acquired_redis = bool(redis_client.set(f"pilotmaster:lock:{lock_name}", "1", nx=True, ex=ttl_seconds))
            if not acquired_redis:
                raise HTTPException(status_code=409, detail="Workspace operation already in progress.")
        except HTTPException:
            raise
        except Exception:
            redis_client = None

    if not redis_client:
        with _LOCAL_LOCK_GUARD:
            if lock_name in _LOCAL_LOCKS:
                raise HTTPException(status_code=409, detail="Workspace operation already in progress.")
            _LOCAL_LOCKS.add(lock_name)

    try:
        yield
    finally:
        if redis_client and acquired_redis:
            try:
                redis_client.delete(f"pilotmaster:lock:{lock_name}")
            except Exception:
                pass
        else:
            with _LOCAL_LOCK_GUARD:
                _LOCAL_LOCKS.discard(lock_name)


def compute_content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9-]+", "-", name.strip().lower()).strip("-")
    return base or f"ws-{uuid.uuid4().hex[:6]}"


def _require_member(db: Session, workspace_id: int, user_id: int, admin_only: bool = False) -> WorkspaceMember:
    member = (
        db.query(WorkspaceMember)
        .filter(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
        .first()
    )
    if not member:
        raise HTTPException(status_code=403, detail="Not a member of this workspace.")
    if admin_only and member.role != "admin":
        raise HTTPException(status_code=403, detail="Corpus Admin privileges required.")
    return member


class CreateWorkspaceRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    mode: Literal["corpus", "normal"] = "corpus"
    visibility: Literal["private", "public"] = "private"


class RequestAccessPayload(BaseModel):
    message: Optional[str] = None
    requested_role: Literal["member", "admin"] = "member"


class DecideRequestPayload(BaseModel):
    decision: Literal["approved", "rejected"]
    acl_groups: list[str] = Field(default_factory=lambda: ["all", "member"])


class AddMemberRequest(BaseModel):
    user_id: int
    role: Literal["admin", "member"] = "member"
    acl_groups: list[str] = Field(default_factory=list)


class InspectDatasetRequest(BaseModel):
    dataset_id: str
    config_name: Optional[str] = None
    split: str = "train"


class IngestDatasetRequest(BaseModel):
    preset: Optional[Literal["uap_gov", "nuforc", "sec_edgar", "wikipedia", "custom"]] = "custom"
    dataset_id: Optional[str] = None
    config_name: Optional[str] = None
    split: str = "train"
    text_column: str = "text"
    metadata_columns: list[str] = Field(default_factory=list)
    limit: int = Field(default=500, ge=1, le=100000)


@router.get("/")
def list_workspaces(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(Workspace, WorkspaceMember)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
        .filter(WorkspaceMember.user_id == current_user.id)
        .order_by(Workspace.id.asc())
        .all()
    )
    result = []
    for ws, mem in rows:
        doc_count = db.query(Document).filter(Document.workspace_id == ws.id).count()
        result.append(
            {
                "id": ws.id,
                "name": ws.name,
                "slug": ws.slug,
                "mode": ws.mode,
                "visibility": getattr(ws, "visibility", "private"),
                "role": mem.role,
                "acl_groups": json.loads(mem.acl_groups_json or "[]"),
                "doc_count": doc_count,
                "doc_limit": ws.doc_limit,
                "qdrant_collection": ws.qdrant_collection,
            }
        )
    return result


@router.post("/")
def create_workspace(
    request: CreateWorkspaceRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if request.mode == "corpus":
        user_plan = getattr(current_user, "plan", "free")
        user_email = getattr(current_user, "email", "")
        if user_plan != "pro" or user_email == "corpus_member@pilotmaster.ai":
            raise HTTPException(
                status_code=403,
                detail="Corpus Admin (Pro plan) privileges required to create a Corpus Workspace.",
            )

    slug = _slugify(request.name)
    with acquire_workspace_lock(f"create_ws:{slug}"):
        existing = db.query(Workspace).filter(Workspace.slug == slug).first()
        if existing:
            slug = f"{slug}-{uuid.uuid4().hex[:4]}"

        ws = Workspace(
            name=request.name.strip(),
            slug=slug,
            owner_id=current_user.id,
            mode=request.mode,
            visibility=request.visibility,
            qdrant_collection="pilotmaster_default",
            doc_limit=None if request.mode == "corpus" else 10,
        )
        db.add(ws)
        db.flush()

        member = WorkspaceMember(
            workspace_id=ws.id,
            user_id=current_user.id,
            role="admin",
            acl_groups_json=json.dumps(["admin", "all"]),
        )
        db.add(member)
        db.commit()
        db.refresh(ws)

    return {
        "id": ws.id,
        "name": ws.name,
        "slug": ws.slug,
        "mode": ws.mode,
        "visibility": ws.visibility,
        "role": "admin",
        "doc_limit": ws.doc_limit,
    }


@router.get("/discover")
def discover_workspaces(
    include_private: bool = True,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List public workspaces (and optionally private org workspaces) with membership status."""
    query = db.query(Workspace)
    if not include_private:
        query = query.filter(Workspace.visibility == "public")
    all_ws = query.order_by(Workspace.id.desc()).limit(50).all()

    my_memberships = {
        m.workspace_id: m.role
        for m in db.query(WorkspaceMember)
        .filter(WorkspaceMember.user_id == current_user.id)
        .all()
    }
    my_requests = {
        r.workspace_id: r.status
        for r in db.query(WorkspaceAccessRequest)
        .filter(WorkspaceAccessRequest.user_id == current_user.id)
        .all()
    }

    return [
        {
            "id": ws.id,
            "name": ws.name,
            "slug": ws.slug,
            "mode": ws.mode,
            "visibility": getattr(ws, "visibility", "private"),
            "membership_status": (
                "member"
                if ws.id in my_memberships
                else my_requests.get(ws.id, "none")
            ),
            "role": my_memberships.get(ws.id),
        }
        for ws in all_ws
    ]


@router.post("/{workspace_id}/follow")
def follow_public_workspace(
    workspace_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """1-click join/follow for public workspaces."""
    ws = db.query(Workspace).filter(Workspace.id == workspace_id).first()
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found.")
    if getattr(ws, "visibility", "private") != "public":
        raise HTTPException(status_code=403, detail="Private workspace requires an access request.")

    with acquire_workspace_lock(f"ws_member:{workspace_id}:{current_user.id}"):
        existing = (
            db.query(WorkspaceMember)
            .filter(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == current_user.id,
            )
            .first()
        )
        if not existing:
            existing = WorkspaceMember(
                workspace_id=workspace_id,
                user_id=current_user.id,
                role="member",
                acl_groups_json=json.dumps(["all", "follower"]),
            )
            db.add(existing)
            db.commit()

    return {"status": "joined", "workspace_id": workspace_id, "role": existing.role}


@router.post("/{workspace_id}/request-access")
def request_workspace_access(
    workspace_id: int,
    payload: RequestAccessPayload,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Request access to a private workspace (or auto-join if public)."""
    ws = db.query(Workspace).filter(Workspace.id == workspace_id).first()
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found.")

    if getattr(ws, "visibility", "private") == "public":
        return follow_public_workspace(workspace_id, current_user=current_user, db=db)

    existing_mem = (
        db.query(WorkspaceMember)
        .filter(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == current_user.id,
        )
        .first()
    )
    if existing_mem:
        return {"status": "already_member", "workspace_id": workspace_id, "role": existing_mem.role}

    with acquire_workspace_lock(f"ws_req:{workspace_id}:{current_user.id}"):
        req = (
            db.query(WorkspaceAccessRequest)
            .filter(
                WorkspaceAccessRequest.workspace_id == workspace_id,
                WorkspaceAccessRequest.user_id == current_user.id,
            )
            .first()
        )
        if req:
            req.status = "pending"
            req.requested_role = payload.requested_role
            req.message = payload.message
        else:
            req = WorkspaceAccessRequest(
                workspace_id=workspace_id,
                user_id=current_user.id,
                requested_role=payload.requested_role,
                status="pending",
                message=payload.message,
            )
            db.add(req)
        db.commit()
        db.refresh(req)

    return {"status": "pending", "request_id": req.id, "workspace_id": workspace_id}


@router.get("/{workspace_id}/requests")
def list_access_requests(
    workspace_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Corpus Admin lists pending access requests for this workspace."""
    _require_member(db, workspace_id, current_user.id, admin_only=True)
    rows = (
        db.query(WorkspaceAccessRequest, User)
        .join(User, User.id == WorkspaceAccessRequest.user_id)
        .filter(
            WorkspaceAccessRequest.workspace_id == workspace_id,
            WorkspaceAccessRequest.status == "pending",
        )
        .order_by(WorkspaceAccessRequest.id.asc())
        .all()
    )
    return [
        {
            "request_id": req.id,
            "user_id": u.id,
            "username": u.username,
            "email": u.email,
            "requested_role": req.requested_role,
            "message": req.message,
            "status": req.status,
        }
        for req, u in rows
    ]


@router.post("/{workspace_id}/requests/{request_id}/decide")
def decide_access_request(
    workspace_id: int,
    request_id: int,
    payload: DecideRequestPayload,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Corpus Admin approves or rejects a pending access request."""
    _require_member(db, workspace_id, current_user.id, admin_only=True)

    with acquire_workspace_lock(f"ws_decide:{workspace_id}:{request_id}"):
        req = (
            db.query(WorkspaceAccessRequest)
            .filter(
                WorkspaceAccessRequest.id == request_id,
                WorkspaceAccessRequest.workspace_id == workspace_id,
            )
            .first()
        )
        if not req:
            raise HTTPException(status_code=404, detail="Access request not found.")

        req.status = payload.decision
        if payload.decision == "approved":
            mem = (
                db.query(WorkspaceMember)
                .filter(
                    WorkspaceMember.workspace_id == workspace_id,
                    WorkspaceMember.user_id == req.user_id,
                )
                .first()
            )
            if not mem:
                mem = WorkspaceMember(
                    workspace_id=workspace_id,
                    user_id=req.user_id,
                    role=req.requested_role,
                    acl_groups_json=json.dumps(payload.acl_groups),
                )
                db.add(mem)
            else:
                mem.role = req.requested_role
                mem.acl_groups_json = json.dumps(payload.acl_groups)
        db.commit()

    return {"request_id": request_id, "status": req.status}


@router.get("/users/search")
def search_users(
    q: str = Query(..., min_length=1),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    term = f"%{q.strip()}%"
    users = (
        db.query(User)
        .filter(or_(User.username.ilike(term), User.email.ilike(term)))
        .limit(15)
        .all()
    )
    return [
        {"id": u.id, "username": u.username, "email": u.email}
        for u in users
    ]


@router.get("/{workspace_id}/members")
def list_workspace_members(
    workspace_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_member(db, workspace_id, current_user.id, admin_only=False)
    rows = (
        db.query(WorkspaceMember, User)
        .join(User, User.id == WorkspaceMember.user_id)
        .filter(WorkspaceMember.workspace_id == workspace_id)
        .all()
    )
    return [
        {
            "user_id": u.id,
            "username": u.username,
            "email": u.email,
            "role": mem.role,
            "acl_groups": json.loads(mem.acl_groups_json or "[]"),
        }
        for mem, u in rows
    ]


@router.post("/{workspace_id}/members")
def add_or_update_member(
    workspace_id: int,
    request: AddMemberRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_member(db, workspace_id, current_user.id, admin_only=True)
    target_user = db.query(User).filter(User.id == request.user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="Target user not found.")

    with acquire_workspace_lock(f"ws_member:{workspace_id}:{request.user_id}"):
        existing = (
            db.query(WorkspaceMember)
            .filter(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == request.user_id,
            )
            .first()
        )
        if existing:
            existing.role = request.role
            existing.acl_groups_json = json.dumps(request.acl_groups)
        else:
            existing = WorkspaceMember(
                workspace_id=workspace_id,
                user_id=request.user_id,
                role=request.role,
                acl_groups_json=json.dumps(request.acl_groups),
            )
            db.add(existing)
        db.commit()

    return {
        "workspace_id": workspace_id,
        "user_id": target_user.id,
        "username": target_user.username,
        "role": request.role,
        "acl_groups": request.acl_groups,
    }


def _load_hf_stream(
    dataset_id: str,
    config_name: Optional[str] = None,
    split: str = "train",
):
    """Stream an HF dataset, falling back to auto-converted Parquet if legacy scripts are blocked."""
    from datasets import load_dataset

    kwargs = {"split": split, "streaming": True}
    try:
        return (
            load_dataset(dataset_id, config_name, **kwargs)
            if config_name
            else load_dataset(dataset_id, **kwargs)
        )
    except Exception as exc:
        if "Dataset scripts" in str(exc) or "trust_remote_code" in str(exc):
            return (
                load_dataset(dataset_id, config_name, revision="refs/convert/parquet", **kwargs)
                if config_name
                else load_dataset(dataset_id, revision="refs/convert/parquet", **kwargs)
            )
        raise


def inspect_hf_dataset_schema(
    dataset_id: str,
    config_name: Optional[str] = None,
    split: str = "train",
) -> dict[str, Any]:
    """Peek at 1-2 rows of a Hugging Face dataset and auto-suggest text/metadata columns."""
    ds = _load_hf_stream(dataset_id, config_name=config_name, split=split)
    sample_row = dict(next(iter(ds)))
    columns = list(sample_row.keys())

    preferred_text = ["text", "content", "summary", "comments", "body", "document", "section_1"]
    suggested_text = next(
        (c for c in preferred_text if c in columns),
        max(columns, key=lambda c: len(str(sample_row.get(c, "")))),
    )
    suggested_meta = [c for c in columns if c != suggested_text][:5]

    return {
        "dataset_id": dataset_id,
        "columns": columns,
        "suggested_text_column": suggested_text,
        "suggested_metadata_columns": suggested_meta,
        "sample_preview": {k: str(v)[:160] for k, v in sample_row.items()},
    }


@router.post("/{workspace_id}/datasets/inspect")
def inspect_dataset_endpoint(
    workspace_id: int,
    request: InspectDatasetRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_member(db, workspace_id, current_user.id, admin_only=True)
    try:
        return inspect_hf_dataset_schema(
            dataset_id=request.dataset_id,
            config_name=request.config_name,
            split=request.split,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not inspect dataset: {exc}") from exc


def _stream_dataset_into_workspace(
    workspace_id: int,
    owner_id: int,
    request_dict: dict[str, Any],
) -> None:
    """Background worker that streams a preset or custom HF dataset into the workspace."""
    db = SessionLocal()
    try:
        preset = request_dict.get("preset") or "custom"
        limit = int(request_dict.get("limit") or 500)
        _set_ingest_progress(
            workspace_id,
            status="running",
            phase="streaming",
            percent=5,
            processed=0,
            total=limit,
            message=f"Streaming up to {limit:,} records from Hugging Face...",
        )
        backend = get_vector_backend()

        chunks_to_index: list[dict[str, Any]] = []
        if preset == "uap_gov":
            from pilotcore.benchmarking.ingest_uap_mystery import iter_reducto_ufocr

            for ch in iter_reducto_ufocr(limit=limit):
                ch["workspace_id"] = str(workspace_id)
                ch["metadata"]["workspace_id"] = str(workspace_id)
                chunks_to_index.append(ch)
        elif preset == "nuforc":
            from pilotcore.benchmarking.ingest_uap_mystery import iter_nuforc_records

            for ch in iter_nuforc_records(limit=limit):
                ch["workspace_id"] = str(workspace_id)
                ch["metadata"]["workspace_id"] = str(workspace_id)
                chunks_to_index.append(ch)
        else:
            from datasets import load_dataset

            ds_id = request_dict.get("dataset_id")
            if preset == "sec_edgar":
                ds_id = ds_id or "eloukas/edgar-corpus"
            elif preset == "wikipedia":
                ds_id = ds_id or "wikimedia/wikipedia"
                request_dict["config_name"] = request_dict.get("config_name") or "20231101.en"

            cfg = request_dict.get("config_name")
            split = request_dict.get("split") or "train"
            text_col = request_dict.get("text_column") or "text"
            meta_cols = request_dict.get("metadata_columns") or []

            ds = _load_hf_stream(ds_id, config_name=cfg, split=split)
            for idx, row in enumerate(ds):
                if idx >= limit:
                    break
                text = str(row.get(text_col) or "").strip()
                if not text:
                    continue
                doc_id = f"hf_{uuid.uuid5(uuid.NAMESPACE_DNS, f'{workspace_id}:{ds_id}:{idx}')}"
                meta = {k: row.get(k) for k in meta_cols if row.get(k) is not None}
                meta["workspace_id"] = str(workspace_id)
                chunks_to_index.append(
                    {
                        "document_id": doc_id,
                        "chunk_id": f"{doc_id}_c0",
                        "text": text[:4000],
                        "source": f"{ds_id}#{idx}",
                        "page": 1,
                        "workspace_id": str(workspace_id),
                        "metadata": meta,
                    }
                )

        if not chunks_to_index:
            _set_ingest_progress(
                workspace_id,
                status="completed",
                phase="done",
                percent=100,
                processed=0,
                total=0,
                message="No non-empty records found in dataset.",
            )
            return

        total_chunks = len(chunks_to_index)
        _set_ingest_progress(
            workspace_id,
            status="running",
            phase="indexing",
            percent=15,
            processed=0,
            total=total_chunks,
            message=f"Embedding & indexing 0 / {total_chunks:,} chunks...",
        )

        # Batch embed & upsert into workspace vector backend
        batch_sz = 128
        for i in range(0, total_chunks, batch_sz):
            batch = chunks_to_index[i : i + batch_sz]
            embs = get_embeddings_batch([c["text"] for c in batch])
            backend.upsert_chunks(
                user_id=None if isinstance(backend, QdrantBackend) else f"ws_{workspace_id}",
                chunks=batch,
                embeddings=embs,
            )
            done = min(i + len(batch), total_chunks)
            pct = min(99, 15 + int(85 * done / total_chunks))
            _set_ingest_progress(
                workspace_id,
                status="running",
                phase="indexing",
                percent=pct,
                processed=done,
                total=total_chunks,
                message=f"Embedding & indexing {done:,} / {total_chunks:,} chunks...",
            )

        # Record summary Document entry in Postgres for UI visibility
        doc_row = Document(
            owner_id=owner_id,
            workspace_id=workspace_id,
            filename=f"Dataset Stream: {request_dict.get('dataset_id') or preset} ({total_chunks} chunks)",
            filepath=f"hf://{request_dict.get('dataset_id') or preset}",
            file_size=sum(len(c["text"]) for c in chunks_to_index),
            chunk_count=total_chunks,
            status="processed",
        )
        db.add(doc_row)
        db.commit()
        _set_ingest_progress(
            workspace_id,
            status="completed",
            phase="done",
            percent=100,
            processed=total_chunks,
            total=total_chunks,
            message=f"Completed! Indexed {total_chunks:,} chunks into workspace.",
        )
    except Exception as exc:
        print(f"[CorpusDatasetIngest] Error in workspace {workspace_id}: {exc}")
        _set_ingest_progress(
            workspace_id,
            status="error",
            phase="error",
            message=f"Ingestion failed: {exc}",
        )
    finally:
        db.close()


@router.get("/{workspace_id}/datasets/status")
def get_dataset_ingest_status(
    workspace_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_member(db, workspace_id, current_user.id, admin_only=False)
    with _PROGRESS_LOCK:
        return dict(
            _INGEST_PROGRESS.get(
                workspace_id,
                {"status": "idle", "phase": "idle", "percent": 0, "processed": 0, "total": 0, "message": ""},
            )
        )


@router.post("/{workspace_id}/datasets/ingest")
def ingest_dataset_endpoint(
    workspace_id: int,
    request: IngestDatasetRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_member(db, workspace_id, current_user.id, admin_only=True)
    if request.preset == "custom" and not request.dataset_id:
        raise HTTPException(status_code=400, detail="dataset_id is required for custom preset.")

    _DATASET_EXECUTOR.submit(
        _stream_dataset_into_workspace,
        workspace_id,
        current_user.id,
        request.model_dump(),
    )
    return {
        "status": "queued",
        "workspace_id": workspace_id,
        "preset": request.preset,
        "dataset_id": request.dataset_id,
        "limit": request.limit,
    }

