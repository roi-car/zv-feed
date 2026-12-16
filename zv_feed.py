"""
Zadig & Voltaire Israel - Product Feed Generator
=================================================
Scrapes the Z&V Israel website and produces a Meta-compatible
(also Google Merchant Center-compatible) product feed in XML format.

Usage:
    python zv_feed.py                  # full crawl, outputs feed.xml
    python zv_feed.py --limit 20       # only process 20 products (for testing)
    python zv_feed.py --urls urls.txt  # use a pre-built list of product URLs

Output:
    feed.xml - upload to Meta Commerce Manager / Google Merchant Center
              as a scheduled feed URL.
"""

import argparse
import html as html_lib
import logging
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urljoin, urlparse, unquote
from xml.sax.saxutils import escape as xml_escape

import requests
from bs4 import BeautifulSoup

from sitemap_writer import write_sitemap
from gmc_supplemental import write_supplemental_tsv
import image_mirror

# =============================================================================
# CONFIGURATION
# =============================================================================

BASE_URL = "https://www.zadigetvoltaire.co.il"
CDN_BASE = "https://cdnphotos.fastmag.fr/photos/27539"
BRAND = "ZADIG&VOLTAIRE"
CURRENCY = "ILS"
LANG = "en"

# Top-level umbrella categories — these collectively cover the catalog.
# The site doesn't have a /women/ landing page; women's clothing lives under
# /ready+to+wear/ instead. /zadig+days/ catches the sale section; /new+arrivals/
# catches recent additions. Dedup happens by SKU later so overlap doesn't matter.
SEED_CATEGORIES = [
    "/en/product/ready+to+wear/",   # women's clothing
    "/en/product/men/",              # men's clothing
    "/en/product/bags/",             # all bags
    "/en/product/accessories/",      # shoes, jewelry, etc.
    "/en/product/new+arrivals/",     # new items across all categories
    "/en/product/zadig+days/",       # current sale
    "/en/product/sales/",            # standing sale section
]

# How many image variants to probe per product (1..MAX_IMAGES_PER_PRODUCT).
# Fastmag stores images at numbered paths. Most products have 2-5; some have more.
MAX_IMAGES_PER_PRODUCT = 8

# Politeness — delay between requests, max concurrent workers.
REQUEST_DELAY_SECONDS = 0.3
MAX_WORKERS = 4

USER_AGENT = (
    "ZV-Feed-Generator/1.0 "
    "(contact: digital@zadigetvoltaire.co.il)"
)

REQUEST_TIMEOUT = 20

# =============================================================================
# LOGGING
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("zv-feed")


# =============================================================================
# HTTP SESSION
# =============================================================================

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept-Language": "en-US,en;q=0.9,he;q=0.8",
    })
    return s


# =============================================================================
# GOOGLE PRODUCT CATEGORY INFERENCE
# =============================================================================
# Rules derived from manual category assignments. We use a two-stage approach:
# 1. Leaf category match (most reliable) — e.g. "Clutches" -> 5841
# 2. Title keyword match (fallback for ambiguous leaves like "Ceremony Collection")
# When neither matches, we leave the field empty rather than guess wrong —
# Meta does not require this field and a missing value is safer than a wrong one.

# Stage 0: HIGH-CONFIDENCE title overrides — checked BEFORE leaf matching.
# These identify the product so definitively that even when the site categorizes
# them under a broader/wrong leaf (e.g. wallets sold in "Last Chance > Bags"
# or "Bags > Our Lines > Shopper"), the title wins.
# Keep this list SHORT and CONSERVATIVE — only words that unambiguously mean
# one product type.
GPC_TITLE_OVERRIDES = [
    ("card holder", 2668),
    ("cardholder", 2668),
    ("card case", 2668),
    ("card wallet", 2668),
    ("pass card", 2668),   # "ZV PASS CARD HOLDER"
    ("wallet", 2668),      # catches MINI ZV WALLET, SUNNY WALLET, etc.
    # Shorts are shelved under "Pants & Jeans", whose leaf maps to 204 Pants.
    # 207 = Apparel & Accessories > Clothing > Shorts
    (" shorts ", 207),
]


# Stage 1: leaf-category -> GPC code. Keys are lowercased product_type leaves.
# All codes verified against Google's official taxonomy
# (https://www.google.com/basepages/producttype/taxonomy-with-ids.en-US.txt).
# When uncertain, we leave the field empty and let Google auto-categorize
# rather than guess wrong.
GPC_BY_LEAF = {
    # Handbags - 3032 = Apparel & Accessories > Handbags, Wallets & Cases > Handbags
    "bags": 3032, "handbags": 3032, "shoulder bags": 3032, "clutches": 3032,
    "mini bags": 3032, "shopper": 3032, "tote bags": 3032, "crossbody bags": 3032,
    # Wallets - 2668 = Apparel & Accessories > Handbags, Wallets & Cases > Wallets & Money Clips
    "wallets & purses": 2668, "wallets": 2668, "card holders": 2668,
    "card wallets": 2668, "small leather goods": 2668,
    # Card cases - 2668 (grouped with wallets, since Z&V card cases are fashion
    # small leather goods, not workplace pass holders). Was previously 6170.
    "card cases": 2668, "pass holders": 2668,
    # Bag accessories - 6552 = Apparel & Accessories > Handbag & Wallet Accessories (parent)
    "shoulder straps": 6552, "bag accessories": 6552,
    # Shoes - 187 = Apparel & Accessories > Shoes
    "shoes": 187, "sneakers": 187, "boots": 187, "trainers": 187,
    "sandals": 187, "mules": 187,
    # Jewelry - 188 = Apparel & Accessories > Jewelry (parent for charms/general)
    "jewelry": 188,
    # Watches - 201 = Apparel & Accessories > Jewelry > Watches
    "watches": 201,
    # Belts - 169 = Apparel & Accessories > Clothing Accessories > Belts
    "belts": 169,
    # Hats - 173 = Apparel & Accessories > Clothing Accessories > Hats
    "hats & caps": 173, "hats": 173, "caps": 173,
    # Scarves - 177 = Apparel & Accessories > Clothing Accessories > Scarves & Shawls
    "scarves": 177, "scarves & shawls": 177,
    # Hair accessories - 171 = Apparel & Accessories > Clothing Accessories > Hair Accessories
    "hair accessories": 171,
    # Shirts & Tops - 212 = Apparel & Accessories > Clothing > Shirts & Tops
    "shirts & tops": 212, "shirts": 212, "tops": 212,
    "t-shirts": 212, "blouses": 212, "tank tops": 212,
    "tunics": 212, "sweatshirts": 212, "hoodies": 212,
    # Pants - 204 = Apparel & Accessories > Clothing > Pants
    "pants & jeans": 204, "pants": 204, "jeans": 204, "trousers": 204,
    # Skirts - 1581 = Apparel & Accessories > Clothing > Skirts
    "skirts": 1581,
    # Shorts - 207 = Apparel & Accessories > Clothing > Shorts
    "shorts": 207,
    # Sweaters/cardigans/jumpers - 212 = Shirts & Tops (Google groups knitwear here;
    # no dedicated sweater code exists in current taxonomy). More specific and better
    # for search than the generic 1604 Clothing parent.
    "sweaters & cardigans": 212, "sweaters": 212,
    "cardigans": 212, "knitwear": 212,
    # Outerwear - 5598 = Apparel & Accessories > Clothing > Outerwear > Coats & Jackets
    "coats & jackets": 5598, "jackets": 5598, "coats": 5598, "outerwear": 5598,
    # Fragrance - 479 = Health & Beauty > Personal Care > Cosmetics > Perfume & Cologne
    "fragrance": 479, "fragrances": 479, "perfumes": 479,
}

