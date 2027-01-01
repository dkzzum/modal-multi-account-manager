# Modal Multi-Account Manager

Управляйте несколькими аккаунтами [Modal](https://modal.com/) CLI, запускайте команды под разными аккаунтами параллельно, сохраняйте и восстанавливайте профили из зашифрованных резервных копий и копируйте Modal Volumes между аккаунтами. Команда для запуска — `modal-multi-account-manager`.

Инструмент работает с авторизацией **Modal CLI/API**, то есть с профилями в `~/.modal.toml`. Он не управляет cookie/browser-сессиями веб-интерфейса modal.com.

English documentation: [README.md](README.md).

## Инструкция для coding agents

В [AGENTS.md](AGENTS.md) лежит готовая инструкция для агентов: запускать аккаунтные команды Modal через `modal-multi-account-manager exec` вместо bare `modal`, не управлять секретами вручную и соблюдать строгие правила безопасности при переносе volumes. Скопируйте этот файл в репозитории, где агенты должны работать с Modal через `modal-multi-account-manager`, или перенесите нужные разделы в существующий `AGENTS.md` такого репозитория.

## Почему не просто `modal profile activate`

У Modal уже есть штатные профили и команда `modal profile activate`. `modal-multi-account-manager` не заменяет эту модель, а делает её безопаснее и удобнее:

- encrypted snapshot каждого управляемого профиля в локальном хранилище;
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
uv tool install git+https://github.com/dkzzum/modal-multi-account-manager
# или
pipx install git+https://github.com/dkzzum/modal-multi-account-manager
```

Проверить и позже обновить:

```bash
modal-multi-account-manager --version
modal-multi-account-manager doctor
uv tool upgrade modal-multi-account-manager      # или: pipx upgrade modal-multi-account-manager
```

`doctor` сообщает, есть ли `modal-multi-account-manager` в `PATH`, и предупреждает, если в `PATH` лежит другая версия, а не та, которую вы запускаете.

Для разработки используйте клон исходного кода (см. [Разработка](#разработка)):

```bash
git clone https://github.com/dkzzum/modal-multi-account-manager.git
cd modal-multi-account-manager
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/modal-multi-account-manager --help
```

### Переход с `modal-cockpit`

Установите новый пакет и замените команду в скриптах на `modal-multi-account-manager`. Если уже есть хранилище `~/.modal-cockpit`, а новое хранилище по умолчанию ещё не создано, утилита откроет его на месте. Профили, зашифрованные резервные копии и журналы переноса будут доступны сразу. Переменные `MODAL_COCKPIT_HOME`, `MODAL_COCKPIT_LANG`, `MODAL_COCKPIT_BACKUP_KEEP` и `MODAL_COCKPIT_MODAL_PYTHON` по-прежнему поддерживаются. Соответствующие переменные с префиксом `MODAL_MULTI_ACCOUNT_MANAGER_` имеют приоритет.

## Быстрый старт

### 1. Сохранить текущий аккаунт

Если уже выполнен `modal token new` или `modal token set`:

```bash
modal-multi-account-manager capture personal
```

Если не передать alias, используется имя текущего Modal profile:

```bash
modal-multi-account-manager capture
```

Можно явно сохранить неактивный профиль:

```bash
modal-multi-account-manager capture work --profile my-workspace
```

### 2. Добавить аккаунт через browser-login Modal

```bash
modal-multi-account-manager login work --activate
```

Команда запускает `modal token new --no-activate` во временной изолированной копии конфигурации, а затем атомарно сливает полученную секцию в настоящий `~/.modal.toml`. Это защищает основной файл от прямой неатомичной записи во время интерактивного входа.

Можно передать TTL токена:

```bash
modal-multi-account-manager login work --expires-in 7d --activate
```

### 3. Добавить token вручную

Безопасный ввод без отображения секрета:

```bash
modal-multi-account-manager add work
```

Или через stdin:

```bash
printf '%s\n%s\n' "$MODAL_TOKEN_ID" "$MODAL_TOKEN_SECRET" | modal-multi-account-manager add work --token-id - --token-secret -
```

Передача `--token-id/--token-secret` прямо в командной строке поддерживается, но не рекомендуется: значения могут попасть в shell history и список процессов.

### 4. Переключение в одно действие

```bash
modal-multi-account-manager switch work
# или короче/привычнее:
modal-multi-account-manager use work
```

Что происходит внутри:

1. открывается cross-process lock;
2. выбирается целевой профиль, при необходимости из зашифрованного снимка;
3. с `--verify` выбранный профиль проверяется через временный конфиг до смены активного аккаунта;
4. синхронизируются зашифрованные снимки управляемых профилей;
5. если конфиг изменится, создаётся его зашифрованная резервная копия;
6. файл проверяется на внешнее изменение и атомарно заменяется;
7. обновляются метаданные последнего переключения.

Проверить результат:

```bash
modal-multi-account-manager current
modal-multi-account-manager list
```

Чтобы сначала проверить целевой аккаунт через Modal, используйте `--verify`. При ошибке, отсутствии идентификатора workspace или несовпадении с сохранённым идентификатором активным останется прежний профиль:

```bash
modal-multi-account-manager switch work --verify
```

### 5. Параллельная работа без глобального переключения

В Modal 1.7.1 профиль также может использовать `access_token` или пару `oidc_token_file` и `oidc_trust_id`. Это отдельные способы авторизации: при замене токена утилита не смешивает их в одном профиле. Сам файл OIDC в резервную копию **не входит**. По умолчанию `exec` удаляет унаследованные `MODAL_ACCESS_TOKEN`, `MODAL_OIDC_TOKEN_FILE` и `MODAL_OIDC_TRUST_ID`. Переменные `MODAL_EXTRA_CA_CERT_FILE` и `MODAL_EXTRA_CA_CERT_DIR` удаляются даже с `--keep-env`. Дополнительные доверенные сертификаты задавайте в нужном профиле.

`exec` выставляет `MODAL_PROFILE` и управляемый `MODAL_CONFIG_PATH` только для одной команды. По умолчанию он также удаляет credential overrides и transport overrides (`MODAL_ENVIRONMENT`, `MODAL_SERVER_URL`, `MODAL_STREAMS_URL`, `MODAL_OVERRIDE_HEADERS`, `MODAL_DISABLE_API_PROXY`), чтобы унаследованное состояние shell не отправило команду в другой аккаунт или endpoint. Также удаляются runtime-переменные контейнера Modal (`MODAL_IS_REMOTE`, `MODAL_TASK_ID`, `MODAL_SYNC_ENTRYPOINT` и подобные), поэтому `exec` ведёт себя как локальный CLI даже внутри контейнера Modal. Остальные optional feature flags Modal сознательно наследуются; `--keep-env` нужен только если осознанно требуется сохранить и credential variables. Код выхода дочерней команды возвращается без изменений (`127` — команда не найдена, `126` — не исполняемая, `128+N` — завершена сигналом `N`). Сигналы остановки доходят до команды ровно один раз: Ctrl-C и другие сигналы, отправленные всей группе процессов, команда обрабатывает сама, поэтому Modal может штатно остановить app, а `SIGINT`/`SIGTERM`/`SIGHUP`, отправленные только modal-multi-account-manager (supervisor, `kill PID`), пересылаются ей. Команда `env` выводит соответствующие `unset`:

```bash
modal-multi-account-manager exec personal -- modal app list
modal-multi-account-manager exec work -- modal volume ls
```

Так можно одновременно запускать команды в разных workspace/аккаунтах, не меняя глобальный активный профиль.

Для текущего shell:

```bash
eval "$(modal-multi-account-manager env work)"
```

Вернуться к файловому активному профилю:

```bash
unset MODAL_PROFILE
```

Если `MODAL_PROFILE` уже установлен в shell, он имеет приоритет над `active = true` в файле. `modal-multi-account-manager current` и `doctor` явно показывают такой override.

## Копирование volumes между аккаунтами

Команда `transfer` копирует Modal Volumes из одного управляемого аккаунта в другой. Она нужна для переезда на другой аккаунт, например когда в исходном заканчиваются кредиты. Исходные volumes не изменяются и не удаляются.

Сначала посмотрите, что произойдёт. Эта команда читает оба аккаунта, ничего не меняет и возвращает код `2`, если настоящий запуск был бы отклонён без `--force`:

```bash
modal-multi-account-manager transfer personal work my-volume --dry-run
```

Скопировать один volume, несколько или все:

```bash
modal-multi-account-manager transfer personal work my-volume --verify --yes
modal-multi-account-manager transfer personal work datasets checkpoints --verify --yes
modal-multi-account-manager transfer personal work --all-volumes --verify --yes
```

После обрыва повторите ту же команду. Журнал хранит последнюю подтверждённую версию отдельно от незавершённой попытки. Если результат записи неизвестен, программа сверит SHA-256 даже без `--verify`. При конфликте выясните, кому принадлежит файл, а не добавляйте `--force` автоматически. `--dry-run` оценивает работу по метаданным: проверка содержимого при переносе ещё может выявить конфликт.

### Сначала перенести только нужные файлы

Например, перенесите последний чекпойнт и конфигурацию, не дожидаясь копирования всего архива:

```bash
modal-multi-account-manager transfer personal work training --include checkpoints/latest --include config.json --exclude '*.tmp' --dry-run
modal-multi-account-manager transfer personal work training --include checkpoints/latest --include config.json --exclude '*.tmp' --verify --yes
modal-multi-account-manager compare personal work training --include checkpoints/latest --include config.json --exclude '*.tmp' --checksum
```

- Пути задаются от корня тома, с учётом регистра. Маски берите в кавычки: `*` может совпадать и с `/`, и с начальной точкой. Выбор каталога распространяется на всё его содержимое. Можно повторять `--include` и `--exclude`; исключения приоритетнее. Если в одном из указанных томов нет ни одного подходящего пути, команда остановится.
- План, проверка конфликтов, перенос и итоговая сверка относятся к выбранным путям. Остальные файлы не перезаписываются даже с `--force`. Небезопасные пути, неподдерживаемые объекты и конфликты «файл вместо каталога» по-прежнему блокируют перенос до начала записи.
- Позже можно убрать фильтры и докопировать остальное. Журнал общий: подтверждённые файлы не придётся отправлять заново. Перед возобновлением остановите запись. С фильтрами `--no-resume` игнорирует только выбранные записи, поэтому существующий журнал должен быть читаемым.
- В `--dry-run --json` поле `total_copy_bytes` показывает объём предстоящей работы, `total_skipped_bytes` — уже перенесённые данные, `total_filtered_bytes` — исключённые фильтрами. После копирования `total_copied_bytes` показывает фактически скопированный объём.

### Два способа копирования

По умолчанию данные идут **через этот компьютер**. Пока одна порция отправляется и проверяется, следующая может скачиваться. Вместе они занимают на диске не более 1 ГиБ; файл большего размера обрабатывается отдельно. Параллельно с записью идёт только чтение источника. Записи и обновления журнала выполняются по порядку. Каждый скопированный байт скачивается и отправляется, а с `--verify` ещё раз читается обратно. Токены между аккаунтами не передаются.

`--workers N` задаёт число одновременно читаемых файлов на аккаунт: от 1 до 32, по умолчанию 8 локально и 16 в Modal. `--workers 1` читает файлы последовательно и отключает скачивание следующей порции заранее. Параллельностью передачи блоков и пакетной отправки управляет сам SDK. Больше потоков может помочь при множестве мелких файлов, но повышает расход памяти и риск ограничений со стороны Modal. Скорость и оставшееся время в stderr — оценка по объёму обработанных данных, включая проверки, а не измерение скорости сети.

В пределах команды утилита использует отдельный процесс SDK для каждого аккаунта и запрашивает список томов один раз на аккаунт. Список файлов после копирования проверяется заново. Временное приложение `--remote` запускается отдельно и передаёт результаты группами, а не по сообщению на каждый файл.

`--remote` копирует **внутри Modal**:

```bash
modal-multi-account-manager transfer personal work my-volume --remote --verify --yes
```

Функция в целевом аккаунте сначала скачивает порцию на временный диск контейнера (до 8 ГиБ или один файл большего размера), затем записывает её в целевой volume. Содержимое файлов через ваш компьютер не проходит. Особенности:

- токен исходного аккаунта передаётся в Modal как secret временного приложения в целевом аккаунте. Используйте `--remote` между своими аккаунтами, а если целевым workspace может управлять кто-то ещё, после переноса выпустите новый токен исходного аккаунта (`modal-multi-account-manager login <alias>`);
- функция тратит несколько CPU-минут целевого аккаунта;
- исходный аккаунт должен использовать пару ID и секрета токена Modal, а не OAuth, OIDC или `access_token`.

### Остальные опции

```bash
modal-multi-account-manager transfer personal work my-volume --dest-volume rescued-volume --yes
modal-multi-account-manager transfer personal work my-volume --staging-dir /path/to/large/disk --yes
modal-multi-account-manager transfer personal work my-volume --source-env main --dest-env main --yes
modal-multi-account-manager transfer personal work my-volume --force --yes       # слить с volume, где уже есть другие данные
modal-multi-account-manager transfer personal work my-volume --no-resume --force --yes   # забыть прошлые запуски и скопировать всё заново
modal-multi-account-manager transfer personal work my-volume --dry-run --json
modal-multi-account-manager transfer personal work my-volume --verify-full --yes
```

### Что нужно знать

- Новый том наследует версию VolumeFS источника, если она известна. Существующий том сохраняет свою версию. Если версии различаются, это видно в `--dry-run` и результате переноса.
- Без `--force` в выбранной части целевого тома должны быть только файлы, которые скопировал modal-multi-account-manager, либо она должна быть пустой. `--force` перезаписывает файлы с теми же путями и сохраняет остальные: это слияние, а не зеркало.
- Зашифрованный журнал в `~/.modal-multi-account-manager/transfers/` привязан к обоим аккаунтам, профилям, окружениям и именам томов. Версии 0.6 и 0.7 читают журналы 0.5, но после записи в новом формате версия 0.5 не сможет продолжить этот перенос.
- `--verify` читает скопированные файлы обратно и сверяет SHA-256. Для уже проверенных файлов программа доверяет размеру и времени изменения источника и размеру копии. `--verify-full` перечитывает обе стороны, даже когда метаданные совпадают. Это дополнительный трафик. Идентичные файлы считаются пропущенными. Если изменился источник, подтверждённая копия обновляется. Неизвестные изменения в целевом файле блокируют перезапись без `--force`.
- В конце копирования destination перечисляется ещё раз: отсутствующий файл или неверный размер — ошибка даже без `--verify`.
- Копируются только обычные файлы и директории. Symlink, FIFO, socket и небезопасные пути (абсолютные, с `..`) останавливают перенос до начала копирования. Время изменения и права доступа не сохраняются. Пустые директории воссоздаёт только `--remote`.
- Сначала остановите запись **в оба тома**. Проверка и запись не атомарны. Перенос не создаёт моментальный снимок и не откатывает уже сделанные записи при ошибке.
- Локальный staging содержит открытые данные, пока копируется порция. Он удаляется при завершении, Ctrl-C, `SIGTERM` и `SIGHUP`; после `SIGKILL` или отключения питания остатки покажет `doctor`. Свободное место проверяется до начала копирования.
- Для `transfer` и `compare` нужен Modal CLI: небольшие вспомогательные скрипты запускаются его интерпретатором Python, путь к которому читается из исполняемого файла `modal`. Если найти его не удаётся, укажите в `MODAL_MULTI_ACCOUNT_MANAGER_MODAL_PYTHON` другой Python, в котором импортируется `modal`. Офлайн-проверки совместимости пройдены с Modal 1.6.0, 1.6.4 и 1.7.1.
- Исходный аккаунт по-прежнему должен иметь возможность читать volume: перенос не обходит биллинговые ограничения и ограничения доступа Modal. Устаревшие `modal.NetworkFileSystem` не поддерживаются.

## Что ещё есть в старом аккаунте

Volumes — не всё, что хранит аккаунт. `compare` показывает, что есть в исходном аккаунте и чего нет в целевом:

```bash
modal-multi-account-manager compare personal work
modal-multi-account-manager compare personal work --volumes-only
modal-multi-account-manager compare personal work datasets checkpoints --checksum
modal-multi-account-manager compare personal work training --dest-volume restored --checksum --json
```

Имена томов, фильтры путей или `--volumes-only` ограничивают сравнение томами: запросов к секретам, приложениям и окружениям не будет. В JSON область проверки указана в `scope` (`volumes` или `account`), способ — в `check` (`metadata` или `sha256`). Сравнение одностороннее: лишние файлы в целевом аккаунте допустимы. Пустые директории и права не сравниваются.

`--checksum` перечитывает обе копии каждого файла одинакового размера **через этот компьютер**. Команда не сохраняет содержимое на диск, не меняет тома и не записывает файлы в журнал переноса. Трафик может составить два объёма выбранных данных, даже если перенос шёл внутри Modal. Для отсутствующих файлов и файлов разного размера повторное чтение не требуется. Сначала остановите запись. В `volumes.checksums` видны число проверенных пар, объём с каждой стороны, число несовпадений и до пяти примеров путей на том. Код `1` означает различия, `2` — ошибку, например невозможность прочитать файл.

Сравниваются volumes (пути, размеры файлов и версии VolumeFS, если известны), secrets, развёрнутые приложения и environments. Нехватка ресурсов или несовпадение известных версий даёт код `1`. Перенос в существующий том не изменит его версию. `compare` и `transfer --dry-run` используют отдельный временный конфиг для каждого аккаунта, не восстанавливая и не синхронизируя локальные профили. Modal не отдаёт значения secrets, поэтому их нужно создать заново вручную, а приложения — развернуть из исходного кода:

```bash
modal-multi-account-manager exec work -- modal secret create my-secret KEY=value
modal-multi-account-manager exec work -- modal deploy app.py
```

## Поддерживаемые платформы

`modal-multi-account-manager` поддерживает POSIX-системы (Linux и macOS). На non-POSIX системах он fail-closed, а не silently отключает lock и permission checks. На macOS Intel установка pinned `cryptography` может потребовать Rust/native toolchain, потому что современные upstream wheels публикуются только для Apple Silicon.

## Восстановление и backups

Ручной backup:

```bash
modal-multi-account-manager backup --reason before-rotation
```

Список:

```bash
modal-multi-account-manager backups
```

Каждый backup хранит credentials, которые были в config на тот момент, — они расшифровываются локальным ключом. Поэтому их число ограничено: modal-multi-account-manager делает backup перед каждым изменением конфига и хранит 20 самых новых таких автоматических backups, удаляя более старые. В `MODAL_MULTI_ACCOUNT_MANAGER_BACKUP_KEEP` можно задать другое число или `all`, чтобы хранить все. Ручные backups (`modal-multi-account-manager backup`) автоматически не удаляются никогда. После ротации или отзыва токенов удаляйте старые backups явно:

```bash
modal-multi-account-manager backups --prune --keep 20 --yes
```

Восстановление всего `~/.modal.toml` из backup:

```bash
modal-multi-account-manager restore <backup-id> --yes
```

Перед restore автоматически создаётся ещё один backup текущего состояния.

Важно: backups хранят состояние Modal config. Encrypted account snapshots в `accounts/` специально не удаляются и не откатываются, чтобы не потерять более новые credentials, которые могли быть сохранены после создания backup.

После restore credentials каждого управляемого профиля, которые restore действительно изменил, запоминаются по digest, если encrypted snapshot обновлялся после создания backup: такие восстановленные credentials старее, и обычные операции (`switch`, `exec`, `transfer`) не должны silently перезаписать ими более новый snapshot. Пока восстановленные credentials не менялись, операции возвращают в config credentials из снапшота и сохраняют восстановленные остальные настройки. Как только credentials изменены после restore (например, `modal token new`), live-секция снова считается более новой и синхронизируется как обычно.

Повреждённая live-секция (например, нет `token_secret` или смешаны token и OAuth) никогда не перезаписывает снапшот с credentials: `switch` и `exec` восстанавливают её credentials из снапшота и сохраняют остальные live-настройки. Если нужно осознанно принять восстановленные live-credentials в encrypted snapshots, выполните:

```bash
modal-multi-account-manager sync
```

Явные команды записи снапшотов (`capture`, `add`, `login`) всегда записывают снапшот, потому что они выражают осознанное намерение пользователя.

Если секция профиля была удалена, обычный `switch` восстановит её из снапшота. Если секция существует, но повреждена/устарела и нужно вернуть именно сохранённую версию:

```bash
modal-multi-account-manager switch work --force-snapshot
```

Это деструктивно по отношению к текущей live-секции, поэтому перед записью всегда создаётся backup.

## Диагностика

```bash
modal-multi-account-manager doctor
```

Строгий режим с ненулевым кодом возврата при warnings/errors:

```bash
modal-multi-account-manager doctor --strict
```

Исправить права основного конфига до `0600`:

```bash
modal-multi-account-manager doctor --fix-permissions
```

Можно спросить и сам Modal. `--online` проверяет для каждого аккаунта, что Modal принимает credentials и что они по-прежнему принадлежат тому же workspace:

```bash
modal-multi-account-manager doctor --online
```

Первая сетевая проверка записывает workspace каждого аккаунта (его показывает `list`). Если следующая проверка обнаружит под тем же аккаунтом credentials другого workspace, например после `modal token new` не в той сессии браузера, это будет ошибкой. Если изменение намеренное, примите его командой `modal-multi-account-manager capture <alias> --profile <profile>`. `switch <alias> --verify` выполняет ту же проверку для одного аккаунта. Если у токена есть срок действия, он тоже записывается, и `doctor` предупреждает о нём в последние семь дней, в том числе без `--online`.

`doctor` проверяет:

- наличие `modal` в `PATH`;
- читаемость и валидность TOML;
- ровно один активный профиль;
- права конфигурации;
- читаемость encrypted snapshots;
- `MODAL_PROFILE` и credential env overrides;
- есть ли сам `modal-multi-account-manager` в `PATH` и той же ли он версии;
- сколько хранится backups и записей о переносах;
- токен, срок действия которого скоро истекает, если сетевая проверка записала этот срок;
- stale plaintext temporary directories после прерванных transfer/login. Они показываются в диагностике, но автоматически не удаляются.

## Язык сообщений

По умолчанию сообщения на английском. Доступен русский:

```bash
modal-multi-account-manager --lang ru doctor      # одна команда
export MODAL_MULTI_ACCOUNT_MANAGER_LANG=ru        # все команды в этом shell
```

`--lang` указывается перед именем команды и имеет приоритет над `MODAL_MULTI_ACCOUNT_MANAGER_LANG`. От языка зависят сообщения, `--help` и текст `message` в `doctor --json`. Ключи JSON, имена проверок, вывод `env` и коды возврата не меняются, поэтому скриптам стоит опираться на них, а не на текст сообщений. Строки usage и ошибки разбора аргументов, которые печатает сам парсер, остаются на английском.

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
| `transfer` | копировать тома или выбранные пути через компьютер или внутри Modal, с возобновлением |
| `compare` | сравнить ресурсы аккаунтов или выбранные тома; доступна сверка SHA-256 без записи |
| `backup` / `backups` / `restore` | encrypted backups всей конфигурации |
| `remove` | удалить account snapshot; `--delete-profile` также удаляет неактивную секцию |
| `doctor` | диагностика и исправление прав |

Глобальные опции ставятся перед командой:

```bash
modal-multi-account-manager --home ~/.modal-multi-account-manager --config-path ~/.modal.toml list
```

Пути можно также переопределять environment:

- `MODAL_MULTI_ACCOUNT_MANAGER_HOME` — хранилище modal-multi-account-manager;
- `MODAL_CONFIG_PATH` — путь к Modal config, как у самого Modal.

## Модель хранения и безопасность

Структура хранилища по умолчанию для новых установок:

```text
~/.modal-multi-account-manager/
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
- lock сериализует операции `modal-multi-account-manager`, но не может запретить самому Modal CLI или другому процессу писать файл; поэтому перед записью дополнительно выполняется проверка внешних изменений;
- профиль, записанный dotted keys (`name.token_id = ...`) или разнесёнными таблицами, можно активировать, но переписать его секцию (восстановление из снапшота, `add`, `login`, `--force-snapshot`) нельзя — команда остановится с понятной ошибкой, ничего не изменив;
- `transfer` при `SIGTERM`/`SIGHUP`/Ctrl-C останавливает свой вспомогательный процесс и удаляет plaintext staging; после `SIGKILL` или сбоя питания остатки находит `doctor`.

## Разработка

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check modal_multi_account_manager tests
```

Тесты не используют реальный `~/.modal.toml` и реальные токены. Интеграция `login` проверяется через fake `modal` executable.

Устройство кода:

| Модуль | За что отвечает |
|---|---|
| `core.py` | аккаунты, Modal config, switch, sync, backups и restore |
| `modal_cli.py` | все вызовы Modal CLI и все предположения о его командах и выводе |
| `transfer.py` | план переноса, состояние для возобновления, локальное и удалённое копирование, проверка |
| `modal_sdk.py`, `sdk_process.py`, `sdk/` | изолированные процессы аккаунтов и скрипты, запускаемые интерпретатором Modal CLI |
| `volume_paths.py` | проверка и фильтрация путей для переноса и сравнения |
| `compare.py` | чего не хватает в одном аккаунте по сравнению с другим |
| `doctor.py` | диагностика |
| `isolation.py`, `signals.py` | окружение дочерних процессов, доставка сигналов в `exec` |
| `store.py`, `crypto.py`, `atomic.py`, `toml_config.py` | зашифрованное хранилище, атомарная запись, правка TOML |
| `i18n.py`, `messages_ru.py` | язык сообщений |

Сообщение пишется в коде на английском как `tr("...")`. Тест `tests/test_i18n.py` падает, пока в `messages_ru.py` не добавлен русский текст.

Ещё две группы тестов проверяют настоящий Modal CLI:

- `pytest -m contract` запускает установленный `modal` на временном конфиге, без сети. Проверяются формат конфига, смысл `active`, переменные окружения, которые выбирают или подменяют аккаунт, команды и флаги, которыми пользуется modal-multi-account-manager, и части Python SDK, которые вызывают скрипты переноса. Без установленного `modal` группа пропускается. CI запускает её на Modal 1.6.0, 1.6.4 и самой новой версии при каждом push и раз в неделю.
- `MODAL_MULTI_ACCOUNT_MANAGER_LIVE_SOURCE=<alias> MODAL_MULTI_ACCOUNT_MANAGER_LIVE_DEST=<alias> pytest -m live` работает на двух настоящих управляемых аккаунтах из разных workspaces. Тесты создают volumes `mam-live-<random>`, копируют их и через этот компьютер (с имитацией обрыва), и внутри Modal, независимо сверяют копии, запускают в целевом аккаунте небольшую функцию Modal, которая читает файлы, и удаляют volumes вместе с состоянием переноса. Активный аккаунт не меняется, в CI эта группа не запускается.

## Лицензия

Проект распространяется под [PolyForm Noncommercial License 1.0.0](LICENSE).

Исходный код доступен, его можно использовать, изменять и распространять в некоммерческих целях. Из-за ограничения коммерческого использования это source-available noncommercial-лицензия, а не OSI-approved open-source лицензия.
