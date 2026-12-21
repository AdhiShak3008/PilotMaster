from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime, ForeignKey

from sqlalchemy.sql import func

from DocPilot.backend.app.db.database import Base


class Document(Base):
    __tablename__ = "documents"

    id = Column(Integer, primary_key=True, index=True)

    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    workspace_id = Column(Integer, ForeignKey("workspaces.id"), nullable=True, index=True)

    session_id = Column(Integer, ForeignKey("chat_sessions.id"), nullable=True, index=True)

    filename = Column(String, nullable=False)

    filepath = Column(String, nullable=False)

    content_hash = Column(String, nullable=True, index=True)

    file_size = Column(Integer)

    page_count = Column(Integer)

    chunk_count = Column(Integer)

    chunks_json = Column(Text, nullable=True)

    ocr_used = Column(Boolean, default=False)

    status = Column(String, default="processed")

    created_at = Column(DateTime(timezone=True), server_default=func.now())
