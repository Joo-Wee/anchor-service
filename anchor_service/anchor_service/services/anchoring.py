# app.py  (or anchoring_service.py)
import os
from typing import Optional

from fastapi import FastAPI, Body, UploadFile, File, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

from alith.lazai.client import Client
from alith.lazai.chain import ChainConfig

load_dotenv()

# --------- Config ---------
# PRIVATE_KEY            -> REQUIRED (64 hex chars, no 0x)
# LAZAI_RPC              -> optional, defaults to testnet RPC
# LAZAI_CHAIN_ID         -> optional, defaults to 133718 (LazAI testnet)
# LAZAI_EXPLORER         -> optional, defaults to LazAI testnet explorer base
# LAZAI_EXPLORER_ERC1155_TEMPLATE -> optional, explorer token URL template
# -------------------------

_CLIENT: Client | None = None

DEFAULT_RPC = "https://testnet.lazai.network"
DEFAULT_CHAIN_ID = 133718
DEFAULT_EXPLORER = "https://testnet-explorer.lazai.network"

# Explorer token page (ERC-1155 style). Override if your explorer differs.
ERC1155_TOKEN_URL_TEMPLATE = os.getenv(
    "LAZAI_EXPLORER_ERC1155_TEMPLATE",
    "{BASE}/token/{CONTRACT}?a={ID}",  # etherscan-style default
)


def _normalize_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return url
    return url.rstrip("/")


def _get_explorer_base() -> str:
    return _normalize_url(os.getenv("LAZAI_EXPLORER", DEFAULT_EXPLORER)) or DEFAULT_EXPLORER


def _token_url(base: str, contract: str, token_id: int | str) -> str:
    base = _normalize_url(base) or ""
    return (
        ERC1155_TOKEN_URL_TEMPLATE
        .replace("{BASE}", base)
        .replace("{CONTRACT}", contract)
        .replace("{ID}", str(token_id))
    )


def get_client() -> Client:
    """
    Singleton client initialization with defensive fallbacks for ChainConfig.
    """
    global _CLIENT
    if _CLIENT is not None:
        return _CLIENT

    pk = (os.getenv("PRIVATE_KEY") or "").strip()
    if not pk or len(pk) != 64:
        raise RuntimeError(
            "PRIVATE_KEY is missing or not 64 hex chars (no 0x prefix). "
            "Set it in your environment or .env file."
        )

    rpc = _normalize_url(os.getenv("LAZAI_RPC", DEFAULT_RPC)) or DEFAULT_RPC
    chain_id_str = os.getenv("LAZAI_CHAIN_ID", str(DEFAULT_CHAIN_ID))
    try:
        chain_id = int(chain_id_str)
    except ValueError:
        raise RuntimeError("LAZAI_CHAIN_ID must be an integer (e.g., 133718).")

    # Build ChainConfig. Different SDK revisions vary in signature,
    # so try (rpc, chain_id) first, then fall back to testnet() helper.
    try:
        chain_config = ChainConfig(rpc, chain_id)  # preferred if available
    except TypeError:
        chain_config = ChainConfig.testnet()

    _CLIENT = Client(chain_config=chain_config, private_key=pk)
    return _CLIENT


