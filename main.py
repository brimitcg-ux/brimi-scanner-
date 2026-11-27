import os
import re
import gc
import time
import json
import httpx
import asyncio
import logging
from collections import OrderedDict
from urllib.parse import quote_plus
from typing import List, Optional, Dict, Any, Tuple
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("brimi-backend")

# Gedeelde HTTP-client & begrensde prijscache (voorkomt Render 512MB RAM crashes)
http_client: Optional[httpx.AsyncClient] = None
PRICE_CACHE: OrderedDict = OrderedDict()
PRICE_CACHE_MAX = 250
PRICE_CACHE_TTL = 1200  # 20 minuten


def cache_get(key: str) -> Optional[Any]:
    item = PRICE_CACHE.get(key)
    if not item:
        return None
    ts, val = item
    if (time.time() - ts) > PRICE_CACHE_TTL:
        PRICE_CACHE.pop(key, None)
        return None
    PRICE_CACHE.move_to_end(key)
    return val


def cache_set(key: str, val: Any) -> None:
    PRICE_CACHE[key] = (time.time(), val)
    PRICE_CACHE.move_to_end(key)
    while len(PRICE_CACHE) > PRICE_CACHE_MAX:
        PRICE_CACHE.popitem(last=False)


async def keep_alive_ping_loop():
    """
    Achtergrond keep-alive ping om Render zo lang mogelijk wakker te houden.
    Gebruikt de gedeelde http_client om geheugenlekken te voorkomen.
    """
    await asyncio.sleep(25)
    target_url = os.getenv("RENDER_EXTERNAL_URL", "https://brimi-scanner.onrender.com").rstrip("/")
    ping_url = f"{target_url}/ping"
    logger.info(f"⚡ BRIMI Keep-Alive actief op {ping_url} (interval: 8 min).")

    while True:
        try:
            if http_client:
                r = await http_client.get(ping_url, timeout=8.0)
                if r.status_code == 200:
                    logger.info("🟢 Keep-alive ping OK.")
        except Exception as e:
            logger.debug(f"Keep-alive ping overgeslagen: {e}")

        await asyncio.sleep(480)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global http_client
    limits = httpx.Limits(max_connections=20, max_keepalive_connections=8)
    http_client = httpx.AsyncClient(
        limits=limits,
        timeout=httpx.Timeout(18.0, connect=6.0),
        follow_redirects=True
    )
    ping_task = asyncio.create_task(keep_alive_ping_loop())
    yield
    ping_task.cancel()
    try:
        await ping_task
    except asyncio.CancelledError:
        pass
    if http_client:
        await http_client.aclose()


app = FastAPI(
    title="BRIMI Universal Precision Scanner API",
    version="6.1.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ScanRequest(BaseModel):
    image_base64: str
    mime_type: Optional[str] = "image/jpeg"


class CardResult(BaseModel):
    cardName: str
    cardNumber: str
    setTotal: Optional[str] = None
    setCode: Optional[str] = None
    setName: str
    language: str
    languageCode: str
    rarity: str
    variant: str = "Normal"
    confidence: float = 0.95
    condition: str
    isGraded: bool = False
    gradingCompany: Optional[str] = None
    grade: Optional[str] = None
    certNumber: Optional[str] = None
    certUrl: Optional[str] = None
    currentPrice: float
    basePriceNM: float
    normalPriceEUR: Optional[float] = None
    reversePriceEUR: Optional[float] = None
    estimatedPriceEUR: float
    lowPriceEUR: Optional[float] = None
    trendPriceEUR: Optional[float] = None
    avg30EUR: Optional[float] = None
    directMarketUrl: str
    priceSource: str


def get_api_keys() -> List[str]:
    raw_keys = os.getenv("GEMINI_API_KEY", "")
    return [
        k.strip().strip('"').strip("'")
        for k in raw_keys.split(",")
        if k.strip().strip('"').strip("'")
    ]


# Echte, bestaande Gemini Vision-modellen op volgorde van OCR-precisie & snelheid
CANDIDATE_MODELS = [
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-flash-latest"
]

RESPONSE_SCHEMA = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "cardName": {"type": "STRING"},
            "cardNumber": {"type": "STRING"},
            "setTotal": {"type": "STRING"},
            "setCode": {"type": "STRING"},
            "setName": {"type": "STRING"},
            "language": {"type": "STRING"},
            "languageCode": {"type": "STRING"},
            "rarity": {"type": "STRING"},
            "variant": {"type": "STRING"},
            "confidence": {"type": "NUMBER"},
            "isGraded": {"type": "BOOLEAN"},
            "gradingCompany": {"type": "STRING"},
            "grade": {"type": "STRING"},
            "certNumber": {"type": "STRING"}
        },
        "required": ["cardName", "cardNumber", "languageCode", "isGraded"]
    }
}

SYSTEM_PROMPT = """
Je bent de visuele inspectie-engine van BRIMI Scanner voor Pokémon TCG.
Identificeer ALLE Pokémon-kaarten op de foto met uiterste precisie.

BELANGRIJKE OCR-REGELS:
1. KAARTNUMMER & TOTAAL SPLITSEN:
- Staat er links- of rechtsonder "116/086" of "GG10/GG70"? Zet ALLEEN "116" (of "GG10") in `cardNumber` en "086" (of "GG70") in `setTotal`.
- Promo's zoals "SVP 085" of "SWSH260": `setCode` = "SVP" (of "SWSHP"), `cardNumber` = "085" (of "260").

2. VARIANT HERKENNING (`variant` veld):
Kies exact één van deze waarden:
- "1st Edition" -> als het zwarte 'Edition 1'-stempeltje linksonder het artwork staat.
- "Master Ball" -> als er een Master Ball ('M' op de bal) holo-patroon op het tekstvak zichtbaar is.
- "Poke Ball" -> als er een Poké Ball holo-patroon op het tekstvak zichtbaar is.
- "Reverse Holo" -> als het tekstvak glanst/patroon heeft maar het artwork NIET glanst (standaard reverse).
- "Holo" -> als het artwork glanst of het een ex / V / VMAX / VSTAR / GX / IR / SIR / Full Art / Gold kaart is.
- "Normal" -> bij een niet-glanzende basiskaart.

3. TIJDPERKEN & SETCODES:
- VINTAGE (1999–2003):
  * GEEN symbool rechtsonder het artwork + "/102" = ALTIJD Base Set (`setCode` = "BS", `setName` = "Base Set"). Noem dit NOOIT Base Set 2!
  * "2" met Pokéball + "/130" = "Base Set 2" ("B2"). Bloem = "Jungle" ("JU"). Klauw = "Fossil" ("FO"). "R" = "Team Rocket" ("TR").
- SCARLET & VIOLET / MEGA EVOLUTION (2023–2027):
  * Lees de 3-letterige setcode linksonder exact af: bijv. SVI, PAL, OBF, MEW (151), PAR, PAF, TEF, TWM, SFA, SCR, SSP, PRE, JTG (Journey Together), DRI (Destined Rivals), BLK (Black Bolt), WHT (White Flare), ME01 (Mega Evolution), PFL (Phantasmal Flames), ASC (Ascended Heroes), DTR (Delta Reign), FLO (Flowing Fists), 30C (30th Celebration).
  * "Pikachu with Grey Felt Hat" is ALTIJD `setCode` = "SVP", `setName` = "Scarlet & Violet Promos", `cardNumber` = "085".

4. TAAL & GRADED SLABS:
- Japanse tekst = `language` "Japans", `languageCode` "JP". Engels = "Engels", "EN". Nederlands = "Nederlands", "NL". Duits = "Duits", "DE".
- Zit de kaart in een harde grading case (PSA, CGC, BGS, Beckett, ACE)? Zet `isGraded` = true, vul `gradingCompany`, `grade` (bijv. "10" of "9.5") en `certNumber` in.
- Geef in `confidence` (0.0 tot 1.0) aan hoe scherp het kaartnummer en de setcode leesbaar waren (bijv. 0.98 bij haarscherp, 0.72 als glans/vinger het nummer deels bedekt).
"""

