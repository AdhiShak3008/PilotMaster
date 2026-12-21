import unittest
from unittest.mock import patch

from qdrant_client import QdrantClient

from DocPilot.backend.app.api.investigative import (
    InvestigativeQueryRequest,
    run_investigative_query,
)
from pilotcore.benchmarking.ingest_uap_mystery import (
    ingest_uap_archive,
    normalize_nuforc_record,
    parse_reducto_json,
)
from pilotcore.generation.prompt_builder import (
    DETECTIVE_SYSTEM_INSTRUCTION,
    build_prompt,
    get_system_instruction,
)
from pilotcore.retrieval.backends.qdrant_backend import (
    QdrantBackend,
    UAP_ARCHIVE_COLLECTION,
    UAP_ARCHIVE_INDEX_CONFIG,
)
from pilotcore.tracing.trace_manager import create_trace


class TestUAPArchive(unittest.TestCase):
    def test_parse_reducto_json_nested_and_deterministic(self):
        sample = {
            "status": "Completed",
            "result": {
                "result": {
                    "chunks": [
                        {
                            "content": "CONFIDENTIAL: Unidentified aerial object over Roswell.",
                            "embed": "CONFIDENTIAL: Unidentified aerial object over Roswell.",
                            "blocks": [{"bbox": {"page": 3}}],
                        }
                    ]
                }
            },
        }
        c1 = parse_reducto_json(sample, agency="dept_of_war", filename="059uap00011.json")
        c2 = parse_reducto_json(sample, agency="dept_of_war", filename="059uap00011.json")
        self.assertEqual(len(c1), 1)
        self.assertEqual(c1[0]["chunk_id"], c2[0]["chunk_id"])
        self.assertEqual(c1[0]["page"], 3)
        self.assertEqual(c1[0]["source_corpus"], "declassified_gov")
        self.assertEqual(c1[0]["agency"], "dept_of_war")

    def test_normalize_nuforc_record(self):
        row = {
            "id": "8812",
            "city": "Phoenix",
            "state": "az",
            "country": "us",
            "datetime": "03/13/1997 20:15",
            "shape": "Triangle",
            "comments": "Massive silent V-shaped craft with five amber lights.",
        }
        ch = normalize_nuforc_record(row, idx=0)
        self.assertIsNotNone(ch)
        self.assertEqual(ch["source_corpus"], "nuforc_mufon")
        self.assertEqual(ch["state"], "AZ")
        self.assertEqual(ch["year"], 1997)
        self.assertIn("Phoenix", ch["text"])

    def test_ingest_idempotency_and_prefiltered_detective_qna(self):
        client = QdrantClient(":memory:")

        gov_chunks = parse_reducto_json(
            {
                "result": {
                    "result": {
                        "chunks": [
                            {
                                "content": "1947 Department of War memo regarding metallic disc debris.",
                                "blocks": [{"bbox": {"page": 2}}],
                            }
                        ]
                    }
                }
            },
            agency="dept_of_war",
            filename="war_1947.json",
        )
        nuforc_chunks = [
            normalize_nuforc_record(
                {
                    "id": "phx_1997",
                    "city": "Phoenix",
                    "state": "AZ",
                    "country": "us",
                    "datetime": "1997-03-13",
                    "shape": "Triangle",
                    "comments": "Large triangular craft observed by multiple witnesses.",
                },
                idx=0,
            )
        ]

        def fake_embed(texts, _model=None):
            out = []
            for t in texts:
                vec = [0.0] * UAP_ARCHIVE_INDEX_CONFIG.dimension
                if "Department of War" in t or "disc" in t:
                    vec[0] = 1.0
                else:
                    vec[1] = 1.0
                out.append(vec)
            return out

        with (
            patch(
                "pilotcore.benchmarking.ingest_uap_mystery.iter_reducto_ufocr",
                side_effect=lambda limit=None: iter(gov_chunks),
            ),
            patch(
                "pilotcore.benchmarking.ingest_uap_mystery.iter_nuforc_records",
                side_effect=lambda dataset_name=None, limit=None: iter(nuforc_chunks),
            ),
        ):
            s1 = ingest_uap_archive(source="all", client=client, embed_fn=fake_embed)
            # Re-run to verify 100% idempotency
            s2 = ingest_uap_archive(source="all", client=client, embed_fn=fake_embed)

        self.assertEqual(s1["total_chunks"], 2)
        self.assertEqual(s2["total_chunks"], 2)
        info = client.get_collection(UAP_ARCHIVE_COLLECTION)
        self.assertEqual(info.points_count, 2)
        self.assertFalse(client.collection_exists("pilotmaster_default"))

        # Test pre-filtered detective QnA: agency="dept_of_war"
        backend = QdrantBackend(index_config=UAP_ARCHIVE_INDEX_CONFIG, client=client)
        req_gov = InvestigativeQueryRequest(
            question="metallic disc debris",
            source_corpus="declassified_gov",
            agency="dept_of_war",
            reranker="none",
        )
        with (
            patch("pilotcore.retrieval.embeddings.get_embedding", return_value=[1.0] + [0.0] * 767),
            patch("pilotcore.runtime.pipeline.generate_response", return_value="Found memo [dept_of_war | war_1947.json | 2]."),
            patch("pilotcore.runtime.pipeline.run_evaluation", return_value={"grounded": True}),
            patch("pilotcore.runtime.pipeline._emit_trace", lambda **_: None),
        ):
            res_gov = run_investigative_query(req_gov, user_id=1, backend=backend)

        self.assertEqual(len(res_gov["citations"]), 1)
        self.assertEqual(res_gov["citations"][0]["agency"], "dept_of_war")
        self.assertEqual(res_gov["citations"][0]["page"], 2)

        # Test pre-filtered detective QnA: source_corpus="nuforc_mufon" + year range
        req_nuforc = InvestigativeQueryRequest(
            question="triangular craft Arizona",
            source_corpus="nuforc_mufon",
            state="az",
            year_min=1995,
            year_max=2000,
            reranker="none",
        )
        with (
            patch("pilotcore.retrieval.embeddings.get_embedding", return_value=[0.0, 1.0] + [0.0] * 766),
            patch("pilotcore.runtime.pipeline.generate_response", return_value="Triangular craft [nuforc_mufon | nuforc_phx_1997 | AZ/1997]."),
            patch("pilotcore.runtime.pipeline.run_evaluation", return_value={"grounded": True}),
            patch("pilotcore.runtime.pipeline._emit_trace", lambda **_: None),
        ):
            res_nuforc = run_investigative_query(req_nuforc, user_id=1, backend=backend)

        self.assertEqual(len(res_nuforc["citations"]), 1)
        self.assertEqual(res_nuforc["citations"][0]["state"], "AZ")
        self.assertEqual(res_nuforc["citations"][0]["year"], 1997)

    def test_detective_prompt_citation_tags(self):
        self.assertEqual(get_system_instruction("uap"), DETECTIVE_SYSTEM_INSTRUCTION)
        backend = QdrantBackend(index_config=UAP_ARCHIVE_INDEX_CONFIG, client=QdrantClient(":memory:"))
        backend.upsert_chunks(
            user_id=None,
            collection_name=UAP_ARCHIVE_COLLECTION,
            chunks=[
                {
                    "document_id": "fbi:fbi_doc.json",
                    "chunk_id": "c1",
                    "text": "FBI teletype regarding flying discs.",
                    "source": "fbi_doc.json",
                    "page": 4,
                    "source_corpus": "declassified_gov",
                    "agency": "fbi",
                    "filename": "fbi_doc.json",
                }
            ],
            embeddings=[[1.0] + [0.0] * 767],
        )
        ret = backend.search(
            user_id=None,
            query_embedding=[1.0] + [0.0] * 767,
            collection_name=UAP_ARCHIVE_COLLECTION,
        )
        trace = create_trace("t_uap", "What did FBI report?")
        trace.archive = "uap"
        trace.retrieval_result = ret
        prompt = build_prompt(trace)
        self.assertIn("[fbi | fbi_doc.json | 4]", prompt)


if __name__ == "__main__":
    unittest.main()