# Stage 2: title keyword -> GPC code. Order matters — more specific first
# (e.g. "tank top" before "top", "card holder" before "card").
# Same verified-codes principle. Edge categories with unclear taxonomy mapping
# are intentionally omitted so Google's auto-classifier takes over.
GPC_BY_KEYWORD = [
    # --- Multi-word product types (must come before single-word fragments) ---
    ("card holder", 2668), ("cardholder", 2668),
    ("card case", 2668), ("card wallet", 2668),
    ("tank top", 212), ("t-shirt", 212), ("t shirt", 212),
    # --- Specific accessories ---
    ("watch", 201),
    ("scarf", 177), ("bandana", 177),
    ("keyring", 175), ("keychain", 175),
    ("perfume", 479), ("parfum", 479), ("eau de", 479),
    ("belt", 169),
    ("new era", 173), ("bob ", 173), (" cap", 173), ("hat", 173),
    # --- Jewelry (specific child categories) ---
    ("bracelet", 191), ("necklace", 196), ("earring", 194),
    ("choker", 196), ("ring", 200), ("charm", 192),
    # --- Footwear ---
    ("trainer", 187), ("sneaker", 187), ("boot", 187),
    ("mule", 187), ("sandal", 187),
    # --- Clothing (specific items before generic) ---
    ("dress", 2271), ("tomboy", 2271),
    ("skirt", 1581), ("short", 207),
    ("jeans", 204), ("pant", 204), ("trouser", 204),
    # "waistcoat" before "coat" (substring conflict)
    ("waistcoat", 1831),  # 1831 = Outerwear > Vests
    ("blazer", 5598), ("jacket", 5598), ("jackt", 5598), ("coat", 5598),
    ("cardigan", 212), ("sweater", 212), ("knit", 212),
    ("jumper", 212), ("vest", 1831),
    ("hoodie", 212), ("sweatshirt", 212), ("blouse", 212),
    ("tunic", 212), ("camisole", 212), ("polo", 212),
    ("shirt", 212), ("tee", 212),
    # --- Bag-specific types (must come before "bag") ---
    ("wallet", 2668), ("purse", 2668),
    ("strap", 6552),
    ("backpack", 3032), ("clutch", 3032), ("tote", 3032),
    ("crossbody", 3032), ("pouch", 3032),
    # --- Generic bag/top last ---
    ("bag", 3032), ("top", 212),
]


def _read_override_csv(path: str, value_col: str) -> dict:
    """Read an id -> value override CSV. Missing file = no overrides.

    Lines starting with # and blank lines are skipped BEFORE csv parsing.
    (Previously the comment block at the top of gpc_overrides.csv became the
    csv header row, so no GPC override could ever load.)
    Values may contain commas; quote them in the CSV ("like, this").
    """
    import csv
    import os
    if not os.path.exists(path):
        return {}
    out = {}
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            lines = [ln for ln in f if ln.strip() and not ln.lstrip().startswith("#")]
        for row in csv.DictReader(lines):
            pid = (row.get("id") or "").strip()
            val = (row.get(value_col) or "").strip()
            if pid and val:
                out[pid] = val
    except Exception as e:
        log.warning(f"  could not load {path}: {e}")
    return out


def load_gpc_overrides(path: str = "gpc_overrides.csv") -> dict:
    """Manual GPC overrides (id, google_product_category), applied after inference.

    Format:
        id,google_product_category
        LWBA00001_ROAD,5841
    """
    overrides = {}
    for pid, gpc in _read_override_csv(path, "google_product_category").items():
        try:
            overrides[pid] = int(gpc)
        except ValueError:
            log.warning(f"  override skipped (non-integer GPC): {pid}={gpc}")
    if overrides:
        log.info(f"loaded {len(overrides)} GPC overrides from {path}")
    return overrides


def load_description_overrides(path: str = "description_overrides.csv") -> dict:
    """Manual descriptions (id, description) for products the site gives no
    usable description for. An override always wins over the scraped text.

    Format:
        id,description
        JWSS01776_BLACK,"Women's sweatshirt in black. ..."
    """
    overrides = {pid: " ".join(d.split())[:5000]
                 for pid, d in _read_override_csv(path, "description").items()}
    if overrides:
        log.info(f"loaded {len(overrides)} description overrides from {path}")
    return overrides


def infer_google_category(product_type: str, title: str) -> Optional[int]:
    """Return the Google Product Category code for a product.

    Strategy:
    0. HIGH-CONFIDENCE title override — for words like "wallet" that
       unambiguously identify the product type. This runs FIRST because
       the site occasionally shelves products under the wrong leaf
       (e.g. wallets in a "Bags" clearance category).
    1. Leaf-category match ('Bags > Clutches' -> 'clutches')
    2. Full title keyword scan (handles collection-named leaves like
       'Ceremony Collection' or 'Resort Selection')
    3. Return None if no rule matches — better to omit than to mislabel.
    """
    # Stage 0: high-confidence title overrides (win over leaf)
    if title:
        title_lower = " " + title.lower() + " "
        for keyword, code in GPC_TITLE_OVERRIDES:
            if keyword in title_lower:
                return code

    # Stage 1: leaf category
    if product_type:
        leaf = product_type.split(" > ")[-1].lower().strip()
        if leaf in GPC_BY_LEAF:
            return GPC_BY_LEAF[leaf]

    # Stage 2: full title keyword scan
    if title:
        for keyword, code in GPC_BY_KEYWORD:
            if keyword in title_lower:
                return code

    # Stage 3: walk up the path ("Bags > Our Lines > Rock" -> "bags")
    if product_type:
        for seg in reversed(product_type.split(" > ")[:-1]):
            if seg.lower().strip() in GPC_BY_LEAF:
                return GPC_BY_LEAF[seg.lower().strip()]

    return None


# =============================================================================
# GENDER INFERENCE
# =============================================================================
# Z&V Israel SKUs follow a [collection-letter][gender-letter][category]nnnnn pattern.
# Position 2 indicates gender: W = women's, M = men's.

def infer_gender(sku: str) -> Optional[str]:
    """Return Meta-compatible gender: 'female' / 'male' / 'unisex'.
    Returns None only if the SKU is too short to read."""
    if not sku or len(sku) < 2:
        return None
    second = sku[1].upper()
    if second == "W":
        return "female"
    if second == "M":
        return "male"
    # Accessories and items without a W/M marker default to unisex
    return "unisex"


# =============================================================================
# COLOR TRANSLATION (French -> English)
# =============================================================================
# Applied to the DISPLAYED color (g:color, title text) only.
# The g:id keeps the original French slug to preserve catalog continuity —
# changing IDs would orphan all existing Meta ad history, pixel matches,
# and ad-set targeting.

COLOR_FR_TO_EN = {
    "NOIR": "Black",
    "NOIR GOLD": "Black Gold",
    "ENCRE": "Dark Blue",
    "INK": "Dark Blue",
    "MARINE": "Blue Navy",
    "GRIS": "Grey",
    "GRIS CHINE CLAI": "Heather Grey",
    "GRIS CHINE": "Grey Melange",
    "BLANC": "White",
    "ECRU": "Off White",
    "ROAD": "Road Grey",
    "ARDOISE": "Dark Gray",   # matches production Meta ID JMTS01794_DARK GRAY
    # Common additions that may appear over time:
    "ROUGE": "Red",
    "BLEU": "Blue",
    "VERT": "Green",
    "JAUNE": "Yellow",
    "ORANGE": "Orange",
    "ROSE": "Pink",
    "VIOLET": "Purple",
    "BEIGE": "Beige",
    "MARRON": "Brown",
}


