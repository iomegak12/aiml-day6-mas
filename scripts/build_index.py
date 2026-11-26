"""Build (or rebuild) the local Chroma index over data/.

    uv run python scripts/build_index.py            # build if empty
    uv run python scripts/build_index.py --rebuild  # drop and re-embed
"""

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tac_copilot.config import CHROMA_DIR, COLLECTION, settings  # noqa: E402
from tac_copilot.kb.ingest import build_vectorstore  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true")
    args = ap.parse_args()
    vs = build_vectorstore(rebuild=args.rebuild)
    metas = vs._collection.get(include=["metadatas"])["metadatas"]
    print(f"collection={COLLECTION} dir={CHROMA_DIR} embeddings={settings.embedding_model}")
    print(f"chunks={len(metas)} by doc_type={dict(Counter(m['doc_type'] for m in metas))}")


if __name__ == "__main__":
    main()
