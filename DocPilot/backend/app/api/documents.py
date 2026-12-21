from fastapi import (
    APIRouter,
    BackgroundTasks,
    UploadFile,
    File,
    Depends,
    HTTPException,
)

from sqlalchemy.orm import Session

import hashlib
import shutil
import os
import uuid
import json

from DocPilot.backend.app.services.ingest_queue import enqueue_ingest_job
from DocPilot.backend.app.services.ingestion import (
    process_document,
    TextExtractionError,
)

from pilotcore.retrieval.vector_store import (
    reset_vector_store,
    rebuild_index_without_document,
)

from DocPilot.backend.app.core.dependencies import (
    get_current_user,
)

from DocPilot.backend.app.db.database import SessionLocal
from DocPilot.backend.app.db.session import get_db

from DocPilot.backend.app.models.document import Document

from DocPilot.backend.app.schemas.document import (
    DocumentResponse,
)

router = APIRouter()


def _apply_chunk_metadata(doc: Document, chunks: list, vector_backend: str | None = None) -> None:
    """Persist chunk_count; store chunks_json in Postgres only when VECTOR_BACKEND == 'faiss'."""
    from pilotcore.config import VECTOR_BACKEND

    active = (vector_backend or VECTOR_BACKEND or "faiss").strip().lower()
    if active != "qdrant":
        doc.chunks_json = json.dumps(chunks)
    else:
        doc.chunks_json = None
    doc.chunk_count = len(chunks)
    doc.status = "processed"


