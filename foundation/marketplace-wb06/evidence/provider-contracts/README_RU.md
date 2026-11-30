# Действующие официальные контракты: компактное доказательство

Пакет фиксирует документальное исследование 30 ноября 2026 года для 19 шаблонов. Он содержит выводы по каждому методу, адреса первичных источников и квитанции с SHA-256. Коммерческих количеств, идентификаторов магазинов, заказов, токенов и ответов Seller API в нём нет.

## Что находится в пакете

- `MARKETPLACE_EXTERNAL_FIELDS_20261130.json`: схемы, права, квоты, даты, пагинация и неподтверждённые поля по 19 шаблонам.
- `OFFICIAL_RETRIEVAL_RECEIPTS.json`: безопасная проекция квитанций загрузки официальной документации, с хешем исходной квитанции и тела источника.
- `SOURCE_CACHE_INDEX.json`: адреса и хеши полных закешированных источников. Они помечены `sourcecache_not_in_package`; это не ссылки на якобы вложенные файлы.
- `CURATED_MANIFEST.json`: хеши файлов именно этого компактного пакета.

Полные HTML, Swagger/OpenAPI и промежуточные извлечения остаются в исследовательском кеше и не включены в поставку. Их текущая версия по URL может измениться. Квитанция фиксирует наблюдавшиеся байты, но не заменяет сами байты и не позволяет восстановить их по хешу.

## Основные уточнения

Ozon: действующий Swagger документирует UTC для обмена и общий лимит Client-Id 50 запросов/с при отсутствии специального ограничения метода. Это документальная верхняя граница, а не требование повысить рабочий темп. Роли и доступные пути следует сверять по фактическому `/v1/roles`; выдуманный перебор всех сочетаний минимальных ролей не является отдельным условием исходного ТЗ.

OZ-04 и YM-04 поддерживают отдельный обход текущей доступной коллекции без фильтра дат до документированного терминального курсора. Такой завершённый обход не доказывает пожизненное хранение данных и не преобразуется в календарное покрытие. У обязательных датированных OZ-03, YM-03, YM-05 и WB-06 нижняя граница доступности остаётся недокументированной.

WB-06 описывает возвраты продавцу и перемещения. Обе части active/archive, их счётчики и страницы необходимы для завершения конкретного запроса. Архивное состояние или дата завершения не делают строку физическим возвратом покупателя. В документации отсутствуют доказанные общие гарантии неизменного ключа события, семантика всех типов/статусов и точная ось/часовой пояс фильтра дат; неизвестность должна сохраняться.

## Граница приёмки

Этот документ не присваивает PASS или BLOCKED критериям продукта. MP-T21 проверяет автоматическую постановку и продолжение максимально доступного сбора; это отдельно от утверждения, что вся история уже собрана. MP-T23 требует корректных физических количеств и дедупликации, MP-T35 — сверки с кабинетом. API-to-local MATCH сам по себе не является кабинетной сверкой.

Исторические результаты отозванных кандидатов сохраняют своё происхождение и не переносятся на итоговый SHA. Окончательные статусы и ссылки на новые прогоны задаёт итоговая матрица приёмки. Этот пакет не разрешает действия в production.

## Первичные источники

- `oz_swagger`: https://docs.ozon.ru/api/seller/swagger.json
- `oz_roles_reference`: https://dev.ozon.ru/start/300-Mapping-rolei-i-metodov-Seller-API
- `ym_generateGoodsRealizationReport`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/reports/generateGoodsRealizationReport
- `ym_generateStocksOnWarehousesReport`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/reports/generateStocksOnWarehousesReport
- `ym_generateStocksReport`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/reports/generateStocksReport
- `ym_getAuthTokenInfo`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/auth/getAuthTokenInfo
- `ym_getBusinessOrders`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/orders/getBusinessOrders
- `ym_getBusinessSettings`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/businesses/getBusinessSettings
- `ym_getCampaigns`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/campaigns/getCampaigns
- `ym_getOfferMappings`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/business-offer-mappings/getOfferMappings
- `ym_getPagedWarehouses`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/warehouses/getPagedWarehouses
- `ym_getPartnerWarehouses`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/warehouses/getPartnerWarehouses
- `ym_getReportInfo`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/reports/getReportInfo
- `ym_getReturns`: https://yandex.ru/dev/market/partner-api/doc/ru/reference/returns/getReturns
- `ym_limits`: https://yandex.ru/dev/market/partner-api/doc/ru/concepts/limits
- `ym_pagination`: https://yandex.ru/dev/market/partner-api/doc/ru/concepts/pagination
- `wb_01-general`: https://dev.wildberries.ru/api/swagger/yaml/en/01-general.yaml
- `wb_02-items`: https://dev.wildberries.ru/api/swagger/yaml/en/02-items.yaml
- `wb_11-analytics`: https://dev.wildberries.ru/api/swagger/yaml/en/11-analytics.yaml
- `wb_12-reports`: https://dev.wildberries.ru/api/swagger/yaml/en/12-reports.yaml
- `wb_13-finances`: https://dev.wildberries.ru/api/swagger/yaml/en/13-finances.yaml


## Дополнение: официальный returned.csv YM-05

`YM05_OFFICIAL_OBSERVER_CONTRACT_CORRECTION.json` фиксирует отдельный подтверждённый дефект приёмочного наблюдателя и его исправление. Официальный returned.csv содержит и DELIVERED_COUNT, и RETURNED_COUNT; для этого листа количество возвратов определяется RETURNED_COUNT. Три листа требуют собственной колонки количества и даты, а не единственной колонки из общего списка. Полный URL, SHA-256 HTML/извлечённого текста и точная таблица полей включены в дополнение.

Исправленный встроенный наблюдатель должен пройти свежую проверку июньского отчёта на финальном SHA. Исторический внешний verifier не подменяет эту проверку. Само дополнение является документальным доказательством контракта и не назначает PASS продукту.
