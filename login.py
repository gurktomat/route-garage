"""
One-time Rivian login. Run via login.bat.

- Asks for your Rivian email and password (password hidden, never saved).
- If Rivian asks for a verification code, asks for it (from your authenticator
  app if you set one up, otherwise the text/email Rivian sends).
- Lets you pick the vehicle, then saves an encrypted session file.

Run it again any time Route Garage says the session expired.
"""

import asyncio
import getpass
import sys

from rivian import Rivian
from rivian.exceptions import (
    RivianApiException,
    RivianInvalidCredentials,
    RivianInvalidOTP,
    RivianTemporarilyLockedError,
)

from app.rivian import tokens_from
from app.token_store import save_session


async def main() -> int:
    print("Route Garage - Rivian login\n")
    email = input("Rivian email: ").strip()
    password = getpass.getpass("Rivian password (hidden, not saved): ")

    async with Rivian() as api:
        await api.create_csrf_token()
        try:
            await api.authenticate(email, password)
        except RivianInvalidCredentials:
            print("\nRivian rejected the email/password.")
            return 1
        except RivianTemporarilyLockedError:
            print("\nRivian has temporarily locked login. Wait, then retry.")
            return 1
        finally:
            del password

        if api._otp_needed:
            for attempt in range(3):
                code = input("Verification code (authenticator app, or the text/email Rivian sent): ").strip()
                try:
                    await api.validate_otp(email, code)
                    break
                except RivianInvalidOTP:
                    print("That code was rejected.")
            else:
                print("\nToo many bad codes. Run login.bat again.")
                return 1

        resp = await api.get_user_information()
        user = (await resp.json())["data"]["currentUser"]
        vehicles = user.get("vehicles") or []
        if not vehicles:
            print("\nLogged in, but no vehicles on this account.")
            return 1

        print("\nVehicles on this account:")
        for i, v in enumerate(vehicles, 1):
            info = v.get("vehicle") or {}
            print(
                f"  {i}. {v.get('name') or '(unnamed)'} - "
                f"{info.get('modelYear', '')} {info.get('model', '')} "
                f"(VIN ...{(v.get('vin') or '')[-6:]})"
            )

        choice = 1
        if len(vehicles) > 1:
            choice = int(input(f"Pick one [1-{len(vehicles)}]: ").strip())
        v = vehicles[choice - 1]
        info = v.get("vehicle") or {}

        path = save_session(
            {
                **tokens_from(api),
                "vehicle_id": v["id"],
                "vin": v.get("vin"),
                "vehicle_name": v.get("name"),
                "vehicle_model": info.get("model"),
            }
        )

    start_cmd = "start.bat" if sys.platform == "win32" else "./start.sh daemon"
    print(f"\nLogged in. Session saved to:\n  {path}")
    print(f"Start (or keep running) {start_cmd}, then open http://127.0.0.1:8000/car")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except RivianApiException as e:
        print(f"\nRivian API error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
