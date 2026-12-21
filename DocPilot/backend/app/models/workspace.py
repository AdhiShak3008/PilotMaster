from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.sql import func

from DocPilot.backend.app.db.database import Base


class Workspace(Base):
    __tablename__ = "workspaces"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    slug = Column(String, unique=True, index=True, nullable=False)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    mode = Column(String, default="corpus", nullable=False)  # "normal" | "corpus"
    visibility = Column(String, default="private", nullable=False)  # "private" | "public"
    qdrant_collection = Column(String, nullable=True)
    doc_limit = Column(Integer, nullable=True)  # None = unlimited (Corpus Mode)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id", name="uq_workspace_user"),
    )

    id = Column(Integer, primary_key=True, index=True)
    workspace_id = Column(Integer, ForeignKey("workspaces.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    role = Column(String, default="member", nullable=False)  # "admin" | "member"
    acl_groups_json = Column(String, default="[]")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class WorkspaceAccessRequest(Base):
    __tablename__ = "workspace_access_requests"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id", name="uq_workspace_access_req"),
    )

    id = Column(Integer, primary_key=True, index=True)
    workspace_id = Column(Integer, ForeignKey("workspaces.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    requested_role = Column(String, default="member", nullable=False)
    status = Column(String, default="pending", nullable=False)  # "pending" | "approved" | "rejected"
    message = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
