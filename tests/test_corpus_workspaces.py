import unittest
from unittest.mock import patch

from fastapi import HTTPException
from qdrant_client import QdrantClient

from DocPilot.backend.app.api.workspaces import (
    acquire_workspace_lock,
    compute_content_hash,
    inspect_hf_dataset_schema,
)
from pilotcore.retrieval.backends.base import IndexConfig
from pilotcore.retrieval.backends.qdrant_backend import QdrantBackend


class TestCorpusWorkspaces(unittest.TestCase):
    def test_acquire_workspace_lock_mutex_prevents_race(self):
        with acquire_workspace_lock("ws_test_lock"):
            with self.assertRaises(HTTPException) as ctx:
                with acquire_workspace_lock("ws_test_lock"):
                    pass
            self.assertEqual(ctx.exception.status_code, 409)

        # Released cleanly after exit
        with acquire_workspace_lock("ws_test_lock"):
            pass

    def test_compute_content_hash_deterministic(self):
        h1 = compute_content_hash(b"fiscal year 2026 report")
        h2 = compute_content_hash(b"fiscal year 2026 report")
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 64)

    def test_inspect_hf_dataset_schema_auto_suggests_columns(self):
        fake_rows = iter(
            [
                {
                    "cik": "0000320193",
                    "year": 2024,
                    "section_1": "Apple Inc. designs, manufactures, and markets smartphones...",
                }
            ]
        )
        with patch("datasets.load_dataset", return_value=fake_rows):
            res = inspect_hf_dataset_schema("eloukas/edgar-corpus")
        self.assertEqual(res["suggested_text_column"], "section_1")
        self.assertIn("year", res["suggested_metadata_columns"])
        self.assertIn("cik", res["suggested_metadata_columns"])

    def test_shared_workspace_qdrant_retrieval_across_users(self):
        client = QdrantClient(":memory:")
        backend = QdrantBackend(
            client=client,
            index_config=IndexConfig(dimension=4, shard_number=4, quantization="bq"),
        )
        # Admin uploads a doc into workspace 42
        backend.upsert_chunks(
            user_id=None,
            chunks=[
                {
                    "document_id": "doc_org_1",
                    "chunk_id": "c1",
                    "text": "FY2026 consolidated revenue grew 18% YoY.",
                    "source": "fy26.pdf",
                    "workspace_id": "42",
                },
                {
                    "document_id": "doc_other_ws",
                    "chunk_id": "c2",
                    "text": "Other workspace confidential memo.",
                    "source": "other.pdf",
                    "workspace_id": "99",
                },
            ],
            embeddings=[[1.0, 0.0, 0.0, 0.0], [0.95, 0.05, 0.0, 0.0]],
        )

        # Member queries workspace 42 via extra_filters
        res = backend.search_hybrid(
            user_id=None,
            query_text="FY2026 revenue growth",
            query_embedding=[1.0, 0.0, 0.0, 0.0],
            extra_filters={"workspace_id": "42"},
            top_k=5,
        )
        self.assertEqual(len(res.retrieved_chunks), 1)
        self.assertEqual(res.retrieved_chunks[0].chunk.document_id, "doc_org_1")

    def test_public_follow_and_private_request_access_lifecycle(self):
        from types import SimpleNamespace
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from DocPilot.backend.app.db.database import Base
        from DocPilot.backend.app.models.user import User
        from DocPilot.backend.app.api.workspaces import (
            CreateWorkspaceRequest,
            DecideRequestPayload,
            RequestAccessPayload,
            create_workspace,
            decide_access_request,
            discover_workspaces,
            follow_public_workspace,
            list_access_requests,
            request_workspace_access,
        )

        eng = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=eng)
        Session = sessionmaker(bind=eng)
        db = Session()

        admin = User(username="admin1", email="admin1@test.com", hashed_password="x", plan="pro")
        alice = User(username="alice", email="alice@test.com", hashed_password="x", plan="free")
        db.add_all([admin, alice])
        db.commit()
        db.refresh(admin)
        db.refresh(alice)

        # Alice (free plan) cannot create a Corpus Workspace
        with self.assertRaises(HTTPException) as free_ctx:
            create_workspace(
                CreateWorkspaceRequest(name="Unauthorized Org", mode="corpus", visibility="public"),
                current_user=SimpleNamespace(id=alice.id, plan="free", email="alice@test.com"),
                db=db,
            )
        self.assertEqual(free_ctx.exception.status_code, 403)

        ws_pub = create_workspace(
            CreateWorkspaceRequest(name="Public Research", mode="corpus", visibility="public"),
            current_user=SimpleNamespace(id=admin.id, plan="pro", email="admin1@test.com"),
            db=db,
        )
        ws_priv = create_workspace(
            CreateWorkspaceRequest(name="Private Finance", mode="corpus", visibility="private"),
            current_user=SimpleNamespace(id=admin.id, plan="pro", email="admin1@test.com"),
            db=db,
        )

        # Alice can follow public workspace immediately
        follow_res = follow_public_workspace(
            ws_pub["id"], current_user=SimpleNamespace(id=alice.id), db=db
        )
        self.assertEqual(follow_res["status"], "joined")

        # Alice cannot directly follow private workspace
        with self.assertRaises(HTTPException) as ctx:
            follow_public_workspace(
                ws_priv["id"], current_user=SimpleNamespace(id=alice.id), db=db
            )
        self.assertEqual(ctx.exception.status_code, 403)

        # Alice requests access to private workspace -> admin approves
        req_res = request_workspace_access(
            ws_priv["id"],
            RequestAccessPayload(message="Need FY26 access", requested_role="member"),
            current_user=SimpleNamespace(id=alice.id),
            db=db,
        )
        self.assertEqual(req_res["status"], "pending")

        pending = list_access_requests(
            ws_priv["id"], current_user=SimpleNamespace(id=admin.id), db=db
        )
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["username"], "alice")

        dec = decide_access_request(
            ws_priv["id"],
            pending[0]["request_id"],
            DecideRequestPayload(decision="approved", acl_groups=["finance"]),
            current_user=SimpleNamespace(id=admin.id),
            db=db,
        )
        self.assertEqual(dec["status"], "approved")

        disc = discover_workspaces(current_user=SimpleNamespace(id=alice.id), db=db)
        statuses = {d["id"]: d["membership_status"] for d in disc}
        self.assertEqual(statuses[ws_pub["id"]], "member")
        self.assertEqual(statuses[ws_priv["id"]], "member")
        db.close()


if __name__ == "__main__":
    unittest.main()

