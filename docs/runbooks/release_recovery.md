# Частные случаи восстановления и первого выпуска

Этот документ читают при соответствующем сбое или первом переходе со старого
runtime. Он сохраняет поддержанные ограничения; перенос текста не означает,
что старые операции завершены, и не расширяет recovery на другие случаи.
Обычный выпуск описан в [Release Runner](../architecture/11_github_release_train.md).

## Завершение прерванного выпуска после merge

Workflow `Post-merge Release Recovery` принимает только явно доказанные стадии
сбоя после merge. Помимо исторических storage/readback и activation-precheck
случаев, точные выпуски 36437349246 (PR 1341) и 37356285295 (PR 1386,
Gate 37355289217, merge `073f62de40c99eb3c58e60d0f27580a962102831`)
допускают восстановление после локального
`SQLiteContentionExhausted` в exact Change Registry activation: failed systemd
invocation и отсутствие activation job в каноническом operational store должны
быть подтверждены чтением. Транспортно неопределённый исход не допускается.

Сначала запусти workflow в режиме `preview` с `release_run_id` исходного
неуспешного Release Runner. Проверь сформированный план: исходные PR, Gate,
base/head/merge, доказательство стадии отказа, цель, незавершённую metadata и
Finance pilot в его утверждённом изолированном состоянии. Для режима `apply`
передай тот же `release_run_id` и точный `preview_fingerprint` из проверенного
плана. Изменение состояния между preview и apply останавливает выполнение.

Storage-tail после уже выполненного restart не повторяет sync, зависимости и
сервисные операции; normal activation tail
после доказанного сбоя drain повторяет с canonical `prepare-deploy` только
оставшиеся activation stages (install/reload, nginx, restart, reconcile,
readback, Change Registry и metadata completion). Оба случая сохраняют один
claim и phase evidence, не делают merge, sync, chown или установку зависимостей,
а незавершённый claim разрешает лишь readback, без обхода или повторной записи.
Exact SQLite activation tail повторяет только незафиксированный activation job,
затем обязательный cleaner `before_complete` probe и каноническое metadata CAS.
Он не повторяет sync, зависимости, nginx или restart; drift исходного unit,
journal или operational job блокирует применение до новой записи.
Для точного выпуска 37598234406 (PR 1409, Gate 37597673218, head
`d86ec9b4901e7b6003c9103eb911657316cc8a2e`, merge
`e4c588c2ea10c47d08b08356a5fb7ac9b355bc3a`) разрешён отдельный случай:
первый `root-storage-status` завершился с кодом 2 после sync/metadata, до
зависимостей. Immutable traceback должен указывать строку 1206 exact merge;
одноимённая конечная проверка на строке 1238 не подходит. Исходный blocked
receipt, успешный предыдущий выпуск 37552375993 с deployed SHA
`91f3403fa9b757b088b6193b26bfe39674e62ac2`, неизменённые dependency/deploy
contracts и установленные Python/Node/OS/browser/unit зависимости проверяются
до применения. Missing, expired или противоречивое доказательство блокирует путь.

После устранения причины storage failure этот случай обновляет только derived
storage status artifact и проверяет его перед claim. Если sync удалил
`make_mvp/node_modules`, допускается один canonical `npm ci --omit=dev
--ignore-scripts --no-audit --no-fund` по неизменённым exact lockfiles. Уже
установленные pinned modules не переустанавливаются; существующий каталог с
неверными или сломанными modules блокируется. Npm stage имеет durable
before/after evidence; транспортная неопределённость оставляет claim только
для readback и не разрешает второй install. Readback допускает только появление
проверенных pinned modules, сохраняя все прочие dependency/target guards.
Далее выполняется обычный canonical activation tail с обязательным cleaner
`before_complete` probe и metadata CAS. Завершённая metadata и retained-claim
readback требуют установленного pinned npm closure. Sync, merge, chown и
OS/Python/browser installation не повторяются. Это разрешение не применяется
к другим выпускам или другим стадиям отказа.

Тот же exact-profile путь поддерживает выпуск 41205730174 (PR 1512,
Gate 41203878113, head `320f145fe5dcc9893ce427c0870c85f6e6640103`, merge
`d9a30f31b1efd68b83305a987af09cd0255de1b5`): отказ первой проверки на строке
1231; конечная строка 1263 не допускается. Предыдущий успешный runtime
подтверждается receipt выпуска 40951711462 (PR 1508), deployed
`167916cc38ec11a95a303493a324977579a806b1`. Это не base PR 1512:
между ними были изменения только репозитория. Dependency diff сравнивается
именно с фактически выпущенной версией.

Единственное разрешённое изменение защищённых файлов для PR 1512 — unit
`wb-core-web-vitrina-finished-snapshot.service`: точные Git blobs
`e6941501a01edccdff523c511805d048c1f87ff7` →
`a81fd77e0ab57c7e3a33641c95a412ae9cddc9e4` отличаются литералом formula epoch.
До завершения canonical activation tail установленный unit может совпадать
с одним из этих двух blobs; исходный файл в app всегда обязан совпадать с merge.
После completion допускается только новый установленный blob. Остальные units,
зависимости, deploy contract, исходные receipts и однозначная стадия отказа
проверяются без ослаблений. Для этого профиля оба autoanswers timer должны оставаться disabled, как в
удерживаемом maintenance-окне; старый профиль 1409 продолжает требовать enabled.
Recovery не возобновляет бизнес-таймеры: удерживаемое
maintenance-окно затем завершается штатным formula-resume по его отдельному
контракту.

