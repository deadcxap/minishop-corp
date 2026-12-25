# minishop-corp

Корпоративные подписки для **Remnawave Minishop**. Организация оплачивает услугу вне
бота, администратор задаёт тариф и общий срок, а сотрудники подключаются по приглашению.

## Возможности

- Одноразовые приглашения и постоянные коды с лимитом успешных вступлений.
- Управление подписками, приглашениями и участниками из админки Minishop.
- Столбцы корпоративного членства и фильтр в общем списке пользователей Minishop 3.8.6.
- Штатные рассылки Minishop участникам одной или нескольких корпоративных подписок.
- Кабинет управляющего с профилями, трафиком, устройствами и исключением участников.
- Подключение и выход через раздел настроек Mini App, интерфейс на русском и английском.
- Применение изменений ко всей группе и общая сверка срока раз в 6 часов.
- Новый стандартный триал после выхода или исключения; безопасные повторы операций.

Внешний сквад и управляющий необязательны. Истечение подписки сохраняет группу;
продление возвращает доступ без повторного приглашения. Штатное удаление аккаунта
поддерживается и при выключенном плагине.

## Совместимость

Версия исходников — **1.1.5**. Нужны Linux x86_64, Python 3.12, Plugin API 1,
frontend host API 1 и возможности Minishop `user_ui: 1`, `ui_composition: 1`.
Установка проверяет эти возможности без привязки к конкретному commit ядра.
Проверенная база — **Minishop 3.8.3** из [dev/minishop.json](dev/minishop.json).
Совместимость 1.1.1 проверена также на **3.8.4 и 3.8.5**; новые настройки групп
рассылок и исключения поддерживаются. [Результаты проверки](docs/minishop-compatibility.md#исправления-в-111).
В 1.1.3 добавлена поддержка **Minishop 3.8.6**. [Результаты проверки](docs/minishop-compatibility.md#проверка-minishop-386).
В 1.1.5 учтены паузы подписок **Minishop 3.9.x** и автоплатежи Platega СБП.
[Правила паузы и результаты проверки 3.9.1](docs/minishop-compatibility.md#проверка-minishop-391).
Работу с Remnawave обеспечивает сам Minishop.

Начиная с **1.1.0**, выход и исключение автоматически выдают стандартный триал
при включённой капче Minishop. Исключение действует только для корпоративной
операции; обычная выдача сохраняет капчу. Подробнее — в
[совместимости](docs/minishop-compatibility.md#проверка-minishop-383).

Начиная с **1.0.1**, вступление учитывает новые автоплатежи Minishop 3.8.2.
После выхода приветственный бонус может расходоваться без увеличения стандартного
триала; см. [совместимость](docs/minishop-compatibility.md#minishop-382).

Аккаунты с действующими или будущими гибкими квотами `FlexibleTrafficLimit`
не поддерживаются. При вступлении личный тариф и срок заменяются корпоративными;
остаток оплаченных дней не переносится. Подробнее — в [требованиях](docs/specification.md)
и [инструкции эксплуатации](docs/installation.md).

## Установка

В админке Minishop откройте **Плагины**, выберите установку из репозитория и укажите
[https://github.com/deadcxap/minishop-corp](https://github.com/deadcxap/minishop-corp).
Minishop найдёт и скачает подписанный пакет; останется подтвердить установку
и включить плагин.

По ссылке устанавливается версия из [опубликованного индекса](minishop-plugin.json).
Исходники ветки могут содержать более новую версию. Для собственного репозитория
настройте ключ издателя и права workflow по
[инструкции сборки](docs/ci-packaging.md). Установка, обновление и эксплуатация — в
[руководстве](docs/installation.md).

## Скриншоты

Нажмите на изображение, чтобы открыть его в полном размере.

### Панель администратора

[![Список корпоративных подписок в админке Minishop](docs/screenshots/admin-subscriptions.png)](docs/screenshots/admin-subscriptions.png)

<details>
<summary>Условия подписки, участники, приглашения, применение изменений и рассылка</summary>

**Условия подписки** — тариф, общий срок и внешний сквад.

[![Настройка условий корпоративной подписки](docs/screenshots/admin-subscription-settings.png)](docs/screenshots/admin-subscription-settings.png)

**Участники** — профили, трафик, устройства и управление доступом.

[![Участники корпоративной подписки в админке](docs/screenshots/admin-members.png)](docs/screenshots/admin-members.png)

**Приглашения** — коды, ссылки и лимиты подключений.

[![Управление приглашениями в корпоративную подписку](docs/screenshots/admin-invitations.png)](docs/screenshots/admin-invitations.png)

**Применение условий** — состояние операций и общая сверка участников.

[![Состояние применения условий корпоративной подписки](docs/screenshots/admin-reconciliation.png)](docs/screenshots/admin-reconciliation.png)

**Рассылка** — выбор нескольких корпоративных подписок в штатном редакторе Minishop.

[![Выбор корпоративных подписок для рассылки](docs/screenshots/admin-broadcast.png)](docs/screenshots/admin-broadcast.png)

</details>

### Mini App

<table>
  <tr>
    <th width="33%">Подключение по коду</th>
    <th width="33%">Корпоративная подписка</th>
    <th width="33%">Кабинет управляющего</th>
  </tr>
  <tr>
    <td align="center" valign="top">
      <a href="docs/screenshots/customer-join.png"><img src="docs/screenshots/customer-join.png" alt="Ввод кода корпоративной подписки" width="240"></a>
    </td>
    <td align="center" valign="top">
      <a href="docs/screenshots/customer-membership.png"><img src="docs/screenshots/customer-membership.png" alt="Статус, срок и отключение корпоративной подписки" width="240"></a>
    </td>
    <td align="center" valign="top">
      <a href="docs/screenshots/manager-members.png"><img src="docs/screenshots/manager-members.png" alt="Управление участниками подписки в Mini App" width="240"></a>
    </td>
  </tr>
</table>

<details>
<summary>Приглашения в кабинете управляющего</summary>

[![Таблица приглашений с копированием и действиями](docs/screenshots/manager-invitations.png)](docs/screenshots/manager-invitations.png)

</details>

<details>
<summary>Вход в раздел из настроек Mini App</summary>

<table>
  <tr>
    <th width="50%">До подключения</th>
    <th width="50%">С активной подпиской</th>
  </tr>
  <tr>
    <td align="center" valign="top">
      <a href="docs/screenshots/customer-settings.png"><img src="docs/screenshots/customer-settings.png" alt="Пункт подключения корпоративной подписки в настройках" width="280"></a>
    </td>
    <td align="center" valign="top">
      <a href="docs/screenshots/customer-settings-connected.png"><img src="docs/screenshots/customer-settings-connected.png" alt="Название и срок действующей подписки в настройках" width="280"></a>
    </td>
  </tr>
</table>

</details>

## Документация

- [Изменения 1.1.3](docs/releases/1.1.3.md), [1.1.2](docs/releases/1.1.2.md), [1.1.1](docs/releases/1.1.1.md), [1.1.0](docs/releases/1.1.0.md), [1.0.1](docs/releases/1.0.1.md), [первый стабильный выпуск 1.0.0](docs/releases/1.0.0.md).
- [Установка и эксплуатация](docs/installation.md).
- [Администратор магазина](docs/admin-ui.md), [участник и управляющий](docs/customer-ui.md).
- [Совместимость и ограничения](docs/minishop-compatibility.md), [диагностика](docs/logging.md).
- [Разработка, проверки и справочник API](CONTRIBUTING.md), [сборка пакета](docs/ci-packaging.md).

## Лицензия

[Unlicense](LICENSE).

## На токены автору

Если плагин экономит вам время, можно подкинуть автору на токены.
Кофе он ещё сварит сам, а нейросеть в долг не думает ☕

**GRAM · сеть TON**

```text
UQBPJw1jiLlZroC97J9pJEKa5jl2sDcXj77YsRttftfc1Kvq
```

**USDT · сеть TRC20**

```text
TJS4BhDQSZpqYHJ79t6sYcXFzTP6geq1Cq
```
