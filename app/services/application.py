from app.persistence.database import Database

from .contacts import ContactService
from .deadlock import DeadlockProfiles
from .discovery import DiscoveryService
from .faceit import FaceitProfiles
from .fortnite import FortniteProfiles
from .moderation import ModerationService
from .party_search import PartyFinder
from .profiles import ProfileService
from .psn import PsnProfiles
from .pubg import PubgProfiles
from .riot import RiotProfiles
from .steam import SteamLibrary
from .xbox import XboxProfiles


class Services:
    def __init__(self, db: Database, *, include_test_profiles: bool = False, discord_enabled: bool = False,
                 protection=None):
        self.db = db
        self.protection = protection
        self.steam = SteamLibrary(db)
        self.deadlock = DeadlockProfiles(db)
        self.fortnite = FortniteProfiles(db)
        self.riot = RiotProfiles(db)
        self.pubg = PubgProfiles(db)
        self.faceit = FaceitProfiles(db)
        self.xbox = XboxProfiles(db)
        self.psn = PsnProfiles(db)
        self.contacts = ContactService(db, discord_enabled=discord_enabled)
        self.profiles = ProfileService(db, self.steam, self.contacts)
        self.discovery = DiscoveryService(
            db, self.profiles, include_test_profiles=include_test_profiles
        )
        self.moderation = ModerationService(db)
        self.party = PartyFinder(db, self.contacts)