Точный выпуск 41820909577 (PR 1570, Gate 41814633119, head
`321b6ea8b1f0eeb1081a3cc9e57fb91924075409`, merge
`a057f334f5e25d6f63bf256a53f017d3b13b3f65`, operation
`release-v3-0a5490564fc9a849623c43976fe9ebbe`) допускает отдельный хвост после
первого отказа buyer Chrome reserve. Immutable log обязан доказать единственный
определённый exit 1: deploy line 1239 и `install` line 149, до первого изменения
Chrome. Отказ перед копированием package или неопределённый SSH исход не подходят.
Предыдущий успешный выпуск 41810395795 (PR 1555, Gate 41810214857) подтверждает
фактически установленную версию `78cad7d088fd5377c8fbb1c7cd5ad1ccb04a6880`.

До preview резерв root должен быть восстановлен до неизменённых **25 GiB**.
Нативное read-only доказательство проверяет точные policy/browser source blobs,
размер, SHA256 и package identity установленного deb, все packaged runtime files
и links против его payload без распаковки, sandbox root:root/4755, отдельный UID,
владение и режимы private profile/state и отсутствие активного Chrome pilot.
Dependency/deploy/unit contracts должны совпадать с предыдущим successful runtime;
бизнес-таймеры остаются disabled под исходным held/quiet окном и owner
`mutation_started`. Недостаток reserve, foreign owner или любой drift блокируют путь.

Recovery сохраняет исходные operation/window/baseline, не повторяет Chrome,
OS/Python/browser installation, sync, chown или merge. Допускается только уже
описанное однократное восстановление отсутствующего pinned npm closure после
проверки lockfiles; сломанный существующий closure блокируется. Затем выполняется
canonical activation tail, cleaner `before_complete` probe, metadata CAS и final
readback. Резерв 25 GiB проверяется перед owner recovery-start и перед каждой
оставшейся mutation phase, включая npm и metadata CAS. Прежний uncertain claim
остаётся только для readback. Этот профиль не распространяется на другие выпуски;
exact formula-resume того же окна выполняется отдельно после complete receipt.

Точный выпуск 39635174275 (PR 1486, Gate 39630567883, merge
`3689f51ede065489120f0d199115bfb309490d9a`) поддерживает продолжение после
отказа финального cleaner `before_complete` probe с ConnectionRefusedError.
Исходный immutable log должен доказывать единственный exit 1 на строке 1282,
точную команду и уже завершённую activation с `skipped_maintenance`.
Preview требует восстановленный сервис, успешный cleaner probe и исходного
`mutation_started` owner с прежним held/quiet окном. Apply сохраняет этот owner,
читает activation без повторного запуска, проверяет cleaner и выполняет обычный
metadata CAS и конечный readback. Повтор sync, restart, activation или миграции
не допускается; устранение причины сбоя выполняется и проверяется до preview.

Тот же строго ограниченный cleaner completion поддержан для выпуска
40563653934 (PR 1501, Gate 40560748870, merge
`ecf9c14c76bb6955e77850572a2af0cda13a83fc`). Исходный лог доказывает тот же
единственный отказ на строке 1282 после `skipped_maintenance`: listener начал
принимать соединения после раннего probe. Точные base/head/merge и operation
зафиксированы отдельным профилем; остальные выпуски не получают этого допуска.

Этот же точный completion-путь разрешён для выпуска 40885416921
(PR 1505, Gate 40878949065, merge
`597eafe8f50bbfbe5c38533006dbfde1361cc867`, operation
`release-v3-4b74569e32b7a8fbaaa36d1c03c69106`). Отдельный профиль закрепляет
base/head/merge; immutable log обязан пройти те же проверки единственного
отказа `before_complete` на строке 1282 после `skipped_maintenance`.
Восстановление продолжает исходную операцию только после успешного readback
сервиса и cleaner; повтор deploy, restart и activation не разрешён.

Только для выпуска 45429927905 (PR 1621, Gate 45425668063, base
`62ef453c55f2faddc86c0661960d350084b9fbfd`, head
`7cca15e72938a5c98a12c7089f86c0984a432173`, merge
`336345e6c9b08f6c2741523aa066f93c485a2f6e`, operation
`release-v3-ef96969c1f11e80a3b8c784cbb1cc0e2`) добавлен тот же completion-tail.
Его immutable log доказывает единственный SSH exit 1 после
`skipped_maintenance`, точную строку deploy 1285 и строку 30 `_listener_ready`
с `RuntimeError: cleaner listener not ready for before_complete`.
Сервис объявил готовность в 15:52:35 UTC, через 1,6 секунды после отказа.
Canonical step `ci/github_release_runner.py` связывается с единственным
`GATE_RUN_ID` в том же step; старые профили сохраняют прежние проверки.
После восстановления listener штатный `preview` обязан повторно доказать
исходный `mutation_started` owner, прежнее held/quiet окно, exact runtime,
успешные service/auth/cleaner readbacks и сохранённый Finance pilot. Только
`apply` с точным fingerprint этого preview допускает metadata completion CAS
той же операции и final readback. Ручные restart, activation, повтор deploy
или изменение metadata вместо workflow запрещены; uncertain claim остаётся
только для readback. Новый профиль не разрешает автоматически возобновлять цикл.

