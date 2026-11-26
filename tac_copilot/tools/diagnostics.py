"""Local tools for the Troubleshooting / Resolution agent (KB front matter acts as the defect DB)."""

from langchain_core.tools import tool

from tac_copilot.config import DATA_DIR
from tac_copilot.kb.ingest import (kb_article, markdown_sections, parse_front_matter, product_versions,
                                   vectorstore)


def _clip(text: str, n: int = 1800) -> str:
    return text if len(text) <= n else text[:n] + " ..."


def _versions_after(product: str, version: str) -> list[str]:
    vs = product_versions().get(product, [])
    return vs[vs.index(version) + 1:] if version in vs else vs


@tool
def check_version_affected(kb_id: str, version: str) -> dict:
    """Check whether a software version is affected by the defect in a KB article, which release fixes it,
    and which newer releases exist for the product."""
    art = kb_article(kb_id)
    if not art:
        return {"error": f"{kb_id} not found"}
    meta, _ = art
    product = meta.get("product", "")
    known = product_versions().get(product, [])
    raw = str(meta.get("affected_versions", ""))
    if "all" in raw.lower():  # e.g. "All versions": every release of the product is affected
        affected = list(known)
    else:
        affected = [v.strip() for v in raw.split(",") if v.strip()]
    fixed_in = str(meta.get("fixed_in", "")).strip()
    if fixed_in.lower() in ("n/a", "none", "-"):
        fixed_in = ""
    return {"kb_id": kb_id, "product": product, "version": version, "affected": version in affected,
            "affected_versions": affected, "fixed_in": fixed_in or None,
            "fix_available": bool(fixed_in) and fixed_in in known,
            "latest_release": known[-1] if known else None,
            "newer_releases": _versions_after(product, version)}


@tool
def diagnostic_checklist(kb_id: str) -> dict:
    """Return the Diagnosis, Root cause, Workaround and Resolution sections of a KB article."""
    art = kb_article(kb_id)
    if not art:
        return {"error": f"{kb_id} not found"}
    meta, body = art
    sec = markdown_sections(body)
    return {"kb_id": kb_id, "title": body.splitlines()[0].lstrip("# ").strip(), "error_code": meta.get("error_code"),
            **{k.lower().replace(" ", "_"): _clip(sec.get(k, ""), 1500)
               for k in ("Diagnosis", "Root cause", "Workaround", "Resolution")}}


@tool
def release_notes_lookup(product: str, version: str) -> dict:
    """Return resolved issues, known issues and upgrade notes from a product release note."""
    for path in sorted((DATA_DIR / "release_notes").glob("*.md")):
        meta, body = parse_front_matter(path.read_text(encoding="utf-8"))
        if meta.get("product") == product and meta.get("version") == version:
            sec = markdown_sections(body)
            return {"doc_id": meta["doc_id"], **{k.lower().replace(" ", "_"): _clip(sec.get(k, ""), 1200)
                                                 for k in ("Resolved issues", "Known issues", "Upgrade notes")}}
    return {"error": f"No release note for {product} {version}",
            "available": product_versions().get(product, [])}


@tool
def similar_cases(query: str, product: str | None = None) -> list[dict]:
    """Search previously resolved TAC tickets for how similar cases were fixed."""
    flt = {"$and": [{"doc_type": "ticket"}, {"product": product}]} if product else {"doc_type": "ticket"}
    docs = vectorstore().similarity_search(query, k=4, filter=flt)
    return [{"ticket_id": d.metadata["doc_id"], "version": d.metadata.get("version"),
             "kb_refs": d.metadata.get("kb_refs"), "text": _clip(d.page_content, 700)} for d in docs]


DIAGNOSTIC_TOOLS = [check_version_affected, diagnostic_checklist, release_notes_lookup, similar_cases]
