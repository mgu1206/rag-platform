"""RAG query script"""
import io
import sys
import logging
from pathlib import Path

# Fix Windows console encoding
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

# Add project root to sys.path
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.pipeline import RAGPipeline

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


def print_result(result: dict):
    """Print query result."""
    print("\n" + "=" * 60)
    print(f"  Q: {result['question']}")
    print("=" * 60)
    print(f"\n{result['answer']}\n")

    if result["citations"]:
        print("-" * 40)
        print("  Sources:")
        seen = set()
        for c in result["citations"]:
            key = (c.get("doc_name", ""), c.get("section", ""))
            if key not in seen:
                seen.add(key)
                section_info = f" - {c['section']}" if c.get("section") else ""
                print(f"    - {c.get('doc_name', 'Unknown')}{section_info}")

    print("-" * 40)
    print(f"  Type:      {result.get('question_type', 'N/A')}")
    print(f"  Retrieved: {result['retrieved_count']} chunks")
    print(f"  Reranked:  {result['reranked_count']} chunks")
    print(f"  Elapsed:   {result['elapsed']:.1f}s")
    if result.get("error"):
        print(f"  Error:     {result['error']}")
    print("=" * 60)


def main():
    # Initialize pipeline
    logger.info("RAG Pipeline loading...")
    pipeline = RAGPipeline()
    logger.info("Ready.")

    # Single query from command line args
    if len(sys.argv) > 1:
        question = " ".join(sys.argv[1:])
        result = pipeline.query(question)
        print_result(result)
        return

    # Interactive mode
    print("\nRAG Pipeline ready. Type 'quit' to exit.\n")
    while True:
        try:
            question = input("Q: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye.")
            break

        if not question:
            continue
        if question.lower() in ("quit", "exit", "q"):
            print("Bye.")
            break

        result = pipeline.query(question)
        print_result(result)


if __name__ == "__main__":
    main()
