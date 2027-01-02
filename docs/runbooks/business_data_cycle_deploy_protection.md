# Выпуск кода при выбранном трёхчасовом профиле

## Граница защиты

Для выбранного business-data schedule profile каждый runtime deploy требует
**заранее удерживаемое и полностью тихое** окно существующего
`apps.business_data_maintenance_pause`. Выпуск не создаёт окно и не возобновляет
работу автоматически. Legacy runtime без выбранного профиля и без owner сохраняет
прежний контракт.

Pause закрывает admission и останавливает только таймеры, затем ждёт текущие
допущенные workers без остановки сервисов. Shared admission lease тяжёлого цикла
удерживается до конца worker. Поэтому уже начатый цикл заканчивается до выпуска,
а новый не может пройти между drain и последним restart/readback.

Тяжёлый цикл может идти около 57 минут; Release Runner ограничен 45 минутами.
Ожидание drain выполняют **до запуска Runner**. Default pause timeout 1200 секунд
ограничивает ожидание, а не срок окна. Timeout оставляет явный `draining` и активный
barrier; сервисы не убиваются, sync не начинается. Продолжение использует то же
окно и сохранённый baseline. Нельзя заменять baseline или открывать admission
ради выпуска.

## Порядок выпуска и ownership

1. Ответственный создаёт явный pause с точным window ID и причиной, затем получает
   fresh status: pause `held`, barrier `held/hold_confirmed`, тот же window и
   baseline fingerprint, admission idle, timers paused и activity quiet.
2. Для `live_runtime` доверенный Runner перед merge выполняет bounded (120 секунд)
   `claim`. Нет held/quiet, foreign owner, неизвестная цель или SSH timeout —
   отказ до merge. `repo_only` не обращается к runtime.
3. Owner хранится в приватном `.business-data-deploy-owner.json` внутри runtime
   directory. `prepared` связывает release operation ID, window и baseline.
   Перед первой runtime mutation `start` под теми же restore/barrier locks
   атомарно проверяет identity и переводит owner в `mutation_started` с exact SHA.
4. Sync, prepare-deploy, service reconciliation, restart, activation и completion
   CAS проверяют того же active owner. Central barrier acquire/confirm/restoring/
   abort/release и обычный restore/resume отвергаются при active owner до изменения
   timers или фаз. Optional autoanswers quiesce не отключает guard prepare-deploy.
5. Runner удерживает owner через последний restart и полный внешний
   `runtime_readback`. Только exact complete markers и живой registry позволяют
   `finish` → `complete`. Standalone hosted adapter завершает owner после своего
   полного readback. Это снимает только ownership: **pause остаётся held**.
6. Ответственный отдельно выполняет существующий exact resume того же окна.
   Исходный pause baseline и owner intent не заменяются.

Если выпуск изменил конфигурацию units или owner intent относительно baseline,
обычный exact resume честно откажет при drift. Успешный deploy не разрешает
перезапись baseline; такой случай требует отдельного согласованного recovery.

Для единственного изменения literal formula-epoch в установленном
finished-snapshot service после exact completed deploy предусмотрен отдельный
[проверяемый formula resume](business_data_formula_resume.md): он доказывает
точную before/after конфигурацию и сохраняет исходный baseline. Во всех остальных
случаях действует прежний exact resume; редактирование baseline не разрешено.

Начальный baseline может застать сервис в `activating`, а сохранённый hold — уже
после его завершения. Formula resume распознаёт строгий native ExecStart tail
ещё работающего на момент baseline процесса только при согласованных
`activating/start`, MainPID, времени старта и нулевых ExecMainCode/Status;
это не изменение конфигурации. К текущему, held или committed состоянию этот
допуск не применяется, даже если другие поля ошибочно утверждают inactive/PID0.
Текущий quiet proof и точное совпадение service pairs с drained hold остаются
обязательными. Исходный baseline и его fingerprint не редактируют; иной command,
fragment/drop-in digest или живой текущий процесс по-прежнему блокирует resume.

## Диагностика и неопределённость

Owner можно прочитать без изменения через:

```sh
python3 -m packages.application.business_data_deploy_protection status \
  --app-dir "$APP_DIR" --runtime-dir "$RUNTIME_DIR" --env-file "$ENV_FILE" \
  --operation "$RELEASE_OPERATION_ID"
```

Значения берут из проверенной target-конфигурации и receipt; не используют
примерную identity. `status` не меняет owner, pause, timers или runtime.