Успех подтверждают связанный recovery receipt, завершённая metadata, точная
версия, сервисы и неизменный изолированный Finance pilot.

Этот же bounded-listener completion-путь отдельно разрешён для выпуска
45604611131 (PR 1628, Gate 45602270422, base
`31d1e0e45baff14083e55e7385d4911e024e3541`, head
`3582976572c418919926946001628d008f359765`, merge
`c46787a111c5b26a4f6428695eed9eb03afe1222`, operation
`release-v3-305323744b7ecac2ba7f77b192c06194`). Immutable job log
доказывает единственный SSH exit 1 на той же строке 1285, после успешных
service/auth/storage checks и activation `skipped_maintenance`; строка 30
`_listener_ready` сообщает `cleaner listener not ready for before_complete`.
Последующее чтение canonical probe подтвердило готовый authenticated listener.

Использовать `release-recovery.yml` с `release_run_id=45604611131`: сначала
`mode=preview`, затем один `mode=apply` с проверенным fingerprint. Нужны исходные
owner `mutation_started`, окно `wbc0213-partner-spend-release-2-20261125`, baseline
`sha256:c090c4c94156ac5e29606967d38c2d8526ebf51787edafaa5beac478f704ec16`,
exact runtime, живой cleaner и все прежние guards. Продолжаются только metadata
CAS и конечные readbacks с завершением того же owner. Sync, restart, activation,
установка зависимостей и повтор Release Runner запрещены. После complete receipt
выполнить отдельный canonical formula-resume исходного окна. Этот recovery не
записывает исторические подтверждения рекламных расходов.

Выпуск PR1639 остановился на проверке готовности сервиса очистки после
`skipped_maintenance`. Исходный Release Runner `45890843119` связан с Gate
`45883256251`, merge `fea41398877c6d9d0bf963c13c2a8b8482acc0ae` и операцией
`release-v3-2b2f73f250d0f7d85617893111ce9c19`. Строки 1285 процедуры выпуска
и 30 проверки сервиса в журнале GitHub подтверждают место остановки.

Для этого выпуска запустите `release-recovery.yml` с `release_run_id=45890843119`
и `mode=preview`. Сверьте версию, владельца операции, окно
`wbc-history-catalog-97-20261126` и отпечаток плана. Режим `apply` с этим
отпечатком ещё раз проверяет готовность сервиса, завершает запись версии и
подтверждает результат исходной операции. Снятие сервисного режима
выполняется отдельно после конечной проверки выпуска.

Выпуск автоответов PR 1651 остановился после `skipped_maintenance` на последней
проверке готовности сервиса очистки. Журнал запуска `46451169205` фиксирует
строку 1286 процедуры выпуска и строку 30 проверки listener. Исходный Gate
`46428474303` проверил код, вошедший в merge `ac0739edb953c82c9df244e2d44e97ca49cd5f81`.
В `release-recovery.yml` выберите этот запуск выпуска и режим `preview`.
Сверьте исходную операцию `release-v3-a8e6bf48873f9ba255cae8b0f09c0eca`,
окно `wbc0230-pr1651-20261130`, готовность сервиса и целевую версию.
Передайте точный отпечаток плана в `apply`, затем проверьте завершение выпуска
и восстановите таймеры штатным `resume` того же окна.

При выпуске PR1660 журнал запуска `46675851230` подтвердил тот же тайм-аут
на строке 30 проверки готовности службы очистки. Строка 1286 установщика
относится к проверке `before_complete` после `skipped_maintenance`.
Gate `46671851291` связан с merge `0670450e9db15b26c6902214905c47a9df8bced4`.
Для этого запуска откройте `preview` и сверьте исходную операцию
`release-v3-0670d75d6026b9f2a5a0f03072bcb904`, окно
`wbc0212-supplier-memory-20261201`, версию и готовность службы.
Выполните `apply` по подтверждённому отпечатку и проверьте квитанцию
завершения той же операции. Расписание восстанавливается отдельным `resume`.

Для выпуска PR1662 GitHub сохранил в журнале запуска `46820628028` тайм-аут
на строке 30 проверки службы очистки. Строка 1286 установщика относится к
`before_complete` после `skipped_maintenance`. Gate `46815111969` проверил
версию для merge `d5d0a4ad7d29aeef0a7e7591e261302fd3d0d6db`.
В `preview` сверьте исходную операцию `release-v3-0a7ba1ba642ade35595865412bad267e`,
окно `wbc0212-history-readback-20261202` и готовность службы. Передайте
точный отпечаток в `apply`, проверьте завершение исходной операции
и после сверки установленной версии восстановите расписание командой `resume`.

