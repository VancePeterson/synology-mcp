"""Generate a new bot key and the hash to put in bots.yaml."""

import hashlib
import secrets


def main() -> None:
    key = "nasbot_" + secrets.token_urlsafe(32)
    print("Bot key (give this to the bot, shown once):")
    print(f"  {key}")
    print()
    print("bots.yaml entry:")
    print(f'  key_sha256: "{hashlib.sha256(key.encode()).hexdigest()}"')


if __name__ == "__main__":
    main()
