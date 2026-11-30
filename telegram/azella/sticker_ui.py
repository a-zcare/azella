"""Admin-only private Telegram UI for confirmed sticker pack operations."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
from pathlib import Path
from types import SimpleNamespace

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import FSInputFile, InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup

from azella.stickers import MAX_ARCHIVE_BYTES, StickerRepository, StickerService, _log_sticker_failure

log = logging.getLogger(__name__)
_services: dict[str, StickerService] = {}


class StickerFlow(StatesGroup):
    waiting_title = State()
    waiting_upload = State()
    waiting_rename = State()


def get_service(app) -> StickerService:
    db = str(app.store.path)
    if db not in _services:
        configured = os.getenv("STICKER_STAGING_PATH", "").strip()
        if configured:
            root = Path(configured)
        elif db.startswith("file:"):
            root = Path("data/sticker-staging")
        else:
            root = Path(db).parent / "sticker-staging"
        _services[db] = StickerService(db, root)
    return _services[db]


def _markup(rows):
    return Markup(inline_keyboard=[[Button(text=label, callback_data=data) for label, data in row] for row in rows])


def _title(value: str) -> str:
    value = " ".join(value.split())[:64]
    return value or "Azella Stickers"


def _download_limit(bot, suffix: str) -> int:
    if suffix.casefold() == ".zip":
        api = getattr(getattr(bot, "session", None), "api", None)
        # The official hosted Bot API download limit is 20 MB. A configured
        # local Bot API server may permit larger files; our own archive cap
        # still applies in either case.
        # Telegram documents the hosted download ceiling as 20 MB (decimal).
        # Keep a small exact boundary instead of accepting a few extra bytes.
        return MAX_ARCHIVE_BYTES if getattr(api, "is_local", False) else 20_000_000
    return 10 * 1024 * 1024


def _upload_files(data: dict) -> list[str]:
    value = data.get("sticker_uploads", [])
    return [str(item) for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _pack_callback(action: str, name: str) -> str:
    # Telegram callback_data is limited to 64 bytes; full set names can use 64.
    return f"sm:{action}:{hashlib.sha256(name.encode()).hexdigest()[:16]}"


async def _authorized(app, user_id: int, bot, chat_id: int) -> bool:
    # Sticker operations are private-only. The existing ID-based RBAC service
    # remains the authority; usernames and message text are never trusted.
    if chat_id != user_id:
        return False
    try:
        return bool(await app.is_admin(user_id, bot, chat_id))
    except Exception:
        log.warning("Sticker permission check failed")
        return False


async def _enabled(app) -> bool:
    try:
        from azella.modules import enabled
        return await asyncio.to_thread(enabled,'stickers',getattr(app.store,'path',None)) and await app.store.setting("stickers_enabled", "false") == "true"
    except Exception:
        return False


def _progress_text(job):
    status = job["status"]
    labels = {"staged": "предпросмотр готов", "confirmed": "ожидает очереди", "uploading": "идёт загрузка",
              "completed": "завершено", "failed": "приостановлено с ошибкой", "cancel_requested": "отмена",
              "cancelled": "отменено", "cancelled_partial": "остановлено; уже загруженное сохранено"}
    body = f"Стикеры: {labels.get(status, status)} · {job['progress']}/{job['total']}"
    if job["status"] == "completed":
        names = json.loads(job["pack_names_json"])
        body += "\n" + "\n".join(f"https://t.me/addstickers/{name}" for name in names)
    errors = json.loads(job["errors_json"])
    if errors:
        body += "\nОшибки: " + ", ".join(errors[-3:])
    return body


async def _prepare_upload(app, message, state: FSMContext):
    user = message.from_user
    if not user or message.chat.type != "private" or not await _authorized(app, user.id, message.bot, message.chat.id):
        await state.clear()
        return await message.answer("Импорт доступен только администраторам в личном чате.")
    if not await _enabled(app):
        await state.clear()
        return await message.answer("Sticker Manager выключен. Владелец может включить его командой /setcfg stickers_enabled true.")
    document = message.document
    sticker=getattr(message,'sticker',None)
    if document is None and sticker is not None:
        if sticker.type!='regular':
            return await message.answer('Можно добавить обычный стикер. Маски и custom emoji требуют отдельного набора.')
        suffix='.tgs' if sticker.is_animated else '.webm' if sticker.is_video else '.webp'
        document=SimpleNamespace(file_id=sticker.file_id,file_size=sticker.file_size,file_name='telegram-sticker'+suffix)
    if not document:
        return await message.answer("Пришли ZIP, PNG, WebP, TGS или WebM документом. /stickers_cancel — отмена.")
    suffix = Path(document.file_name or "").suffix.casefold()
    limit = _download_limit(message.bot, suffix)
    if document.file_size is not None and document.file_size > limit:
        if suffix == ".zip" and not getattr(getattr(getattr(message.bot, "session", None), "api", None), "is_local", False):
            return await message.answer("Telegram Bot API не скачивает файлы ZIP больше 20 MB. Имя набора и режим импорта сохранены: пришли несколько ZIP меньшего размера либо используй настроенный локальный Bot API Server.")
        return await message.answer("Файл больше допустимого лимита для этого формата. Имя набора и режим импорта сохранены; пришли файл меньшего размера.")
    filename = Path(document.file_name or "sticker.zip").name
    if Path(filename).suffix.casefold() not in (".zip", ".png", ".webp", ".tgs", ".webm"):
        return await message.answer("Формат не поддерживается. Пришли ZIP, PNG, WebP, TGS или WebM.")
    data = await state.get_data()
    service = get_service(app)
    inbox = service.staging_root / "incoming"
    if service.staging_root.is_symlink() or inbox.is_symlink():
        return await message.answer("Не удалось безопасно открыть временную папку импорта.")
    inbox.mkdir(parents=True, exist_ok=True, mode=0o700)
    if inbox.is_symlink() or not inbox.is_dir():
        return await message.answer("Не удалось безопасно открыть временную папку импорта.")
    os.chmod(inbox, 0o700)
    target = inbox / (secrets.token_hex(16) + Path(filename).suffix.casefold())
    keep_target = False
    try:
        current_uploads = _upload_files(data)
        total_size = sum(Path(p).stat().st_size for p in current_uploads if Path(p).is_file())
        if len(current_uploads) >= 10 or total_size + (document.file_size or 0) > MAX_ARCHIVE_BYTES:
            return await message.answer("За одну операцию можно добавить не более 10 файлов и 32 MiB. Указание названия сохранено.")
        file = await message.bot.get_file(document.file_id)
        if getattr(file, "file_size", None) is not None and file.file_size > limit:
            if suffix == ".zip" and not getattr(getattr(getattr(message.bot, "session", None), "api", None), "is_local", False):
                raise ValueError("Telegram Bot API не скачивает файлы ZIP больше 20 MB")
            raise ValueError("Файл больше допустимого лимита для этого формата")
        # Create the destination without following a path planted between the
        # symlink check and download. The Telegram source remains untouched.
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as output:
            await message.bot.download_file(file.file_path, destination=output)
        if target.stat().st_size > limit:
            raise ValueError("Полученный файл превысил допустимый размер")
        if total_size + target.stat().st_size > MAX_ARCHIVE_BYTES:
            raise ValueError("Общий размер загрузок в этой операции превышает 32 MiB")
        current_uploads.append(str(target))
        upload_names = list(data.get("sticker_upload_names", []))
        upload_names.append(filename)
        keep_target = True
        await state.update_data(sticker_uploads=current_uploads, sticker_upload_names=upload_names,
                                sticker_last_message_id=message.message_id,
                                sticker_upload_bytes=total_size + target.stat().st_size)
        return await message.answer(
            f"Файл принят ({len(current_uploads)}/10). Можно отправить ещё ZIP или нажать «Подготовить предпросмотр».",
            reply_markup=_markup([[('Подготовить предпросмотр','sm:finish:ready')], [('Отмена','sm:finish:cancel')]]))
    except Exception as exc:
        _log_sticker_failure("Sticker archive preparation failed", exc)
        safe_message = str(exc) if isinstance(exc, ValueError) else "Не удалось подготовить файл. Проверь формат и попробуй ещё раз."
        return await message.answer(safe_message[:350] + " Имя набора и ранее принятые ZIP сохранены; можно повторить загрузку.")
    finally:
        if not keep_target:
            try: target.unlink(missing_ok=True)
            except OSError: pass


def _remove_uploads(data: dict, staging_root: Path) -> None:
    inbox = staging_root / "incoming"
    if inbox.is_symlink():
        return
    for value in _upload_files(data):
        path = Path(value)
        try:
            if path.parent.resolve() == inbox.resolve() and path.is_file() and not path.is_symlink():
                path.unlink()
        except OSError:
            log.warning("Sticker temporary upload cleanup failed")


def _remove_upload(path: str, staging_root: Path) -> None:
    inbox = staging_root / "incoming"
    candidate = Path(path)
    try:
        if not inbox.is_symlink() and candidate.parent.resolve() == inbox.resolve() and candidate.is_file() and not candidate.is_symlink():
            candidate.unlink()
    except OSError:
        log.warning("Sticker temporary upload cleanup failed")


def install(app):
    router = Router(name="azella_sticker_manager")
    service = lambda: get_service(app)
    repo = lambda: service().repo

    async def start_import(m, state, *, user_id=None, title=None, mode="create", target_name=None):
        user_id = user_id or (m.from_user.id if m.from_user else None)
        if not user_id or m.chat.type != "private" or not await _authorized(app, user_id, m.bot, m.chat.id):
            return await m.answer("Управлять стикерами можно только администратору в личном чате.")
        if not await _enabled(app):
            return await m.answer("Sticker Manager выключен. Владелец может включить его командой /setcfg stickers_enabled true.")
        # Starting a new flow must not silently carry files from an abandoned
        # upload into a different pack. Keep an explicitly supplied title.
        previous = await state.get_data()
        _remove_uploads(previous, service().staging_root)
        await state.clear()
        await state.update_data(title=title, mode=mode, target_name=target_name)
        await state.set_state(StickerFlow.waiting_upload)
        return await m.answer("Пришли обычный стикер Telegram, ZIP или отдельный PNG/WebP/TGS/WebM документом. Ничего не загрузится в Telegram до подтверждения кнопкой «Создать». /stickers_cancel — отмена.")

    async def menu(m):
        if not m.from_user or not await _authorized(app, m.from_user.id, m.bot, m.chat.id):
            return await m.answer("Эта панель доступна только администратору в личном чате.")
        status = "включён" if await _enabled(app) else "выключен — по умолчанию выключен"
        rows = [[("➕ Создать пак", "sm:help:new"), ("📦 Импорт ZIP", "sm:help:import")],
                [("📋 Мои паки", "sm:help:list"), ("📊 Статус", "sm:help:status")],
                [("➕ Добавить в пак", "sm:help:add"), ("✏️ Переименовать", "sm:help:edit")]]
        return await m.answer(f"🎨 Sticker Manager · {status}\nПубличный набор создаётся только после отдельного подтверждения.", reply_markup=_markup(rows))

    router.message.register(menu,Command('stickers'))
    app.open_sticker_menu=menu

    @router.message(Command("stickers_new"))
    async def new(m, state: FSMContext):
        title = (m.text or "").partition(" ")[2].strip()
        if not title:
            if not m.from_user or m.chat.type != "private" or not await _authorized(app, m.from_user.id, m.bot, m.chat.id):
                return await m.answer("Нет доступа.")
            if not await _enabled(app): return await m.answer("Sticker Manager выключен. Включение: /setcfg stickers_enabled true")
            await state.set_state(StickerFlow.waiting_title)
            return await m.answer("Напиши название набора. /stickers_cancel — отмена.")
        return await start_import(m, state, title=_title(title))

    @router.message(StickerFlow.waiting_title, F.text & ~F.text.startswith("/"))
    async def title_text(m, state: FSMContext):
        await state.update_data(title=_title(m.text or ""))
        await state.set_state(StickerFlow.waiting_upload)
        return await m.answer("Теперь пришли ZIP или стикер документом. /stickers_cancel — отмена.")

    @router.message(Command("stickers_import"))
    async def import_command(m, state: FSMContext):
        arg = (m.text or "").partition(" ")[2].strip()
        return await start_import(m, state, title=_title(arg) if arg else None)

    @router.message(StickerFlow.waiting_upload, F.document)
    async def uploaded(m, state: FSMContext):
        return await _prepare_upload(app, m, state)

    @router.message(StickerFlow.waiting_upload, F.sticker)
    async def native_sticker(m,state:FSMContext):
        return await _prepare_upload(app,m,state)

    @router.message(StickerFlow.waiting_upload, F.photo)
    async def photo_requires_document(m, state: FSMContext):
        return await m.answer("Отправь стикер именно документом, чтобы Telegram не сжал PNG/WebP и не изменил его формат. Фон Azella не удаляет.")

    @router.message(StickerFlow.waiting_upload, F.text & ~F.text.startswith("/"))
    async def waiting_upload_text(m):
        return await m.answer("Жду ZIP, PNG, WebP, TGS или WebM, отправленный документом. /stickers_cancel — отмена.")

    @router.message(Command("stickers_list"))
    async def list_packs(m):
        if not m.from_user or not await _authorized(app, m.from_user.id, m.bot, m.chat.id): return await m.answer("Нет доступа.")
        try:
            packs = await service().verified_packs(m.bot, m.from_user.id)
        except Exception as exc:
            log.warning("Sticker set verification failed (%s)", type(exc).__name__)
            return await m.answer("Не удалось проверить пакеты Telegram. Повтори позже.")
        if not packs: return await m.answer("Созданных Azella наборов пока нет.")
        return await m.answer("\n".join(f"• {p['title']} · {p['item_count']} · {p['url']}" for p in packs)[:3900])

    @router.message(Command("stickers_add"))
    async def add_command(m, state: FSMContext):
        if not m.from_user or not await _authorized(app, m.from_user.id, m.bot, m.chat.id): return await m.answer("Нет доступа.")
        packs = await asyncio.to_thread(repo().packs, m.from_user.id)
        if not packs: return await m.answer("Сначала создай пак командой /stickers_new.")
        return await m.answer("Выбери созданный Azella набор:", reply_markup=_markup([[(p["title"][:30], _pack_callback("select_add", p["name"]))] for p in packs[:20]]))

    @router.message(Command("stickers_edit"))
    async def edit_command(m):
        if not m.from_user or not await _authorized(app, m.from_user.id, m.bot, m.chat.id): return await m.answer("Нет доступа.")
        packs = await asyncio.to_thread(repo().packs, m.from_user.id)
        if not packs: return await m.answer("Нет созданных Azella наборов для изменения.")
        return await m.answer("Выбери созданный Azella набор:", reply_markup=_markup([[(p["title"][:30], _pack_callback("select_edit", p["name"]))] for p in packs[:20]]))

    @router.message(Command("stickers_status"))
    async def status(m):
        if not m.from_user or not await _authorized(app, m.from_user.id, m.bot, m.chat.id): return await m.answer("Нет доступа.")
        job = await asyncio.to_thread(repo().latest, m.from_user.id)
        if not job: return await m.answer("Задач Sticker Manager пока нет.")
        controls = [[("Возобновить", f"sm:retry:{job['job_id']}")]] if job["status"] == "failed" else []
        return await m.answer(_progress_text(job), reply_markup=_markup(controls) if controls else None)

    @router.message(Command("stickers_cancel"))
    async def cancel_command(m, state: FSMContext):
        data = await state.get_data()
        if m.from_user and m.chat.type == "private" and await _authorized(app, m.from_user.id, m.bot, m.chat.id):
            _remove_uploads(data, service().staging_root)
        await state.clear()
        if not m.from_user or not await _authorized(app, m.from_user.id, m.bot, m.chat.id): return await m.answer("Нет доступа.")
        job = await asyncio.to_thread(repo().latest, m.from_user.id, True)
        if not job: return await m.answer("Активной операции нет.")
        result = await service().cancel(job["job_id"], m.from_user.id)
        return await m.answer("Отменено. Уже загруженные стикеры и пак останутся в Telegram." if result else "Операцию нельзя отменить в текущем состоянии.")

    @router.callback_query(F.data.startswith("sm:"))
    async def callback(c, state: FSMContext):
        m = c.message
        if not m or not await _authorized(app, c.from_user.id, c.bot, m.chat.id):
            return await c.answer("Нет доступа", show_alert=True)
        parts = c.data.split(":", 2)
        if len(parts) != 3: return await c.answer("Некорректная кнопка", show_alert=True)
        action, ident = parts[1], parts[2]
        if not await _enabled(app) and action != "cancel":
            return await c.answer("Sticker Manager выключен", show_alert=True)
        if action == "finish":
            data = await state.get_data()
            if ident == "cancel":
                _remove_uploads(data, service().staging_root)
                await state.clear()
                await c.answer("Отменено")
                return await m.edit_text("Импорт отменён. Набор не создавался.")
            if ident == "drop_last":
                uploads = _upload_files(data)
                if not uploads:
                    return await c.answer("Нет файлов для удаления", show_alert=True)
                _remove_upload(uploads.pop(), service().staging_root)
                names = list(data.get("sticker_upload_names", []))
                if names: names.pop()
                await state.update_data(sticker_uploads=uploads, sticker_upload_names=names)
                await c.answer("Последний файл удалён из черновика")
                return await m.edit_text(f"Черновик: {len(uploads)} файлов. Отправь исправленный ZIP или отмени импорт.",
                    reply_markup=_markup([[('Подготовить предпросмотр','sm:finish:ready')], [('Отмена','sm:finish:cancel')]]))
            if ident != "ready":
                return await c.answer("Кнопка устарела", show_alert=True)
            uploads = _upload_files(data)
            if not uploads:
                return await c.answer("Сначала отправь ZIP или стикер документом", show_alert=True)
            names = data.get("sticker_upload_names", [])
            title = _title(data.get("title") or (Path(names[0]).stem if names else "Azella Stickers"))
            await c.answer("Проверяю файлы без обращения к AI")
            try:
                job, created, inspection = await service().prepare_many(
                    uploads, owner_id=c.from_user.id, chat_id=m.chat.id,
                    source_message_id=int(data.get("sticker_last_message_id", m.message_id)),
                    title=title, mode=data.get("mode", "create"), target_name=data.get("target_name"))
            except Exception as exc:
                _log_sticker_failure("Sticker archive preparation failed", exc)
                return await m.edit_text((str(exc) if isinstance(exc, ValueError) else
                    "Не удалось проверить архив. Исправь файл или отправь его повторно; состояние импорта сохранено.")[:850],
                    reply_markup=_markup([[('Убрать последний файл','sm:finish:drop_last')], [('Отмена','sm:finish:cancel')]]))
            if not created:
                _remove_uploads(data, service().staging_root)
                await state.clear()
                return await m.edit_text("Эти стикеры уже обрабатывались.\n" + _progress_text(job))
            _remove_uploads(data, service().staging_root)
            await state.clear()
            count = len(inspection.assets)
            split_count = (count + 119) // 120
            body = (f"Найдено {count + len(inspection.duplicates) + len(inspection.errors)} стикеров.\n"
                    f"Готово к загрузке: {count}.\nТребуют исправления: {len(inspection.errors)}.\n"
                    f"Дубликаты пропущены: {len(inspection.duplicates)}.\nНазвание: {title}.")
            if split_count > 1:
                body += f"\nПотребуется {split_count} наборов по ограничению Telegram (до 120 в каждом); разделение будет отдельно подтверждено."
            if inspection.ignored:
                body += f"\nПропущено неподдерживаемых файлов: {len(inspection.ignored)}."
            if any(asset.warnings for asset in inspection.assets):
                body += "\nЕсть предупреждения: фон не удалялся, а видеоформат дополнительно проверит Telegram."
            controls = [[("Предпросмотр", f"sm:preview:{job['job_id']}"), ("Ошибки", f"sm:errors:{job['job_id']}")],
                        [("Создать", f"sm:create:{job['job_id']}"), ("Отмена", f"sm:cancel:{job['job_id']}")]]
            await m.edit_text(body, reply_markup=_markup(controls))
            from azella_core.catalog_storage import transaction
            def bind():
                with transaction(app.store.path) as db:
                    db.execute("UPDATE sticker_jobs SET status_message_id=?,updated_at=? WHERE job_id=? AND owner_id=?",
                               (m.message_id, __import__("time").time(), job["job_id"], c.from_user.id))
            await asyncio.to_thread(bind)
            return
        if action == "help":
            await c.answer()
            if ident == "new": return await start_import(m, state, user_id=c.from_user.id)
            if ident == "import": return await start_import(m, state, user_id=c.from_user.id)
            if ident == "list": return await m.answer("Используй /stickers_list")
            if ident == "status": return await m.answer("Используй /stickers_status")
            if ident == "add": return await m.answer("Используй /stickers_add")
            if ident == "edit": return await m.answer("Используй /stickers_edit")
        if action in ("preview", "errors", "create", "split", "cancel", "retry"):
            if not re.fullmatch(r"[0-9a-f]{32}", ident): return await c.answer("Кнопка повреждена", show_alert=True)
            job = await asyncio.to_thread(repo().get, ident)
            if not job or job["owner_id"] != c.from_user.id or job["chat_id"] != m.chat.id:
                return await c.answer("Кнопка устарела или принадлежит другому пользователю", show_alert=True)
            if action == "errors":
                await c.answer()
                errors = json.loads(job["errors_json"])
                warnings = [f"{a['filename']}: {w}" for a in json.loads(job["manifest_json"]) for w in a.get("warnings", [])]
                text = "Ошибки проверки:\n" + ("\n".join(errors) if errors else "Ошибок нет.")
                if warnings: text += "\n\nПредупреждения:\n" + "\n".join(warnings)
                return await m.answer(text[:3900])
            if action == "preview":
                await c.answer()
                assets = json.loads(job["manifest_json"])
                for asset in assets[:5]:
                    try:
                        file = FSInputFile(asset["path"], filename=Path(asset["filename"]).name)
                        if asset["format"] == "static" and Path(asset["path"]).suffix.casefold() == ".png":
                            await c.bot.send_photo(m.chat.id, file)
                        else:
                            await c.bot.send_sticker(m.chat.id, file)
                    except Exception as exc:
                        log.warning("Sticker preview failed (%s)", type(exc).__name__)
                        await m.answer("Telegram не смог показать этот формат в предпросмотре; проверка файла пройдена.")
                        break
                if len(assets) > 5: await m.answer(f"Предпросмотр показал 5 из {len(assets)} файлов.")
                return
            if action == "cancel":
                if job["status"] != "staged": return await c.answer("Операция уже началась или завершена", show_alert=True)
                await asyncio.to_thread(repo().update, ident, status="cancelled")
                await c.answer("Отменено")
                return await m.edit_text("Импорт отменён. Набор не создавался.")
            if action == "create":
                count = job["total"]
                if count > 120:
                    if job["mode"] == "add":
                        return await c.answer("В выбранный набор нельзя добавить больше 120 стикеров за одну операцию; создай новый пак", show_alert=True)
                    await c.answer()
                    return await m.edit_text(f"В наборе максимум 120 стикеров. Для {count} файлов потребуется {(count+119)//120} публичных паков. Подтвердить разделение?",
                        reply_markup=_markup([[('Подтвердить разделение', f'sm:split:{ident}')],[('Отмена',f'sm:cancel:{ident}')]]))
                if not await asyncio.to_thread(repo().confirm, ident, c.from_user.id, m.chat.id, m.message_id, split=False):
                    return await c.answer("Предпросмотр уже обработан", show_alert=True)
                await c.answer("Загрузка поставлена в очередь")
                service().start(c.bot, ident)
                return
            if action == "split":
                if job["status"] != "staged" or job["total"] <= 120:
                    return await c.answer("Подтверждение разделения больше не требуется", show_alert=True)
                if not await asyncio.to_thread(repo().confirm, ident, c.from_user.id, m.chat.id, m.message_id, split=True):
                    return await c.answer("Операция уже обработана", show_alert=True)
                await c.answer("Разделение подтверждено; загрузка поставлена в очередь")
                return service().start(c.bot, ident)
            if action == "retry":
                if job["status"] not in ("failed", "uploading"): return await c.answer("Эту задачу нельзя возобновить", show_alert=True)
                await asyncio.to_thread(repo().update, ident, status="confirmed")
                await c.answer("Возобновляю с сохранённого прогресса")
                service().start(c.bot, ident)
                return
        if action == "select_add":
            packs = await asyncio.to_thread(repo().packs, c.from_user.id)
            pack = next((p for p in packs if _pack_callback("select_add", p["name"]) == c.data), None)
            if not pack: return await c.answer("Набор недоступен", show_alert=True)
            await c.answer()
            return await start_import(m, state, user_id=c.from_user.id, mode="add", target_name=pack["name"])
        if action == "select_edit":
            packs = await asyncio.to_thread(repo().packs, c.from_user.id)
            pack = next((p for p in packs if _pack_callback("select_edit", p["name"]) == c.data), None)
            if not pack: return await c.answer("Набор недоступен", show_alert=True)
            await state.update_data(rename=pack["name"])
            await state.set_state(StickerFlow.waiting_rename)
            await c.answer()
            return await m.answer("Напиши новое название набора (1–64 символа).")
        return await c.answer("Неизвестное действие", show_alert=True)

    @router.message(StickerFlow.waiting_rename, F.text & ~F.text.startswith("/"))
    async def rename_text(m, state: FSMContext):
        if not m.from_user or m.chat.type != "private" or not await _authorized(app, m.from_user.id, m.bot, m.chat.id):
            await state.clear(); return await m.answer("Нет доступа.")
        data = await state.get_data(); name = data.get("rename")
        packs = await asyncio.to_thread(repo().packs, m.from_user.id)
        pack = next((p for p in packs if p["name"] == name), None)
        title = _title(m.text or "")
        if not pack or not await _enabled(app):
            await state.clear(); return await m.answer("Набор больше недоступен или Sticker Manager выключен.")
        try:
            await m.bot.set_sticker_set_title(name=name, title=title)
            from azella_core.catalog_storage import transaction
            def update():
                with transaction(app.store.path) as db: db.execute("UPDATE sticker_packs SET title=?,updated_at=? WHERE name=? AND owner_id=?", (title, __import__("time").time(), name, m.from_user.id))
            await asyncio.to_thread(update)
            await state.clear()
            return await m.answer("Название набора обновлено.")
        except Exception as exc:
            log.warning("Sticker pack rename failed (%s)", type(exc).__name__)
            await state.clear()
            return await m.answer("Telegram не подтвердил переименование. Проверь /stickers_status и попробуй позже.")

    app.dp.include_router(router)
    return router
