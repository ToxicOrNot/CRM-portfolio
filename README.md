# CRM для копицентра

Я написал эту CRM, чтобы не держать заказы в одной Excel-таблице, а контакты клиентов и задачи в других местах. В списке заказов можно сразу поменять статус или оплату. Если у клиента меняется номер, в старом заказе остаётся контакт, который записали при оформлении.

Внутри Python 3.12, Django 5.2 и PostgreSQL. Интерфейс на шаблонах Django и Bootstrap, без отдельной сборки фронтенда.

## Запуск

Нужен Docker Compose. Скопируйте `.env.example` в `.env` (`cp .env.example .env` в bash или `Copy-Item .env.example .env` в PowerShell), задайте свои `DJANGO_SECRET_KEY` и `POSTGRES_PASSWORD`, затем запустите:

```sh
docker compose up --build -d
docker compose exec web python manage.py createsuperuser
```

Контейнер сам применит миграции. CRM открывается на <http://localhost:8000/>. Пользователи и права настраиваются в [админке Django](http://localhost:8000/admin/).

## Импорт старых заказов

Команда рассчитана на формат старой таблицы, а не на произвольный Excel. По умолчанию она читает активный лист с пятой строки. Положите свой файл в `backups/orders.xlsx` локально: эту папку Git игнорирует. Сначала проверьте сводку без записи в базу:

```sh
docker compose exec web python manage.py import_orders_xlsx backups/orders.xlsx --dry-run
docker compose exec web python manage.py import_orders_xlsx backups/orders.xlsx --created-by admin
```

В последней команде замените `admin` на логин созданного пользователя. Рабочие таблицы и выгрузки в репозиторий не добавляйте. Команда `backup_crm_data` сохраняет заказы и контакты в JSON и XLSX в `backups/`; вложения из `media/` в эту выгрузку не входят.

## Тесты

```sh
docker compose exec web python manage.py test
```

В `tests/` есть проверки входа, заказов, клиентов, задач, главной страницы и выгрузки.
