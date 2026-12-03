
import httpx
import json
from getpass import getpass

BASE = "https://public-api.arenyze.com/r6/api"

key = "3e8c72271776cb2e56291b0b63eb68b7de8af90d5525049c038a9da7a417440ba02ec98e421192dd9618b29166f1ecdae994a5b938b20ecf1d5fde7e7197909c"
nickname = input("Nickname: ").strip()
platform = input("Platform (uplay/psn/xbl): ").strip() or "uplay"

with httpx.Client(
        headers={"api-key": key},
        timeout=30,
) as client:

    for endpoint, extra in (
            ("profile", {}),
            ("fullstats", {"seasonYear": "all", "modes": "all"}),
    ):
        r = client.get(
            f"{BASE}/v2/{endpoint}",
            params={
                "nameOnPlatform": nickname,
                "platformType": platform,
                **extra,
            },
        )

        print(endpoint, r.status_code)

        if r.status_code == 200:
            with open(f"{endpoint}.json", "w", encoding="utf-8") as f:
                json.dump(r.json(), f, indent=2, ensure_ascii=False)
        else:
            print(r.text)
