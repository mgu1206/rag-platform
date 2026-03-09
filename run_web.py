"""RAG Web UI 진입점"""

if __name__ == "__main__":
    import uvicorn
    from src.config import WEB_HOST, WEB_PORT

    uvicorn.run(
        "web.server:app",
        host=WEB_HOST,
        port=WEB_PORT,
        log_level="error",
    )
