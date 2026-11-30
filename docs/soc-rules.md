# Правила обнаружения SOC — транспортный район

Правила предназначены для обнаружения атак на учётные записи,
заявки жителей и шину событий транспортного района.

## TRANSPORT-01 — Перебор паролей

id: TRANSPORT-01
title: Перебор паролей на входе в транспортный район
window: 60s
group_by: src_ip
condition: count(event=login.failed) >= 5
severity: high
playbook_ref: PB-2

Реакция: проверить попытки входа и затронутые учётные записи,
ограничить источник атак и уведомить ответственных.

## TRANSPORT-02 — Сканирование чужих заявок

id: TRANSPORT-02
title: Массовые отказы доступа к заявкам жителей
window: 300s
group_by: token
condition: count(event=access.denied) >= 20
severity: high
playbook_ref: PB-2

Реакция: проверить токен и пользователя, выявить затронутые
заявки, ограничить подозрительный доступ.

## TRANSPORT-03 — Подмена события на шине

id: TRANSPORT-03
title: Публикация события с неверной или отсутствующей подписью
window: 60s
group_by: source
condition: event=event.published AND (sig отсутствует OR sig != citysig-ok)
severity: high
playbook_ref: PB-2

Реакция: отклонить событие, проверить источник и ключ подписи,
сохранить запись об инциденте и уведомить ответственных.
