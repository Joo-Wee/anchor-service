from fastapi import APIRouter, UploadFile, Form, Body
from fastapi.responses import JSONResponse

from anchor_service.services.anchoring import (
    anchor_file_logic,
    anchor_json_logic,
    health_check,
)

router = APIRouter()

@router.get("/health")
def health():
    return JSONResponse(content=health_check())

@router.post("/anchor")
async def anchor_file(file: UploadFile, name: str = Form(...)):
    """
    Multipart form upload:
      - file: binary file
      - name: form field (string)
    """
    result = await anchor_file_logic(file, name)
    return JSONResponse(content=result)

@router.post("/anchor-json")
def anchor_json(payload: dict = Body(...)):
    """
    JSON body:
    {
      "name": "alpha_metis_001.json",
      "title": "...",
      "link": "...",
      "date": "..."
    }
    """
    result = anchor_json_logic(payload)
    return JSONResponse(content=result)
