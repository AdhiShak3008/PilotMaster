from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
)

from groq import AuthenticationError

from sqlalchemy.orm import Session

from DocPilot.backend.app.services.rag import (
    ask_question,
)

from DocPilot.backend.app.core.dependencies import (
    get_current_user,
)

from DocPilot.backend.app.db.session import get_db

from DocPilot.backend.app.schemas.chat import ChatRequest

from DocPilot.backend.app.models.chat import (
    ChatSession,
    ChatMessage,
)
from DocPilot.backend.app.models.document import Document

router = APIRouter()


@router.post("/ask")
def ask(
    query: ChatRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):

    session_id = query.session_id

    if not session_id:

        session = ChatSession(
            owner_id=current_user.id,
            title=query.question.strip()[:40],
            mode=query.mode,
        )

        db.add(session)
        db.commit()
        db.refresh(session)

        session_id = session.id

        # Associate documents uploaded during this new conversation staging to the created session
        if query.document_ids:
            db.query(Document).filter(
                Document.id.in_(query.document_ids),
                Document.owner_id == current_user.id,
                Document.session_id.is_(None),
            ).update({"session_id": session_id}, synchronize_session=False)
            db.commit()
        else:
            db.query(Document).filter(
                Document.owner_id == current_user.id,
                Document.session_id.is_(None),
            ).update({"session_id": session_id}, synchronize_session=False)
            db.commit()


    # Fetch recent conversation history for working memory buffer (up to 8 previous turns)
    history_records = (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id)
        .order_by(ChatMessage.created_at.desc())
        .limit(8)
        .all()
    )
    chat_history = [
        {"role": m.role, "content": m.content}
        for m in reversed(history_records)
    ]

    user_message = ChatMessage(
        session_id=session_id,
        role="user",
        content=query.question,
    )

    db.add(user_message)

    db.commit()

    workspace_acl_groups: list[str] | None = None
    if query.workspace_id is not None:
        import json as _json
        from DocPilot.backend.app.models.workspace import WorkspaceMember

        mem = (
            db.query(WorkspaceMember)
            .filter(
                WorkspaceMember.workspace_id == query.workspace_id,
                WorkspaceMember.user_id == current_user.id,
            )
            .first()
        )
        if not mem:
            raise HTTPException(status_code=403, detail="Not a member of this workspace.")
        parsed_acls = _json.loads(mem.acl_groups_json or "[]")
        if parsed_acls and "all" not in parsed_acls:
            workspace_acl_groups = parsed_acls

    effective_document_ids = query.document_ids
    if query.workspace_id is not None and effective_document_ids:
        from DocPilot.backend.app.models.document import Document

        doc_rows = (
            db.query(Document.id, Document.filepath)
            .filter(
                Document.workspace_id == query.workspace_id,
                Document.id.in_(effective_document_ids),
            )
            .all()
        )
        non_stream_ids = [
            row.id for row in doc_rows if not (row.filepath or "").startswith("hf://")
        ]
        # Streamed HF datasets store per-record document_ids in Qdrant rather than the summary Document.id
        effective_document_ids = non_stream_ids if non_stream_ids else None

    try:
        rag_response = ask_question(
            question=query.question,
            user_id=current_user.id,
            source=query.source,
            document_ids=effective_document_ids,
            model_name=query.model_name,
            retrieval_strategy=query.retrieval_strategy,
            reranker=query.reranker,
            enhancements=query.enhancements,
            mode=query.mode,
            chunker=query.chunker,
            embedding_model=query.embedding_model,
            chat_history=chat_history,
            synthesis_mode=query.synthesis_mode,
            archive=query.archive,
            archive_filters=(
                {
                    **(query.archive_filters or {}),
                    "workspace_id": str(query.workspace_id),
                    **({"acl_groups": workspace_acl_groups} if workspace_acl_groups else {}),
                }
                if query.workspace_id is not None
                else query.archive_filters
            ),
        )

    except AuthenticationError as exc:
        raise HTTPException(
            status_code=502,
            detail="Groq authentication failed. Check GROQ_API_KEY in .env and restart the server.",
        ) from exc
    except Exception as exc:
        print(f"[ERROR] Exception in /chat/ask: {exc}")
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=500,
            detail=f"Retrieval engine error: {str(exc)}",
        ) from exc

    assistant_message = ChatMessage(
        session_id=session_id,
        role="assistant",
        content=rag_response["answer"],
    )

    db.add(assistant_message)

    db.commit()

    return {
        "session_id": session_id,
        "answer": rag_response["answer"],
        "sources": rag_response["sources"],
        "trace_id": rag_response.get("trace_id"),
    }
