"""Country names and ISO codes, for the email lookup's country hint."""
from __future__ import annotations

COUNTRY_CODES = {
    "united states": "US", "usa": "US", "us": "US", "united states of america": "US", "america": "US",
    "united kingdom": "GB", "uk": "GB", "great britain": "GB", "england": "GB", "scotland": "GB", "wales": "GB",
    "ireland": "IE", "india": "IN", "canada": "CA", "australia": "AU", "new zealand": "NZ", "germany": "DE", "france": "FR",
    "netherlands": "NL", "the netherlands": "NL", "belgium": "BE", "spain": "ES", "italy": "IT", "portugal": "PT", "austria": "AT",
    "switzerland": "CH", "sweden": "SE", "norway": "NO", "denmark": "DK", "finland": "FI", "poland": "PL", "czech republic": "CZ",
    "united arab emirates": "AE", "uae": "AE", "saudi arabia": "SA", "qatar": "QA", "singapore": "SG", "malaysia": "MY",
    "indonesia": "ID", "philippines": "PH", "thailand": "TH", "vietnam": "VN", "japan": "JP", "south korea": "KR", "korea": "KR",
    "china": "CN", "hong kong": "HK", "taiwan": "TW", "south africa": "ZA", "nigeria": "NG", "kenya": "KE", "egypt": "EG",
    "brazil": "BR", "mexico": "MX", "argentina": "AR", "chile": "CL", "colombia": "CO", "israel": "IL", "turkey": "TR",
    "ksa": "SA", "oman": "OM", "kuwait": "KW", "bahrain": "BH", "luxembourg": "LU", "greece": "GR", "romania": "RO",
    "hungary": "HU", "pakistan": "PK", "bangladesh": "BD", "sri lanka": "LK", "nepal": "NP", "peru": "PE", "morocco": "MA",
    "northern ireland": "GB", "britain": "GB", "holland": "NL", "republic of ireland": "IE", "the uk": "GB", "the us": "US",
    "u.s.": "US", "u.s.a.": "US", "u.k.": "GB", "the united states": "US", "the united kingdom": "GB",
}


def country_code(v: str | None) -> str | None:
    """An ISO-3166 alpha-2 code from a code or a common country name; None when unknown."""
    if not v:
        return None
    v = v.strip()
    if len(v) == 2 and v.isalpha():
        return v.upper()
    return COUNTRY_CODES.get(v.lower())
