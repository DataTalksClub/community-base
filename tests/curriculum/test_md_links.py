"""Tests for community_base.curriculum.md_links."""

from __future__ import annotations

from community_base.curriculum.md_links import (
    MODULE_OVERVIEW_SENTINEL,
    rewrite_cross_workshop_md_links,
    rewrite_md_links,
    rewrite_workshop_md_links,
)

COURSE_LOOKUP = {
    "fundamentals": {
        "dir_name": "01-fundamentals",
        "files": {
            "README.md": MODULE_OVERVIEW_SENTINEL,
            "01-intro.md": "intro",
            "02-setup.md": "setup",
        },
        "children": {},
    },
    "advanced": {
        "dir_name": "02-advanced",
        "files": {
            "README.md": MODULE_OVERVIEW_SENTINEL,
            "01-pipelines.md": "pipelines",
            "02-deploy.md": "deploy",
        },
        "children": {},
    },
}

NESTED_COURSE_LOOKUP = {
    "week-1": {
        "dir_name": "01-week-1",
        "files": {},
        "children": {
            "foundations": {
                "dir_name": "01-foundations",
                "files": {
                    "README.md": MODULE_OVERVIEW_SENTINEL,
                    "01-intro.md": "intro",
                    "02-deep-dive.md": "deep-dive",
                },
            },
            "bonus-topic": {
                "dir_name": "02-bonus-topic",
                "files": {
                    "README.md": MODULE_OVERVIEW_SENTINEL,
                    "01-extra.md": "extra",
                },
            },
        },
    },
    "week-3": {
        "dir_name": "03-week-3",
        "files": {},
        "children": {
            "deployment": {
                "dir_name": "01-deployment",
                "files": {
                    "01-docker.md": "docker",
                },
            },
        },
    },
}