def translate_color(color: str) -> str:
    """Translate a French color name to English.
    Returns title-cased original if no mapping exists (e.g., 'caramelo' -> 'Caramelo').
    """
    if not color:
        return color
    upper = color.upper().strip()
    if upper in COLOR_FR_TO_EN:
        return COLOR_FR_TO_EN[upper]
    return color.title()


# =============================================================================
# DISPLAY TITLE
# =============================================================================
# Site H1s are upper case and end with the colour, often in French:
#   "THIERRY T-SHIRT ARDOISE"  ->  "Thierry T-shirt - Dark Gray"
# Only <title> changes. g:id, item_group_id and g:color are untouched.

# Tokens that stay upper case (brand marks, roman numerals).
TITLE_KEEP_UPPER = {"ZV", "Z&V", "ZADIG&VOLTAIRE", "R&R", "II", "III", "IV", "TV", "XL", "XXL", "ML", "MC"}
# Tokens that go lower case ("New Era x ZV").
TITLE_KEEP_LOWER = {"X"}


def _strip_trailing_phrase(title: str, phrase: str) -> str:
    """Remove `phrase` (and an optional ' - ' before it) from the end of title."""
    phrase = (phrase or "").strip()
    if not phrase:
        return title
    pattern = rf"\s*(?:-\s*)?(?<![\w&]){re.escape(phrase)}\s*$"
    return re.sub(pattern, "", title, flags=re.IGNORECASE).strip()


def _case_word(word: str) -> str:
    up = word.upper()
    if up in TITLE_KEEP_UPPER:
        return up
    if up in TITLE_KEEP_LOWER:
        return word.lower()
    if not any(c.isalpha() for c in word):
        return word  # "100%", "|", "-"
    # "T-SHIRT" -> "T-shirt", "WOMEN'S" -> "Women's"
    return word[0].upper() + word[1:].lower()


def build_display_title(raw_title: str, color_slug: Optional[str],
                        color_display: Optional[str]) -> str:
    """Proper-case the product name and end it with ' - <English colour>'."""
    title = " ".join((raw_title or "").split())
    if color_slug or color_display:
        # Peel colour words off the end: the URL colour, the English colour,
        # then any known French colour (longest first, so NOIR GOLD beats NOIR).
        for phrase in (color_display, color_slug):
            stripped = _strip_trailing_phrase(title, phrase)
            if stripped:
                title = stripped
        for fr in sorted(COLOR_FR_TO_EN, key=len, reverse=True):
            stripped = _strip_trailing_phrase(title, fr)
            if stripped and stripped != title:
                title = stripped
                break
    name = " ".join(_case_word(w) for w in title.split()) or (raw_title or "")
    if color_display:
        return f"{name} - {color_display}"
    return name


# =============================================================================
# DATA MODEL
# =============================================================================

@dataclass
class Product:
    """A single product variant (e.g. moonrise bag in black).

    Variants of the same product share an item_group_id (the SKU root).
    """

    # Identity
    id: str  # unique per variant, e.g. "LWBA04001-BLACK"
    item_group_id: str  # parent SKU, e.g. "LWBA04001"

    # Display
    title: str
    description: str
    link: str

    # Pricing (in ILS, as decimals)
    price: float  # original / list price
    sale_price: Optional[float] = None  # set if discounted

    # Media
    image_link: str = ""
    additional_image_links: list = field(default_factory=list)

    # Attributes
    brand: str = BRAND
    color: Optional[str] = None
    size: Optional[str] = None
    gender: Optional[str] = None
    google_product_category: Optional[str] = None
    product_type: Optional[str] = None  # breadcrumb path

    # Inventory
    availability: str = "in stock"
    condition: str = "new"
    age_group: str = "adult"

    # Custom labels — always emitted in XML even when empty so the schema is
    # explicit. Populate via supplemental feed in Commerce Manager rather than
    # hard-coding here, since labels (bestseller, margin tier, season) are
    # marketing decisions that change independently of product data.
    custom_label_0: Optional[str] = None
    custom_label_1: Optional[str] = None
    custom_label_2: Optional[str] = None
    custom_label_3: Optional[str] = None
    custom_label_4: Optional[str] = None

    # True when the site had no usable description and we emitted the
    # "{title} from BRAND." placeholder. Not emitted in the XML; used to log
    # which ids still need an entry in description_overrides.csv.
    description_is_fallback: bool = False

    # Feed IDs from the product page's "Complete the look" block. Not emitted in
    # feed.xml; written to the GMC supplemental TSV as related_product.
    related_ids: list = field(default_factory=list)

    def to_xml(self) -> str:
        """Render this product as a Meta/Google-compatible RSS <item>."""
        parts = [
            f"  <item>",
            tag("g:id", self.id),
            tag("g:item_group_id", self.item_group_id),
            tag("title", self.title),
            tag("description", self.description),
            tag("link", self.link),
            tag("g:image_link", self.image_link),
        ]

        for extra in self.additional_image_links[:10]:  # Meta caps at 10
            parts.append(tag("g:additional_image_link", extra))

        parts.append(tag("g:availability", self.availability))
        parts.append(tag("g:condition", self.condition))
        parts.append(tag("g:age_group", self.age_group))
        parts.append(tag("g:price", f"{self.price:.2f} {CURRENCY}"))

        if self.sale_price is not None and self.sale_price < self.price:
            parts.append(tag("g:sale_price", f"{self.sale_price:.2f} {CURRENCY}"))

        parts.append(tag("g:brand", self.brand))

        if self.color:
            parts.append(tag("g:color", self.color))
        if self.size:
            parts.append(tag("g:size", self.size))
        if self.gender:
            parts.append(tag("g:gender", self.gender))
        if self.product_type:
            parts.append(tag("g:product_type", self.product_type))
        if self.google_product_category:
            parts.append(tag("g:google_product_category", self.google_product_category))

        # We have brand + MPN (the SKU), which satisfies Meta's identifier
        # requirements even without GTIN. Flag accordingly for better match quality.
        parts.append(tag("g:mpn", self.item_group_id))
        parts.append(tag("g:identifier_exists", "yes"))

        # Custom labels — always emitted, even when empty, so the schema is
        # explicit and supplemental feeds in Commerce Manager can populate them.
        for i in range(5):
            val = getattr(self, f"custom_label_{i}", None) or ""
            text = xml_escape(str(val))
            parts.append(f"    <g:custom_label_{i}>{text}</g:custom_label_{i}>")

        parts.append("  </item>")
        return "\n".join(parts)


def tag(name: str, value) -> str:
    """Produce a safely-escaped XML tag."""
    if value is None or value == "":
        return ""
    text = xml_escape(str(value))
    return f"    <{name}>{text}</{name}>"


# =============================================================================
# DISCOVERY — find product URLs by crawling category pages
# =============================================================================

PRODUCT_URL_RE = re.compile(
    r"^/en/product/[^/]+/.*?/[a-z0-9]+,[^,]+,[^,]+\.html$",
    re.IGNORECASE,
)


