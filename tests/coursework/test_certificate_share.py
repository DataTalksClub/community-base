import datetime
from urllib.parse import parse_qs, urlsplit

from community_base.coursework.certificate_share import certificate_share

PAGE = "https://club.example/certificates/abc/"


def test_linkedin_add_to_profile_is_prefilled():
    share = certificate_share(
        page_url=PAGE,
        course_title="ML Zoomcamp",
        organization_name="DataTalks.Club",
        issued_at=datetime.date(2026, 3, 9),
        certificate_id="abc",
    )
    parts = urlsplit(share.linkedin_add_url)
    query = parse_qs(parts.query)
    assert parts.netloc == "www.linkedin.com" and parts.path == "/profile/add"
    assert query == {
        "startTask": ["CERTIFICATION_NAME"],
        "name": ["ML Zoomcamp"],
        "certUrl": [PAGE],
        "organizationName": ["DataTalks.Club"],
        "issueYear": ["2026"],
        "issueMonth": ["3"],
        "certId": ["abc"],
    }
    assert parse_qs(urlsplit(share.linkedin_share_url).query) == {"url": [PAGE]}


def test_organization_id_replaces_name_and_mention_lands_in_post():
    share = certificate_share(
        page_url=PAGE,
        course_title="AI Hero",
        organization_name="AI Shipping Labs",
        organization_linkedin_id="123",
        mention="@AIShippingLabs",
    )
    query = parse_qs(urlsplit(share.linkedin_add_url).query)
    assert query["organizationId"] == ["123"]
    assert "organizationName" not in query
    assert "issueYear" not in query
    text = parse_qs(urlsplit(share.x_share_url).query)["text"][0]
    assert text == "I completed AI Hero by AI Shipping Labs. Thanks @AIShippingLabs!"


def test_snippets_with_and_without_image():
    with_image = certificate_share(
        page_url=PAGE,
        course_title='Data "Eng" [Zoomcamp]',
        organization_name="DataTalks.Club",
        image_url="https://cdn.example/c.png",
    )
    assert with_image.readme_markdown == (
        '[![Data "Eng" \\[Zoomcamp\\] certificate from DataTalks.Club]'
        "(https://cdn.example/c.png)](https://club.example/certificates/abc/)"
    )
    assert 'src="https://cdn.example/c.png"' in with_image.embed_html
    assert "&quot;Eng&quot;" in with_image.embed_html
    assert with_image.personal_markdown.startswith("- [Data")

    plain = certificate_share(page_url=PAGE, course_title="X", organization_name="Org")
    assert plain.readme_markdown == f"[X certificate from Org]({PAGE})"
    assert plain.embed_html == f'<a href="{PAGE}">X certificate from Org</a>'
