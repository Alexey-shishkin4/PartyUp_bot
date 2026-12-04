from datetime import UTC, datetime
from html import escape
from math import ceil
from secrets import randbelow

from aiogram import F, Router
from aiogram.filters import Command

from app.domain.errors import DomainError
from app.domain.party_search import CONSENT, MAX_CAPACITY, statistic_labels
from app.telegram.party_notices import format_contact, format_rank
from app.telegram.states import PartyForm
from app.telegram.ui import buttons, require_profile

PAGE_SIZE = 8
BACK = [("← Лобби", "party:home")]


def offer_label(offer, incoming):
    kind = "Объединение" if offer["source_id"] else "Вступление"
    name = offer["sender"] if incoming else offer["target"]
    return f"{kind} · {name} · +{offer['size']} · итог {offer['used']}/{offer['capacity']}"


def build_party_router(party, profiles):
    router = Router(name="party_search")

    async def home(message, user, game=0, page=0):
        data = party.state(user.id, game or None)
        listings = data["lobbies"]
        page = min(page, max(0, (len(listings) - 1) // PAGE_SIZE))
        start = page * PAGE_SIZE
        own = data["mine"]
        rows = [[("Создать лобби", "party:new")]] if not own else [
            [(f"Моё лобби · {own['game']} · {own['used']}/{own['capacity']}", f"party:view:{own['id']}:0")]
        ]
        rows.append([("Фильтр по игре", "party:filter"), ("Заявки", "party:offers:0")])
        rows.extend(
            [(f"{lobby['game']} · {lobby['used']}/{lobby['capacity']} · {lobby['members'][0]['name']}",
              f"party:view:{lobby['id']}:0")] for lobby in listings[start:start + PAGE_SIZE]
        )
        paging = []
        if start:
            paging.append(("←", f"party:list:{game}:{page - 1}"))
        if start + PAGE_SIZE < len(listings):
            paging.append(("→", f"party:list:{game}:{page + 1}"))
        if paging:
            rows.append(paging)
        title = next((item["name"] for item in party.games() if item["id"] == game), "Все игры")
        empty = "\nСвободных лобби пока нет." if not listings else ""
        await message.answer(f"<b>+1 · Игровые лобби</b>\n{escape(title)}{empty}", reply_markup=buttons(rows))

    async def show_lobby(message, user, lobby, own, page=0):
        mine = own and own["id"] == lobby["id"]
        leader = lobby["leader_id"] == user.id
        ident = lobby["id"]
        page = min(page, (len(lobby["members"]) - 1) // PAGE_SIZE)
        start = page * PAGE_SIZE
        text = [f"<b>{escape(lobby['game'])} · {lobby['used']}/{lobby['capacity']}</b>"]
        rows = []
        if lobby["description"]:
            text.append(escape(lobby["description"]))
        if mine:
            remaining = datetime.fromisoformat(lobby["expires_at"]) - datetime.now(UTC)
            text.append(f"До закрытия лобби: {max(0, ceil(remaining.total_seconds() / 60))} мин.")
        text.append("")
        for member in lobby["members"][start:start + PAGE_SIZE]:
            contact = member["contact"]
            name = format_contact(contact) if contact else escape(member["name"])
            role = " · лидер" if member["id"] == lobby["leader_id"] else ""
            text.append(f"{name}{role} · мест: {member['seats']}")
            stats = " · ".join(statistic_labels(member["stats"]))
            if stats:
                text.append(escape(stats[:180]))
            if mine and leader and member["id"] != user.id:
                rows.append([(f"Исключить {member['name']}", f"party:kick:{ident}:{member['id']}")])
        paging = []
        if start:
            paging.append(("←", f"party:view:{ident}:{page - 1}"))
        if start + PAGE_SIZE < len(lobby["members"]):
            paging.append(("→", f"party:view:{ident}:{page + 1}"))
        if paging:
            rows.append(paging)
        if mine:
            rows.append([("Изменить размер компании", f"party:resize:{ident}"), ("Выйти", f"party:leave:{ident}")])
            if leader:
                if lobby["can_extend"]:
                    rows.append([("Продлить на 60 минут", f"party:extend:{ident}")])
                rows.append([("Закрыть лобби", f"party:stop:{ident}")])
        elif not own:
            rows.append([("Подать заявку", f"party:join:{ident}")])
        elif own["leader_id"] == user.id and own["game_id"] == lobby["game_id"] and own["used"] + lobby["used"] <= MAX_CAPACITY:
            rows.append([("Предложить объединение", f"party:merge:{ident}")])
        await message.answer("\n".join(text), reply_markup=buttons([*rows, BACK]))

    async def show_offers(message, user, page):
        data = party.state(user.id)
        offers = [(True, offer) for offer in data["incoming"]] + [(False, offer) for offer in data["outgoing"]]
        page = min(page, max(0, (len(offers) - 1) // PAGE_SIZE))
        start = page * PAGE_SIZE
        text, rows = ["<b>Заявки и объединения</b>"], []
        for incoming, offer in offers[start:start + PAGE_SIZE]:
            ident = offer["id"]
            text.append(("Входящее" if incoming else "Исходящее") + " · " + escape(offer_label(offer, incoming)))
            if incoming:
                if not offer["source_id"]:
                    text.append(format_rank(offer["ranks"]))
                terms = f"{offer['size']}:{offer['used']}:{offer['capacity']}"
                rows.append([(f"Принять · {offer['sender']}", f"party:accept:{ident}:{terms}"),
                             ("Отклонить", f"party:reject:{ident}")])
            else:
                rows.append([(f"Отозвать · {offer['target']}", f"party:withdraw:{ident}")])
        if not offers:
            text.append("Активных предложений нет.")
        paging = []
        if start:
            paging.append(("←", f"party:offers:{page - 1}"))
        if start + PAGE_SIZE < len(offers):
            paging.append(("→", f"party:offers:{page + 1}"))
        if paging:
            rows.append(paging)
        await message.answer("\n".join(text), reply_markup=buttons([*rows, BACK]))

    async def clear_draft(state):
        if await state.get_state() in PartyForm.__all_states_names__:
            await state.clear()

    @router.message(Command("plusone"))
    @router.message(F.text == "➕ +1")
    async def open_party(message, state):
        user = await require_profile(profiles, message)
        if user:
            await clear_draft(state)
            await home(message, user)

    async def ask_discord(message, state):
        await state.set_state(PartyForm.discord)
        await message.answer("Введи имя Discord, если хочешь поделиться им после принятия заявки.",
                             reply_markup=buttons([[("Пропустить Discord", "party:skipdiscord")], BACK]))

    async def confirm(message, state, discord=None):
        draft = await state.get_data()
        nonce = 10_000_000 + randbelow(90_000_000)
        await state.update_data(party_discord=discord, party_nonce=nonce)
        await state.set_state(PartyForm.consent)
        if draft["party_action"] == "merge":
            text = f"Итоговый состав: {draft['party_total']}/{draft['party_capacity']}.\n{CONSENT}"
        else:
            text = CONSENT
            if discord:
                text += f"\nПоделиться Discord: <b>{escape(discord)}</b>."
        await message.answer(text, reply_markup=buttons([[("Согласен, продолжить", f"party:submit:{nonce}")], BACK]))

    @router.message(PartyForm.count, F.text, ~F.text.startswith("/"))
    async def receive_count(message, state):
        user = await require_profile(profiles, message)
        if not user:
            return
        draft = await state.get_data()
        action, ident = draft["party_action"], draft["party_id"]
        values = message.text.split()
        pair = action == "create"
        if len(values) != (2 if pair else 1) or any(
            not value.isascii() or not value.isdecimal() or len(value) > 2 for value in values
        ):
            await message.answer("Введи два числа через пробел." if pair else "Введи одно целое число.")
            return
        counts = list(map(int, values))
        if min(counts) < 1 or sum(counts) > MAX_CAPACITY:
            await message.answer(f"Проверь количество мест. Допустимо до {MAX_CAPACITY} мест.")
            return
        seats = counts[0]
        if pair:
            await state.update_data(party_seats=seats, party_wanted=counts[1])
            await state.set_state(PartyForm.description)
            await message.answer("Добавь описание до 200 символов.",
                                 reply_markup=buttons([[("Пропустить описание", "party:skipdescription")], BACK]))
        elif action == "join":
            await state.update_data(party_seats=seats)
            await ask_discord(message, state)
        elif action == "merge":
            if seats < draft["party_total"]:
                await message.answer(f"Нужно как минимум {draft['party_total']} мест для обеих компаний.")
                return
            await state.update_data(party_capacity=seats)
            await confirm(message, state)
        else:
            try:
                updated = party.manage(user.id, ident, "resize", seats=seats)
            except DomainError as error:
                await message.answer(escape(str(error)), reply_markup=buttons([BACK]))
                return
            await state.clear()
            await message.answer("Размер компании обновлён." if updated else "Изменений нет.",
                                 reply_markup=buttons([[("В лобби", f"party:view:{ident}:0")], BACK]))

    @router.message(PartyForm.description, F.text, ~F.text.startswith("/"))
    async def receive_description(message, state):
        description = message.text.strip()
        if len(description) > 200:
            await message.answer("Сократи описание до 200 символов.")
            return
        await state.update_data(party_description=description)
        await ask_discord(message, state)

    @router.message(PartyForm.discord, F.text, ~F.text.startswith("/"))
    async def receive_discord(message, state):
        username = message.text.strip()
        if not 2 <= len(username) <= 32 or any(
            not char.isascii() or not (char.isalnum() or char in "_.") for char in username
        ):
            await message.answer("Введи имя Discord из 2–32 латинских букв, цифр, точек или подчёркиваний.")
            return
        await confirm(message, state, username)

    async def start_draft(message, state, user, action, ident):
        data = party.state(user.id)
        mine = data["mine"]
        target = next((lobby for lobby in data["lobbies"] if lobby["id"] == ident), None)
        prompt, total = "", 0
        if action == "game" and not mine:
            game = next((item for item in party.games(user.id) if item["id"] == ident), None)
            if game:
                notes = statistic_labels(game["stats"]) if game["stats"] else []
                prompt = "\n".join([escape(game["name"]), *map(escape, notes),
                                    "Введи два числа: сколько вас сейчас, включая тебя, и сколько игроков ищешь. Например, 3 2."])
                action = "create"
        elif action == "join" and not mine and target:
            prompt = f"Укажи размер своей компании, включая себя. Свободно мест: {target['capacity'] - target['used']}."
        elif action == "merge" and mine and target and mine["leader_id"] == user.id and mine["game_id"] == target["game_id"]:
            total = mine["used"] + target["used"]
            prompt = f"Вместе вас {total}. Введи итоговое число мест в лобби, от {total} до {MAX_CAPACITY}."
        elif action == "resize" and mine and mine["id"] == ident:
            own = next(member for member in mine["members"] if member["id"] == user.id)
            largest = mine["capacity"] - mine["used"] + own["seats"]
            prompt = f"Укажи новый размер своей компании, включая себя. Доступно до {largest} мест."
        if not prompt:
            raise DomainError("Лобби или действие больше недоступно.")
        await state.set_data({"party_action": action, "party_id": ident, "party_total": total})
        await state.set_state(PartyForm.count)
        await message.answer(prompt, reply_markup=buttons([BACK]))

    @router.callback_query(F.data.startswith("party:"))
    async def callback(query, state):
        await query.answer()
        user = profiles.user_by_telegram(query.from_user.id)
        if not user or user.banned or user.is_test:
            return
        message = query.message
        _, action, *parts = query.data.split(":")
        if any(not part.isascii() or not part.isdecimal() or len(part) > 10 for part in parts):
            return
        args = list(map(int, parts))
        ident = args[0] if args else 0
        page = args[1] if len(args) == 2 else 0
        current = await state.get_state()
        try:
            if action in {"home", "list"}:
                await clear_draft(state)
                await home(message, user, ident, page)
            elif action in {"new", "filter"}:
                await clear_draft(state)
                prefix = "party:game:" if action == "new" else "party:list:"
                rows = [[(game["name"], prefix + str(game["id"]))] for game in party.games()]
                if action == "filter":
                    rows.insert(0, [("Все игры", "party:home")])
                await message.answer("Выбери игру.", reply_markup=buttons([*rows, BACK]))
            elif action == "view":
                data = party.state(user.id)
                own = data["mine"]
                lobby = own if own and own["id"] == ident else next(
                    (card for card in data["lobbies"] if card["id"] == ident), None,
                )
                if not lobby:
                    raise DomainError("Лобби больше недоступно.")
                await show_lobby(message, user, lobby, own, page)
            elif action == "offers":
                await show_offers(message, user, ident)
            elif action in {"game", "join", "merge", "resize"}:
                await start_draft(message, state, user, action, ident)
            elif action == "skipdescription" and current == PartyForm.description.state:
                await state.update_data(party_description="")
                await ask_discord(message, state)
            elif action == "skipdiscord" and current == PartyForm.discord.state:
                await confirm(message, state)
            elif action == "submit" and current == PartyForm.consent.state:
                draft = await state.get_data()
                if ident != draft.get("party_nonce"):
                    raise DomainError("Подтверди условия в последнем сообщении о заявке.")
                target = draft["party_id"]
                discord = draft["party_discord"]
                identity = {"consent": True, "username": query.from_user.username,
                            "discord": discord, "share_discord": bool(discord)}
                if draft["party_action"] == "create":
                    target = party.create(user.id, target, draft["party_seats"], draft["party_wanted"],
                                          draft["party_description"], **identity)
                    await state.clear()
                    await message.answer("Лобби создано.",
                                         reply_markup=buttons([[("В лобби", f"party:view:{target}:0")], BACK]))
                else:
                    party.propose(user.id, target, seats=draft.get("party_seats"),
                                  capacity=draft.get("party_capacity"), **identity)
                    await state.clear()
                    await message.answer("Предложение отправлено.", reply_markup=buttons([[("Заявки", "party:offers:0")], BACK]))
            elif action in {"accept", "reject", "withdraw"}:
                if action == "accept" and len(args) != 4:
                    raise DomainError("Открой список заявок, чтобы сверить текущий состав.")
                expected = tuple(args[1:]) if action == "accept" else None
                ok = party.respond(user.id, ident, action, expected=expected)
                await message.answer("Решение сохранено." if ok else "Предложение изменилось или больше недоступно.",
                                     reply_markup=buttons([[("Заявки", "party:offers:0")], BACK]))
            elif action in {"stop", "extend", "kick", "leave"}:
                if action == "kick" and len(args) != 2:
                    return
                ok = party.manage(user.id, ident, action, peer_id=page if action == "kick" else None)
                await message.answer("Готово." if ok else "Изменений нет.", reply_markup=buttons([BACK]))
            else:
                await home(message, user)
        except DomainError as error:
            await message.answer(escape(str(error)), reply_markup=buttons([BACK]))

    return router
