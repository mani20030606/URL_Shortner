import asyncio

from app.core.exceptions import ShortenerError
from app.core.shortener import encode_base62
from app.db.database import SessionLocal, init_db
from app.services.url_service import create_short_url, resolve_and_track_url


def main():
    init_db()
    print("=== Interactive URL Shortener Tester ===")
    print("Commands: [1] Encode number  [2] Shorten URL  [3] Lookup code  [q] Quit\n")

    while True:
        choice = input("Choose an option (1/2/3/q): ").strip().lower()

        if choice == "1":
            raw = input("Enter a non-negative integer: ").strip()
            if not raw.isdigit():
                print("Please enter a valid non-negative integer.\n")
                continue
            num = int(raw)
            print(f"Base62 result: {encode_base62(num)}\n")

        elif choice == "2":
            url = input("Enter a URL to shorten: ").strip()
            with SessionLocal() as db:
                try:
                    url_obj = create_short_url(db, url)
                    print(f"Shortened! Code: {url_obj.short_code}\n")
                except ShortenerError as exc:
                    print(f"Error: {exc}\n")

        elif choice == "3":
            code = input("Enter a short code to look up: ").strip()
            with SessionLocal() as db:
                try:
                    original = asyncio.run(resolve_and_track_url(db, None, code))
                    print(f"Original URL: {original}\n")
                except ShortenerError as exc:
                    print(f"Error: {exc}\n")

        elif choice == "q":
            print("Exiting tester.")
            break

        else:
            print("Invalid option. Pick 1, 2, 3, or q.\n")


if __name__ == "__main__":
    main()
