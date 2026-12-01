from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from qdrant_client import QdrantClient, models

from app.config import settings

logger = logging.getLogger(__name__)
MODEL_NAME = "BAAI/bge-small-en-v1.5"
CHUNK_CHARS = 2_400
CHUNK_OVERLAP = 300
TOP_K = 8
MAX_SELECTED_FILES = 6
MAX_CONTEXT_CHARS = 40_000
MAX_EDITABLE_FILE_CHARS = 12_000
PATH_TERMS = re.compile(r"[A-Za-z0-9]+")
WORD_BREAK = re.compile(r"([a-z0-9])([A-Z])")
COMMON_PATH_TERMS = {"and", "the", "for", "with", "src", "app", "code", "file"}


def _terms(text: str) -> set[str]:
    words = PATH_TERMS.findall(WORD_BREAK.sub(r"\1 \2", text).lower())
    return {
        word.removesuffix("s") if len(word) > 4 else word
        for word in words
        if len(word) > 2 and word not in COMMON_PATH_TERMS
    }


def chunk_workspace_files(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Split safe text files into overlapping source-aware chunks for vector indexing."""
    chunks: list[dict[str, Any]] = []
    for file in files:
        content = file["content"]
        path = file["path"]
        if not content.strip():
            continue
        start = 0
        while start < len(content):
            end = min(start + CHUNK_CHARS, len(content))
            if end < len(content):
                boundary = content.rfind("\n", start + CHUNK_CHARS // 2, end)
                if boundary > start:
                    end = boundary + 1
            snippet = content[start:end]
            if snippet.strip():
                digest = hashlib.sha256(f"{path}\0{start}\0{snippet}".encode()).hexdigest()
                chunks.append(
                    {
                        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, digest)),
                        "path": path,
                        "start_char": start,
                        "end_char": end,
                        "start_line": content.count("\n", 0, start) + 1,
                        "end_line": content.count("\n", 0, end) + (0 if end == len(content) and content.endswith("\n") else 1),
                        "content_sha256": file.get("sha256") or hashlib.sha256(content.encode("utf-8")).hexdigest(),
                        "text": snippet,
                    }
                )
            if end == len(content):
                break
            start = max(end - CHUNK_OVERLAP, start + 1)
    return chunks


class CodeRetriever:
    """Run-scoped semantic code retrieval using local Qdrant + local FastEmbed."""

    def __init__(
        self,
        *,
        root: str | Path | None = None,
        model_name: str | None = None,
        client_factory: Any = QdrantClient,
        mode: str | None = None,
    ) -> None:
        self.root = Path(root or settings.coding_vector_root).expanduser().resolve()
        self.model_name = model_name or settings.coding_embedding_model or MODEL_NAME
        self.client_factory = client_factory
        self.mode = mode or os.getenv("CODING_RETRIEVAL_MODE", "vector")
        if self.mode not in {"path", "vector"}:
            raise ValueError("CODING_RETRIEVAL_MODE must be 'path' or 'vector'.")

    @staticmethod
    def _query_text(task: dict[str, Any], architecture: dict[str, Any]) -> str:
        acceptance = " ".join(task.get("acceptance_criteria", []))
        decisions = " ".join(
            item.get("title", "") + " " + item.get("rationale", "")
            for item in architecture.get("decisions", [])
        )
        return "\n".join(
            [
                task.get("summary", ""),
                task.get("story_summary", ""),
                task.get("description", ""),
                acceptance,
                decisions,
            ]
        )

    @classmethod
    def rank_inventory(
        cls, inventory: list[dict[str, Any]], task: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Rank path metadata before spending the workspace content budget."""
        query = cls._query_text(task, {})
        query_terms = _terms(query)
        lowered_query = query.lower()

        def key(item: dict[str, Any]) -> tuple[bool, int, int, int, str]:
            path = PurePosixPath(item["path"])
            mentioned = path.as_posix().lower() in lowered_query or path.name.lower() in lowered_query
            return (
                not mentioned,
                -len(query_terms & _terms(path.stem)),
                -len(query_terms & _terms(path.parent.as_posix())),
                item["size"],
                item["path"],
            )

        return sorted(inventory, key=key)

    @staticmethod
    def _pack_context(
        candidates: list[dict[str, Any]], files: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        files_by_path = {file["path"]: file["content"] for file in files}
        selected: list[dict[str, Any]] = []
        selected_paths: set[str] = set()
        remaining = MAX_CONTEXT_CHARS
        for item in candidates:
            path = str(item.get("path", ""))
            if path not in files_by_path or path in selected_paths:
                continue
            snippet = str(item.get("text", ""))
            content = files_by_path[path]
            can_edit = len(content) <= MAX_EDITABLE_FILE_CHARS and len(content) <= remaining
            if not can_edit and len(snippet) > remaining:
                continue
            selected_paths.add(path)
            remaining -= len(content) if can_edit else len(snippet)
            selected.append(
                {
                    "path": path,
                    "score": item["score"],
                    "start_line": int(item.get("start_line", 1)),
                    "end_line": int(item.get("end_line", 1)),
                    "retrieved_snippet": "" if can_edit else snippet,
                    "complete_file_content": content if can_edit else None,
                    "editable": can_edit,
                }
            )
            if len(selected) >= MAX_SELECTED_FILES or remaining <= 0:
                break
        return selected

    @staticmethod
    def _sources(context_files: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {key: item[key] for key in ("path", "score", "start_line", "end_line")}
            for item in context_files
        ]

    def retrieve(
        self,
        *,
        run_id: str,
        task: dict[str, Any],
        architecture: dict[str, Any],
        files: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if self.mode == "path":
            ranked = self.rank_inventory(
                [{**file, "size": len(file["content"].encode("utf-8"))} for file in files], task,
            )
            paths = []
            for file in ranked:
                snippet = file["content"][:CHUNK_CHARS]
                if snippet.strip():
                    paths.append({
                        "path": file["path"],
                        "score": None,
                        "text": snippet,
                        "end_line": snippet.count("\n") + int(not snippet.endswith("\n")),
                    })
            selected = self._pack_context(paths, files)
            return {
                "context_files": selected,
                "sources": self._sources(selected),
                "indexed_chunks": 0,
                "retrieval": "deterministic-path",
            }
        chunks = chunk_workspace_files(files)
        if not chunks:
            return {"context_files": [], "sources": [], "indexed_chunks": 0, "retrieval": "qdrant-fastembed"}

        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        store_path = self.root / run_id
        store_path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(store_path, 0o700)
        collection = "code_chunks"
        client = self.client_factory(path=str(store_path))
        try:
            vector_size = client.get_embedding_size(self.model_name)
            if client.collection_exists(collection):
                client.delete_collection(collection)
            client.create_collection(
                collection_name=collection,
                vectors_config=models.VectorParams(size=vector_size, distance=models.Distance.COSINE),
            )
            points = [
                models.PointStruct(
                    id=chunk["id"],
                    vector=models.Document(text=chunk["text"], model=self.model_name),
                    payload={key: chunk[key] for key in ("path", "start_line", "end_line", "content_sha256", "text")},
                )
                for chunk in chunks
            ]
            client.upload_points(collection_name=collection, points=points, wait=True)
            query = self._query_text(task, architecture)
            result = client.query_points(
                collection_name=collection,
                query=models.Document(text=query, model=self.model_name),
                limit=TOP_K,
                with_payload=True,
            )
            selected = self._pack_context(
                [{**(point.payload or {}), "score": round(float(point.score), 5)} for point in result.points],
                files,
            )
            logger.info(
                "code_rag_retrieval_completed",
                extra={
                    "run_id": run_id,
                    "jira_task_key": task.get("jira_task_key"),
                    "indexed_chunks": len(chunks),
                    "retrieved_sources": len(selected),
                    "embedding_model": self.model_name,
                },
            )
            return {
                "context_files": selected,
                "sources": self._sources(selected),
                "indexed_chunks": len(chunks),
                "retrieval": "qdrant-fastembed",
                "embedding_model": self.model_name,
            }
        except Exception:
            logger.exception(
                "code_rag_retrieval_failed",
                extra={"run_id": run_id, "jira_task_key": task.get("jira_task_key")},
            )
            raise
        finally:
            close = getattr(client, "close", None)
            if close:
                close()

    @staticmethod
    def include_existing_edit_targets(
        *,
        result: dict[str, Any],
        files: list[dict[str, Any]],
        paths: set[str],
    ) -> dict[str, Any]:
        """Add complete existing targets to RAG context before a guarded edit retry."""
        files_by_path = {file["path"]: file for file in files}
        selected = {item["path"]: item for item in result["context_files"]}
        required: set[str] = set()

        for path in sorted(paths):
            file = files_by_path.get(path)
            if file is None:
                raise ValueError(f"Cannot add {path!r} as complete text within the safe coding context budget.")
            existing = selected.get(path)
            if existing is not None and existing.get("editable") and existing.get("complete_file_content") is not None:
                required.add(path)
                continue

            content = file["content"]
            if len(content) > MAX_EDITABLE_FILE_CHARS:
                raise ValueError(f"Existing target {path!r} is too large for a safe in-context edit.")
            selected[path] = {
                "path": path,
                "score": 1.0,
                "start_line": 1,
                "end_line": content.count("\n") + (0 if content.endswith("\n") else 1),
                "retrieved_snippet": "",
                "complete_file_content": content,
                "editable": True,
                "context_reason": "Existing target added after the first response identified it.",
            }
            required.add(path)

        context_files = list(selected.values())

        def context_size(item: dict[str, Any]) -> int:
            complete = item.get("complete_file_content")
            return len(complete if complete is not None else item.get("retrieved_snippet", ""))

        while sum(context_size(item) for item in context_files) > MAX_CONTEXT_CHARS:
            removable = next(
                (index for index in range(len(context_files) - 1, -1, -1) if context_files[index]["path"] not in required),
                None,
            )
            if removable is None:
                raise ValueError("Required existing targets exceed the safe coding context size limit.")
            context_files.pop(removable)

        return {**result, "context_files": context_files, "sources": CodeRetriever._sources(context_files)}

