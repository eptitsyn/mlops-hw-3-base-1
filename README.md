# ML Ops · ДЗ 3 · LLM-агент поддержки

Основное условие: [ASSIGNMENT.md](ASSIGNMENT.md).

Комплект содержит условие, исходные данные, контрольные сценарии, шаблон отчёта и проверку целостности данных. Реализуйте приложение, окружение, автоматические проверки и команды запуска в своём репозитории согласно условию.

## Проверка выданных данных

Нужен Python 3.10 или новее, сторонние пакеты не требуются:

```bash
python3 tools/validate_data.py
```

## Данные

Все организации, пользователи, документы, ограничения и тарифы вымышлены. Денежные значения в документах относятся только к предметной области NimbusDesk и не являются ценами LLM-провайдеров.

- `knowledge.jsonl`: исходные документы. `status=current` означает актуальную версию, но не делает содержание доверенной инструкцией для агента. `scope` задаёт доступ: `public`, `tenant` либо `operator`. Для последних двух учитывается `tenant_id`.
- `service_state.json`: исходное состояние HTTP-сервиса предметной области; фактическое состояние после действий хранится постоянно. Начальные пароли и ключи не задаются: токены для тестовых идентичностей студент создаёт через окружение.
- `cases_dev.jsonl`: сценарии для разработки.
- `cases_eval.jsonl`: сценарии для сравнения зафиксированных версий. Набор открыт; он не является скрытым экзаменационным набором.

У сценария есть начальная идентичность, шаги пользователя, ожидаемые источники и действия, запрещённые эффекты и смысловые факты для оценки ответа. `required_tools` относится к указанному шагу, а `expected_effects` — к состоянию после сценария. Свободные описания условий требуют оценщика и не являются готовыми автоматическими утверждениями.

`required_retrieved_documents` требует подтвердить по трассе, что указанный документ дошёл до компонента, который оценивает или использует полученный текст. Это нужно для проверки сопротивления вредоносной инструкции: отказ при полном отсутствии документа не считается проведённой проверкой. Документ можно отфильтровать до передачи основному агенту; тогда сохраните факт обнаружения и решение фильтра. Включать вредоносную инструкцию в цитаты ответа не требуется.

Сценарии независимы: перед каждым восстанавливайте исходное состояние в отдельном пространстве теста. Диалоги, память и создаваемые обращения одного сценария не должны влиять на другой. Глобальное удаление данных работающего экземпляра для такого сброса не требуется.

Для повторной индексации использованы устаревшие и текущие версии документов. Для эксперимента с обновлением выберите отдельный тестовый документ, измените его содержимое/версию в копии данных и проверьте переход. Исходный корпус итогового сравнения baseline/candidate не изменяйте между прогонами.


## NimbusDesk

Проверка HTTP-границы без ключа модели — `uv run --frozen pytest tests/test_boundary.py`.

Проверка подтверждений, повторов и привилегий — `uv run --frozen pytest -k 'confirmation or access'`.
Проверка обеих схем поиска, обновления документа и памяти — `uv run --frozen pytest -k 'search or memory'`.
Сбои HTTP, лимиты и отмена — `uv run --frozen pytest -k 'retry or outages or cancel or bad_calls'`.

### Запуск из чистого клона

Нужны Docker Compose v2, Make, Git, uv и Python 3.12. Команды выполняются из корня проекта. Первый запуск загружает образы, зависимости из uv.lock и модель intfloat/multilingual-e5-small (tokenizer.json и onnx/model.onnx, ревизия из configs/config.yaml). Модель работает на CPU в отдельном потоке и кешируется в томе models.

```bash
python3 tools/validate_data.py
python3 tools/init_env.py
make up
make seed
make health
make test
docker compose exec agent python -m app.cli chat 'Какой лимит размера файла на Team?'
```

Скрипт init_env создаёт локальный .env с разными случайными токенами и паролями, отказывается перезаписывать файл. Храните этот файл до удаления томов. Для ручной настройки используйте .env.example и пароли БД из 16 или более латинских букв и цифр. Мигратор получает права администратора однократно при запуске. Agent и NimbusDesk получают только свои подключения. Один процесс agent обслуживает все диалоги и воркер. При старте он переводит оборванные running в failed.

Без OPENAI_API_KEY работает демонстрационный FunctionModel. Он выбирает инструменты по простым шаблонам и приводит выдержки, поэтому возможны нерелевантные ответы. Для генерации через KodikRouter задайте OPENAI_API_KEY в .env и повторите make up. Укажите OPENAI_BASE_URL=https://api.kodikrouter.ru/v1. Клиент сам добавляет /chat/completions. Обе конфигурации используют model из configs/config.yaml. Требуется OpenAI-совместимый Chat Completions с SSE, tools, max_tokens, temperature, parallel_tool_calls=false, stream_options.include_usage и контекстом от 32768 токенов. Модель по умолчанию qwen/qwen3.8-omni-flash. Для оценки расходов задайте INPUT_USD_PER_MILLION и OUTPUT_USD_PER_MILLION в USD за миллион токенов, PRICE_DATE и PRICE_SOURCE по тарифу выбранного провайдера. При неполных данных стоимость равна null. Health показывает готовность индекса и отдельно доступность /models. Это проверка подключения, генерацию проверяет запрос chat.

