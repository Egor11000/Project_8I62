"""Выдача и отзыв прав администратора.

    python make_admin.py list                    — показать всех пользователей и админов
    python make_admin.py grant you@mail.ru       — сделать админом (по email или нику)
    python make_admin.py revoke you@mail.ru      — забрать права

Запускать на сервере, где лежит app.db. Права живут в БД (users.is_admin),
поэтому подделать их из браузера нельзя.
"""
import sys

from sqlalchemy import func, select

from main import SessionLocal, User


def find(db, who: str) -> User | None:
    w = who.strip().lower()
    return db.scalar(select(User).where((func.lower(User.email) == w) | (func.lower(User.username) == w)))


def main() -> int:
    args = sys.argv[1:]
    with SessionLocal() as db:
        if args[:1] == ["list"]:
            for u in db.scalars(select(User).order_by(User.id)):
                print(f"{u.id:>3}  {'ADMIN' if u.is_admin else '     '}  {u.username}  <{u.email}>")
            return 0
        if len(args) == 2 and args[0] in ("grant", "revoke"):
            u = find(db, args[1])
            if not u:
                print(f"Пользователь «{args[1]}» не найден. Список: python make_admin.py list")
                return 1
            u.is_admin = args[0] == "grant"
            db.commit()
            print(f"{u.username} <{u.email}>: " + ("теперь администратор" if u.is_admin else "права администратора сняты"))
            if u.is_admin:
                print("Пусть выйдет и войдёт заново (или просто обновит страницу) — появится пункт «Админка».")
            return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
