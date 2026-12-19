import asyncio

from app.core.exceptions import ShortenerError
from app.core.shortener import encode_base62
from app.db.database import SessionLocal, engine, init_db
from app.services.url_service import create_short_url, resolve_and_track_url

LOCAL_BASE_URL = "http://localhost:8000"


async def _shorten(url: str) -> None:
    async with SessionLocal() as db:
        created = await create_short_url(db, url, service_base_url=LOCAL_BASE_URL)
        print(f"Shortened! Code: {created.url.short_code}")
        print(f"Management token (keep it to delete the link): {created.management_token}\n")


async def _lookup(code: str) -> None:
    async with SessionLocal() as db:
        original = await resolve_and_track_url(db, None, code)
        print(f"Original URL: {original}\n")


async def _run(coro) -> None:
    # Each asyncio.run() is a new event loop; pooled connections can't cross loops.
    try:
        await coro
    finally:
        await engine.dispose()


def main():
    asyncio.run(_run(init_db()))
    print("=== Interactive URL Shortener Tester ===")
    print("Commands: [1] Encode number  [2] Shorten URL  [3] Lookup code  [q] Quit\n")

    while True:
        choice = input("Choose an option (1/2/3/q): ").strip().lower()

        if choice == "1":
            raw = input("Enter a non-negative integer: ").strip()
            if not raw.isdigit():
                print("Please enter a valid non-negative integer.\n")
                continue
            print(f"Base62 result: {encode_base62(int(raw))}\n")

        elif choice in ("2", "3"):
            value = input(
                "Enter a URL to shorten: " if choice == "2" else "Enter a short code to look up: "
            ).strip()
            try:
                asyncio.run(_run(_shorten(value) if choice == "2" else _lookup(value)))
            except ShortenerError as exc:
                print(f"Error: {exc}\n")

        elif choice == "q":
            print("Exiting tester.")
            break

        else:
            print("Invalid option. Pick 1, 2, 3, or q.\n")


if __name__ == "__main__":
    main()