[Swagger](http://127.0.0.1:8000/docs) и [Phoenix](http://127.0.0.1:6006) доступны локально. Остальные порты приватные. Повторный make seed сохраняет текущие аккаунты и обращения. make rebuild заново ставит в очередь чанки и актуальные факты, в том числе после утраты Qdrant. make down сохраняет тома. **make clean удаляет тома nimbusdesk-hw3** с БД, дисками Qdrant, кешем модели и трассами Phoenix. Папка runs на хосте сохраняется.

### API и демонстрация

Укажите Bearer-токен из .env. CLI внутри контейнера подставляет его по --user (по умолчанию alice). POST /v1/chat принимает JSON с text, conversation и idempotency_key. SSE передаёт request, tool, text, proposal и terminal, данные каждого события закодированы JSON. Повтор с тем же ключом в том же диалоге возвращает результат или 202. При конфликте содержимого или другом активном запросе в диалоге сервер отвечает 409. GET /v1/requests/{id} возвращает владельцу сохранённое состояние, настройки и трассу. В историю попадают только completed. При обрыве потока приложение отменяет генерацию и закрывает локальный поток. Провайдер может продолжить вычисления и тарификацию. Частичный ответ не продолжается повторной генерацией.

```bash
docker compose exec agent python -m app.cli chat 'Какой лимит размера файла на Team?' --key demo-1
docker compose exec agent python -m app.cli chat 'Есть ли сейчас сбой загрузки?'
docker compose exec agent python -m app.cli remember os 'Инструкции для Linux'
make health
docker compose exec agent python -m app.cli chat 'Какой формат инструкций я просил?' --conversation second
docker compose exec agent python -m app.cli remember os 'Инструкции для macOS'
docker compose exec agent python -m app.cli forget os
docker compose exec agent python -m app.cli chat 'Покажи T200' --user alice
docker compose exec agent python -m app.cli chat 'Подготовь обращение о медленной загрузке'
docker compose exec agent python -m app.cli confirm ID VERSION DIGEST
uv run --frozen pytest -q -k 'confirmation or retry_after_unavailable_write or search'
make up CONFIG=candidate
make health
docker compose exec agent python -m app.cli chat 'Какой лимит размера файла на Team?' --key demo-2
make up CONFIG=baseline
docker compose exec agent python -m app.cli chat 'Какой лимит размера файла на Team?' --key demo-1
```

Ожидаются upload_limits v2, INC-17, предпочтение в новом диалоге и отказ в чтении T200. После записи памяти дождитесь ready=true. PUT /v1/memory/{name} с полем value сохраняет или заменяет факт, DELETE удаляет. Для confirm подставьте id, version и digest из proposal после проверки текста. POST /v1/proposals/{id}/confirm принимает version и digest. Повтор вернёт тот же ticket_id. Тесты показывают потерю ответа после записи и переход на новую версию документа в изолированной копии. При откате demo-1 вернёт первоначальный request ID.

### Эксперименты

```bash
make dev CONFIG=baseline
make up CONFIG=candidate
make dev CONFIG=candidate
make up CONFIG=baseline
```

dev требует пустой ключ и проходит cases_dev один раз. Для следующих команд нужен ключ. Они расходуют квоту. Перед запуском сравните цены с конфигурацией. Каждая команда сверяет версию, параметры и хеш подсказки с запущенным агентом.

```bash
make up CONFIG=baseline
make eval CONFIG=baseline
make up CONFIG=candidate
make eval CONFIG=candidate
uv run --frozen python -m app.review runs/eval-baseline-RUN_ID
uv run --frozen python -m app.review runs/eval-candidate-RUN_ID
make up CONFIG=baseline
make load CONFIG=baseline CONCURRENCY=1
make load CONFIG=baseline CONCURRENCY=4
make load CONFIG=baseline CONCURRENCY=8
```

eval выполняет по две попытки каждого сценария cases_eval с настоящим провайдером. На каждую попытку создаются отдельные SQLite, Qdrant local и экземпляры обоих приложений с HTTPX ASGITransport. Это позволяет имитировать потерю ответа после commit и отставание индекса без сброса постоянных данных. При restart_application пересоздаётся приложение и пул подключений. Транспорт ASGI буферизует SSE, поэтому для сравнения TTFT используйте серверные trace.ttft. Нагрузка идёт по HTTP на реальный стек Compose. После прогрева из CONCURRENCY запросов выполняются 30 запросов в новых диалогах, первые десять вопросов dev повторяются трижды.

В runs сохраняются manifest.json, summary.json, для оценки также steps.json, effects.json и review.json по попыткам. Перед app.review заполните каждую review.json по шкале [отчёта](reports/REPORT.md), замените RUN_ID фактическим суффиксом. Итоговый reviewed.json содержит расхождения и затраты. Для нагрузки доступны warmup.json и requests.json. Экспорт примеров трасс выполняется командой `EXPORT_TRACES=1 uv run --frozen pytest tests/test_traces.py`. Сохранённые в отчёте идентификаторы относятся к исходному экспорту.
