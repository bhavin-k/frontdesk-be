import uvicorn


def api() -> None:
    uvicorn.run(
        "recruitment.app:create_app",
        factory=True,
        host="127.0.0.1",
        port=8000,
        access_log=False,
    )
