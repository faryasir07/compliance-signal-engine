from cse.config import Settings
from cse.crm.base import CRM, CRMRecord, SyncOutcome
from cse.crm.hubspot import HubSpotCRM
from cse.crm.local import LocalCRM


def build_crm(settings: Settings) -> CRM:
    if settings.hubspot_token:
        return HubSpotCRM(settings.hubspot_token, settings.user_agent)
    return LocalCRM()


__all__ = ["CRM", "CRMRecord", "HubSpotCRM", "LocalCRM", "SyncOutcome", "build_crm"]
