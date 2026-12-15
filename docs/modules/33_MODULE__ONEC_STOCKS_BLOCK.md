---
title: "Модуль: onec_stocks_block"
doc_id: "WB-CORE-MODULE-33-ONEC-STOCKS-BLOCK"
doc_type: "module"
status: "active"
purpose: "Сохранить чтение ранее принятых остатков и стоимости 1С."
scope: "Локальный архив, происхождение начальных цен и проверка старых расчётов."
source_basis:
  - "packages/contracts/onec_stocks_block.py"
  - "packages/adapters/onec_stocks_block.py"
  - "packages/application/onec_stocks_block.py"
  - "packages/application/sheet_vitrina_v1_onec_stocks.py"
  - "packages/application/sheet_vitrina_v1_live_plan.py"
  - "apps/onec_stocks_block_smoke.py"
  - "apps/sheet_vitrina_v1_onec_stocks_wiring_smoke.py"
  - "apps/sheet_vitrina_v1_onec_ff_stock_partial_regression_smoke.py"
  - "artifacts/onec_stocks_block/source/success__stocks_wb__fixture.json"
  - "artifacts/onec_stocks_block/evidence/initial__onec-stocks__evidence.md"
related_modules:
  - "packages/contracts/onec_stocks_block.py"
  - "packages/adapters/onec_stocks_block.py"
  - "packages/application/onec_stocks_block.py"
  - "packages/application/sheet_vitrina_v1_onec_stocks.py"
  - "packages/application/sheet_vitrina_v1_live_plan.py"
  - "packages/application/onec_archive.py"
  - "packages/application/canonical_cost_engine.py"
  - "packages/application/our_wb_costs.py"
related_tables:
  - "sheet_vitrina_v1_onec_archive"
  - "sheet_vitrina_v1_onec_export_skus"
  - "sheet_vitrina_v1_ready_snapshots"
  - "temporal_source_slot_snapshots"
related_endpoints: []
related_runners:
  - "apps/onec_stocks_block_smoke.py"
  - "apps/sheet_vitrina_v1_onec_stocks_wiring_smoke.py"
  - "apps/sheet_vitrina_v1_onec_ff_stock_partial_regression_smoke.py"
  - "apps/sheet_vitrina_v1_web_vitrina_group_coverage_smoke.py"
  - "apps/sheet_vitrina_v1_onec_retirement_browser.py"
related_docs:
  - "docs/modules/07_MODULE__STOCKS_BLOCK.md"
  - "docs/modules/12_MODULE__COGS_BY_GROUP_BLOCK.md"
source_of_truth_level: "module_canonical"
update_note: "Сбор снят с исполнения. Удалены сетевой адаптер и команда живой проверки."
---

# Архив остатков и стоимости 1С

Идентификатор модуля `onec_stocks_block`. Сетевых обращений, автоматических повторов и параметров подключения у модуля больше нет. Парсер и файловый адаптер читают прежний формат на локальных примерах. Исторические данные не продлевают на новые даты.

## Граница сбора

- В обеих ролях цикла нет `onec_stocks`. Полнота проверяется по остальным обязательным источникам. Ручной запрос старой группы, источника или показателя отклоняется до начала сбора.
- Прежние записи очереди и снимки остаются в SQLite. Методы сохранения, замены и очистки временных снимков и состояний закрытия отклоняют ключ 1С. Старая квитанция закрытия проверяется полностью. Из работы исключаются только записи 1С и вызванная ими отсрочка. Состояния других попыток и доказательства сохраняются.
- Старые 34 ключа, включая Proxy 2, доступны в прежних данных. Активная витрина их не публикует.

## Чтение и сохранность

При первом обновлении схемы в `sheet_vitrina_v1_onec_archive` фиксируются исходные идентификаторы, даты, порядок версий Ready и принадлежность активному пакету. Полные планы при старте не копируются. Перед первой заменой или удалением исходной строки триггер сохраняет её прежний JSON при наличии признаков данных 1С. Копия не зависит от внешнего ключа реестра. Откат транзакции отменяет и запись копии. Новые публикации не входят в исходный список.

`onec_archive.original_plans` возвращает исходные версии в порядке выбора. Для дня участвует только победивший пакет. Пустое значение в нём не разрешает брать цену из другого пакета того же дня. Проверка и XLSX старого ФФ читают последний план пакета, активного на момент отключения. Состав товаров, порядок и названия для XLSX фиксируются из того же пакета. Отсутствующие строки остаются пропусками.

## Себестоимость и поставки

- `canonical_cost_engine` сохраняет приоритет основных источников. Для резервной оценки выбирается последняя положительная цена ФФ не позднее 16 мая 2026 года с датой и версией. Если именно переход `warehouse_functional_cutover_v1` удалил показатель целиком, его можно восстановить из принятого закрытого снимка той же даты. Требуются строка SKU в исходной версии и совпадение метки приёмки в STATUS со временем записи снимка. В принятом частичном снимке учитываются только фактические строки. При нулевом количестве сохраняется исходная положительная цена за единицу. Открытая роль и соседние даты для восстановления не используются.
- В `our_wb_costs` существующая начальная оценка WB с резервными строками 1 июля остаётся целиком. Новые назначения цены по метрике 11 не допускаются.
- Заказ фабрике и региональные поставки принимают ручной Excel или `ff_stock_ledger`. Сохранённый расчёт с `onec_ff_stock` можно прочитать. Для нового расчёта при старой настройке нужен явный выбор.

## Проверки

Запускать автономно через `python3 -m apps.<имя>`. Разбор проверяет `onec_stocks_block_smoke`, запрет сбора и старые формулы проверяет `sheet_vitrina_v1_onec_stocks_wiring_smoke`. Для архива и отсутствующих значений служат `sheet_vitrina_v1_onec_ff_stock_partial_regression_smoke` и `sheet_vitrina_v1_onec_zero_stock_empty_bucket_smoke`. Переход очереди и исключение других пропусков проверяет `sheet_vitrina_v1_closed_backlog_smoke`.

С установленным Chromium и Playwright запустите `python3 -m apps.sheet_vitrina_v1_onec_retirement_browser`. Тест на временном локальном сайте проверяет восстановление старой настройки, обе формы и сохранение явного выбора.
