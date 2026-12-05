from threading import RLock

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
    def __init__(self, db: Database, *, include_test_profiles: bool = False, discord_enabled: bool = False):
        self.db = db
        # Writes that span multiple queries share a lock in the polling process.
        self.lock = RLock()
        self.steam = SteamLibrary(db, self.lock)
        self.deadlock = DeadlockProfiles(db, self.lock)
        self.fortnite = FortniteProfiles(db, self.lock)
        self.riot = RiotProfiles(db, self.lock)
        self.pubg = PubgProfiles(db, self.lock)
        self.faceit = FaceitProfiles(db, self.lock)
        self.xbox = XboxProfiles(db, self.lock)
        self.psn = PsnProfiles(db, self.lock)
        self.contacts = ContactService(db, self.lock, discord_enabled=discord_enabled)
        self.profiles = ProfileService(db, self.lock, self.steam, self.contacts)
        self.discovery = DiscoveryService(
            db, self.lock, self.profiles, include_test_profiles=include_test_profiles
        )
        self.moderation = ModerationService(db, self.lock)
        self.party = PartyFinder(db, self.lock, self.contacts)
