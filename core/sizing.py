import re
import config


_TR_ASCII_MAP = str.maketrans(
    {
        "İ": "i",
        "I": "i",
        "ı": "i",
        "Ş": "s",
        "ş": "s",
        "Ğ": "g",
        "ğ": "g",
        "Ü": "u",
        "ü": "u",
        "Ö": "o",
        "ö": "o",
        "Ç": "c",
        "ç": "c",
    }
)

_LETTER_SIZE_RE = re.compile(
    r"\b(?:XXS|XS|S|M|L|XL|XXL|2XL|3XL)(?:\s*[-/]\s*(?:XXS|XS|S|M|L|XL|XXL))?\b",
    re.IGNORECASE,
)
_STANDALONE_INT_RE = re.compile(r"(?<![0-9.,])(\d{2})(?![0-9.,])")

# EU kadin ayakkabi numaralari tek sayilar icerir (35, 37, 39, 41);
# EU giyim/pantolon bedenleri ise yalnizca cift sayilardir (32, 34, 36, 38, 40, 42, 44).
_ODD_EU_SHOE_SIZES = {35, 37, 39, 41}
_EU_SHOE_RANGE = set(range(35, 46))
_EVEN_EU_CLOTHING_SIZES = {32, 34, 36, 38, 40, 42, 44, 46}
_WAIST_OR_SMALL_PANTS_SIZES = set(range(24, 34))

_SHOE_URL_RE = re.compile(
    r"(?:^|/)(?:ayakkabi|ayakkabilar|botlar|cizmeler|babetler|sandaletler|terlikler|"
    r"sneaker(?:lar|s)?|topuklu(?:lar)?|shoes?|boots?|heels?|sandals?|footwear|loafers?)(?:/|$|-|_)",
    re.IGNORECASE,
)
_SHOE_KEYWORD_RE = re.compile(
    r"\b(?:ayakkabi\w*|bot(?:lar|lari|u|un)?|cizme\w*|sneaker\w*|babet\w*|sandalet\w*|"
    r"terlik\w*|loafer\w*|mokasen\w*|stiletto\w*|topuklu\w*|espadril\w*|sabo\w*|"
    r"mule\w*|slingback\w*|mary\s+jane|postal\w*|oxford\w*|derby|pump\w*|balerin\w*|"
    r"ballet|shoes?|boots?|heels?|sandals?|slippers?|trainers?|clogs?|footwear|flats?)\b",
    re.IGNORECASE,
)
_FALSE_SHOE_PHRASE_RE = re.compile(r"\bbot\s+yaka\b", re.IGNORECASE)

_PANTS_URL_RE = re.compile(
    r"(?:^|/)(?:pantolon\w*|jean\w*|kot\w*|trousers?|pants?|denim|etek\w*|sort\w*|"
    r"tayt\w*|skirts?|shorts?|leggings?|joggers?)(?:/|$|-|_)",
    re.IGNORECASE,
)
_TOP_URL_RE = re.compile(
    r"(?:^|/)(?:ust(?:ler)?|tisort\w*|gomlek\w*|bluz\w*|kazak\w*|hirka\w*|ceket\w*|"
    r"kaban\w*|mont\w*|yelek\w*|elbise\w*|triko\w*|sweatshirt\w*|tops?|shirts?|"
    r"t-shirts?|blouses?|sweaters?|cardigans?|jackets?|coats?|dresses?|blazers?)(?:/|$|-|_)",
    re.IGNORECASE,
)
_STRONG_PANTS_KEYWORD_RE = re.compile(
    r"\b(?:pantolon\w*|trousers?|pants?|jogger\w*|chino\w*|palazzo|culotte\w*|"
    r"tayt\w*|legging\w*|kapri|capri|esofman\s+alti)\b",
    re.IGNORECASE,
)
_AMBIGUOUS_PANTS_KEYWORD_RE = re.compile(
    r"\b(?:jean\w*|kot\w*|denim|kargo|cargo|etek\w*|sort\w*|skirt\w*|shorts?|salopet\w*)\b",
    re.IGNORECASE,
)
_TOP_OVERRIDE_KEYWORD_RE = re.compile(
    r"\b(?:ceket\w*|gomlek\w*|bluz\w*|tisort\w*|t-?shirt\w*|kazak\w*|hirka\w*|"
    r"yelek\w*|kaban\w*|mont\w*|trenckot\w*|blazer\w*|sweatshirt\w*|hoodie\w*|"
    r"atlet\w*|bustiyer\w*|body|elbise\w*|triko\w*|jackets?|shirts?|blouses?|"
    r"sweaters?|cardigans?|coats?|vests?|dresses?|knits?)\b",
    re.IGNORECASE,
)

CATEGORY_LABELS_TR = {
    "shoes": "Ayakkabı",
    "pants": "Pantolon/Alt",
    "tops": "Üst/Giyim",
}


def norm_tr_ascii(text: str) -> str:
    """Fold Turkish text to lowercase ASCII for reliable keyword/URL matching."""
    folded = (text or "").translate(_TR_ASCII_MAP).replace("\u0307", "").lower()
    return re.sub(r"[-_]+", " ", folded)


def _extract_numeric_sizes(sizes: list[str]) -> set[int]:
    nums: set[int] = set()
    for raw in sizes or []:
        head = str(raw).split("\n")[0].strip()
        match = _STANDALONE_INT_RE.search(head)
        if match:
            nums.add(int(match.group(1)))
    return nums


def _has_letter_sizes(sizes: list[str]) -> bool:
    for raw in sizes or []:
        head = str(raw).split("\n")[0].strip()
        if _LETTER_SIZE_RE.search(head):
            return True
    return False