Для выпуска справочника SKU PR1681 тот же completion-путь ограничен запуском
`47629450094`, Gate `47346718307`, base
`e72e497e03b3c2186ccc1781531baf56b313d040`, head
`53e10db4f7c75cb694c68529d0c6d0eca8844ac1` и merge
`dd285aae4b726afe89b26f82675230c9711a1b19`. Immutable job log подтверждает
единственный SSH exit 1 на строке 1286 установщика и строке 30 listener:
`cleaner listener not ready for before_complete` после `skipped_maintenance`.
В `preview` требуются готовая служба и cleaner, исходный `mutation_started`
owner `release-v3-3654850cde6de7b62156f85eb323c686`, прежнее held/quiet окно
`wbc0245-pr1681-sku-catalog-20261206` и baseline
`sha256:9a942e3062a6c70e4cbac6c1ce33220723f31812a42cf81bf82d9f2b61baef80`.
Передайте проверенный fingerprint этого preview в единственный `apply`.
Продолжаются только чтение уже завершённой activation, обязательный cleaner
probe, metadata CAS и конечные readbacks той же операции. Sync, restart,
activation, зависимости и повтор Release Runner не допускаются; существующий
claim остаётся только для readback. Recovery не назначает рабочий ассортимент,
не меняет коммерческие факты и не возобновляет цикл. После complete receipt
штатный `resume` исходного окна выполняется отдельно.

Для PR1684 тот же completion-путь ограничен **автоматическим** Release Runner
`47638073254`, Gate `47637108819`, base
`42fff6ae967043a6f02fc8f5ebfa4dc550a2b816`, head
`42605c8f63c2bf4643e458d4fa2a391dfd13fd84`, merge
`0171cd278ac2cd11c13fd7aa05fe8a003b8d5cc2` и исходным owner
`release-v3-72a35521d040a53e88c1065f7b0ed18c`. Immutable job log подтверждает
единственный SSH exit 1 на строке 1286 установщика и строке 30 listener после
`skipped_maintenance`: `cleaner listener not ready for before_complete`.
Ручной запуск `47638091640` не вошёл в deploy и этим профилем не допускается.
В `preview` сверьте готовую службу и cleaner, исходный `mutation_started`
owner, окно `wbc0245-owner-service-20261206-0953` и baseline
`sha256:566062197ac9cf52c25d1c0a67949c27e1f6efe9627a7bb7137bf138c7113f13`.
Единственный `apply` принимает проверенный fingerprint и продолжает только
чтение уже завершённой activation, cleaner probe, metadata CAS и конечные
readbacks той же операции. Sync, restart, activation, зависимости и повтор
Release Runner не допускаются; существующий claim остаётся только для readback.
По просьбе владельца окно **остаётся held и после complete receipt**:
recovery не выполняет `resume` и не запускает цикл. Снятие режима требует
отдельного решения владельца и штатного `resume` исходного окна.

Для PR 1688 установленный коммит `de7fcf3bfaabb3f0e4f1f7a41142805199b5c32b`
завершает исходная операция `release-v3-d50dd4ed81820052bc8174be66d4760e`.
В Post-merge Release Recovery выберите выпуск `48058501933` с Gate `48055727667`.
В журнале установка дошла до `skipped_maintenance` и остановилась на проверке
`before_complete` в строке 1286. Первый запуск `48054708868` остановился до слияния.
В режиме `preview` сверьте работающий listener, стадию владельца `mutation_started`
и окно `wbc0253-owner-hold-20261208-0958` с исходным отпечатком
`sha256:743f4c4fd5dfa7d586253c5973be37511d40528d1dc500adc185462e45c1f482`.
Режим `apply` принимает отпечаток этого плана и завершает проверку службы,
фиксацию установленной версии и сверку рабочего сервера. Окно остаётся в фазе
`held` до отдельного распоряжения владельца.

Для PR 1687 выберите исходный выпуск `48067919716` с Gate `48060050288`.
В рабочем каталоге установлен коммит `0ed8b34fcfac09b071de1820cd9e01257cdc6e15`.
После `skipped_maintenance` проверка `before_complete` остановилась в строке 1286.
В режиме `preview` подтвердите готовность службы, исходную операцию
`release-v3-792d9f8edfb35521a342cf8edb462f4c` в фазе `mutation_started`
и то же окно `wbc0253-owner-hold-20261208-0958` с указанным выше отпечатком.
Передайте отпечаток этого предварительного плана в `apply`. Процедура проверит
службу и подтвердит установленный коммит. Пауза владельца продолжает действовать.

Для выпуска 42687135829 (PR 1604, Gate 42622619635, head
`d88aff18833213ae4be3d48bbe8d86d905359f2a`, merge
`8f32cd7f6fbc436770d4d297b7fb4dbc3486b719`, operation
`release-v3-2cc2ff1cbc3bc183ba33b5fd843ab352`) сохраняется обычный
`storage-tail`: исходный immutable log обязан доказать единственный определённый
exit 3 конечного `status-readback` после restart. До apply нужно устранить
реальный недостаток резерва и штатно обновить derived storage status artifact
под тем же deploy owner; сам generic tail артефакт не обновляет. Старые
исключения для degraded backup health к этому выпуску не применяются.

После оставшейся Change Registry activation этот точный хвост обязательно
выполняет canonical cleaner `before_complete` probe с тем же merge SHA перед
metadata CAS. Probe входит в fingerprint проверяемого preview; его отказ
останавливает completion и оставляет уже принятый claim только для readback.
Это не случай уже завершённой activation: первый запуск activation сохраняется.
Merge, sync, зависимости и restart не повторяются. Все исходные owner,
maintenance, storage, source и Finance pilot проверки сохраняются. После
complete recovery штатный formula-resume исходного окна выполняется отдельно.


## Первый выпуск защиты deploy ownership

