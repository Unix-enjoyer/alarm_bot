# Alarm Bot: развёртывание рядом с Basket Pay Bot

Это отдельный Docker Compose-проект `alarm_bot`, не использующий контейнер, базу, тома, сеть или `.env` проекта оплаты. Контейнер `basket_pay_bot` оставьте без изменений. Выполняйте только команды для проекта Alarm Bot в его собственной папке.

## 1. Подготовьте проект

Содержимое папки `alarm_bot` из архива — полный проект, включая рабочий Python-код и Docker-конфигурацию.

Если используете созданный GitHub-репозиторий с ветками `main`, `refactor`, `production`, добавьте новые файлы `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `DEPLOY.md`, а также обновлённые `.gitignore` и `README.txt` в ветку `production`. Храните реальные токены только в локальном `.env`, никогда не в GitHub.

На сервере нужен Docker с Compose v2 (`docker compose`). Проверьте:

```bash
docker --version
docker compose version
docker ps
```

### Вариант А — из GitHub

Если папки `~/alarm_bot` на сервере ещё нет:

```bash
cd "$HOME"
git clone --branch production https://github.com/USERNAME/alarm-bot.git alarm_bot
cd "$HOME/alarm_bot"
```

Замените `USERNAME` и название репозитория на свои. Для приватного репозитория используйте уже настроенный у вас безопасный способ авторизации GitHub. Не вставляйте секреты в URL или команды и не публикуйте их.

### Вариант Б — из архива

Распакуйте архив в отдельную папку, например `~/alarm_bot`, и перейдите в неё. Не распаковывайте его поверх папки второго бота. Внутри должны находиться `main.py`, `handlers.py`, `config.py`, `requirements.txt`, `Dockerfile`, `docker-compose.yml` и `.env.example`.

```bash
cd "$HOME/alarm_bot"
```

## 2. Настройте окружение

Перенесите уже работающий `.env` именно Alarm Bot, либо создайте новый на основе шаблона **только если файл ещё не существует**:

```bash
[ -f .env ] || cp .env.example .env
chmod 600 .env
nano .env
```

Пример содержимого (замените значения на настоящие):

```dotenv
BOT_TOKEN=ВАШ_ТОКЕН_ALARM_BOT
GROUP_CHAT_ID=-1001234567890
ALARM_INTERVAL=3
```

- У Alarm Bot и Basket Pay Bot должны быть **разные токены**.
- `GROUP_CHAT_ID` — ID админской группы Alarm Bot. Бот должен быть её администратором и иметь право отправлять сообщения.
- `.env` не копируется в Docker-образ: Compose передаёт переменные контейнеру при запуске. Не выкладывайте `.env` в GitHub.
- Остановите только прежнюю локальную/серверную копию Alarm Bot, если она использует этот же токен. Второго бота оплаты останавливать не надо.

## 3. Запуск

Проверьте конфигурацию без вывода секретов:

```bash
docker compose -p alarm_bot config --quiet
```

Соберите образ и запустите только нужный проект:

```bash
docker compose -p alarm_bot up -d --build
docker compose -p alarm_bot ps
```

В списке контейнеров должны находиться оба бота, каждый независимо от другого:

```bash
docker ps --format 'table {{.Names}}\t{{.Status}}'
```

Ожидаемые имена: `alarm_bot` и `basket_pay_bot`. Если имя `alarm_bot` уже занято другим проектом, не удаляйте чужой контейнер: проверьте, кому он принадлежит.

Логи только Alarm Bot:

```bash
docker compose -p alarm_bot logs --tail=100 -f alarm
```

Чтобы выйти из просмотра логов, нажмите Ctrl+C. Это не остановит контейнер. После успешного запуска проверьте `/start`, запуск тревоги и подтверждённую остановку в личном чате с ботом. При запуске контейнера тестовая тревога автоматически не рассылается.

## 4. Обновление и управление

Все команды выполняются из папки Alarm Bot. Не запускайте глобальную очистку Docker или остановку другого Compose-проекта.

Если проект получен из GitHub, обновите именно `production`:

```bash
cd "$HOME/alarm_bot"
git switch production
git pull --ff-only origin production
docker compose -p alarm_bot up -d --build
```

Остановка только Alarm Bot:

```bash
docker compose -p alarm_bot stop alarm
```

Повторный запуск:

```bash
docker compose -p alarm_bot start alarm
```

Перезапуск только Alarm Bot:

```bash
docker compose -p alarm_bot restart alarm
```

Проверка общей нагрузки на сервер:

```bash
docker stats --no-stream
```

## 5. Почему оба бота не конфликтуют

| Параметр | Alarm Bot | Basket Pay Bot |
|---|---|---|
| Имя проекта Compose | alarm_bot | Существующее имя не меняется |
| Контейнер | alarm_bot | basket_pay_bot |
| Python | 3.12-slim | Существующий Python 3.13 |
| Настройки | Свой .env | Свой .env |
| SQLite, файлы и тома | Не используются | Существующие data/logs/assets |
| Входящие порты | Не нужны (polling) | Не меняются |

У Alarm Bot отдельная сеть Compose по умолчанию, нет общих томов и нет опубликованных портов. Размер его логов ограничен ротацией (до трёх файлов по 10 МБ); настройка Docker daemon не меняется. Фактический запас памяти/CPU зависит от сервера, поэтому проверяйте нагрузку.

**Ограничение:** как и в проверенной локальной версии, активные тревоги находятся в памяти. Пересборка, остановка или перезапуск контейнера очищает их. Сам контейнер перезапускается автоматически при сбое, если не был остановлен вручную. Не пересобирайте его в момент активной тревоги, если это не необходимо.
