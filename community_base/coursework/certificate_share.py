"""Share links and snippets for a course completion certificate.

One builder for every site and every course: given the certificate's public page, its course and
its issuer, ``certificate_share`` returns everything a learner needs to share the certificate
from the page they land on after receiving it:

- LinkedIn: "Add to profile" (the Licenses and certifications section, prefilled) and a feed post.
- X: a prefilled post.
- An embed snippet (HTML) for the learner's own site or blog.
- A GitHub README badge-style Markdown snippet.
- A personal page link (Markdown and plain URL) for a portfolio or link-in-bio page.

The builder is pure: no models, no requests, no settings. A site maps its own certificate record
(DTC's ``Enrollment.certificate_url``, AISL's ``CourseCertificate``, the package's
``curriculum.Certificate``) into the arguments, renders the panel with its own design system,
and keeps its per-course certificate design untouched. The package's default markup is
``community_base/coursework/_certificate_share_panel.html``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from html import escape
from urllib.parse import urlencode

LINKEDIN_ADD_TO_PROFILE = "https://www.linkedin.com/profile/add"
LINKEDIN_SHARE = "https://www.linkedin.com/sharing/share-offsite/"
X_POST = "https://x.com/intent/post"


@dataclass(frozen=True)
class CertificateShare:
    """Everything the share panel shows, as ready-to-use strings."""

    page_url: str
    image_url: str
    title: str
    linkedin_add_url: str
    linkedin_share_url: str
    x_share_url: str
    embed_html: str
    readme_markdown: str
    personal_markdown: str
    post_text: str


def _markdown_text(value: str) -> str:
    """Escape the characters that would end a Markdown link or image label."""

    return value.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def certificate_share(
    *,
    page_url: str,
    course_title: str,
    organization_name: str,
    issued_at: date | datetime | None = None,
    certificate_id: str = "",
    image_url: str = "",
    organization_linkedin_id: str = "",
    mention: str = "",
) -> CertificateShare:
    """Build the share links and snippets for one certificate.

    ``page_url`` is the absolute public certificate page (what every link points at, so a shared
    certificate always lands on a page that names the course and the issuer). ``image_url`` is an
    absolute picture of the certificate for the embed and README snippets; without one the
    snippets fall back to a text link. ``organization_linkedin_id`` makes LinkedIn show the
    issuer's logo; ``mention`` (for example ``@DataTalksClub``) is appended to the post text.
    """

    title = f"{course_title} certificate"
    profile_params: dict[str, str] = {
        "startTask": "CERTIFICATION_NAME",
        "name": course_title,
        "certUrl": page_url,
    }
    if organization_linkedin_id:
        profile_params["organizationId"] = organization_linkedin_id
    else:
        profile_params["organizationName"] = organization_name
    if issued_at is not None:
        profile_params["issueYear"] = str(issued_at.year)
        profile_params["issueMonth"] = str(issued_at.month)
    if certificate_id:
        profile_params["certId"] = certificate_id

    post_text = f"I completed {course_title} by {organization_name}."
    if mention:
        post_text = f"{post_text} Thanks {mention}!"

    alt = f"{title} from {organization_name}"
    if image_url:
        embed_html = (
            f'<a href="{escape(page_url)}" title="{escape(alt)}">'
            f'<img src="{escape(image_url)}" alt="{escape(alt)}" width="600" '
            f'style="max-width:100%;height:auto"></a>'
        )
        readme_markdown = f"[![{_markdown_text(alt)}]({image_url})]({page_url})"
    else:
        embed_html = f'<a href="{escape(page_url)}">{escape(alt)}</a>'
        readme_markdown = f"[{_markdown_text(alt)}]({page_url})"

    return CertificateShare(
        page_url=page_url,
        image_url=image_url,
        title=title,
        linkedin_add_url=f"{LINKEDIN_ADD_TO_PROFILE}?{urlencode(profile_params)}",
        linkedin_share_url=f"{LINKEDIN_SHARE}?{urlencode({'url': page_url})}",
        x_share_url=f"{X_POST}?{urlencode({'url': page_url, 'text': post_text})}",
        embed_html=embed_html,
        readme_markdown=readme_markdown,
        personal_markdown=f"- [{_markdown_text(alt)}]({page_url})",
        post_text=post_text,
    )
