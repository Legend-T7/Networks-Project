"""Admin tool for the NetChat database. Stop the server before using it.

    python manage.py users            list accounts
    python manage.py delete bob       delete one account, its messages and its direct chats
    python manage.py reset            wipe everything (deletes netchat.db; a fresh one is made on next start)
"""
import os
import sys

from server.db import Database

DB_PATH = os.environ.get("NETCHAT_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "netchat.db"))


def main(argv):
    if len(argv) >= 2 and argv[1] == "reset":
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
        print("Database deleted. Everything is reset.")
    elif len(argv) >= 2 and argv[1] == "users" and os.path.exists(DB_PATH):
        names = Database(DB_PATH).list_users()
        print("\n".join(names) if names else "(no users)")
    elif len(argv) == 3 and argv[1] == "delete" and os.path.exists(DB_PATH):
        print("Deleted." if Database(DB_PATH).delete_user(argv[2]) else "No such user.")
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)