CATEGORY_URL_RE = re.compile(
    r"^/en/product/[^/]+(?:/[^/]+)*/$",
    re.IGNORECASE,
)


def _product_key(url: str) -> str:
    """Return the SKU,color,slug identifier from a product URL.
    Two URLs with the same key are the same product, even if they live
    under different category paths (e.g. /bags/our+lines/sunny/X.html and
    /zadig+days/bags+%2526+accessories/X.html)."""
    return url.rsplit("/", 1)[-1].lower()


# =============================================================================
# PRODUCT TYPE (merchandise taxonomy, never promo sections)
# =============================================================================
# Google Ads filters PMax/Shopping by product_type level 1, so it must be a
# stable merchandise category. A product is linked from several sections
# (/bags/... and /sales/bags/...); the crawl records every path per product
# and product_type uses a core one. Promo membership is not a category.
# Preference when a product is listed under several departments. Accessories
# first keeps wallets / card holders (also under Bags) in Accessories, and
# keeps fragrance, luggage tags etc. out of "Men > Accessories"; clothing is
# only ever under Ready To Wear or Men.
CORE_TOP_LEVELS = ["accessories", "bags", "ready to wear", "men"]
# Anything else at level 1 (Sales, New Arrivals, Zadig Days, Last Chance...)
# is a promo section and never becomes product_type level 1.
FALLBACK_PRODUCT_TYPE = "Other"
# Last resort before "Other": title word -> level 1 (space-padded, so " ring "
# doesn't match "earring" or "keyring").
TOP_LEVEL_TITLE_KEYWORDS = [
    (" bag ", "Bags"), (" clutch ", "Bags"), (" shopper ", "Bags"),
    (" necklace ", "Accessories"), (" choker ", "Accessories"),
    (" bracelet ", "Accessories"), (" earring", "Accessories"),
    (" ring ", "Accessories"), (" keyring ", "Accessories"),
    (" scarf ", "Accessories"), (" scaf ", "Accessories"),
    (" beanie ", "Accessories"), (" cap ", "Accessories"), (" hat ", "Accessories"),
    (" belt ", "Accessories"), (" wallet ", "Accessories"), (" card holder ", "Accessories"),
    (" sneakers ", "Accessories"), (" trainers ", "Accessories"), (" boots ", "Accessories"),
    (" sandals ", "Accessories"), (" watch ", "Accessories"), (" perfume ", "Accessories"),
]

# product key (sku,color,slug.html) -> every category path it was linked from
CATEGORY_PATHS_BY_KEY: dict = {}


def _format_product_type(path: list) -> str:
    return " > ".join(p.title() for p in path)


def core_product_type(paths: list) -> Optional[str]:
    """Best core path among `paths` (lists of lowercase segments), or None.

    1. CORE_TOP_LEVELS order;
    2. within that department, a leaf that names a product kind (a GPC_BY_LEAF
       key: "Shoulder Bags", "T-Shirts") beats a line or collection leaf
       ("Our Lines > Rock", "Iconics", "Men > Accessories");
    3. then the deepest path.
    """
    core = [p for p in paths if p and p[0].lower() in CORE_TOP_LEVELS]
    if not core:
        return None
    best = min(core, key=lambda p: (CORE_TOP_LEVELS.index(p[0].lower()),
                                    p[-1].lower() not in GPC_BY_LEAF, -len(p), p))
    return _format_product_type(best)


def fill_promo_only_types(products: list, promo_only_ids: set) -> int:
    """Give products found only under promo sections a core product_type.

    1. another colour of the same item_group_id with a core type (full path);
    2. level 1 only: the promo path's own second level when it is a core
       name ("Sales > Bags" -> "Bags"), else the most common level 1 among
       core products with the same GPC (+ gender first, then GPC alone).
       Level 2 is not guessed: a wrong subcategory is worse than none.
    3. FALLBACK_PRODUCT_TYPE.
    Returns how many fell through to the fallback.
    """
    from collections import Counter
    by_group, by_gpc_g, by_gpc = {}, {}, {}
    for p in products:
        if p.id in promo_only_ids or not p.product_type:
            continue
        by_group.setdefault(p.item_group_id, p.product_type)
        if p.google_product_category:
            top = p.product_type.split(" > ")[0]
            by_gpc_g.setdefault((p.google_product_category, p.gender), Counter())[top] += 1
            by_gpc.setdefault(p.google_product_category, Counter())[top] += 1
    fallback = 0
    for p in products:
        if p.id not in promo_only_ids:
            continue
        new = by_group.get(p.item_group_id)
        parts = [s.lower() for s in (p.product_type or "").split(" > ")]
        if not new and len(parts) > 1 and parts[1] in CORE_TOP_LEVELS:
            new = parts[1].title()
        if not new and p.google_product_category:
            c = (by_gpc_g.get((p.google_product_category, p.gender))
                 or by_gpc.get(p.google_product_category))
            if c:
                new = c.most_common(1)[0][0]
        if not new:
            title_l = " " + (p.title or "").lower() + " "
            for kw, top in TOP_LEVEL_TITLE_KEYWORDS:
                if kw in title_l:
                    new = top
                    break
        if not new:
            new = FALLBACK_PRODUCT_TYPE
            fallback += 1
        p.product_type = new
        # Re-infer GPC from the real category (title rules still run first).
        gpc = infer_google_category(new, p.title)
        if gpc:
            p.google_product_category = gpc
    return fallback


def discover_product_urls(session: requests.Session, seeds: list) -> list:
    """BFS crawl: from each seed, follow every subcategory link the site exposes
    and collect all product URLs we encounter.

    This avoids needing to know Fastmag's pagination URL pattern — instead we
    rely on the fact that every product appears under at least one leaf category
    that fits on a single page (sub-50 products per leaf is typical).

    Deduplication is by product filename (sku,color,slug.html), not full URL,
    because the same product is often linked from multiple category paths.
    """
    seen_products = set()       # set of product keys (sku,color,slug)
    out = []
    visited_categories = set()
    queue = list(seeds)

    while queue:
        path = queue.pop(0)
        if path in visited_categories:
            continue
        visited_categories.add(path)

        url = urljoin(BASE_URL, path)
        html = fetch(session, url)
        if not html:
            continue

        soup = BeautifulSoup(html, "html.parser")
        new_products = 0
        new_categories = 0

        for a in soup.find_all("a", href=True):
            href = a["href"]
            if href.startswith("http"):
                parsed = urlparse(href)
                # Only follow same-site links
                if parsed.netloc and not parsed.netloc.endswith("zadigetvoltaire.co.il"):
                    continue
                link_path = parsed.path
            else:
                link_path = href

            # Strip query strings and fragments
            link_path = link_path.split("?")[0].split("#")[0]

            # Product page?
            if PRODUCT_URL_RE.match(link_path):
                full = urljoin(BASE_URL, link_path)
                key = _product_key(full)
                cat = [s.lower() for s in parse_product_url(full).get("category_path", [])]
                known = CATEGORY_PATHS_BY_KEY.setdefault(key, [])
                if cat and cat not in known:
                    known.append(cat)
                if key not in seen_products:
                    seen_products.add(key)
                    out.append(full)
                    new_products += 1
                continue

            # Subcategory page? (anything under /en/product/ that ends with /)
            if CATEGORY_URL_RE.match(link_path) and link_path not in visited_categories:
                if link_path not in queue:
                    queue.append(link_path)
                    new_categories += 1

        log.info(f"  {path}: +{new_products} products, +{new_categories} new subcategories"
                 f" (total products: {len(out)}, queue: {len(queue)})")
        time.sleep(REQUEST_DELAY_SECONDS)

    log.info(f"discovery complete: {len(out)} unique product URLs from "
             f"{len(visited_categories)} category pages")
    return out, visited_categories