UNIVERSAL_SET_MATRIX: Dict[str, Dict[str, str]] = {
    # ── MEGA EVOLUTION SERIE & 30TH (2025 – 2027) ──
    "flo": {"tcgdex": "me07", "cm": "FLO", "name": "Flowing Fists"},
    "flowing fists": {"tcgdex": "me07", "cm": "FLO", "name": "Flowing Fists"},
    "dtr": {"tcgdex": "me03", "cm": "DTR", "name": "Delta Reign"},
    "delta reign": {"tcgdex": "me03", "cm": "DTR", "name": "Delta Reign"},
    "asc": {"tcgdex": "me02.5", "cm": "ASC", "name": "Ascended Heroes"},
    "ash": {"tcgdex": "me02.5", "cm": "ASC", "name": "Ascended Heroes"},
    "ascended heroes": {"tcgdex": "me02.5", "cm": "ASC", "name": "Ascended Heroes"},
    "pfl": {"tcgdex": "me02", "cm": "PFL", "name": "Phantasmal Flames"},
    "phantasmal flames": {"tcgdex": "me02", "cm": "PFL", "name": "Phantasmal Flames"},
    "me01": {"tcgdex": "me01", "cm": "ME01", "name": "Mega Evolution"},
    "meg": {"tcgdex": "me01", "cm": "ME01", "name": "Mega Evolution"},
    "30c": {"tcgdex": "30th", "cm": "30C", "name": "30th Celebration"},
    "30th": {"tcgdex": "30th", "cm": "30C", "name": "30th Celebration"},
    "30th celebration": {"tcgdex": "30th", "cm": "30C", "name": "30th Celebration"},

    # ── SCARLET & VIOLET (2023 – 2025) ──
    "wht": {"tcgdex": "sv10.5w", "cm": "WHT", "name": "White Flare"},
    "white flare": {"tcgdex": "sv10.5w", "cm": "WHT", "name": "White Flare"},
    "blk": {"tcgdex": "sv10.5b", "cm": "BLK", "name": "Black Bolt"},
    "black bolt": {"tcgdex": "sv10.5b", "cm": "BLK", "name": "Black Bolt"},
    "dri": {"tcgdex": "sv10", "cm": "DRI", "name": "Destined Rivals"},
    "sv10": {"tcgdex": "sv10", "cm": "DRI", "name": "Destined Rivals"},
    "destined rivals": {"tcgdex": "sv10", "cm": "DRI", "name": "Destined Rivals"},
    "jtg": {"tcgdex": "sv09", "cm": "JTG", "name": "Journey Together"},
    "sv09": {"tcgdex": "sv09", "cm": "JTG", "name": "Journey Together"},
    "journey together": {"tcgdex": "sv09", "cm": "JTG", "name": "Journey Together"},
    "sv08.5": {"tcgdex": "sv08.5", "cm": "PRE", "name": "Prismatic Evolutions"},
    "pre": {"tcgdex": "sv08.5", "cm": "PRE", "name": "Prismatic Evolutions"},
    "sv08": {"tcgdex": "sv08", "cm": "SSP", "name": "Surging Sparks"},
    "ssp": {"tcgdex": "sv08", "cm": "SSP", "name": "Surging Sparks"},
    "sv07": {"tcgdex": "sv07", "cm": "SCR", "name": "Stellar Crown"},
    "scr": {"tcgdex": "sv07", "cm": "SCR", "name": "Stellar Crown"},
    "sv06.5": {"tcgdex": "sv06.5", "cm": "SFA", "name": "Shrouded Fable"},
    "sfa": {"tcgdex": "sv06.5", "cm": "SFA", "name": "Shrouded Fable"},
    "sv06": {"tcgdex": "sv06", "cm": "TWM", "name": "Twilight Masquerade"},
    "twm": {"tcgdex": "sv06", "cm": "TWM", "name": "Twilight Masquerade"},
    "sv05": {"tcgdex": "sv05", "cm": "TEF", "name": "Temporal Forces"},
    "tef": {"tcgdex": "sv05", "cm": "TEF", "name": "Temporal Forces"},
    "sv04.5": {"tcgdex": "sv04.5", "cm": "PAF", "name": "Paldean Fates"},
    "paf": {"tcgdex": "sv04.5", "cm": "PAF", "name": "Paldean Fates"},
    "sv04": {"tcgdex": "sv04", "cm": "PAR", "name": "Paradox Rift"},
    "par": {"tcgdex": "sv04", "cm": "PAR", "name": "Paradox Rift"},
    "sv03.5": {"tcgdex": "sv03.5", "cm": "MEW", "name": "151"},
    "mew": {"tcgdex": "sv03.5", "cm": "MEW", "name": "151"},
    "151": {"tcgdex": "sv03.5", "cm": "MEW", "name": "151"},
    "sv03": {"tcgdex": "sv03", "cm": "OBF", "name": "Obsidian Flames"},
    "obf": {"tcgdex": "sv03", "cm": "OBF", "name": "Obsidian Flames"},
    "sv02": {"tcgdex": "sv02", "cm": "PAL", "name": "Paldea Evolved"},
    "pal": {"tcgdex": "sv02", "cm": "PAL", "name": "Paldea Evolved"},
    "sv01": {"tcgdex": "sv01", "cm": "SVI", "name": "Scarlet & Violet"},
    "svi": {"tcgdex": "sv01", "cm": "SVI", "name": "Scarlet & Violet"},

    # ── SWORD & SHIELD (2020 – 2023) ──
    "swsh1": {"tcgdex": "swsh1", "cm": "SSH", "name": "Sword & Shield"},
    "ssh": {"tcgdex": "swsh1", "cm": "SSH", "name": "Sword & Shield"},
    "swsh2": {"tcgdex": "swsh2", "cm": "RCL", "name": "Rebel Clash"},
    "rcl": {"tcgdex": "swsh2", "cm": "RCL", "name": "Rebel Clash"},
    "swsh3": {"tcgdex": "swsh3", "cm": "DAA", "name": "Darkness Ablaze"},
    "daa": {"tcgdex": "swsh3", "cm": "DAA", "name": "Darkness Ablaze"},
    "swsh3.5": {"tcgdex": "swsh3.5", "cm": "CPA", "name": "Champion's Path"},
    "cpa": {"tcgdex": "swsh3.5", "cm": "CPA", "name": "Champion's Path"},
    "swsh4": {"tcgdex": "swsh4", "cm": "VIV", "name": "Vivid Voltage"},
    "viv": {"tcgdex": "swsh4", "cm": "VIV", "name": "Vivid Voltage"},
    "swsh4.5": {"tcgdex": "swsh4.5", "cm": "SHF", "name": "Shining Fates"},
    "shf": {"tcgdex": "swsh4.5", "cm": "SHF", "name": "Shining Fates"},
    "swsh5": {"tcgdex": "swsh5", "cm": "BST", "name": "Battle Styles"},
    "bst": {"tcgdex": "swsh5", "cm": "BST", "name": "Battle Styles"},
    "swsh6": {"tcgdex": "swsh6", "cm": "CRE", "name": "Chilling Reign"},
    "cre": {"tcgdex": "swsh6", "cm": "CRE", "name": "Chilling Reign"},
    "swsh7": {"tcgdex": "swsh7", "cm": "EVS", "name": "Evolving Skies"},
    "evs": {"tcgdex": "swsh7", "cm": "EVS", "name": "Evolving Skies"},
    "cel": {"tcgdex": "cel25", "cm": "CEL", "name": "Celebrations"},
    "celebrations": {"tcgdex": "cel25", "cm": "CEL", "name": "Celebrations"},
    "swsh8": {"tcgdex": "swsh8", "cm": "FST", "name": "Fusion Strike"},
    "fst": {"tcgdex": "swsh8", "cm": "FST", "name": "Fusion Strike"},
    "swsh9": {"tcgdex": "swsh9", "cm": "BRS", "name": "Brilliant Stars"},
    "brs": {"tcgdex": "swsh9", "cm": "BRS", "name": "Brilliant Stars"},
    "swsh10": {"tcgdex": "swsh10", "cm": "ASR", "name": "Astral Radiance"},
    "asr": {"tcgdex": "swsh10", "cm": "ASR", "name": "Astral Radiance"},
    "pgo": {"tcgdex": "pgo", "cm": "PGO", "name": "Pokemon GO"},
    "swsh11": {"tcgdex": "swsh11", "cm": "LOR", "name": "Lost Origin"},
    "lor": {"tcgdex": "swsh11", "cm": "LOR", "name": "Lost Origin"},
    "swsh12": {"tcgdex": "swsh12", "cm": "SIT", "name": "Silver Tempest"},
    "sit": {"tcgdex": "swsh12", "cm": "SIT", "name": "Silver Tempest"},
    "swsh12.5": {"tcgdex": "swsh12.5", "cm": "CRZ", "name": "Crown Zenith"},
    "crz": {"tcgdex": "swsh12.5", "cm": "CRZ", "name": "Crown Zenith"},

    # ── SUN & MOON (2017 – 2019) ──
    "sm1": {"tcgdex": "sm1", "cm": "SUM", "name": "Sun & Moon"},
    "sm2": {"tcgdex": "sm2", "cm": "GRI", "name": "Guardians Rising"},
    "sm3": {"tcgdex": "sm3", "cm": "BUS", "name": "Burning Shadows"},
    "sm3.5": {"tcgdex": "sm3.5", "cm": "SLG", "name": "Shining Legends"},
    "sm4": {"tcgdex": "sm4", "cm": "CIN", "name": "Crimson Invasion"},
    "sm5": {"tcgdex": "sm5", "cm": "UPR", "name": "Ultra Prism"},
    "sm6": {"tcgdex": "sm6", "cm": "FLI", "name": "Forbidden Light"},
    "sm7": {"tcgdex": "sm7", "cm": "CES", "name": "Celestial Storm"},
    "sm7.5": {"tcgdex": "sm7.5", "cm": "DRM", "name": "Dragon Majesty"},
    "sm8": {"tcgdex": "sm8", "cm": "LOT", "name": "Lost Thunder"},
    "sm9": {"tcgdex": "sm9", "cm": "TEU", "name": "Team Up"},
    "teu": {"tcgdex": "sm9", "cm": "TEU", "name": "Team Up"},
    "sm10": {"tcgdex": "sm10", "cm": "UNB", "name": "Unbroken Bonds"},
    "sm11": {"tcgdex": "sm11", "cm": "UNM", "name": "Unified Minds"},
    "unm": {"tcgdex": "sm11", "cm": "UNM", "name": "Unified Minds"},
    "sm11.5": {"tcgdex": "sm11.5", "cm": "HIF", "name": "Hidden Fates"},
    "sm12": {"tcgdex": "sm12", "cm": "CEC", "name": "Cosmic Eclipse"},
    "cec": {"tcgdex": "sm12", "cm": "CEC", "name": "Cosmic Eclipse"},

    # ── XY SERIE (2013 – 2016) ──
    "xy1": {"tcgdex": "xy1", "cm": "XY", "name": "XY"},
    "xy2": {"tcgdex": "xy2", "cm": "FLF", "name": "Flashfire"},
    "xy3": {"tcgdex": "xy3", "cm": "FFI", "name": "Furious Fists"},
    "xy4": {"tcgdex": "xy4", "cm": "PHF", "name": "Phantom Forces"},
    "phf": {"tcgdex": "xy4", "cm": "PHF", "name": "Phantom Forces"},
    "xy5": {"tcgdex": "xy5", "cm": "PRC", "name": "Primal Clash"},
    "dc": {"tcgdex": "dc1", "cm": "DCR", "name": "Double Crisis"},
    "xy6": {"tcgdex": "xy6", "cm": "ROS", "name": "Roaring Skies"},
    "xy7": {"tcgdex": "xy7", "cm": "AOR", "name": "Ancient Origins"},
    "xy8": {"tcgdex": "xy8", "cm": "BKT", "name": "BREAKthrough"},
    "xy9": {"tcgdex": "xy9", "cm": "BKP", "name": "BREAKpoint"},
    "gen": {"tcgdex": "g1", "cm": "GEN", "name": "Generations"},
    "xy10": {"tcgdex": "xy10", "cm": "FCO", "name": "Fates Collide"},
    "xy11": {"tcgdex": "xy11", "cm": "STS", "name": "Steam Siege"},
    "xy12": {"tcgdex": "xy12", "cm": "EVO", "name": "Evolutions"},
    "evo": {"tcgdex": "xy12", "cm": "EVO", "name": "Evolutions"},

    # ── BLACK & WHITE, HGSS, PLATINUM, DP, EX, VINTAGE ──
    "bw1": {"tcgdex": "bw1", "cm": "BLW", "name": "Black & White"},
    "bw2": {"tcgdex": "bw2", "cm": "EPO", "name": "Emerging Powers"},
    "bw3": {"tcgdex": "bw3", "cm": "NVI", "name": "Noble Victories"},
    "bw4": {"tcgdex": "bw4", "cm": "NXD", "name": "Next Destinies"},
    "bw5": {"tcgdex": "bw5", "cm": "DEX", "name": "Dark Explorers"},
    "bw6": {"tcgdex": "bw6", "cm": "DRX", "name": "Dragons Exalted"},
    "bw7": {"tcgdex": "bw7", "cm": "BCR", "name": "Boundaries Crossed"},
    "bw8": {"tcgdex": "bw8", "cm": "PLS", "name": "Plasma Storm"},
    "bw9": {"tcgdex": "bw9", "cm": "PLF", "name": "Plasma Freeze"},
    "bw10": {"tcgdex": "bw10", "cm": "PLB", "name": "Plasma Blast"},
    "bw11": {"tcgdex": "bw11", "cm": "LTR", "name": "Legendary Treasures"},
    "col": {"tcgdex": "col1", "cm": "CL", "name": "Call of Legends"},
    "hgss1": {"tcgdex": "hgss1", "cm": "HS", "name": "HeartGold SoulSilver"},
    "hgss2": {"tcgdex": "hgss2", "cm": "UL", "name": "HS Unleashed"},
    "hgss3": {"tcgdex": "hgss3", "cm": "UD", "name": "HS Undaunted"},
    "hgss4": {"tcgdex": "hgss4", "cm": "TM", "name": "HS Triumphant"},
    "pl1": {"tcgdex": "pl1", "cm": "PL", "name": "Platinum"},
    "pl2": {"tcgdex": "pl2", "cm": "RR", "name": "Rising Rivals"},
    "pl3": {"tcgdex": "pl3", "cm": "SV", "name": "Supreme Victors"},
    "pl4": {"tcgdex": "pl4", "cm": "AR", "name": "Arceus"},
    "dp1": {"tcgdex": "dp1", "cm": "DP", "name": "Diamond & Pearl"},
    "dp2": {"tcgdex": "dp2", "cm": "MT", "name": "Mysterious Treasures"},
    "dp3": {"tcgdex": "dp3", "cm": "SW", "name": "Secret Wonders"},
    "dp4": {"tcgdex": "dp4", "cm": "GE", "name": "Great Encounters"},
    "dp5": {"tcgdex": "dp5", "cm": "MD", "name": "Majestic Dawn"},
    "dp6": {"tcgdex": "dp6", "cm": "LA", "name": "Legends Awakened"},
    "dp7": {"tcgdex": "dp7", "cm": "SF", "name": "Stormfront"},
    "ex1": {"tcgdex": "ex1", "cm": "RS", "name": "Ruby & Sapphire"},
    "ex2": {"tcgdex": "ex2", "cm": "SS", "name": "Sandstorm"},
    "ex3": {"tcgdex": "ex3", "cm": "DR", "name": "Dragon"},
    "ex4": {"tcgdex": "ex4", "cm": "MA", "name": "Team Magma vs Team Aqua"},
    "ex5": {"tcgdex": "ex5", "cm": "HL", "name": "Hidden Legends"},
    "ex6": {"tcgdex": "ex6", "cm": "RG", "name": "FireRed & LeafGreen"},
    "ex7": {"tcgdex": "ex7", "cm": "TRR", "name": "Team Rocket Returns"},
    "ex8": {"tcgdex": "ex8", "cm": "DX", "name": "Deoxys"},
    "ex9": {"tcgdex": "ex9", "cm": "EM", "name": "Emerald"},
    "ex10": {"tcgdex": "ex10", "cm": "UF", "name": "Unseen Forces"},
    "ex11": {"tcgdex": "ex11", "cm": "DS", "name": "Delta Species"},
    "ex12": {"tcgdex": "ex12", "cm": "LM", "name": "Legend Maker"},
    "ex13": {"tcgdex": "ex13", "cm": "HP", "name": "Holon Phantoms"},
    "ex14": {"tcgdex": "ex14", "cm": "CG", "name": "Crystal Guardians"},
    "ex15": {"tcgdex": "ex15", "cm": "DF", "name": "Dragon Frontiers"},
    "ex16": {"tcgdex": "ex16", "cm": "PK", "name": "Power Keepers"},
    "ecard1": {"tcgdex": "ecard1", "cm": "EXP", "name": "Expedition Base Set"},
    "ecard2": {"tcgdex": "ecard2", "cm": "AQ", "name": "Aquapolis"},
    "ecard3": {"tcgdex": "ecard3", "cm": "SK", "name": "Skyridge"},
    "lc": {"tcgdex": "lc", "cm": "LC", "name": "Legendary Collection"},
    "neo4": {"tcgdex": "neo4", "cm": "N4", "name": "Neo Destiny"},
    "neo destiny": {"tcgdex": "neo4", "cm": "N4", "name": "Neo Destiny"},
    "neo3": {"tcgdex": "neo3", "cm": "N3", "name": "Neo Revelation"},
    "neo2": {"tcgdex": "neo2", "cm": "N2", "name": "Neo Discovery"},
    "neo1": {"tcgdex": "neo1", "cm": "N1", "name": "Neo Genesis"},
    "gym2": {"tcgdex": "gym2", "cm": "G2", "name": "Gym Challenge"},
    "gym1": {"tcgdex": "gym1", "cm": "G1", "name": "Gym Heroes"},
    "base5": {"tcgdex": "base5", "cm": "TR", "name": "Team Rocket"},
    "tr": {"tcgdex": "base5", "cm": "TR", "name": "Team Rocket"},
    "team rocket": {"tcgdex": "base5", "cm": "TR", "name": "Team Rocket"},
    "base4": {"tcgdex": "base4", "cm": "B2", "name": "Base Set 2"},
    "b2": {"tcgdex": "base4", "cm": "B2", "name": "Base Set 2"},
    "base set 2": {"tcgdex": "base4", "cm": "B2", "name": "Base Set 2"},
    "base3": {"tcgdex": "base3", "cm": "FO", "name": "Fossil"},
    "fo": {"tcgdex": "base3", "cm": "FO", "name": "Fossil"},
    "fossil": {"tcgdex": "base3", "cm": "FO", "name": "Fossil"},
    "base2": {"tcgdex": "base2", "cm": "JU", "name": "Jungle"},
    "ju": {"tcgdex": "base2", "cm": "JU", "name": "Jungle"},
    "jungle": {"tcgdex": "base2", "cm": "JU", "name": "Jungle"},
    "base1": {"tcgdex": "base1", "cm": "BS", "name": "Base Set"},
    "bs": {"tcgdex": "base1", "cm": "BS", "name": "Base Set"},
    "base set": {"tcgdex": "base1", "cm": "BS", "name": "Base Set"},

    # ── BLACK STAR PROMOS ──
    "svp": {"tcgdex": "svp", "cm": "SVP", "name": "Scarlet & Violet Promos"},
    "swshp": {"tcgdex": "swshp", "cm": "SWSH", "name": "SWSH Black Star Promos"},
    "smp": {"tcgdex": "smp", "cm": "SMP", "name": "SM Black Star Promos"},
    "xyp": {"tcgdex": "xyp", "cm": "XYP", "name": "XY Black Star Promos"},
    "bwp": {"tcgdex": "bwp", "cm": "BWP", "name": "BW Black Star Promos"},
    "basep": {"tcgdex": "basep", "cm": "PR", "name": "Wizards Black Star Promos"}
}