До первого sync installed owner helper отсутствует. Trusted candidate source
передаётся inline только после независимой проверки **существующих installed**
pause/profile/barrier/admission APIs. Claim/start и checks первого mkdir/rsync
используют этот bootstrap; rsync receiver не печатает служебный JSON в протокол.
Затем используется installed helper из exact synced code. Проверки bounded;
force/weakening режима нет.

Старый trusted Runner ещё не содержит pre-merge claim, а старые central release
APIs ещё не знают owner. Поэтому **первый выпуск выполняет один ответственный
writer под заранее доказанным explicit held/quiet pause**; concurrent resume,
barrier release, иной deploy и restore запрещены эксплуатационно до sync новой
защиты. Первый pre-merge участок опирается на это явное окно. Не выдавать его за
автоматически защищённый новым Runner. Subsequent releases используют новый
trusted Runner и central owner guards. При неизвестном исходе первого sync
сохраняют окно и читают ту же operation; старый runtime без helper не допускает
новый generic recovery.

Старый Runner передаёт PR/head, но ещё не передаёт operation ID. Новый adapter
до claim восстанавливает **тот же release-v3 ID**, который старый Runner запишет
в receipt: trusted `workflow_run` event, successful Gate run/jobs, один immutable
checked plan с верным hash, exact PR/head/base и единственный merge parent,
совпадающий с plan base, плюс текущий checkout exact merge. Это шесть read-only
GitHub запросов с существующим timeout 30 секунд каждый. Недостаток, timeout или
drift evidence блокирует выпуск до claim/sync; release context никогда не
переходит на manual identity. Вне release context сохраняется standalone manual
identity. Active owner не переименовывается. Поэтому поддержанный recovery после
первого sync получает исходный ID и не оставляет foreign owner.
GitHub после merge может вернуть пустой список PR links у Gate run; он не
является обязательной связью. Binding дают checked plan PR/head/base, env PR/head
и exact merged PR/parent. Непустой противоречивый список links отвергается.

Первый старый Runner также не передаёт defer-finish: candidate adapter завершает
owner после собственного полного readback, а явное ручное окно продолжает
держаться через оставшийся внешний readback старого Runner. Single-writer
граница первого выпуска действует до его окончательного receipt; resume до
этого запрещён. Новые Runner удерживают сам owner через внешний readback.

Этот блок не восстанавливает старый uncertain цикл. Его canonical receipt
остаётся interrupted с честным исходом; следующий distinct scheduled slot
допустим после exact resume. Автоматического replay старой операции, resume или
новой глобальной очереди нет.


## Первый выпуск admission leases для фоновых workers

Первый выпуск требует pause и отдельного idle proof старых raw-thread путей:
старый runtime ещё не удерживает новые leases, а обычный prepare-deploy не
доказывает завершение daemon threads. После выпуска сверяют deployed SHA,
readiness admission и maintenance status; существующие jobs наблюдают через
read-only endpoints/operational sessions (`mode=ro`, `query_only=ON`). Для
естественно активного job drain остаётся non-idle до completion/error; после
завершения всех jobs — idle. Ожидающий SKU worker сам по себе не означает
non-idle. Отсутствие активного job не доказывает lifetime lease в production;
новый job или pause для диагностики запускают только в разрешённой области задачи.


## Exact historical backup-cap failure: Release Runner 41294599188

PR #1527 (`bfe4706ece716b93c26327f3bab268671ca9e3e7`) reached the final
storage readback after restart. The new backup health truthfully reports the
31 October pre-copy per-set-cap failure; its selected verified backup and
replacement capacity remain valid. The held release owner prevents running a
replacement backup before release completion.

For this run only, the storage-tail recovery accepts a separate live capacity
proof while retaining `degraded` health. It binds the original owner, PR and SHA,
the immutable policy, selector and waiting intent, the exact historical failure,
no pending transaction, native backup inventory/RPO checks, all filesystem
identities and every other storage reserve. The only permitted alert is the
backup reserve's historical-health refusal. Actual available bytes must cover
canonical source size + 8 GiB hard reserve + 64 MiB copy overhead + 1 MiB
compression workspace + 4 GiB emergency reserve. The source manifest and root
policy must not drift from the preview. The check repeats before activation and
immediately before the metadata completion CAS; an expired RPO or reduced free
space refuses completion.

The normal source/owner/quiet guards, service/auth checks, activation,
`before_complete` cleaner probe, metadata CAS and final readback remain required.
No artifact, backup policy, last failure or admission intent is changed by this
exception; there is no code sync, restart, backup execution or automatic resume.
After successful recovery, explicitly resume the existing window and perform
the separately reviewed canonical backup. Recovery completion alone is not
proof that the backup or subsequent scheduled cycle succeeded. An uncertain
recovery remains readback-only under the existing claim rules.

## PR1623: exact storage preflight refusal before sync

Release Runner `45470334066`, Gate `45468017296`, operation
`release-v3-3d39b2cc0010ab71718b7e1fc93e214f`, merged
`48aba616911767c1c9410d013f59cfbe258ce4c8` stopped at adapter line1208:
the read-only root-storage preflight returned exit3 because available
26,385,899,520 bytes was below the unchanged 26,843,545,600-byte reserve.
The source ordering proves owner start, mkdir, sync and every later deploy
stage were unentered. This is outside the generic post-sync recovery lane.

