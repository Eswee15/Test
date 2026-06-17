"""Central configuration for the Africa Macro & Telco Monitor.

Coverage universe, currency tiers, search categories, source weighting and a
handful of shared constants live here so the individual modules stay focused on
behaviour rather than data.
"""

from __future__ import annotations

# --- Anthropic ---------------------------------------------------------------
# The user explicitly requested Sonnet 4.6 for this pipeline (cheaper, fast
# enough). Override here if you want to trade cost for capability.
MODEL = "claude-sonnet-4-6"

# Newer web-search tool version: supports dynamic filtering (server-side
# result filtering before results reach the context window) and is supported
# on Sonnet 4.6. Supersedes web_search_20250305.
WEB_SEARCH_TOOL = {"type": "web_search_20260209", "name": "web_search"}

NEWS_MAX_TOKENS = 2048
SYNTHESIS_MAX_TOKENS = 4096

# --- FX universe -------------------------------------------------------------
# Currency code -> human label. ZAR is the analyst's reference currency.
TIER1_CURRENCIES = {
    "NGN": "Nigerian Naira",
    "ZAR": "South African Rand",
    "KES": "Kenyan Shilling",
    "GHS": "Ghanaian Cedi",
    "EGP": "Egyptian Pound",
}

TIER2_CURRENCIES = {
    "UGX": "Ugandan Shilling",
    "RWF": "Rwandan Franc",
    "XAF": "Central African CFA Franc",
    "XOF": "West African CFA Franc",
    "MZN": "Mozambican Metical",
}

ALL_CURRENCIES = {**TIER1_CURRENCIES, **TIER2_CURRENCIES}
REFERENCE_CURRENCY = "ZAR"

# A currency that moves more than this WoW (either direction) is flagged.
FX_FLAG_THRESHOLD_PCT = 2.0

# --- Country coverage --------------------------------------------------------
TIER1_COUNTRIES = {
    "NIGERIA": {"flag": "\U0001F1F3\U0001F1EC", "currency": "NGN"},
    "SOUTH AFRICA": {"flag": "\U0001F1FF\U0001F1E6", "currency": "ZAR"},
    "KENYA": {"flag": "\U0001F1F0\U0001F1EA", "currency": "KES"},
    "GHANA": {"flag": "\U0001F1EC\U0001F1ED", "currency": "GHS"},
    "EGYPT": {"flag": "\U0001F1EA\U0001F1EC", "currency": "EGP"},
}

TIER2_COUNTRIES = {
    "Uganda": "UGX",
    "Rwanda": "RWF",
    "Cameroon": "XAF",
    "Côte d'Ivoire": "XOF",
    "Congo": "XAF",
    "Mozambique": "MZN",
}

# Country-specific commodity angles for Tier 1 searches.
COMMODITY_FOCUS = {
    "NIGERIA": "oil and gas (crude prices, NNPC, subsidy)",
    "SOUTH AFRICA": "platinum, gold, coal, Eskom power",
    "KENYA": "tea, horticulture, coffee exports",
    "GHANA": "gold and cocoa",
    "EGYPT": "natural gas, Suez Canal receipts, tourism",
}

# --- News search categories (Tier 1) ----------------------------------------
TIER1_CATEGORIES = {
    "macro": (
        "inflation, CPI, GDP, central bank rate decision, fiscal policy, "
        "budget, IMF programme, sovereign debt"
    ),
    "telco": (
        "spectrum auction, mobile money regulation, SIM registration, tower "
        "sharing, sector-specific telecom taxes/levies, data pricing, USSD, "
        "interconnect, number portability, telecom licensing"
    ),
    "political": (
        "elections, government changes, cabinet reshuffle, protests, "
        "sanctions, conflict, security"
    ),
    "commodity": None,  # filled per-country from COMMODITY_FOCUS at runtime
}

# --- Coverage names (stock-specific flags) -----------------------------------
COVERAGE_NAMES = [
    "MTN Group",
    "MTN Nigeria",
    "Vodacom",
    "Safaricom",
    "Telkom SA",
    "Telecom Egypt",
]

# --- High-quality local sources to weight in search queries ------------------
# Not an exclusive filter — the model is told to weight these but may use
# others.
PREFERRED_SOURCES = {
    "panafrican": [
        "Reuters Africa", "Bloomberg Africa", "The Africa Report",
        "African Business", "African Markets", "TechCabal", "Techpoint Africa",
    ],
    "NIGERIA": [
        "Nairametrics", "BusinessDay (businessday.ng)", "The Guardian Nigeria",
        "Punch", "NCC (ncc.gov.ng)", "CBN (cbn.gov.ng)",
    ],
    "KENYA": [
        "Business Daily Africa", "The Kenyan Wall Street", "Daily Nation",
        "Communications Authority of Kenya (ca.go.ke)",
        "Central Bank of Kenya (centralbank.go.ke)",
    ],
    "GHANA": [
        "Ghana Business News", "Business & Financial Times (thebftonline.com)",
        "MyJoyOnline", "Cedi Rates (cedirates.com)", "NCA (nca.org.gh)",
        "Bank of Ghana (bog.gov.gh)",
    ],
    "EGYPT": [
        "Daily News Egypt", "Ahram Online", "Enterprise (enterprise.press)",
        "Amwal Al Ghad", "NTRA (ntra.gov.eg)", "Central Bank of Egypt (cbe.org.eg)",
    ],
    "SOUTH AFRICA": [
        "MyBroadband", "TechCentral", "Business Report", "ICASA (icasa.org.za)",
        "SARB (resbank.co.za)",
    ],
    "Uganda": ["The Monitor Uganda", "UCC (ucc.co.ug)"],
    "Rwanda": ["The New Times Rwanda", "RURA (rura.rw)"],
    "Cameroon": ["Cameroon Tribune"],
    "Côte d'Ivoire": ["Fraternité Matin", "Abidjan.net"],
    "Mozambique": ["Club of Mozambique"],
}
