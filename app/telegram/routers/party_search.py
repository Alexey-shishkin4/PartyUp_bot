from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.domain.errors import DomainError
from app.domain.party_search import CONSENT, statistic_labels
from app.telegram.states import PartyForm
from app.telegram.ui import buttons, require_profile

PAGE_SIZE = 8


def size_text(sizes):
    return " · ".join(f"+{size}" for size in sizes)


def build_party_router(party, profiles, cards):
    router = Router(name="party_search")

    async def home(message, user):
        data = party.state(user.id)
        ongoing = next(iter(data["searches"]), None)
        rows = [[("Текущий поиск", f"party:board:{ongoing['id']}")]] if ongoing else [[("Начать поиск", "party:new")]]
        if data["contacts"]:
            rows.append([("Открытые контакты", "party:contacts:0")])
        await message.answer(
            "<b>+1 · Поиск тиммейтов</b>\n" + ("Ищем вам тиммейтов." if ongoing else "Выбери игру для поиска."),
            reply_markup=buttons(rows),
        )

    async def contacts(message, user, page):
        saved = party.state(user.id)["contacts"]
        page = min(page, max(0, (len(saved) - 1) // PAGE_SIZE))
        start = page * PAGE_SIZE
        rows = [[InlineKeyboardButton(text=item["name"], url=item["contact"]["url"])]
                for item in saved[start:start + PAGE_SIZE]]
        paging = []
        if start:
            paging.append(InlineKeyboardButton(text="←", callback_data=f"party:contacts:{page - 1}"))
        if start + PAGE_SIZE < len(saved):
            paging.append(InlineKeyboardButton(text="→", callback_data=f"party:contacts:{page + 1}"))
        if paging:
            rows.append(paging)
        rows.append([InlineKeyboardButton(text="← Поиск +1", callback_data="party:home")])
        await message.answer("Открытые контакты" if saved else "Открытых контактов пока нет.",
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.message(Command("plusone"))
    @router.message(F.text == "➕ +1")
    async def open_party(message, state):
        user = await require_profile(profiles, message)
        if user:
            if await state.get_state() in PartyForm.__all_states_names__:
                await state.clear()
            await home(message, user)

    def size_buttons(sizes):
        return buttons([
            [(f"{'✓ ' if count in sizes else ''}+{count}", f"party:size:{count}") for count in range(1, 5)],
            [("Далее", "party:description"), ("← Назад", "party:new")],
        ])

    async def consent_prompt(message, state, description):
        await state.update_data(party_description=description)
        await state.set_state(PartyForm.consent)
        await message.answer(
            CONSENT + " Поиск действует 60 минут.",
            reply_markup=buttons([[("Согласен, начать поиск", "party:start"), ("Отмена", "party:home")]]),
        )

    @router.message(PartyForm.description, F.text, ~F.text.startswith("/"))
    async def description(message, state):
        if len(message.text.strip()) > 200:
            await message.answer("Сократи описание до 200 символов.")
        else:
            await consent_prompt(message, state, message.text.strip())

    async def board(message, search, page=0):
        matches = search["matches"]
        page = min(page, max(0, (len(matches) - 1) // PAGE_SIZE))
        start = page * PAGE_SIZE
        rows = []
        for match in matches[start:start + PAGE_SIZE]:
            labels = [match["name"]]
            if not match["available"]:
                labels.append("недоступен")
            if match["contact"]:
                labels.append("контакт открыт")
            rows.append([(" · ".join(labels), f"party:card:{match['id']}")])
        paging = []
        if start:
            paging.append(("←", f"party:board:{search['id']}:{page - 1}"))
        if start + PAGE_SIZE < len(matches):
            paging.append(("→", f"party:board:{search['id']}:{page + 1}"))
        if paging:
            rows.append(paging)
        if search["active"]:
            rows.append([("Обновить", f"party:board:{search['id']}:{page}"), ("Завершить", f"party:stop:{search['id']}")])
        if search["can_extend"]:
            rows.append([("Продлить на 60 минут", f"party:extend:{search['id']}")])
        rows.append([("← Поиски +1", "party:home")])
        await message.answer(
            f"<b>{'Ищем вам тиммейтов' if search['active'] else 'Поиск завершён'}</b>\n"
            f"{escape(search['game'])} · {size_text(search['sizes'])}\nНайдено вариантов: {len(matches)}",
            reply_markup=buttons(rows),
        )

    async def show_peer(message, search, match):
        info = [f"<b>{escape(match['name'])}</b>", f"{escape(search['game'])} · {size_text(match['sizes'])}"]
        if match["description"]:
            info.append(escape(match["description"]))
        info.extend(escape(item) for item in statistic_labels(match["stats"]))
        if not match["available"]:
            info.append("Заявка недоступна.")
        rows = []
        if match["contact"]:
            rows.append([InlineKeyboardButton(text=match["contact"]["label"], url=match["contact"]["url"])])
        elif match["available"]:
            rows.append([InlineKeyboardButton(text="Выбрать тиммейта", callback_data=f"party:choose:{match['id']}")])
        rows.append([InlineKeyboardButton(text="← Тиммейты", callback_data=f"party:board:{search['id']}")])
        await cards.send(
            message, {"id": match["player_id"], "name": match["name"], "use_default_avatar": True},
            "\n".join(info), InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data.startswith("party:"))
    async def callback(query, state):
        await query.answer()
        user = profiles.user_by_telegram(query.from_user.id)
        if not user or user.banned or user.is_test:
            return
        message = query.message
        _, action, *args = query.data.split(":")
        current = await state.get_state()
        try:
            if action == "home":
                if current in PartyForm.__all_states_names__:
                    await state.clear()
                await home(message, user)
            elif action == "new":
                if any(item["active"] for item in party.state(user.id)["searches"]):
                    await home(message, user)
                    return
                await state.set_state(PartyForm.game)
                await message.answer("Выбери игру.", reply_markup=buttons([
                    [(game["name"], f"party:game:{game['id']}")] for game in party.games()
                ] + [[("Отмена", "party:home")]]))
            elif action == "game" and current == PartyForm.game.state and args and args[0].isascii() and args[0].isdigit():
                game = next((item for item in party.games(user.id) if item["id"] == int(args[0])), None)
                if game is None:
                    raise DomainError("Выбери игру из списка.")
                await state.update_data(party_game=game["id"], party_sizes=[])
                await state.set_state(PartyForm.sizes)
                summary = [f"<b>{escape(game['name'])}</b>"]
                if game["stats"]:
                    summary.extend(escape(item) for item in statistic_labels(game["stats"]))
                summary.append("Сколько игроков ищешь? Можно выбрать несколько вариантов.")
                await message.answer("\n".join(summary), reply_markup=size_buttons([]))
            elif action == "size" and current == PartyForm.sizes.state and args and args[0] in ("1", "2", "3", "4"):
                sizes = set((await state.get_data())["party_sizes"]) ^ {int(args[0])}
                await state.update_data(party_sizes=sorted(sizes))
                await message.edit_reply_markup(reply_markup=size_buttons(sizes))
            elif action == "description" and current == PartyForm.sizes.state:
                if not (await state.get_data())["party_sizes"]:
                    raise DomainError("Выбери хотя бы одно количество игроков.")
                await state.set_state(PartyForm.description)
                await message.answer("Добавь описание до 200 символов.", reply_markup=buttons([
                    [("Пропустить", "party:skip"), ("Отмена", "party:home")],
                ]))
            elif action == "skip" and current == PartyForm.description.state:
                await consent_prompt(message, state, "")
            elif action == "start" and current == PartyForm.consent.state:
                data = await state.get_data()
                ident = party.start(user.id, data["party_game"], data["party_sizes"], data["party_description"],
                                    True, query.from_user.username)
                await state.clear()
                await board(message, next(item for item in party.state(user.id)["searches"] if item["id"] == ident))
            elif args and all(value.isascii() and value.isdigit() and len(value) <= 10 for value in args):
                ident = int(args[0])
                if action == "contacts":
                    await contacts(message, user, ident)
                    return
                if action in {"stop", "extend"}:
                    party.finish_or_extend(user.id, ident, extend=action == "extend")
                    action = "board"
                if action == "choose":
                    party.choose(user.id, ident)
                    action = "card"
                searches = party.state(user.id)["searches"]
                if action == "board":
                    search = next((item for item in searches if item["id"] == ident), None)
                    if search:
                        await board(message, search, int(args[1]) if len(args) > 1 else 0)
                    else:
                        await home(message, user)
                elif action == "card":
                    for search in searches:
                        match = next((item for item in search["matches"] if item["id"] == ident), None)
                        if match:
                            await show_peer(message, search, match)
                            break
        except DomainError as error:
            await message.answer(escape(str(error)))

    return router
