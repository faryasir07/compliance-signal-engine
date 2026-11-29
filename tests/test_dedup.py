from cse.dedup import Company, dedupe_companies, normalize_domain, normalize_name


def test_normalize_domain_variants():
    assert normalize_domain("https://www.Example.COM/path?x=1") == "example.com"
    assert normalize_domain("EXAMPLE.com:443") == "example.com"
    assert normalize_domain("www.sub.example.de.") == "sub.example.de"


def test_normalize_name_strips_legal_suffix():
    assert normalize_name("Celonis SE") == normalize_name("Celonis GmbH") == "celonis"


def test_dedupe_by_domain_board_and_fuzzy_name():
    rows = [
        Company("Celonis", "celonis.com", "DE", "SaaS", "greenhouse", "celonis"),
        Company(
            "Celonis SE", "www.celonis.de", "DE", "SaaS", "greenhouse", "celonis"
        ),  # same board
        Company("Acme GmbH", "acme.io", "DE", "SaaS", "ashby", "acme"),
        Company("ACME Gmbh.", "acme-group.io", "DE", "SaaS", "lever", "acme2"),  # fuzzy name
        Company("Acme", "acme.io", "DE", "SaaS", None, None),  # same domain
        Company("Acme UK", "acme.co.uk", "GB", "SaaS", "ashby", "acmeuk"),
    ]
    out = dedupe_companies(rows)
    assert [c.domain for c in out] == ["celonis.com", "acme.io", "acme.co.uk"]


def test_dedupe_keeps_different_companies_with_similar_prefix():
    rows = [Company("Pleo", "pleo.io", "DK"), Company("Plex", "plex.tv", "US")]
    assert len(dedupe_companies(rows)) == 2
