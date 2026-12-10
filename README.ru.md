# modal-cockpit

`modal-cockpit` — локальный CLI-инструмент для безопасного управления несколькими аккаунтами [Modal](https://modal.com/) и переключения между ними в одно действие. Он использует штатную multi-profile модель Modal и добавляет зашифрованные снапшоты аккаунтов, backup перед изменениями, блокировку от параллельных операций, атомарную запись, изолированный запуск команд под разными аккаунтами и copy-first перенос Modal Volumes между аккаунтами.

Инструмент работает с авторизацией **Modal CLI/API**, то есть с профилями в `~/.modal.toml`. Он не управляет cookie/browser-сессиями веб-интерфейса modal.com.

English documentation: [README.md](README.md).

## Инструкция для coding agents

В [AGENTS.md](AGENTS.md) лежит готовая инструкция для агентов: запускать аккаунтные команды Modal через `modal-cockpit exec` вместо bare `modal`, не управлять секретами вручную и соблюдать строгие правила безопасности при переносе volumes. Скопируйте этот файл в репозитории, где агенты должны работать с Modal через `modal-cockpit`, или перенесите нужные разделы в существующий `AGENTS.md` такого репозитория.

## Почему не просто `modal profile activate`

У Modal уже есть штатные профили и команда `modal profile activate`. `modal-cockpit` не заменяет эту модель, а делает её безопаснее и удобнее:

- encrypted snapshot каждого управляемого профиля в `~/.modal-cockpit`;
- encrypted backup всего `~/.modal.toml` перед каждым изменением;
- восстановление профиля, если его секция была удалена из конфигурации;
- синхронизация rotated/изменённых токенов из live-конфигурации перед переключением;
- атомарная запись через temporary-file + rename вместо прямой перезаписи;
- права `0600` на файлы с секретами и `0700` на каталоги хранилища;
- проверка, что файл не изменился внешним процессом во время операции;
- `exec`/`env` для параллельной работы с разными аккаунтами без глобального переключения;
- `doctor` для диагностики битых TOML, нескольких активных профилей, override через environment и небезопасных прав.

Поведение по умолчанию: **live `~/.modal.toml` считается новее снапшота**. Поэтому ротация токена не будет потеряна при переключении. Если профиль повреждён и нужно вернуть сохранённое состояние, используйте `switch --force-snapshot`.

## Установка

Требуется Python 3.11 или новее на Linux или macOS, а для `login`, `transfer`, `compare` и сетевых проверок — Modal CLI (`modal`). Переключение аккаунтов и `exec` работают и без него.

Установите команду для своего пользователя через [uv](https://docs.astral.sh/uv/) или `pipx`. Она получит отдельное окружение и появится в `PATH`:

```bash
uv tool install git+https://github.com/dkzzum/modal-cockpit
# или
pipx install git+https://github.com/dkzzum/modal-cockpit
```

Проверить и позже обновить:

```bash
modal-cockpit --version
modal-cockpit doctor
uv tool upgrade modal-cockpit      # или: pipx upgrade modal-cockpit
```

`doctor` сообщает, есть ли `modal-cockpit` в `PATH`, и предупреждает, если в `PATH` лежит другая версия, а не та, которую вы запускаете.

Для разработки используйте клон исходного кода (см. [Разработка](#разработка)):

```bash
git clone https://github.com/dkzzum/modal-cockpit.git
cd modal-cockpit
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/modal-cockpit --help
```

## Быстрый старт

### 1. Сохранить текущий аккаунт

Если уже выполнен `modal token new` или `modal token set`:

```bash
modal-cockpit capture personal
```

Если не передать alias, используется имя текущего Modal profile:

```bash
modal-cockpit capture
```

Можно явно сохранить неактивный профиль:

```bash
modal-cockpit capture work --profile my-workspace
```

### 2. Добавить аккаунт через browser-login Modal

```bash
modal-cockpit login work --activate
```

Команда запускает `modal token new --no-activate` во временной изолированной копии конфигурации, а затем атомарно сливает полученную секцию в настоящий `~/.modal.toml`. Это защищает основной файл от прямой неатомичной записи во время интерактивного входа.

Можно передать TTL токена:

```bash
modal-cockpit login work --expires-in 7d --activate
```

### 3. Добавить token вручную

Безопасный ввод без отображения секрета:

```bash
modal-cockpit add work
```

Или через stdin:

```bash
printf '%s\n%s\n' "$MODAL_TOKEN_ID" "$MODAL_TOKEN_SECRET" | modal-cockpit add work --token-id - --token-secret -
```

Передача `--token-id/--token-secret` прямо в командной строке поддерживается, но не рекомендуется: значения могут попасть в shell history и список процессов.

### 4. Переключение в одно действие

```bash
modal-cockpit switch work
# или короче/привычнее:
modal-cockpit use work
```

Что происходит внутри:

1. открывается cross-process lock;
2. зашифрованные снапшоты синхронизируются с актуальными live-секциями;
3. создаётся encrypted backup всего текущего `~/.modal.toml`;
4. если целевой профиль пропал, он восстанавливается из encrypted snapshot;
5. целевой профиль становится единственным активным;
6. файл проверяется на внешнее изменение и атомарно заменяется;
7. обновляются метаданные последнего переключения.

Проверить результат:

```bash
modal-cockpit current
modal-cockpit list
```

Для сетевой проверки токена:

```bash
modal-cockpit switch work --verify
```

### 5. Параллельная работа без глобального переключения

`exec` выставляет `MODAL_PROFILE` и управляемый `MODAL_CONFIG_PATH` только для одной команды. По умолчанию он также удаляет credential overrides и transport overrides (`MODAL_ENVIRONMENT`, `MODAL_SERVER_URL`, `MODAL_STREAMS_URL`, `MODAL_OVERRIDE_HEADERS`, `MODAL_DISABLE_API_PROXY`), чтобы унаследованное состояние shell не отправило команду в другой аккаунт или endpoint. Также удаляются runtime-переменные контейнера Modal (`MODAL_IS_REMOTE`, `MODAL_TASK_ID`, `MODAL_SYNC_ENTRYPOINT` и подобные), поэтому `exec` ведёт себя как локальный CLI даже внутри контейнера Modal. Остальные optional feature flags Modal сознательно наследуются; `--keep-env` нужен только если осознанно требуется сохранить и credential variables. Код выхода дочерней команды возвращается без изменений (`127` — команда не найдена, `126` — не исполняемая, `128+N` — завершена сигналом `N`). Сигналы остановки доходят до команды ровно один раз: Ctrl-C и другие сигналы, отправленные всей группе процессов, команда обрабатывает сама, поэтому Modal может штатно остановить app, а `SIGINT`/`SIGTERM`/`SIGHUP`, отправленные только modal-cockpit (supervisor, `kill PID`), пересылаются ей. Команда `env` выводит соответствующие `unset`:

```bash
modal-cockpit exec personal -- modal app list
modal-cockpit exec work -- modal volume ls
```

Так можно одновременно запускать команды в разных workspace/аккаунтах, не меняя глобальный активный профиль.

Для текущего shell:

```bash
eval "$(modal-cockpit env work)"
```

Вернуться к файловому активному профилю:

```bash
unset MODAL_PROFILE
```

Если `MODAL_PROFILE` уже установлен в shell, он имеет приоритет над `active = true` в файле. `modal-cockpit current` и `doctor` явно показывают такой override.

## Копирование volumes между аккаунтами

Команда `transfer` копирует Modal Volumes из одного управляемого аккаунта в другой. Она нужна для переезда на другой аккаунт, например когда в исходном заканчиваются кредиты. Исходные volumes не изменяются и не удаляются.

Сначала посмотрите, что произойдёт. Эта команда читает оба аккаунта, ничего не меняет и возвращает код `2`, если настоящий запуск был бы отклонён без `--force`:

```bash
modal-cockpit transfer personal work my-volume --dry-run
```

Скопировать один volume, несколько или все:

```bash
modal-cockpit transfer personal work my-volume --verify --yes
modal-cockpit transfer personal work datasets checkpoints --verify --yes
modal-cockpit transfer personal work --all-volumes --verify --yes
```

Перенос можно прервать и запустить снова той же командой. modal-cockpit записывает, что уже скопировано, поэтому следующий запуск копирует только недостающее. Более поздний запуск, когда исходный volume изменился, копирует только новые и изменённые файлы. `--force` для этого не нужен.

### Два способа копирования

По умолчанию данные идут **через этот компьютер**, порциями: до 1 ГиБ (или один файл большего размера) скачивается во временный приватный каталог, загружается в целевой аккаунт и удаляется. Токены не покидают компьютер. Скорость равна скорости вашего канала: каждый байт скачивается и загружается, а с `--verify` ещё раз читается обратно.

`--remote` копирует **внутри Modal**:

```bash
modal-cockpit transfer personal work my-volume --remote --verify --yes
```

Функция, запущенная в целевом аккаунте, читает исходный volume и пишет в целевой, поэтому данные не проходят через этот компьютер и место на локальном диске не нужно. В одном измеренном переезде volume на 9,4 ГиБ из 2470 файлов был скопирован и проверен меньше чем за пять минут. Цена:

- токен исходного аккаунта передаётся в Modal как secret временного приложения в целевом аккаунте. Используйте `--remote` между своими аккаунтами, а если целевым workspace может управлять кто-то ещё, после переноса выпустите новый токен исходного аккаунта (`modal-cockpit login <alias>`);
- функция тратит несколько CPU-минут целевого аккаунта;
- исходный аккаунт должен использовать токен, а не OAuth.

### Остальные опции

```bash
modal-cockpit transfer personal work my-volume --dest-volume rescued-volume --yes
modal-cockpit transfer personal work my-volume --staging-dir /path/to/large/disk --yes
modal-cockpit transfer personal work my-volume --source-env main --dest-env main --yes
modal-cockpit transfer personal work my-volume --force --yes       # слить с volume, где уже есть другие данные
modal-cockpit transfer personal work my-volume --no-resume --force --yes   # забыть прошлые запуски и скопировать всё заново
modal-cockpit transfer personal work my-volume --dry-run --json
```

### Что нужно знать

- Целевой volume создаётся, если его нет, с той же версией VolumeFS, что у исходного.
- Без `--force` целевой volume должен быть пуст или содержать только файлы, которые скопировал modal-cockpit. `--force` перезаписывает файлы с теми же путями и сохраняет остальные файлы в destination: это слияние, а не зеркало.
- Запись о скопированных файлах хранится в зашифрованном виде в `~/.modal-cockpit/transfers/`, по одному файлу на целевой volume. Файл считается скопированным, пока он лежит в destination с записанным размером и исходный файл не изменился. Файл в destination, у которого изменился размер, без `--force` не перезаписывается; правку без изменения размера заметить нельзя, поэтому не редактируйте скопированные файлы в целевом аккаунте до конца переезда. `--no-resume` игнорирует эту запись.
- `--verify` читает каждый скопированный файл из destination и сравнивает его SHA-256 с тем, что было прочитано из source. Файлы, проверенные прошлым запуском, заново не читаются. Неудачная проверка исправляется повторным запуском команды; автоматического отката нет.
- В конце копирования destination перечисляется ещё раз: отсутствующий файл или неверный размер — ошибка даже без `--verify`.
- Копируются только обычные файлы и директории. Symlink, FIFO, socket и небезопасные пути (абсолютные, с `..`) останавливают перенос до начала копирования. Время изменения и права доступа не сохраняются. Пустые директории воссоздаёт только `--remote`.
- Живой volume не копируется как снапшот. Сначала остановите программы, которые в него пишут.
- Локальный staging содержит открытые данные, пока копируется порция. Он удаляется при завершении, Ctrl-C, `SIGTERM` и `SIGHUP`; после `SIGKILL` или отключения питания остатки покажет `doctor`. Свободное место проверяется до начала копирования.
- Для `transfer` и `compare` нужен Modal CLI: небольшие вспомогательные скрипты запускаются его интерпретатором Python, путь к которому читается из исполняемого файла `modal`. Если найти его не удаётся, укажите в `MODAL_COCKPIT_MODAL_PYTHON` другой Python, в котором импортируется `modal`. Проверено с Modal 1.6.0, 1.6.4 и 1.7.0.
- Исходный аккаунт по-прежнему должен иметь возможность читать volume: перенос не обходит биллинговые ограничения и ограничения доступа Modal. Устаревшие `modal.NetworkFileSystem` не поддерживаются.

## Что ещё есть в старом аккаунте

Volumes — не всё, что хранит аккаунт. `compare` показывает, что есть в исходном аккаунте и чего нет в целевом:

```bash
modal-cockpit compare personal work
```

Сравниваются volumes (по файлам: путь и размер), secrets, развёрнутые приложения и environments. Команда ничего не меняет и возвращает код `1`, пока чего-то не хватает (`--json` — для скриптов). Modal не отдаёт значения secrets, поэтому их нужно создать заново вручную, а приложения — развернуть из исходного кода:

```bash
modal-cockpit exec work -- modal secret create my-secret KEY=value
modal-cockpit exec work -- modal deploy app.py
```

## Поддерживаемые платформы

`modal-cockpit` поддерживает POSIX-системы (Linux и macOS). На non-POSIX системах он fail-closed, а не silently отключает lock и permission checks. На macOS Intel установка pinned `cryptography` может потребовать Rust/native toolchain, потому что современные upstream wheels публикуются только для Apple Silicon.

## Восстановление и backups

Ручной backup:

```bash
modal-cockpit backup --reason before-rotation
```

Список:

```bash
modal-cockpit backups
```

Каждый backup хранит credentials, которые были в config на тот момент, — они расшифровываются локальным ключом. Поэтому их число ограничено: modal-cockpit делает backup перед каждым изменением конфига и хранит 20 самых новых таких автоматических backups, удаляя более старые. В `MODAL_COCKPIT_BACKUP_KEEP` можно задать другое число или `all`, чтобы хранить все. Ручные backups (`modal-cockpit backup`) автоматически не удаляются никогда. После ротации или отзыва токенов удаляйте старые backups явно:

```bash
modal-cockpit backups --prune --keep 20 --yes
```

Восстановление всего `~/.modal.toml` из backup:

```bash
modal-cockpit restore <backup-id> --yes
```

Перед restore автоматически создаётся ещё один backup текущего состояния.

Важно: backups хранят состояние Modal config. Encrypted account snapshots в `accounts/` специально не удаляются и не откатываются, чтобы не потерять более новые credentials, которые могли быть сохранены после создания backup.

После restore credentials каждого управляемого профиля, которые restore действительно изменил, запоминаются по digest, если encrypted snapshot обновлялся после создания backup: такие восстановленные credentials старее, и обычные операции (`switch`, `exec`, `transfer`) не должны silently перезаписать ими более новый snapshot. Пока восстановленные credentials не менялись, операции возвращают в config credentials из снапшота и сохраняют восстановленные остальные настройки. Как только credentials изменены после restore (например, `modal token new`), live-секция снова считается более новой и синхронизируется как обычно.

Повреждённая live-секция (например, нет `token_secret` или смешаны token и OAuth) никогда не перезаписывает снапшот с credentials: `switch` и `exec` восстанавливают её credentials из снапшота и сохраняют остальные live-настройки. Если нужно осознанно принять восстановленные live-credentials в encrypted snapshots, выполните:

```bash
modal-cockpit sync
```

Явные команды записи снапшотов (`capture`, `add`, `login`) всегда записывают снапшот, потому что они выражают осознанное намерение пользователя.

Если секция профиля была удалена, обычный `switch` восстановит её из снапшота. Если секция существует, но повреждена/устарела и нужно вернуть именно сохранённую версию:

```bash
modal-cockpit switch work --force-snapshot
```

Это деструктивно по отношению к текущей live-секции, поэтому перед записью всегда создаётся backup.

## Диагностика

```bash
modal-cockpit doctor
```

Строгий режим с ненулевым кодом возврата при warnings/errors:

```bash
modal-cockpit doctor --strict
```

Исправить права основного конфига до `0600`:

```bash
modal-cockpit doctor --fix-permissions
```

Можно спросить и сам Modal. `--online` проверяет для каждого аккаунта, что Modal принимает credentials и что они по-прежнему принадлежат тому же workspace:

```bash
modal-cockpit doctor --online
```

Первая сетевая проверка записывает workspace каждого аккаунта (его показывает `list`). Если следующая проверка обнаружит под тем же аккаунтом credentials другого workspace, например после `modal token new` не в той сессии браузера, это будет ошибкой. Если изменение намеренное, примите его командой `modal-cockpit capture <alias> --profile <profile>`. `switch <alias> --verify` выполняет ту же проверку для одного аккаунта. Если у токена есть срок действия, он тоже записывается, и `doctor` предупреждает о нём в последние семь дней, в том числе без `--online`.

`doctor` проверяет:

- наличие `modal` в `PATH`;
- читаемость и валидность TOML;
- ровно один активный профиль;
- права конфигурации;
- читаемость encrypted snapshots;
- `MODAL_PROFILE` и credential env overrides;
- есть ли сам `modal-cockpit` в `PATH` и той же ли он версии;
- сколько хранится backups и записей о переносах;
- токен, срок действия которого скоро истекает, если сетевая проверка записала этот срок;
- stale plaintext temporary directories после прерванных transfer/login. Они показываются в диагностике, но автоматически не удаляются.

## Язык сообщений

По умолчанию сообщения на английском. Доступен русский:

```bash
modal-cockpit --lang ru doctor      # одна команда
export MODAL_COCKPIT_LANG=ru        # все команды в этом shell
```

`--lang` указывается перед именем команды и имеет приоритет над `MODAL_COCKPIT_LANG`. От языка зависят сообщения, `--help` и текст `message` в `doctor --json`. Ключи JSON, имена проверок, вывод `env` и коды возврата не меняются, поэтому скриптам стоит опираться на них, а не на текст сообщений. Строки usage и ошибки разбора аргументов, которые печатает сам парсер, остаются на английском.

## Команды

| Команда | Назначение |
|---|---|
| `init` | создать каталоги хранилища и показать пути |
| `capture [alias]` | сохранить существующий профиль из `~/.modal.toml` |
| `login <alias>` | browser-login через `modal token new` с последующим capture/merge |
| `add <alias>` | добавить token manually без plaintext-хранилища |
| `switch/use <alias>` | переключить активный профиль в одно действие |
| `sync` | обновить snapshots из live-конфигурации |
| `list` | список аккаунтов без секретов |
| `current` | активный профиль с учётом `MODAL_PROFILE` |
| `exec <alias> -- cmd ...` | запустить команду под аккаунтом без глобального переключения |
| `env <alias>` | вывести shell-команды для `eval` |
| `transfer` | скопировать Modal Volumes в другой аккаунт: через этот компьютер или внутри Modal, с возобновлением |
| `compare` | показать, каких volumes, secrets, приложений и environments не хватает в целевом аккаунте |
| `backup` / `backups` / `restore` | encrypted backups всей конфигурации |
| `remove` | удалить account snapshot; `--delete-profile` также удаляет неактивную секцию |
| `doctor` | диагностика и исправление прав |

Глобальные опции ставятся перед командой:

```bash
modal-cockpit --home ~/.modal-cockpit --config-path ~/.modal.toml list
```

Пути можно также переопределять environment:

- `MODAL_COCKPIT_HOME` — хранилище modal-cockpit;
- `MODAL_CONFIG_PATH` — путь к Modal config, как у самого Modal.

## Модель хранения и безопасность

По умолчанию используется:

```text
~/.modal-cockpit/
├── accounts/              # encrypted snapshots профилей
├── backups/               # encrypted backups всего .modal.toml
├── transfers/             # зашифрованные записи о скопированных файлах volumes, для возобновления
├── accounts-index.json    # только metadata, без токенов
├── encryption.key         # локальный AES key, mode 0600
└── modal-cockpit.lock
```

Формат шифрования: AES-256-GCM envelope. В account snapshot попадает вся секция профиля, включая `token_id/token_secret` или OAuth-поля и не-secret настройки вроде `server_url`, `loglevel`, `logs_timeout`.

Ограничения модели:

- Modal сам требует plaintext `~/.modal.toml`, поэтому полное шифрование рабочего файла невозможно;
- `encryption.key` лежит локально рядом с хранилищем; это защищает от случайного копирования/backups наружу, но не от вредоносного процесса с правами того же пользователя;
- CLI никогда не печатает токены в `list/current/switch`, но при ручной передаче секретов аргументами shell и process table могут их видеть;
- lock сериализует операции `modal-cockpit`, но не может запретить самому Modal CLI или другому процессу писать файл; поэтому перед записью дополнительно выполняется проверка внешних изменений;
- профиль, записанный dotted keys (`name.token_id = ...`) или разнесёнными таблицами, можно активировать, но переписать его секцию (восстановление из снапшота, `add`, `login`, `--force-snapshot`) нельзя — команда остановится с понятной ошибкой, ничего не изменив;
- `transfer` при `SIGTERM`/`SIGHUP`/Ctrl-C останавливает свой вспомогательный процесс и удаляет plaintext staging; после `SIGKILL` или сбоя питания остатки находит `doctor`.

## Разработка

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check modal_cockpit tests
```

Тесты не используют реальный `~/.modal.toml` и реальные токены. Интеграция `login` проверяется через fake `modal` executable.

Устройство кода:

| Модуль | За что отвечает |
|---|---|
| `core.py` | аккаунты, Modal config, switch, sync, backups и restore |
| `modal_cli.py` | все вызовы Modal CLI и все предположения о его командах и выводе |
| `transfer.py` | план переноса, состояние для возобновления, локальное и удалённое копирование, проверка |
| `modal_sdk.py`, `sdk/` | вспомогательные скрипты на Python SDK Modal, запускаются интерпретатором самого Modal CLI |
| `compare.py` | чего не хватает в одном аккаунте по сравнению с другим |
| `doctor.py` | диагностика |
| `isolation.py`, `signals.py` | окружение дочерних процессов, доставка сигналов в `exec` |
| `store.py`, `crypto.py`, `atomic.py`, `toml_config.py` | зашифрованное хранилище, атомарная запись, правка TOML |
| `i18n.py`, `messages_ru.py` | язык сообщений |

Сообщение пишется в коде на английском как `tr("...")`. Тест `tests/test_i18n.py` падает, пока в `messages_ru.py` не добавлен русский текст.

Ещё две группы тестов проверяют настоящий Modal CLI:

- `pytest -m contract` запускает установленный `modal` на временном конфиге, без сети. Проверяются формат конфига, смысл `active`, переменные окружения, которые выбирают или подменяют аккаунт, команды и флаги, которыми пользуется modal-cockpit, и части Python SDK, которые вызывают скрипты переноса. Без установленного `modal` группа пропускается. CI запускает её на Modal 1.6.0, 1.6.4 и самой новой версии при каждом push и раз в неделю.
- `MODAL_COCKPIT_LIVE_SOURCE=<alias> MODAL_COCKPIT_LIVE_DEST=<alias> pytest -m live` работает на двух настоящих управляемых аккаунтах из разных workspaces. Тесты создают volumes `mc-live-<random>`, копируют их и через этот компьютер (с имитацией обрыва), и внутри Modal, независимо сверяют копии, запускают в целевом аккаунте небольшую функцию Modal, которая читает файлы, и удаляют volumes вместе с состоянием переноса. Активный аккаунт не меняется, в CI эта группа не запускается.

## Лицензия

Проект распространяется под [PolyForm Noncommercial License 1.0.0](LICENSE).

Исходный код доступен, его можно использовать, изменять и распространять в некоммерческих целях. Из-за ограничения коммерческого использования это source-available noncommercial-лицензия, а не OSI-approved open-source лицензия.