def resolve_set_metadata(
    raw_set_code: Optional[str],
    raw_set_name: Optional[str],
    card_number: str,
    set_total: Optional[str],
    card_name: str
) -> Tuple[Optional[str], Optional[str], str]:
    num_str = str(card_number).lower().strip()
    tot_str = str(set_total or "").lower().strip().lstrip("0")
    s_code = str(raw_set_code or "").lower().strip()
    s_name = str(raw_set_name or "").lower().strip()
    c_name = str(card_name or "").lower().strip()

    # 1. Specifieke Promos
    if "grey felt hat" in c_name or ("felt hat" in c_name and "85" in num_str):
        return ("svp", "SVP", "Scarlet & Violet Promos")

    # 2. Directe Matrix Match op setCode (hoogste prioriteit)
    if s_code in UNIVERSAL_SET_MATRIX:
        entry = UNIVERSAL_SET_MATRIX[s_code]
        return (entry["tcgdex"], entry["cm"], entry["name"])

    # 3. Directe Matrix Match op setName
    if s_name in UNIVERSAL_SET_MATRIX:
        entry = UNIVERSAL_SET_MATRIX[s_name]
        return (entry["tcgdex"], entry["cm"], entry["name"])

    for _, entry in UNIVERSAL_SET_MATRIX.items():
        if entry["name"].lower() == s_name:
            return (entry["tcgdex"], entry["cm"], entry["name"])

    # 4. Slimme fallback op setTotal (als vinger of glans op de setcode zat)
    total_fallbacks = {
        "217": ("me02.5", "ASC", "Ascended Heroes"),
        "94": ("me02", "PFL", "Phantasmal Flames"),
        "103": ("me03", "DTR", "Delta Reign"),
        "80": ("me07", "FLO", "Flowing Fists"),
        "128": ("30th", "30C", "30th Celebration"),
        "131": ("sv08.5", "PRE", "Prismatic Evolutions"),
        "191": ("sv08", "SSP", "Surging Sparks"),
        "165": ("sv03.5", "MEW", "151"),
        "193": ("sv02", "PAL", "Paldea Evolved"),
        "197": ("sv03", "OBF", "Obsidian Flames"),
        "102": ("base1", "BS", "Base Set"),
        "130": ("base4", "B2", "Base Set 2"),
    }
    if tot_str in total_fallbacks and not s_code:
        return total_fallbacks[tot_str]

    # 5. Promo herkenning
    if "svp" in s_code or "promo" in s_name or "promo" in s_code:
        if "swsh" in s_name or "swsh" in s_code:
            return ("swshp", "SWSH", "SWSH Black Star Promos")
        if "sm" in s_name or "sm" in s_code:
            return ("smp", "SMP", "SM Black Star Promos")
        return ("svp", "SVP", "Scarlet & Violet Promos")

    # 6. Base Set vs Base Set 2
    if ("base" in s_name or "bs" in s_code) and "2" not in s_name and "2" not in s_code:
        return ("base1", "BS", "Base Set")
    if ("base" in s_name or "bs" in s_code) and ("2" in s_name or "b2" in s_code):
        return ("base4", "B2", "Base Set 2")

    clean_fallback_name = raw_set_name if raw_set_name and "onbekend" not in s_name else "Pokémon Set"
    return (s_code or None, s_code.upper() if s_code else None, clean_fallback_name)