After the blocking files have been safely moved and verified, use the existing
**Post-merge Release Recovery** workflow with `release_run_id=45470334066`,
first `mode=preview`. The exact lane verifies the original immutable failed
job, blocked receipt, Gate/plan and merge lineage; the trusted runner may differ
only by independently classified repo-only descendants. It requires the old
complete `336345e6c9b08f6c2741523aa066f93c485a2f6e` runtime, fresh services,
auth and Finance proof, and the original PREPARED owner's fingerprint, empty
expected SHA, window and baseline. Native held-formula/quiet checks and the
unchanged storage preflight must pass. Free bytes are checked live, not frozen
into a preview fingerprint.

Review the preview and supply its exact fingerprint with `mode=apply`. A durable
recovery claim precedes another full prestate comparison. Only then does an
isolated clean checkout of the original merge execute the unchanged canonical
deploy once, with the original PR/head/operation identity. All normal storage,
owner, dependency, systemd, activation, cleaner readiness and metadata guards
remain enabled. The trusted repo-only runner remains checked out and verifies
its main identity again before and after native owner finish. Complete runtime,
Finance and same-window owner readback precede the terminal recovery receipt.

Any existing claim prohibits another deploy, even after another storage or
cleaner refusal. Repeated preview is read-only. Repeated apply may only verify
already-complete exact runtime markers and unchanged Finance acceptance, finish
the same owner idempotently, and publish/read back its terminal receipt. It never
repeats sync, restart, activation or dependency work. Incomplete or indeterminate
runtime remains ambiguous for a separately reviewed tail; do not rerun Release
Runner, cancel ownership, change the baseline, or repeat mutation manually.
Recovery never resumes `wbc0201-inventory-history-repair-20261124` or starts a
business cycle. A recovery PR touching only `ci/` and this runbook is repo-only;
it does not deploy a second runtime before the original operation is complete.

## PR1626: same unentered storage preflight, backup reserve

The same closed pre-sync profile accepts only original Release `45514713724`,
Gate `45512517259`, PR1626 merge `a7fa3b894c18fc46d96883d0493a60d49f5c7e3a`,
operation `release-v3-63b81852c1d07b3f1b83c45411ecd2d7`. Its immutable job proves
adapter line1208 exited3 before owner start/sync: backup available58,428,649,472
bytes was below the unchanged dynamic Finance replacement reserve59,018,551,296.
The root role passed. No storage threshold or policy is changed by recovery.

Use the same workflow with `release_run_id=45514713724`, preview then the exact
reviewed fingerprint. The original PREPARED owner, empty expected SHA, exact old
`48aba616911767c1c9410d013f59cfbe258ce4c8` runtime, held/quiet window
`wbc0201-supplier-history-ready-pin-repair-20261125` and baseline
`sha256:9d6f60aae1236e07f1fd5ad5aa25e15f95e76940ca11de8db2c8a02efa49dc13`
remain mandatory. Independent capacity remediation must first pass all native
storage roles. Preview/apply retain the same one-shot canonical deploy and
readback-only existing-claim rules above, under the original operation identity.
This case shares the existing pre-sync implementation; unknown runs, other
failure stages, mutation_started owners and unreviewed source drift refuse.
Recovery neither cleans files nor resumes the window nor starts a business cycle.

## PR1656 partner tax release

Release Runner `46611740739` for Gate `46610160995` stopped at the read-only
root storage preflight. It recorded 26,787,061,760 bytes available against the
26,843,545,600-byte reserve. Operation `release-v3-70d8880d672edcfde9eeb09baa53ebc4`
was prepared in window `wbc0212-fbw-identity-20261201` before sync.

After restoring the reserve, preview that run through Post-merge Release Recovery.
The profile requires the previous complete runtime `22ad56909a5fbca9cbdbec625d558a440f0b9def`,
the prepared owner, its original baseline and byte-identical guard sources.
Apply the reviewed preview fingerprint to install `eb9e823578992d9bc266342c08114bf3ead1656b`
under the original operation. WBC 0212 owns the window and the subsequent cycle.

## PR1648 rating history release

Release Runner `46407514675`, Gate `46402175817`, stopped at adapter line1209
in `root-storage-preflight`, before owner start and sync. Its immutable failed
job and blocked receipt bind merge `b9a71dca5e5aae8e012341d45f1f040017cfe898`,
head `1b5f78f12113e8ba0669d08bd6c0b9a44973ca27`, operation
`release-v3-e729c660c32cbf1b8b8d3bc6dceabe29` and plan
`62971ce0188c9e5e5065e4194375ea275b05a7da96c1697975daceeb75715920`.
The backup role had 61,575,442,432 bytes available against the unchanged native
reserve of 61,892,595,712 bytes. `deployed_sha` is null; merge is not deployment.

After independent capacity recovery, use the same Post-merge Release Recovery
workflow with `release_run_id=46407514675`, first preview. The complete old
runtime must remain `23caaed75571774164110b43dc81a39aa4b9b4c1`; the original
PREPARED owner must have empty expected SHA, fingerprint
`sha256:eb5b993b62f3f72d979556b81858f97db2a0f647fe1b00bc0a86a697f3267471`,
window `wbc0224-rating-20261130` and baseline
`sha256:d356205c4ee705cd1d29c5b43a2f59c673635cf6f9d742d10e4497e6d0d42112`.
Storage, Finance, authentication, quiet/idle and native held-formula checks must
all pass freshly. No reserve, owner or barrier policy is relaxed by this lane.

