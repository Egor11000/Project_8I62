import os
import secrets
from datetime import date, time, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal

import bcrypt
import jwt
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr, Field, StringConstraints, field_validator
from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text, create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    selectinload,
    sessionmaker,
)

# ---------- Настройки ----------
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATABASE_URL = f"sqlite:///{(BASE_DIR / 'app.db').as_posix()}"
ALGORITHM = "HS256"
TOKEN_TTL_MINUTES = 60 * 24  # токен живёт сутки


def load_secret_key() -> str:
    """SECRET_KEY из переменной окружения, иначе случайный ключ, сохранённый в .secret_key."""
    env = os.getenv("SECRET_KEY")
    if env:
        return env
    key_file = BASE_DIR / ".secret_key"
    if key_file.exists():
        return key_file.read_text().strip()
    key = secrets.token_urlsafe(48)
    key_file.write_text(key)
    return key


SECRET_KEY = load_secret_key()

# ---------- База данных ----------
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autoflush=False)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # права администратора; выдаются только вручную: python make_admin.py <email>
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class Topic(Base):
    __tablename__ = "topics"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(50), index=True)
    body: Mapped[str] = mapped_column(Text)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    author: Mapped[User] = relationship()
    comments: Mapped[list["Comment"]] = relationship(
        back_populates="topic", order_by="Comment.id", cascade="all, delete-orphan"
    )


class Comment(Base):
    __tablename__ = "comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id"), index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    topic: Mapped[Topic] = relationship(back_populates="comments")
    author: Mapped[User] = relationship()


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    date: Mapped[str] = mapped_column(String(10))
    time: Mapped[str] = mapped_column(String(5))
    place: Mapped[str] = mapped_column(String(200))
    color: Mapped[str] = mapped_column(String(10))


class Ad(Base):
    __tablename__ = "ads"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    price: Mapped[int] = mapped_column()
    cat: Mapped[str] = mapped_column(String(50))
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# create_all только добавляет недостающие таблицы (topics, comments); users и её данные не трогает
Base.metadata.create_all(engine)
with engine.begin() as conn:
    conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS app_metadata (key TEXT PRIMARY KEY)")
    seed_needed = conn.exec_driver_sql("INSERT OR IGNORE INTO app_metadata (key) VALUES ('events_initialized')").rowcount == 1
    if seed_needed and not conn.exec_driver_sql("SELECT id FROM events LIMIT 1").first():
        for title, description, day, hour, place, color in [
            ("Знакомство с кампусом", "Экскурсия по корпусам и библиотеке", "18", "10:30", "Главный корпус", "green"),
            ("Клубы и сообщества", "Найди команду по интересам", "21", "16:00", "Студенческий центр", "blue"),
            ("Первый open mic", "Музыка, стендап и свободный микрофон", "24", "18:00", "Актовый зал", "clay"),
        ]:
            conn.exec_driver_sql("INSERT INTO events (title, description, date, time, place, color) VALUES (?, ?, ?, ?, ?, ?)", (title, description, "2026-10-" + day, hour, place, color))


def migrate() -> None:
    """create_all не добавляет колонки в уже существующие таблицы — докидываем users.is_admin вручную."""
    with engine.begin() as conn:
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(users)")}
        if "is_admin" not in cols:
            conn.exec_driver_sql("ALTER TABLE users ADD COLUMN is_admin BOOLEAN NOT NULL DEFAULT 0")


migrate()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ---------- Схемы ----------
Trimmed = Annotated[str, StringConstraints(strip_whitespace=True)]
Category = Literal["Учёба", "Документы", "Общежитие", "Студенческая жизнь", "Другое"]


class RegisterIn(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=50)]
    email: EmailStr
    password: str = Field(min_length=6, max_length=72)

    @field_validator("password")
    @classmethod
    def password_fits_bcrypt(cls, v: str) -> str:
        if len(v.encode()) > 72:  # bcrypt принимает максимум 72 байта (кириллица — 2 байта на букву)
            raise ValueError("Пароль слишком длинный")
        return v