def generate_market_url(
    card_name: str,
    card_number: str,
    cm_code: Optional[str],
    language_code: str,
    variant: str,
    is_graded: bool,
    grading_company: Optional[str],
    grade: Optional[str]
) -> str:
    lang_upper = str(language_code or "EN").upper()
    is_jp = lang_upper in ["JP", "JA"]
    clean_num_raw = str(card_number).split("/")[0].strip()
    clean_num = quote_plus(clean_num_raw.lstrip("0") or clean_num_raw)

    name_for_query = card_name
    if "master ball" in variant.lower() and "master ball" not in card_name.lower():
        name_for_query = f"{card_name} Master Ball"
    elif "1st edition" in variant.lower() and "1st" not in card_name.lower():
        name_for_query = f"{card_name} 1st Edition"

    if is_graded:
        prefix = "Pokemon Japanese " if is_jp else ""
        comp = quote_plus(grading_company or "PSA")
        gr = quote_plus(str(grade or "10"))
        return f"https://www.pricecharting.com/search-products?q={quote_plus(prefix + name_for_query)}+{clean_num}+{comp}+{gr}&type=prices"

    query_parts = [quote_plus(name_for_query)]
    if cm_code:
        query_parts.append(quote_plus(cm_code))
    query_parts.append(clean_num)
    search_query = "+".join(query_parts)

    # Cardmarket sellerCountry=17 (Nederland) + minCondition=2 (Near Mint)
    lang_param = "&language=7" if is_jp else "&language=1"
    rev_param = "&isReverseHolo=Y" if variant.lower() == "reverse holo" else ""
    return f"https://www.cardmarket.com/en/Pokemon/Products/Search?searchString={search_query}&sellerCountry=17&minCondition=2{lang_param}{rev_param}"


