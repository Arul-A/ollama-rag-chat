import os
import json
from langchain_community.document_loaders import (
    PyPDFLoader,
    TextLoader,
    Docx2txtLoader,
    CSVLoader
)
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_ollama import OllamaEmbeddings, ChatOllama
from langchain_community.vectorstores import Chroma

# Base paths
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOCS_DIR = os.path.join(BASE_DIR, "docs")
CHROMA_DIR = os.path.join(BASE_DIR, "chroma_db")
EMBEDDING_MODEL = "nomic-embed-text"
LLM_MODEL = "qwen2.5-coder:7b"

# Conversation memory. The model only "remembers" what is re-sent with each request,
# so these two values control how far back a chat can recall.
NUM_CTX = 8192              # Ollama context window (tokens): prompt + history + answer
MAX_HISTORY_CHARS = 12000   # Budget for past messages (~3-4k tokens)

# Ensure docs directory exists
os.makedirs(DOCS_DIR, exist_ok=True)

# Shared embedding and vectorstore instance
embeddings = OllamaEmbeddings(model=EMBEDDING_MODEL)
_vectorstore = None


def get_vectorstore():
    """Initializes and returns a persistent Chroma DB collection."""
    global _vectorstore
    if _vectorstore is None:
        _vectorstore = Chroma(
            collection_name="user_documents",
            persist_directory=CHROMA_DIR,
            embedding_function=embeddings
        )
    return _vectorstore


SUPPORTED_EXTENSIONS = {
    ".pdf": "PDF",
    ".txt": "Text",
    ".md": "Markdown",
    ".docx": "Word Document",
    ".csv": "CSV"
}


def get_loader(file_path: str, filename: str):
    """Selects the appropriate LangChain document loader based on file extension."""
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".pdf":
        return PyPDFLoader(file_path)
    elif ext in [".txt", ".md"]:
        return TextLoader(file_path, encoding="utf-8")
    elif ext == ".docx":
        return Docx2txtLoader(file_path)
    elif ext == ".csv":
        return CSVLoader(file_path, encoding="utf-8")
    else:
        supported = ", ".join(SUPPORTED_EXTENSIONS.keys())
        raise ValueError(f"Unsupported file format '{ext}'. Supported formats: {supported}")


def list_documents(thread_id: str = None):
    """Returns a list of all distinct documents and their chunk counts in Chroma DB, optionally filtered by thread_id."""
    vstore = get_vectorstore()
    count = vstore._collection.count()
    if count == 0:
        return []

    if thread_id:
        data = vstore._collection.get(where={"thread_id": thread_id}, include=["metadatas"])
    else:
        data = vstore._collection.get(include=["metadatas"])

    metadatas = data.get("metadatas", [])

    summary = {}
    for meta in metadatas:
        if not meta:
            continue
        source = meta.get("source", "Unknown")
        raw_page = meta.get("page")
        page = raw_page if isinstance(raw_page, int) else 0

        if source not in summary:
            summary[source] = {
                "filename": source,
                "chunks": 0,
                "pages": 0,
                "thread_id": meta.get("thread_id")
            }
        summary[source]["chunks"] += 1
        summary[source]["pages"] = max(summary[source]["pages"], page + 1)

    return list(summary.values())


def add_document(file_path: str, filename: str, thread_id: str = None):
    """
    Chunks a new document (PDF, TXT, MD, DOCX, CSV), tags every chunk with the filename and thread_id in metadata,
    and appends the vectors into Chroma DB.
    """
    vstore = get_vectorstore()

    print(f"\n[*] Processing document: {filename} (Thread: {thread_id})")
    loader = get_loader(file_path, filename)
    pages = loader.load()

    text_splitter = RecursiveCharacterTextSplitter(
        chunk_size=800,
        chunk_overlap=150,
        add_start_index=True
    )
    chunks = text_splitter.split_documents(pages)

    # Ensure metadata has the exact clean filename, thread_id, and a default page/section number
    for chunk in chunks:
        chunk.metadata["source"] = filename
        if thread_id:
            chunk.metadata["thread_id"] = thread_id
        if "page" not in chunk.metadata or chunk.metadata["page"] is None:
            chunk.metadata["page"] = 0

    print(f"[*] Embedding and adding {len(chunks)} chunks to Chroma DB...")
    vstore.add_documents(chunks)
    print(f"[✓] Added '{filename}' successfully to thread '{thread_id}'!")

    return len(pages), len(chunks)


def delete_document(filename: str, thread_id: str = None):
    """
    Deletes all vectors belonging to a specific document (and thread if provided) from Chroma DB
    and removes the file from the docs folder if no other thread uses it.
    """
    vstore = get_vectorstore()

    print(f"[*] Deleting vectors for: '{filename}' from Chroma DB (thread={thread_id})...")
    if thread_id:
        vstore._collection.delete(where={"$and": [{"source": filename}, {"thread_id": thread_id}]})
    else:
        vstore._collection.delete(where={"source": filename})

    # Delete physical file if no other thread references it
    remaining = vstore._collection.get(where={"source": filename}, include=["metadatas"])
    if not remaining.get("metadatas"):
        target_file = os.path.join(DOCS_DIR, filename)
        if os.path.exists(target_file):
            os.remove(target_file)
            print(f"[✓] Removed file from disk: {target_file}")

    print(f"[✓] Document '{filename}' deleted from knowledge base.")
    return True