# =============================
#  File (binary) anchoring path
# =============================
async def anchor_file_logic(file: UploadFile, name: str):
    """
    Anchor an uploaded file by its provided 'name'. If already anchored, returns existing file_id.
    NOTE: This endpoint does not mint a DAT. Use anchor_json_logic with mint_dat flag if you want DAT minting.
    """
    try:
        client = get_client()
        explorer = _get_explorer_base()

        # If this name already exists, return info (no new transaction)
        try:
            file_id = client.get_file_id_by_url(name)
            if file_id:
                return {
                    "status": "already_anchored",
                    "file_id": file_id,
                    "registry_address": client.contract_config.data_registry_address,
                    "explorer_file_registry": f"{explorer}/address/{client.contract_config.data_registry_address}",
                }
        except Exception:
            file_id = 0  # continue to anchor

        # Persist file locally only if needed (optional)
        content = await file.read()
        try:
            with open(name, "wb") as f:
                f.write(content)
        except Exception:
            pass  # local write failure is non-fatal

        # Send TX directly so we can capture tx hash
        fn = client.data_registry_contract.functions.addFile(name, "")
        tx_hash = client.send_transaction(fn)
        tx_hex = tx_hash.hex() if hasattr(tx_hash, "hex") else str(tx_hash)

        # Resolve file_id after tx is broadcasted
        file_id = client.get_file_id_by_url(name)

        return {
            "status": "anchored",
            "file_id": file_id,
            "tx_hash": tx_hex,
            "registry_address": client.contract_config.data_registry_address,
            "explorer_tx": f"{explorer}/tx/{tx_hex}",
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ============================
#  JSON anchoring + DAT mint
# ============================
def anchor_json_logic(payload: dict):
    """
    Anchor a JSON 'signal' and optionally mint a DAT.

    Request body (JSON):
      {
        "name": "unique_name.json",           # REQUIRED (used as 'url' on-chain)
        "title": "string",
        "link": "string",
        "date": "string(ISO)",
        "mint_dat": true|false,               # OPTIONAL (default: false)
        "token_uri": "ipfs://... or string"   # OPTIONAL (only if mint_dat is true)
      }

    Response (anchored/exists):
      {
        "status": "anchored" | "already_anchored",
        "file_id": <int>,
        "registry_address": "0x..",
        "explorer_registry": "https://.../address/0x..",
        "tx_hash": "0x..",                    # only on first-time anchor
        "explorer_tx": "https://.../tx/0x..", # only on first-time anchor

        # If DAT minted (mint_dat=true):
        "dat_mint": "submitted",
        "dat_tx_hash": "0x..",
        "dat_explorer_tx": "https://.../tx/0x..",
        "dat_contract_address": "0x..",       # when detectable
        "dat_token_id": 12345,                # when detectable
        "dat_explorer_token": "https://.../..."# when detectable
      }
    """
    try:
        client = get_client()
        explorer = _get_explorer_base()

        name = (payload.get("name") or "signal.json").strip()
        title = payload.get("title", "")
        link = payload.get("link", "")
        date = payload.get("date", "")

        # Build a lightweight content string for local auditing (optional)
        content = f"Title: {title}\nDate: {date}\nLink: {link}\n".encode("utf-8")

        # Check if already anchored
        already = False
        try:
            file_id = client.get_file_id_by_url(name)
            if file_id:
                already = True
        except Exception:
            file_id = 0

        tx_hex = None
        if not already:
            # Optional local write (non-fatal)
            try:
                with open(name, "wb") as f:
                    f.write(content)
            except Exception:
                pass

            # Anchor: direct contract call so we capture tx hash
            fn = client.data_registry_contract.functions.addFile(name, "")
            tx_hash = client.send_transaction(fn)
            tx_hex = tx_hash.hex() if hasattr(tx_hash, "hex") else str(tx_hash)

            # Refresh file_id after broadcasting
            file_id = client.get_file_id_by_url(name)

        # ---- Base response: ALWAYS include a registry proof link ----
        resp = {
            "status": "already_anchored" if already else "anchored",
            "file_id": file_id,
            "registry_address": client.contract_config.data_registry_address,
            "explorer_registry": f"{explorer}/address/{client.contract_config.data_registry_address}",
        }
        if tx_hex:
            resp["tx_hash"] = tx_hex
            resp["explorer_tx"] = f"{explorer}/tx/{tx_hex}"

        # ---- Optional DAT minting (even when already anchored) ----
        mint = bool(payload.get("mint_dat"))
        if mint:
            token_uri = payload.get("token_uri", f"data:,anchored:{name}")
            dat_tx = client.mint_dat(
                to=client.wallet.address,
                amount=1,
                token_uri=token_uri,
                verified=False,
            )
            dat_tx_hex = dat_tx.hex() if hasattr(dat_tx, "hex") else str(dat_tx)
            resp.update(
                {
                    "dat_mint": "submitted",
                    "dat_tx_hash": dat_tx_hex,
                    "dat_explorer_tx": f"{explorer}/tx/{dat_tx_hex}",
                }
            )

            # Try to resolve tokenId from receipt and construct a token URL
            dat_contract = getattr(getattr(client, "contract_config", object()), "dat_address", None)
            try:
                receipt = client.w3.eth.wait_for_transaction_receipt(dat_tx_hex, timeout=60)

                # ERC-1155 TransferSingle(address,address,address,uint256,uint256)
                transfer_single_sig = client.w3.keccak(
                    text="TransferSingle(address,address,address,uint256,uint256)"
                ).hex()

                dat_token_id = None
                for log in receipt.get("logs", []):
                    if log.get("topics", [None])[0] == transfer_single_sig:
                        data_hex = log.get("data", "")
                        if data_hex.startswith("0x"):
                            data_bytes = bytes.fromhex(data_hex[2:])
                            if len(data_bytes) >= 64:
                                dat_token_id = int.from_bytes(data_bytes[0:32], "big")
                                break

                if dat_contract and dat_token_id is not None:
                    resp["dat_contract_address"] = dat_contract
                    resp["dat_token_id"] = dat_token_id
                    resp["dat_explorer_token"] = _token_url(explorer, dat_contract, dat_token_id)
            except Exception:
                # Non-fatal: keep dat_explorer_tx as fallback
                pass

        return resp

    except Exception as e:
        return {"status": "error", "message": str(e)}


# ============================
#  FastAPI app & routes
# ============================
app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/anchor-json")
async def anchor_json(payload: dict = Body(...)):
    return anchor_json_logic(payload)


@app.post("/anchor-file")
async def anchor_file(file: UploadFile = File(...), name: str = Form(...)):
    return await anchor_file_logic(file, name)


# Optional utility route: echo what server received (useful for debugging n8n)
@app.post("/debug/echo")
async def echo(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {"raw": await request.body()}
    return {"received": body}
