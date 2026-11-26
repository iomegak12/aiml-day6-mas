"""KB corpus loading, chunking and the Chroma vector store.

Adapted from rag-practices/notebooks/rag_common.py (same chunking and metadata so
results are comparable with the RAG notebooks).
"""

import json
import re
import threading
from functools import lru_cache

from langchain_core.documents import Document

from tac_copilot.config import CHROMA_DIR, COLLECTION, DATA_DIR
from tac_copilot.llm import embeddings


def family(version: str | None) -> str | None:
    return ".".join(version.split(".")[:2]) if version else None


def parse_front_matter(text: str) -> tuple[dict, str]:
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        k, v = line.split(":", 1)
        v = v.strip()
        meta[k.strip()] = json.loads(v) if v.startswith('"') else v
    return meta, text[m.end():]


@lru_cache
def facts() -> dict:
    return json.loads((DATA_DIR / "facts.json").read_text(encoding="utf-8"))


@lru_cache
def product_names() -> dict[str, str]:
    """Product code -> display name, e.g. 'AR' -> 'Aurora AR-900'."""
    return {code: p["name"] for code, p in facts()["products"].items()}


@lru_cache
def product_versions() -> dict[str, list[str]]:
    return {p["name"]: p["versions"] for p in facts()["products"].values()}


def load_markdown_dir(subdir: str) -> list[Document]:
    docs = []
    for path in sorted((DATA_DIR / subdir).glob("*.md")):
        meta, body = parse_front_matter(path.read_text(encoding="utf-8"))
        docs.append(Document(page_content=body.strip(), metadata={**meta, "source": f"{subdir}/{path.name}"}))
    return docs


@lru_cache
def resolved_tickets() -> list[dict]:
    return json.loads((DATA_DIR / "tickets" / "resolved_tickets.json").read_text(encoding="utf-8"))


def load_tickets() -> list[Document]:
    return [Document(
        page_content=f"{t['subject']}\n{t['description']}\nResolution: {t['resolution']}",
        metadata={"doc_id": t["ticket_id"], "doc_type": "ticket", "product": t["product"], "version": t["version"],
                  "version_family": family(t["version"]), "kb_refs": ",".join(t["kb_refs"]),
                  "error_code": t["error_code"] or "none", "customer": t["customer"], "severity": t["severity"],
                  "source": "tickets/resolved_tickets.json"},
    ) for t in resolved_tickets()]


def load_guides() -> list[Document]:
    from langchain_community.document_loaders import PyPDFLoader
    names = product_names()
    docs = []
    for path in sorted((DATA_DIR / "guides").glob("*.pdf")):
        for page in PyPDFLoader(str(path)).load():
            page.metadata = {"doc_id": path.stem, "doc_type": "guide", "product": names[path.stem.split("-")[1]],
                             "version_family": "all", "page": page.metadata.get("page", 0) + 1,
                             "source": f"guides/{path.name}"}
            docs.append(page)
    return docs


def load_all_documents() -> list[Document]:
    if not (DATA_DIR / "manifest.json").exists():
        raise FileNotFoundError(f"Corpus not found under {DATA_DIR}")
    return load_markdown_dir("kb") + load_markdown_dir("release_notes") + load_tickets() + load_guides()


def split_documents(docs, chunk_size: int = 800, chunk_overlap: int = 100) -> list[Document]:
    from langchain_text_splitters import RecursiveCharacterTextSplitter
    chunks = RecursiveCharacterTextSplitter(chunk_size=chunk_size, chunk_overlap=chunk_overlap).split_documents(docs)
    for i, c in enumerate(chunks):
        c.metadata["chunk_id"] = f"{c.metadata['doc_id']}#{i}"
    return chunks


def build_vectorstore(rebuild: bool = False):
    """Open the persisted Chroma collection, (re)building it when empty or when asked."""
    from langchain_chroma import Chroma

    def _open():
        return Chroma(collection_name=COLLECTION, embedding_function=embeddings(), persist_directory=str(CHROMA_DIR))

    vs = _open()
    if rebuild:
        vs.delete_collection()
        vs = _open()
    if vs._collection.count() == 0:
        chunks = split_documents(load_all_documents())
        for i in range(0, len(chunks), 256):  # stay well below the embeddings request limit
            batch = chunks[i:i + 256]
            vs.add_documents(batch, ids=[c.metadata["chunk_id"] for c in batch])
    return vs


_VS_LOCK = threading.Lock()
_VS = None


def vectorstore():
    """Process-wide Chroma handle. Locked: sync graph nodes run in worker threads and Chroma's client
    initialisation is not safe to race."""
    global _VS
    if _VS is None:
        with _VS_LOCK:
            if _VS is None:
                _VS = build_vectorstore(rebuild=False)
    return _VS


def chroma_filter(product: str | None = None, version: str | None = None,
                  doc_types: list[str] | None = None) -> dict | None:
    """Chroma metadata filter. A version matches its family or 'all' (guides)."""
    conds = []
    if product:
        conds.append({"product": product})
    if version:
        conds.append({"version_family": {"$in": [family(version), "all"]}})
    if doc_types:
        conds.append({"doc_type": doc_types[0]} if len(doc_types) == 1 else {"doc_type": {"$in": doc_types}})
    if not conds:
        return None
    return conds[0] if len(conds) == 1 else {"$and": conds}


def format_docs(docs) -> str:
    return "\n\n".join(f"[{d.metadata['doc_id']}] {d.page_content}" for d in docs)


def doc_ids(docs) -> list[str]:
    return list(dict.fromkeys(d.metadata["doc_id"] for d in docs))


def doc_brief(d: Document, width: int = 220) -> dict:
    return {"doc_id": d.metadata["doc_id"], "doc_type": d.metadata.get("doc_type"),
            "product": d.metadata.get("product"), "snippet": " ".join(d.page_content.split())[:width]}


@lru_cache
def kb_article(kb_id: str) -> tuple[dict, str] | None:
    path = DATA_DIR / "kb" / f"{kb_id}.md"
    if not path.exists():
        return None
    return parse_front_matter(path.read_text(encoding="utf-8"))


def markdown_sections(body: str) -> dict[str, str]:
    """'## Heading' -> section text."""
    parts = re.split(r"^## +(.+)$", body, flags=re.M)
    return {parts[i].strip(): parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}
