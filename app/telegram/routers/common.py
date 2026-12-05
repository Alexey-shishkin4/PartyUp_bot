from html import escape

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo

from app.config import RESOURCES
from app.telegram.ui import buttons, menu


def build_common_router(profiles, settings, *, discord_oauth=None):
    router = Router(name="common")

    if discord_oauth:
        async def open_contacts(message):
            button = InlineKeyboardButton(text="Способы связи", web_app=WebAppInfo(url=f"{settings.miniapp_url}?view=contacts"))
            await message.answer(
                "Выбери, как с тобой связываться после взаимного лайка или при вступлении в лобби +1.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]),
            )

        router.message.register(open_contacts, Command("contacts"))
        router.message.register(open_contacts, CommandStart(deep_link=True, magic=F.args == "contacts"))

        @router.callback_query(F.data == "contacts:open")
        async def contacts_callback(callback):
            await callback.answer()
            await open_contacts(callback.message)

    @router.message(Command("miniapp"))
    async def open_miniapp(message: Message):
        if settings.miniapp_debug:
            if message.from_user.id == settings.miniapp_debug_telegram_id:
                await message.answer(f"Открой в браузере на компьютере с ботом:\n<code>{settings.miniapp_local_url}</code>")
            else:
                await message.answer("Mini App сейчас работает в локальном режиме разработки.")
            return
        if not settings.miniapp_url:
            await message.answer("Mini App пока не подключён. Подбор доступен через /find.")
            return
        button = InlineKeyboardButton(text="Открыть AltTab", web_app=WebAppInfo(url=settings.miniapp_url))
        await message.answer("Анкеты и взаимности AltTab", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]))

    @router.message(Command("privacy"))
    async def privacy(message: Message):
        discord_notice = (
            "При привязке Discord получаем ID и имя аккаунта. Токены авторизации удаляются после запроса профиля. "
            "Способы связи можно изменить, а привязку удалить через /contacts.\n\n"
            if discord_oauth else ""
        )
        await message.answer(
            "<b>Данные и видимость</b>\n"
            "Храним анкету, Telegram ID, username, ссылку Telegram на фото анкеты, предпочтения, выбор игр, реакции, жалобы и события показов. "
            "После подключения Steam храним SteamID, доступную библиотеку и игровое время для подбора. "
            "При импорте Steam передаём SteamID в OpenDota для проверки Dota 2. "
            "При наличии наигрыша в CS2 или Deadlock также запрашиваем их статистику через FACEIT (или WOK) и Deadlock API. "
            "В PostgreSQL сохраняем ранги, доступные часы, счётчики матчей и другие данные источников. "
            "Если указал наигрыш вручную, сохраняем твою оценку и точные часы отдельно от импорта.\n\n"
            "При добавлении PUBG, Fortnite или Riot передаём указанный ник или ID поставщикам статистики. "
            "При подключении Xbox передаём Gamertag в Xbox Live и храним XUID, историю игр и доступный наигрыш. "
            "При подключении PlayStation передаём Online ID в PSN и храним ID аккаунта, историю игр и доступный наигрыш. "
            "Храним игровые идентификаторы, серверы, ранги, время по режимам, матчи и источники. "
            "Привязки можно удалить через «Добавить игры» → «Управлять привязками».\n\n"
            "В +1 до закрытия лобби храним игру, описание, состав, число мест и предложения. "
            "В списке лобби показываем имена, фото и доступную статистику участников по игре. "
            "После принятия заявки или объединения участникам доступны контакты по настройкам анкеты. "
            "Внутри AltTab контакты доступны только в текущем лобби.\n\n"
            "В карточке показываем загруженное фото, имя, часовой пояс, описание и список игр с доступными рангами. "
            "Наигрыш, счётчики матчей и игровые идентификаторы остаются в базе. "
            "Людям в подборке также показываем до пяти общих с ними игр, повлиявших на подбор. "
            "Telegram ID и SteamID публично не показываем. При взаимном лайке бот и Mini App покажут выбранные способы связи. "
            "Назначенные операторы и разработчики могут просматривать и исправлять анкеты через закрытую панель; изменения журналируются. "
            "После совпадения вы общаетесь напрямую в выбранном мессенджере.\n\n"
            + discord_notice +
            f"Хранение: {escape(settings.data_location)}. Контакт: {escape(settings.operator_contact)}.\n"
            "Анкеты без активности 30 дней скрываются. /pause — пауза, /steam — отключение Steam, "
            "/photo — заменить или убрать фото, /delete — удаление анкеты и связанных записей из рабочей БД. "
            "Сами фото хранятся в Telegram; при удалении из анкеты убирается наша ссылка на фото. "
            "Доставленные сообщения и фото у адресатов остаются. "
            "Если оператор делает резервные копии, срок их удаления должен быть указан им отдельно."
        )

    @router.message(Command("about"))
    async def about(message):
        await message.answer(
            "AltTab · одна анкета, единые настройки, общие игры. 18+.\n"
            "Подбор по игровой истории: главная общая игра 60%, другие общие игры 30%, жанры 10%. "
            "При равном балле выше анкета с большим пересечением расписания.\n"
            "Отдельно доступна исследовательская модель на Steam Video Games (Tamber, Kaggle, 2017), "
            "ODbL 1.0 / DbCL 1.0.\n"
            '<a href="https://www.kaggle.com/datasets/tamber/steam-video-games">Источник данных</a> · '
            "/model — скачать модель и отчёт"
        )

    @router.message(Command("model"))
    async def download_model(message):
        await message.answer_document(
            FSInputFile(RESOURCES / "affinity.json"),
            caption=(
                "Производная база связей игр · Steam Video Games / Tamber, Kaggle. "
                "ODbL 1.0 / DbCL 1.0. Источник: https://www.kaggle.com/datasets/tamber/steam-video-games\n"
                "Лицензии: https://opendatacommons.org/licenses/odbl/1-0/ и "
                "https://opendatacommons.org/licenses/dbcl/1-0/"
            ),
        )
        await message.answer_document(
            FSInputFile(RESOURCES / "model_report.json"),
            caption="Метрики и ограничения модели игровых интересов",
        )

    @router.message(Command("cancel"))
    async def cancel(message, state: FSMContext):
        await state.clear()
        await message.answer("Вернулись в меню.", reply_markup=menu())

    @router.message(Command("delete"))
    async def delete_prompt(message, state: FSMContext):
        await state.clear()
        await message.answer(
            "Удалить анкету, подключённую игровую статистику, реакции, совпадения и черновик?",
            reply_markup=buttons([[("Удалить мои данные", "delete:yes"), ("Отмена", "delete:no")]]),
        )

    @router.callback_query(F.data.startswith("delete:"))
    async def delete_confirm(callback, state: FSMContext):
        await callback.answer()
        if callback.data == "delete:yes":
            await state.clear()
            await profiles.delete_user(callback.from_user.id)
            if discord_oauth:
                discord_oauth.clear(callback.from_user.id)
            await callback.message.answer("Данные удалены. /start — создать новую анкету.")
        else:
            await callback.message.answer("Удаление отменено.", reply_markup=menu())
        await callback.message.edit_reply_markup(reply_markup=None)

    return router
