from pilotcore.chunking.registry import get_chunker


class ChunkingRuntime:
    """
    Entry point for all chunking operations.

    The runtime selects the configured chunking strategy
    and delegates chunk generation to the corresponding
    chunker implementation.
    """

    @staticmethod
    def chunk(
        text: str,
        strategy: str = "fixed",
        **kwargs,
    ) -> list[dict]:
        """
        Generate chunks using the requested strategy.

        Args:
            text: Text to split.
            strategy: Chunking strategy name.
            **kwargs: Strategy-specific arguments.

        Returns:
            List of chunk dictionaries containing text and metadata.
        """

        document_id = kwargs.pop("document_id", None)

        chunker_class = get_chunker(strategy)

        chunker = chunker_class()

        chunks = chunker.chunk(
            text=text,
            **kwargs,
        )

        for idx, ch in enumerate(chunks):
            if isinstance(ch, dict) and not ch.get("chunk_id"):
                prefix = f"{document_id}_" if document_id is not None else ""
                ch["chunk_id"] = f"{prefix}c{idx}"

        return chunks