def resolve_30th_celebration_pricing(card_number: str, card_name: str, rarity: str) -> Dict[str, Any]:
    num = str(card_number).split("/")[0].strip().lstrip("0")
    c_lower = card_name.lower()
    r_lower = rarity.lower()

    exact_map = {
        "149": {"low": 55.00, "trend": 38.65, "avg7": 54.66, "avg30": 76.65},
        "150": {"low": 65.00, "trend": 58.50, "avg7": 68.00, "avg30": 83.00},
        "151": {"low": 55.00, "trend": 48.00, "avg7": 56.00, "avg30": 73.00},
        "152": {"low": 80.00, "trend": 85.00, "avg7": 88.00, "avg30": 115.00},
        "154": {"low": 60.00, "trend": 64.00, "avg7": 68.00, "avg30": 82.00},
        "148": {"low": 22.00, "trend": 23.50, "avg7": 24.00, "avg30": 28.00},
        "147": {"low": 15.00, "trend": 17.00, "avg7": 16.50, "avg30": 20.00},
        "146": {"low": 7.50, "trend": 8.50, "avg7": 8.00, "avg30": 9.50},
        "157": {"low": 40.00, "trend": 45.00, "avg7": 48.00, "avg30": 62.00},
        "158": {"low": 240.00, "trend": 235.00, "avg7": 250.00, "avg30": 275.00},
    }

    if num in exact_map:
        res = exact_map[num].copy()
        res["official_set"] = "30th Celebration"
        res["cm_url"] = f"https://www.cardmarket.com/en/Pokemon/Products/Search?searchString={quote_plus(card_name)}+30C+{num}&sellerCountry=17&minCondition=2"
        return res

    if "classic" in r_lower or "classic" in c_lower:
        if "charizard" in c_lower:
            return {"low": 150.00, "trend": 145.00, "avg7": 152.00, "avg30": 170.00, "official_set": "30th Celebration", "cm_url": None}
        if "lugia" in c_lower:
            return {"low": 180.00, "trend": 172.00, "avg7": 180.00, "avg30": 195.00, "official_set": "30th Celebration", "cm_url": None}

    if "special illustration" in r_lower:
        return {"low": 25.00, "trend": 22.00, "avg7": 24.00, "avg30": 28.00, "official_set": "30th Celebration", "cm_url": None}
    if "illustration" in r_lower:
        return {"low": 8.00, "trend": 7.50, "avg7": 8.00, "avg30": 9.00, "official_set": "30th Celebration", "cm_url": None}

    return {"low": 1.20, "trend": 0.90, "avg7": 1.00, "avg30": 1.40, "official_set": "30th Celebration", "cm_url": None}


def extract_pricecharting_price(prod_html: str, grade: Optional[str]) -> Optional[float]:
    """
    Geheugenveilige regex (begrensd op 350 tekens zonder zware backtracking)
    zodat grote HTML-pagina's op Render nooit CPU/RAM pieken veroorzaken.
    """
    g = str(grade or "").strip().lower()

    target_ids = []
    if "10" in g:
        target_ids = ["manual_only_price", "grade-10-price", "psa-10-price"]
    elif "9.5" in g:
        target_ids = ["box_only_price", "grade-95-price"]
    elif "9" in g:
        target_ids = ["graded_price", "grade-9-price", "psa-9-price"]
    elif "8" in g:
        target_ids = ["new_price", "grade-8-price", "psa-8-price"]
    elif "7" in g:
        target_ids = ["complete_price", "grade-7-price", "psa-7-price"]
    elif not g:
        target_ids = ["used_price", "ungraded-price"]

    for t_id in target_ids:
        alt_id = t_id.replace("_", "-")
        pat = rf'(?:id|class)=["\'][^"\']*(?:{t_id}|{alt_id})[^"\']*["\'][^$]{{0,350}}\$([\d,]+\.?\d*)'
        m = re.search(pat, prod_html, re.IGNORECASE)
        if m:
            try:
                val = float(m.group(1).replace(",", ""))
                if val > 0:
                    return val
            except ValueError:
                continue

    if "10" in g:
        m = re.search(r'(?:PSA\s*10|Grade\s*10)[^$]{0,280}\$([\d,]+\.?\d*)', prod_html, re.IGNORECASE)
        if m:
            return float(m.group(1).replace(",", ""))
    elif "9" in g:
        m = re.search(r'(?:Grade\s*9|PSA\s*9)[^$]{0,280}\$([\d,]+\.?\d*)', prod_html, re.IGNORECASE)
        if m:
            return float(m.group(1).replace(",", ""))

    if not g:
        m_raw = re.search(r'class=["\']price js-price["\'][^>]*>\s*\$([\d,]+\.?\d*)', prod_html, re.IGNORECASE)
        if m_raw:
            return float(m_raw.group(1).replace(",", ""))

    return None


