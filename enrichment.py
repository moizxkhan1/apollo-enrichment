"""
Apollo.io Enrichment Script

Enriches people and organizations using Apollo.io API.
Outputs: enriched_people.json, enriched_organizations.json
"""

import json
import requests
import time

# Placeholder API key - replace with your actual Apollo API key
APOLLO_API_KEY = ""

# =============================================================================
# Enrichment toggles (NOTE: enrichment endpoints consume credits)
# =============================================================================
REVEAL_PERSONAL_EMAILS = False
REVEAL_PHONE_NUMBER = False

# =============================================================================
# FLAG: Set to True to use bulk APIs (up to 10 per request), False for single
# =============================================================================
USE_BULK_API = True

# API endpoints - Single
PEOPLE_ENRICHMENT_URL = "https://api.apollo.io/api/v1/people/match"
ORG_ENRICHMENT_URL = "https://api.apollo.io/api/v1/organizations/enrich"

# API endpoints - Bulk (up to 10 per request)
PEOPLE_BULK_ENRICHMENT_URL = "https://api.apollo.io/api/v1/people/bulk_match"
ORG_BULK_ENRICHMENT_URL = "https://api.apollo.io/api/v1/organizations/bulk_enrich"

# API endpoints - Search (requires master API key)
PEOPLE_SEARCH_URL = "https://api.apollo.io/api/v1/mixed_people/api_search"

# Input files
PROFILES_FILE = "bd_profiles.json"
COMPANIES_FILE = "bd_companies.json"

# Output files (automatically suffixed with _bulk when USE_BULK_API is True)
OUTPUT_PEOPLE = "enriched_people.json"
OUTPUT_ORGANIZATIONS = "enriched_organizations.json"
OUTPUT_PEOPLE_BULK = "enriched_people_bulk.json"
OUTPUT_ORGANIZATIONS_BULK = "enriched_organizations_bulk.json"
OUTPUT_KEY_PEOPLE = "org_key_people.json"

# Number of samples to enrich
SAMPLE_SIZE = 3


def load_json(filepath):
    """Load JSON data from file."""
    with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(data, filepath):
    """Save data to JSON file."""
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def get_headers():
    """Return headers for Apollo API requests."""
    return {
        "Content-Type": "application/json",
        "Cache-Control": "no-cache",
        "X-Api-Key": APOLLO_API_KEY
    }


def normalize_domain(domain):
    """Normalize a domain for comparison (lowercase, trim slashes, drop www.)."""
    if not domain:
        return ""
    cleaned = str(domain).strip().lower().strip("/")
    if cleaned.startswith("www."):
        cleaned = cleaned[4:]
    return cleaned


