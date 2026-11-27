import getpass
import os
import sys

from .database import SessionLocal
from .models import User
from .auth import hash_password

username = sys.argv[1] if len(sys.argv) > 1 else "admin"
allowed = {u.strip() for u in os.getenv("ADMIN_USERNAMES", "admin").split(",") if u.strip()}
if username not in allowed:
    sys.exit(f"Логін {username} не входить до ADMIN_USERNAMES ({', '.join(sorted(allowed))})")

password = getpass.getpass("Пароль адміністратора: ")
if not 4 <= len(password) <= 72:
    sys.exit("Пароль має бути від 4 до 72 символів")

db = SessionLocal()
user = db.query(User).filter(User.username == username).first()
if user:
    user.password_hash = hash_password(password)
    print(f"Пароль користувача {username} оновлено")
else:
    db.add(User(username=username, password_hash=hash_password(password)))
    print(f"Адміністратора {username} створено")
db.commit()
db.close()
