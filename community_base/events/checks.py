from django.core.checks import Error, register

from community_base.events.audiences import audience_provider, invitation_mailer

#: An audience with nobody to mail it: every session would queue nothing.
AUDIENCE_WITHOUT_MAILER = "community_base.events.E001"


@register()
def check_audience_invitation_hooks(app_configs, **kwargs):
    del app_configs, kwargs
    if audience_provider() is not None and invitation_mailer() is None:
        return [
            Error(
                "COMMUNITY_BASE['EVENT_SERIES_AUDIENCE_PROVIDER'] is set without "
                "COMMUNITY_BASE['EVENT_AUDIENCE_INVITATION_MAILER']: a session joining a "
                "series would invite nobody.",
                obj="community_base.events",
                id=AUDIENCE_WITHOUT_MAILER,
            )
        ]
    return []