The deploy adapter, target, storage policy and owner/barrier helpers are
byte-identical between old runtime and exact merge. One already reviewed
feature change in `business_data_formula_resume.py` adds the optional rating
history admission digest: the profile pins both immutable blobs, old SHA256
`9b53bb74f3cea64e52253354ee65650ff4059cee2b7226c9d42c5cf2011f4543` and new
`c797e47c8eeb88f3c249d192a6aac90ade833d7429317b34c587c5413b92ce26`.
Pre-deploy owner proof requires the old blob; final owner proof requires the
new blob. Any other source difference or either hash mismatch refuses recovery.

Review the preview fingerprint before apply. The unchanged canonical deploy
runs the original merge once under its original PR/head/operation identity,
then requires complete runtime, Finance and same-owner terminal readback.
A durable existing claim prohibits replay, including after another refusal or
indeterminate result; only the existing readback/finish path is permitted.
This recovery does not install rating evidence, rebuild history, resume the
held window, or start a business cycle. Those remain separate approved work.

## PR1635 history publication release

Release Runner `45797154129` stopped at the same storage preflight before owner
start and sync. Its immutable job records 60,424,671,232 bytes available on the
backup volume and a required reserve of 60,811,292,672 bytes. Gate `45771933233`
admitted merge `3d794cb301a7d0a1eeebf0ff67d53e91de922623` under operation
`release-v3-59a3e6acfff3721c8acd4849fde28db1`.

After restoring and verifying capacity, preview recovery for `45797154129`.
The old complete runtime must still be `44f0a9966833350b807818489b809528ed781089`.
The original prepared owner must hold `wbc-history-pr1635-f711cc11-20261126`
with its original baseline and an empty expected SHA. Review the preview
fingerprint and apply it once. The canonical deploy, same-owner completion,
Finance readback and existing-claim rules above apply unchanged.

Recovery `45800208191` consumed that deploy claim. Its adapter finished the
restart and activation readback, then timed out at the final cleaner listener
check on line 1285. For this exact nested run, use Post-merge Release Recovery
with `release_run_id=45800208191`. Preview verifies both GitHub runs, the
original bot claim, the failed recovery artifact and job log, and the installed
merge. It requires the same held window, started owner, unchanged Finance,
and a successful native cleaner check. Compare the preview fingerprint before
apply. The remaining write is the guarded deploy-metadata completion against
the reviewed bytes and service PID, followed by native owner finish. A consumed
continuation claim permits only final readback and finish. Once confirmed, the
parent recovery can record its terminal receipt using its original fingerprint.

## PR1623: exact unentered Chrome RAM guard after sync

Recovery `45473903471` of the original PR1623 operation reached adapter line1242, then
`wb_buyer_chrome_runtime.install` line151 refused insufficient staging RAM.
This guard precedes directory creation, package download/copy, profile adoption
and extraction. The original owner remains `mutation_started`, same SHA/window/
baseline, and deploy metadata remains incomplete. This failure does not permit
another full deploy or a repeat of the earlier recovery claim.

For this failed recovery run only, the same workflow accepts
`release_run_id=45473903471`. Preview proves the original release/Gate/claim,
the exact failed recovery source/artifact/job, every installed dependency and
managed unit, original held/quiet owner and Finance acceptance. Its read-only
Chrome validator verifies the pinned package, every packaged runtime entry and
checksum, sandbox/link/permissions, private identity/profile permissions, idle
pilot processes and library closure. Missing or corrupt installation refuses
continuation; this lane cannot install or launch Chrome. The 3GiB requirement
for a new staging operation is unchanged. Root storage reserve still applies.

After review, apply with the exact preview fingerprint claims a new one-shot
continuation and rechecks the complete prestate. It executes only the unentered
canonical prepare/systemd/nginx/restart/reconcile/readback tail, then activation,
the unchanged cleaner before-complete probe, metadata CAS and native owner
finish. Exact source and repo-only main identity remain pinned. Existing child
claims are readback-only; complete markers may authorize idempotent owner finish
and terminal receipt, never another restart or activation. The parent claim and
original operation are retained, and the maintenance baseline is never replaced.

The native npm dependency stage also followed the Chrome guard and was unentered.
When `node_modules` is entirely absent, this exact continuation may execute the
canonical locked `npm ci --omit=dev --ignore-scripts` once under its new claim.
It verifies the exact `ajv`/`ajv-formats` versions and compares the entire prestate
apart from that one allowed missing-to-complete transition. Existing incomplete,
symlinked or wrong-version modules refuse continuation. OS/Python/browser
installers remain forbidden; an uncertain npm result is never resubmitted.

Before apply, backing out this repository-only change is an ordinary Git revert
and changes no runtime. After any uncertain tail result, keep the original
maintenance window and owner held, inspect the same operation and recorded phase,
and review a continuation for that exact remaining stage. There is no automatic
rollback, owner cancellation, SHA change, installer replay or window resume.

### PR 1692 · квитанция завершённой установки 0248/0250

Первое продолжение (run `48172815494`) уже записало маркер установки и завершило
исходного владельца. Последняя проверка ожидала изменение формулы. В этом окне
изменились только зависимости службы жалоб.