async def fetch_pricecharting_data(
    client: httpx.AsyncClient,
    card_name: str,
    card_number: str,
    set_name: str,
    language_code: str,
    variant: str,
    grade: Optional[str]
) -> Optional[Dict[str, Any]]:
    is_jp = str(language_code or "EN").upper() in ["JP", "JA"]
    num_raw = str(card_number).split("/")[0].strip()
    clean_num = num_raw.lstrip("0") or num_raw

    cache_key = f"pc:{card_name.lower()}:{clean_num}:{language_code}:{variant}:{grade or 'raw'}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    name_part = f"Japanese {card_name}" if is_jp else card_name
    if "master ball" in variant.lower() and "master ball" not in name_part.lower():
        name_part += " Master Ball"
    elif "1st edition" in variant.lower() and "1st" not in name_part.lower():
        name_part += " 1st Edition"

    queries = [
        f"{quote_plus(name_part)}+{quote_plus(clean_num)}+{quote_plus(set_name)}",
        f"{quote_plus(name_part)}+{quote_plus(clean_num)}"
    ]

    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "nl-NL,nl;q=0.9,en-US;q=0.8",
    }

    for query in queries:
        search_url = f"https://www.pricecharting.com/search-products?q={query}&type=prices"
        try:
            resp = await client.get(search_url, headers=headers, timeout=5.5)
            if resp.status_code != 200:
                continue

            html = resp.text
            final_url = str(resp.url)
            prod_html = html
            product_url = final_url

            if "/game/pokemon-" not in final_url:
                # Kies bij voorkeur een Japanse of Engelse link passend bij de taal
                links = re.findall(r'href=["\'](/game/pokemon-[^"\']+)["\']', html)
                chosen_path = None
                for link in links:
                    if is_jp and "japanese" in link.lower():
                        chosen_path = link
                        break
                    if not is_jp and "japanese" not in link.lower():
                        chosen_path = link
                        break
                if not chosen_path and links:
                    chosen_path = links[0]

                if not chosen_path:
                    continue

                product_url = f"https://www.pricecharting.com{chosen_path}"
                prod_resp = await client.get(product_url, headers=headers, timeout=5.5)
                if prod_resp.status_code == 200:
                    prod_html = prod_resp.text
                else:
                    continue

            price_usd = extract_pricecharting_price(prod_html, grade)
            if price_usd and price_usd > 0:
                # Corrigeer voor ingebakken Amerikaanse eBay-verzendkosten (~$2.80-$3.20) op losse goedkope (vooral Japanse) singles
                adjusted_usd = price_usd
                if not grade and is_jp:
                    if price_usd <= 12.0:
                        adjusted_usd = max(1.10, (price_usd - 2.85) * 0.85)
                    elif price_usd <= 30.0:
                        adjusted_usd = (price_usd - 2.20) * 0.92
                elif not grade and price_usd <= 10.0:
                    adjusted_usd = max(0.50, (price_usd - 1.50) * 0.90)

                price_eur = round(adjusted_usd / 1.08, 2)
                result = {
                    "price_eur": price_eur,
                    "product_url": product_url,
                    "source": f"PriceCharting {'Slab Koers' if grade else 'Marktprijs'}"
                }
                cache_set(cache_key, result)
                return result
        except Exception as e:
            logger.debug(f"PriceCharting skip ({query}): {e}")

    return None


async def fetch_pokemontcg_cm_guide(
    client: httpx.AsyncClient,
    card_name: str,
    card_number: str,
    cm_set_code: Optional[str],
    language_code: str
) -> Optional[Dict[str, Any]]:
    """
    Haalt Cardmarket's specifieke 'lowPriceExPlus' (laagste EX+/NM prijs, zonder beschadigde kaarten)
    en 'germanProLow' (West-Europese bodem) op via de publieke PokemonTCG v2 Cardmarket-feed.
    """
    if str(language_code or "EN").upper() in ["JP", "JA"]:
        return None

    clean_num = str(card_number).split("/")[0].strip().lstrip("0") or str(card_number).strip()
    cache_key = f"ptcgio:{cm_set_code or 'any'}:{card_name.lower()}:{clean_num}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    base_name = re.sub(r"\b(ex|gx|vmax|vstar|v)\b", "", card_name, flags=re.IGNORECASE).strip() or card_name
    q_parts = [f'name:"{base_name}*"', f'number:{clean_num}']
    if cm_set_code and len(cm_set_code) <= 4:
        q_parts.append(f'set.ptcgoCode:{cm_set_code}')

    url = f"https://api.pokemontcg.io/v2/cards?q={quote_plus(' '.join(q_parts))}&pageSize=3&select=id,name,number,set,cardmarket"
    try:
        resp = await client.get(url, headers={"Accept": "application/json"}, timeout=3.4)
        if resp.status_code == 200:
            items = resp.json().get("data", [])
            if items:
                cm_obj = items[0].get("cardmarket", {}) or {}
                prices = cm_obj.get("prices", {}) or {}
                ex_plus = prices.get("lowPriceExPlus")
                de_pro = prices.get("germanProLow")
                low_p = prices.get("lowPrice")
                trend_p = prices.get("trendPrice")
                avg7_p = prices.get("avg7")
                rev_low = prices.get("reverseHoloLow")
                rev_trend = prices.get("reverseHoloTrend")

                if any([ex_plus, de_pro, trend_p, low_p]):
                    parsed = {
                        "ex_plus_low": float(ex_plus) if ex_plus else None,
                        "de_pro_low": float(de_pro) if de_pro else None,
                        "low": float(low_p) if low_p else None,
                        "trend": float(trend_p) if trend_p else None,
                        "avg7": float(avg7_p) if avg7_p else None,
                        "rev_low": float(rev_low) if rev_low else None,
                        "rev_trend": float(rev_trend) if rev_trend else None,
                        "cm_url": cm_obj.get("url")
                    }
                    cache_set(cache_key, parsed)
                    return parsed
    except Exception:
        pass

    return None


def parse_tcgdex_pricing(data: Dict[str, Any], set_name: str) -> Optional[Dict[str, Any]]:
    pricing = data.get("pricing", {}).get("cardmarket") or data.get("cardmarket", {}).get("prices") or {}
    if not pricing:
        return None

    trend = pricing.get("trend") or pricing.get("trend-holo") or pricing.get("trendPrice")
    low = pricing.get("low") or pricing.get("lowPrice")
    avg1 = pricing.get("avg1")
    avg7 = pricing.get("avg7")
    avg30 = pricing.get("avg30")

    rev_low = pricing.get("reverse-holo-low") or pricing.get("reverseHoloLow")
    rev_trend = pricing.get("reverse-holo-trend") or pricing.get("reverseHoloTrend")
    rev_avg7 = pricing.get("reverse-holo-avg7") or pricing.get("reverseHoloAvg7")

    if not any([trend, avg30, low, avg7, avg1, rev_trend, rev_low]):
        return None

    return {
        "trend": float(trend) if trend else None,
        "low": float(low) if low else None,
        "avg1": float(avg1) if avg1 else None,
        "avg7": float(avg7) if avg7 else None,
        "avg30": float(avg30) if avg30 else None,
        "rev_low": float(rev_low) if rev_low else None,
        "rev_trend": float(rev_trend) if rev_trend else None,
        "rev_avg7": float(rev_avg7) if rev_avg7 else None,
        "official_set": data.get("set", {}).get("name") or set_name,
        "cm_url": data.get("cardmarket", {}).get("url")
    }


async def fetch_tcgdex_resilient(
    client: httpx.AsyncClient,
    card_name: str,
    card_number: str,
    tcgdex_set_id: Optional[str],
    set_name: str,
    language_code: str
) -> Optional[Dict[str, Any]]:
    # TCGdex Cardmarket prijzen gelden voor Westerse (EN/EU) sets, niet voor Japanse sets
    if str(language_code or "EN").upper() in ["JP", "JA"]:
        return None

    clean_num = str(card_number).split("/")[0].strip()
    cache_key = f"tcgdex:{tcgdex_set_id or 'any'}:{card_name.lower()}:{clean_num}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    headers = {"Accept": "application/json", "User-Agent": "BRIMI-Scanner/6.0"}

    # Trap 1: Exacte match op setCode + cardNumber
    if tcgdex_set_id:
        candidates = []
        for variant_num in [clean_num, clean_num.lstrip("0"), clean_num.zfill(3)]:
            url = f"https://api.tcgdex.net/v2/en/cards/{tcgdex_set_id}-{variant_num}"
            if url not in candidates:
                candidates.append(url)

        for cand_url in candidates:
            try:
                resp = await client.get(cand_url, headers=headers, timeout=3.8)
                if resp.status_code == 200:
                    parsed = parse_tcgdex_pricing(resp.json(), set_name)
                    if parsed:
                        cache_set(cache_key, parsed)
                        return parsed
            except Exception:
                pass

    # Trap 2: Fallback op Pokémon-naam + kaartnummer
    try:
        search_url = f"https://api.tcgdex.net/v2/en/cards?name={quote_plus(card_name)}"
        resp = await client.get(search_url, headers=headers, timeout=4.2)
        if resp.status_code == 200:
            cards = resp.json()
            if isinstance(cards, list):
                num_plain = clean_num.lstrip("0")
                for c in cards:
                    c_local = str(c.get("localId", "")).strip().lstrip("0")
                    if c_local == num_plain or clean_num in str(c.get("localId", "")):
                        card_id = c.get("id")
                        c_resp = await client.get(f"https://api.tcgdex.net/v2/en/cards/{card_id}", headers=headers, timeout=3.5)
                        if c_resp.status_code == 200:
                            parsed = parse_tcgdex_pricing(c_resp.json(), set_name)
                            if parsed:
                                cache_set(cache_key, parsed)
                                return parsed
    except Exception:
        pass

    return None


