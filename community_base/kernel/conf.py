from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

DEFAULTS = {
    "ACCOUNT_BEFORE_DELETE_HOOK": None,
    "ACCOUNT_DELETION_BLOCKER": None,
    "ACCOUNT_MERGE_HOOK": None,
    "ACCOUNT_PRIVACY_EXPORT_HOOK": None,
    "ACCOUNT_UNVERIFIED_TTL_DAYS": 7,
    "AI_BACKEND": None,
    "AI_ONBOARDING": False,
    "AI_API_KEY": "",
    "AI_BASE_URL": "https://api.anthropic.com",
    "AI_ONBOARDING_COMPLETED_HOOK": None,
    "AI_ONBOARDING_DEADLINE_SECONDS": 25,
    "AI_ONBOARDING_MAX_ATTEMPTS": 2,
    "AI_ONBOARDING_FALLBACK_URL": "/onboarding/",
    "AI_ONBOARDING_COMPLETE_URL": "/onboarding/",
    "AI_MODEL": "claude-sonnet-4-5",
    "AI_MAX_RETRIES": 2,
    "CONTENT_SOURCES": [],
    "CONTENT_SYNC_GITHUB_API_URL": "https://api.github.com",
    "CONTENT_SYNC_GITHUB_APP_ID": "",
    "CONTENT_SYNC_GITHUB_INSTALLATION_ID": "",
    "CONTENT_SYNC_GITHUB_PRIVATE_KEY": "",
    "CONTENT_SYNC_HTTP_TIMEOUT": 30,
    "CONTENT_SYNC_MAX_ARCHIVE_BYTES": 100_000_000,
    "CONTENT_SYNC_MEDIA_BACKEND": "null",
    "CONTENT_SYNC_NULL_MEDIA_URL_PREFIX": "/media/content-sync/",
    "CONTENT_SYNC_S3_BUCKET": "",
    "CONTENT_SYNC_S3_PREFIX": "content-sync",
    "CONTENT_SYNC_S3_PUBLIC_URL": "",
    "CONTENT_SYNC_S3_REGION": "",
    "DEVICE_LOGIN_TTL_SECONDS": 600,
    "DEVICE_LOGIN_POLL_INTERVAL": 5,
    "DEVICE_LOGIN_SCOPES": ["*"],
    "DEVICE_LOGIN_TOKEN_MINTER": None,
    "DEVICE_LOGIN_ADMIN_CHECK": None,
    "COMMUNITY_ELIGIBILITY": None,
    "COMMUNITY_JOINED_HOOK": None,
    "COMMENTS_MAX_BODY_LENGTH": 10_000,
    "COURSE_ACCESS_GRANTS": None,
    "COURSEWORK_ANSWER_KEYRING": "",
    "COURSEWORK_MEMBER_API_ENABLED": True,
    "COURSEWORK_STUDIO_ENABLED": True,
    "COURSEWORK_CERTIFICATE_GENERATOR": None,
    "COURSEWORK_CERTIFICATE_ISSUED": None,
    "COURSEWORK_CERTIFICATE_REISSUE_BACKEND": None,
    "COURSEWORK_DEADLINE_BACKEND": None,
    "COURSEWORK_DEADLINE_START_AT": None,
    "COURSEWORK_REMINDER_BACKEND": None,
    "COURSEWORK_DISPLAY_NAME_GENERATOR": None,
    "COURSEWORK_ENROLLMENT_PREFERENCES_UPDATED": None,
    "COURSEWORK_HOMEWORK_SUBMISSION_REJECTED": None,
    "COURSEWORK_HOMEWORK_SUBMITTED": None,
    "COURSEWORK_OPTIONAL_REVIEW_ADDED": None,
    "COURSEWORK_OPTIONAL_REVIEW_DELETED": None,
    "COURSEWORK_PEER_REVIEWS_ASSIGNED": None,
    "COURSEWORK_PEER_REVIEWS_ASSIGNMENT_FAILED": None,
    "COURSEWORK_PROJECT_DELETED": None,
    "COURSEWORK_PROJECT_CERTIFICATE_NAME_FIELD": True,
    "COURSEWORK_PROJECT_LEADERBOARD_UPDATER": None,
    "COURSEWORK_PROJECT_RESULTS_URL_BUILDER": None,
    "COURSEWORK_PROJECT_SCORED": None,
    "COURSEWORK_PROJECT_SCORING_FAILED": None,
    "COURSEWORK_PROJECT_SUBMITTED": None,
    "COURSEWORK_PROJECT_VOTE_UPDATED": None,
    "COURSEWORK_REGISTRATION_CAMPAIGN_CHANGED": None,
    "COURSEWORK_REGISTRATION_SUBMITTED": None,
    "COURSEWORK_REVIEW_SUBMITTED": None,
    "COURSEWORK_REVIEW_URL_BUILDER": None,
    "CALENDLY": False,
    "CALENDLY_WEBHOOK_MAX_BYTES": 1_000_000,
    "CALENDLY_WEBHOOK_SIGNING_KEY": "",
    "CALENDLY_WEBHOOK_TOLERANCE_SECONDS": 300,
    "SLACK_ENABLED": False,
    "SLACK_API_BASE_URL": "https://slack.com/api/",
    "SLACK_BOT_TOKEN": "",
    "SLACK_COMMUNITY_CHANNEL_IDS": [],
    "SLACK_HTTP_TIMEOUT": 10,
    "SLACK_INVITE_URL": "",
    "SLACK_INVITE_VERSION": "1",
    "SLACK_MEMBERSHIP_BATCH_SIZE": 30,
    "SLACK_MEMBERSHIP_REFRESH_DAYS": 7,
    "SLACK_TEAM_ID": "",
    "SITE_KEY": "",
    "ACCESS_POLICY": "community_base.kernel.access.OpenPolicy",
    "JOBS_BACKEND": "sync",
    "JOBS_DEFERRED_HANDLERS": (),
    "JOBS_PARALLEL_HANDLERS": (),
    "HOST_PROFILE_RESOLVER": None,
    "EVENT_URL_STYLE": "slug",
    "EVENT_PRIVACY_NOTICE_VERSION": "1",
    "EVENT_NEWSLETTER_CONSENT_VERSION": "1",
    "EVENT_BANNER_GENERATOR": None,
    "EVENT_RECORDING_PROCESSOR": None,
    "EVENT_RECORDING_READY_HOOK": None,
    "EVENT_SERIES_ENTITLEMENT_CHECK": None,
    "EVENT_ENROLLMENT_GATE": None,
    "EVENT_ENROLLMENT_SEATER": None,
    "CERTIFICATE_ORGANIZATION_LINKEDIN_ID": "",
    "CERTIFICATE_ORGANIZATION_NAME": "",
    "EVENT_SEAT_RELEASER": None,
    "EVENT_SERIES_AUDIENCE_PROVIDER": None,
    "EVENT_AUDIENCE_INVITATION_MAILER": None,
    "EVENT_WRITEUP_RESOLVER": None,
    "MAIL_BACKEND": "memory",
    "MAIL_CONTEXT_RESOLVER": "community_base.mail.context.resolve_delivery_context",
    "MAIL_PREFERENCE_RESOLVER": "community_base.accounts.preferences.resolve_mail_preference",
    "MAIL_SEQUENCE_ELIGIBILITY": None,
    "MAIL_SEND_RECORDER": None,
    "MAIL_TEMPLATE_DIR": None,
    "MAIL_TEMPLATE_OVERRIDE_LOADER": None,
    "MAIL_TEMPLATE_VERSION_RESOLVER": None,
    "MAIL_UNSUBSCRIBE_URL_BUILDER": None,
    "MAIL_VERIFY_EMAIL_URL_BUILDER": None,
    "MARKDOWN_EXTENSIONS": [],
    "ONBOARDING_ELIGIBILITY": None,
    "ONBOARDING_PLAN_STEP": None,
    "RELAY_API_KEY": "",
    "RELAY_AUDIENCE": "",
    "RELAY_BASE_URL": "",
    "RELAY_CLIENT": "",
    "RELAY_SUBMIT_ASYNC": True,
    "RELAY_WEBHOOK_SECRET": "",
    "SERVICE_ANNOUNCEMENT_ADAPTER": None,
    "SITE_URL": "",
    "STUDIO_TITLE": "Community Studio",
    "STUDIO_AUDIT_WRITER": "community_base.studio.audit.discard_audit_event",
    "STUDIO_AUTHORIZER": None,
    "STUDIO_EXTRA_CSS": (),
    "STUDIO_NAV_COLLAPSE_THRESHOLD": 24,
    "USER_TAGS_ACCESSOR": "community_base.studio.user_tags.AttributeTagsAccessor",
    "VOTING_POLL_LEVELS": {"topic": 20, "course": 30},
}


def get(name):
    """Return a validated package setting with the site override applied."""

    if name not in DEFAULTS:
        raise ImproperlyConfigured(f"Unknown COMMUNITY_BASE setting: {name}")
    configured = getattr(settings, "COMMUNITY_BASE", {}) if settings.configured else {}
    return configured.get(name, DEFAULTS[name])


def require(name):
    """Return `get(name)`, raising if the value is empty.

    For a setting whose empty default is a legal Python value but not a usable one: an
    empty `SITE_URL` still concatenates into a string, it is just a relative path nobody
    can open from a mail client. Call this instead of `get` at the point the value is
    about to be used to build something a site depends on, never at import or `ready()`
    time, so a site that does not exercise that particular feature is unaffected by
    never having configured it. See `community_base/kernel/README.md`, "Settings that
    must not degrade silently", for the rule this implements.
    """

    value = get(name)
    if not value:
        raise ImproperlyConfigured(f"COMMUNITY_BASE['{name}'] must be configured.")
    return value