class TestRewriteMdLinks:
    def test_sibling_md_link_resolves(self):
        result = rewrite_md_links(
            "Continue with [Setup](02-setup.md).",
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
        )
        assert result == "Continue with [Setup](/courses/python/fundamentals/setup)."

    def test_dot_slash_sibling_link_resolves(self):
        result = rewrite_md_links(
            "Continue with [Setup](./02-setup.md).",
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
        )
        assert result == "Continue with [Setup](/courses/python/fundamentals/setup)."

    def test_readme_sibling_resolves_to_module_overview(self):
        result = rewrite_md_links(
            "Back to [the overview](README.md).",
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
        )
        assert result == "Back to [the overview](/courses/python/fundamentals)."

    def test_case_insensitive_filename_match(self):
        result = rewrite_md_links(
            "Back to [overview](readme.md).",
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
        )
        assert result == "Back to [overview](/courses/python/fundamentals)."

    def test_cross_module_link_by_slug_and_dir_name(self):
        body = (
            "See [Deploy](../advanced/02-deploy.md) and "
            "[Pipelines](../02-advanced/01-pipelines.md)."
        )
        result = rewrite_md_links(
            body,
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
        )
        assert (
            result == "See [Deploy](/courses/python/advanced/deploy) and "
            "[Pipelines](/courses/python/advanced/pipelines)."
        )

    def test_cross_module_directory_link_resolves(self):
        result = rewrite_md_links(
            "Next: [Advanced](../02-advanced/#topics).",
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
        )
        assert result == "Next: [Advanced](/courses/python/advanced#topics)."

    def test_unknown_directory_link_left_untouched_without_warning(self):
        errors: list[dict[str, str]] = []
        body = "See [Code](../code/)."
        result = rewrite_md_links(
            body,
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
            sync_errors=errors,
        )
        assert result == body
        assert errors == []

    def test_anchor_and_title_preserved(self):
        body = 'See [Setup](02-setup.md#virtualenv "Env setup").'
        result = rewrite_md_links(
            body,
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
        )
        assert result == 'See [Setup](/courses/python/fundamentals/setup#virtualenv "Env setup").'

    def test_external_anchor_and_image_links_untouched(self):
        body = (
            "Read [docs](https://example.com/a.md), "
            "[section](#install), "
            "![diagram](diagram.png), "
            "![note](02-setup.md), "
            "and [script](run.py)."
        )
        result = rewrite_md_links(
            body,
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
        )
        assert result == body

    def test_fenced_code_blocks_untouched(self):
        body = (
            "See [Setup](02-setup.md).\n\n"
            "```markdown\n"
            "[Example](02-setup.md)\n"
            "```\n\n"
            "~~~md\n"
            "[Tilde](01-intro.md)\n"
            "~~~\n\n"
            "And [Intro](01-intro.md)."
        )
        result = rewrite_md_links(
            body,
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
        )
        assert "See [Setup](/courses/python/fundamentals/setup)." in result
        assert "```markdown\n[Example](02-setup.md)\n```" in result
        assert "~~~md\n[Tilde](01-intro.md)\n~~~" in result
        assert "And [Intro](/courses/python/fundamentals/intro)." in result

    def test_unresolvable_md_link_warns_and_leaves_intact(self):
        errors: list[dict[str, str]] = []
        body = "Coming soon: [Future](99-not-yet.md)."
        result = rewrite_md_links(
            body,
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
            source_path="01-fundamentals/01-intro.md",
            sync_errors=errors,
        )
        assert result == body
        assert len(errors) == 1
        assert errors[0]["file"] == "01-fundamentals/01-intro.md"
        assert "99-not-yet.md" in errors[0]["error"]

    def test_cross_course_link_warns_and_leaves_intact(self):
        errors: list[dict[str, str]] = []
        body = "[Other](../../other-course/mod/01-foo.md)"
        result = rewrite_md_links(
            body,
            course_slug="python",
            module_slug="fundamentals",
            unit_lookup=COURSE_LOOKUP,
            sync_errors=errors,
        )
        assert result == body
        assert len(errors) == 1

    def test_nested_submodule_links(self):
        body = (
            "[Deep](02-deep-dive.md), "
            "[Bonus](../02-bonus-topic/01-extra.md), "
            "[Docker](../../03-week-3/01-deployment/01-docker.md), "
            "[Bonus Dir](../02-bonus-topic/)."
        )
        result = rewrite_md_links(
            body,
            course_slug="python",
            module_slug="foundations",
            parent_module_slug="week-1",
            unit_lookup=NESTED_COURSE_LOOKUP,
        )
        assert (
            result == "[Deep](/courses/python/week-1/foundations/deep-dive), "
            "[Bonus](/courses/python/week-1/bonus-topic/extra), "
            "[Docker](/courses/python/week-3/deployment/docker), "
            "[Bonus Dir](/courses/python/week-1/bonus-topic)."
        )

    def test_empty_body_and_missing_course_slug(self):
        assert rewrite_md_links("", "python", "fundamentals", COURSE_LOOKUP) == ""
        body = "[Setup](02-setup.md)"
        assert rewrite_md_links(body, "", "fundamentals", COURSE_LOOKUP) == body


class TestWorkshopMdLinks:
    def test_workshop_sibling_link_and_title_swap(self):
        pages = {
            "10-qa.md": {"slug": "qa", "title": "Questions & Answers"},
        }
        result = rewrite_workshop_md_links(
            "See [10-qa.md](10-qa.md#top) and [Q&A](./10-qa.md).",
            workshop_slug="2026-04-21-agents",
            workshop_url_key="agents",
            page_lookup=pages,
        )
        assert result == (
            "See [Questions & Answers](/workshops/agents/qa#top) and [Q&A](/workshops/agents/qa)."
        )

    def test_cross_workshop_relative_and_github_links(self):
        lookup = {
            "2026-04-21-agents": {
                "slug": "2026-04-21-agents",
                "url_key": "agents",
                "title": "Agents",
                "url": "/workshops/agents",
                "pages": {
                    "10-qa.md": {"slug": "qa", "title": "Q&A"},
                },
            }
        }
        body = (
            "[Prev](../2026-04-21-agents/) and "
            "[QA](https://github.com/AI-Shipping-Labs/workshops/blob/main/2026/2026-04-21-agents/10-qa.md#s1)."
        )
        result = rewrite_cross_workshop_md_links(
            body,
            cross_workshop_lookup=lookup,
            workshops_repo_name="AI-Shipping-Labs/workshops",
        )
        assert result == "[Prev](/workshops/agents) and [QA](/workshops/agents/qa#s1)."