def _looks_like_shoe_size_scale(all_sizes: list[str]) -> bool:
    """Return True when the full size scale unmistakably belongs to EU footwear."""
    if not all_sizes or _has_letter_sizes(all_sizes):
        return False
    nums = _extract_numeric_sizes(all_sizes)
    if not nums:
        return False
    # Pantolon/jean bel numaralari (24-33) varsa ayakkabi degildir.
    if nums & _WAIST_OR_SMALL_PANTS_SIZES:
        return False
    if not (nums & _ODD_EU_SHOE_SIZES):
        return False
    return nums.issubset(_EU_SHOE_RANGE | {34})


def classify_product_category(
    store: str,
    name: str = "",
    url: str = "",
    breadcrumb: str = "",
    all_sizes: list[str] | None = None,
) -> str:
    """Classify a store product as 'shoes', 'pants', or 'tops' using sizes, URL, breadcrumb, and title."""
    sizes = list(all_sizes or [])
    has_letters = _has_letter_sizes(sizes)
    nums = _extract_numeric_sizes(sizes)

    # 1) Beden skalasi tek basina ayakkabiyi netlestiriyorsa (35/37/39/41 iceriyorsa)
    if _looks_like_shoe_size_scale(sizes):
        return "shoes"

    raw_url_ascii = (url or "").translate(_TR_ASCII_MAP).replace("\u0307", "").lower()
    text_blob = _FALSE_SHOE_PHRASE_RE.sub(
        " ",
        f"{norm_tr_ascii(name)} {norm_tr_ascii(breadcrumb)} {norm_tr_ascii(url)}",
    )

    # 2) Ayakkabi URL/baslik sinyali (harf bedeni veya 32 pantolon bedeni yoksa)
    if not has_letters and 32 not in nums:
        if _SHOE_URL_RE.search(raw_url_ascii) or _SHOE_KEYWORD_RE.search(text_blob):
            return "shoes"

    # 3) Pantolon / alt giyim sinyali
    if _TOP_URL_RE.search(raw_url_ascii):
        return "tops"
    if _PANTS_URL_RE.search(raw_url_ascii):
        return "pants"

    title_and_crumb = f"{norm_tr_ascii(name)} {norm_tr_ascii(breadcrumb)}"
    if _STRONG_PANTS_KEYWORD_RE.search(title_and_crumb):
        return "pants"
    if _AMBIGUOUS_PANTS_KEYWORD_RE.search(title_and_crumb) and not _TOP_OVERRIDE_KEYWORD_RE.search(
        title_and_crumb
    ):
        return "pants"

    # 4) Mango'da hic harf bedeni yoksa ve yalnizca cift EU bedenleri (32, 34, 36, 38...)
    #    gorunuyorsa sayisal alt/pantolon beden skalasi olarak ele al.
    if (
        store.lower() == "mango"
        and not has_letters
        and nums
        and nums.issubset(_EVEN_EU_CLOTHING_SIZES)
        and not _TOP_OVERRIDE_KEYWORD_RE.search(title_and_crumb)
    ):
        return "pants"

    return "tops"


def get_target_sizes_for_product(
    store: str,
    category: str,
    all_sizes: list[str] | None = None,
) -> list[str]:
    """Return configured target sizes for a given store and product category."""
    store_key = (store or "").strip().lower()
    cat_key = (category or "tops").strip().lower()

    if store_key == "zara":
        if cat_key == "shoes":
            return list(config.ZARA_SHOE_SIZES)
        return list(config.ZARA_CLOTHING_SIZES)

    if store_key == "mango":
        if cat_key == "shoes":
            return list(config.MANGO_SHOE_SIZES)
        if cat_key == "pants":
            sizes = list(all_sizes or [])
            if sizes and _has_letter_sizes(sizes) and not _extract_numeric_sizes(sizes):
                return list(config.MANGO_TOP_SIZES)
            return list(config.MANGO_PANTS_SIZES)
        return list(config.MANGO_TOP_SIZES)

    return list(config.TARGET_SIZES)


def match_target_sizes(in_stock_sizes: list[str], target_sizes: list[str]) -> list[str]:
    """Match in-stock size labels against target size tokens without cross-size false positives."""
    targets = [str(t).strip().upper() for t in target_sizes if str(t).strip()]
    matched: list[str] = []
    seen: set[str] = set()

    for raw in in_stock_sizes or []:
        size_name = str(raw).split("\n")[0].strip().upper()
        if not size_name:
            continue
        for t in targets:
            is_match = False
            if size_name == t:
                is_match = True
            elif t.isdigit():
                is_match = bool(
                    re.search(rf"(?<![0-9.,]){re.escape(t)}(?![0-9.,])", size_name)
                )
            else:
                is_match = bool(re.search(rf"\b{re.escape(t)}\b", size_name, re.IGNORECASE))

            if is_match:
                if t not in seen:
                    seen.add(t)
                    matched.append(t)
                break

    return matched


def resolve_product_sizes(
    store: str,
    *,
    name: str = "",
    url: str = "",
    breadcrumb: str = "",
    all_sizes: list[str] | None = None,
    in_stock_sizes: list[str] | None = None,
) -> tuple[str, list[str], list[str]]:
    """Classify product, pick store+category target sizes, and return (category, targets, matched)."""
    category = classify_product_category(
        store,
        name=name,
        url=url,
        breadcrumb=breadcrumb,
        all_sizes=all_sizes,
    )
    targets = get_target_sizes_for_product(store, category, all_sizes=all_sizes)
    matched = match_target_sizes(list(in_stock_sizes or []), targets)
    return category, targets, matched