# =============================================================================
# PRODUCT EXTRACTION
# =============================================================================

# Matches "1340.50 ILS-30%1915.00 ILS"  or  "1915.00 ILS" (no sale)
PRICE_RE = re.compile(
    r"(\d{1,3}(?:,\d{3})*(?:\.\d{2})?)\s*ILS"
    r"(?:\s*-\s*\d+\s*%\s*(\d{1,3}(?:,\d{3})*(?:\.\d{2})?)\s*ILS)?"
)


def full_unquote(s: str) -> str:
    """Unquote until stable. Some site URLs are double or triple URL-encoded
    (e.g. '%252526' which decodes to '%2526' which decodes to '%26' = '&').
    """
    prev = None
    for _ in range(5):  # safety limit
        if s == prev:
            break
        prev = s
        s = unquote(s)
    return s


def clean_link(url: str) -> str:
    """Fix the double/triple-encoded-ampersand bug in scraped hrefs, and
    correctly re-encode any literal '%' that survives full_unquote().

    full_unquote() is already applied when parsing path components for
    metadata (sku/color/category), but the raw `url` itself was previously
    passed straight through to the feed's <link> field unchanged — so any
    over-encoding baked into the site's own hrefs (e.g. '%252526' for a
    category like "Dresses & Skirts") ended up live in the feed, producing
    a link Google/Meta can't actually fetch (400 Bad Request).

    Decode fully, then re-encode both '&' and bare '%' as their correct
    percent-encoded forms. A literal '%' is NOT safe to leave as-is: many
    product titles bake in a fabric composition like "100% Silk" or
    "100% Cashmere", and the resulting slug (e.g. 'risty-100%-silk-dress.html')
    has a '%' not followed by two hex digits — an invalid escape sequence
    that servers reject outright (400 Bad Request / GMC "Product page
    unavailable"). This previously broke every such product's link.

    Order matters: escape bare '%' FIRST, then encode '&' as '%26' —
    otherwise the '%' just inserted for '&' would get re-escaped too.
    """
    decoded = full_unquote(url)
    decoded = decoded.replace("%", "%25")   # escape literal % first
    decoded = decoded.replace("&", "%26")   # then encode &
    return decoded


def parse_product_url(url: str) -> dict:
    """Parse SKU, color, slug from the URL.

    /en/product/bags/shoulder+bags/lwba04001,black,moonrise-bag.html
        -> {sku: LWBA04001, color: black, slug: moonrise-bag,
            category_path: ["bags", "shoulder bags"]}
    """
    path = urlparse(url).path
    parts = [full_unquote(p).replace("+", " ") for p in path.strip("/").split("/")]
    # parts -> ['en', 'product', 'bags', 'shoulder bags', 'lwba04001,black,moonrise-bag.html']

    filename = parts[-1].replace(".html", "")
    file_parts = filename.split(",", 2)
    if len(file_parts) != 3:
        return {}

    sku, color, slug = file_parts
    category_path = parts[2:-1]  # everything between 'product' and the filename

    return {
        "sku": sku.upper(),
        "color": color.replace("+", " ").strip(),
        "slug": slug.replace("-", " ").strip(),
        "category_path": category_path,
    }


def clean_text(text: str) -> str:
    """Repair common mojibake patterns in product descriptions.

    The site's source data has some characters stored as broken bytes
    (likely cp1252 leakage in a UTF-8 CMS), which decode to the Unicode
    replacement character �. Degree signs, curly quotes, apostrophes AND
    bullet points all collapse to the same �, so we tell them apart by position.
    """
    if not text:
        return text
    R = "\uFFFD"
    # Degree sign: "20�C" -> "20°C"
    text = re.sub(r"(\d+)\uFFFDC\b", r"\1°C", text)
    # Apostrophe inside a word: "Rock�N�Roll" -> "Rock'N'Roll", "it�s" -> "it's"
    text = re.sub(r"(?<=\w)\uFFFD(?=\w)", "'", text)
    # Curly-quote pair: opens after whitespace/start, closes right after a
    # non-space char and is not followed by a letter. "�Voltaire�" -> "\"Voltaire\""
    text = re.sub(r"(?<!\S)\uFFFD(\S(?:[^\uFFFD]{0,40}?\S)?)\uFFFD(?!\w)", r'"\1"', text)
    # Whatever is left in front of a word is a bullet point. Emit " - " bullets,
    # the format description_parser.py already understands.
    text = re.sub(r"\s*\uFFFD\s*(?=\S)", " - ", text)
    # Anything still left — drop it
    text = text.replace(R, "")
    return " ".join(text.split())


def make_variant_id(sku: str, color_slug: str) -> str:
    """Build the feed id (SKU_COLOR) from a URL's SKU and color slug.

    Format matches production Meta catalog convention: underscore separator,
    translated English color, uppercase, internal spaces preserved.
    e.g. LWBA00001_BLACK, WWPA01902_DARK BLUE.
    """
    color_display = translate_color(color_slug) if color_slug else None
    if not color_display:
        return sku.upper()
    color_id = re.sub(r"[^A-Z0-9 ]+", "", color_display.upper()).strip()
    color_id = re.sub(r"\s+", " ", color_id)
    return f"{sku.upper()}_{color_id}" if color_id else sku.upper()


COMPLETE_THE_LOOK_RE = re.compile(r"^\s*complete the look\s*$", re.IGNORECASE)


def extract_complete_the_look(soup: BeautifulSoup, self_id: str = "") -> list:
    """Return feed ids of products in the page's "Complete the look" block.

    Walks forward from the heading and collects product links until the first
    heading or non-product link after the block (i.e. the footer).
    """
    heading = soup.find(
        lambda t: t.name in ("h2", "h3", "h4", "div", "span", "p")
        and COMPLETE_THE_LOOK_RE.match(t.get_text(" ", strip=True) or "")
        and not t.find(["h2", "h3", "h4"])  # innermost match, not a wrapper
    )
    if not heading:
        return []
    ids = []
    for el in heading.find_all_next(["a", "h1", "h2", "h3", "footer"]):
        if el.name != "a":
            break
        path = urlparse(el.get("href", "")).path
        if not PRODUCT_URL_RE.match(path):
            if ids:
                break          # left the block
            continue
        meta = parse_product_url(el["href"])
        if not meta:
            continue
        rid = make_variant_id(meta["sku"], meta["color"])
        if rid != self_id and rid not in ids:
            ids.append(rid)
        if len(ids) >= 12:
            break
    return ids


# The site's generic <meta> description. Some product pages fall back to it
# instead of the product text; it must never end up in the feed.
BOILERPLATE_DESC_MARKERS = ("האתר הרשמי", "כל הקולקציה עכשיו אונליין")

# og:description as written in the RAW html. The site does not escape double
# quotes inside the attribute (content="... "Rock"N"Roll Is Not Dead" ..."), so
# an HTML parser ends the value at the first inner quote. The value really ends
# at a quote followed by the end of the tag or by the next attribute.
_OG_DESC_RAW_RE = re.compile(
    r"""<meta\b[^<]*?og:description[^<]*?\bcontent\s*=\s*"(.*?)"(?=\s*/?>|\s+[\w:-]+\s*=)"""
    r"""|<meta\b[^<]*?\bcontent\s*=\s*"(.*?)"(?=\s+[^<]*?og:description)""",
    re.I | re.S,
)