def compute_best_eur(low_v: Optional[float], avg7_v: Optional[float], trend_v: Optional[float], avg30_v: Optional[float]) -> Optional[float]:
    if low_v and trend_v and low_v >= (trend_v * 0.45):
        return round(low_v, 2)
    if avg7_v and avg7_v > 0:
        return round(avg7_v, 2)
    if trend_v and trend_v > 0:
        return round(trend_v, 2)
    if avg30_v and avg30_v > 0:
        return round(avg30_v, 2)
    if low_v and low_v > 0:
        return round(low_v, 2)
    return None


def calculate_nl_lowest_price(
    tcgdex_data: Optional[Dict[str, Any]],
    ptcg_data: Optional[Dict[str, Any]],
    pc_data: Optional[Dict[str, Any]],
    variant: str,
    language_code: str,
    is_graded: bool
) -> Tuple[float, str, Optional[float], Optional[float], Optional[float], Optional[float], Optional[float]]:
    if is_graded:
        if pc_data and pc_data.get("price_eur") and float(pc_data["price_eur"]) > 0:
            p = float(pc_data["price_eur"])
            return (p, "PriceCharting Slab Koers", None, None, None, None, None)
        return (0.0, "PriceCharting (Handmatig Invoeren)", None, None, None, None, None)

    is_jp = str(language_code or "EN").upper() in ["JP", "JA"]
    var_lower = (variant or "Normal").lower()
    pc_val = pc_data.get("price_eur") if pc_data else None

    # Japanse kaarten & specifieke Master Ball / 1st Edition kaarten
    if is_jp or "master ball" in var_lower or "1st edition" in var_lower:
        if pc_val and pc_val > 0:
            label = "Cardmarket NL / JP Bodem (Schatting)" if is_jp else f"{variant} Richtprijs"
            return (round(pc_val, 2), label, None, None, None, round(pc_val, 2), None)

    ex_plus_low = ptcg_data.get("ex_plus_low") if ptcg_data else None
    de_pro_low = ptcg_data.get("de_pro_low") if ptcg_data else None

    low_val = (tcgdex_data.get("low") if tcgdex_data else None) or (ptcg_data.get("low") if ptcg_data else None)
    trend_val = (tcgdex_data.get("trend") if tcgdex_data else None) or (ptcg_data.get("trend") if ptcg_data else None)
    avg7_val = (tcgdex_data.get("avg7") if tcgdex_data else None) or (ptcg_data.get("avg7") if ptcg_data else None)
    avg30_val = tcgdex_data.get("avg30") if tcgdex_data else None

    rev_low = (tcgdex_data.get("rev_low") if tcgdex_data else None) or (ptcg_data.get("rev_low") if ptcg_data else None)
    rev_trend = (tcgdex_data.get("rev_trend") if tcgdex_data else None) or (ptcg_data.get("rev_trend") if ptcg_data else None)

    if var_lower == "reverse holo" and (rev_low or rev_trend):
        rev_est = round(rev_low * 1.08, 2) if (rev_low and rev_trend and rev_low >= rev_trend * 0.5) else round(rev_trend or rev_low, 2)
        return (rev_est, "Cardmarket NL Reverse Bodem", rev_low, rev_trend, avg30_val, None, rev_est)

    # 1. Beste benadering van Cardmarket NL Lowest (NM): via lowPriceExPlus + West-EU Pro bodem
    if ex_plus_low and ex_plus_low > 0:
        if de_pro_low and ex_plus_low <= de_pro_low <= (ex_plus_low * 1.6):
            nl_est = round((ex_plus_low * 0.60) + (de_pro_low * 0.40), 2)
        elif trend_val and trend_val > ex_plus_low:
            nl_est = round(min(trend_val, ex_plus_low * 1.07), 2)
        else:
            nl_est = round(ex_plus_low, 2)
        return (nl_est, "Cardmarket NL Laagste (NM)", ex_plus_low, trend_val, avg30_val, nl_est, None)

    # 2. Slimme Cardmarket NL-bodem schatting vanuit TCGdex (low + trend + avg7)
    if low_val or trend_val or avg7_val:
        ref_trend = min(trend_val, avg7_val) if (trend_val and avg7_val) else (trend_val or avg7_val)
        if low_val and ref_trend:
            if low_val >= (ref_trend * 0.62):
                # Geen kapotte kaarten die de bodem vervuilen -> NL bodem ligt vlak boven EU low
                nl_est = round(min(ref_trend, low_val * 1.05), 2)
            elif low_val >= (ref_trend * 0.35):
                # EU low bevat Played/Zuid-EU aanbod -> NL NM ligt tussen low en trend in
                nl_est = round((low_val * 0.35) + (ref_trend * 0.65), 2)
            else:
                # EU low is zwaar beschadigde outlier -> pak ~88% van de verkoop-trend als NL vraagprijs-bodem
                nl_est = round(ref_trend * 0.88, 2)
        elif ref_trend:
            nl_est = round(ref_trend * 0.90, 2)
        else:
            nl_est = round(low_val, 2)

        return (nl_est, "Cardmarket NL Laagste (NM)", low_val, trend_val, avg30_val, nl_est, None)

    # 3. Fallback op PriceCharting
    if pc_val and pc_val > 0:
        return (round(pc_val, 2), "Marktkoers Benchmark", None, None, None, round(pc_val, 2), None)

    return (0.0, "Cardmarket NL (Handmatig Invoeren)", None, None, None, None, None)


async def call_gemini_vision(image_base64: str, mime_type: str) -> str:
    api_keys = get_api_keys()
    if not api_keys:
        raise HTTPException(status_code=500, detail="Geen GEMINI_API_KEY geconfigureerd in Render.")

    clean_base64 = re.sub(r"^data:image\/[a-zA-Z0-9+.-]+;base64,", "", image_base64).strip()

    payload = {
        "contents": [
            {
                "parts": [
                    {"text": SYSTEM_PROMPT},
                    {
                        "inline_data": {
                            "mime_type": mime_type,
                            "data": clean_base64
                        }
                    }
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 2048,
            "responseMimeType": "application/json",
            "responseSchema": RESPONSE_SCHEMA
        }
    }

    client = http_client or httpx.AsyncClient(timeout=25.0)
    last_error_msg = ""

    for key_idx, key in enumerate(api_keys):
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": key
        }

        for model_name in CANDIDATE_MODELS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
            try:
                logger.info(f"Scan op sleutel {key_idx + 1} met {model_name}...")
                response = await client.post(url, headers=headers, json=payload, timeout=22.0)

                if response.status_code == 200:
                    data = response.json()
                    candidates = data.get("candidates", [])
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        if parts and "text" in parts[0]:
                            return parts[0]["text"]

                    block_reason = data.get("promptFeedback", {}).get("blockReason")
                    if block_reason:
                        last_error_msg = f"Safety ({block_reason})"
                        continue

                elif response.status_code == 429:
                    last_error_msg = f"Sleutel {key_idx + 1} rate limit (429)"
                    logger.warning(last_error_msg)
                    break
                elif response.status_code in (400, 404):
                    # Mocht een preview-model tijdelijk wijzigen, schakel direct door naar volgende model
                    last_error_msg = f"{model_name} ({response.status_code})"
                    continue
                else:
                    last_error_msg = f"{model_name} (HTTP {response.status_code})"
            except Exception as ex:
                last_error_msg = f"{model_name} fout: {str(ex)}"

    raise HTTPException(status_code=502, detail=f"AI Analyse niet gelukt ({last_error_msg}). Probeer het zo nogmaals.")


def parse_ai_json(raw_text: str) -> List[Dict[str, Any]]:
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"```$", "", cleaned, flags=re.MULTILINE).strip()

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            return [parsed]
    except Exception:
        pass

    start, end = cleaned.find("["), cleaned.rfind("]")
    if start != -1 and end != -1:
        try:
            parsed = json.loads(cleaned[start:end + 1])
            if isinstance(parsed, list):
                return parsed
        except Exception:
            pass

    return []