Prepared owner можно отменить только явным `cancel-prepared` с тем же operation и
точным fingerprint прочитанного owner. Проверка фазы и запись cancellation идут
под тем же lock, что `start`: concurrent cancel и start не могут оба победить.
Отмена снимает только owner и не открывает окно. При uncertain merge сначала
читают исходную GitHub operation; cancellation сама по себе не означает rollback.

После `mutation_started` cancellation запрещена. Неопределённый SSH/timeout
оставляет owner и pause удержанными. Обычный повторный deploy/start отвергается;
нет blind resend. Только существующий canonical recovery с его exact original
operation, prestate и one-shot stage claim может выполнить разрешённый хвост.
Все поддержанные mutating recovery cases защищены, включая derived storage status,
normal restart tail, activation и stdin metadata CAS. Если installed helper
отсутствует, recovery отказывает до этих mutations.

Canonical completed-claim readback сначала проверяет exact runtime completion и
затем завершает owner. Неопределённый owner finish даёт `ambiguous`, не complete
receipt. Повторное чтение той же claim может завершить только owner; оно не
повторяет sync/restart/activation/CAS. Уже completed owner читается без перезаписи.

Границы первого выпуска со старым Runner и runtime описаны в
[частных случаях выпуска](release_recovery.md#первый-выпуск-защиты-deploy-ownership).
Они применяются только к соответствующему переходу, а не к каждому выпуску.

## Свежий цикл после обслуживания

После полностью проверенного exact restore один свежий запуск допускается,
если внутри этого окна пропущен фиксированный трёхчасовой слот и до следующего
слота осталось **не меньше 7200 секунд**. Проверка использует полную длительность,
без округления, и повторяется под actual heavy EX непосредственно перед записью
canonical acceptance receipt. Persistent timer catch-up проходит ту же серверную
проверку. Обычный distinct scheduled slot сохраняет прежнюю семантику; расписание
не сдвигается, сбор FBS остаётся раз в 3 часа; 9 часов — максимальный допустимый
возраст полного снимка. Тяжёлый single-flight сохраняется.

Central release перед открытием admission сохраняет приватный
`.business-data-cycle-wakeup.json`, только если latest fixed slot внутри окна
не имеет canonical receipt и исходный восстановленный owner действительно
включён. Несколько пропусков объединяются в один latest slot. Уже принятый слот,
включая failed/interrupted, никогда не переигрывается. Baseline pause не меняется.
Latch связан с точными window ID, started_at и plan fingerprint; новое окно делает старую
потребность obsolete и не получает права от её записи.
Deadline fence для самого пропущенного слота сохраняется до следующего distinct
слота даже после нового окна: superseded потребность не разрешает поздний
Persistent catch-up или допуск прежней signed identity.
При несовпадении generation тот же пропущенный слот консервативно закрыт до
следующего distinct slot, включая раннее завершение второго окна. Проверка
действует и при actual admission: старый coordinator не получает допуск после
смены окна между prepare и POST/приёмом.

Существующий registry HTTP server проверяет pending latch при startup и раз в
30 секунд своим service hook. Короткий daemon worker использует существующий
canonical loopback launcher, transport lock/journal и signed identity.
Запуск coordinator привязан к точному пропущенному слоту: signed identity из
GET prepare проверяется до journal/POST. Задержка до нового слота завершает старый
долг ожиданием штатного таймера; новый слот не заимствуется этим worker. После
prepare прежняя identity всё равно проходит свежую серверную проверку при допуске.
Новых systemd units/drop-ins нет. GET/status/preflight показывают метаданные и причины,
но не запускают работу и не меняют latch. Diagnostic `maintenance_wakeup` доступен
в существующем read-only prepare endpoint `/v1/business-data-cycle/dispatch`.

Полное завершение resume доказывает released barrier того же окна и сохранённый
до release exact restore receipt с совпадающим fingerprint. Поэтому crash между
barrier release и финальным `phase=restored` не теряет потребность: service hook
может прочитать этот proof после рестарта, а повторный exact resume завершает
только bookkeeping. При отсутствии proof или новом обслуживании admission остаётся
закрыт обычными guards. Initial target schedule transition не создаёт долг нового
профиля за время старого расписания: fixed profile ещё не был выбран. Исходный
baseline и штатные guards target transition не меняются.

До отправки POST catch-up ждёт свободного heavy admission и обязательную backup
priority через bounded read-only проверки. Если время ожидания вышло за первый час
слота, coordinator сначала записывает `wait_next_slot` с причиной late/busy/uncertain
и больше не запускает этот долг. Если гонка после prepare исчерпала единственный
POST, сохраняется `single_submit_not_accepted` либо честная неопределённость той же
identity. Blind resend запрещён; после deadline неопределённый старый transport
разрешается только readback при следующем distinct scheduled slot. Сервис не
обещает повторную попытку текущего слота. Неизвестный результат внешней операции
и старый interrupted цикл этим механизмом не восстанавливаются.

Текущий worker не убивается ради catch-up или следующего слота. Если сам HTTP
service недоступен, durable latch и transport journal остаются до его штатного
возврата; правило двух часов всё равно проверяется заново. Окно с выключенным
owner, пауза без пропущенного слота и обычное чтение не создают новую потребность.


Узкое продолжение formula-resume после восстановленного таймера также допускает
только явно перечисленные Complaints Due Tick, Health Candidate и Health
Confirmation из проверенного installed base `678f6130fc6d3f86ee9a29562f29dc5284f468e3`.
Каждый переход static/failed → static/inactive требует самостоятельного точного
native proof: исходный enabled/active таймер, canonical argv/source hashes,
успешная terminal identity и ровно четыре journal-события с guarded
`skipped_maintenance`. Для health отсутствие terminal health receipt отдельно
подтверждает, что выполнение не дошло до эффектов; общий catch не скрывает
запущенную работу. Несколько доказательств сохраняются вместе и повторно
проверяются на смену ранней invocation. Closure Retry не включён в исключение.
Используется тот же original operation/window/plan/baseline и полный изолированный
candidate с четырьмя разрешёнными путями из runbook formula-resume; installed app,
policy, baseline и business stores не переписываются. Это восстановление прежних
таймеров под прежним barrier, не допуск отдельного цикла или произвольного writer.

Для установленной версии `7fd8f49b955d99e613bc2ce64d46cfadc7a0b322` тот же
порядок действует для планового Change Registry observer. Допускается только
штатный пропуск на входе до чтения окружения и запуска сканирования. Обязательны
проверка точной команды с относительным путём и все доказательства из
[formula-resume](business_data_formula_resume.md). Ручной запуск и активация
после выпуска этим допуском не покрываются.

### Обновление работающих служб чистки и жалоб

При возврате расписания systemd может добавить собственный таймер жалоб в
`After` службы. Восстановление сверяет содержимое таймера, его исходные и
текущие свойства и единственную службу, которую он запускает. Для прерванного
восстановления после выпуска 0248 и 0250 применяется исходный план того же
окна. Порядок проверки и запуска описан в
[инструкции по восстановлению расписания](business_data_formula_resume.md).

До синхронизации штатный deploy сохраняет LoadState, ActiveState, UnitFileState,
InvocationID и MainPID двух выделенных служб в каталоге
`.secondary-worker-releases` внутри runtime. Снимок привязан к release operation
и полному SHA. Первичная установка оставляет отсутствовавшие службы выключенными.
Установщик сохраняет маски в /etc и /run. При legacy-владельце чистка продолжает
работать в составе основного HTTP. Смена владельца остаётся отдельной операцией.

Для работавшей выделенной службы deploy проверяет действующего владельца и
исходную invocation. При незавершённом маркере он записывает намерение на диск
и один раз выполняет `systemctl try-restart`. При смене состояния между проверкой
и submit команда не запустит остановленную службу. Оба штатных ExecStart передают
`--systemd-service`. Новая служба фиксирует SHA при запуске, затем подтверждает
инициализацию квитанцией с этим SHA, собственным PID и системной InvocationID.
До полной установки жалобы ожидают, а исполнитель чистки показывает `armed`.
После установки при подтверждённой паузе штатное состояние чистки — `maintenance`.

Если SSH, systemctl или процесс прервался, используют фазу чтения **той же**
операции и SHA. До полного маркера выполняют `before_complete`, после —
`after_complete`. Пример команды из каталога установленной версии:

```sh
python3 apps/secondary_worker_deploy.py before_complete \
  --runtime-dir /opt/wb-core-runtime/state \
  --operation "$release_operation" --expected-sha "$release_sha"
```

Неполная квитанция, другой PID/SHA, неожиданная смена состояния или владельца
оставляет выпуск незавершённым. Для чистки дополнительно проверяются защищённый
listener, действующий дочерний worker и настройки из базы текущего владельца.
Проверка читает сохранённый снимок, процессы и настройки. Новых заданий и
повторных команд перезапуска она не выдаёт.
