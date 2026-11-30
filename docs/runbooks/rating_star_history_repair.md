# Исправление рейтинга по распределению оценок WB

Доменный адаптер Production Apply: `rating_star_history_v1`. Он устанавливает
один проверенный неизменяемый источник и исправляет ровно восемь существующих
ячеек `avg_card_rating` на дату: TOTAL и семь канонических GROUP. SKU, состав
товаров, порядок строк, каталоги, native proofs, consumed watermark и остальные
BLOB ячеек не пересчитываются. Даты источника — непрерывно с 2026-10-05 до
согласованного конца. Ноль оценок означает пустой рейтинг.

Источник находится в `rating_star_history_v1.json` непосредственно в корне
runtime, независимо от смены SQLite generation. Данные, журнал и выгрузки не
добавляются в Git. JSON обязан пройти `load_rating_star_history`; группы и
каждый датированный состав SKU дополнительно сверяются с текущей историей.
Восемь целевых строк и необходимые renderer/formatter уже должны существовать.

## Подготовка и две операции

Работать только в согласованном окне `maintenance_pause` со статусом `held`.
Адаптер удерживает реальные restore/barrier/admission/heavy/builder блокировки,
проверяет runtime SHA, generation manifest и штатный runtime storage contract.
Он не создаёт исключение для произвольной записи и не меняет formula epoch.

Для обеих фаз требуются точные поля запроса:

| Поле | Значение |
| --- | --- |
| `phase` | `install_source` или `repair_history` |
| `runtime_dir` | Фактический корень runtime/state |
| `runtime_sha` | SHA фактически работающего согласованного release, 40 символов |
| `storage_manifest_sha256` | Значение активного storage manifest |
| `runtime_contract` | `<runtime.parent>/app/artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json` |
| `runtime_contract_sha256` | `sha256:` + SHA-256 точных байтов runtime contract |
| `maintenance_window_id` | Точное удерживаемое окно |
| `source_sha256` | `sha256:` + SHA-256 точных байтов проверенного JSON |
| `date_from` / `date_to` | `2026-10-05` и последняя дата JSON |

1. Подготовить и независимо проверить источник, включая первичные наблюдения,
   времена их получения, account reconciliation и датированные группы. Не
   заполнять отсутствующие наблюдения нулями или интерполяцией. До операции
   `install_source` разместить его обычным приватным файлом (0600) ровно по пути
   `<runtime>/evidence/<operation_id>.rating-star-history.input.json`.
   Добавить в запрос `source_path` с этим путём. Preview только читает файлы и
   сверяет все датированные составы; apply не заменяет иной существующий источник.
   Установка использует fsync и эксклюзивное создание. После readback источник
   доступен штатным механизмам чтения.
2. Сразу после подтверждённой установки, пока то же окно остаётся held,
   заново прочитать CURRENT и добавить `expected_base_edition` в отдельный запрос
   `repair_history` с новым operation ID. Нативная публикация ready перед архивом
   не требуется: новый read-side применяет установленный источник к существующему
   ready при чтении текущего окна. Нельзя запускать неавторизованный publisher
   под held barrier. Preview фиксирует именно этот фактический baseline. Apply пишет журнал до
   первого изменения, создаёт copy-on-write объекты, проверяет все нецелевые BLOB,
   сохраняет durable pin baseline и атомарно меняет CURRENT по CAS. Readback
   заново читает реальные объекты и pin. Пять отсутствовавших рейтингов входят
   в тот же непрерывный источник; новая membership или новая строка не создаётся.
3. После проверки текущего окна и архива владелец release выполняет штатный
   formula-resume того же completed deploy owner/окна. Свежая native ready и
   rolling publication выполняются обычным циклом после restore; их receipts
   проверяются отдельно. Адаптер не подменяет эти receipts и не запускает сбор
   повторно. Возможный missed-slot wakeup остаётся штатным решением resume.

В доверенной среде Production Apply использовать зарегистрированный launcher
(либо одноимённый workflow с теми же параметрами). Пример команд с файлами
точного запроса и receipt:

