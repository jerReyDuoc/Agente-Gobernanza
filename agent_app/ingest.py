"""Ingesta del RAG normativo (patrón de la Clase 2.5).

Lee los markdown de `conocimiento/` (Ley 21.719 e ISO 42001) y los `skill.md` de cada skill,
los divide en chunks por sección (`## ...`), genera embeddings y persiste el índice en
`vectorstore/normativa.json`.

    python -m agent_app.ingest
"""

import glob
import os
import re

from langchain_core.documents import Document
from langchain_core.vectorstores import InMemoryVectorStore

from agent_app import config

MAX_CHARS = 2000   # las secciones más largas se subdividen
OVERLAP = 200


def split_long(text: str) -> list[str]:
    """Subdivide secciones largas en trozos con solape, cortando en saltos de línea."""
    if len(text) <= MAX_CHARS:
        return [text]
    chunks, start = [], 0
    while start < len(text):
        end = min(start + MAX_CHARS, len(text))
        if end < len(text):
            cut = text.rfind("\n", start + MAX_CHARS // 2, end)
            end = cut if cut != -1 else end
        chunks.append(text[start:end].strip())
        if end == len(text):
            break
        start = end - OVERLAP
    return chunks


def split_sections(raw: str) -> list[tuple[str, str]]:
    """Divide un markdown en (título de sección, contenido) usando los encabezados `##`."""
    partes = re.split(r"^##\s+(.+)$", raw, flags=re.M)
    # partes = [preámbulo, titulo1, cuerpo1, titulo2, cuerpo2, ...]
    secciones = []
    for i in range(1, len(partes), 2):
        titulo, cuerpo = partes[i].strip(), partes[i + 1].strip()
        if cuerpo:
            secciones.append((titulo, cuerpo))
    return secciones


def load_documents() -> list[Document]:
    fuentes = []
    for path in sorted(glob.glob(os.path.join(config.CONOCIMIENTO_DIR, "*.md"))):
        nombre = {"ley_21719.md": "Ley 21.719", "iso_42001.md": "ISO/IEC 42001"}.get(
            os.path.basename(path), os.path.basename(path)
        )
        fuentes.append((path, nombre))
    for path in sorted(glob.glob(os.path.join(config.SKILLS_DIR, "*", "skill.md"))):
        fuentes.append((path, f"Skill {os.path.basename(os.path.dirname(path))}"))

    docs = []
    for path, nombre in fuentes:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
        for seccion, cuerpo in split_sections(raw):
            for chunk in split_long(cuerpo):
                # El prefijo con fuente y sección mejora el embedding y permite citar.
                docs.append(Document(
                    page_content=f"[{nombre} — {seccion}]\n{chunk}",
                    metadata={"fuente": nombre, "seccion": seccion, "archivo": os.path.relpath(path, config.PROJECT_ROOT)},
                ))
    return docs


def build_vectorstore(embeddings=None) -> InMemoryVectorStore:
    """Construye y persiste el vector store. `embeddings` permite inyectar uno falso en tests."""
    if embeddings is None:
        from agent_app.modelos import get_embeddings
        embeddings = get_embeddings()
    docs = load_documents()
    print(f"Chunks generados: {len(docs)}")
    store = InMemoryVectorStore(embeddings)
    store.add_documents(docs)
    os.makedirs(os.path.dirname(config.VECTORSTORE_PATH), exist_ok=True)
    store.dump(config.VECTORSTORE_PATH)
    print(f"Vector store guardado en {os.path.relpath(config.VECTORSTORE_PATH, config.PROJECT_ROOT)}")
    return store


if __name__ == "__main__":
    build_vectorstore()
