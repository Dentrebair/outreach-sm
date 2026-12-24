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


def country_name(code: str | None) -> str:
    """D-140: a readable name for an ISO code (the first name listed for it), or the code itself."""
    if not code:
        return "no country given"
    for name, c in COUNTRY_CODES.items():
        if c == code.upper() and len(name) > 3:
            return name.title().replace("Of", "of")
    return code.upper()


def send_rules(policy, countries) -> dict[str, list[str]]:
    """D-140: of these country codes, the names needing the operator's tick ("review") and the blocked ones."""
    from dentrebair.policies.jurisdiction import JurisdictionRule, rule_for
    out: dict[str, list[str]] = {"review": [], "block": []}
    for code in sorted({c for c in countries}, key=lambda c: (c is None, country_name(c))):
        rule = rule_for(code, policy)
        if rule in (JurisdictionRule.REVIEW, JurisdictionRule.BLOCK):
            out[rule.value].append(country_name(code) if code else "companies with no country")
    return out
