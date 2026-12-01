from fastapi import Depends, FastAPI

from paceapi import Limiter

limiter = Limiter()
app = FastAPI()


@app.get("/search", dependencies=[Depends(limiter.limit("5/minute"))])
async def search(q: str = "") -> dict[str, str]:
    return {"query": q}