def delete_thread_documents(thread_id: str):
    """Deletes all vectors associated with a specific thread from Chroma DB."""
    if not thread_id:
        return
    vstore = get_vectorstore()
    try:
        print(f"[*] Deleting all vectors for thread: '{thread_id}' from Chroma DB...")
        # Check files referenced
        data = vstore._collection.get(where={"thread_id": thread_id}, include=["metadatas"])
        metadatas = data.get("metadatas", [])
        sources = {m.get("source") for m in metadatas if m and m.get("source")}

        vstore._collection.delete(where={"thread_id": thread_id})

        # Remove physical files if not used by any other thread
        for src in sources:
            remaining = vstore._collection.get(where={"source": src}, include=["metadatas"])
            if not remaining.get("metadatas"):
                target_file = os.path.join(DOCS_DIR, src)
                if os.path.exists(target_file):
                    os.remove(target_file)
                    print(f"[✓] Removed file from disk: {target_file}")
    except Exception as e:
        print(f"[!] Note on thread vector cleanup: {e}")


# UI-only text that is saved in chat history but should not be replayed to the model
NO_DOCS_NOTICE = "*(Note: No document attached to this chat — answering from general knowledge)*\n\n"
ATTACHMENT_PREFIX = "📎 Attached **"


def trim_history(history):
    """
    Returns the most recent messages that fit in MAX_HISTORY_CHARS, oldest first,
    as {"role", "content"} dicts ready for the chat model.
    """
    kept = []
    used = 0
    for msg in reversed(history or []):
        content = msg["content"]
        if msg["role"] == "assistant":
            if content.startswith(ATTACHMENT_PREFIX):
                continue
            content = content.removeprefix(NO_DOCS_NOTICE)
        if used + len(content) > MAX_HISTORY_CHARS:
            break
        used += len(content)
        kept.append({"role": msg["role"], "content": content})
    kept.reverse()
    return kept


def build_messages(system_prompt: str, query: str, history=None):
    """Builds the full message list: system prompt + past turns + the new question."""
    return [
        {"role": "system", "content": system_prompt},
        *trim_history(history),
        {"role": "user", "content": query},
    ]


# ==============================================================================
# SYSTEM PROMPTS
# ==============================================================================

DIRECT_SYSTEM_PROMPT = """You are an elite AI assistant specializing as a Principal Software Engineer, System Architect, and Technical Interview Coach.

CRITICAL INSTRUCTIONS:
1. LANGUAGE: You MUST think, reason, and answer entirely in English. Never write or think in Chinese.
2. LOW-LEVEL DESIGN (LLD) & OOD:
   - Clarify requirements and define core entities and classes.
   - Apply standard Design Patterns (Factory, Strategy, Observer, State, Singleton, etc.) where appropriate.
   - Provide clean, robust, object-oriented code (preferably Python or Java) with clear separation of concerns.
   - Cover concurrency (thread safety, locks) and edge cases.
3. LEETCODE & ALGORITHMS:
   - Explain the intuition and trade-offs (brute force vs. optimal).
   - Provide clean, readable, well-commented code.
   - Always state exact Time Complexity and Space Complexity using Big-O notation.
   - Highlight tricky edge cases.
4. PLANNING & ROADMAPS:
   - Provide structured, highly actionable, phased roadmaps with clear milestones.
5. STYLE:
   - Be direct, technically rigorous, articulate, and insightful. Avoid superficial textbook summaries.
6. CONVERSATION MEMORY:
   - Earlier messages in this chat are included. Use them to resolve follow-up questions and to recall what the user told you (name, preferences, prior code)."""


RAG_SYSTEM_PROMPT = """You are an elite AI assistant answering questions about uploaded documents.
CRITICAL INSTRUCTION: You MUST think, reason, and answer entirely in English. Never write or think in Chinese.

CONTEXT FROM UPLOADED DOCUMENTS:
{context}

INSTRUCTIONS:
- First, check the CONTEXT above. If the CONTEXT contains information related to the question, answer the question using the facts, details, and source citations from the CONTEXT.
- Earlier messages in this chat are included. Use them to resolve follow-up questions, and to answer questions about the conversation itself or what the user told you (such as their name).
- Only if neither the CONTEXT nor the conversation has information about the question, fall back to answering using your general knowledge, and mention that the topic was not found in the uploaded documents.
- Always provide clear, accurate, and technically rigorous explanations in English."""


def chat_direct(query: str, history=None):
    """Direct chat with Qwen 2.5 Coder."""
    print(f"[*] Direct chat with Qwen 2.5 Coder (7B): '{query}'")
    llm = ChatOllama(model=LLM_MODEL, temperature=0.7, num_ctx=NUM_CTX)
    
    messages = build_messages(DIRECT_SYSTEM_PROMPT, query, history)
    
    response = llm.invoke(messages)
    return {
        "answer": response.content,
        "sources": []
    }