@router.post("/upload")
async def upload_document(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
    session_id: int | None = None,
    workspace_id: int | None = None,
    chunker: str | None = None,
    embedding_model: str | None = None,
    async_ingest: bool = False,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if workspace_id is not None:
        from DocPilot.backend.app.models.workspace import WorkspaceMember

        member = (
            db.query(WorkspaceMember)
            .filter(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == current_user.id,
            )
            .first()
        )
        if not member:
            raise HTTPException(status_code=403, detail="Not a member of this corpus workspace.")
    else:
        document_count = (
            db.query(Document)
            .filter(Document.owner_id == current_user.id, Document.workspace_id.is_(None))
            .count()
        )

        if (
            current_user.plan == "free"
            and document_count + len(files) > 3
        ):
            raise HTTPException(
                status_code=403,
                detail="Free plan upload limit reached. Switch to a Corpus Workspace for unlimited uploads.",
            )

    allowed_extensions = [
        ".pdf",
        ".docx",
        ".pptx",
        ".txt",
        ".md",
        ".csv",
        ".xlsx",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".py",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".java",
        ".cpp",
        ".c",
        ".h",
        ".go",
        ".rs",
        ".json",
        ".yaml",
        ".yml",
        ".sql",
        ".css",
        ".html",
    ]

    upload_dir = os.path.join(
        "storage",
        f"user_{current_user.id}",
    )

    os.makedirs(
        upload_dir,
        exist_ok=True,
    )

    uploaded_documents = []
    failed_documents = []

    if async_ingest:
        pending_items = []
        for file in files:
            file_ext = os.path.splitext(file.filename)[1].lower()
            if file_ext not in allowed_extensions:
                failed_documents.append(
                    {"filename": file.filename, "detail": "Unsupported file type."}
                )
                continue

            unique_filename = f"{uuid.uuid4()}_{file.filename}"
            file_path = os.path.join(upload_dir, unique_filename)
            with open(file_path, "wb") as buffer:
                shutil.copyfileobj(file.file, buffer)

            with open(file_path, "rb") as hf:
                content_hash = hashlib.sha256(hf.read()).hexdigest()

            if workspace_id is not None:
                dup = (
                    db.query(Document)
                    .filter(
                        Document.workspace_id == workspace_id,
                        Document.content_hash == content_hash,
                    )
                    .first()
                )
                if dup:
                    if os.path.exists(file_path):
                        os.remove(file_path)
                    uploaded_documents.append(
                        {
                            "document_id": dup.id,
                            "filename": dup.filename,
                            "status": "deduplicated",
                        }
                    )
                    continue

            doc = Document(
                owner_id=current_user.id,
                workspace_id=workspace_id,
                session_id=session_id,
                filename=file.filename,
                filepath=file_path,
                content_hash=content_hash,
                file_size=os.path.getsize(file_path),
            )
            pending_items.append((doc, file_path, file.content_type))

        if pending_items:
            db.add_all([item[0] for item in pending_items])
            db.flush()
            db.commit()

            for doc, file_path, content_type in pending_items:
                queue_mode = enqueue_ingest_job(
                    file_path=file_path,
                    user_id=current_user.id,
                    document_id=doc.id,
                    mime_type=content_type,
                    chunker=chunker,
                    embedding_model=embedding_model,
                )
                uploaded_documents.append(
                    {
                        "document_id": doc.id,
                        "filename": doc.filename,
                        "status": "processing",
                        "queue": queue_mode,
                    }
                )

        return {
            "message": (
                f"{len(uploaded_documents)} document(s) queued, "
                f"{len(failed_documents)} failed."
            ),
            "uploaded": uploaded_documents,
            "failed": failed_documents,
        }

    for file in files:

        file_ext = os.path.splitext(file.filename)[1].lower()

        if file_ext not in allowed_extensions:

            failed_documents.append(
                {
                    "filename": file.filename,
                    "detail": "Unsupported file type.",
                }
            )

            continue

        unique_filename = (
            f"{uuid.uuid4()}_{file.filename}"
        )

        file_path = os.path.join(
            upload_dir,
            unique_filename,
        )

        with open(file_path, "wb") as buffer:

            shutil.copyfileobj(
                file.file,
                buffer,
            )

        document = Document(
            owner_id=current_user.id,
            workspace_id=workspace_id,
            session_id=session_id,
            filename=file.filename,
            filepath=file_path,
            file_size=os.path.getsize(file_path),
        )

        db.add(document)
        db.commit()
        db.refresh(document)

        if async_ingest:
            background_tasks.add_task(
                _ingest_document_background,
                file_path,
                current_user.id,
                document.id,
                file.content_type,
                chunker,
                embedding_model,
            )
            uploaded_documents.append(
                {
                    "document_id": document.id,
                    "filename": document.filename,
                    "status": "processing",
                }
            )
            continue

        try:
            chunks = process_document(
                file_path,
                current_user.id,
                document.id,
                mime_type=file.content_type,
                chunking_strategy=chunker,
                embedding_model=embedding_model,
            )
            if chunks:
                _apply_chunk_metadata(document, chunks)
                db.commit()

        except TextExtractionError as exc:

            db.delete(document)
            db.commit()

            if os.path.exists(file_path):
                os.remove(file_path)

            failed_documents.append(
                {
                    "filename": file.filename,
                    "detail": str(exc),
                }
            )

            continue

        uploaded_documents.append(
            {
                "document_id": document.id,
                "filename": document.filename,
            }
        )

    return {
        "message": (
            f"{len(uploaded_documents)} document(s) uploaded, "
            f"{len(failed_documents)} failed."
        ),
        "uploaded": uploaded_documents,
        "failed": failed_documents,
    }


@router.get(
    "/",
    response_model=list[DocumentResponse],
)
def get_documents(
    session_id: int | None = None,
    workspace_id: int | None = None,
    all_docs: bool = False,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    if workspace_id is not None:
        from DocPilot.backend.app.models.workspace import WorkspaceMember

        member = (
            db.query(WorkspaceMember)
            .filter(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == current_user.id,
            )
            .first()
        )
        if not member:
            raise HTTPException(status_code=403, detail="Not a member of this workspace.")
        return (
            db.query(Document)
            .filter(Document.workspace_id == workspace_id)
            .order_by(Document.id.desc())
            .all()
        )

    query = db.query(Document).filter(
        Document.owner_id == current_user.id,
        Document.workspace_id.is_(None),
    )

    if not all_docs:
        if session_id is not None:
            query = query.filter(Document.session_id == session_id)
        else:
            query = query.filter(Document.session_id.is_(None))

    documents = query.order_by(Document.id.desc()).all()

    return documents



@router.delete("/reset")
def reset_documents(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):

    reset_vector_store(current_user.id)

    documents = (
        db.query(Document)
        .filter(Document.owner_id == current_user.id)
        .all()
    )

    for document in documents:

        if os.path.exists(document.filepath):
            os.remove(document.filepath)

    db.query(Document).filter(
        Document.owner_id == current_user.id
    ).delete()

    db.commit()

    return {
        "message": "Vector store and documents cleared.",
    }


@router.delete("/{document_id}")
def delete_document(
    document_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):

    document = (
        db.query(Document)
        .filter(
            Document.id == document_id,
            Document.owner_id == current_user.id,
        )
        .first()
    )

    if not document:

        raise HTTPException(
            status_code=404,
            detail="Document not found",
        )

    if os.path.exists(document.filepath):
        os.remove(document.filepath)

    rebuild_index_without_document(
        current_user.id,
        document.id,
    )

    db.delete(document)

    db.commit()

    return {
        "message": "Document deleted",
    }