def coerce_yes_no_to_bool(value):
    """
    Convert Apollo's mixed boolean/string flags into a stable boolean.
    Apollo often returns "Yes" / "Maybe: ..." / False for phone-related fields.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() == "yes"
    return False


def enrich_person(person_data):
    """
    Enrich a single person using Apollo People Enrichment API.

    POST https://api.apollo.io/api/v1/people/match
    """
    # Extract relevant fields for matching
    payload = {
        "first_name": person_data.get("name", "").split()[0] if person_data.get("name") else None,
        "last_name": " ".join(person_data.get("name", "").split()[1:]) if person_data.get("name") and len(person_data.get("name", "").split()) > 1 else None,
        "linkedin_url": person_data.get("url"),
        "reveal_personal_emails": REVEAL_PERSONAL_EMAILS,
        "reveal_phone_number": REVEAL_PHONE_NUMBER
    }

    # Add organization name if available
    if person_data.get("current_company") and person_data["current_company"].get("name"):
        payload["organization_name"] = person_data["current_company"]["name"]

    # Remove None values
    payload = {k: v for k, v in payload.items() if v is not None}

    try:
        response = requests.post(
            PEOPLE_ENRICHMENT_URL,
            headers=get_headers(),
            json=payload,
            timeout=30
        )
        response.raise_for_status()
        return {
            "input": {
                "name": person_data.get("name"),
                "linkedin_url": person_data.get("url"),
                "company": person_data.get("current_company", {}).get("name")
            },
            "apollo_response": response.json(),
            "status": "success"
        }
    except requests.exceptions.RequestException as e:
        return {
            "input": {
                "name": person_data.get("name"),
                "linkedin_url": person_data.get("url"),
                "company": person_data.get("current_company", {}).get("name")
            },
            "error": str(e),
            "status": "error"
        }


def validate_org_match(input_data, apollo_org):
    """
    Generic validation to detect potential mismatches between input and Apollo's match.
    Returns validation result with confidence score and any warnings.
    """
    warnings = []

    if not apollo_org:
        return {
            "match_quality": "no_match",
            "confidence": 0,
            "warnings": ["No organization data returned from Apollo"]
        }

    input_name = input_data.get("name", "") or ""
    input_domain = input_data.get("domain", "") or ""
    input_employees = input_data.get("employees_in_linkedin")  # May be None

    returned_name = apollo_org.get("name", "") or ""
    returned_domain = apollo_org.get("primary_domain", "") or ""
    returned_employees = apollo_org.get("estimated_num_employees")
    returned_industry = apollo_org.get("industry", "") or ""
    owned_by = apollo_org.get("owned_by_organization")

    # =========================================================================
    # CHECK 1: Domain Analysis
    # =========================================================================
    domain_score = 1.0
    input_domain_clean = normalize_domain(input_domain)
    returned_domain_clean = normalize_domain(returned_domain)

    if input_domain_clean and returned_domain_clean:
        if input_domain_clean == returned_domain_clean:
            pass  # Perfect match
        elif input_domain_clean.endswith("." + returned_domain_clean):
            # Subdomain matched to parent (e.g., calpers.ca.gov → ca.gov)
            warnings.append({
                "type": "SUBDOMAIN_TO_PARENT",
                "severity": "high",
                "message": f"Subdomain '{input_domain_clean}' matched to parent '{returned_domain_clean}'"
            })
            domain_score = 0.3
        elif returned_domain_clean.endswith("." + input_domain_clean):
            # Parent matched to subdomain (less common but possible)
            warnings.append({
                "type": "PARENT_TO_SUBDOMAIN",
                "severity": "medium",
                "message": f"Domain '{input_domain_clean}' matched to subdomain '{returned_domain_clean}'"
            })
            domain_score = 0.6
        else:
            # Completely different domains
            warnings.append({
                "type": "DOMAIN_MISMATCH",
                "severity": "high",
                "message": f"Domain '{input_domain_clean}' matched to different domain '{returned_domain_clean}'"
            })
            domain_score = 0.2

        # TLD analysis - different TLDs may indicate different entity types
        input_tld = input_domain_clean.split(".")[-1] if "." in input_domain_clean else ""
        returned_tld = returned_domain_clean.split(".")[-1] if "." in returned_domain_clean else ""

        govt_tlds = {"gov", "mil", "edu"}
        if input_tld in govt_tlds and returned_tld not in govt_tlds:
            warnings.append({
                "type": "TLD_TYPE_MISMATCH",
                "severity": "medium",
                "message": f"Input has government TLD (.{input_tld}) but matched to .{returned_tld}"
            })
        elif returned_tld in govt_tlds and input_tld not in govt_tlds:
            warnings.append({
                "type": "TLD_TYPE_MISMATCH",
                "severity": "medium",
                "message": f"Input has commercial TLD (.{input_tld}) but matched to government .{returned_tld}"
            })

    # =========================================================================
    # CHECK 2: Name Similarity Analysis
    # =========================================================================
    name_score = 1.0

    if input_name and returned_name:
        # Normalize names for comparison
        stop_words = {"inc", "llc", "ltd", "corp", "corporation", "company", "co",
                      "the", "of", "and", "&", "group", "holdings", "international"}

        def tokenize(text):
            # Split on spaces and common separators, lowercase
            import re
            tokens = re.split(r'[\s\-_,\.]+', text.lower())
            return set(t for t in tokens if t and t not in stop_words and len(t) > 1)

        input_tokens = tokenize(input_name)
        returned_tokens = tokenize(returned_name)

        if input_tokens and returned_tokens:
            overlap = input_tokens & returned_tokens
            union = input_tokens | returned_tokens
            jaccard = len(overlap) / len(union) if union else 0

            if jaccard == 0:
                warnings.append({
                    "type": "NAME_NO_OVERLAP",
                    "severity": "high",
                    "message": f"No common words between '{input_name}' and '{returned_name}'"
                })
                name_score = 0.1
            elif jaccard < 0.3:
                warnings.append({
                    "type": "NAME_LOW_SIMILARITY",
                    "severity": "medium",
                    "message": f"Low name similarity ({jaccard:.0%}) between '{input_name}' and '{returned_name}'"
                })
                name_score = 0.4
            elif jaccard < 0.5:
                name_score = 0.7

    # =========================================================================
    # CHECK 3: Ownership/Parent Company Detection
    # =========================================================================
    if owned_by:
        parent_name = owned_by.get("name", "Unknown")
        warnings.append({
            "type": "MATCHED_SUBSIDIARY",
            "severity": "low",
            "message": f"Matched org is owned by parent company: {parent_name}"
        })

    # =========================================================================
    # CHECK 4: Employee Count Discrepancy (if we have input data)
    # =========================================================================
    if input_employees and returned_employees:
        ratio = returned_employees / input_employees if input_employees > 0 else float('inf')
        if ratio > 10 or ratio < 0.1:
            warnings.append({
                "type": "EMPLOYEE_COUNT_MISMATCH",
                "severity": "medium",
                "message": f"Employee count differs significantly: input ~{input_employees}, Apollo returned {returned_employees}"
            })

    # =========================================================================
    # CHECK 5: Industry Sanity Check
    # =========================================================================
    govt_industries = {"government administration", "government", "public administration"}
    if returned_industry.lower() in govt_industries:
        # Flag if matched to government but input doesn't look governmental
        if input_domain_clean and not any(tld in input_domain_clean for tld in [".gov", ".mil"]):
            if "government" not in input_name.lower() and "state" not in input_name.lower():
                warnings.append({
                    "type": "UNEXPECTED_GOVT_MATCH",
                    "severity": "medium",
                    "message": f"Matched to government entity but input doesn't appear governmental"
                })

    # =========================================================================
    # Calculate Overall Confidence
    # =========================================================================
    confidence = (domain_score * 0.5 + name_score * 0.5)

    # Reduce confidence for each high severity warning
    high_severity_count = sum(1 for w in warnings if w.get("severity") == "high")
    confidence = max(0, confidence - (high_severity_count * 0.2))

    # Determine match quality
    if confidence >= 0.8:
        match_quality = "high"
    elif confidence >= 0.5:
        match_quality = "medium"
    elif confidence >= 0.3:
        match_quality = "low"
    else:
        match_quality = "poor"

    return {
        "match_quality": match_quality,
        "confidence": round(confidence, 2),
        "warnings": warnings,
        "comparison": {
            "input_name": input_name,
            "returned_name": returned_name,
            "input_domain": input_domain_clean,
            "returned_domain": returned_domain_clean
        }
    }


def enrich_organization(company_data):
    """
    Enrich a single organization using Apollo Organization Enrichment API.

    GET https://api.apollo.io/api/v1/organizations/enrich
    """
    # Extract domain from website
    website = company_data.get("website", "")
    domain = normalize_domain(
        website.replace("https://", "").replace("http://", "").replace("www.", "").rstrip("/")
    )

    params = {
        "domain": domain
    }

    # Build input data for validation (include any fields we have from source data)
    input_data = {
        "name": company_data.get("name"),
        "domain": domain,
        "employees_in_linkedin": company_data.get("employees_in_linkedin"),
    }

    try:
        response = requests.get(
            ORG_ENRICHMENT_URL,
            headers=get_headers(),
            params=params,
            timeout=30
        )
        response.raise_for_status()
        apollo_data = response.json()

        # Validate the match
        validation = validate_org_match(input_data, apollo_data.get("organization"))

        # Determine status based on validation quality
        if validation["match_quality"] == "poor":
            status = "warning"
        elif validation["warnings"]:
            status = "success_with_warnings"
        else:
            status = "success"

        return {
            "input": {
                "name": company_data.get("name"),
                "website": company_data.get("website"),
                "domain": domain
            },
            "apollo_response": apollo_data,
            "validation": validation,
            "status": status
        }
    except requests.exceptions.RequestException as e:
        return {
            "input": {
                "name": company_data.get("name"),
                "website": company_data.get("website"),
                "domain": domain
            },
            "error": str(e),
            "status": "error"
        }


# =============================================================================
# BULK ENRICHMENT FUNCTIONS
# =============================================================================

def enrich_people_bulk(people_list):
    """
    Enrich up to 10 people using Apollo Bulk People Enrichment API.

    POST https://api.apollo.io/api/v1/people/bulk_match
    """
    # Build details array for bulk request
    details = []
    for person_data in people_list:
        detail = {
            "first_name": person_data.get("name", "").split()[0] if person_data.get("name") else None,
            "last_name": " ".join(person_data.get("name", "").split()[1:]) if person_data.get("name") and len(person_data.get("name", "").split()) > 1 else None,
            "linkedin_url": person_data.get("url"),
        }
        # Add organization name if available
        if person_data.get("current_company") and person_data["current_company"].get("name"):
            detail["organization_name"] = person_data["current_company"]["name"]
        # Remove None values
        detail = {k: v for k, v in detail.items() if v is not None}
        details.append(detail)

    payload = {
        "details": details,
        "reveal_personal_emails": REVEAL_PERSONAL_EMAILS,
        "reveal_phone_number": REVEAL_PHONE_NUMBER
    }

    try:
        response = requests.post(
            PEOPLE_BULK_ENRICHMENT_URL,
            headers=get_headers(),
            json=payload,
            timeout=60
        )
        response.raise_for_status()
        apollo_data = response.json()

        # Process results - match responses to inputs
        results = []
        matches = apollo_data.get("matches", [])

        for i, person_data in enumerate(people_list):
            match = matches[i] if i < len(matches) else None
            results.append({
                "input": {
                    "name": person_data.get("name"),
                    "linkedin_url": person_data.get("url"),
                    "company": person_data.get("current_company", {}).get("name")
                },
                "apollo_response": {"person": match} if match else {"person": None},
                "status": "success" if match else "no_match"
            })

        return results

    except requests.exceptions.RequestException as e:
        # Return error for all inputs
        return [{
            "input": {
                "name": person_data.get("name"),
                "linkedin_url": person_data.get("url"),
                "company": person_data.get("current_company", {}).get("name")
            },
            "error": str(e),
            "status": "error"
        } for person_data in people_list]


def enrich_organizations_bulk(companies_list):
    """
    Enrich up to 10 organizations using Apollo Bulk Organization Enrichment API.

    POST https://api.apollo.io/api/v1/organizations/bulk_enrich
    """
    # Build domains array for bulk request
    domains = []
    input_data_list = []

    for company_data in companies_list:
        website = company_data.get("website", "")
        domain = normalize_domain(
            website.replace("https://", "").replace("http://", "").replace("www.", "").rstrip("/")
        )
        domains.append(domain)
        input_data_list.append({
            "name": company_data.get("name"),
            "domain": domain,
            "employees_in_linkedin": company_data.get("employees_in_linkedin"),
            "website": company_data.get("website")
        })

    payload = {
        "domains": domains
    }

    try:
        response = requests.post(
            ORG_BULK_ENRICHMENT_URL,
            headers=get_headers(),
            json=payload,
            timeout=60
        )
        response.raise_for_status()
        apollo_data = response.json()

        # Process results - match responses to inputs
        results = []
        organizations = apollo_data.get("organizations", [])

        for i, input_data in enumerate(input_data_list):
            org = organizations[i] if i < len(organizations) else None

            # Validate the match
            validation = validate_org_match(input_data, org)

            # Determine status based on validation quality
            if org is None:
                status = "no_match"
            elif validation["match_quality"] == "poor":
                status = "warning"
            elif validation["warnings"]:
                status = "success_with_warnings"
            else:
                status = "success"

            results.append({
                "input": {
                    "name": input_data["name"],
                    "website": input_data["website"],
                    "domain": input_data["domain"]
                },
                "apollo_response": {"organization": org} if org else {"organization": None},
                "validation": validation,
                "status": status
            })

        return results

    except requests.exceptions.RequestException as e:
        # Return error for all inputs
        return [{
            "input": {
                "name": input_data["name"],
                "website": input_data["website"],
                "domain": input_data["domain"]
            },
            "error": str(e),
            "status": "error"
        } for input_data in input_data_list]


# =============================================================================
# PEOPLE SEARCH FUNCTIONS (for finding key people at organizations)
# =============================================================================

def enrich_people_by_ids_bulk(person_ids):
    """
    Enrich up to 10 people by Apollo person IDs using the Bulk People Enrichment API.

    POST https://api.apollo.io/api/v1/people/bulk_match
    """
    ids = [pid for pid in (person_ids or []) if pid]
    if not ids:
        return {"status": "success", "matches_by_id": {}}

    payload = {
        "details": [{"id": pid} for pid in ids[:10]],
        "reveal_personal_emails": REVEAL_PERSONAL_EMAILS,
        "reveal_phone_number": REVEAL_PHONE_NUMBER,
    }

    try:
        response = requests.post(
            PEOPLE_BULK_ENRICHMENT_URL,
            headers=get_headers(),
            json=payload,
            timeout=60
        )
        response.raise_for_status()
        apollo_data = response.json()

        matches = apollo_data.get("matches", []) or []
        matches_by_id = {}

        for match in matches:
            if isinstance(match, dict) and match.get("id"):
                matches_by_id[match["id"]] = match

        # Ensure every requested id has an entry (None if no match returned).
        for i, pid in enumerate(ids[:10]):
            if pid not in matches_by_id:
                matches_by_id[pid] = matches[i] if i < len(matches) else None

        return {"status": "success", "matches_by_id": matches_by_id}

    except requests.exceptions.RequestException as e:
        return {"status": "error", "error": str(e), "matches_by_id": {}}


def search_key_people_at_org(org_id, org_name, max_results=10):
    """
    Search for key people (executives, directors, VPs) at an organization.

    Uses People Search API - requires master API key but does NOT consume credits.

    POST https://api.apollo.io/api/v1/mixed_people/api_search
    """
    payload = {
        "organization_ids": [org_id],
        "person_seniorities": ["c_suite", "owner", "founder", "vp", "director"],
        "per_page": max_results,
        "page": 1
    }

    try:
        response = requests.post(
            PEOPLE_SEARCH_URL,
            headers=get_headers(),
            json=payload,
            timeout=30
        )
        response.raise_for_status()
        data = response.json()

        people = data.get("people", [])

        return {
            "organization": {
                "id": org_id,
                "name": org_name
            },
            "total_key_people_found": data.get("total_entries", 0),
            "people_returned": len(people),
            "key_people": [
                {
                    "id": p.get("id"),
                    "first_name": p.get("first_name"),
                    "last_name_obfuscated": p.get("last_name_obfuscated"),
                    "title": p.get("title"),
                    "seniority": p.get("seniority"),
                    "has_email": p.get("has_email", False),
                    "has_phone": p.get("has_direct_phone", False),
                    "linkedin_url": p.get("linkedin_url"),
                    "departments": p.get("departments", [])
                }
                for p in people
            ],
            "status": "success"
        }

    except requests.exceptions.RequestException as e:
        return {
            "organization": {
                "id": org_id,
                "name": org_name
            },
            "error": str(e),
            "status": "error"
        }


def main():
    print("=" * 60)
    print("Apollo.io Enrichment Script")
    print("=" * 60)
    print(f"Mode: {'BULK API' if USE_BULK_API else 'Single API'}")

    # Load data
    print(f"\nLoading profiles from {PROFILES_FILE}...")
    profiles = load_json(PROFILES_FILE)
    print(f"Loaded {len(profiles)} profiles")

    print(f"\nLoading companies from {COMPANIES_FILE}...")
    companies = load_json(COMPANIES_FILE)
    print(f"Loaded {len(companies)} companies")

    # Select samples
    sample_profiles = profiles[:SAMPLE_SIZE]
    sample_companies = companies[:SAMPLE_SIZE]

    print(f"\nSelected {len(sample_profiles)} people for enrichment:")
    for p in sample_profiles:
        print(f"  - {p.get('name')} ({p.get('current_company', {}).get('name', 'N/A')})")

    print(f"\nSelected {len(sample_companies)} organizations for enrichment:")
    for c in sample_companies:
        print(f"  - {c.get('name')} ({c.get('website', 'N/A')})")

    # Enrich people
    print("\n" + "-" * 60)
    print(f"Enriching People {'(BULK)' if USE_BULK_API else '(Single)'}...")
    print("-" * 60)

    if USE_BULK_API:
        # Process in batches of 10
        enriched_people = []
        for batch_start in range(0, len(sample_profiles), 10):
            batch = sample_profiles[batch_start:batch_start + 10]
            print(f"\nProcessing batch of {len(batch)} people...")
            results = enrich_people_bulk(batch)
            enriched_people.extend(results)
            for r in results:
                print(f"  - {r['input']['name']}: {r['status']}")
            if batch_start + 10 < len(sample_profiles):
                time.sleep(1)  # Rate limiting between batches
    else:
        enriched_people = []
        for i, person in enumerate(sample_profiles, 1):
            print(f"\n[{i}/{len(sample_profiles)}] Enriching: {person.get('name')}")
            result = enrich_person(person)
            enriched_people.append(result)
            print(f"  Status: {result['status']}")
            if result["status"] == "error":
                print(f"  Error: {result.get('error', 'Unknown error')}")
            time.sleep(1)  # Rate limiting

    # Enrich organizations
    print("\n" + "-" * 60)
    print(f"Enriching Organizations {'(BULK)' if USE_BULK_API else '(Single)'}...")
    print("-" * 60)

    if USE_BULK_API:
        # Process in batches of 10
        enriched_orgs = []
        for batch_start in range(0, len(sample_companies), 10):
            batch = sample_companies[batch_start:batch_start + 10]
            print(f"\nProcessing batch of {len(batch)} organizations...")
            results = enrich_organizations_bulk(batch)
            enriched_orgs.extend(results)
            for r in results:
                status_str = r['status']
                if r.get("validation"):
                    v = r["validation"]
                    status_str += f" (quality: {v['match_quality']}, confidence: {v['confidence']})"
                print(f"  - {r['input']['name']}: {status_str}")
                if r.get("validation", {}).get("warnings"):
                    for w in r["validation"]["warnings"]:
                        severity = w.get("severity", "info") if isinstance(w, dict) else "info"
                        msg = w.get("message", str(w)) if isinstance(w, dict) else str(w)
                        print(f"      [{severity.upper()}] {msg}")
            if batch_start + 10 < len(sample_companies):
                time.sleep(1)  # Rate limiting between batches
    else:
        enriched_orgs = []
        for i, company in enumerate(sample_companies, 1):
            print(f"\n[{i}/{len(sample_companies)}] Enriching: {company.get('name')}")
            result = enrich_organization(company)
            enriched_orgs.append(result)
            print(f"  Status: {result['status']}")
            if result["status"] == "error":
                print(f"  Error: {result.get('error', 'Unknown error')}")
            elif result.get("validation"):
                v = result["validation"]
                print(f"  Match Quality: {v['match_quality']} (confidence: {v['confidence']})")
                if v.get("warnings"):
                    for w in v["warnings"]:
                        severity = w.get("severity", "info") if isinstance(w, dict) else "info"
                        msg = w.get("message", str(w)) if isinstance(w, dict) else str(w)
                        print(f"    [{severity.upper()}] {msg}")
            time.sleep(1)  # Rate limiting

    # Search for key people at enriched organizations
    print("\n" + "-" * 60)
    print("Searching for Key People at Organizations...")
    print("-" * 60)

    key_people_results = []
    for org_result in enriched_orgs:
        # Skip orgs with errors or low-quality matches (match_quality is from our validation)
        if org_result.get("status") == "error":
            continue
        validation = org_result.get("validation", {}) or {}
        if validation.get("match_quality") in {"poor", "low"}:
            continue

        # Extract org ID and name from Apollo response
        apollo_org = org_result.get("apollo_response", {}).get("organization", {})
        if not apollo_org:
            continue

        org_id = apollo_org.get("id")
        org_name = apollo_org.get("name", org_result["input"]["name"])

        if not org_id:
            continue

        print(f"\n  Searching: {org_name}")
        search_result = search_key_people_at_org(org_id, org_name, max_results=10)

        if search_result.get("status") != "success":
            key_people_results.append(search_result)
            print(f"    Error: {search_result.get('error', 'Unknown error')}")
            time.sleep(1)  # Rate limiting
            continue

        person_ids = [p.get("id") for p in search_result.get("key_people", []) if isinstance(p, dict) and p.get("id")]
        enrich_result = enrich_people_by_ids_bulk(person_ids[:10])

        if enrich_result.get("status") != "success":
            key_people_results.append({
                "organization": search_result["organization"],
                "error": enrich_result.get("error", "People enrichment failed"),
                "status": "error"
            })
            print(f"    Error enriching people: {enrich_result.get('error', 'Unknown error')}")
            time.sleep(1)  # Rate limiting
            continue

        matches_by_id = enrich_result.get("matches_by_id", {}) or {}
        enriched_key_people = []
        for p in search_result.get("key_people", []):
            if not isinstance(p, dict):
                continue
            pid = p.get("id")
            if not pid:
                continue

            enriched = matches_by_id.get(pid)
            # Ignore low-quality people: if enrichment didn't return a person, drop it.
            if not isinstance(enriched, dict) or not enriched.get("id"):
                continue

            has_phone_raw = enriched.get("has_direct_phone", enriched.get("has_phone"))
            email_value = (
                enriched.get("email")
                or enriched.get("email_address")
                or enriched.get("work_email")
            )

            enriched_key_people.append({
                "id": enriched.get("id", pid),
                "first_name": enriched.get("first_name") or p.get("first_name"),
                "last_name": enriched.get("last_name"),
                "name": enriched.get("name"),
                "title": enriched.get("title") or p.get("title"),
                "seniority": enriched.get("seniority") or p.get("seniority"),
                "linkedin_url": enriched.get("linkedin_url") or p.get("linkedin_url"),
                "email": email_value,
                "has_email": bool(email_value) if email_value is not None else bool(enriched.get("has_email", p.get("has_email", False))),
                "has_phone": coerce_yes_no_to_bool(has_phone_raw),
                "has_phone_raw": has_phone_raw,
                "departments": enriched.get("departments", p.get("departments", [])) or [],
            })

        result = {
            "organization": search_result["organization"],
            "total_key_people_found": search_result.get("total_key_people_found", 0),
            "people_returned": search_result.get("people_returned", 0),
            "people_enriched": len(enriched_key_people),
            "key_people": enriched_key_people,
            "status": "success"
        }
        key_people_results.append(result)

        print(f"    Found {result['total_key_people_found']} key people (enriched {result['people_enriched']}/{result['people_returned']})")
        for person in result["key_people"][:5]:
            display_name = person.get("name") or f"{person.get('first_name', '')} {person.get('last_name', '')}".strip()
            print(f"      - {display_name}: {person.get('title')}")

        time.sleep(1)  # Rate limiting

    # Save results
    print("\n" + "-" * 60)
    print("Saving Results...")
    print("-" * 60)

    # Use bulk output files when bulk mode is enabled
    people_output = OUTPUT_PEOPLE_BULK if USE_BULK_API else OUTPUT_PEOPLE
    orgs_output = OUTPUT_ORGANIZATIONS_BULK if USE_BULK_API else OUTPUT_ORGANIZATIONS

    save_json(enriched_people, people_output)
    print(f"  Saved people enrichment to: {people_output}")

    save_json(enriched_orgs, orgs_output)
    print(f"  Saved organization enrichment to: {orgs_output}")

    save_json(key_people_results, OUTPUT_KEY_PEOPLE)
    print(f"  Saved key people search to: {OUTPUT_KEY_PEOPLE}")

    # Summary
    print("\n" + "=" * 60)
    print("Summary")
    print("=" * 60)
    people_success = sum(1 for p in enriched_people if p["status"] == "success")
    orgs_success = sum(1 for o in enriched_orgs if o["status"] == "success")
    orgs_warnings = sum(1 for o in enriched_orgs if o["status"] in ["warning", "success_with_warnings"])
    orgs_poor = sum(1 for o in enriched_orgs if o.get("validation", {}).get("match_quality") == "poor")
    key_people_success = sum(1 for k in key_people_results if k["status"] == "success")
    total_key_people = sum(k.get("total_key_people_found", 0) for k in key_people_results if k["status"] == "success")

    print(f"  People Enrichment: {people_success}/{len(enriched_people)} successful")
    print(f"  Organizations: {orgs_success}/{len(enriched_orgs)} high confidence matches")
    if orgs_warnings:
        print(f"  Organizations with warnings: {orgs_warnings}")
    if orgs_poor:
        print(f"  Organizations with POOR match quality (review needed): {orgs_poor}")
    print(f"  Key People Search: {key_people_success}/{len(key_people_results)} orgs searched")
    print(f"  Total Key People Found: {total_key_people}")
    print("\nDone!")


if __name__ == "__main__":
    main()