В Post-merge Release Recovery для исходного Release Runner `48168828685`
режим `preview` повторно читает состояние. Для `apply` используется отпечаток
первоначального preview `48172562547` —
`ff9abb466dd72be5d4c66ad3e209c8a943446d3bd3957e50a3f53b8cb053e6b2`.
Оба режима сверяют исходные квитанции и записи попыток, точные метаданные
установки, текущий процесс, старых владельцев доменов, выделенные службы,
публичный и локальный входы. Штатный предпросмотр
`complaints_http_dependency_removal` подтверждает единственное изменение unit
при сохранённой формуле и удерживаемом исходном окне.

После успешной проверки `apply` публикует квитанцию исходной операции в PR 1692.
Повтор сверяет уже опубликованную квитанцию с текущим состоянием. При неполном
доказательстве процесс останавливается. Оба режима выполняют на сервере
только чтение. Для снятия паузы и переноса данных нужен отдельный процесс.
## PR 1696 · замена выпуска, остановленного до копирования

Release Runner `48282719392` остановился на первой проверке диска. В его
квитанции указаны Gate `48282159814`, merge
`c53771dd546cc3e161028817da900f8783fec6be`, `state=blocked` и
`deployed_sha=null`. Установленная версия в момент отказа —
`bc8e625010b9669863e0b0abe6d37b209f0673df`. Единственным неизвестным
крупным файлом оказалась действующая БД чистки. Её рабочий путь и inode
подтверждаются селектором хранилища и квитанциями штатного переноса.

1. Подготовьте отдельный PR от указанного merge, проверьте итоговый код на
   стенде и дождитесь успешного Gate для точных base/head. До отмены проверьте
   исходную квитанцию и лог, старую установленную версию и завершённую metadata,
   `held/quiet` исходного окна и его baseline. Журнал исходного deploy owner
   должен содержать только `deploy_prepared`. Сверьте действующий inode и
   все резервы, включая Finance. Сохраните результат вне Git.
2. Штатная команда `business_data_deploy_protection cancel-prepared`
   принимает исходную operation и точный отпечаток PREPARED. Прочитайте
   результат той же operation и событие `deploy_cancelled`. При расхождении
   остановитесь. Последующий штатный claim сохраняет квитанцию отмены исходной
   операции перед установкой нового владельца выпуска.
3. Проведите новый полный выпуск через Release Runner. При том же исходном
   отказе проверка диска точной версии кандидата должна распознать тот же файл
   по владельцу и inode и проверить все дисковые роли и резервы до копирования.
   После копирования установщик проверяет диск уже установленным кодом.
4. Сверьте итоговую квитанцию нового Runner, merge, фактически установленную
   версию, завершение нового владельца и диск. Свяжите обе квитанции с
   операциями и исходным окном. После транспортной неопределённости сначала
   прочитайте сохранённую фазу. Для передачи сбора СПП нужна отдельная
   квитанция Production Apply в этом же удерживаемом окне.

### Завершение установленного PR 1697

Release Runner `48292555958` установил merge
`69d9b9a1080e82009516d65a1f45878fa15af2eb` по Gate `48290474266`.
В журнале выпуска сохранены успешная проверка нового владельца дискового
файла, чтение опубликованного статуса диска и проверка служб после записи
метаданных. Последнее внешнее чтение завершилось с `deploy-readback-failed`.
В квитанции этой попытки `state=blocked`.

Для этой операции запустите Post-merge Release Recovery с
`release_run_id=48292555958` и `mode=preview`. Сверьте установленный SHA,
`deployment_complete=true`, исходное окно, владельца выпуска, действующий
файл чистки и результат штатной проверки с GitHub. Сохраните отпечаток
проверенного предпросмотра. Затем передайте его в `mode=apply`: процедура
связывает проверки с исходной операцией, завершает её владельца и публикует
квитанцию восстановления. Если ответ потерян после запроса завершения,
прочитайте ту же операцию и её квитанцию.

### Завершение установленного PR 1699

Для Release Runner `48337684386` проверяйте исходный Gate `48336762090`,
установленный merge `33bdf79f80792b34863adedf179b6aa8667d9270` и окно
`wbc0254-overhead-release-20261209`. Оригинальная квитанция фиксирует
`deploy-readback-failed` после проверок установленной версии.

Запустите Post-merge Release Recovery в режиме `preview` для этого Release Runner.
Проверьте подтверждение установленных файлов склада, служб, окна, исходного
владельца и режима СПП. Передайте отпечаток из предпросмотра в `apply` для того же
номера выпуска. При потере ответа читайте ту же операцию. Квитанция со статусом
`complete` подтверждает завершение владельца установленной версии. Восстановление
расписания выполняется отдельной штатной командой исходного окна.

### Возобновление жалоб и завершение PR 1701

Выпуск 48412870508 остановился до перезапуска дополнительных служб. Владелец
возобновил отдельный модуль жалоб штатной операцией под удерживаемой общей паузой.
Предпросмотр сверяет исходный Gate, журнал, окно, обе исходные службы, отсутствие
намерений перезапуска и режим isolated. В режиме apply того же выпуска передайте
отпечаток предпросмотра. Процедура обновляет обе службы, проверяет их до и после
записи метаданных, выполняет оставшиеся этапы и завершает исходного владельца.
Расписание возвращается отдельной штатной командой после квитанции complete.