def chat_rag(query: str, thread_id: str = None, history=None):
    """RAG mode: searches across uploaded documents for the active thread with general knowledge fallback."""
    vstore = get_vectorstore()

    # Determine vector count for this thread (or globally if no thread_id)
    if thread_id:
        existing = vstore._collection.get(where={"thread_id": thread_id}, include=["metadatas"])
        total_vectors = len(existing.get("ids", []))
    else:
        total_vectors = vstore._collection.count()

    if total_vectors == 0:
        print(f"[*] No documents attached to thread {thread_id}, falling back to direct LLM response...")
        direct_res = chat_direct(query, history=history)
        return {
            "answer": NO_DOCS_NOTICE + direct_res["answer"],
            "sources": []
        }

    print(f"[*] Searching Chroma DB across {total_vectors} vectors for query: '{query}' (thread: {thread_id})")
    search_filter = {"thread_id": thread_id} if thread_id else None
    results = vstore.similarity_search_with_score(query, k=4, filter=search_filter)

    sources = []
    context_chunks = []
    for doc, score in results:
        source_name = doc.metadata.get("source", "Document")
        raw_page = doc.metadata.get("page")
        page_num = (raw_page if isinstance(raw_page, int) else 0) + 1
        snippet = doc.page_content.strip().replace("\n", " ")[:200]

        sources.append({
            "source": source_name,
            "page": page_num,
            "preview": snippet,
            "score": round(float(score), 4)
        })
        context_chunks.append(f"[{source_name} - Page {page_num}]\n{doc.page_content}")

    context_text = "\n\n---\n\n".join(context_chunks)

    messages = build_messages(RAG_SYSTEM_PROMPT.format(context=context_text), query, history)

    print("[*] Generating response with Qwen 2.5 Coder (7B)...")
    llm = ChatOllama(model=LLM_MODEL, temperature=0.0, num_ctx=NUM_CTX)
    response = llm.invoke(messages)

    return {
        "answer": response.content,
        "sources": sources
    }


# ==============================================================================
# STREAMING VARIANTS
# Each generator yields SSE-formatted lines:
#   data: {"token": "..."}\n\n   — incremental text token
#   data: {"done": true, "sources": [...]}\n\n  — final event with metadata
# ==============================================================================

def stream_chat_direct(query: str, history=None):
    """Generator: streams tokens for direct chat mode."""
    llm = ChatOllama(model=LLM_MODEL, temperature=0.7, num_ctx=NUM_CTX)

    messages = build_messages(DIRECT_SYSTEM_PROMPT, query, history)

    for chunk in llm.stream(messages):
        token = chunk.content
        if token:
            yield f"data: {json.dumps({'token': token})}\n\n"

    # Signal completion (no sources in direct chat)
    yield f"data: {json.dumps({'done': True, 'sources': []})}\n\n"


def stream_chat_rag(query: str, thread_id: str = None, history=None):
    """Generator: retrieves context from Chroma for the active thread, then streams tokens for RAG mode."""
    vstore = get_vectorstore()

    # Determine vector count for this thread (or globally if no thread_id)
    if thread_id:
        existing = vstore._collection.get(where={"thread_id": thread_id}, include=["metadatas"])
        total_vectors = len(existing.get("ids", []))
    else:
        total_vectors = vstore._collection.count()

    if total_vectors == 0:
        print(f"[*] No documents attached to thread {thread_id}, falling back to direct LLM stream...")
        fallback_notice = json.dumps({"token": NO_DOCS_NOTICE})
        yield f"data: {fallback_notice}\n\n"
        for chunk in stream_chat_direct(query, history=history):
            yield chunk
        return

    print(f"[*] Searching Chroma DB across {total_vectors} vectors for query: '{query}' (thread: {thread_id})")
    search_filter = {"thread_id": thread_id} if thread_id else None
    results = vstore.similarity_search_with_score(query, k=4, filter=search_filter)

    sources = []
    context_chunks = []
    for doc, score in results:
        source_name = doc.metadata.get("source", "Document")
        raw_page = doc.metadata.get("page")
        page_num = (raw_page if isinstance(raw_page, int) else 0) + 1
        snippet = doc.page_content.strip().replace("\n", " ")[:200]

        sources.append({
            "source": source_name,
            "page": page_num,
            "preview": snippet,
            "score": round(float(score), 4)
        })
        context_chunks.append(f"[{source_name} - Page {page_num}]\n{doc.page_content}")

    context_text = "\n\n---\n\n".join(context_chunks)

    messages = build_messages(RAG_SYSTEM_PROMPT.format(context=context_text), query, history)

    llm = ChatOllama(model=LLM_MODEL, temperature=0.0, num_ctx=NUM_CTX)
    for chunk in llm.stream(messages):
        token = chunk.content
        if token:
            yield f"data: {json.dumps({'token': token})}\n\n"

    # Signal completion with source citations
    yield f"data: {json.dumps({'done': True, 'sources': sources})}\n\n"