```sh
python3 apps/production_apply_launcher.py preview \
  --adapter rating_star_history_v1 --operation-id "$rating_operation" \
  --request-json "$(cat "$rating_request")" --output "$rating_preview"

python3 apps/production_apply_launcher.py apply \
  --adapter rating_star_history_v1 --operation-id "$rating_operation" \
  --request-json "$(cat "$rating_request")" \
  --expected-prestate "$rating_prestate_sha256" \
  --expected-candidate "$rating_candidate_sha256" --output "$rating_receipt"

python3 apps/production_apply_launcher.py readback \
  --adapter rating_star_history_v1 --operation-id "$rating_operation" \
  --request-json "$(cat "$rating_request")" --output "$rating_readback"
```

Оба SHA для apply берутся из соответствующего preview, а не вычисляются заново
после изменения состояния. Все операции ограничены 600 секундами на тяжёлую
стадию, 366 датами и 8 MiB входного файла. На локальной копии 55 реальных дат
preview занял 5.22 с, copy/verify/pin/CAS — 15.43 с, retained readback — 7.95 с;
это измерение Mac, не обещание времени production.

## Неопределённость и продолжение

Если создан `<operation>.rating-history-before.json`, повторять submit запрещено.
Даже при timeout разрешён только `readback` с тем же запросом и operation ID.
Launcher при `applied` возвращает доказанный результат без нового submit; при
`ambiguous` блокирует повтор. Новый operation ID не является способом обойти
неопределённость: сначала выяснить фактический CURRENT и источник. Ошибка до
создания журнала означает отсутствие submit; после устранения причины нужен
свежий preview. Нельзя запускать архивный backfill повторно ради приёмки.
Обычный rolling цикл сохраняет архивные объекты; их `rating_repair` остаётся
только при неизменном object ID. Нативно заменённая дата теряет старое заявление
о copy-repair и проверяется по своему новому native результату.

Проверка регистрации и ограничений выполняется локально:

```sh
python3 apps/rating_star_history_apply_smoke.py
python3 apps/production_apply_adapters_smoke.py
python3 apps/production_apply_launcher_smoke.py
```

Smoke включает отказ неизвестному адаптеру `unregistered_rating_history_override`,
несовпадающему составу или account-вектору, неверному порядку дат, расширению
allowlist, изменению baseline и повторному submit. Вход неизвестного контракта
не принимается `load_rating_star_history`; произвольный SQL, transform или
исторический JSON другого типа интерфейсом не поддерживается.

## Явный rollback

Rollback — отдельная согласованная операция с новым operation ID, отдельным
preview/CAS/readback и тем же удерживаемым release-окном. Никогда не вызывается
автоматически при ошибке. Не запускать заново исходную упавшую задачу.

`rollback_history` получает общие поля выше и:

- `original_operation_id`: исходная операция `repair_history`;
- `original_request_sha256`: digest её точного запроса из сохранённого журнала;
- `expected_repaired_edition`: доказанная edition исходного исправления.

Проверяются pin, все исправленные объекты и точное совпадение CURRENT с итогом
исходной операции. Весь baseline сохранялся неизменяемым, поэтому CAS возвращает
его ссылку; прежняя исправленная edition остаётся `previous`. Никакой более
поздний выпуск, даже с сохранёнными рейтингами, не откатывается этим интерфейсом.
При drift rollback блокируется; нужен новый предметный план, сохраняющий более
поздние изменения. Readback проверяет actual before-image объекты и pin.

`rollback_source` получает общие поля и:

- `original_operation_id` / `original_request_sha256`: операция `install_source`;
- `expected_base_edition`: фактический CURRENT после rollback;
- при выполненной archive-операции — `repair_operation_id` и
  `repair_request_sha256` для привязки к её baseline.

CURRENT должен совпадать с baseline установки либо baseline связанного
исправления; опубликованных `rating_repair` этого источника быть не должно.
Только источник с точным исходным SHA может быть удалён, и только если до
установки файла не было. Если он уже существовал идентично, rollback его оставляет.
Удаление синхронизируется fsync и подтверждается readback. Восстановление release
и native ready данных выполняет владелец release штатными средствами отдельно;
перед удалением источника необходимо завершить и проверить этот rollback.
Исторический адаптер не изменяет native ready, другие даты или бизнес-таблицы.

Durable pin в `SOURCE_REPAIR_PINS.json` привязан к фактической baseline edition
и SHA claim; используется существующий механизм retention, без TTL. Его нельзя
снимать до завершения приёмки и согласованного срока восстановления.