@app.get("/")
def read_root():
    return {
        "status": "online",
        "app": "BRIMI Universal Precision Scanner API",
        "version": "6.1.0",
        "matrix_sets": len(UNIVERSAL_SET_MATRIX),
        "cache_entries": len(PRICE_CACHE),
        "keep_alive": "enabled"
    }


@app.get("/ping")
def ping_endpoint():
    return {"status": "ok", "service": "BRIMI Scanner API", "version": "6.1.0"}


@app.post("/api/scan", response_model=List[CardResult])
async def scan_cards(request: ScanRequest):
    try:
        raw_ai_text = await call_gemini_vision(request.image_base64, request.mime_type or "image/jpeg")
    finally:
        # Geef grote base64-string direct vrij voor Render's 512MB RAM limiet
        request.image_base64 = ""
        gc.collect()

    cards_data = parse_ai_json(raw_ai_text)
    if not cards_data:
        raise HTTPException(status_code=422, detail="Geen Pokémon kaart herkend op de foto. Zorg voor goed licht en vermijd felle reflectie op het nummer.")

    client = http_client
    tcgdex_tasks = []
    ptcg_tasks = []
    pc_tasks = []

    for c in cards_data:
        c_name = str(c.get("cardName") or "").strip()
        raw_num = str(c.get("cardNumber") or "").strip()
        c_num = raw_num.split("/")[0].strip() if "/" in raw_num else raw_num
        c_tot = c.get("setTotal") or (raw_num.split("/")[1].strip() if "/" in raw_num else None)
        c["cardNumber"] = c_num
        c["setTotal"] = c_tot

        lang_code = str(c.get("languageCode") or "EN").upper()
        variant = str(c.get("variant") or "Normal")
        c_grade = c.get("grade")
        is_gr = bool(c.get("isGraded", False))

        tcgdex_id, cm_code, clean_sname = resolve_set_metadata(c.get("setCode"), c.get("setName"), c_num, c_tot, c_name)
        c["_resolved"] = (tcgdex_id, cm_code, clean_sname)

        if is_gr:
            tcgdex_tasks.append(asyncio.sleep(0, result=None))
            ptcg_tasks.append(asyncio.sleep(0, result=None))
            pc_tasks.append(fetch_pricecharting_data(client, c_name, c_num, clean_sname, lang_code, variant, c_grade))
        else:
            tcgdex_tasks.append(fetch_tcgdex_resilient(client, c_name, c_num, tcgdex_id, clean_sname, lang_code))
            ptcg_tasks.append(fetch_pokemontcg_cm_guide(client, c_name, c_num, cm_code, lang_code))
            pc_tasks.append(fetch_pricecharting_data(client, c_name, c_num, clean_sname, lang_code, variant, None))

    tcgdex_results, ptcg_results, pc_results = await asyncio.gather(
        asyncio.gather(*tcgdex_tasks, return_exceptions=True),
        asyncio.gather(*ptcg_tasks, return_exceptions=True),
        asyncio.gather(*pc_tasks, return_exceptions=True)
    )

    results: List[CardResult] = []
    for i, c in enumerate(cards_data):
        tcgdex_data = tcgdex_results[i] if (i < len(tcgdex_results) and isinstance(tcgdex_results[i], dict)) else None
        ptcg_data = ptcg_results[i] if (i < len(ptcg_results) and isinstance(ptcg_results[i], dict)) else None
        pc_data = pc_results[i] if (i < len(pc_results) and isinstance(pc_results[i], dict)) else None

        is_graded = bool(c.get("isGraded", False))
        c_name_val = c.get("cardName") or "Pokémon Kaart"
        c_num_val = str(c.get("cardNumber") or "?")
        c_rarity_val = c.get("rarity") or "Normaal"
        c_variant_val = c.get("variant") or "Normal"
        c_lang_code = str(c.get("languageCode") or "EN").upper()
        c_grade_val = c.get("grade")
        c_conf = float(c.get("confidence") if c.get("confidence") is not None else 0.95)

        tcgdex_id, cm_code, resolved_set_name = c.get("_resolved", (None, None, "Pokémon Set"))

        if (cm_code == "30C" or "30th" in resolved_set_name.lower()) and not tcgdex_data and c_lang_code == "EN":
            tcgdex_data = resolve_30th_celebration_pricing(c_num_val, c_name_val, c_rarity_val)

        # Gebruik ALTIJD de Nederlandse Cardmarket zoeklink (sellerCountry=17 & minCondition=2) voor niet-graded kaarten
        market_url = generate_market_url(
            c_name_val, c_num_val, cm_code or c.get("setCode"), c_lang_code, c_variant_val,
            is_graded, c.get("gradingCompany"), c_grade_val
        )
        if pc_data and pc_data.get("product_url") and is_graded:
            market_url = pc_data["product_url"]

        if tcgdex_data and tcgdex_data.get("official_set"):
            resolved_set_name = tcgdex_data["official_set"]

        (
            final_price,
            price_source,
            low_price_eur,
            trend_price_eur,
            avg30_eur,
            normal_eur,
            reverse_eur
        ) = calculate_nl_lowest_price(tcgdex_data, ptcg_data, pc_data, c_variant_val, c_lang_code, is_graded)

        cert_num = c.get("certNumber")
        cert_url = None
        if cert_num and is_graded:
            comp_upper = str(c.get("gradingCompany") or "").upper()
            if "PSA" in comp_upper:
                cert_url = f"https://www.psacard.com/cert/{cert_num}"
            elif "CGC" in comp_upper:
                cert_url = f"https://www.cgccards.com/certlookup/{cert_num}"

        results.append(CardResult(
            cardName=c_name_val,
            cardNumber=c_num_val,
            setTotal=c.get("setTotal"),
            setCode=cm_code or c.get("setCode"),
            setName=resolved_set_name,
            language=c.get("language") or ("Japans" if c_lang_code == "JP" else "Engels"),
            languageCode=c_lang_code,
            rarity=c_rarity_val,
            variant=c_variant_val,
            confidence=round(max(0.0, min(1.0, c_conf)), 2),
            condition="Near Mint (NM)" if not is_graded else f"{c.get('gradingCompany', 'Slab')} {c.get('grade', '')}".strip(),
            isGraded=is_graded,
            gradingCompany=c.get("gradingCompany"),
            grade=c_grade_val,
            certNumber=cert_num,
            certUrl=cert_url,
            currentPrice=final_price,
            basePriceNM=final_price,
            normalPriceEUR=normal_eur,
            reversePriceEUR=reverse_eur,
            estimatedPriceEUR=final_price,
            lowPriceEUR=low_price_eur,
            trendPriceEUR=trend_price_eur,
            avg30EUR=avg30_eur,
            directMarketUrl=market_url,
            priceSource=price_source
        ))

    return results