class LoginIn(BaseModel):
    email: Trimmed
    password: str


class UserOut(BaseModel):
    id: int
    username: str
    email: str
    is_admin: bool = False

    model_config = {"from_attributes": True}


class TopicIn(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=200)]
    category: Category
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=30, max_length=20000)]


class CommentIn(BaseModel):
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5000)]


class EventIn(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5000)]
    date: date
    time: time
    place: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    color: Literal["green", "blue", "clay"] = "green"

    def values(self):
        return self.model_dump() | {"date": self.date.isoformat(), "time": self.time.strftime("%H:%M")}


class AdIn(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    price: int = Field(ge=0, le=1000000000)
    cat: Literal["Учёба", "Общежитие", "Техника", "Вещи"]


# ---------- Безопасность ----------
def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    raw = password.encode()
    if len(raw) > 72:
        return False
    try:
        return bcrypt.checkpw(raw, password_hash.encode())
    except ValueError:  # битый хеш в БД
        return False


def create_token(user: User) -> str:
    payload = {
        "sub": str(user.id),
        # claim для удобства фронтенда; сервер ему НЕ доверяет — права каждый раз берутся из БД (см. require_admin)
        "adm": bool(user.is_admin),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=TOKEN_TTL_MINUTES),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


bearer = HTTPBearer(auto_error=False)


def current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> User:
    if creds is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Нужно войти в аккаунт")
    try:
        payload = jwt.decode(creds.credentials, SECRET_KEY, algorithms=[ALGORITHM])
        user = db.get(User, int(payload["sub"]))
    except (jwt.PyJWTError, KeyError, ValueError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Сессия истекла, войди снова")
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Пользователь не найден")
    return user


def require_admin(user: User = Depends(current_user)) -> User:
    """Пускает только администраторов. Флаг читается из БД, а не из токена:
    если права отозвали, доступ пропадает сразу, не дожидаясь истечения токена."""
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Нужны права администратора")
    return user


def auth_response(user: User) -> dict:
    return {
        "access_token": create_token(user),
        "token_type": "bearer",
        "user": UserOut.model_validate(user).model_dump(),
    }


# ---------- Форум: сериализация ----------
def ms(dt: datetime) -> int:
    """datetime -> миллисекунды (так время ждёт фронтенд). SQLite отдаёт naive-время в UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def topic_dict(t: Topic, comments_count: int) -> dict:
    return {
        "id": t.id,
        "title": t.title,
        "category": t.category,
        "body": t.body,
        "author": t.author.username,
        "created": ms(t.created_at),
        "comments_count": comments_count,
    }


def topic_detail(t: Topic) -> dict:
    d = topic_dict(t, len(t.comments))
    d["comments"] = [
        {"id": c.id, "author": c.author.username, "body": c.body, "created": ms(c.created_at)}
        for c in t.comments
    ]
    return d


def load_topic(db: Session, topic_id: int) -> Topic | None:
    return db.scalar(
        select(Topic)
        .options(selectinload(Topic.author), selectinload(Topic.comments).selectinload(Comment.author))
        .where(Topic.id == topic_id)
    )


# ---------- Приложение ----------
app = FastAPI(title="Навигатор первокурсника")


@app.post("/api/register", status_code=201)
def register(data: RegisterIn, db: Session = Depends(get_db)):
    if db.scalar(select(User).where(func.lower(User.email) == data.email.lower())):
        raise HTTPException(400, "Этот email уже зарегистрирован")
    if db.scalar(select(User).where(func.lower(User.username) == data.username.lower())):
        raise HTTPException(400, "Это имя уже занято — выбери другое")
    user = User(
        username=data.username,
        email=data.email,
        password_hash=hash_password(data.password),
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:  # гонка: кто-то успел зарегистрироваться с теми же данными
        db.rollback()
        raise HTTPException(400, "Такое имя или email уже заняты")
    db.refresh(user)
    return auth_response(user)


@app.post("/api/login")
def login(data: LoginIn, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(func.lower(User.email) == data.email.lower()))
    if not user or not verify_password(data.password, user.password_hash):
        raise HTTPException(401, "Неверный email или пароль")
    return auth_response(user)


@app.get("/api/me", response_model=UserOut)
def me(user: User = Depends(current_user)):
    return user


# ---------- Форум: читать могут все, писать — только вошедшие ----------
@app.get("/api/topics")
def list_topics(db: Session = Depends(get_db)):
    rows = db.execute(
        select(Topic, func.count(Comment.id))
        .outerjoin(Comment, Comment.topic_id == Topic.id)
        .options(selectinload(Topic.author))
        .group_by(Topic.id)
        .order_by(Topic.created_at.desc(), Topic.id.desc())
    ).all()
    return [topic_dict(t, n) for t, n in rows]


@app.get("/api/topics/{topic_id}")
def get_topic(topic_id: int, db: Session = Depends(get_db)):
    t = load_topic(db, topic_id)
    if not t:
        raise HTTPException(404, "Тема не найдена")
    return topic_detail(t)


@app.post("/api/topics", status_code=201)
def create_topic(data: TopicIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = Topic(title=data.title, category=data.category, body=data.body, author_id=user.id)
    db.add(t)
    db.commit()
    return topic_detail(load_topic(db, t.id))


@app.post("/api/topics/{topic_id}/comments", status_code=201)
def add_comment(
    topic_id: int, data: CommentIn, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    if not db.get(Topic, topic_id):
        raise HTTPException(404, "Тема не найдена")
    db.add(Comment(topic_id=topic_id, author_id=user.id, body=data.body))
    db.commit()
    return topic_detail(load_topic(db, topic_id))


# ---------- Админ-панель: только для is_admin ----------
@app.delete("/api/topics/{topic_id}")
def delete_topic(topic_id: int, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    t = db.get(Topic, topic_id)
    if not t:
        raise HTTPException(404, "Тема не найдена")
    db.delete(t)  # комментарии удаляются каскадом
    db.commit()
    return {"ok": True}


@app.delete("/api/comments/{comment_id}")
def delete_comment(comment_id: int, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    c = db.get(Comment, comment_id)
    if not c:
        raise HTTPException(404, "Сообщение не найдено")
    db.delete(c)
    db.commit()
    return {"ok": True}


# ---------- Мероприятия и барахолка ----------
def event_dict(event: Event):
    return {k: getattr(event, k) for k in ("id", "title", "description", "date", "time", "place", "color")}


@app.get("/api/events")
def list_events(db: Session = Depends(get_db)):
    return [event_dict(e) for e in db.scalars(select(Event).order_by(Event.date, Event.time, Event.id))]


@app.post("/api/events", status_code=201)
def create_event(data: EventIn, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    event = Event(**data.values())
    db.add(event)
    db.commit()
    return event_dict(event)


@app.put("/api/events/{event_id}")
def edit_event(event_id: int, data: EventIn, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Мероприятие не найдено")
    for k, v in data.values().items():
        setattr(event, k, v)
    db.commit()
    return event_dict(event)


@app.delete("/api/events/{event_id}")
def delete_event(event_id: int, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Мероприятие не найдено")
    db.delete(event)
    db.commit()
    return {"ok": True}


def ad_dict(ad: Ad):
    return {"id": "ad-" + str(ad.id), "title": ad.title, "price": ad.price, "cat": ad.cat,
            "sub": ad.cat + " · от администратора", "emoji": "📦", "bg": "#E4EDE4",
            "ord": ms(ad.created_at), "author_id": ad.author_id}


@app.get("/api/ads")
def list_ads(db: Session = Depends(get_db)):
    return [ad_dict(a) for a in db.scalars(select(Ad).order_by(Ad.id.desc()))]


@app.post("/api/ads", status_code=201)
def create_ad(data: AdIn, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    ad = Ad(**data.model_dump(), author_id=user.id)
    db.add(ad)
    db.commit()
    return ad_dict(ad)


# ---------- Фронтенд (самым последним, чтобы не перекрывать /api) ----------
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