# Anything shorter is treated as "no description" (catches name-only text).
MIN_DESC_WORDS = 8


def _is_boilerplate(text: str) -> bool:
    return not text or any(marker in text for marker in BOILERPLATE_DESC_MARKERS)


def extract_description(soup: BeautifulSoup, raw_html: str) -> str:
    """Return the product description, or "" if none is usable.

    Order of preference:
    1. Visible itemprop="description" element (text is parsed from the DOM,
       so unescaped quotes can't truncate it).
    2. og:description read from the RAW html with a quote-tolerant regex.
       If both 1 and 2 exist, the longer (more complete) one wins.
    3. itemprop="description" <meta content>, then og:description via the
       parser (both can be truncated at an inner quote — last resort).
    The site's generic Hebrew meta description is rejected at every step.
    """
    def usable(c):
        c = " ".join((c or "").split())
        # Some pages with no real copy expose just the product name
        # ("sweela sweatshirt black"). Real descriptions on this site run 10+ words.
        if len(c.split()) < MIN_DESC_WORDS or _is_boilerplate(c):
            return ""
        return c

    # Untruncatable sources: take the most complete one.
    primary = []
    for el in soup.find_all(attrs={"itemprop": "description"}):
        if el.name != "meta":
            primary.append(usable(el.get_text(" ", strip=True)))
    m = _OG_DESC_RAW_RE.search(raw_html or "")
    if m:
        primary.append(usable(html_lib.unescape(m.group(1) or m.group(2) or "")))
    primary = [c for c in primary if c]
    if primary:
        return max(primary, key=len)

    # Last resort: parser-read attributes (may be cut at an inner quote).
    fallbacks = [el.get("content", "") for el in
                 soup.find_all("meta", attrs={"itemprop": "description"})]
    og = soup.find("meta", property="og:description")
    if og:
        fallbacks.append(og.get("content", ""))
    for c in fallbacks:
        if usable(c):
            return usable(c)
    return ""


def extract_product(session: requests.Session, url: str) -> Optional[Product]:
    """Fetch a product page and extract all available data."""
    html = fetch(session, url)
    if not html:
        return None

    meta = parse_product_url(url)
    if not meta:
        log.warning(f"  could not parse URL: {url}")
        return None

    soup = BeautifulSoup(html, "html.parser")

    # --- Title ---
    # Prefer the H1, fall back to og:title or URL slug.
    title = None
    h1 = soup.find("h1")
    if h1:
        title = h1.get_text(strip=True)
    if not title:
        og_title = soup.find("meta", property="og:title")
        if og_title:
            title = og_title.get("content", "").strip()
    if not title:
        title = meta["slug"]
    # Translate color to English for display (g:color, title). IDs are
    # built separately and are not affected by anything below.
    color_display = translate_color(meta["color"]) if meta["color"] else None

    # "THIERRY T-SHIRT ARDOISE" -> "Thierry T-shirt - Dark Gray"
    title = build_display_title(title, meta["color"], color_display)

    # --- Description ---
    description = extract_description(soup, html)
    # Trim newlines & truncate (Meta limit: 9999 chars; Google: 5000 — keep short)
    description = " ".join(description.split())[:5000]
    description_is_fallback = not description
    if description_is_fallback:
        description = f"{title} from {BRAND}."
    description = clean_text(description)
    title = clean_text(title)

    # --- Prices ---
    # The page contains text like "1340.50 ILS-30%1915.00 ILS"
    # First group = sale price, second group (if present) = original
    price, sale_price = extract_prices(soup)
    if price is None:
        log.warning(f"  no price found, skipping: {url}")
        return None

    # --- Images ---
    images = discover_images(meta["sku"], meta["color"])
    if not images:
        log.warning(f"  no images discovered for {meta['sku']} / {meta['color']}")
        return None

    # --- Availability ---
    availability = detect_availability(soup)

    # --- Size ---
    size = detect_size(soup)

    # --- Category path (for product_type) ---
    # A core merchandise path if the product was linked from one anywhere in
    # the crawl; else the URL's own path for now (promo-only products get a
    # core type in fill_promo_only_types() after extraction).
    own_path = [s.lower() for s in meta["category_path"]]
    all_paths = CATEGORY_PATHS_BY_KEY.get(_product_key(url), []) + [own_path]
    product_type = core_product_type(all_paths) or _format_product_type(own_path)

    # --- Compose variant ID ---
    variant_id = make_variant_id(meta["sku"], meta["color"])

    # --- Complete the look (-> related_product in GMC supplemental) ---
    related_ids = extract_complete_the_look(soup, self_id=variant_id)

    return Product(
        id=variant_id,
        item_group_id=meta["sku"],
        title=title,
        description=description,
        link=clean_link(url),
        price=price,
        sale_price=sale_price,
        image_link=images[0],
        additional_image_links=images[1:],
        color=color_display,
        size=size,
        gender=infer_gender(meta["sku"]),
        product_type=product_type,
        availability=availability,
        google_product_category=infer_google_category(product_type, title),
        related_ids=related_ids,
        description_is_fallback=description_is_fallback,
    )


DISCOUNT_RE = re.compile(
    r"(\d[\d,]*\.\d{2})\s*ILS\s*-\s*(\d+)\s*%\s*(\d[\d,]*\.\d{2})\s*ILS"
)
FIRST_PRICE_RE = re.compile(r"\d[\d,]*\.\d{2}\s*ILS")
# A "discount" deeper than this is treated as a parsing error, not a sale.
MAX_PLAUSIBLE_DISCOUNT = 0.80


def _to_float(s: str) -> Optional[float]:
    try:
        return float(s.replace(",", "").strip())
    except (ValueError, AttributeError):
        return None


def _plausible_original(original: float, current: float) -> bool:
    """Original must be higher than current, and not absurdly so."""
    if original is None or current is None or original <= current:
        return False
    if 1 - current / original > MAX_PLAUSIBLE_DISCOUNT:
        log.warning(
            f"  rejected implausible original price {original:.2f} "
            f"for current {current:.2f}"
        )
        return False
    return True


def _price_scope(price_meta):
    """The part of the page that belongs to THIS product's offer.

    Product pages also render recommendation carousels ("you may also like")
    that contain other products' prices, strikethroughs and "-N%" badges.
    Anything outside this scope must never be used as our original price.
    """
    offers = price_meta.find_parent(attrs={"itemprop": "offers"})
    if offers is not None:
        return offers
    # No explicit offers wrapper: climb a couple of levels from the price meta,
    # which is enough to reach the price block without swallowing the page.
    scope = price_meta
    for _ in range(3):
        if scope.parent is None or scope.parent.name in ("body", "html", "[document]"):
            break
        scope = scope.parent
    return scope


