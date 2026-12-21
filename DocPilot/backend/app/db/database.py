from sqlalchemy import create_engine, text
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import QueuePool

from pilotcore.config import DATABASE_URL

_is_sqlite = bool(DATABASE_URL and DATABASE_URL.startswith("sqlite"))
engine = (
    create_engine(DATABASE_URL, pool_pre_ping=True)
    if _is_sqlite
    else create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        poolclass=QueuePool,
        pool_size=20,
        max_overflow=20,
        pool_recycle=1800,
    )
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

from DocPilot.backend.app.models import *

Base.metadata.create_all(bind=engine)

try:
    with engine.connect() as conn:
        conn.execute(text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS chunks_json TEXT;"))
        conn.execute(text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS workspace_id INTEGER;"))
        conn.execute(text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS content_hash TEXT;"))
        conn.execute(text("ALTER TABLE workspaces ADD COLUMN IF NOT EXISTS visibility TEXT DEFAULT 'private';"))
        conn.commit()
except Exception as e:
    print(f"Migration note: {e}")

print(Base.metadata.tables.keys())