def extract_prices(soup: BeautifulSoup) -> tuple:
    """Return (price, sale_price). sale_price is None if not discounted.

    Strategy:
    1. The schema.org Offer microdata (<meta itemprop="price" content="X">) is the
       authoritative CURRENT price.
    2. An original/list price is accepted only if it is provably ours:
       - Pattern A: an "X ILS -N% Y ILS" block anywhere on the page whose X equals
         the schema price and whose N% is consistent with X and Y; or
       - Pattern B: a <del>/<s> strikethrough inside this product's price scope.
       Earlier versions took the FIRST match on the whole page, which picked up
       discounted products from the recommendations carousel and produced fake
       sale prices (e.g. a 300 ILS card holder "reduced" from 2325 ILS).
    3. Fall back to regex only if schema markup is missing entirely.
    """
    # --- Step 1: Schema.org price (authoritative current price) ---
    schema_price = None
    price_meta = soup.find("meta", attrs={"itemprop": "price"})
    if price_meta and price_meta.get("content"):
        schema_price = _to_float(price_meta["content"])

    if schema_price is not None:
        text = soup.get_text(" ", strip=True)

        # --- Pattern A: discount text whose sale figure is OUR current price ---
        for m in DISCOUNT_RE.finditer(text):
            shown_sale = _to_float(m.group(1))
            pct = int(m.group(2))
            shown_orig = _to_float(m.group(3))
            if shown_sale is None or shown_orig is None:
                continue
            if abs(shown_sale - schema_price) > 0.01:
                continue  # someone else's discount (carousel etc.)
            actual_pct = round((1 - shown_sale / shown_orig) * 100) if shown_orig else -1
            if abs(actual_pct - pct) > 1:
                continue  # numbers don't belong together
            if _plausible_original(shown_orig, schema_price):
                return shown_orig, schema_price

        # --- Pattern A2: schema carries the LIST price; the sale is only in
        # the visible text ("1946.00 ILS -30% 2780.00 ILS", schema 2780).
        # Seen Dec 2026 on Sales pages. Only this product's own price block
        # counts: the offer scope, else the FIRST price shown on the page
        # (carousels come later and may share our list price).
        scope_text = _price_scope(price_meta).get_text(" ", strip=True)
        first_price = FIRST_PRICE_RE.search(text)
        candidates = [DISCOUNT_RE.search(scope_text)]
        if first_price:
            candidates.append(DISCOUNT_RE.match(text, first_price.start()))
        for m in candidates:
            if not m:
                continue
            shown_sale, pct, shown_orig = _to_float(m.group(1)), int(m.group(2)), _to_float(m.group(3))
            if shown_sale is None or shown_orig is None:
                continue
            if abs(shown_orig - schema_price) > 0.01:
                continue
            actual_pct = round((1 - shown_sale / shown_orig) * 100) if shown_orig else -1
            if abs(actual_pct - pct) > 1:
                continue
            if _plausible_original(schema_price, shown_sale):
                return schema_price, shown_sale

        # --- Pattern B: strikethrough inside this product's price block ---
        scope = _price_scope(price_meta)
        for el in scope.find_all(["del", "s"]):
            m = re.search(r"(\d[\d,]*\.\d{2})", el.get_text())
            if m:
                original = _to_float(m.group(1))
                if _plausible_original(original, schema_price):
                    return original, schema_price

        # No original price of ours visible — schema price is just the price
        return schema_price, None

    # --- Step 3: Fallback to pure regex if schema markup absent ---
    # Can't validate against a schema price here, so this path is best-effort.
    text = soup.get_text(" ", strip=True)
    m = DISCOUNT_RE.search(text)
    if m:
        sale = _to_float(m.group(1))
        original = _to_float(m.group(3))
        if _plausible_original(original, sale):
            return original, sale
        return sale, None

    m = re.search(r"(\d[\d,]*\.\d{2})\s*ILS", text)
    if m:
        return _to_float(m.group(1)), None

    return None, None


def detect_availability(soup: BeautifulSoup) -> str:
    """Return 'in stock' / 'out of stock' / 'preorder'.

    Prefers schema.org Offer availability microdata (machine-readable, reliable):
        <link itemprop="availability" href="https://schema.org/InStock" />
    Falls back to text-based detection if microdata is missing.
    """
    # Stage 1: schema.org availability (authoritative)
    avail = soup.find("link", attrs={"itemprop": "availability"})
    if avail and avail.get("href"):
        href = avail["href"].lower()
        if "outofstock" in href:
            return "out of stock"
        if "preorder" in href or "preorderpending" in href:
            return "preorder"
        if "instock" in href:
            return "in stock"

    # Stage 2: text-based fallback
    text_lower = soup.get_text(" ", strip=True).lower()
    oos_signals = ["out of stock", "sold out", "אזל מהמלאי", "אזל"]
    if any(sig in text_lower for sig in oos_signals):
        return "out of stock"
    return "in stock"


SIZE_LABEL_RE = re.compile(r"select\s+your\s+size", re.IGNORECASE)


def detect_size(soup: BeautifulSoup) -> Optional[str]:
    """Try to grab the size, if a single size is implied (e.g. 'U' for bags)."""
    # Find the size selector area
    for el in soup.find_all(string=SIZE_LABEL_RE):
        # Look at the next siblings for size options
        parent = el.parent
        if parent:
            siblings_text = parent.find_next().get_text(" ", strip=True) if parent.find_next() else ""
            tokens = [t.strip() for t in siblings_text.split() if t.strip()]
            # If exactly one size token, return it (common for bags = "U")
            if len(tokens) == 1 and len(tokens[0]) <= 4:
                return tokens[0]
    return None


def discover_images(sku: str, color: str) -> list:
    """Probe the Fastmag CDN for available image numbers.

    Fastmag stores images at:
      https://cdnphotos.fastmag.fr/photos/27539/source/{sku}/{color}/{N}/photo.jpg

    We HEAD-check 1..MAX_IMAGES_PER_PRODUCT and keep the ones that 200.
    """
    sku_lc = sku.lower()
    color_lc = (color or "").lower().replace(" ", "+") or "_"
    found = []

    # Use a small session with no special headers for the CDN
    with requests.Session() as s:
        s.headers.update({"User-Agent": USER_AGENT})
        for n in range(1, MAX_IMAGES_PER_PRODUCT + 1):
            url = f"{CDN_BASE}/source/{sku_lc}/{color_lc}/{n}/photo.jpg"
            try:
                r = s.head(url, timeout=10, allow_redirects=True)
                if r.status_code == 200:
                    found.append(url)
                else:
                    # Stop probing as soon as we get a miss — image numbers are sequential
                    break
            except requests.RequestException:
                break

    # Fallback: try with color "_" (some products store without color)
    if not found and color_lc != "_":
        for n in range(1, MAX_IMAGES_PER_PRODUCT + 1):
            url = f"{CDN_BASE}/source/{sku_lc}/_/{n}/photo.jpg"
            try:
                r = requests.head(url, timeout=10, allow_redirects=True,
                                  headers={"User-Agent": USER_AGENT})
                if r.status_code == 200:
                    found.append(url)
                else:
                    break
            except requests.RequestException:
                break

    return found


# =============================================================================
# FETCHING (with retry + politeness)
# =============================================================================

def fetch(session: requests.Session, url: str, retries: int = 2) -> Optional[str]:
    for attempt in range(retries + 1):
        try:
            r = session.get(url, timeout=REQUEST_TIMEOUT)
            if r.status_code == 200:
                # Force UTF-8 — the site sends UTF-8 but doesn't always
                # declare it in headers, so requests guesses wrong (often
                # ISO-8859-1) and special chars like °, “”, etc. become �
                r.encoding = "utf-8"
                return r.text
            if r.status_code == 404:
                return None
            log.warning(f"  HTTP {r.status_code} for {url}")
        except requests.RequestException as e:
            log.warning(f"  request error for {url}: {e}")
        if attempt < retries:
            time.sleep(1.0 * (attempt + 1))
    return None


# =============================================================================
# FEED OUTPUT (RSS 2.0 with Google namespace — Meta-compatible)
# =============================================================================

def write_feed(products: list, path: str) -> None:
    # Safety dedup: keep only the first occurrence of each product.id.
    # The discovery stage already dedupes by SKU+color, but this guards
    # against any edge case where two URLs map to the same id.
    seen_ids = set()
    deduped = []
    for p in products:
        if p.id in seen_ids:
            continue
        seen_ids.add(p.id)
        deduped.append(p)
    dropped = len(products) - len(deduped)
    if dropped:
        log.warning(f"dropped {dropped} duplicate-id product(s) at write time")

    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:g="http://base.google.com/ns/1.0">',
        '<channel>',
        f'  <title>Zadig &amp; Voltaire Israel Product Feed</title>',
        f'  <link>{BASE_URL}</link>',
        f'  <description>Auto-generated catalog feed for Meta and Google Merchant Center</description>',
        f'  <lastBuildDate>{now}</lastBuildDate>',
    ]
    for p in deduped:
        lines.append(p.to_xml())
    lines.append('</channel>')
    lines.append('</rss>')

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    log.info(f"wrote {len(deduped)} products to {path}")


# =============================================================================
# MAIN
# =============================================================================

def main():
    ap = argparse.ArgumentParser(description="Generate Z&V Israel product feed")
    ap.add_argument("--limit", type=int, default=0,
                    help="Process only N products (for testing)")
    ap.add_argument("--urls", type=str, default=None,
                    help="Path to a file with product URLs (one per line); skips discovery")
    ap.add_argument("--output", type=str, default="feed.xml",
                    help="Output XML path (default: feed.xml)")
    ap.add_argument("--workers", type=int, default=MAX_WORKERS,
                    help=f"Concurrent workers (default: {MAX_WORKERS})")
    ap.add_argument("--no-mirror-images", action="store_true",
                    help="Keep Fastmag CDN image URLs (skip self-hosting on GitHub Pages)")
    ap.add_argument("--refresh-images", action="store_true",
                    help="Re-download all hosted images, not just missing ones")
    args = ap.parse_args()

    session = make_session()

    # Load optional GPC overrides
    gpc_overrides = load_gpc_overrides()
    desc_overrides = load_description_overrides()

    # --- Discovery ---
    if args.urls:
        with open(args.urls) as f:
            urls = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        log.info(f"loaded {len(urls)} URLs from {args.urls}")
        category_paths = set()  # no crawl happened, so no category pages to record
    else:
        urls, category_paths = discover_product_urls(session, SEED_CATEGORIES)

    if args.limit:
        urls = urls[: args.limit]
        log.info(f"limited to {len(urls)} URLs")

    # --- Extraction (parallel) ---
    products = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {ex.submit(extract_product, session, u): u for u in urls}
        for i, fut in enumerate(as_completed(futures), 1):
            url = futures[fut]
            try:
                p = fut.result()
                if p:
                    products.append(p)
                    if i % 25 == 0 or i == len(urls):
                        log.info(f"  processed {i}/{len(urls)}")
            except Exception as e:
                log.error(f"  failed: {url} — {e}")

    log.info(f"extracted {len(products)} products successfully")

    # --- product_type: no promo sections at level 1 ---
    promo_only = {p.id for p in products
                  if not p.product_type
                  or p.product_type.split(" > ")[0].lower() not in CORE_TOP_LEVELS}
    if promo_only:
        fell_back = fill_promo_only_types(products, promo_only)
        log.info(f"product_type: {len(promo_only)} promo-only product(s) mapped to a core "
                 f"category; {fell_back} set to '{FALLBACK_PRODUCT_TYPE}'")

    # --- Apply GPC overrides (if any) ---
    if gpc_overrides:
        overridden = 0
        for p in products:
            if p.id in gpc_overrides:
                p.google_product_category = gpc_overrides[p.id]
                overridden += 1
        if overridden:
            log.info(f"applied {overridden} GPC override(s)")

    # --- Apply description overrides (before feed + GMC supplemental) ---
    applied = 0
    for p in products:
        if p.id in desc_overrides:
            p.description = clean_text(desc_overrides[p.id])
            p.description_is_fallback = False
            applied += 1
    if applied:
        log.info(f"applied {applied} description override(s)")
    missing = sorted(p.id for p in products if p.description_is_fallback)
    if missing:
        log.warning(
            f"{len(missing)} product(s) have no usable site description and no "
            f"entry in description_overrides.csv: {', '.join(missing)}"
        )

    # --- Self-host images (Fastmag CDN robots.txt blocks Google) ---
    # Only on real full runs writing into docs/: --limit/--urls test runs must
    # not prune the hosted image folder.
    full_run = not args.limit and not args.urls
    if image_mirror.SELF_HOST_IMAGES and not args.no_mirror_images:
        image_mirror.mirror_images(
            products,
            user_agent=USER_AGENT,
            refresh=args.refresh_images,
            allow_prune=full_run,
        )

    # --- Write feed ---
    write_feed(products, args.output)
    print(f"\n✓ Feed ready: {args.output}")
    print(f"  Products: {len(products)}")
    print(f"  Upload this file (or host its URL) to Meta Commerce Manager")
    print(f"  and/or Google Merchant Center as a scheduled feed.")

    # --- Write GMC supplemental feed (conversational attrs, highlights, details) ---
    # Separate TSV joined on id in GMC; Meta keeps reading feed.xml only.
    supp_path = args.output.replace("feed.xml", "gmc_supplemental.tsv")
    if supp_path == args.output:
        supp_path = args.output.rsplit(".", 1)[0] + "-gmc_supplemental.tsv"
    stats = write_supplemental_tsv(products, supp_path, french_colors=COLOR_FR_TO_EN.keys())
    rows = stats.get("rows", 0) or 1
    print(f"\n✓ GMC supplemental ready: {supp_path} ({stats.get('rows', 0)} rows)")
    for col in ("item_group_title", "variant_option", "product_highlight", "product_detail",
                "material", "related_product"):
        print(f"  {col:<18} {stats.get(col, 0):>4} ({stats.get(col, 0) * 100 // rows}%)")
    print(f"  related ids dropped: {stats.get('related_dropped_not_in_feed', 0)} not in feed, "
          f"{stats.get('related_dropped_space_in_id', 0)} with spaces (GMC identifiers can't contain spaces)")

    # --- Write sitemap (reuses the same crawl — no extra site load) ---
    # full_unquote handles the same triple-encoded-ampersand issue here as it
    # does for product URLs (e.g. "hats+%2526+caps" -> "hats+&+caps")
    category_urls = [urljoin(BASE_URL, full_unquote(p)) for p in category_paths]
    product_urls = [p.link for p in products]
    sitemap_path = args.output.replace("feed.xml", "sitemap.xml")
    if sitemap_path == args.output:
        # --output wasn't the default feed.xml name; fall back to a sibling path
        sitemap_path = args.output.rsplit(".", 1)[0] + "-sitemap.xml"
    n = write_sitemap(product_urls, category_urls, output_path=sitemap_path)
    print(f"\n✓ Sitemap ready: {sitemap_path}")
    print(f"  URLs: {n} total ({len(product_urls)} products, {len(category_urls)} categories, "
          f"plus static pages)")
    print(f"  Submit this file's hosted URL in Google Search Console.")


if __name__ == "__main__":
    sys.exit(main())
